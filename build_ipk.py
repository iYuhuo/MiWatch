#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 luci-app-mi-device-monitor 源码树打包成 OpenWrt 可安装的 .ipk（arch=all）。
不需要 OpenWrt SDK：直接按 ipk 格式（ar 归档 + control.tar.gz + data.tar.gz）手工生成。

用法:  python build_ipk.py
输出:  luci-app-mi-device-monitor_1.8-r1_all.ipk

注意：脚本按 tar.gz 容器生成（OpenWrt 24.10 的 opkg 只认这种）。
官方打包路径以 build_ipk.sh（GNU tar）为准，本脚本用于没有 GNU tar 的环境。
"""

import gzip
import io
import os
import tarfile
import time

PKG = "luci-app-mi-device-monitor"
VERSION = "1.24"
RELEASE = "1"
ARCH = "all"

HERE = os.path.dirname(os.path.abspath(__file__))
PKG_DIR = HERE   # 脚本所在目录即插件源码根目录（root/ 与 ucode/ 都在这一层）

# 源码位置 -> 安装到路由器上的位置
FILE_MAP = [
    ("root/etc/config/mi-device-monitor", "/etc/config/mi-device-monitor", 0o644, True),
    ("root/etc/init.d/mi-device-monitor", "/etc/init.d/mi-device-monitor", 0o755, False),
    ("root/usr/bin/mi-device-monitor", "/usr/bin/mi-device-monitor", 0o755, False),
    ("root/usr/share/luci/menu.d/luci-app-mi-device-monitor.json",
     "/usr/share/luci/menu.d/luci-app-mi-device-monitor.json", 0o644, False),
    ("root/usr/share/rpcd/acl.d/luci-app-mi-device-monitor.json",
     "/usr/share/rpcd/acl.d/luci-app-mi-device-monitor.json", 0o644, False),
    ("root/etc/uci-defaults/90_luci-app-mi-device-monitor",
     "/etc/uci-defaults/90_luci-app-mi-device-monitor", 0o755, False),
    ("ucode/controller/mi_device_monitor.uc",
     "/usr/share/ucode/luci/controller/mi_device_monitor.uc", 0o644, False),
    ("ucode/template/mi-device-monitor/overview.ut",
     "/usr/share/ucode/luci/template/mi-device-monitor/overview.ut", 0o644, False),
    # 1.7 起的事件接收链路：小米路由侧钩子模板 + 本机 uhttpd 第二实例 + 上报入口
    ("root/usr/lib/mdm/mdm-hook.sh.tpl", "/usr/lib/mdm/mdm-hook.sh.tpl", 0o644, False),
    # 1.9 起的探活链路：侧路由替我们 ping 的可选脚本 + 上报入口
    ("root/usr/lib/mdm/mdm-xiaomi-probe.sh.tpl", "/usr/lib/mdm/mdm-xiaomi-probe.sh.tpl", 0o644, False),
    ("root/usr/lib/mdm/mdm-ensure.sh", "/usr/lib/mdm/mdm-ensure.sh", 0o755, False),
    ("root/usr/lib/mdm/setup-uhttpd.sh", "/usr/lib/mdm/setup-uhttpd.sh", 0o755, False),
    ("root/usr/lib/mdm-www/cgi-bin/ev", "/usr/lib/mdm-www/cgi-bin/ev", 0o755, False),
    ("root/usr/lib/mdm-www/cgi-bin/alive", "/usr/lib/mdm-www/cgi-bin/alive", 0o755, False),
    ("root/usr/lib/mdm-www/cgi-bin/cfg", "/usr/lib/mdm-www/cgi-bin/cfg", 0o755, False),
]

CONTROL = """Package: {pkg}
Version: {ver}
Depends: luci-base, curl, jq
Conflicts: 
Provides: 
Source: 
Section: luci
Priority: optional
Maintainer: luci-app-mi-device-monitor contributors
Architecture: {arch}
Installed-Size: {size}
Description: Xiaomi router device monitor (online/offline alerts)
 Read the online device list from the Xiaomi router web API, so WiFi
 clients behind a bypass router can still be detected. Push an alert
 with online duration to DingTalk or Bark when a device joins or leaves.
"""

CONFFILES = "/etc/config/mi-device-monitor\n"

POSTINST = """#!/bin/sh
[ -n "${IPKG_INSTROOT}" ] && exit 0
# 建事件接收用的 uhttpd 第二实例 + 生成密钥 + 迁移对账周期（幂等）
[ -x /usr/lib/mdm/setup-uhttpd.sh ] && /usr/lib/mdm/setup-uhttpd.sh
# 升级时把新增配置项补进 /etc/config（uci-defaults 只在首次安装时跑）
[ -x /etc/uci-defaults/90_luci-app-mi-device-monitor ] && /etc/uci-defaults/90_luci-app-mi-device-monitor 2>/dev/null
rm -rf /tmp/luci-indexcache* /tmp/luci-modulecache/* 2>/dev/null
/etc/init.d/rpcd reload 2>/dev/null
/etc/init.d/uhttpd restart 2>/dev/null
/etc/init.d/mi-device-monitor restart 2>/dev/null
exit 0
"""


def add_dir(tar, arc_path):
    if arc_path in (".", "./"):
        return
    info = tarfile.TarInfo(arc_path)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    info.mtime = int(time.time())
    info.uname = info.gname = "root"
    tar.addfile(info)


def add_file(tar, src_path, arc_path, mode):
    # 先补齐父目录条目（opkg 依赖目录节点）
    parts = arc_path.strip("/").split("/")[:-1]
    acc = "."
    for p in parts:
        acc = acc + "/" + p
        add_dir(tar, acc)

    info = tarfile.TarInfo("." + arc_path)
    info.size = os.path.getsize(src_path)
    info.mode = mode
    info.mtime = int(time.time())
    info.uname = info.gname = "root"
    with open(src_path, "rb") as f:
        tar.addfile(info, io.BytesIO(f.read()))


def gz_bytes(raw):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
        g.write(raw)
    return buf.getvalue()


def tar_bytes(build):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
        build(tar)
    return gz_bytes(buf.getvalue())


def ipk_container(control_gz, data_gz):
    """OpenWrt 24.10 的 opkg 要求 .ipk 是 gzip 压缩的 tar，
    内含 ./debian-binary、./control.tar.gz、./data.tar.gz（ar 格式会被判 Malformed）"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for arc, body in (("./debian-binary", b"2.0\n"),
                          ("./data.tar.gz", data_gz),
                          ("./control.tar.gz", control_gz)):
            info = tarfile.TarInfo(arc)
            info.size, info.mode, info.mtime = len(body), 0o644, 0
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(body))
    return gz_bytes(buf.getvalue())


def main():
    files = []
    for src, arc, mode, _conf in FILE_MAP:
        p = os.path.join(PKG_DIR, src)
        if not os.path.exists(p):
            raise SystemExit("缺少文件: " + p)
        files.append((p, arc, mode))

    total = sum(os.path.getsize(f[0]) for f in files)

    # control.tar.gz
    def build_control(tar):
        info = tarfile.TarInfo("./control")
        body = CONTROL.format(pkg=PKG, ver=VERSION + "-r" + RELEASE,
                              arch=ARCH, size=total).encode()
        info.size, info.mode, info.mtime = len(body), 0o644, int(time.time())
        tar.addfile(info, io.BytesIO(body))

        info = tarfile.TarInfo("./conffiles")
        cbody = CONFFILES.encode()
        info.size, info.mode, info.mtime = len(cbody), 0o644, int(time.time())
        tar.addfile(info, io.BytesIO(cbody))

        info = tarfile.TarInfo("./postinst")
        pbody = POSTINST.encode()
        info.size, info.mode, info.mtime = len(pbody), 0o755, int(time.time())
        tar.addfile(info, io.BytesIO(pbody))

    # data.tar.gz
    def build_data(tar):
        for src, arc, mode in files:
            add_file(tar, src, arc, mode)

    ipk = ipk_container(tar_bytes(build_control), tar_bytes(build_data))

    name = "%s_%s-r%s_%s.ipk" % (PKG, VERSION, RELEASE, ARCH)
    out_path = os.path.join(HERE, name)
    with open(out_path, "wb") as f:
        f.write(ipk)

    print("生成:", out_path)
    print("大小:", len(ipk), "字节（内含", len(files), "个文件）")


if __name__ == "__main__":
    main()
