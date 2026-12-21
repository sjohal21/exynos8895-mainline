#!/bin/sh
# Build the shannon ModemManager plugin on the phone, against the source of
# the installed ModemManager, and install it next to the packaged plugins.
#   tools/modemmanager/build-plugin.sh          (on the PC: copies and builds)
# The daemon's object layouts depend on its build options: they have to be
# the distribution's (QMI, MBIM, QRTR, suspend/resume through elogind).
set -e
cd "$(dirname "$0")"
VER=${VER:-1.24.2}
PH=${PH:-ssh root@172.16.42.1}
SRC=${SRC:-$HOME/.cache/dream2lte/ModemManager-$VER}
[ -d "$SRC" ] || git clone -q --depth 1 --branch "$VER" \
	https://gitlab.freedesktop.org/mobile-broadband/ModemManager.git "$SRC"
tar -C "$SRC" --exclude=.git -czf - . | $PH 'rm -rf /root/build/mm && mkdir -p /root/build/mm && tar -C /root/build/mm -xzf -'
tar -czf - shannon | $PH 'tar -C /root/build/mm/src/plugins -xzf -'
$PH sh -s <<'REMOTE'
set -e
cd /root/build/mm
# register the plugin before the plugin list is built
awk '/^builtin_plugins = \[\]/ { print "plugins += {\x27plugin-shannon\x27: {\n  \x27plugin\x27: true,\n  \x27module\x27: {\x27sources\x27: files(\x27shannon/mm-shannond.c\x27, \x27shannon/mm-sms-shannon.c\x27, \x27shannon/mm-bearer-shannon.c\x27, \x27shannon/mm-broadband-modem-shannon.c\x27, \x27shannon/mm-plugin-shannon.c\x27), \x27include_directories\x27: plugins_incs, \x27c_args\x27: \x27-DMM_MODULE_NAME=\"shannon\"\x27},\n}}\n" } { print }' \
	src/plugins/meson.build > m && mv m src/plugins/meson.build
meson setup build --prefix=/usr --buildtype=plain \
	-Dqmi=true -Dmbim=true -Dqrtr=true \
	-Dsystemd_suspend_resume=true -Dsystemd_journal=false \
	-Dsystemdsystemunitdir=no -Dpolkit=permissive \
	-Dintrospection=false -Dvapi=false -Dman=false -Dtests=false \
	-Dexamples=false -Dbash_completion=false >/dev/null
ninja -C build src/plugins/libmm-plugin-shannon.so
install -m 755 build/src/plugins/libmm-plugin-shannon.so /usr/lib/ModemManager/
echo installed /usr/lib/ModemManager/libmm-plugin-shannon.so
REMOTE
