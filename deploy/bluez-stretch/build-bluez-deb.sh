#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Construit un .deb `bluez-meshforge` (BlueZ 5.55 sous /opt) pour Raspbian 9 (Stretch).
# À exécuter DANS un conteneur arm32v7/debian:stretch-slim (voir README.md) — ABI Stretch
# garantie, zéro charge sur le Pi.
#
# Pendant strict de ../bluez-buster/, à trois différences près, toutes imposées par Stretch :
#   1. dépôts `archive.debian.org` stretch, Stretch est EOL. ⚠️ PAS de `stretch-updates` :
#      contrairement à `buster-updates`, il a été RETIRÉ de l'archive (404 sur le Packages) et
#      le laisser fait échouer `apt-get update` sous `set -e`. Seul `stretch/updates`
#      (debian-security) subsiste ;
#   2. version du paquet `5.55-1~stretch` — le .deb Buster est ININSTALLABLE sur Stretch
#      (bâti pour la glibc 2.28 de Buster ; Stretch est en glibc 2.24) ;
#   3. `dpkg-deb --build` SANS `--root-owner-group` : ce drapeau n'existe qu'à partir de
#      dpkg 1.19 (Buster) ; Stretch est en 1.18 et échoue sur `unknown option`. On construit
#      en root dans le conteneur, donc `chown -R root:root` suffit à garantir la même chose.
set -euxo pipefail
BZ=5.55
cat > /etc/apt/sources.list <<'EOF'
deb http://archive.debian.org/debian stretch main
deb http://archive.debian.org/debian-security stretch/updates main
EOF
printf 'Acquire::Check-Valid-Until "false";\n' > /etc/apt/apt.conf.d/99no-check-valid
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends build-essential wget ca-certificates xz-utils pkg-config \
  libglib2.0-dev libdbus-1-dev libudev-dev libreadline-dev
cd /tmp && wget -q https://mirrors.edge.kernel.org/pub/linux/bluetooth/bluez-$BZ.tar.xz
tar xf bluez-$BZ.tar.xz && cd bluez-$BZ
./configure --prefix=/opt/bluez-$BZ --localstatedir=/var --sysconfdir=/etc \
  --disable-systemd --disable-cups --disable-obex --disable-mesh --disable-manpages \
  --enable-client --enable-tools --enable-datafiles \
  --with-udevdir=/opt/bluez-$BZ/lib/udev --with-dbusconfdir=/opt/bluez-$BZ/etc
make -j"$(nproc)"
PKG=/tmp/pkgroot; rm -rf "$PKG"; mkdir -p "$PKG"; make install DESTDIR="$PKG"
rm -rf "$PKG/etc" "$PKG/var" "$PKG/lib"   # ne rien poser hors de /opt (pas de conffile en conflit)
mkdir -p "$PKG/etc/systemd/system/bluetooth.service.d"
cat > "$PKG/etc/systemd/system/bluetooth.service.d/override.conf" <<'EOF'
[Service]
ExecStart=
ExecStart=/opt/bluez-5.55/libexec/bluetooth/bluetoothd
EOF
mkdir -p "$PKG/DEBIAN"
cat > "$PKG/DEBIAN/control" <<EOF
Package: bluez-meshforge
Version: 5.55-1~stretch
Architecture: armhf
Maintainer: MeteoR-OI <infra@meteor-oi.re>
Depends: bluez, libc6, libglib2.0-0, libdbus-1-3, libudev1, libreadline7, libpcre3, libsystemd0, liblzma5, liblz4-1, libgcrypt20, libgpg-error0
Section: comm
Priority: optional
Description: BlueZ 5.55 (bluetoothd + bluetoothctl) sous /opt pour Raspbian Stretch
 Requis par meshtastic-ble-gateway sur Stretch (BlueZ 5.43) : bleak/meshtastic
 exigent BlueZ >= 5.55 pour les notifications GATT.
EOF
printf '#!/bin/sh\nset -e\nif [ "$1" = configure ]; then systemctl daemon-reload||true; systemctl restart bluetooth||true; fi\n' > "$PKG/DEBIAN/postinst"
printf '#!/bin/sh\nset -e\nif [ "$1" = remove ] || [ "$1" = purge ]; then systemctl daemon-reload||true; systemctl restart bluetooth||true; fi\n' > "$PKG/DEBIAN/postrm"
chmod 0755 "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/postrm"
chown -R root:root "$PKG"
dpkg-deb --build "$PKG" /out/bluez-meshforge_5.55-1~stretch_armhf.deb
sha256sum /out/bluez-meshforge_5.55-1~stretch_armhf.deb
