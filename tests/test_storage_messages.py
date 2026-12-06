# SPDX-License-Identifier: AGPL-3.0-or-later
"""Table `messages` : écriture, accusés, lecture avec réactions, purge, migration pki."""
import sqlite3

from mbg import messages as m
from mbg.storage import MetricsStore

ME = 0x4B53BEA5


def _in(pid, ts, **kw):
    row = m.undecryptable_message("!a", pid, "!me", ts)
    row.update(undecryptable=False, pki=False, text="t%d" % pid, from_short="A")
    row.update(kw)
    return row


def _out(pid, ts, **kw):
    row = m.outgoing_message({"type": "text", "text": "out%d" % pid, "want_ack": True}, pid, 2,
                             my_num=ME, nodes_by_num={}, channel_names={}, now=ts)
    row.update(kw)
    return row


def test_record_read_with_reactions_and_acks(tmp_path):
    store = MetricsStore(str(tmp_path / "m.db"), clock=lambda: 1000.0)
    store.record_messages([])  # lot vide : rien
    store.record_messages([
        _in(1, 10.0, kind="channel", channel=2),
        _out(2, 20.0),
        _in(3, 30.0, emoji=True, reply_id=2, text="👍", kind="channel"),  # réaction à NOTRE message
        _in(4, 40.0, emoji=True, reply_id=999, text="🔥", kind="channel"),  # orpheline
        _in(5, 50.0, from_id="!b", kind="dm", pki=True),
        m.undecryptable_message("!c", 6, "!me", 60.0),
    ])
    store.record_messages([{"ack_update": 2, "ack": "ok"}, {"ack_update": 1, "ack": "ok"}])
    out = store.messages(0)
    assert out["undecryptable_dm"] == 1
    rows = {r["id"]: r for r in out["rows"]}
    assert [r["id"] for r in out["rows"]] == [6, 5, 4, 3, 2, 1]
    assert rows[2]["ack"] == "ok" and rows[1]["ack"] is None  # accusé : nos envois seulement
    assert rows[2]["reactions"][0]["emoji"] == "👍" and rows[3]["reply_found"] is True
    assert rows[4]["reply_found"] is False and rows[5]["pki"] is True
    assert rows[2]["want_ack"] is True and rows[1]["rx_snr"] is None
    assert set(rows[5]) >= {"id", "from", "to", "hops", "distance_km", "relay_node", "via_mqtt"}


def test_filters_limit_and_since(tmp_path):
    store = MetricsStore(str(tmp_path / "m.db"))
    store.record_messages([_in(1, 10.0, kind="channel"), _in(2, 20.0, kind="dm", from_id="!b"),
                           _in(3, 30.0, kind="dm")])
    assert [r["id"] for r in store.messages(0, kind="dm")["rows"]] == [3, 2]
    assert [r["id"] for r in store.messages(0, kind="channel")["rows"]] == [1]
    assert [r["id"] for r in store.messages(0, from_id="!b")["rows"]] == [2]
    assert [r["id"] for r in store.messages(15)["rows"]] == [3, 2]
    assert [r["id"] for r in store.messages(0, limit=1)["rows"]] == [3]


def test_reply_found_beyond_page(tmp_path):
    store = MetricsStore(str(tmp_path / "m.db"))
    store.record_messages([_in(1, 10.0), _in(2, 20.0, emoji=True, reply_id=1)])
    row = store.messages(15)["rows"][0]  # la cible est hors fenêtre, mais connue en base
    assert row["reply_found"] is True and row["reactions"] == []


def test_message_by_packet_id_and_nodeinfo_history(tmp_path):
    store = MetricsStore(str(tmp_path / "m.db"))
    row = m.undecryptable_message("!c", 6, "!me", 60.0)
    row["nodeinfo_requested"] = True
    store.record_messages([_in(1, 10.0), _in(1, 15.0, emoji=True, reply_id=1), _out(2, 20.0), row])
    assert store.message_by_packet_id(1)["ts"] == 10.0  # la réaction (même id) n'est pas une cible
    assert store.message_by_packet_id(2)["direction"] == "out"
    assert store.message_by_packet_id(404) is None
    assert store.last_nodeinfo_request("!c") == 60.0
    assert store.last_nodeinfo_request("!a") is None


def test_prune_messages_and_never_exported(tmp_path):
    now = [100.0 * 86400]
    store = MetricsStore(str(tmp_path / "m.db"), clock=lambda: now[0])
    store.record_messages([_in(1, now[0] - 8 * 86400), _in(2, now[0] - 6 * 86400)])
    store.prune_messages(7 * 86400)
    assert [r["id"] for r in store.messages(0)["rows"]] == [2]
    store.prune(1)  # la purge générique ne touche PAS aux messages (rétention propre)
    assert len(store.messages(0)["rows"]) == 1
    store.export_csv(str(tmp_path / "dump"))  # les messages ne partent jamais en CSV
    assert not (tmp_path / "dump" / "messages.csv").exists()


def test_pki_columns_migrated_on_existing_base(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE node_metrics (ts REAL, battery_level INTEGER, voltage REAL, "
                 "channel_util REAL, air_util_tx REAL, uptime INTEGER, lat REAL, lon REAL, altitude INTEGER)")
    conn.commit()
    conn.close()
    store = MetricsStore(path)
    store.record_node({"public_key": "cHVi", "private_key_loaded": True})
    node = store.latest()["node"]
    assert node["public_key"] == "cHVi" and node["private_key_loaded"] == 1
