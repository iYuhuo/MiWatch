#!/bin/sh
# 判定回归测试（有线/无线两套策略 + 入场防抖 + 推送闸门）
#
# 用法（在软路由上跑，需要一个已部署的 worker）：
#     sh tools/test_judge.sh [/usr/bin/mi-device-monitor]
#
# 原理：worker 支持 MI_RUNDIR / MI_CONF 覆盖运行目录与配置，
# 并且 MI_RUNDIR 下放一个 cfg.<项名> 文件就能覆盖对应 uci 项，
# 所以这里可以用固定数据把「判定」单独跑一遍，不碰真实设备状态。

BIN="${1:-${MDM_BIN:-/usr/bin/mi-device-monitor}}"
if [ ! -x "$BIN" ] && [ ! -f "$BIN" ]; then
	echo "找不到 worker: $BIN" >&2
	exit 2
fi

TAB=$(printf '\t')
T=$(mktemp -d /tmp/mdmtest.XXXXXX) || exit 2
PASS=0
FAIL=0
OUT=""

ok() {
	PASS=$((PASS + 1))
	echo "  PASS  $*"
}

bad() {
	FAIL=$((FAIL + 1))
	echo "  FAIL  $*"
	if [ -n "${2:-}" ]; then
		printf '%s\n' "$2" | sed 's/^/        | /'
	fi
}

setup() {
	rm -rf "$T"
	mkdir -p "$T/pres"
	: > "$T/conf"
	echo "config alias 'alias'" >> "$T/conf"
	echo "	list item 'aa:aa:aa:aa:aa:aa=测试别名'" >> "$T/conf"
	echo "	list item 'aa:aa:aa:aa:aa:00=测试别名'" >> "$T/conf"

	# 默认配置：和线上一致的关键值
	printf 1    > "$T/cfg.enabled"
	printf 0    > "$T/cfg.log_enable"
	printf 0    > "$T/cfg.quiet_minutes"
	printf 2    > "$T/cfg.probe_fail"
	printf -- -84 > "$T/cfg.rssi_thresh"
	printf 1    > "$T/cfg.lan_miss"
	printf 1800 > "$T/cfg.flap_window"
	printf 0    > "$T/cfg.notify_cooldown"
	printf 1800 > "$T/cfg.tomb_ttl"
	printf 600  > "$T/cfg.group_window"
	printf 60   > "$T/cfg.probe_sec"
	printf 30   > "$T/cfg.silent_grace"
	printf 60   > "$T/cfg.event_grace"

	# 空状态文件
	: > "$T/devices.tsv"
	: > "$T/alive.tsv"
	: > "$T/probe.tsv"
	: > "$T/pres.tsv"
	: > "$T/skip.tsv"
	: > "$T/fresh.tsv"
	: > "$T/fresh_ever.tsv"
	: > "$T/raw.tsv"
	: > "$T/conn.tsv"
	: > "$T/history.tsv"
	: > "$T/off_recent.tsv"
	: > "$T/off_pending.tsv"
	: > "$T/notify_gate.tsv"
	: > "$T/event_seen.tsv"
}

# 虚构设备数据：本地管理 MAC 和 RFC 5737 文档地址。
# 设备行：state / alive / probe / pres / conn
mkstate() { # mac ip name rssi [since]
	printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$1" "${5:-$(( $(date +%s) - 3600 ))}" "$(date +%s)" "$2" "$3" "$4" >> "$T/devices.tsv"
}
mkalive() { printf '%s\t%s\n' "$1" "$2" >> "$T/alive.tsv"; }
mkprobe() { # mac fail was lastok miss state rssi saw
	printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "${4:-0}" "${5:-0}" "${6:-ok}" "${7:-}" "${8:-0}" >> "$T/probe.tsv"
}
mkpres() { printf '%s\t%s\n' "$1" "$2" >> "$T/pres.tsv"; }
mkconn() { # mac conn [ever_wlan]
	printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "inferred" "$(date +%s)" "${3:-0}" >> "$T/conn.tsv"
}
mkraw() { printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" 1 "$4" >> "$T/raw.tsv"; }
mkfresh() { printf '%s\n' "$1" >> "$T/fresh.tsv"; printf '%s\n' "$1" >> "$T/fresh_ever.tsv"; }
mkhist() { # mac first up down cnt win flap
	printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" "${5:-0}" "${6:-0}" "${7:-0}" >> "$T/history.tsv"
}

runplan() { OUT=$(MI_RUNDIR="$T" MI_CONF="$T/conf" sh "$BIN" plan 2>&1); }
runadmit() { OUT=$(MI_RUNDIR="$T" MI_CONF="$T/conf" sh "$BIN" admit "$@" 2>&1); }
runmac() { OUT=$(MI_RUNDIR="$T" MI_CONF="$T/conf" sh "$BIN" mac "$1" 2>&1); }
rungate() { OUT=$(MI_RUNDIR="$T" MI_CONF="$T/conf" sh "$BIN" gate "$1" "$2" 2>&1); }

has() { printf '%s\n' "$OUT" | grep -qF -- "$1"; }
hasnt() { ! printf '%s\n' "$OUT" | grep -qF -- "$1"; }

# ── 1. 有线：在列表里就是在线 ─────────────────────────
setup
M="02:00:00:00:00:10"
mkstate "$M" 192.0.2.10 "TestWired" ""
mkalive "$M" ""
mkconn "$M" lan
runplan
has "S${TAB}${M}${TAB}" && ok "有线在列表 → S 行（保持在线）" || bad "有线在列表 → S 行" "$OUT"
hasnt "D${TAB}${M}${TAB}" && ok "有线在列表 → 不判死" || bad "有线在列表 → 不判死" "$OUT"

# ── 2. 有线：列表没它，1 拍即判（LAN_GONE）─────────────
setup
M="02:00:00:00:00:10"
mkstate "$M" 192.0.2.10 "TestWired" ""
mkconn "$M" lan
mkprobe "$M" 0 0 0 0 ok "" 0
runplan
has "D${TAB}${M}${TAB}LAN_GONE" && ok "有线缺席 1 拍 → LAN_GONE" || bad "有线缺席 1 拍 → LAN_GONE" "$OUT"
hasnt "S${TAB}${M}${TAB}" && ok "有线判死后不再写回在线表" || bad "有线判死后不再写回" "$OUT"

# ── 3. 有线：lan_miss=2 时第一拍不判 ───────────────────
setup
printf 2 > "$T/cfg.lan_miss"
M="02:00:00:00:00:10"
mkstate "$M" 192.0.2.10 "TestWired" ""
mkconn "$M" lan
mkprobe "$M" 0 0 0 0 ok "" 0
runplan
hasnt "D${TAB}${M}${TAB}LAN_GONE" && ok "lan_miss=2 时第一拍不判死" || bad "lan_miss=2 时第一拍不判死" "$OUT"

# ── 4. 有线：ping 不通但在列表 → 仍在线、绝不走弱信号 ────
setup
M="02:00:00:00:00:10"
mkstate "$M" 192.0.2.10 "TestWired" ""
mkalive "$M" ""
mkconn "$M" lan
mkpres "$M" 0
runplan
has "S${TAB}${M}${TAB}" && ok "有线 ping 不通但在列表 → 仍在线" || bad "有线 ping 不通但在列表 → 仍在线" "$OUT"
hasnt "D${TAB}${M}${TAB}" && ok "有线不参与信号/ping 判死" || bad "有线不参与判死" "$OUT"

# ── 5. 无线：信号低于阈值 + 连续 ping 不通 → WEAK ───────
setup
M="02:00:00:00:00:20"
mkstate "$M" 192.0.2.20 "TestDesktop" -94
mkalive "$M" -94
mkconn "$M" wlan 1
mkprobe "$M" 1 1 0 0 weak -94 1
mkpres "$M" 0
mkraw 02:00:00:00:00:20 192.0.2.20 TestDesktop -94
mkfresh "$M"
runplan
has "D${TAB}${M}${TAB}WEAK" && ok "无线 −94dBm 连续 2 次 ping 不通 → WEAK" || bad "无线弱信号判死" "$OUT"

# ── 6. 无线：只失败 1 次（probe_fail=2）→ 还不判 ────────
setup
M="02:00:00:00:00:20"
mkstate "$M" 192.0.2.20 "TestDesktop" -94
mkalive "$M" -94
mkconn "$M" wlan 1
mkprobe "$M" 0 1 0 0 ok -94 1
mkpres "$M" 0
mkraw 02:00:00:00:00:20 192.0.2.20 TestDesktop -94
mkfresh "$M"
runplan
hasnt "D${TAB}${M}${TAB}" && ok "只失败 1 次时不判死（等连续失败）" || bad "只失败 1 次时不判死" "$OUT"
has "S${TAB}${M}${TAB}" && ok "计数中仍保持在线" || bad "计数中仍保持在线" "$OUT"

# ── 7. 无线：信号正常（−70）但 ping 不通 → 休眠，不判 ────
setup
M="02:00:00:00:00:30"
mkstate "$M" 192.0.2.30 "TestPhone" -70
mkalive "$M" -70
mkconn "$M" wlan 1
mkprobe "$M" 0 1 0 0 ok -70 1
mkpres "$M" 0
mkraw 02:00:00:00:00:30 192.0.2.30 TestPhone -70
mkfresh "$M"
runplan
hasnt "D${TAB}${M}${TAB}" && ok "无线信号在、ping 不通 → 不判死（休眠）" || bad "休眠不判死" "$OUT"

# ── 8. 无线：实时通道明确没有它 + 连续 ping 不通 → SILENT ─
setup
M="02:00:00:00:00:30"
mkstate "$M" 192.0.2.30 "TestPhone" -70
mkalive "$M" -70
mkconn "$M" wlan 1
mkprobe "$M" 1 1 0 0 weak -70 1
mkpres "$M" 0
mkraw 02:00:00:00:00:30 192.0.2.30 TestPhone -70
mkfresh "02:00:00:00:00:40"     # 实时通道活着，但没有这台
printf '%s\n' "$M" >> "$T/fresh_ever.tsv"
runplan
has "D${TAB}${M}${TAB}SILENT" && ok "实时信号消失 + 连续失败 → SILENT" || bad "实时信号消失判死" "$OUT"

# ── 9. 无线：没有 ping 结果（无 IP/被跳轮）→ 绝不判死 ────
setup
M="02:00:00:00:00:20"
mkstate "$M" 192.0.2.20 "TestDesktop" -94
mkconn "$M" wlan 1
runplan
hasnt "D${TAB}${M}${TAB}" && ok "没 ping 过的设备不判死" || bad "没 ping 过不判死" "$OUT"

# ── 10. 无线：未 ping 且已经不在列表 → 也不判（等 ping）──
setup
M="02:00:00:00:00:20"
mkstate "$M" 192.0.2.20 "TestDesktop" -94
mkconn "$M" wlan 1
mkprobe "$M" 0 0 0 0 ok -94 1
runplan
hasnt "D${TAB}${M}${TAB}" && ok "无线缺席但本拍没 ping → 不判死" || bad "无线缺席未 ping 不判死" "$OUT"

# ── 11. 入场：从未见过 → 立刻入表并推送 ─────────────────
setup
M="aa:bb:cc:dd:ee:ff"
mkconn "$M" wlan 1
runadmit "$M" list 192.0.2.50 "新设备" -60
has "rc=0" && ok "首次出现的设备 → 入表并推送" || bad "首次出现 → rc=0" "$OUT"

# ── 12. 入场：死过、回来但信号仍低于阈值 → 拒绝 ─────────
setup
NOW=$(date +%s)
M="02:00:00:00:00:20"
mkconn "$M" wlan 1
mkhist "$M" $((NOW - 86400)) $((NOW - 7200)) $((NOW - 600)) 2 "$NOW" 0
runadmit "$M" rssi 192.0.2.20 "TestDesktop" -94
has "rc=2" && ok "死过的无线设备、信号仍低 → 拒绝入表（不刷上线）" || bad "弱信号复活被拒" "$OUT"

# ── 13. 入场：死过、但这次 ping 通了 → 入表但静默 ───────
setup
NOW=$(date +%s)
M="02:00:00:00:00:20"
mkconn "$M" wlan 1
mkhist "$M" $((NOW - 86400)) $((NOW - 7200)) $((NOW - 600)) 2 "$NOW" 0
runadmit "$M" ping 192.0.2.20 "TestDesktop" -80
has "rc=1" && ok "死过的设备 ping 通 → 入表但不推送（抖动窗口）" || bad "ping 通入表静默" "$OUT"

# ── 14. 入场：死过但信号已回到阈值以上 → 入表，窗口外正常推
setup
NOW=$(date +%s)
M="02:00:00:00:00:30"
mkconn "$M" wlan 1
mkhist "$M" $((NOW - 86400)) $((NOW - 7200)) $((NOW - 7200)) 1 "$NOW" 0
runadmit "$M" rssi 192.0.2.30 "TestPhone" -60
has "rc=0" && ok "信号恢复到阈值以上 → 入表并推送" || bad "信号恢复推送" "$OUT"

# ── 15. 入场：有线死过又回来 → 直接入表（列表及时）──────
setup
NOW=$(date +%s)
M="02:00:00:00:00:10"
mkconn "$M" lan 0
mkhist "$M" $((NOW - 86400)) $((NOW - 7200)) $((NOW - 300)) 2 "$NOW" 0
runadmit "$M" list 192.0.2.10 "TestWired" ""
has "rc=0" && ok "有线回来 → 入表并推送" || bad "有线回来入表" "$OUT"

# ── 16. 推送闸门：窗口内第二次推同一方向 → 抑制 ─────────
setup
printf 900 > "$T/cfg.notify_cooldown"
M="aa:bb:cc:dd:ee:ff"
rungate "$M" up
A="$OUT"
rungate "$M" up
B="$OUT"
printf '%s' "$A" | grep -q allowed && ok "第一次上线推送放行" || bad "第一次放行" "$A"
printf '%s' "$B" | grep -q suppressed && ok "窗口内重复推送被抑制" || bad "重复抑制" "$B"
rungate "$M" down
printf '%s' "$OUT" | grep -q allowed && ok "另一方向（下线）不受影响" || bad "另一方向不受影响" "$OUT"

# ── 17. MAC 合法性 ─────────────────────────────────────
setup
for pair in \
	"00:00:00:00:00:00 bad" \
	"ff:ff:ff:ff:ff:ff bad" \
	"01:00:5e:00:00:01 bad" \
	"02:00:00:00:00:60 ok" \
	"02:00:00:00:00:01 ok" \
	"02:00:00:00:00:20 ok"
do
	set -- $pair
	runmac "$1"
	printf '%s' "$OUT" | grep -qx "$2" && ok "mac_ok($1) = $2" || bad "mac_ok($1) = $2（实际 $OUT）"
done

# ── 19. 入场：升级前判死（没有 history，只有墓碑）→ 不当新设备、不刷上线 ─
setup
NOW=$(date +%s)
M="02:00:00:00:00:20"
mkconn "$M" wlan 1
printf '%s\t%s\tWEAK\t192.0.2.20\tTestDesktop\t0\n' "$M" "$((NOW - 600))" >> "$T/off_recent.tsv"
runadmit "$M" rssi 192.0.2.20 "TestDesktop" -94
has "rc=2" && ok "只有墓碑没有 history → 弱信号仍拒绝入表" || bad "墓碑补 history 后拒绝" "$OUT"
printf '%s\n' "$(cat "$T/history.tsv")" | grep -q "^$M	" && ok "墓碑补写了 history（防再次当新设备）" || bad "墓碑补 history" "$(cat "$T/history.tsv")"

# ── 20. 没有在线表时 plan 直接说 NO_STATE ──────────────
setup
rm -f "$T/devices.tsv"
runplan
printf '%s' "$OUT" | grep -q NO_STATE && ok "无在线表 → NO_STATE" || bad "无在线表 → NO_STATE" "$OUT"

rm -rf "$T"
echo
echo "结果：PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
