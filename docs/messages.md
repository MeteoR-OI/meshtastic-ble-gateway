# Messages : DM, canaux, réactions, table des nœuds (v0.10)

mbg garde les messages texte reçus et envoyés (DM et canaux), les réactions, et expose la table
des nœuds avec leurs clés publiques. **Sans couper le lien BLE, sans clé côté mbg.**

## Pourquoi aucune clé n'est nécessaire

Le nœud déchiffre lui-même les DM qui lui sont adressés (PKI), dès qu'il connaît la clé publique
de l'expéditeur, et les remet en clair par BLE (`decoded.text`, `pkiEncrypted=true`). mbg n'a qu'à
les garder. Si le nœud ignore la clé de l'expéditeur, il ne peut pas déchiffrer, et mbg non plus :
mbg le signale (`undecryptable`) et demande alors un nodeinfo à l'expéditeur, pour que le DM suivant
soit lisible.

La clé privée du nœud est chargée par meshtastic au démarrage de chaque connexion. mbg n'en fait
**aucune copie** et n'expose que sa présence (`/info` → `pki.private_key_loaded`). Elle n'apparaît
ni dans les journaux, ni dans l'API, ni dans SQLite.

## Activation

```ini
Environment=MBG_MESSAGES_ENABLED=true
Environment=MBG_MESSAGES_TOKEN=<jeton différent de MBG_API_TOKEN>
```

- `GET /messages` exige le **jeton dédié** (`X-API-Token: $MBG_MESSAGES_TOKEN`). Le jeton
  principal y reçoit `401`, et le jeton dédié n'ouvre aucune autre route.
- Sans jeton dédié (ou s'il est égal au jeton principal), les messages sont gardés mais
  `/messages` n'existe pas (`404`).
- Conservation : `MBG_MESSAGES_RETENTION_DAYS` (défaut 7 j), purge dure. Les messages ne partent
  jamais dans l'export CSV. Le journal ne contient que des métadonnées, jamais le texte, ni reçu ni envoyé.

## `GET /messages`

`?since=<epoch>` (défaut : 24 h) `&kind=dm|channel|all` `&from=!xxxxxxxx` `&limit=1..1000`
(défaut 100). Plus récents d'abord.

```json
{"rows": [
  {"id": 2271560481, "ts": 1765025096.4, "rx_time": 1765025096, "direction": "in",
   "kind": "dm", "channel": 0, "channel_name": null,
   "from": "!0409d0e8", "from_short": "PAM2", "from_long": "PAM2 test", "to": "!4b53bea5",
   "text": "Test DM PAM2 -> PAM", "pki": true, "undecryptable": false,
   "reply_id": null, "emoji": false, "reply_found": null, "nodeinfo_requested": false,
   "rx_snr": 6.25, "rx_rssi": -71, "hop_start": 3, "hop_limit": 3, "hops": 0,
   "via_mqtt": false, "relay_node": 232, "want_ack": true, "ack": null,
   "distance_km": 1.3, "sender_position_time": 1765024200,
   "reactions": [{"id": 99, "ts": 1765025120.0, "from": "!4b53bea5", "from_short": "PAM",
                  "emoji": "👍", "direction": "out"}]}
 ],
 "undecryptable_dm": 0}
```

| Champ | Sens |
|---|---|
| `id` | id du paquet Meshtastic (cible des réactions) |
| `ts` / `rx_time` | réception par mbg / horodatage du nœud |
| `direction` | `in` reçu, `out` envoyé par mbg (`/send/text`, `/send/reaction`) |
| `kind` | `dm` (adressé au nœud, ou DM envoyé) / `channel` (diffusion) |
| `pki` | DM reçu chiffré de bout en bout (déchiffré par le nœud) ; `null` pour un envoi (choix du firmware) |
| `undecryptable` | DM vu chiffré sur le flux MQTT, jamais remis en clair (`text: null`) |
| `emoji` / `reply_id` / `reply_found` | réaction (ou réponse) au message `reply_id` ; `reply_found` : cible connue en base |
| `reactions` | réactions rattachées à ce message dans la page |
| `hops` | `hop_start − hop_limit` ; `null` si le firmware ne donne pas `hop_start` |
| `relay_node` | dernier octet de l'id du nœud relais (tel que le firmware le donne) |
| `channel_name` | nom du canal pour un message de canal ; `null` pour un DM |
| `ack` | nos envois avec `want_ack` : `ok`, `nak:<raison>`, `timeout` |
| `distance_km` | voir ci-dessous |

**Distance** : haversine (R = 6371,0088 km) entre la position du nœud local et la **dernière
position connue** de l'expéditeur dans la table des nœuds, au moment de la réception. Ce n'est
pas la longueur du trajet radio, et la position de l'expéditeur peut être ancienne ou arrondie
(`sender_position_time` permet d'en juger). `null` si l'une des deux positions manque.

**Réactions** : une réaction est un message `emoji` dont `reply_id` vaut l'`id` du message visé.
Les messages envoyés par mbg sont gardés pour rattacher les réactions qu'ils reçoivent. Une
réaction à un message absent de la base (avant activation, purgé) reste listée avec
`reply_found: false`.

## Routes associées (jeton principal)

| Route | Rôle |
|---|---|
| `POST /send/reaction` | `{"reply_id": <id>, "emoji": "👍"}` ; destination/canal déduits du message visé, ou `dest`/`channel` explicites ; `want_ack` optionnel |
| `POST /request/nodeinfo` | `{"dest": "!xxxxxxxx"}` : demande au nœud distant son nom et sa clé publique |
| `GET /nodes` | table des nœuds vivante (mémoire, aucune I/O BLE) : id, noms, `public_key`, `last_heard`, `snr`, `hops_away`, position ; `local` = id + `pki` ; `503` sans worker |
| `GET /info` | + `pki: {public_key, private_key_loaded}` |

```bash
curl -H "X-API-Token: $MSG_TOKEN" "$BASE/messages?kind=dm"
curl -X POST -H "X-API-Token: $TOKEN" -d '{"reply_id": 2271560481, "emoji": "👍"}' "$BASE/send/reaction"
```

## Nodeinfo automatique

Un DM non lisible déclenche une demande de nodeinfo à son expéditeur, au plus une fois par
`MBG_NODEINFO_AUTO_MIN_S` (défaut 3600 s, `0` = off), mémorisé en base (survit aux respawns).
La détection repose sur le flux MQTT : si le firmware ne publie pas le DM illisible, rien n'est
détecté.

## Lien BLE

Aucune connexion ni relecture de config en plus. La capture se fait dans le thread de réception
(RAM, sans I/O) ; l'écriture SQLite a lieu à chaque poll (perte max au SIGKILL : un poll).
Seules écritures BLE nouvelles : `/send/reaction` et les demandes de nodeinfo, même chemin que
`/send/text`.
