#!/bin/sh
# 小米路由侧自愈：/etc 是内存目录，重启后钩子会丢；cron 每分钟补回
mkdir -p /etc/iwevent.d 2>/dev/null

# 内容不一致就覆盖 —— 不能只看「文件在不在」：上一版就是这么漏的
# （/data/mdm 和 /etc/iwevent.d 一起停在 12-02 的旧脚本，非法 MAC 一直没人发现）
if [ -f /data/mdm/mdm.sh ]; then
	A=$(md5sum /data/mdm/mdm.sh 2>/dev/null | awk '{print $1}')
	B=$(md5sum /etc/iwevent.d/mdm.sh 2>/dev/null | awk '{print $1}')
	if [ -n "$A" ] && [ "$A" != "$B" ]; then
		cp -f /data/mdm/mdm.sh /etc/iwevent.d/mdm.sh 2>/dev/null
	fi
	chmod 755 /etc/iwevent.d/mdm.sh 2>/dev/null
fi

PIDF=/tmp/mdm-probe.pid
HBF=/tmp/mdm-probe.hb
NOW=$(date +%s)
RUNNING=0
P=0

if [ -f "$PIDF" ]; then
	P=$(cat "$PIDF" 2>/dev/null)
	case "$P" in ''|*[!0-9]*) P=0 ;; esac
	[ "$P" -gt 0 ] && kill -0 "$P" 2>/dev/null && RUNNING=1
fi

# pid 还在但心跳停了 5 分钟 → 认为卡死，重启
if [ "$RUNNING" = "1" ] && [ -f "$HBF" ]; then
	HB=$(cat "$HBF" 2>/dev/null)
	case "$HB" in ''|*[!0-9]*) HB=0 ;; esac
	[ "$HB" -gt 0 ] && [ $((NOW - HB)) -gt 300 ] && RUNNING=0
fi

if [ "$RUNNING" = "1" ]; then
	# 只留一个实例：把不在册的多余进程清掉
	for p in $(ps 2>/dev/null | grep '[m]dm/xiaomi-probe.sh' | awk '{print $1}'); do
		[ "$p" = "$P" ] || kill "$p" 2>/dev/null
	done
	exit 0
fi

# 卡死/没起来：先清掉旧 pid 再拉起
[ "$P" -gt 0 ] && kill "$P" 2>/dev/null
rm -f "$PIDF" 2>/dev/null
(sh /data/mdm/xiaomi-probe.sh >/tmp/mdm-probe.log 2>&1 &)
