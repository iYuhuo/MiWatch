#!/bin/sh
echo $$ > /tmp/mdm-probe.pid  # 供 ensure.sh 去重
# 小米路由侧探活上报（可选件）。装到小米路由的 /data/mdm/ 下，由 ensure.sh 每次开机拉起。
#
# 为什么需要它：本项目跑在旁路软路由上，小米固件做了二层隔离，软路由看不到
# WLAN 客户端的 ARP，也 ping 不通它们。而小米自己既知道「谁还连着」，又能 ping 通
# 它们 —— 所以让它在本地替软路由 ping，把「还能通」的 MAC 名单报过去：
#   1) 软路由能 ping 通 → 根本不需要这个脚本（默认就走这条）
#   2) 软路由 ping 不通 → 部署本脚本，补上这一路证据
#
# 上报格式：GET /cgi-bin/alive?k=<密钥>&m=<mac,mac,...>&n=<台数>
# 密钥与事件通道同一个（uci get mi-device-monitor.main.event_key，装 ipk 后自动生成）。
# 1.10 起顺带上报 hostapd 的实时 RSSI（r=mac~rssi,...），供快探判定「信号没了」。

H='__HOST__'
P='__PORT__'
K='__KEY__'
IV='__IV__'      # 上报间隔秒数（兜底值；运行时从软路由 /cgi-bin/cfg 拉最新的 probe_sec）
MAXPING=48       # 每轮最多的 ping 数量，防止把路由器拖死

[ -n "$IV" ] || IV=20
IV_MIN=5
IV_MAX=300
PE=1

# 从软路由拉运行参数：改了 probe_sec / probe_enable 不用重推脚本，下一拍自动生效。
# 拉不到（软路由重启/断网）就沿用当前值，绝不因此停摆。
fetch_cfg() {
	_r=$(curl -s -m 3 "http://$H:$P/cgi-bin/cfg?k=$K" </dev/null 2>/dev/null)
	[ -n "$_r" ] || return 0
	_nv=$(printf '%s\n' "$_r" | tr -d '\r' | sed -n 's/^iv=//p' | head -n 1)
	case "$_nv" in
		''|*[!0-9]*) : ;;
		*) [ "$_nv" -ge "$IV_MIN" ] 2>/dev/null && [ "$_nv" -le "$IV_MAX" ] 2>/dev/null && IV="$_nv" ;;
	esac
	_npe=$(printf '%s\n' "$_r" | tr -d '\r' | sed -n 's/^pe=//p' | head -n 1)
	case "$_npe" in 0) PE=0 ;; *) PE=1 ;; esac
}

# 真实系统指标：小米本地 HTTP API 的 cpu.load 是整数负载、temperature 恒 0，
# 靠不住；直接读 /proc 和 thermal 才准。每拍随 alive 一起上报，软路由缓存。
cpu_snap() {
	awk '/^cpu /{ t=0; for (i=2;i<=NF;i++) t+=$i; print t, $5+$6 }' /proc/stat 2>/dev/null
}
mem_used_pct() {
	awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{ if (t>0 && a!="") printf "%d", (t-a)*100/t }' /proc/meminfo 2>/dev/null
}
mem_total_mb() {
	awk '/^MemTotal:/{ printf "%d", $2/1024 }' /proc/meminfo 2>/dev/null
}
temp_c() {
	for f in /sys/class/thermal/thermal_zone0/temp /sys/class/thermal/thermal_zone1/temp; do
		v=$(cat "$f" 2>/dev/null)
		case "$v" in ''|*[!0-9]*) continue ;; esac
		case "$v" in 0) continue ;; esac
		if [ "$v" -gt 1000 ]; then echo $((v/1000)); else echo "$v"; fi
		return
	done
}

# 待探地址：/proc/net/arp 里「已关联或有近期流量」的条目。
# 不用 iw / hostapd_cli，因为小米固件常常没装这些工具；/proc/net/arp 一定有。
targets() {
	awk 'NR > 1 && $2 != "0x0" && $4 != "00:00:00:00:00:00" { print $4 "\t" $1 }' \
		/proc/net/arp 2>/dev/null | sort -u | head -n "$MAXPING"
}

# 每台终端的实时 RSSI：hostapd/驱动里就有（米家 App 的信号图标也是这份数据），
# 只是小米本地 HTTP API 不带。wl0/wl1 是 5G/2.4G 主网射频；wl5/wl9 是 mesh 回程，不算终端。
#
# Wi-Fi 7（MLO）手机是个坑：每条链路在驱动里是随机化的「链路 MAC」（9a:..），
# 而小米设备列表里是它的 MLD 地址（98:..，也就是 DHCP 租约/ARP 里那个）。
# 小米定制的 iwinfo assoclist 最后一列正好给出 MLD 地址，所以优先用它；
# 没有这一列（非小米固件）再退回 hostapd_cli，并只按链路 MAC 报。
rssi_all() {
	for ifc in wl0 wl1; do
		out=$(iwinfo "$ifc" assoclist 2>/dev/null | awk '
			length($1) == 17 && $1 ~ /^[0-9A-Fa-f:]+$/ && $4 ~ /^-?[0-9]+$/ {
				mac = tolower($1)
				id = tolower($NF)
				if (length(id) != 17 || id !~ /^[0-9a-f:]+$/) id = mac
				print id "~" $4
			}')
		if [ -z "$out" ] && command -v hostapd_cli >/dev/null 2>&1; then
			out=$(hostapd_cli -i "$ifc" all_sta 2>/dev/null | awk -v OFS='~' '
				length($0) == 17 && $0 ~ /^[0-9a-f:]+$/ { mac = tolower($0); next }
				/^signal=/ { s = $0; sub(/^signal=/, "", s); if (mac != "" && s ~ /^-?[0-9]+$/) print mac, s }
			')
		fi
		[ -n "$out" ] && printf '%s\n' "$out"
	done | awk -F'~' '
		{ v = $2 + 0; if (!($1 in best) || v > best[$1]) { best[$1] = v; line[$1] = $0 } }
		END { for (k in line) print line[k] }
	'
}

# 并发 ping，否则串行 48 台最坏要 48 秒，比上报周期还长。
# 注意必须先落到文件再读：如果把 while 接在管道后面，它在子 shell 里跑，
# 后面那个 wait 等不到这些后台 ping。
probe_all() {
	TMP=/tmp/mdm_alive.$$
	: > "$TMP"
	: > "$TMP.in"

	targets > "$TMP.in" 2>/dev/null

	while IFS="$(printf '\t')" read -r mac ip; do
		[ -n "$ip" ] || continue
		(
			if ping -c 1 -W 1 "$ip" >/dev/null 2>&1; then
				echo "$mac" >> "$TMP"
			fi
		) &
	done < "$TMP.in"
	wait

	cat "$TMP" 2>/dev/null
	rm -f "$TMP" "$TMP.in" 2>/dev/null
}

# 首次先睡一小会儿，避开开机时的并发高峰
sleep 5

while true; do
	# 每拍先问一次软路由：间隔/开关都以软路由上的 uci 为准
	fetch_cfg
	if [ "$PE" = "0" ]; then
		# 软路由关了快速探活：不上报、不 ping，只保持低频轮询等待重新开启
		sleep 30
		continue
	fi

	# 真实 CPU 使用率：用两拍 /proc/stat 的差值算，首拍没有上一拍就跳过
	CPU=""
	set -- $(cpu_snap); _t2=${1:-0}; _i2=${2:-0}
	if [ -f /tmp/mdm_cpu.prev ]; then
		set -- $(cat /tmp/mdm_cpu.prev 2>/dev/null); _t1=${1:-0}; _i1=${2:-0}
		_dt=$((_t2 - _t1)); _di=$((_i2 - _i1))
		[ "$_dt" -gt 0 ] 2>/dev/null && CPU=$(( (100 * (_dt - _di)) / _dt ))
	fi
	[ "$_t2" -gt 0 ] 2>/dev/null && echo "$_t2 $_i2" > /tmp/mdm_cpu.prev

	LOAD=$(cut -d' ' -f1 /proc/loadavg 2>/dev/null)
	MU=$(mem_used_pct)
	MT=$(mem_total_mb)
	TP=$(temp_c)

	LIST=$(probe_all | tr '\n' ',' | sed 's/,$//')
	N=$(printf '%s\n' "$LIST" | tr ',' '\n' | grep -c . 2>/dev/null)
	[ -n "$N" ] || N=0

	RS=$(rssi_all | tr '\n' ',' | sed 's/,$//')

	curl -s -m 5 -o /dev/null "http://$H:$P/cgi-bin/alive?k=$K&m=$LIST&n=$N&r=$RS&c=$CPU&ld=$LOAD&mu=$MU&mt=$MT&tp=$TP" \
		</dev/null >/dev/null 2>&1

	sleep "$IV"
done
