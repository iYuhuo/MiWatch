#!/bin/sh
# 在 Linux（GNU tar）上把源码树打成 OpenWrt 可安装的 .ipk（arch=all）
# 用法： sh build_ipk.sh [源码目录] [输出目录]
# OpenWrt 24.10 的 opkg 只认「tar.gz 容器」的 ipk，ar 格式会报 Malformed
set -e

SELF_DIR=$(cd "$(dirname "$0")" && pwd)
SRC=${1:-$SELF_DIR}
OUT=${2:-$SELF_DIR}

PKG=luci-app-mi-device-monitor
VER=1.24
REL=4
ARCH=all

W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT

# ── control ───────────────────────────────────────────
mkdir -p "$W/control"
cat > "$W/control/control" <<EOF
Package: $PKG
Version: $VER-r$REL
Depends: luci-base, curl, jq
Section: luci
Priority: optional
Maintainer: luci-app-mi-device-monitor contributors
Architecture: $ARCH
Description: Xiaomi router device monitor (online/offline alerts)
 Read the online device list from the Xiaomi router web API, so WiFi
 clients behind a bypass router can still be detected. Push an alert
 with online duration to DingTalk or Bark when a device joins or leaves.
EOF

echo "/etc/config/mi-device-monitor" > "$W/control/conffiles"

cat > "$W/control/postinst" <<'EOF'
#!/bin/sh
[ -n "${IPKG_INSTROOT}" ] && exit 0
# 建事件接收用的 uhttpd 第二实例 + 生成密钥 + 迁移对账周期（幂等）
[ -x /usr/lib/mdm/setup-uhttpd.sh ] && /usr/lib/mdm/setup-uhttpd.sh
# 升级时补齐新增配置项
[ -x /etc/uci-defaults/90_luci-app-mi-device-monitor ] && /etc/uci-defaults/90_luci-app-mi-device-monitor 2>/dev/null
rm -rf /tmp/luci-indexcache* /tmp/luci-modulecache/* 2>/dev/null
/etc/init.d/rpcd reload 2>/dev/null
/etc/init.d/uhttpd restart 2>/dev/null
/etc/init.d/mi-device-monitor restart 2>/dev/null
exit 0
EOF
chmod 755 "$W/control/postinst"

# ── data ──────────────────────────────────────────────
D="$W/data"
mkdir -p "$D"

put() {  # $1 源文件  $2 目标路径  $3 权限
	mkdir -p "$D$(dirname "$2")"
	cp "$SRC/$1" "$D$2"
	chmod "$3" "$D$2"
}

put root/etc/config/mi-device-monitor                                  /etc/config/mi-device-monitor 644
put root/etc/init.d/mi-device-monitor                                  /etc/init.d/mi-device-monitor 755
put root/usr/bin/mi-device-monitor                                     /usr/bin/mi-device-monitor 755
put root/usr/share/luci/menu.d/luci-app-mi-device-monitor.json         /usr/share/luci/menu.d/luci-app-mi-device-monitor.json 644
put root/usr/share/rpcd/acl.d/luci-app-mi-device-monitor.json          /usr/share/rpcd/acl.d/luci-app-mi-device-monitor.json 644
put root/etc/uci-defaults/90_luci-app-mi-device-monitor                /etc/uci-defaults/90_luci-app-mi-device-monitor 755
put ucode/controller/mi_device_monitor.uc                              /usr/share/ucode/luci/controller/mi_device_monitor.uc 644
put ucode/template/mi-device-monitor/overview.ut                       /usr/share/ucode/luci/template/mi-device-monitor/overview.ut 644
put root/usr/lib/mdm/mdm-hook.sh.tpl                                   /usr/lib/mdm/mdm-hook.sh.tpl 644
put root/usr/lib/mdm/mdm-xiaomi-probe.sh.tpl                           /usr/lib/mdm/mdm-xiaomi-probe.sh.tpl 644
put root/usr/lib/mdm/mdm-ensure.sh                                     /usr/lib/mdm/mdm-ensure.sh 755
put root/usr/lib/mdm/setup-uhttpd.sh                                   /usr/lib/mdm/setup-uhttpd.sh 755
put root/usr/lib/mdm-www/cgi-bin/ev                                   /usr/lib/mdm-www/cgi-bin/ev 755
put root/usr/lib/mdm-www/cgi-bin/alive                                /usr/lib/mdm-www/cgi-bin/alive 755
put root/usr/lib/mdm-www/cgi-bin/cfg                                  /usr/lib/mdm-www/cgi-bin/cfg 755

# ── 组装 ──────────────────────────────────────────────
# --owner/--group/--numeric-owner：在 Windows/MSYS 上打出来的成员会带 uid 197121
# 这种本机号，装到路由器上虽然 opkg 一般会 chown 成 root，但没必要埋这个雷。
TO="--owner=0 --group=0 --numeric-owner"

(cd "$W/control" && tar $TO -czf "$W/control.tar.gz" ./control ./conffiles ./postinst)
(cd "$D" && tar $TO -czf "$W/data.tar.gz" ./etc ./usr)

echo "2.0" > "$W/debian-binary"

# 容器里的成员顺序与 opkg 期望一致：debian-binary / data.tar.gz / control.tar.gz
(cd "$W" && tar $TO -czf "$OUT/${PKG}_${VER}-r${REL}_${ARCH}.ipk" ./debian-binary ./data.tar.gz ./control.tar.gz)

echo "生成: $OUT/${PKG}_${VER}-r${REL}_${ARCH}.ipk"
ls -l "$OUT/${PKG}_${VER}-r${REL}_${ARCH}.ipk"
