# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mickaël Hoareau — MeteoR-OI
"""Traduction d'une commande (dict) en action meshtastic sur l'interface BLE.

Exécuté DANS le worker (il détient l'`iface`). Une commande = envoi de texte,
envoi de télémétrie, ou admin (réglage curaté du node). Ne lève JAMAIS : toute
erreur devient `{"ok": False, "error": ...}` pour ne pas tuer le worker. NB : un
write sur lien mort GÈLE (pas une exception) → le worker cesse de battre → le
superviseur le SIGKILL (comportement voulu de l'isolation).
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, Tuple


def _coerce_int(value: Any) -> int:
    return int(value)


def _coerce_role(value: Any) -> int:
    """Rôle device : accepte un entier ou un nom (ex. "ROUTER")."""
    if isinstance(value, int) or (isinstance(value, str) and value.lstrip("-").isdigit()):
        return int(value)
    from meshtastic import config_pb2

    return config_pb2.Config.DeviceConfig.Role.Value(str(value).upper())


def _coerce_gps_mode(value: Any) -> int:
    if isinstance(value, int) or (isinstance(value, str) and value.lstrip("-").isdigit()):
        return int(value)
    from meshtastic import config_pb2

    return config_pb2.Config.PositionConfig.GpsMode.Value(str(value).upper())


# Réglages admin autorisés : nom -> (attribut config, section, champ, coercion).
# Extensible : ajouter une entrée suffit.
ADMIN_SETTINGS: Dict[str, Tuple[str, str, str, Callable[[Any], Any]]] = {
    "role": ("localConfig", "device", "role", _coerce_role),
    "position_broadcast_secs": ("localConfig", "position", "position_broadcast_secs", _coerce_int),
    "gps_mode": ("localConfig", "position", "gps_mode", _coerce_gps_mode),
    "device_update_interval": ("moduleConfig", "telemetry", "device_update_interval", _coerce_int),
}


def _resolve_channel(iface, channel: Any) -> int:
    """Résout un canal en index : entier direct, ou nom via la config du node."""
    if isinstance(channel, int):
        return channel
    if isinstance(channel, str) and channel.isdigit():
        return int(channel)
    for ch in iface.localNode.channels:
        if ch.settings.name == channel:
            return ch.index
    raise ValueError(f"canal inconnu: {channel}")


def _send_text(iface, command: Dict[str, Any]) -> Dict[str, Any]:
    text = command.get("text")
    if not text:
        return {"ok": False, "error": "texte manquant"}
    channel_index = _resolve_channel(iface, command.get("channel", 0))
    kwargs: Dict[str, Any] = {"channelIndex": channel_index}
    dest = command.get("dest")
    if dest:
        kwargs["destinationId"] = dest
    want_ack = bool(command.get("want_ack"))
    if want_ack:
        kwargs["wantAck"] = True  # demande l'ACK au firmware ; corrélé côté node (receive)
    packet = iface.sendText(text, **kwargs)
    result: Dict[str, Any] = {"ok": True, "detail": f"texte envoyé (canal {channel_index})"}
    # Internes (retirés par node.send avant la réponse API) : servent à garder le message envoyé.
    result["_packet_id"] = getattr(packet, "id", None)
    result["_channel"] = channel_index
    if want_ack:
        # L'ACK n'est PAS fiable via onResponse (cassé en meshtastic BLE 2.7.10) : on
        # remonte l'id du paquet, le node corrèle le ROUTING_APP entrant (voir node.py).
        result["want_ack"] = True
        result["packet_id"] = getattr(packet, "id", None)
    return result


def _send_position(iface, command: Dict[str, Any]) -> Dict[str, Any]:
    """Force une diffusion de position.

    PIÈGE : `sendPosition()` sans coordonnées émet 0,0 ET « the device will notice this
    packet and use it to set its notion of local position » → ça écraserait la position
    FIXE du node. On fournit donc TOUJOURS des coordonnées : override explicite
    `{lat, lon, alt}`, sinon la position fixe LUE sur le node (jamais 0,0 par défaut).
    """
    lat = command.get("lat")
    lon = command.get("lon")
    alt = command.get("alt")
    if lat is None or lon is None:  # pas d'override complet -> on lit la position du node
        pos = (iface.getMyNodeInfo() or {}).get("position") or {}
        lat = pos.get("latitude") if lat is None else lat
        lon = pos.get("longitude") if lon is None else lon
        if alt is None:
            alt = pos.get("altitude")
    if lat is None or lon is None:
        return {"ok": False, "error": "position inconnue (ni payload ni node) — refus d'émettre 0,0"}
    kwargs: Dict[str, Any] = {"channelIndex": 0}
    if alt is not None:
        kwargs["altitude"] = int(alt)
    packet = iface.sendPosition(float(lat), float(lon), **kwargs)
    return {"ok": True, "detail": f"position émise ({lat},{lon})", "id": getattr(packet, "id", None)}


def _send_telemetry(iface, command: Dict[str, Any]) -> Dict[str, Any]:
    """Télémétrie : diffusion du node local, OU **requête** vers un node distant si `dest`.

    Avec `dest`, on interroge ce node (`wantResponse`) : il répondra via le mesh (sa
    télémétrie remontera en `[uplink]` MQTT). Sans `dest`, diffusion locale (comportement V0.2).
    """
    dest = command.get("dest")
    if not dest:
        iface.sendTelemetry()
        return {"ok": True, "detail": "télémétrie envoyée"}
    channel_index = _resolve_channel(iface, command.get("channel", 0))
    iface.sendTelemetry(destinationId=dest, wantResponse=True, channelIndex=channel_index)
    return {"ok": True, "detail": f"télémétrie demandée à {dest} (wantResponse)"}


def _request_position(iface, command: Dict[str, Any]) -> Dict[str, Any]:
    """Demande à un node **distant** de renvoyer sa position (`wantResponse` vers `dest`).

    On transmet notre position fixe (lue sur le node) plutôt que 0,0 — par cohérence avec
    l'anti-piège de `/send/position` ; de toute façon le paquet est **dirigé** vers `dest`,
    donc notre node n'adopte pas cette position. La réponse du node distant remonte en `[uplink]`.
    """
    dest = command.get("dest")
    if not dest:
        return {"ok": False, "error": "dest manquant (node distant à interroger)"}
    channel_index = _resolve_channel(iface, command.get("channel", 0))
    pos = (iface.getMyNodeInfo() or {}).get("position") or {}
    lat = pos.get("latitude") or 0.0
    lon = pos.get("longitude") or 0.0
    packet = iface.sendPosition(
        float(lat), float(lon), destinationId=dest, wantResponse=True, channelIndex=channel_index
    )
    return {"ok": True, "detail": f"position demandée à {dest} (wantResponse)", "id": getattr(packet, "id", None)}


EMOJI_MAX_BYTES = 16  # une réaction = un emoji (éventuellement composé), pas un texte


def _send_reaction(iface, command: Dict[str, Any]) -> Dict[str, Any]:
    """Réaction (emoji) sur un message : `Data.emoji=1` + `reply_id` + texte = l'emoji.

    meshtastic-python ne sait pas poser `emoji` : on construit le paquet comme `sendData` et on
    passe par `_sendPacket` (API interne, stable en 2.7.x). DM -> le firmware choisit la PKI.
    """
    from meshtastic import BROADCAST_ADDR
    from meshtastic.protobuf import mesh_pb2, portnums_pb2

    emoji = command.get("emoji")
    reply_id = command.get("reply_id")
    if not emoji or not isinstance(reply_id, int):
        return {"ok": False, "error": "emoji et reply_id requis"}
    channel_index = _resolve_channel(iface, command.get("channel", 0))
    packet = mesh_pb2.MeshPacket()
    packet.channel = channel_index
    packet.decoded.payload = emoji.encode("utf-8")
    packet.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    packet.decoded.reply_id = reply_id
    packet.decoded.emoji = 1
    packet.id = iface._generatePacketId()
    want_ack = bool(command.get("want_ack"))
    sent = iface._sendPacket(packet, command.get("dest") or BROADCAST_ADDR, wantAck=want_ack)
    result: Dict[str, Any] = {"ok": True, "detail": f"réaction envoyée (canal {channel_index})",
                              "_packet_id": getattr(sent, "id", None), "_channel": channel_index}
    if want_ack:
        result["want_ack"] = True
        result["packet_id"] = getattr(sent, "id", None)
    return result


def _request_nodeinfo(iface, command: Dict[str, Any]) -> Dict[str, Any]:
    """Envoie notre `User` (avec notre clé publique) en NODEINFO_APP `wantResponse` vers `dest` :
    le nœud distant répond avec le sien -> NodeDB (nom, clé publique) à jour, sans coupure."""
    from meshtastic.protobuf import mesh_pb2, portnums_pb2

    dest = command.get("dest")
    if not dest:
        return {"ok": False, "error": "dest manquant"}
    me = (iface.getMyNodeInfo() or {}).get("user") or {}
    security = iface.localNode.localConfig.security
    user = mesh_pb2.User(
        id=me.get("id", ""), long_name=me.get("longName", ""), short_name=me.get("shortName", ""),
        public_key=bytes(security.public_key),
    )
    packet = iface.sendData(user, destinationId=dest, portNum=portnums_pb2.PortNum.NODEINFO_APP,
                            wantResponse=True)
    return {"ok": True, "detail": f"nodeinfo demandée à {dest}", "id": getattr(packet, "id", None)}


def _set_time(iface, now: Callable[[], float]) -> Dict[str, Any]:
    """Pousse l'heure du Pi au nœud (`set_time_only`, qualité NTP côté firmware). L'heure est lue
    ICI, à l'exécution : jamais une valeur venue de la commande (API comprise)."""
    epoch = int(now())
    iface.localNode.setTime(epoch)
    return {"ok": True, "epoch": epoch, "detail": "heure du nœud réglée"}


def _apply_admin(iface, setting: Any, value: Any) -> Dict[str, Any]:
    spec = ADMIN_SETTINGS.get(setting)
    if spec is None:
        return {"ok": False, "error": f"réglage admin inconnu: {setting}"}
    config_attr, section, field, coerce = spec
    coerced = coerce(value)
    node = iface.localNode
    section_obj = getattr(getattr(node, config_attr), section)
    setattr(section_obj, field, coerced)
    node.writeConfig(section)
    return {"ok": True, "detail": f"{setting}={coerced}"}


def execute_command(iface, command: Dict[str, Any], now: Callable[[], float] = time.time) -> Dict[str, Any]:
    """Exécute une commande. Ne lève jamais (erreur -> dict {ok: False, error})."""
    try:
        ctype = command.get("type")
        if ctype == "text":
            return _send_text(iface, command)
        if ctype == "telemetry":
            return _send_telemetry(iface, command)
        if ctype == "position":
            return _send_position(iface, command)
        if ctype == "request_position":
            return _request_position(iface, command)
        if ctype == "reaction":
            return _send_reaction(iface, command)
        if ctype == "nodeinfo":
            return _request_nodeinfo(iface, command)
        if ctype == "set_time":
            return _set_time(iface, now)
        if ctype == "admin":
            return _apply_admin(iface, command.get("setting"), command.get("value"))
        return {"ok": False, "error": f"type de commande inconnu: {ctype}"}
    except Exception as exc:  # noqa: BLE001 — jamais tuer le worker sur une commande
        return {"ok": False, "error": str(exc)}
