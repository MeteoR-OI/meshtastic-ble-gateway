# SPDX-License-Identifier: AGPL-3.0-or-later
"""Capture des messages texte dans le chemin radio, envois gardés, accusés, DM illisibles."""
import base64
import logging
from types import SimpleNamespace

from mbg.node import MeshtasticNodeLink

ME = 0x4B53BEA5
PAM2 = 0x0409D0E8
PRIVATE = bytes(range(200, 232))  # clé privée repère : ne doit JAMAIS sortir


class MsgIface:
    def __init__(self, address=None, private=PRIVATE):
        security = SimpleNamespace(public_key=b"\x07" * 32, private_key=private)
        self.localNode = SimpleNamespace(
            localConfig=SimpleNamespace(security=security),
            channels=[SimpleNamespace(index=2, settings=SimpleNamespace(name="Fr_BlaBla"))],
            moduleConfig=None,
        )
        self.nodesByNum = {
            ME: {"num": ME, "user": {"id": "!4b53bea5", "shortName": "PAM", "longName": "PAM_bea5"}},
            PAM2: {"num": PAM2, "lastHeard": 10, "user": {"id": "!0409d0e8", "shortName": "PAM2"}},
        }

    def getMyNodeInfo(self):
        return {"num": ME, "user": {"id": "!4b53bea5", "longName": "PAM_bea5"},
                "position": {"latitude": -21.0, "longitude": 55.5}}


class FakeTimer:
    def __init__(self, delay, fn):
        self.fn = fn
        self.cancelled = False
        self.daemon = False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


def _link(capture=True, executor=None, iface=None):
    link = MeshtasticNodeLink(
        "addr", lambda m: None, interface_factory=lambda a: iface or MsgIface(),
        subscribe=lambda h, t: None, unsubscribe=lambda h, t: None,
        executor=executor or (lambda i, c: {"ok": True, "_packet_id": 55, "_channel": 2}),
        timer_factory=FakeTimer, capture_messages=capture, clock=lambda: 100.0,
    )
    link.open()
    return link


def _text(**over):
    pkt = {"from": PAM2, "to": ME, "id": 7, "pkiEncrypted": True,
           "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "Test DM PAM2 -> PAM"}}
    pkt.update(over)
    return pkt


def test_dm_is_captured_and_text_never_logged(caplog):
    link = _link()
    with caplog.at_level(logging.INFO):
        link._handler_receive(packet=_text())
        link._handler_receive(packet={"from": PAM2, "id": 8, "decoded": {"portnum": "POSITION_APP"}})
    rows = link.drain_messages()
    assert len(rows) == 1 and rows[0]["text"] == "Test DM PAM2 -> PAM" and rows[0]["pki"] is True
    assert rows[0]["from_short"] == "PAM2" and rows[0]["ts"] == 100.0
    assert "Test DM" not in caplog.text and "[message] dm de !0409d0e8" in caplog.text
    assert link.drain_messages() == []


def test_reaction_logged_as_such(caplog):
    link = _link()
    with caplog.at_level(logging.INFO):
        link._handler_receive(packet=_text(to=0xFFFFFFFF, channel=2,
                                           decoded={"portnum": "TEXT_MESSAGE_APP", "text": "👍",
                                                    "replyId": 3, "emoji": 1}))
    row = link.drain_messages()[0]
    assert row["emoji"] is True and row["channel_name"] == "Fr_BlaBla"
    assert "réaction channel" in caplog.text and "👍" not in caplog.text


def test_capture_off_keeps_nothing():
    link = _link(capture=False)
    link._handler_receive(packet=_text())
    link.on_uplink(b"x")
    assert link.drain_messages() == []


def test_malformed_text_packet_never_raises(caplog):
    link = _link()
    link._handler_receive(packet=_text(rxSnr=object(), decoded={"portnum": "TEXT_MESSAGE_APP", "payload": object()}))
    assert link.drain_messages() == [] and "paquet texte ignoré" in caplog.text


def test_outgoing_text_and_reaction_kept_and_internal_keys_stripped():
    link = _link()
    result = link.send({"type": "text", "text": "hi", "channel": 2})
    assert result == {"ok": True}  # _packet_id/_channel internes retirés de la réponse API
    link.send({"type": "reaction", "emoji": "👍", "reply_id": 7, "dest": "!0409d0e8"})
    rows = link.drain_messages()
    assert [r["direction"] for r in rows] == ["out", "out"]
    assert rows[0]["packet_id"] == 55 and rows[0]["channel"] == 2 and rows[0]["text"] == "hi"
    assert rows[1]["emoji"] is True and rows[1]["reply_id"] == 7


def test_failed_or_other_commands_not_kept():
    link = _link(executor=lambda i, c: {"ok": False, "error": "x"})
    link.send({"type": "text", "text": "hi"})
    link2 = _link()
    link2.send({"type": "telemetry"})
    assert link.drain_messages() == [] and link2.drain_messages() == []


def test_outgoing_kept_failure_is_swallowed(caplog):
    link = _link()
    link._iface.getMyNodeInfo = None  # lecture locale cassée après l'envoi
    assert link.send({"type": "text", "text": "hi"}) == {"ok": True}
    assert "envoi non gardé" in caplog.text


def test_ack_and_timeout_recorded_for_kept_messages():
    link = _link(executor=lambda i, c: {"ok": True, "packet_id": c["pid"], "_packet_id": c["pid"]})
    link.send({"type": "text", "text": "a", "want_ack": True, "pid": 1})
    link.send({"type": "text", "text": "b", "want_ack": True, "pid": 2})
    link.send({"type": "text", "text": "c", "want_ack": True, "pid": 3})
    link._handler_receive(packet={"from": PAM2, "decoded": {"portnum": "ROUTING_APP", "requestId": 1}})
    link._handler_receive(packet={"from": PAM2, "decoded": {
        "portnum": "ROUTING_APP", "requestId": 2, "routing": {"errorReason": "NO_RESPONSE"}}})
    link._ack_timeout(3, "x")
    events = [e for e in link.drain_messages() if "ack_update" in e]
    assert events == [{"ack_update": 1, "ack": "ok"}, {"ack_update": 2, "ack": "nak:NO_RESPONSE"},
                      {"ack_update": 3, "ack": "timeout"}]


def test_ack_without_capture_pushes_nothing():
    link = _link(capture=False, executor=lambda i, c: {"ok": True, "packet_id": 1})
    link.send({"type": "text", "text": "a", "want_ack": True})
    link.send({"type": "text", "text": "b", "want_ack": True})
    link._handler_receive(packet={"from": PAM2, "decoded": {"portnum": "ROUTING_APP", "requestId": 1}})
    link._pending_acks[2] = ("x", FakeTimer(0, None))
    link._ack_timeout(2, "x")
    assert link.drain_messages() == []


def _envelope(src, dst, pid):
    from meshtastic.protobuf import mqtt_pb2

    env = mqtt_pb2.ServiceEnvelope()
    setattr(env.packet, "from", src)
    env.packet.to = dst
    env.packet.id = pid
    env.packet.encrypted = b"\x01"
    return env.SerializeToString()


def test_undecryptable_dm_detected_from_uplink(caplog):
    link = _link()
    link.on_uplink(_envelope(PAM2, ME, 11))  # jamais remis en clair
    link.on_uplink(_envelope(PAM2, ME, 7))
    link._handler_receive(packet=_text())  # id 7 remis en clair par le nœud
    link.on_uplink(_envelope(PAM2, 0xFFFFFFFF, 12))  # diffusion : hors sujet
    rows = link.expire_undecryptable(1000.0)
    assert [(r["from_id"], r["packet_id"], r["undecryptable"]) for r in rows] == [("!0409d0e8", 11, True)]
    assert rows[0]["to_id"] == "!4b53bea5"
    assert "DM chiffré non lisible de !0409d0e8" in caplog.text


def test_on_uplink_never_raises(caplog):
    link = _link()
    link._iface.getMyNodeInfo = None
    link.on_uplink(b"x")
    assert "en-tête uplink ignoré" in caplog.text
    closed = MeshtasticNodeLink("a", lambda m: None, capture_messages=True)
    closed.on_uplink(b"x")  # pas encore ouvert : ignoré


def test_nodes_snapshot_and_pki_never_expose_private_key():
    link = _link()
    snap = link.send({"type": "nodes"})
    assert snap["ok"] is True and snap["local"]["id"] == "!4b53bea5"
    assert snap["local"]["private_key_loaded"] is True
    assert snap["local"]["public_key"] == base64.b64encode(b"\x07" * 32).decode()
    assert {n["id"] for n in snap["nodes"]} == {"!4b53bea5", "!0409d0e8"}
    dump = repr(snap) + repr(link.read_metrics())
    assert base64.b64encode(PRIVATE).decode() not in dump and PRIVATE.hex() not in dump
    assert repr(PRIVATE)[2:-1] not in dump


def test_read_metrics_carries_pki_status():
    node = _link().read_metrics()["node"]
    assert node["private_key_loaded"] is True and node["public_key"]
    bare = _link(iface=MsgIface(private=b""))
    assert bare.read_metrics()["node"]["private_key_loaded"] is False


def test_local_echo_text_not_kept():
    link = _link()
    link._handler_receive(packet=_text(**{"from": ME}))
    assert link.drain_messages() == []


def test_private_key_never_reaches_sqlite(tmp_path):
    from mbg.storage import MetricsStore

    link = _link()
    link._handler_receive(packet=_text())
    data = link.read_metrics()
    store = MetricsStore(str(tmp_path / "m.db"))
    store.record_node(data["node"], data["position"])
    store.record_messages(link.drain_messages())
    import sqlite3

    conn = sqlite3.connect(str(tmp_path / "m.db"))
    dump = "\n".join(conn.iterdump())
    conn.close()
    assert base64.b64encode(PRIVATE).decode() not in dump and PRIVATE.hex() not in dump
    assert base64.b64encode(b"\x07" * 32).decode() in dump  # la clé PUBLIQUE, elle, est gardée
