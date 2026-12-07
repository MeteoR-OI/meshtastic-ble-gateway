# SPDX-License-Identifier: AGPL-3.0-or-later
"""/messages (jeton DÉDIÉ), /nodes, /send/reaction, /request/nodeinfo, bloc pki de /info.

Tous les jetons sont NON VIDES (piège `compare_digest("", "")`, cf. CLAUDE.md).
"""
import json

import pytest

from mbg.api import handle_request

MAIN, MSG = "main-secret", "msg-secret"


class Messages:
    def __init__(self, target=None):
        self.calls = []
        self.target = target

    def messages(self, since, kind, from_id, limit):
        self.calls.append((since, kind, from_id, limit))
        return {"rows": [], "undecryptable_dm": 0}

    def message_by_packet_id(self, pid):
        return self.target


def _req(method, path, token, body="", dispatch=None, messages=None, msg_token=MSG, **kw):
    seen = {}

    def _dispatch(cmd):
        seen["cmd"] = cmd
        return dispatch(cmd) if dispatch else {"ok": True}

    status, payload = handle_request(
        method, path, {"X-API-Token": token}, body, MAIN, _dispatch,
        messages=messages if messages is not None else Messages(), messages_token=msg_token,
        clock=lambda: 100000.0, **kw)
    return status, payload, seen.get("cmd")


def test_messages_needs_dedicated_token():
    status, payload, _ = _req("GET", "/messages", MSG)
    assert status == 200 and payload == {"rows": [], "undecryptable_dm": 0}
    assert _req("GET", "/messages", MAIN)[0] == 401  # le jeton principal NE suffit PAS
    assert _req("GET", "/messages", "")[0] == 401
    assert _req("GET", "/messages", "nope")[0] == 401


def test_dedicated_token_opens_nothing_else():
    assert _req("GET", "/health", MSG)[0] == 401
    assert _req("POST", "/send/reaction", MSG, '{"reply_id":1,"emoji":"👍","channel":0}')[0] == 401
    assert _req("GET", "/nodes", MSG)[0] == 401


def test_messages_absent_without_store_or_dedicated_token():
    # Route inexistante : on retombe sur le chemin commun (auth principale, puis 404).
    for kw in ({"msg_token": None}, {"msg_token": ""}):
        assert _req("GET", "/messages", MAIN, **kw)[0] == 404
        assert _req("GET", "/messages", MSG, **kw)[0] == 401
    status, _ = handle_request("GET", "/messages", {"X-API-Token": MAIN}, "", MAIN, None,
                               messages_token=MSG)
    assert status == 404


def test_messages_post_is_unknown():
    assert _req("POST", "/messages", MSG)[0] == 404


def test_messages_params():
    store = Messages()
    _req("GET", "/messages", MSG, messages=store)
    _req("GET", "/messages?since=5&kind=dm&from=0409d0e8&limit=10", MSG, messages=store)
    assert store.calls == [(100000.0 - 86400, "all", None, 100), (5.0, "dm", "!0409d0e8", 10)]


@pytest.mark.parametrize("query", ["since=x", "limit=0", "limit=1001", "kind=bof", "from=zz", "limit=a"])
def test_messages_bad_params(query):
    assert _req("GET", "/messages?" + query, MSG)[0] == 400


def test_nodes_via_worker():
    status, payload, cmd = _req("GET", "/nodes", MAIN, dispatch=lambda c: {"ok": True, "nodes": []})
    assert status == 200 and cmd == {"type": "nodes"} and payload["nodes"] == []
    status, _, _ = _req("GET", "/nodes", MAIN, dispatch=lambda c: {"ok": False, "error": "aucun worker"})
    assert status == 503


def test_request_nodeinfo():
    status, _, cmd = _req("POST", "/request/nodeinfo", MAIN, '{"dest":"0409d0e8"}')
    assert status == 200 and cmd == {"type": "nodeinfo", "dest": "!0409d0e8"}
    assert _req("POST", "/request/nodeinfo", MAIN, "{}")[0] == 400


def _reaction(body, target=None, messages=True):
    return _req("POST", "/send/reaction", MAIN, json.dumps(body),
                messages=Messages(target) if messages else None,
                **({} if messages else {"msg_token": None}))


def test_reaction_explicit_dest_or_channel():
    status, _, cmd = _reaction({"reply_id": 7, "emoji": "👍", "dest": "0409d0e8", "want_ack": True})
    assert status == 200
    assert cmd == {"type": "reaction", "reply_id": 7, "emoji": "👍", "dest": "!0409d0e8",
                   "channel": 0, "want_ack": True}
    cmd = _reaction({"reply_id": 7, "emoji": "👍", "channel": "Fr_BlaBla"})[2]
    assert cmd["dest"] is None and cmd["channel"] == "Fr_BlaBla"


def test_reaction_target_resolution():
    dm_in = {"kind": "dm", "direction": "in", "from": "!0409d0e8", "to": "!me", "channel": 0}
    dm_out = {"kind": "dm", "direction": "out", "from": "!me", "to": "!aaaa0001", "channel": 0}
    chan = {"kind": "channel", "direction": "in", "from": "!x", "to": "^all", "channel": 2}
    assert _reaction({"reply_id": 7, "emoji": "👍"}, dm_in)[2]["dest"] == "!0409d0e8"
    assert _reaction({"reply_id": 7, "emoji": "👍"}, dm_out)[2]["dest"] == "!aaaa0001"
    cmd = _reaction({"reply_id": 7, "emoji": "👍"}, chan)[2]
    assert cmd["dest"] is None and cmd["channel"] == 2


@pytest.mark.parametrize("body", [
    {"reply_id": 0, "emoji": "👍"}, {"reply_id": True, "emoji": "👍"}, {"reply_id": 2**32, "emoji": "👍"},
    {"reply_id": 7}, {"reply_id": 7, "emoji": ""}, {"reply_id": 7, "emoji": "x" * 17},
    {"reply_id": 7, "emoji": "👍", "dest": "zz"},
    {"reply_id": 7, "emoji": "👍"},  # cible inconnue et ni dest ni channel
])
def test_reaction_rejected(body):
    assert _reaction(body)[0] == 400


def test_reaction_without_message_store_needs_explicit_target():
    assert _reaction({"reply_id": 7, "emoji": "👍"}, messages=False)[0] == 400
    assert _reaction({"reply_id": 7, "emoji": "👍", "channel": 0}, messages=False)[0] == 200


def test_reaction_worker_error_status():
    status, _, _ = _req("POST", "/send/reaction", MAIN, '{"reply_id":7,"emoji":"👍","channel":0}',
                        dispatch=lambda c: {"ok": False, "error": "aucun worker"})
    assert status == 503


class Metrics:
    def __init__(self, node):
        self.node = node

    def latest(self):
        return {"node": self.node}


def test_info_pki_block():
    status, payload, _ = _req("GET", "/info", MAIN,
                              metrics=Metrics({"public_key": "cHVi", "private_key_loaded": 1}))
    assert status == 200 and payload["pki"] == {"public_key": "cHVi", "private_key_loaded": True}
    payload = _req("GET", "/info", MAIN)[1]
    assert payload["pki"] == {"public_key": None, "private_key_loaded": None}
