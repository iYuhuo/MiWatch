#!/bin/sh
# 小米路由 → 软路由：设备连/断 Wi-Fi 事件上报（极简，只上报不判断）
# 本文件由 iwevent-call 以 `. script` 方式 source，必须立刻返回，不能同步等网络。

H='__HOST__'
P='__PORT__'
K='__KEY__'
V='__VER__'

# 只转发「设备入网/离网」这几种；MIC_DIFF / DEAUTH 是 DISASSOC 的重复（MLO 重组时会成串发），
# 全转发只会让事件管道和软路由多 fork 几次，判定结果一样。
case "$ACTION" in
	ASSOC|AUTHORIZE|DISASSOC|BLACKLISTED|DISALLOW) ;;
	*) exit 0 ;;
esac

# mesh 回程口不算终端设备。wl5/wl9 是小米常见的回程口；
# 注意别把 wl0/wl1 排除掉 —— 那是 5G / 2.4G 主网射频。
case "$DEVNAME" in
	wl5|wl9) exit 0 ;;
esac

# ── 终端地址归一化 + 校验 ──────────────────────────────
# 驱动抖动 / MLO 链路重组时 iwevent 的 $STA 会是空或全零/全 f，
# 旧版没拦，结果软路由日志里全是「非法 MAC」—— 现在在源头就丢掉。
STA=$(printf '%s' "$STA" | tr 'A-Z' 'a-z' | tr -d ' \t\r\n')
[ ${#STA} -eq 17 ] || exit 0
case "$STA" in
	*[!0-9a-f:]*) exit 0 ;;
	00:00:00:00:00:00|ff:ff:ff:ff:ff:ff) exit 0 ;;
esac
# 组播地址（首字节最低位为 1）不是终端设备；随机 MAC（本地管理位）是合法终端，不能拦
case "${STA%%:*}" in
	?[02468ace]) ;;
	*) exit 0 ;;
esac

# ── 同一 MAC 同一动作 5 秒内只发一次 ───────────────────
# 实测 DISASSOC 连发 3~5 次、ASSOC/AUTHORIZE 也成对出现，
# 全发给软路由没有意义，只是多几次 fork + 抢锁。
TS=$(date +%s 2>/dev/null)
case "$TS" in ''|*[!0-9]*) TS=0 ;; esac
DF="/tmp/mdm_ev_$(printf '%s' "$STA" | tr -d ':')_$ACTION"
if [ "$TS" -gt 0 ] && [ -f "$DF" ]; then
	OLD=$(cat "$DF" 2>/dev/null)
	case "$OLD" in ''|*[!0-9]*) OLD=0 ;; esac
	[ "$OLD" -gt 0 ] && [ $((TS - OLD)) -lt 5 ] && exit 0
fi
[ "$TS" -gt 0 ] && printf '%s' "$TS" > "$DF" 2>/dev/null

IP=''
NM=''

# 断开事件不需要 IP / 主机名（下线文案用的是软路由侧记录），
# 事件风暴时省掉两次 awk。
case "$ACTION" in
	ASSOC|AUTHORIZE)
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
		;;
esac

# 用 curl 自带的 URL 编码，保留空格、中文、&、=、% 等原始内容
NM=$(printf '%s' "$NM" | tr -d '\r\n')
EV=$(printf '%s' "$EVENT" | tr -d '\r\n')

# 后台发，2 秒超时；绝不让一次网络卡顿拖住 iwevent 管道
curl -s -m 2 -G -o /dev/null \
	--data-urlencode "k=$K" --data-urlencode "v=$V" \
	--data-urlencode "m=$STA" --data-urlencode "a=$ACTION" \
	--data-urlencode "i=$DEVNAME" --data-urlencode "ip=$IP" \
	--data-urlencode "nm=$NM" --data-urlencode "e=$EV" \
	"http://$H:$P/cgi-bin/ev" </dev/null >/dev/null 2>&1 &

exit 0
