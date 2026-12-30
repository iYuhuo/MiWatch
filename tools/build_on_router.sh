#!/bin/sh
# 在路由器上用 tar 现场组装 1.10 的 ipk（避开 Windows Python tarfile 打包导致 opkg segfault 的问题）
set -e

S=${1:-/tmp/stage}
cd "$S"

# ── 1) payload ────────────────────────────────────────
rm -rf rootfs
mkdir -p rootfs/etc/config rootfs/etc/init.d rootfs/etc/uci-defaults \
	rootfs/usr/bin rootfs/usr/lib/mdm rootfs/usr/lib/mdm-www/cgi-bin \
	rootfs/usr/share/luci/menu.d rootfs/usr/share/rpcd/acl.d \
	rootfs/usr/share/ucode/luci/controller \
	rootfs/usr/share/ucode/luci/template/mi-device-monitor

cp src/root/etc/config/mi-device-monitor                rootfs/etc/config/
cp src/root/etc/init.d/mi-device-monitor                rootfs/etc/init.d/
cp src/root/etc/uci-defaults/90_luci-app-mi-device-monitor rootfs/etc/uci-defaults/
cp src/root/usr/bin/mi-device-monitor                   rootfs/usr/bin/
cp src/root/usr/lib/mdm/mdm-hook.sh.tpl                 rootfs/usr/lib/mdm/
cp src/root/usr/lib/mdm/mdm-xiaomi-probe.sh.tpl         rootfs/usr/lib/mdm/
cp src/root/usr/lib/mdm/mdm-ensure.sh                  rootfs/usr/lib/mdm/
cp src/root/usr/lib/mdm/setup-uhttpd.sh                 rootfs/usr/lib/mdm/
cp src/root/usr/lib/mdm-www/cgi-bin/ev                  rootfs/usr/lib/mdm-www/cgi-bin/
cp src/root/usr/lib/mdm-www/cgi-bin/alive               rootfs/usr/lib/mdm-www/cgi-bin/
cp src/root/usr/lib/mdm-www/cgi-bin/cfg                 rootfs/usr/lib/mdm-www/cgi-bin/
cp src/root/usr/share/luci/menu.d/luci-app-mi-device-monitor.json rootfs/usr/share/luci/menu.d/
cp src/root/usr/share/rpcd/acl.d/luci-app-mi-device-monitor.json  rootfs/usr/share/rpcd/acl.d/
cp src/ucode/controller/mi_device_monitor.uc            rootfs/usr/share/ucode/luci/controller/
cp src/ucode/template/mi-device-monitor/overview.ut     rootfs/usr/share/ucode/luci/template/mi-device-monitor/

chmod 755 rootfs/usr/bin/mi-device-monitor \
	rootfs/etc/init.d/mi-device-monitor \
	rootfs/etc/uci-defaults/90_luci-app-mi-device-monitor \
	rootfs/usr/lib/mdm/setup-uhttpd.sh \
	rootfs/usr/lib/mdm/mdm-ensure.sh \
	rootfs/usr/lib/mdm-www/cgi-bin/ev \
	rootfs/usr/lib/mdm-www/cgi-bin/alive \
	rootfs/usr/lib/mdm-www/cgi-bin/cfg
chmod 644 rootfs/etc/config/mi-device-monitor \
	rootfs/usr/lib/mdm/mdm-hook.sh.tpl \
	rootfs/usr/lib/mdm/mdm-xiaomi-probe.sh.tpl \
	rootfs/usr/share/luci/menu.d/luci-app-mi-device-monitor.json \
	rootfs/usr/share/rpcd/acl.d/luci-app-mi-device-monitor.json \
	rootfs/usr/share/ucode/luci/controller/mi_device_monitor.uc \
	rootfs/usr/share/ucode/luci/template/mi-device-monitor/overview.ut

# ── 2) control ────────────────────────────────────────
rm -rf control
mkdir control

SIZE=$(du -sb rootfs 2>/dev/null | awk '{print $1}')

cat > control/control <<EOF
Package: luci-app-mi-device-monitor
Version: 1.24-r4
Depends: luci-base, curl, jq
Section: luci
Priority: optional
Maintainer: luci-app-mi-device-monitor contributors
Architecture: all
Installed-Size: $SIZE
Description: Xiaomi router device monitor (online/offline alerts)
 Read the online device list from the Xiaomi router web API, so WiFi
 clients behind a bypass router can still be detected. Push an alert
 with online duration to DingTalk or Bark when a device joins or leaves.
EOF

echo "/etc/config/mi-device-monitor" > control/conffiles

cat > control/postinst <<'EOF'
#!/bin/sh
[ -n "${IPKG_INSTROOT}" ] && exit 0
# 建事件接收用的 uhttpd 第二实例 + 生成密钥 + 迁移对账周期（幂等）
[ -x /usr/lib/mdm/setup-uhttpd.sh ] && /usr/lib/mdm/setup-uhttpd.sh
# 升级时把新增配置项补进 /etc/config（uci-defaults 只在首次安装时跑，升级不会自动执行）
[ -x /etc/uci-defaults/90_luci-app-mi-device-monitor ] && /etc/uci-defaults/90_luci-app-mi-device-monitor 2>/dev/null
rm -rf /tmp/luci-indexcache* /tmp/luci-modulecache/* 2>/dev/null
/etc/init.d/rpcd reload 2>/dev/null
/etc/init.d/uhttpd restart 2>/dev/null
/etc/init.d/mi-device-monitor restart 2>/dev/null
exit 0
EOF
chmod 755 control/postinst

# ── 3) 组装 ───────────────────────────────────────────
rm -f control.tar.gz data.tar.gz debian-binary mdm-1.24.ipk

( cd control && tar -czf ../control.tar.gz . )
( cd rootfs  && tar -czf ../data.tar.gz . )
printf '2.0\n' > debian-binary

tar -czf mdm-1.24.ipk debian-binary data.tar.gz control.tar.gz

ls -l mdm-1.24.ipk
echo BUILD_OK
