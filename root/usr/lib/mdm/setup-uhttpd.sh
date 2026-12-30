#!/bin/sh
# 幂等安装脚本：建事件接收用的 uhttpd 实例、生成密钥、迁移对账周期
# 由 postinst 调用，升级时也可手工重跑

[ -n "$IPKG_INSTROOT" ] && exit 0

PORT=$(uci -q get mi-device-monitor.main.event_port 2>/dev/null)
[ -n "$PORT" ] || PORT=5199
case "$PORT" in
	''|*[!0-9]*) PORT=5199 ;;
esac
[ "$PORT" -ge 1024 ] 2>/dev/null || PORT=5199
[ "$PORT" -le 65535 ] 2>/dev/null || PORT=5199

if ! uci -q get uhttpd.mdm_event >/dev/null 2>&1; then
	uci -q set uhttpd.mdm_event=uhttpd
	uci -q set uhttpd.mdm_event.home='/usr/lib/mdm-www'
	uci -q set uhttpd.mdm_event.cgi_prefix='/cgi-bin'
	uci -q set uhttpd.mdm_event.rfc1918_filter='1'
	uci -q set uhttpd.mdm_event.max_connections='10'
	uci -q set uhttpd.mdm_event.script_timeout='10'
	uci -q set uhttpd.mdm_event.no_symlinks='1'
fi

CUR=$(uci -q get uhttpd.mdm_event.listen_http 2>/dev/null)
if [ "$CUR" != "0.0.0.0:$PORT" ]; then
	uci -q set uhttpd.mdm_event=uhttpd
	uci -q set uhttpd.mdm_event.listen_http="0.0.0.0:$PORT"
fi

KEY=$(uci -q get mi-device-monitor.main.event_key 2>/dev/null)
if [ -z "$KEY" ]; then
	KEY=$(head -c 16 /dev/urandom 2>/dev/null | md5sum 2>/dev/null | cut -c1-16)
	[ -n "$KEY" ] || KEY=$(date +%s | md5sum 2>/dev/null | cut -c1-16)
	uci -q set mi-device-monitor.main.event_key="$KEY"
fi

# 有了事件，定时轮询只做对账；老配置里是 1 分钟，迁移成 5 分钟（只迁一次）
MIG=$(uci -q get mi-device-monitor.main.ev_migrated 2>/dev/null)
if [ -z "$MIG" ]; then
	IV=$(uci -q get mi-device-monitor.main.interval 2>/dev/null)
	case "$IV" in
		''|1) uci -q set mi-device-monitor.main.interval='5' ;;
	esac
	uci -q set mi-device-monitor.main.ev_migrated='1'
fi

uci -q commit uhttpd
uci -q commit mi-device-monitor

mkdir -p /usr/lib/mdm-www/cgi-bin 2>/dev/null
chmod 755 /usr/lib/mdm-www/cgi-bin/ev 2>/dev/null

/etc/init.d/uhttpd restart >/dev/null 2>&1
exit 0
