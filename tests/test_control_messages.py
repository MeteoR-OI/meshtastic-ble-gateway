# SPDX-License-Identifier: AGPL-3.0-or-later
"""Réaction (emoji + reply_id) et demande de nodeinfo : paquets construits pour le firmware."""
from types import SimpleNamespace

from meshtastic.protobuf import mesh_pb2, portnums_pb2

from mbg.control import execute_command


class Iface:
    def __init__(self):
        self.sent = []
        self.data = []
        self.localNode = SimpleNamespace(
            channels=[SimpleNamespace(index=2, settings=SimpleNamespace(name="Fr_BlaBla"))],
            localConfig=SimpleNamespace(security=SimpleNamespace(public_key=b"\x07" * 32,
                                                                 private_key=b"\x09" * 32)),
        )

    def _generatePacketId(self):
        return 4242

    def _sendPacket(self, packet, dest, wantAck=False):
        self.sent.append((packet, dest, wantAck))
        return packet

    def sendText(self, text, **kw):
        return SimpleNamespace(id=31)

    def sendData(self, data, **kw):
        self.data.append((data, kw))
        return SimpleNamespace(id=77)

    def getMyNodeInfo(self):
        return {"user": {"id": "!4b53bea5", "longName": "PAM_bea5", "shortName": "PAM"}}


def test_reaction_packet_on_channel():
    iface = Iface()
    result = execute_command(iface, {"type": "reaction", "emoji": "👍", "reply_id": 7, "channel": "Fr_BlaBla"})
    assert result == {"ok": True, "detail": "réaction envoyée (canal 2)", "_packet_id": 4242, "_channel": 2}
    packet, dest, want_ack = iface.sent[0]
    assert dest == "^all" and want_ack is False
    assert packet.channel == 2 and packet.id == 4242
    assert packet.decoded.portnum == portnums_pb2.PortNum.TEXT_MESSAGE_APP
    assert packet.decoded.emoji == 1 and packet.decoded.reply_id == 7
    assert packet.decoded.payload.decode() == "👍"


def test_reaction_dm_with_ack():
    iface = Iface()
    result = execute_command(iface, {"type": "reaction", "emoji": "❤️", "reply_id": 7,
                                     "dest": "!0409d0e8", "want_ack": True})
    assert result["want_ack"] is True and result["packet_id"] == 4242
    assert iface.sent[0][1] == "!0409d0e8" and iface.sent[0][2] is True


def test_reaction_requires_fields():
    assert execute_command(Iface(), {"type": "reaction", "reply_id": 7})["ok"] is False
    assert execute_command(Iface(), {"type": "reaction", "emoji": "👍", "reply_id": "7"})["ok"] is False


def test_text_keeps_internal_packet_id():
    result = execute_command(Iface(), {"type": "text", "text": "hi", "channel": 2})
    assert result["_packet_id"] == 31 and result["_channel"] == 2 and "packet_id" not in result


def test_nodeinfo_request_sends_our_user_with_public_key_only():
    iface = Iface()
    result = execute_command(iface, {"type": "nodeinfo", "dest": "!0409d0e8"})
    assert result == {"ok": True, "detail": "nodeinfo demandée à !0409d0e8", "id": 77}
    user, kw = iface.data[0]
    assert isinstance(user, mesh_pb2.User)
    assert user.public_key == b"\x07" * 32 and user.short_name == "PAM" and user.id == "!4b53bea5"
    assert b"\x09" * 32 not in user.SerializeToString()  # jamais la clé privée sur l'air
    assert kw == {"destinationId": "!0409d0e8", "portNum": portnums_pb2.PortNum.NODEINFO_APP,
                  "wantResponse": True}


def test_nodeinfo_requires_dest():
    assert execute_command(Iface(), {"type": "nodeinfo"}) == {"ok": False, "error": "dest manquant"}
