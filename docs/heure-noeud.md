# Heure du nœud (v0.11)

Un nœud sans RTC ni GPS (T114) perd l'heure à chaque reboot. Il reprend alors la première heure
entendue sur le mesh, parfois fausse, et la garde : au banc, PAM a eu **27,9 h d'avance** pendant
des semaines. mbg peut lui pousser l'heure du Pi (`set_time_only`). Le firmware la traite comme une
heure **NTP** : elle passe devant l'heure du mesh, qui ne peut plus l'écraser.

## Activation

```ini
Environment=MBG_NODE_TIME_SYNC=true
```

L'heure est envoyée en début de session (30 s après la connexion, le temps que le nœud remette les paquets reçus pendant la coupure ; au
plus 120 s sans paquet), puis toutes les `MBG_NODE_TIME_INTERVAL` s (3600 par
défaut). L'intervalle ne descend pas sous 1800 s : le firmware ignore une heure NTP reçue moins de
30 min après la précédente.

## Porte « heure du Pi fiable »

| meteor-timeguard | Envoi si… |
|---|---|
| présent (`/run/meteor-timeguard/status.json`) | `confidence = TRUSTED`, statut récent (≤ `MBG_TIMEGUARD_MAX_AGE_S`), heure ≥ `floor`, **et** `NTPSynchronized=yes` |
| absent | `NTPSynchronized=yes` |

Si timeguard est présent, il l'emporte : un statut `PROBABLE`, `UNKNOWN`, périmé ou illisible bloque
l'envoi, même avec NTP synchronisé. Une heure du Pi antérieure à la release bloque toujours. Un
échec de `timedatectl` (absent, délai de 5 s dépassé) ferme la porte ; nouvel essai 5 min plus tard,
avec un WARNING par session.

## Observer

- Journal : `[heure] nœud +100442 s → réglé` (écart mesuré avant réglage).
- `/metrics.node.clock_offset_s` : plus grand écart `rxTime − heure du Pi` sur les 15 derniers
  paquets reçus (le nœud horodate chaque réception ; un paquet n'arrive jamais avant d'être reçu,
  et ceux mis en file avant la connexion arrivent en retard). Aucune I/O BLE.

## Route manuelle

`POST /admin/time` (jeton principal). Même porte : `409` avec la raison si elle est fermée, `503`
sans worker. Le corps est ignoré : l'heure envoyée est **toujours** celle du Pi, lue au moment de
l'envoi. Réponse : `{"ok": true, "epoch": …, "offset_before": …}`.

Seule écriture : l'horloge en RAM du nœud. Pas de config, pas de reboot.
