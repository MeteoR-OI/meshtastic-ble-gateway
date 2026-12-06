# SPDX-License-Identifier: AGPL-3.0-or-later
"""Messages texte, réactions, table des nœuds : fonctions pures (aucune I/O)."""
import base64
from types import SimpleNamespace

import pytest

from mbg import messages as m

ME = 0x4B53BEA5
PAM2 = 0x0409D0E8
NODES = {
    PAM2: {
        "num": PAM2, "lastHeard": 200, "snr": 6.0, "hopsAway": 0,
        "user": {"id": "!0409d0e8", "shortName": "PAM2", "longName": "PAM2 test",
                 "hwModel": "T114", "publicKey": "cHViMg=="},
        "position": {"latitude": -21.0, "longitude": 55.5, "time": 1000},
    },
    ME: {"num": ME, "lastHeard": 300, "user": {"id": "!4b53bea5", "shortName": "PAM"}},
}
MY_POS = {"lat": -21.01, "lon": 55.5}


def _pkt(**over):
    pkt = {
        "from": PAM2, "to": ME, "id": 77, "fromId": "!0409d0e8", "toId": "!4b53bea5",
        "rxTime": 1765025096, "rxSnr": 6.25, "rxRssi": -71, "hopStart": 3, "hopLimit": 2,
        "wantAck": True, "viaMqtt": False, "relayNode": 232, "pkiEncrypted": True,
        "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "Test DM"},
    }
    pkt.update(over)
    return pkt


def _extract(pkt, my_num=ME, names=None):
    return m.extract_message(pkt, my_num=my_num, nodes_by_num=NODES, my_position=MY_POS,
                             channel_names=names or {}, now=5.0)


def test_extract_dm_keeps_every_metadata():
    row = _extract(_pkt())
    assert row == {
        "packet_id": 77, "ts": 5.0, "rx_time": 1765025096, "direction": "in", "kind": "dm",
        "channel": 0, "channel_name": None, "from_id": "!0409d0e8", "from_short": "PAM2",
        "from_long": "PAM2 test", "to_id": "!4b53bea5", "text": "Test DM", "pki": True,
        "undecryptable": False, "reply_id": None, "emoji": False, "rx_snr": 6.25, "rx_rssi": -71,
        "hop_start": 3, "hop_limit": 2, "hops": 1, "via_mqtt": False, "relay_node": 232,
        "want_ack": True, "ack": None, "distance_km": 1.1, "sender_position_time": 1000,
        "nodeinfo_requested": False,
    }


def test_extract_channel_reaction_and_defaults():
    pkt = {"from": PAM2, "to": m.BROADCAST_NUM, "id": 9, "channel": 2,
           "decoded": {"portnum": "TEXT_MESSAGE_APP", "payload": "👍".encode(), "replyId": 77, "emoji": 1}}
    row = _extract(pkt, names={2: "Fr_BlaBla"})
    assert row["kind"] == "channel" and row["to_id"] == "^all"
    assert row["channel"] == 2 and row["channel_name"] == "Fr_BlaBla"
    assert row["text"] == "👍" and row["emoji"] is True and row["reply_id"] == 77
    assert row["from_id"] == "!0409d0e8"  # repli sur `from` numérique
    assert row["pki"] is False and row["hop_limit"] == 0 and row["hops"] is None


def test_extract_ignores_other_ports_local_echo_and_third_parties():
    assert _extract(_pkt(decoded={"portnum": "POSITION_APP"})) is None
    assert _extract(_pkt(**{"from": ME})) is None  # écho local
    assert _extract(_pkt(**{"from": None})) is None
    assert _extract(_pkt(to=0x12345678)) is None  # DM entre deux tiers
    assert _extract(_pkt(), my_num=None) is None  # nœud local inconnu : pas un DM identifiable


def test_extract_without_local_identity_still_keeps_channel_messages():
    assert _extract(_pkt(to=m.BROADCAST_NUM), my_num=None)["kind"] == "channel"


def test_hops_and_distance_edge_cases():
    assert m.hops_of({"hopStart": 0}) is None
    assert m.hops_of({"hopStart": True, "hopLimit": 1}) is None
    assert m.hops_of({"hopStart": 5}) == 5
    assert m.distance_km(MY_POS, {}) == (None, None)
    assert m.distance_km({}, NODES[PAM2]) == (None, None)
    assert m.distance_km(MY_POS, {"position": {"latitude": -21.01, "longitude": 55.5}}) == (0.0, None)


def test_outgoing_text_and_reaction():
    text = m.outgoing_message({"type": "text", "text": "hi", "want_ack": True}, 5, 2,
                              my_num=ME, nodes_by_num=NODES, channel_names={2: "Fr_BlaBla"}, now=1.0)
    assert text["direction"] == "out" and text["kind"] == "channel" and text["to_id"] == "^all"
    assert text["from_id"] == "!4b53bea5" and text["from_short"] == "PAM"
    assert text["text"] == "hi" and text["emoji"] is False and text["want_ack"] is True
    assert text["channel_name"] == "Fr_BlaBla" and text["packet_id"] == 5
    reaction = m.outgoing_message({"type": "reaction", "emoji": "👍", "reply_id": 77, "dest": "!0409d0e8"},
                                  6, 0, my_num=None, nodes_by_num={}, channel_names={}, now=1.0)
    assert reaction["kind"] == "dm" and reaction["to_id"] == "!0409d0e8"
    assert reaction["text"] == "👍" and reaction["emoji"] is True and reaction["reply_id"] == 77
    assert reaction["from_id"] is None


def test_undecryptable_row():
    row = m.undecryptable_message("!0409d0e8", 12, "!4b53bea5", 3.0)
    assert row["undecryptable"] is True and row["text"] is None and row["pki"] is True
    assert row["kind"] == "dm" and row["to_id"] == "!4b53bea5" and row["packet_id"] == 12


def _envelope(src, dst, encrypted=True):
    from meshtastic.protobuf import mqtt_pb2

    env = mqtt_pb2.ServiceEnvelope()
    setattr(env.packet, "from", src)
    env.packet.to = dst
    env.packet.id = 42
    if encrypted:
        env.packet.encrypted = b"\x01\x02"
    else:
        env.packet.decoded.portnum = 1
    return env.SerializeToString()


def test_encrypted_dm_header():
    assert m.encrypted_dm_header(_envelope(PAM2, ME), ME) == ("!0409d0e8", 42)
    assert m.encrypted_dm_header(_envelope(PAM2, ME), None) is None
    assert m.encrypted_dm_header(_envelope(PAM2, 0xFFFFFFFF), ME) is None  # diffusion
    assert m.encrypted_dm_header(_envelope(ME, ME), ME) is None  # émis par nous
    assert m.encrypted_dm_header(_envelope(PAM2, ME, encrypted=False), ME) is None  # en clair
    assert m.encrypted_dm_header(b"\xff\xff garbage", ME) is None


def test_tracker_expires_only_undelivered():
    t = m.UndecryptableTracker(wait_s=10)
    t.seen_encrypted(("!a", 1), now=0)
    t.seen_encrypted(("!b", 2), now=0)
    t.seen_decoded(("!b", 2))  # remis en clair par le nœud
    t.seen_decoded(("!c", 3))
    t.seen_encrypted(("!c", 3), now=0)  # uplink arrivé APRÈS la remise en clair : ignoré
    assert t.expire(5) == []
    assert t.expire(10) == [("!a", 1)]
    assert t.expire(20) == []


def test_tracker_forgets_oldest_decoded(monkeypatch):
    monkeypatch.setattr(m, "_RECENT_DECODED_MAX", 2)
    t = m.UndecryptableTracker(wait_s=0)
    for i in range(3):
        t.seen_decoded(("!a", i))
    t.seen_encrypted(("!a", 0), now=0)  # oublié -> de nouveau suivi
    t.seen_encrypted(("!a", 2), now=0)
    assert t.expire(0) == [("!a", 0)]


def test_channel_names():
    chans = [SimpleNamespace(index=0, settings=SimpleNamespace(name="")),
             SimpleNamespace(index=2, settings=SimpleNamespace(name="Fr_BlaBla")),
             SimpleNamespace(index=3)]
    assert m.channel_names(chans) == {2: "Fr_BlaBla"}
    assert m.channel_names(None) == {}


PRIVATE = bytes(range(100, 132))


def test_pki_status_never_returns_private_key():
    sec = SimpleNamespace(public_key=b"\x01" * 32, private_key=PRIVATE)
    status = m.pki_status(sec)
    assert status == {"public_key": base64.b64encode(b"\x01" * 32).decode(), "private_key_loaded": True}
    assert base64.b64encode(PRIVATE).decode() not in repr(status) and PRIVATE.hex() not in repr(status)
    assert m.pki_status(SimpleNamespace(public_key=b"", private_key=b"")) == {
        "public_key": None, "private_key_loaded": False}
    assert m.pki_status(None) == {"public_key": None, "private_key_loaded": None}


def test_nodes_table_sorted_with_public_keys():
    table = m.nodes_table({**NODES, 5: {}}, ME)
    assert [n["id"] for n in table] == ["!4b53bea5", "!0409d0e8", "!00000005"]
    pam2 = table[1]
    assert pam2["public_key"] == "cHViMg==" and pam2["short_name"] == "PAM2" and pam2["lat"] == -21.0
    assert table[0]["is_local"] is True and pam2["is_local"] is False
    assert m.nodes_table(None, None) == []


def _row(id_, **kw):
    base = {"id": id_, "ts": 1.0, "from": "!a", "from_short": "A", "text": "x", "direction": "in",
            "reply_id": None, "emoji": False}
    base.update(kw)
    return base


def test_attach_reactions():
    rows = [_row(2, emoji=True, reply_id=1, text="👍", from_short="B"),
            _row(3, emoji=True, reply_id=99, text="🔥"),  # orpheline
            _row(4, reply_id=1),  # simple réponse
            _row(1)]
    out = m.attach_reactions(rows, targets=[1])
    target = out[3]
    assert target["reactions"] == [{"id": 2, "ts": 1.0, "from": "!a", "from_short": "B",
                                    "emoji": "👍", "direction": "in"}]
    assert out[0]["reply_found"] is True and out[1]["reply_found"] is False
    assert out[2]["reply_found"] is True and out[2]["reactions"] == []
    assert target["reply_found"] is None


@pytest.mark.parametrize("bad", [None, {}, {"decoded": None}])
def test_extract_rejects_empty(bad):
    assert m.extract_message(bad or {}, my_num=ME, nodes_by_num={}, my_position={},
                             channel_names={}, now=0) is None


def test_dm_has_no_channel_name_and_outgoing_pki_unknown():
    assert _extract(_pkt(), names={0: "Fr_Balise"})["channel_name"] is None  # index 0 d'un DM ≠ canal
    out = m.outgoing_message({"type": "text", "text": "x", "dest": "!0409d0e8"}, 1, 0, my_num=ME,
                             nodes_by_num={}, channel_names={0: "Fr_Balise"}, now=0)
    assert out["channel_name"] is None and out["pki"] is None
