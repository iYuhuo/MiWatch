#!/bin/sh
# 小米路由 → 软路由：设备连/断 Wi-Fi 事件上报（极简，只上报不判断）
# 本文件由 iwevent-call 以 `. script` 方式 source，必须立刻返回，不能同步等网络。

H='__HOST__'
P='__PORT__'
K='__KEY__'

case "$ACTION" in
	ASSOC|AUTHORIZE|DISASSOC|MIC_DIFF|BLACKLISTED|DISALLOW|DEAUTH) ;;
	*) exit 0 ;;
esac

# 终端地址为空/全零/广播时直接丢：驱动抖动或刚关联时 iwevent 的 $STA 会是空的，
# 传上去会被当成一台「不存在的设备」推上线再推下线。
case "$STA" in
	''|00:00:00:00:00:00|ff:ff:ff:ff:ff:ff|FF:FF:FF:FF:FF:FF|00:00:00:00:00:00:00:00) exit 0 ;;
esac

# mesh 回程口不算终端设备。wl5/wl9 是小米常见的回程口；
# 注意别把 wl0/wl1 排除掉 —— 那是 5G / 2.4G 主网射频。
case "$DEVNAME" in
	wl5|wl9) exit 0 ;;
esac

# 事件原文里能看出「被踢」和「自己走的」区别，这里只做透传，判断交给主程序
# （MIC_DIFF = 信号太差触发的漫游/踢下线；BLACKLISTED = 被拉黑）

IP=''
NM=''

# 主机名和 IP 优先从 DHCP 租约取（一条就够）
if [ -f /tmp/dhcp.leases ]; then
	L=$(awk -v m="$STA" '$2==m { print $3" "$4; exit }' /tmp/dhcp.leases 2>/dev/null)
	if [ -n "$L" ]; then
		IP=${L%% *}
		case "$L" in
			*" "*) NM=${L#* } ;;
			*) NM='' ;;
		esac
	fi
fi

# 租约还没出来（刚关联）就退回 ARP 表
if [ -z "$IP" ]; then
	IP=$(awk -v m="$STA" 'tolower($4)==m { print $1; exit }' /proc/net/arp 2>/dev/null)
fi

[ "$ACTION" = "DISASSOC" ] && IP=''

# URL 里不能有空格：主机名与事件原文的空格一律换成下划线
NM=$(echo "$NM" | tr ' ' '_' | tr -d '\r\n')
EV=$(echo "$EVENT" | tr ' ' '_' | tr -d '\r\n')

# 后台发，3 秒超时；绝不让一次网络卡顿拖住 iwevent 管道
curl -s -m 3 -o /dev/null "http://$H:$P/cgi-bin/ev?k=$K&m=$STA&a=$ACTION&i=$DEVNAME&ip=$IP&nm=$NM&e=$EV" </dev/null >/dev/null 2>&1 &

exit 0
