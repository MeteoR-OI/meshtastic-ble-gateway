# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mickaël Hoareau — MeteoR-OI
"""Heure du nœud (v0.11) : porte « heure du Pi fiable » + mesure de l'écart du nœud.

Le nœud (T114 sans RTC) reprend au boot l'heure du mesh, parfois fausse, et la garde. mbg lui
pousse l'heure du Pi (`set_time_only` = qualité NTP côté firmware) SEULEMENT si la porte l'autorise :
- timeguard présent → il l'emporte : TRUSTED, statut récent, heure ≥ plancher, ET NTP synchronisé ;
- timeguard absent → NTP synchronisé suffit.
Tout doute (lecture impossible, timeout) ferme la porte.
"""
from __future__ import annotations

import calendar
import json
import subprocess
import time
from typing import Callable, Iterable, Optional, Tuple

TIMEGUARD_STATUS = "/run/meteor-timeguard/status.json"
TIMEGUARD_MAX_AGE_S = 7200.0  # timeguard réécrit son statut toutes les heures
FUTURE_SLACK_S = 300.0  # statut daté dans le futur au-delà : incohérent
BUILD_FLOOR = calendar.timegm((2026, 12, 1, 0, 0, 0))  # heure du Pi antérieure : forcément fausse
NODE_TIME_MIN_INTERVAL_S = 1800.0  # le firmware ignore un réglage NTP < 30 min après le précédent
TIMEDATECTL_TIMEOUT_S = 5.0

Gate = Tuple[bool, str]


def read_status(path: str, opener: Callable = open) -> Optional[str]:
    """Contenu du statut timeguard ; None si absent (timeguard non installé) ; '' si illisible."""
    try:
        with opener(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return None
    except OSError:
        return ""


def ntp_synced(run: Callable = subprocess.run) -> bool:
    """`NTPSynchronized` en direct (repli `timedatectl status` pour systemd < 240). Doute = False."""
    try:
        out = run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True,
                  text=True, timeout=TIMEDATECTL_TIMEOUT_S)
        if out.returncode == 0:
            return out.stdout.strip().lower() == "yes"
        out = run(["timedatectl", "status"], capture_output=True, text=True,
                  timeout=TIMEDATECTL_TIMEOUT_S)
        return any(line.strip().lower() in ("ntp synchronized: yes", "system clock synchronized: yes")
                   for line in out.stdout.splitlines())
    except Exception:  # noqa: BLE001 — timedatectl absent, timeout : porte fermée
        return False


def _parse_generated_at(value) -> float:
    return calendar.timegm(time.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")) - _tz_offset(value[19:])


def _tz_offset(tz: str) -> int:
    sign = -1 if tz.startswith("-") else 1
    digits = tz.lstrip("+-").replace(":", "")
    return sign * (int(digits[:2]) * 3600 + int(digits[2:4]) * 60) if digits else 0


def trust_gate(status: Optional[str], ntp: bool, now: float,
               max_age: float = TIMEGUARD_MAX_AGE_S) -> Gate:
    """(autorisé, raison). `status` = contenu de status.json, None si timeguard absent."""
    if now < BUILD_FLOOR:
        return False, "heure du Pi antérieure à la release"
    if status is not None:
        try:
            data = json.loads(status)
            confidence = data["confidence"]
            age = now - _parse_generated_at(data["generated_at"])
            floor = float(data.get("floor") or 0)
        except (ValueError, KeyError, TypeError):
            return False, "timeguard:illisible"
        if confidence != "TRUSTED":
            return False, "timeguard:%s" % confidence
        if age > max_age or age < -FUTURE_SLACK_S:
            return False, "timeguard:périmé"
        if now < floor:
            return False, "heure du Pi sous le plancher timeguard"
    if not ntp:
        return False, "ntp:no"
    return True, "timeguard+ntp" if status is not None else "ntp (sans timeguard)"


def check(path: str = TIMEGUARD_STATUS, max_age: float = TIMEGUARD_MAX_AGE_S, *,
          clock: Callable[[], float] = time.time, opener: Callable = open,
          run: Callable = subprocess.run) -> Gate:
    """Porte complète, frontières OS injectables."""
    return trust_gate(read_status(path, opener), ntp_synced(run), clock(), max_age)


def node_offset(samples: Iterable[float]) -> Optional[int]:
    """Écart du nœud (s) = MAX de `rxTime − heure Pi` ; None sans échantillon. Le délai de remise
    n'est jamais négatif, et les paquets mis en file avant la connexion arrivent en retard : le
    plus grand écart est le plus proche du vrai (une médiane donnait −41 s au lieu de 0 au banc)."""
    values = list(samples)
    return round(max(values)) if values else None
