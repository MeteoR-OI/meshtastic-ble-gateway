# SPDX-License-Identifier: AGPL-3.0-or-later
"""Câblage des messages (v0.10) : config ENV, session, proxy, worker, superviseur, entrypoint."""
import logging
import signal as signal_mod

import pytest

import mbg.__main__ as main_mod
from fakes import FakeCounter, FakeNodeLink, FakeProxyMessage, FakePublisher
from mbg.config import Config
from mbg.proxy import Proxy
from mbg.session import run_one_session
from mbg.supervisor import Supervisor
from mbg.worker import _worker_body


def test_config_from_env():
    cfg = Config.from_env({"MBG_MESSAGES_ENABLED": "true", "MBG_MESSAGES_TOKEN": "m",
                           "MBG_MESSAGES_RETENTION_DAYS": "3", "MBG_NODEINFO_AUTO_MIN_S": "0"})
    assert (cfg.messages_enabled, cfg.messages_token, cfg.messages_retention_days,
            cfg.nodeinfo_auto_min_s) == (True, "m", 3.0, 0.0)
    default = Config.from_env({})
    assert (default.messages_enabled, default.messages_token, default.messages_retention_days,
            default.nodeinfo_auto_min_s) == (False, None, 7.0, 3600.0)


# --- Proxy : observateur du payload -------------------------------------------------------
def test_proxy_observer_sees_payload_and_never_blocks_relay(caplog):
    pub = FakePublisher()
    proxy = Proxy(pub)
    seen = []
    proxy.observer = seen.append
    proxy.on_proxy_message(FakeProxyMessage(data=b"abc"))
    assert seen == [b"abc"] and pub.published

    def boom(data):
        raise RuntimeError("x")

    proxy.observer = boom
    proxy.on_proxy_message(FakeProxyMessage(data=b"def"))
    assert len(pub.published) == 2 and "observateur uplink ignoré" in caplog.text


# --- Session : tic messages à chaque poll + flush final ------------------------------------
class MsgLink(FakeNodeLink):
    def on_uplink(self, data):
        pass


def _session(messages_poll, polls=2):
    box = {}

    def nf(addr, cb, on_lost):
        box["link"] = MsgLink(addr, cb)
        return box["link"]

    count = {"n": 0}

    def sleep_(s):
        count["n"] += 1
        if count["n"] >= polls:
            box["link"].alive = False

    proxies = []
    import mbg.session as session_mod
    real_proxy = session_mod.Proxy

    def spy_proxy(pub):
        proxies.append(real_proxy(pub))
        return proxies[-1]

    session_mod.Proxy = spy_proxy
    try:
        run_one_session(Config(poll_interval=0.5), lambda: FakePublisher(), nf, lambda: None,
                        lambda: True, sleep=sleep_, messages_poll=messages_poll)
    finally:
        session_mod.Proxy = real_proxy
    return box["link"], proxies[0]


def test_session_polls_messages_each_tick_and_at_exit():
    calls = []
    link, proxy = _session(lambda link, final=False: calls.append(final))
    assert calls == [False, False, True]
    assert proxy.observer == link.on_uplink


def test_session_final_messages_flush_failure_is_swallowed(caplog):
    def poll(link, final=False):
        if final:
            raise RuntimeError("disque plein")

    _session(poll, polls=1)
    assert "flush des messages ignoré" in caplog.text


# --- Worker : tampon -> base, DM illisibles, nodeinfo auto bornée --------------------------
class WLink:
    def __init__(self, addr, on_proxy, on_lost, capture_messages=False):
        self.capture = capture_messages
        self.sent = []
        self.expired = []
        self.drained = [{"text": "x"}]

    def drain_messages(self):
        out, self.drained = self.drained, []
        return out

    def expire_undecryptable(self, now):
        out, self.expired = self.expired, []
        return out

    def send(self, cmd):
        self.sent.append(cmd)
        return {"ok": True, "detail": "nodeinfo demandée"}


class WStore:
    def __init__(self, path):
        self.recorded = []
        self.last = {}

    def record_messages(self, events):
        self.recorded.append(events)

    def last_nodeinfo_request(self, from_id):
        return self.last.get(from_id)


def _worker(config):
    box = {}

    def session(cfg, pub_factory, nl_factory, heartbeat, cont, **kw):
        box["link"] = nl_factory("a", None, None)
        box["poll"] = kw.get("messages_poll")

    stores = []

    def store_cls(path):
        stores.append(WStore(path))
        return stores[-1]

    _worker_body(config, FakeCounter(), session=session, publisher_cls=lambda *a: None,
                 nodelink_cls=WLink, store_cls=store_cls, clock=lambda: 10000.0)
    return box, stores


def _row(from_id):
    return {"from_id": from_id, "nodeinfo_requested": False}


def test_worker_messages_off_passes_nothing():
    box, stores = _worker(Config(monitor_interval=0))
    assert box["poll"] is None and box["link"].capture is False and stores == []


def test_worker_messages_poll_records_and_requests_nodeinfo_once(caplog):
    box, stores = _worker(Config(monitor_interval=0, messages_enabled=True))
    link, store = box["link"], stores[0]
    assert link.capture is True
    store.last = {"!recent": 10000.0 - 60, "!old": 10000.0 - 7200}
    rows = [_row("!new"), _row("!new"), _row("!recent"), _row("!old")]
    link.expired = rows
    with caplog.at_level(logging.INFO):
        box["poll"](link)
    assert store.recorded[0][0] == {"text": "x"} and store.recorded[0][1:] == rows
    assert link.sent == [{"type": "nodeinfo", "dest": "!new"}, {"type": "nodeinfo", "dest": "!old"}]
    assert [r["nodeinfo_requested"] for r in rows] == [True, False, False, True]
    assert "nodeinfo auto → !new" in caplog.text


def test_worker_final_poll_never_writes_ble():
    box, stores = _worker(Config(monitor_interval=0, messages_enabled=True))
    link = box["link"]
    link.expired = [_row("!new")]
    box["poll"](link, final=True)
    assert link.sent == [] and stores[0].recorded == [[{"text": "x"}]]


def test_worker_nodeinfo_auto_disabled():
    box, _ = _worker(Config(monitor_interval=0, messages_enabled=True, nodeinfo_auto_min_s=0))
    box["link"].expired = [_row("!new")]
    box["poll"](box["link"])
    assert box["link"].sent == []


# --- Superviseur : purge dure des messages -------------------------------------------------
class PStore:
    def __init__(self):
        self.calls = []

    def prune_packets(self, s):
        self.calls.append(("packets", s))

    def prune_messages(self, s):
        self.calls.append(("messages", s))


@pytest.mark.parametrize("enabled,expected", [(True, [("messages", 3 * 86400)]), (False, [])])
def test_maintenance_prunes_messages_when_enabled(enabled, expected):
    store = PStore()
    sup = Supervisor(Config(messages_enabled=enabled, messages_retention_days=3), lambda: None,
                     sleep=lambda s: None, clock=lambda: 0.0, notify=lambda _: None, store=store)
    ticks = iter([True, False])
    sup._maintenance(lambda: next(ticks))
    assert [c for c in store.calls if c[0] == "messages"] == expected


# --- Entrypoint réel (ENV comme systemd) ---------------------------------------------------
class FakeSupervisor:
    last = None

    def __init__(self, config, spawn, serve=None, store=None):
        self.config, self.serve, self.store = config, serve, store
        FakeSupervisor.last = self

    def run(self, should_continue):
        pass


@pytest.fixture
def entry(monkeypatch):
    monkeypatch.setattr(signal_mod, "signal", lambda *a: None)
    monkeypatch.setattr(main_mod, "Supervisor", FakeSupervisor)
    monkeypatch.setattr(main_mod, "MetricsStore", lambda path, active_window=None: ("STORE", path))
    served = {}
    monkeypatch.setattr(main_mod.api, "serve", lambda *a: served.setdefault("args", a))
    for key in ("MBG_API_TOKEN", "MBG_MESSAGES_TOKEN", "MBG_MESSAGES_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MBG_MONITOR_INTERVAL", "0")
    return served


def _serve_args(served):
    FakeSupervisor.last.serve("SUBMIT", "RUN")
    return served["args"]


def test_main_wires_messages_store_and_dedicated_token(entry, monkeypatch):
    monkeypatch.setenv("MBG_API_TOKEN", "main")
    monkeypatch.setenv("MBG_MESSAGES_ENABLED", "true")
    monkeypatch.setenv("MBG_MESSAGES_TOKEN", "msg")
    assert main_mod.main([]) == 0
    args = _serve_args(entry)
    assert args[9] == FakeSupervisor.last.store and args[10] == "msg"
    assert args[7]["messages_enabled"] is True


def test_main_refuses_dedicated_token_equal_to_main(entry, monkeypatch, caplog):
    monkeypatch.setenv("MBG_API_TOKEN", "same")
    monkeypatch.setenv("MBG_MESSAGES_ENABLED", "true")
    monkeypatch.setenv("MBG_MESSAGES_TOKEN", "same")
    main_mod.main([])
    assert _serve_args(entry)[10] is None and "identique à MBG_API_TOKEN" in caplog.text


def test_main_messages_without_token_warns_and_keeps_store(entry, monkeypatch, caplog):
    monkeypatch.setenv("MBG_MESSAGES_ENABLED", "true")
    main_mod.main([])
    assert FakeSupervisor.last.store is not None and "poser MBG_MESSAGES_TOKEN" in caplog.text


def test_main_messages_off_exposes_no_store(entry, monkeypatch):
    monkeypatch.setenv("MBG_API_TOKEN", "main")
    monkeypatch.setenv("MBG_MESSAGES_TOKEN", "msg")
    main_mod.main([])
    assert _serve_args(entry)[9] is None


def test_supervisor_audit_log_never_contains_sent_text():
    from mbg.supervisor import _describe

    line = _describe({"type": "text", "text": "secret DM", "channel": 0, "dest": "!0409d0e8"})
    assert "secret" not in line and line == "texte canal=0 → !0409d0e8 (9 car.)"
    assert _describe({"type": "text", "text": "abc", "channel": 2}) == "texte canal=2 (3 car.)"
