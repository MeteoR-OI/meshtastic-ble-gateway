# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mickaël Hoareau — MeteoR-OI
"""Messages texte (DM et canaux), réactions, table des nœuds — fonctions pures.

Le nœud déchiffre lui-même les DM PKI qui lui sont adressés et les remet en clair par BLE
(`decoded.text`, `pkiEncrypted`) : aucune clé ni crypto côté mbg. Tout ici lit des dicts
déjà en mémoire (paquet décodé, NodeDB) — aucune I/O, testable sans matériel.
"""
from __future__ import annotations

import base64
import threading
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import metrics as metrics_mod

TEXT_PORTNUM = "TEXT_MESSAGE_APP"
BROADCAST_NUM = 0xFFFFFFFF
UNDECRYPTABLE_WAIT_S = 10.0  # délai laissé au nœud pour remettre en clair un DM vu chiffré
_RECENT_DECODED_MAX = 512  # (from, id) récemment remis en clair, pour ignorer un uplink tardif


def hexid(num: Optional[int]) -> Optional[str]:
    return None if num is None else "!%08x" % (num & 0xFFFFFFFF)


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _num(value: Any) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _user(nodes_by_num: Dict[int, Any], num: Optional[int]) -> Dict[str, Any]:
    return ((nodes_by_num or {}).get(num) or {}).get("user") or {}


def hops_of(packet: Dict[str, Any]) -> Optional[int]:
    """`hop_start − hop_limit` ; None si `hopStart` absent (firmware ancien). `hopLimit` omis = 0."""
    hs = _int(packet.get("hopStart"))
    if not hs:
        return None
    return hs - (_int(packet.get("hopLimit")) or 0)


def distance_km(my_position: Dict[str, Any], node: Dict[str, Any]) -> Tuple[Optional[float], Optional[int]]:
    """(distance km, horodatage de la position de l'expéditeur) — haversine, arrondi 0,1 km.

    Position locale = celle du nœud passerelle ; position distante = DERNIÈRE connue dans la NodeDB.
    """
    pos = (node or {}).get("position") or {}
    lat, lon = _num(pos.get("latitude")), _num(pos.get("longitude"))
    my_lat, my_lon = _num((my_position or {}).get("lat")), _num((my_position or {}).get("lon"))
    if None in (lat, lon, my_lat, my_lon):
        return None, None
    return round(metrics_mod._haversine_km(my_lat, my_lon, lat, lon), 1), _int(pos.get("time"))


def extract_message(
    packet: Dict[str, Any],
    *,
    my_num: Optional[int],
    nodes_by_num: Dict[int, Any],
    my_position: Dict[str, Any],
    channel_names: Dict[int, str],
    now: float,
) -> Optional[Dict[str, Any]]:
    """Ligne `messages` pour un TEXT_MESSAGE_APP reçu, ou None (autre portnum, écho local,
    destinataire tiers). Lève sur paquet malformé : l'appelant protège le chemin radio."""
    decoded = packet.get("decoded") or {}
    if decoded.get("portnum") != TEXT_PORTNUM:
        return None
    src, dst = _int(packet.get("from")), _int(packet.get("to"))
    if src is None or (my_num is not None and src == my_num):
        return None
    if dst == BROADCAST_NUM:
        kind = "channel"
    elif my_num is not None and dst == my_num:
        kind = "dm"
    else:
        return None
    text = decoded.get("text")
    if text is None:
        text = bytes(decoded.get("payload") or b"").decode("utf-8", "replace")
    channel = _int(packet.get("channel")) or 0
    sender = (nodes_by_num or {}).get(src) or {}
    user = sender.get("user") or {}
    dist, pos_time = distance_km(my_position, sender)
    return {
        "packet_id": _int(packet.get("id")),
        "ts": now,
        "rx_time": _int(packet.get("rxTime")),
        "direction": "in",
        "kind": kind,
        "channel": channel,
        "channel_name": (channel_names.get(channel) or None) if kind == "channel" else None,
        "from_id": packet.get("fromId") or hexid(src),
        "from_short": user.get("shortName"),
        "from_long": user.get("longName"),
        "to_id": "^all" if kind == "channel" else (packet.get("toId") or hexid(dst)),
        "text": text,
        "pki": bool(packet.get("pkiEncrypted")),
        "undecryptable": False,
        "reply_id": _int(decoded.get("replyId")),
        "emoji": bool(decoded.get("emoji")),
        "rx_snr": _num(packet.get("rxSnr")),
        "rx_rssi": _int(packet.get("rxRssi")),
        "hop_start": _int(packet.get("hopStart")),
        "hop_limit": _int(packet.get("hopLimit")) or 0,
        "hops": hops_of(packet),
        "via_mqtt": bool(packet.get("viaMqtt")),
        "relay_node": _int(packet.get("relayNode")),
        "want_ack": bool(packet.get("wantAck")),
        "ack": None,
        "distance_km": dist,
        "sender_position_time": pos_time,
        "nodeinfo_requested": False,
    }


def outgoing_message(
    command: Dict[str, Any],
    packet_id: Optional[int],
    channel_index: int,
    *,
    my_num: Optional[int],
    nodes_by_num: Dict[int, Any],
    channel_names: Dict[int, str],
    now: float,
) -> Dict[str, Any]:
    """Ligne `messages` pour un texte ou une réaction ENVOYÉS par mbg (cible des réactions reçues)."""
    reaction = command.get("type") == "reaction"
    dest = command.get("dest")
    user = _user(nodes_by_num, my_num)
    return {
        "packet_id": packet_id,
        "ts": now,
        "rx_time": None,
        "direction": "out",
        "kind": "dm" if dest else "channel",
        "channel": channel_index,
        "channel_name": None if dest else (channel_names.get(channel_index) or None),
        "from_id": user.get("id") or hexid(my_num),
        "from_short": user.get("shortName"),
        "from_long": user.get("longName"),
        "to_id": dest or "^all",
        "text": command.get("emoji") if reaction else command.get("text"),
        "pki": None,  # choisi par le firmware à l'émission : inconnu de mbg
        "undecryptable": False,
        "reply_id": command.get("reply_id") if reaction else None,
        "emoji": reaction,
        "rx_snr": None, "rx_rssi": None, "hop_start": None, "hop_limit": None, "hops": None,
        "via_mqtt": False, "relay_node": None,
        "want_ack": bool(command.get("want_ack")),
        "ack": None,
        "distance_km": None, "sender_position_time": None,
        "nodeinfo_requested": False,
    }


def undecryptable_message(from_id: str, packet_id: int, my_id: Optional[str], now: float) -> Dict[str, Any]:
    """Ligne pour un DM vu chiffré sur le flux MQTT et jamais remis en clair par le nœud."""
    row = dict.fromkeys(
        ("rx_time", "channel_name", "from_short", "from_long", "text", "reply_id", "rx_snr",
         "rx_rssi", "hop_start", "hop_limit", "hops", "relay_node", "ack", "distance_km",
         "sender_position_time")
    )
    row.update(
        packet_id=packet_id, ts=now, direction="in", kind="dm", channel=0, from_id=from_id,
        to_id=my_id, pki=True, undecryptable=True, emoji=False, via_mqtt=False, want_ack=False,
        nodeinfo_requested=False,
    )
    return row


def encrypted_dm_header(data: bytes, my_num: Optional[int]) -> Optional[Tuple[str, int]]:
    """(!from, id) si `data` est un ServiceEnvelope portant un paquet CHIFFRÉ adressé au nœud.

    Lecture de l'en-tête en clair uniquement (comme `proxy._envelope_header`), sans clé. None sinon.
    """
    if my_num is None:
        return None
    try:
        from meshtastic.protobuf import mqtt_pb2

        env = mqtt_pb2.ServiceEnvelope()
        env.ParseFromString(data)
        pkt = env.packet
        src = getattr(pkt, "from")
        if pkt.to != my_num or src == my_num or pkt.WhichOneof("payload_variant") != "encrypted":
            return None
        return hexid(src), pkt.id
    except Exception:  # noqa: BLE001 — best-effort, jamais bloquant
        return None


class UndecryptableTracker:
    """Corrèle les DM vus chiffrés (flux MQTT) avec leur remise en clair (flux BLE).

    Un DM vu chiffré et non remis en clair au bout de `wait_s` est déclaré non déchiffrable
    (le nœud ignorait la clé publique de l'expéditeur). L'ordre d'arrivée des deux flux n'est
    pas garanti : on retient aussi les derniers (from, id) remis en clair.
    """

    def __init__(self, wait_s: float = UNDECRYPTABLE_WAIT_S) -> None:
        self._wait_s = wait_s
        self._pending: Dict[Tuple[str, int], float] = {}
        self._decoded: "OrderedDict[Tuple[str, int], None]" = OrderedDict()
        self._lock = threading.Lock()  # thread pubsub (seen_*) vs boucle de poll (expire)

    def seen_encrypted(self, key: Tuple[str, int], now: float) -> None:
        with self._lock:
            if key not in self._decoded:
                self._pending.setdefault(key, now + self._wait_s)

    def seen_decoded(self, key: Tuple[str, int]) -> None:
        with self._lock:
            self._pending.pop(key, None)
            self._decoded[key] = None
            if len(self._decoded) > _RECENT_DECODED_MAX:
                self._decoded.popitem(last=False)

    def expire(self, now: float) -> List[Tuple[str, int]]:
        with self._lock:
            due = [k for k, deadline in self._pending.items() if deadline <= now]
            for key in due:
                del self._pending[key]
        return due


def channel_names(channels: Iterable[Any]) -> Dict[int, str]:
    """{index: nom} depuis `localNode.channels` (nom vide = canal primaire par défaut -> absent)."""
    out: Dict[int, str] = {}
    for ch in channels or ():
        name = getattr(getattr(ch, "settings", None), "name", "")
        if name:
            out[ch.index] = name
    return out


def pki_status(security: Any) -> Dict[str, Any]:
    """Clé publique du nœud (base64) + présence de la clé privée. **Jamais la clé privée.**

    La clé privée est déjà chargée par meshtastic au `want_config` ; on n'en fait aucune copie,
    on ne mesure que sa longueur (32 octets attendus).
    """
    if security is None:
        return {"public_key": None, "private_key_loaded": None}
    public = bytes(getattr(security, "public_key", b"") or b"")
    return {
        "public_key": base64.b64encode(public).decode() if public else None,
        "private_key_loaded": len(getattr(security, "private_key", b"") or b"") == 32,
    }


def nodes_table(nodes_by_num: Dict[int, Any], my_num: Optional[int]) -> List[Dict[str, Any]]:
    """Table des nœuds vivante (NodeDB en mémoire) pour `GET /nodes`. Clés publiques incluses
    (elles ne sont pas secrètes : le firmware les diffuse dans les NODEINFO)."""
    out = []
    for num, node in (nodes_by_num or {}).items():
        user = node.get("user") or {}
        pos = node.get("position") or {}
        out.append({
            "id": user.get("id") or hexid(num),
            "num": num,
            "short_name": user.get("shortName"),
            "long_name": user.get("longName"),
            "hw_model": user.get("hwModel"),
            "public_key": user.get("publicKey") or None,
            "last_heard": node.get("lastHeard"),
            "snr": node.get("snr"),
            "hops_away": node.get("hopsAway"),
            "lat": pos.get("latitude"),
            "lon": pos.get("longitude"),
            "is_local": num == my_num,
        })
    out.sort(key=lambda n: -(n["last_heard"] or 0))
    return out


def attach_reactions(rows: List[Dict[str, Any]], targets: Iterable[int]) -> List[Dict[str, Any]]:
    """Rattache chaque réaction (`emoji` + `reply_id`) au message visé présent dans `rows`.

    `targets` = ids de paquets connus en base (au-delà de la page) : `reply_found` en dépend.
    """
    known = set(targets)
    by_id = {r["id"]: r for r in rows if r.get("id") is not None and not r.get("emoji")}
    for r in rows:
        r.setdefault("reactions", [])
        r["reply_found"] = None if r.get("reply_id") is None else r["reply_id"] in known
    for r in rows:
        target = by_id.get(r.get("reply_id")) if r.get("emoji") else None
        if target is not None:
            target["reactions"].append({
                "id": r["id"], "ts": r["ts"], "from": r["from"], "from_short": r["from_short"],
                "emoji": r["text"], "direction": r["direction"],
            })
    return rows
