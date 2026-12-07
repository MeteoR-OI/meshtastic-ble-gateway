# SPDX-License-Identifier: AGPL-3.0-or-later
"""Heure du nœud (v0.11) : porte timeguard/NTP, mesure d'écart, commande, worker, API, câblage.

Jetons d'API NON VIDES (piège `compare_digest("", "")`, cf. CLAUDE.md).
"""
import json
import logging
import signal as signal_mod
import subprocess
from types import SimpleNamespace

import pytest

import mbg.__main__ as main_mod
from fakes import FakeCounter
from mbg import timesync as ts
from mbg.api import handle_request
from mbg.config import Config
from mbg.control import execute_command
from mbg.node import MeshtasticNodeLink
from mbg.session import run_one_session
from mbg.storage import MetricsStore
from mbg.worker import TIME_RETRY_S, TIME_SETTLE_S, _worker_body

GEN = 1796578754  # 2026-12-06T17:39:14Z
NOW = GEN + 60


def _status(confidence="TRUSTED", generated_at="2026-12-06T21:39:14+0400", floor=GEN):
    return json.dumps({"confidence": confidence, "generated_at": generated_at, "floor": floor})


# --- Porte : timeguard présent → il l'emporte ----------------------------------------------
def test_gate_trusted_and_ntp_opens():
    assert ts.trust_gate(_status(), True, NOW) == (True, "timeguard+ntp")


@pytest.mark.parametrize("confidence", ["PROBABLE", "UNKNOWN"])
def test_gate_timeguard_not_trusted_wins_over_ntp(confidence):
    # Mutation tuée : « NTP yes » ne doit JAMAIS rattraper un timeguard présent non TRUSTED.
    assert ts.trust_gate(_status(confidence), True, NOW) == (False, "timeguard:%s" % confidence)


def test_gate_trusted_but_ntp_lost_closes():
    assert ts.trust_gate(_status(), False, NOW) == (False, "ntp:no")


@pytest.mark.parametrize("status", ["{", "[]", json.dumps({"confidence": "TRUSTED"}),
                                    _status(generated_at=None), _status(generated_at="2026-12-06T21:39:14Z"),
                                    ""])
def test_gate_unreadable_timeguard_closes(status):
    # Timeguard présent mais illisible : PAS de repli NTP (mutation dédiée).
    assert ts.trust_gate(status, True, NOW) == (False, "timeguard:illisible")


@pytest.mark.parametrize("now", [GEN + 7201, GEN - 301])
def test_gate_stale_or_future_status_closes(now):
    assert ts.trust_gate(_status(floor=0), True, now) == (False, "timeguard:périmé")


def test_gate_freshness_bounds_and_tz_formats():
    assert ts.trust_gate(_status(floor=0), True, GEN + 7200)[0] is True
    assert ts.trust_gate(_status(generated_at="2026-12-06T17:39:14+00:00"), True, NOW)[0] is True
    assert ts.trust_gate(_status(generated_at="2026-12-06T13:09:14-0430"), True, NOW)[0] is True
    assert ts.trust_gate(_status(generated_at="2026-12-06T17:39:14"), True, NOW)[0] is True
    assert ts.trust_gate(_status(), True, NOW, max_age=30) == (False, "timeguard:périmé")


def test_gate_pi_below_timeguard_floor_closes():
    assert ts.trust_gate(_status(floor=NOW + 1), True, NOW) == (
        False, "heure du Pi sous le plancher timeguard")
    assert ts.trust_gate(_status(floor=None), True, NOW)[0] is True


# --- Porte : timeguard absent → NTP seul ---------------------------------------------------
def test_gate_without_timeguard_uses_ntp_alone():
    assert ts.trust_gate(None, True, NOW) == (True, "ntp (sans timeguard)")
    # Mutation tuée : timeguard absent n'est PAS un blanc-seing sans NTP.
    assert ts.trust_gate(None, False, NOW) == (False, "ntp:no")


def test_gate_pi_before_release_closes_even_with_ntp():
    assert ts.trust_gate(None, True, ts.BUILD_FLOOR - 1) == (False, "heure du Pi antérieure à la release")


# --- Frontières OS ----------------------------------------------------------------------------
def test_read_status(tmp_path):
    path = tmp_path / "status.json"
    assert ts.read_status(str(path)) is None
    path.write_text("x")
    assert ts.read_status(str(path)) == "x"

    def denied(*a, **kw):
        raise PermissionError("x")

    assert ts.read_status(str(path), opener=denied) == ""


def _run(outputs):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        assert kw["timeout"] == ts.TIMEDATECTL_TIMEOUT_S
        out = outputs.pop(0)
        if isinstance(out, Exception):
            raise out
        return SimpleNamespace(returncode=out[0], stdout=out[1])

    return run, calls


def test_ntp_synced_show_and_fallback():
    assert ts.ntp_synced(_run([(0, "yes\n")])[0]) is True
    assert ts.ntp_synced(_run([(0, "no\n")])[0]) is False
    run, calls = _run([(1, ""), (0, "  System clock synchronized: yes\n")])
    assert ts.ntp_synced(run) is True and calls[1] == ["timedatectl", "status"]
    assert ts.ntp_synced(_run([(1, ""), (0, "      NTP synchronized: yes\n")])[0]) is True
    assert ts.ntp_synced(_run([(1, ""), (0, "NTP synchronized: no\n")])[0]) is False
    assert ts.ntp_synced(_run([subprocess.TimeoutExpired("timedatectl", 5)])[0]) is False
    assert ts.ntp_synced(_run([FileNotFoundError("timedatectl")])[0]) is False


def test_check_composes_boundaries(tmp_path):
    path = tmp_path / "status.json"
    path.write_text(_status())
    run, _ = _run([(0, "yes")])
    assert ts.check(str(path), clock=lambda: NOW, run=run) == (True, "timeguard+ntp")


def test_node_offset_is_max_not_median():
    assert ts.node_offset([]) is None
    # paquets en file à la connexion (en retard) : le max reste le vrai écart
    assert ts.node_offset([-41.3, -60.0, -0.4, -38.0, -45.0]) == 0


# --- Commande set_time : l'heure est lue à l'exécution, jamais prise dans la commande ------
class Node:
    def __init__(self):
        self.times = []

    def setTime(self, epoch):
        self.times.append(epoch)


def test_set_time_uses_pi_clock_and_ignores_command_epoch():
    iface = SimpleNamespace(localNode=Node())
    result = execute_command(iface, {"type": "set_time", "epoch": 1}, now=lambda: 1796579458.9)
    assert result == {"ok": True, "epoch": 1796579458, "detail": "heure du nœud réglée"}
    assert iface.localNode.times == [1796579458] and isinstance(iface.localNode.times[0], int)


def test_set_time_never_raises():
    assert execute_command(SimpleNamespace(), {"type": "set_time"})["ok"] is False


# --- Nœud : échantillons d'écart, offset avant réglage, colonne node_metrics ----------------
class Iface:
    def __init__(self):
        self.localNode = SimpleNamespace(localConfig=None, channels=[], moduleConfig=None)
        self.nodesByNum = {}

    def getMyNodeInfo(self):
        return {"num": 1}


def _link(clock=lambda: 1000.0, executor=None):
    link = MeshtasticNodeLink(
        "addr", lambda m: None, interface_factory=lambda a: Iface(),
        subscribe=lambda h, t: None, unsubscribe=lambda h, t: None,
        executor=executor or (lambda i, c: {"ok": True, "epoch": 1000}), clock=clock)
    link.open()
    return link


def test_clock_offset_sampled_from_rx_time_and_reset_after_set_time(caplog):
    link = _link()
    assert link.clock_offset() is None
    for rx in (101442, 101443, 0, None, True, "x"):
        link._handler_receive(packet={"from": 2, "rxTime": rx, "decoded": {"portnum": "POSITION_APP"}})
    assert link.clock_offset() == 100443
    assert link.read_metrics()["node"]["clock_offset_s"] == 100443
    with caplog.at_level(logging.INFO):
        result = link.send({"type": "set_time"})
    assert result["offset_before"] == 100443 and "[heure] nœud +100443 s → réglé" in caplog.text
    assert link.clock_offset() is None


def test_failed_set_time_keeps_samples_and_unknown_offset_logged(caplog):
    failing = _link(executor=lambda i, c: {"ok": False, "error": "x"})
    failing._handler_receive(packet={"rxTime": 1005})
    assert "offset_before" not in failing.send({"type": "set_time"}) and failing.clock_offset() == 5
    with caplog.at_level(logging.INFO):
        assert _link().send({"type": "set_time"})["offset_before"] is None
    assert "[heure] nœud ? s → réglé" in caplog.text


def test_clock_samples_window_is_bounded():
    link = _link()
    for _ in range(20):
        link._handler_receive(packet={"rxTime": 1000})
    for _ in range(15):
        link._handler_receive(packet={"rxTime": 1010})
    assert link.clock_offset() == 10


def test_clock_offset_stored_and_migrated(tmp_path):
    import sqlite3

    db = str(tmp_path / "m.db")
    conn = sqlite3.connect(db)  # base pré-v0.11 : pas de colonne clock_offset_s
    conn.execute("CREATE TABLE node_metrics (ts REAL, battery_level INTEGER, voltage REAL, "
                 "channel_util REAL, air_util_tx REAL, uptime INTEGER, lat REAL, lon REAL, "
                 "altitude INTEGER, node_id TEXT, node_name TEXT, mqtt_broker TEXT, "
                 "mqtt_proxy_ok INTEGER, mqtt_map_reporting INTEGER, max_distance_km REAL, "
                 "public_key TEXT, private_key_loaded INTEGER)")
    conn.commit()
    conn.close()
    store = MetricsStore(db)
    store.record_node({"clock_offset_s": -2})
    assert store.latest()["node"]["clock_offset_s"] == -2


# --- Session : tic d'heure à chaque poll -----------------------------------------------------
def test_session_calls_time_poll_each_poll():
    from fakes import FakeNodeLink, FakePublisher

    box, calls = {}, []

    def nf(addr, cb, on_lost):
        box["link"] = FakeNodeLink(addr, cb)
        return box["link"]

    def sleep_(s):
        if len(calls) >= 2:
            box["link"].alive = False

    run_one_session(Config(poll_interval=0.5), lambda: FakePublisher(), nf, lambda: None,
                    lambda: True, sleep=sleep_, time_poll=calls.append)
    assert calls == [box["link"], box["link"]]


# --- Worker : cadence, porte, plancher d'intervalle ----------------------------------------
class TLink:
    def __init__(self, *a, **kw):
        self.sent = []
        self.result = {"ok": True}
        self.offset = 5

    def clock_offset(self):
        return self.offset

    def send(self, cmd):
        self.sent.append(cmd)
        return self.result


def _worker(config, gate):
    box = {"now": 10000.0}

    def session(cfg, pub_factory, nl_factory, heartbeat, cont, **kw):
        box["link"] = nl_factory("a", None, None)
        box["poll"] = kw.get("time_poll")

    _worker_body(config, FakeCounter(), session=session, publisher_cls=lambda *a: None,
                 nodelink_cls=TLink, clock=lambda: box["now"], time_gate=gate)
    return box


def test_worker_time_sync_off_passes_nothing():
    assert _worker(Config(monitor_interval=0), lambda: (True, "x"))["poll"] is None


def test_worker_pushes_at_start_then_each_interval_with_floor():
    gates = []

    def gate():
        gates.append(1)
        return True, "timeguard+ntp"

    box = _worker(Config(monitor_interval=0, node_time_sync=True, node_time_interval=60), gate)
    link, poll = box["link"], box["poll"]
    poll(link)
    box["now"] += TIME_SETTLE_S - 1
    poll(link)
    assert link.sent == []  # le nœud vide encore sa file de paquets reçus pendant la coupure
    box["now"] += 1
    poll(link)
    assert link.sent == [{"type": "set_time"}]  # début de session, sans epoch (lu à l'exécution)
    box["now"] += ts.NODE_TIME_MIN_INTERVAL_S - 1  # intervalle 60 s relevé au plancher 1800 s
    poll(link)
    assert len(link.sent) == 1 and len(gates) == 1
    box["now"] += 1
    poll(link)
    assert len(link.sent) == 2


def test_worker_closed_gate_sends_nothing_warns_once_and_retries(caplog):
    answers = [(False, "timeguard:PROBABLE"), (False, "ntp:no"), (True, "ntp (sans timeguard)")]
    box = _worker(Config(monitor_interval=0, node_time_sync=True), lambda: answers.pop(0))
    link, poll = box["link"], box["poll"]
    with caplog.at_level(logging.WARNING):
        poll(link)
        box["now"] += TIME_SETTLE_S
        poll(link)
        box["now"] += TIME_RETRY_S
        poll(link)
    assert link.sent == [] and caplog.text.count("[heure] nœud non réglé") == 1
    assert "timeguard:PROBABLE" in caplog.text
    box["now"] += TIME_RETRY_S
    poll(link)
    assert link.sent == [{"type": "set_time"}]


def test_worker_first_push_waits_for_measured_offset():
    from mbg.worker import TIME_FIRST_WAIT_S

    box = _worker(Config(monitor_interval=0, node_time_sync=True), lambda: (True, "x"))
    link, poll = box["link"], box["poll"]
    link.offset = None
    poll(link)
    box["now"] += TIME_FIRST_WAIT_S - 1
    poll(link)
    assert link.sent == []  # aucun paquet reçu : on attend l'écart
    link.offset = 100442
    poll(link)
    assert link.sent == [{"type": "set_time"}]
    second = _worker(Config(monitor_interval=0, node_time_sync=True), lambda: (True, "x"))
    second["link"].offset = None
    second["poll"](second["link"])
    second["now"] += TIME_FIRST_WAIT_S
    second["poll"](second["link"])
    assert second["link"].sent == [{"type": "set_time"}]  # délai écoulé : envoi sans écart connu


def test_worker_logs_failed_push(caplog):
    box = _worker(Config(monitor_interval=0, node_time_sync=True), lambda: (True, "x"))
    box["link"].result = {"ok": False, "error": "BLE"}
    box["poll"](box["link"])
    box["now"] += TIME_SETTLE_S
    box["poll"](box["link"])
    assert "[heure] échec du réglage : BLE" in caplog.text


def test_worker_default_gate_reads_configured_status(tmp_path, monkeypatch):
    path = tmp_path / "status.json"
    path.write_text(_status(confidence="UNKNOWN"))
    monkeypatch.setattr(ts, "ntp_synced", lambda run=None: True)
    box = _worker(Config(monitor_interval=0, node_time_sync=True,
                         timeguard_status_path=str(path)), None)
    box["now"] = NOW
    box["poll"](box["link"])
    box["now"] += TIME_SETTLE_S
    box["poll"](box["link"])
    assert box["link"].sent == []


# --- API : POST /admin/time ------------------------------------------------------------------
MAIN = "main-secret"


def _post(token, gate, body="", dispatch=None):
    seen = []

    def _dispatch(cmd):
        seen.append(cmd)
        return dispatch(cmd) if dispatch else {"ok": True, "epoch": 5, "offset_before": 100442}

    status, payload = handle_request("POST", "/admin/time", {"X-API-Token": token}, body, MAIN,
                                     _dispatch, time_gate=gate)
    return status, payload, seen


def test_admin_time_requires_main_token():
    for token in ("", "wrong"):
        status, _, seen = _post(token, lambda: (True, "x"))
        assert status == 401 and seen == []


def test_admin_time_pushes_when_gate_open_and_ignores_body_epoch():
    status, payload, seen = _post(MAIN, lambda: (True, "timeguard+ntp"), body='{"epoch": 1}')
    assert status == 200 and payload["offset_before"] == 100442
    assert seen == [{"type": "set_time"}]  # aucun epoch du client ne passe


@pytest.mark.parametrize("reason", ["timeguard:PROBABLE", "ntp:no", "timeguard:périmé"])
def test_admin_time_refused_by_gate(reason):
    status, payload, seen = _post(MAIN, lambda: (False, reason))
    assert status == 409 and seen == [] and reason in payload["error"]


def test_admin_time_without_worker_is_503():
    status, _, _ = _post(MAIN, lambda: (True, "x"),
                         dispatch=lambda c: {"ok": False, "error": "aucun worker connecté"})
    assert status == 503


def test_admin_time_absent_without_gate():
    status, _, _ = _post(MAIN, None)
    assert status == 404


# --- Config + entrypoint réel (ENV comme systemd) -------------------------------------------
def test_config_from_env():
    cfg = Config.from_env({"MBG_NODE_TIME_SYNC": "true", "MBG_NODE_TIME_INTERVAL": "7200",
                           "MBG_TIMEGUARD_STATUS": "/x", "MBG_TIMEGUARD_MAX_AGE_S": "60"})
    assert (cfg.node_time_sync, cfg.node_time_interval, cfg.timeguard_status_path,
            cfg.timeguard_max_age_s) == (True, 7200.0, "/x", 60.0)
    d = Config.from_env({})
    assert (d.node_time_sync, d.node_time_interval, d.timeguard_status_path, d.timeguard_max_age_s) == (
        False, 3600.0, ts.TIMEGUARD_STATUS, ts.TIMEGUARD_MAX_AGE_S)


class FakeSupervisor:
    last = None

    def __init__(self, config, spawn, serve=None, store=None):
        self.config, self.serve = config, serve
        FakeSupervisor.last = self

    def run(self, should_continue):
        pass


def test_main_wires_time_gate_to_api(monkeypatch, tmp_path):
    monkeypatch.setattr(signal_mod, "signal", lambda *a: None)
    monkeypatch.setattr(main_mod, "Supervisor", FakeSupervisor)
    served = {}
    monkeypatch.setattr(main_mod.api, "serve", lambda *a: served.setdefault("args", a))
    path = tmp_path / "status.json"
    path.write_text(_status(confidence="PROBABLE"))
    for key, value in {"MBG_API_TOKEN": MAIN, "MBG_MONITOR_INTERVAL": "0", "MBG_NODE_TIME_SYNC": "true",
                       "MBG_TIMEGUARD_STATUS": str(path)}.items():
        monkeypatch.setenv(key, value)
    assert main_mod.main([]) == 0
    FakeSupervisor.last.serve("SUBMIT", "RUN")
    args = served["args"]
    assert args[7]["node_time_sync"] is True
    assert args[11]() == (False, "timeguard:PROBABLE")
