#!/bin/sh
# 小米路由侧自愈：/etc 是内存目录，重启后钩子会丢；cron 每分钟补回
mkdir -p /etc/iwevent.d 2>/dev/null
[ -f /etc/iwevent.d/mdm.sh ] || cp -f /data/mdm/mdm.sh /etc/iwevent.d/mdm.sh
chmod 755 /etc/iwevent.d/mdm.sh 2>/dev/null
PIDF=/tmp/mdm-probe.pid
if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF" 2>/dev/null)" 2>/dev/null; then
	exit 0
fi
(sh /data/mdm/xiaomi-probe.sh >/tmp/mdm-probe.log 2>&1 &)
