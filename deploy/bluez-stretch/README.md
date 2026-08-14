# BlueZ 5.55 pour Raspbian 9 (Stretch)

## Pourquoi

Raspbian **Stretch** livre **BlueZ 5.43**. `bleak`/`meshtastic` exigent **BlueZ ≥ 5.55** pour les
**notifications GATT** : en dessous, la connexion BLE s'établit **mais aucune donnée ne remonte**
(le worker se connecte puis ne reçoit jamais de paquet).

> ### ⚠️ Le `.deb` Buster n'est PAS installable ici
> `bluez-meshforge_5.55-1~buster_armhf.deb` est bâti pour la **glibc 2.28** de Buster ; Stretch
> est en **glibc 2.24**. Le raccourci « artefacts pré-compilés » de [`../bluez-buster/`](../bluez-buster/README.md)
> ne s'applique **pas** aux Stretch — d'où ce paquet distinct, versionné `5.55-1~stretch`.

Ce paquet **`bluez-meshforge`** installe **BlueZ 5.55 sous `/opt`** (`bluetoothd` + `bluetoothctl`)
**sans toucher au BlueZ système** : il pose seulement un drop-in systemd
`bluetooth.service.d/override.conf` qui bascule `bluetoothd` vers celui de 5.55. La config
(`/etc/bluetooth/main.conf`) et les appairages (`/var/lib/bluetooth`) du système sont réutilisés
tels quels (build avec `--localstatedir=/var --sysconfdir=/etc`).

Il n'y a **pas de backports** possibles : Stretch est EOL, le seul candidat apt est
`5.43-2+rpt2+deb9u2`.

## Construire le .deb (conteneur Stretch armhf)

**Ne PAS compiler sur la station** : ~40 min sous émulation, et les stations concernées ont des
SD en fin de vie. Sur une machine avec Docker + qemu :

```bash
cd deploy/bluez-stretch && mkdir -p out
docker run --rm --platform linux/arm/v7 \
  -v "$PWD/build-bluez-deb.sh:/b.sh" -v "$PWD/out:/out" \
  arm32v7/debian:stretch-slim bash /b.sh
# -> out/bluez-meshforge_5.55-1~stretch_armhf.deb
```

## Installer sur le Pi Stretch

Transférer en base64 via la chaîne VPN puis **vérifier le sha256 AVANT d'installer** :

```bash
sha256sum bluez-meshforge_5.55-1~stretch_armhf.deb   # comparer à la valeur côté build
sudo dpkg -i bluez-meshforge_*.deb   # glob : GitHub renomme ~ -> . ; apt-get install -f si deps manquantes
bluetoothctl --version               # doit afficher 5.55
```

`bluetoothctl` 5.55 est dans `/opt/bluez-5.55/bin` → le service `mbg` doit l'avoir dans son
`PATH` (bleak lit `bluetoothctl --version` du PATH, il vérifie le **binaire**, pas le daemon) :

```ini
Environment=PATH=/opt/bluez-5.55/bin:/usr/local/bin:/usr/bin:/bin
```

> 💡 **Symptôme qui doit disparaître** : sous 5.43, `bluetoothctl` boucle sur
> `Waiting to connect to bluetoothd...` + `GLib-CRITICAL` en non-interactif. **S'il persiste
> après l'installation, ne pas continuer** — la bascule du daemon n'a pas pris.

## Rollback

```bash
sudo dpkg -r bluez-meshforge   # revient au bluetoothd 5.43 système (postrm relance bluetooth)
```
