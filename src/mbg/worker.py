# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Mickaël Hoareau — MeteoR-OI
"""Worker : le sous-processus jetable qui fait le BLE.

Il tourne UNE session (`run_one_session`) et sort en `os._exit` — DUR, pour ne
jamais appeler le `close()` meshtastic qui gèle sur lien mort. Sortie du worker →
le superviseur respawn. Émet un heartbeat (compteur partagé) à chaque poll et
exécute les commandes downlink reçues via les queues.
"""
from __future__ import annotations

import logging
import os
import queue
import signal
import time
from typing import Callable, Optional

from . import metrics as metrics_mod
from . import timesync
from .config import Config
from .link_tuner import tune_link
from .mqtt_publisher import PahoPublisher
from .node import MeshtasticNodeLink
from .session import run_one_session
from .storage import MetricsStore
from .traceroute import TracerouteCoordinator
from .traceroute_scheduler import TracerouteScheduler

log = logging.getLogger("mbg.worker")

EXIT_RESPAWN = 0  # code de sortie : rien d'anormal, le parent respawn
TIME_RETRY_S = 300.0  # porte d'heure fermée : nouvel essai après ce délai
TIME_SETTLE_S = 30.0  # 1er envoi : laisser le nœud vider sa file (paquets reçus pendant la coupure)
TIME_FIRST_WAIT_S = 120.0  # 1er envoi de session : attendre l'écart mesuré (journal), au plus ce délai


class QueueCommandChannel:
    """Vue worker des queues de commandes (drain) / résultats (reply)."""

    def __init__(self, cmd_q, res_q) -> None:
        self._cmd_q = cmd_q
        self._res_q = res_q

    def drain(self):
        out = []
        while True:
            try:
                out.append(self._cmd_q.get_nowait())
            except queue.Empty:
                return out

    def reply(self, cmd_id, result) -> None:
        self._res_q.put({"id": cmd_id, **result})


def _worker_body(
    config: Config,
    beat_counter,
    commands=None,
    *,
    session: Callable = run_one_session,
    publisher_cls=PahoPublisher,
    nodelink_cls=MeshtasticNodeLink,
    store_cls=MetricsStore,
    tuner: Callable[[Config], bool] = tune_link,
    clock: Callable[[], float] = time.time,
    coordinator_cls=TracerouteCoordinator,
    scheduler_cls=TracerouteScheduler,
    time_gate: Optional[Callable[[], tuple]] = None,
) -> int:
    """Logique testable du worker (sans os._exit / signaux)."""

    def heartbeat() -> None:
        with beat_counter.get_lock():
            beat_counter.value += 1

    def publisher_factory():
        return publisher_cls(
            config.broker_host, config.broker_port, config.broker_username, config.broker_password
        )

    def nodelink_factory(address, on_proxy, on_lost):
        if config.messages_enabled:
            return nodelink_cls(address, on_proxy, on_lost, capture_messages=True)
        return nodelink_cls(address, on_proxy, on_lost)

    # Store partagé (WAL) : monitoring, traceroute et/ou messages.
    store = None
    if config.monitor_interval > 0 or config.traceroute_active or config.messages_enabled:
        store = store_cls(config.db_path)

    messages_poll = None
    if config.messages_enabled:
        def messages_poll(link, final=False):
            """Tampon des messages -> base, à chaque poll. Hors fin de session : DM illisibles
            expirés + demande de nodeinfo automatique à leur expéditeur (write BLE, bornée)."""
            events = link.drain_messages()
            if not final:
                now = clock()
                asked = set()
                for row in link.expire_undecryptable(now):
                    events.append(row)
                    if row["from_id"] not in asked and _nodeinfo_due(row["from_id"], now):
                        asked.add(row["from_id"])
                        row["nodeinfo_requested"] = True
                        result = link.send({"type": "nodeinfo", "dest": row["from_id"]})
                        log.info("[message] nodeinfo auto → %s : %s", row["from_id"],
                                 result.get("detail") or result.get("error"))
            store.record_messages(events)

        def _nodeinfo_due(from_id, now):
            if config.nodeinfo_auto_min_s <= 0:
                return False
            last = store.last_nodeinfo_request(from_id)
            return last is None or now - last >= config.nodeinfo_auto_min_s

    time_poll = None
    if config.node_time_sync:
        if time_gate is None:
            def time_gate():
                return timesync.check(config.timeguard_status_path, config.timeguard_max_age_s)
        interval = max(config.node_time_interval, timesync.NODE_TIME_MIN_INTERVAL_S)
        state = {"next": 0.0, "warned": False, "start": None}

        def time_poll(link):
            """Début de session puis toutes les `interval` s : heure du Pi → nœud, si la porte l'autorise."""
            now = clock()
            if state["start"] is None:
                state["start"] = now
            if now < state["next"]:
                return
            if state["next"] == 0.0:  # 1er envoi : écart mesuré sur des paquets frais, pas la file
                age = now - state["start"]
                if age < TIME_SETTLE_S or (link.clock_offset() is None and age < TIME_FIRST_WAIT_S):
                    return
            ok, reason = time_gate()
            if not ok:
                state["next"] = now + TIME_RETRY_S
                if not state["warned"]:  # une fois par session
                    state["warned"] = True
                    log.warning("[heure] nœud non réglé : heure du Pi non fiable (%s)", reason)
                return
            state["next"] = now + interval
            result = link.send({"type": "set_time"})
            if not result.get("ok"):
                log.warning("[heure] échec du réglage : %s", result.get("error"))

    monitor = None
    flush = None
    if config.monitor_interval > 0:
        # Fenêtre "voisin actif" (V0.8.2) : constante par session (dépend de la config).
        active_window = metrics_mod.resolve_active_window(
            config.monitor_interval, config.neighbor_active_secs
        )

        def flush(link):
            """Vide les compteurs de paquets vers la base (RAM + INSERT ; aucune I/O BLE).

            Passé aussi à la session, qui l'appelle au décrochage — sans quoi une session plus
            courte que `monitor_interval` perdrait tous ses comptages (cf. session). Les deux
            compteurs (par nœud ET par saut) se vident ensemble, sur la même population.
            """
            store.record_packets(link.drain_packet_counts())
            store.record_packet_hops(link.drain_packet_hop_counts())

        def monitor(link):
            if config.force_telemetry:
                link.send({"type": "telemetry"})  # mesure fraîche (write BLE, peut geler->SIGKILL)
            # `now` = horloge murale (comparée au lastHeard unix des voisins) pour ne relever
            # que les voisins ACTIFS ; le filtre s'applique à l'extraction (cf. read_metrics).
            data = link.read_metrics(now=clock(), active_window=active_window)
            store.record_node(data["node"], data["position"])
            # Merge dans le registre persistant (survit aux reconnexions ; PORTÉE v2).
            store.upsert_neighbors(data["neighbors"])
            # Noms affichables (bloc `nodes` de /packets) : NodeDB déjà lue, aucune op BLE en plus.
            store.upsert_node_names(data["node_names"])
            # Compteurs de paquets : hérite gratuitement de l'early-sample + de la cadence.
            flush(link)

    # Stabilisation du lien BLE (V0.5) : opt-in via ble_supervision_timeout_ms > 0.
    tune = None
    if config.ble_supervision_timeout_ms > 0:
        def tune():
            tuner(config)

    # Traceroute : coordinateur (endpoint + planificateur) monté sur l'interface vivante.
    traceroute_setup = None
    if config.traceroute_active:
        def traceroute_setup(link, publisher):
            coordinator = coordinator_cls(
                send_fn=link.send_traceroute,
                publish_fn=publisher.publish,
                store=store,
                id_of=link.node_id_of,
                gateway_id_fn=link.gateway_id,
                topic=config.traceroute_topic,
                clock=clock,
            )
            scheduler = None
            if config.traceroute_enabled:  # planificateur opt-in (l'endpoint marche sans)
                scheduler = scheduler_cls(
                    config, store,
                    nodes_fn=link.nodes,
                    my_num_fn=link.my_num,
                    chanutil_fn=lambda: (store.latest().get("node") or {}).get("channel_util"),
                    clock=clock,
                )
            return coordinator, scheduler

    try:
        session(
            config, publisher_factory, nodelink_factory, heartbeat, lambda: True,
            commands=commands, monitor=monitor, flush=flush, tune=tune,
            traceroute_setup=traceroute_setup,
            **({"messages_poll": messages_poll} if messages_poll is not None else {}),
            **({"time_poll": time_poll} if time_poll is not None else {}),
        )
    except Exception as exc:  # noqa: BLE001 — toute panne = fin de session, le parent respawn
        log.warning("session worker interrompue : %s", exc)
    return EXIT_RESPAWN


def run_worker(config, counter, cmd_q, res_q) -> None:  # pragma: no cover — frontière process/OS
    """Point d'entrée du sous-processus. Sort en os._exit (jamais de close() qui gèle)."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s [worker] %(message)s"
    )
    signal.signal(signal.SIGTERM, lambda *_: os._exit(EXIT_RESPAWN))
    commands = QueueCommandChannel(cmd_q, res_q)
    os._exit(_worker_body(config, counter, commands))
