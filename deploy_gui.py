#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
小米设备监控 · 部署与配置工具
=====================================
一个窗口完成：
  ① 部署：软路由装 ipk → 小米路由写事件钩子 / RSSI 探活 / cron 自愈
  ② 参数：事件通道（端口/密钥/宽限）、快速探活（周期/阈值/宽限）
  ③ 状态：版本、服务、在线设备与实时信号

依赖：Windows 自带 OpenSSH（ssh/scp）；密码登录首次自动用 .NET 的 csc
     编译一个 20 行的 askpass 小工具。无需 pip 安装任何包。

用法：
    python deploy_gui.py                 # 打开窗口
    python deploy_gui.py --cli ...       # 无界面部署（自动化/排错用）
"""

import base64
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading

BASE = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE, "deploy_gui.json")
IPK_PATTERN = "luci-app-mi-device-monitor_"
# 与 Makefile / build_ipk.py / worker 里的 SOFT_VER 保持一致
VERSION = "1.24"
ACCENT = "#2a7de1"

PARAM_KEYS = ["event_enable", "event_port", "event_key", "event_grace",
              "probe_enable", "probe_sec", "probe_fail", "silent_grace", "rssi_thresh"]

ASKPASS_SRC = (
    'public class AskPass {\n'
    '  public static int Main(string[] a) {\n'
    '    System.Console.Out.Write(System.Environment.GetEnvironmentVariable("MDM_PW") ?? "");\n'
    '    return 0;\n'
    '  }\n'
    '}\n'
)

SSH_OPTS = [
    "-o", "LogLevel=ERROR",
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=NUL",
    "-o", "HostKeyAlgorithms=+ssh-rsa",
    "-o", "ConnectTimeout=10",
]

# --------------------------------------------------------------------------
# askpass / ssh
# --------------------------------------------------------------------------

_askpass_cache = None


def find_csc():
    win = os.environ.get("WINDIR", r"C:\Windows")
    for p in (os.path.join(win, "Microsoft.NET", "Framework64", "v4.0.30319", "csc.exe"),
              os.path.join(win, "Microsoft.NET", "Framework", "v4.0.30319", "csc.exe")):
        if os.path.exists(p):
            return p
    return shutil.which("csc")


def ensure_askpass():
    global _askpass_cache
    if _askpass_cache and os.path.exists(_askpass_cache):
        return _askpass_cache
    d = os.path.join(tempfile.gettempdir(), "mdm-deploy")
    os.makedirs(d, exist_ok=True)
    exe = os.path.join(d, "askpass.exe")
    if not os.path.exists(exe):
        csc = find_csc()
        if not csc:
            raise RuntimeError("找不到 csc.exe（.NET Framework），无法编译密码辅助程序；可改用密钥登录")
        cs = os.path.join(d, "askpass.cs")
        with open(cs, "w", encoding="utf-8") as f:
            f.write(ASKPASS_SRC)
        p = subprocess.run([csc, "/nologo", "/target:exe", "/out:" + exe, cs], capture_output=True)
        if p.returncode != 0 or not os.path.exists(exe):
            raise RuntimeError("编译 askpass 失败：" + p.stderr.decode("utf-8", "replace")[:300])
    _askpass_cache = exe
    return exe


class Router:
    """一台路由器的 SSH 通道（密码或密钥）。"""

    def __init__(self, host, port=22, user="root", password=""):
        self.host = host.strip()
        self.port = int(port or 22)
        self.user = user.strip() or "root"
        self.password = password or ""

    def _env(self):
        env = os.environ.copy()
        if self.password:
            env["SSH_ASKPASS"] = ensure_askpass()
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env["DISPLAY"] = ":0"
            env["MDM_PW"] = self.password
        return env

    def _auth_opts(self):
        if self.password:
            return ["-o", "PreferredAuthentications=password", "-o", "PubkeyAuthentication=no",
                    "-o", "NumberOfPasswordPrompts=1"]
        return ["-o", "BatchMode=yes"]

    def run(self, cmd, timeout=90):
        args = ["ssh", "-p", str(self.port)] + SSH_OPTS + self._auth_opts() + \
               ["%s@%s" % (self.user, self.host), cmd]
        try:
            p = subprocess.run(args, capture_output=True, timeout=timeout, env=self._env())
        except subprocess.TimeoutExpired:
            return -1, "命令超时：%s" % cmd
        out = (p.stdout or b"") + (p.stderr or b"")
        return p.returncode, out.decode("utf-8", "replace")

    def check(self):
        rc, out = self.run("echo MDM_OK; uname -m", timeout=30)
        return rc == 0 and "MDM_OK" in out, out

    def put(self, remote, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        b64 = base64.b64encode(data).decode("ascii")
        tmp = remote + ".b64"
        self.run("rm -f %s" % tmp)
        for i in range(0, len(b64), 3000):
            rc, out = self.run("echo '%s' >> %s" % (b64[i:i + 3000], tmp))
            if rc != 0:
                raise RuntimeError("上传分片失败：%s" % out.strip()[:200])
        rc, out = self.run("base64 -d %s > %s && rm -f %s && wc -c %s" % (tmp, remote, tmp, remote))
        if rc != 0:
            raise RuntimeError("解码失败：%s" % out.strip()[:200])

    def scp_put(self, local, remote):
        args = ["scp", "-P", str(self.port)] + SSH_OPTS + self._auth_opts() + \
               [local, "%s@%s:%s" % (self.user, self.host, remote)]
        p = subprocess.run(args, capture_output=True, timeout=300, env=self._env())
        if p.returncode != 0:
            raise RuntimeError("scp 失败：" + (p.stderr or b"").decode("utf-8", "replace")[:300])

    def scp_dir(self, local_dir, remote_path):
        """递归推目录到远程（remote_path 是目标目录路径，不含 source 名）"""
        args = ["scp", "-r", "-P", str(self.port)] + SSH_OPTS + self._auth_opts() + \
               [local_dir, "%s@%s:%s" % (self.user, self.host, remote_path)]
        p = subprocess.run(args, capture_output=True, timeout=600, env=self._env())
        if p.returncode != 0:
            raise RuntimeError("scp -r 失败：" + (p.stderr or b"").decode("utf-8", "replace")[:300])


# --------------------------------------------------------------------------
# 脚本渲染 / 安装脚本
# --------------------------------------------------------------------------

def _read_text(rel):
    with open(os.path.join(BASE, rel), "r", encoding="utf-8") as f:
        return f.read()


def render_probe(host, port, key, iv):
    s = _read_text(os.path.join("root", "usr", "lib", "mdm", "mdm-xiaomi-probe.sh.tpl"))
    return (s.replace("__HOST__", host).replace("__PORT__", str(port))
             .replace("__KEY__", key).replace("__IV__", str(iv))
             .replace("__VER__", VERSION))


def render_hook(host, port, key):
    s = _read_text(os.path.join("root", "usr", "lib", "mdm", "mdm-hook.sh.tpl"))
    return (s.replace("__HOST__", host).replace("__PORT__", str(port))
             .replace("__KEY__", key).replace("__VER__", VERSION))


def render_ensure():
    return _read_text(os.path.join("root", "usr", "lib", "mdm", "mdm-ensure.sh"))


def build_install_script(soft_ip, key, port, iv):
    hook = render_hook(soft_ip, port, key)
    probe = render_probe(soft_ip, port, key, iv)
    ensure = render_ensure()
    s = "#!/bin/sh\n"
    s += "# 小米设备监控 · 一键安装到小米路由（事件钩子 + RSSI 探活 + 开机自愈）\n"
    s += "set -e\n"
    s += "mkdir -p /data/mdm\n"
    s += "cat > /data/mdm/mdm.sh <<'MDM_HOOK'\n" + hook + "\nMDM_HOOK\n"
    s += "cat > /data/mdm/xiaomi-probe.sh <<'MDM_PROBE'\n" + probe + "\nMDM_PROBE\n"
    s += "cat > /data/mdm/ensure.sh <<'MDM_ENSURE'\n" + ensure + "\nMDM_ENSURE\n"
    s += "chmod 755 /data/mdm/mdm.sh /data/mdm/xiaomi-probe.sh /data/mdm/ensure.sh\n"
    s += "cp -f /data/mdm/mdm.sh /etc/iwevent.d/mdm.sh\n"
    s += "chmod 755 /etc/iwevent.d/mdm.sh\n"
    s += "grep -q 'mdm/ensure.sh' /etc/crontabs/root 2>/dev/null || echo '*/1 * * * * /data/mdm/ensure.sh' >> /etc/crontabs/root\n"
    s += "for p in $(ps 2>/dev/null | grep '[m]dm/xiaomi-probe.sh' | awk '{print $1}'); do kill $p 2>/dev/null || true; done\n"
    s += "rm -f /tmp/mdm-probe.pid\n"
    s += "sh /data/mdm/ensure.sh\n"
    s += "sleep 2\n"
    s += "echo \"[ok] 钩子: $(ls /etc/iwevent.d/mdm.sh 2>/dev/null || echo 缺失)\"\n"
    s += "echo \"[ok] 探活进程: $(ps 2>/dev/null | grep -c '[m]dm/xiaomi-probe.sh')\"\n"
    return s


def find_ipk():
    cands = [f for f in os.listdir(BASE) if f.startswith(IPK_PATTERN) and f.endswith(".ipk")]
    if not cands:
        return ""
    cands.sort(key=lambda f: os.path.getmtime(os.path.join(BASE, f)), reverse=True)
    return os.path.join(BASE, cands[0])


# --------------------------------------------------------------------------
# 部署流程
# --------------------------------------------------------------------------

class Deployer:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log

    def soft(self):
        c = self.cfg
        return Router(c["soft_host"], c["soft_port"], c["soft_user"], c["soft_pass"])

    def xiaomi(self):
        c = self.cfg
        return Router(c["xiaomi_host"], c["xiaomi_port"], c["xiaomi_user"], c["xiaomi_pass"])

    def deploy_soft(self):
        c = self.cfg
        r = self.soft()
        self.log("① 连接软路由 %s ..." % r.host)
        ok, out = r.check()
        if not ok:
            raise RuntimeError("连不上软路由：%s" % out.strip()[:200])
        self.log("   已连接")

        # 读取 build_on_router.sh 路径（仓库 tools/ 目录）
        build_sh = os.path.join(BASE, "tools", "build_on_router.sh")
        if not os.path.exists(build_sh):
            raise RuntimeError("找不到 tools/build_on_router.sh，无法在路由器上打包")

        self.log("   上传源码到软路由 /tmp/stage/ ...")
        # 先清理旧 stage
        r.run("rm -rf /tmp/stage; mkdir -p /tmp/stage/src")
        # 推源码目录 root/ 和 ucode/
        for sub in ("root", "ucode"):
            src_dir = os.path.join(BASE, sub)
            if not os.path.isdir(src_dir):
                raise RuntimeError("找不到源码目录 %s" % src_dir)
            r.scp_dir(src_dir, "/tmp/stage/src/" + sub)
        # 推构建脚本
        r.scp_put(build_sh, "/tmp/stage/build.sh")

        self.log("   在路由器上构建 ipk ...")
        rc, out = r.run("sh /tmp/stage/build.sh 2>&1", timeout=120)
        if rc != 0 or "BUILD_OK" not in out:
            self.log(out.strip()[-900:])
            raise RuntimeError("路由器侧构建失败")
        # 找到构建好的 ipk 文件名（build.sh 输出里有 mdm-*.ipk）
        ipk_name = "mdm-1.16.ipk"
        for ln in out.splitlines():
            if ln.strip().endswith(".ipk"):
                ipk_name = ln.strip().split()[-1]
                break
        self.log("   安装中（opkg install）...")
        rc, out = r.run("opkg install /tmp/stage/%s 2>&1" % ipk_name, timeout=240)
        rc2, ver = r.run("opkg list-installed 2>/dev/null | grep mi-device")
        if rc2 != 0 or "luci-app-mi-device-monitor" not in ver:
            self.log(out.strip()[-900:])
            raise RuntimeError("opkg install 失败")
        self.log("   " + ver.strip())

        rc, out = r.run("uci -q get mi-device-monitor.main.event_key")
        key = out.strip()
        if not key:
            raise RuntimeError("读取 event_key 失败，请先在页面上保存一次配置")
        self.log("   事件密钥：%s" % key)

        rc, out = r.run("uci -q get network.lan.ipaddr")
        lan = (c.get("hook_host") or "").strip() or out.strip() or c["soft_host"]
        self.log("   本机地址：%s" % lan)
        return {"key": key, "lan": lan}

    def deploy_xiaomi(self, key, lan, port=None, iv=None):
        r = self.xiaomi()
        self.log("② 连接小米路由 %s ..." % r.host)
        ok, out = r.check()
        if not ok:
            raise RuntimeError("连不上小米路由：%s" % out.strip()[:200])
        self.log("   已连接")
        script = build_install_script(lan, key, port or self.cfg.get("event_port") or 5199,
                                      iv or self.cfg.get("probe_sec") or 20)
        self.log("   生成安装脚本（钩子 + 探活 + 自愈）...")
        r.put("/tmp/mdm-install.sh", script)
        rc, out = r.run("sh -n /tmp/mdm-install.sh && sh /tmp/mdm-install.sh", timeout=120)
        self.log("   " + out.strip().replace("\n", "\n   "))
        if rc != 0:
            raise RuntimeError("小米路由侧安装失败")
        rc, out = r.run("ps 2>/dev/null | grep -c '[m]dm/xiaomi-probe.sh'")
        n = int(out.strip() or 0)
        self.log("   探活进程：%d 个" % n)
        if n < 1:
            raise RuntimeError("探活进程没有起来")
        # 校验落盘内容与本次渲染完全一致：以前只看「文件在不在」，
        # 结果 /data/mdm 与 /etc/iwevent.d 一起停在旧版本，非法 MAC 一直没人发现。
        self._verify_remote(r, lan, key, port or self.cfg.get("event_port") or 5199,
                            iv or self.cfg.get("probe_sec") or 20)

    def _verify_remote(self, r, lan, key, port, iv):
        import hashlib

        def h(text):
            # 安装脚本用 here-doc 写文件，会在内容后再补一个换行，所以按「内容 + \n」算 md5
            return hashlib.md5((text + "\n").encode("utf-8")).hexdigest()

        want = {
            "/data/mdm/mdm.sh": h(render_hook(lan, port, key)),
            "/data/mdm/xiaomi-probe.sh": h(render_probe(lan, port, key, iv)),
            "/data/mdm/ensure.sh": h(render_ensure()),
        }
        want["/etc/iwevent.d/mdm.sh"] = want["/data/mdm/mdm.sh"]
        rc, out = r.run("md5sum /data/mdm/mdm.sh /data/mdm/xiaomi-probe.sh "
                        "/data/mdm/ensure.sh /etc/iwevent.d/mdm.sh 2>&1")
        got = {}
        for ln in out.splitlines():
            parts = ln.split()
            if len(parts) >= 2:
                got[parts[1]] = parts[0]
        bad = []
        for path, md5 in want.items():
            if got.get(path) != md5:
                bad.append("%s（远端 %s / 应为 %s）" % (path, got.get(path, "缺失"), md5))
        if bad:
            raise RuntimeError("小米侧脚本校验失败：\n  " + "\n  ".join(bad))
        self.log("   校验通过：钩子/探活/自愈 md5 与本次下发一致（v%s）" % VERSION)

    def self_check(self, key="", lan=""):
        self.log("③ 自检 ...")
        soft = self.soft()
        rc, out = soft.run("opkg list-installed 2>/dev/null | grep mi-device")
        self.log("   软路由：%s" % out.strip())
        port = self.cfg.get("event_port") or 5199
        rc, out = soft.run("netstat -ln 2>/dev/null | grep -c ':%d '" % port)
        self.log("   事件端口 %d：%s 个监听" % (port, out.strip()))
        rc, out = soft.run("/etc/init.d/mi-device-monitor status 2>&1 | head -1")
        self.log("   服务：%s" % out.strip())
        rc, out = soft.run("ls /tmp/mi-device-monitor/rssi.tsv 2>/dev/null && cat /tmp/mi-device-monitor/rssi.tsv")
        self.log("   RSSI：\n   " + out.strip().replace("\n", "\n   "))
        xm = self.xiaomi()
        rc, out = xm.run("ls -l /etc/iwevent.d/mdm.sh; grep -m1 '^V=' /data/mdm/mdm.sh; "
                         "cat /tmp/mdm-probe.hb 2>/dev/null; tail -1 /etc/crontabs/root")
        self.log("   小米路由：\n   " + out.strip().replace("\n", "\n   "))
        rc, out = soft.run("/usr/bin/mi-device-monitor diag 2>&1")
        self.log("   软路由诊断：\n   " + out.strip().replace("\n", "\n   "))

    def run_all(self):
        self.log("=== 开始部署 ===")
        info = self.deploy_soft()
        self.deploy_xiaomi(info["key"], info["lan"])
        self.self_check(info["key"], info["lan"])
        self.log("=== 完成 ===")

    # -- 参数 / 状态 --
    def read_params(self):
        r = self.soft()
        cmd = "for k in " + " ".join(PARAM_KEYS) + \
              '; do printf "%s=" "$k"; uci -q get mi-device-monitor.main.$k; done'
        rc, out = r.run(cmd)
        d = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
        return d

    def apply_params(self, p):
        r = self.soft()

        def q(v):
            return "'" + str(v).replace("'", "'\\''") + "'"

        cmds = []
        for k in PARAM_KEYS:
            if k in p:
                cmds.append("uci -q set mi-device-monitor.main.%s=%s" % (k, q(p[k])))
        cmds.append("uci -q commit mi-device-monitor")
        cmds.append("/usr/lib/mdm/setup-uhttpd.sh")
        cmds.append("/etc/init.d/mi-device-monitor restart")
        return r.run(" && ".join(cmds))

    def status(self):
        r = self.soft()
        cmd = r'''echo '@@ver'; opkg list-installed 2>/dev/null | grep mi-device
echo '@@svc'; /etc/init.d/mi-device-monitor status 2>&1 | head -1
echo '@@rssi'; cat /tmp/mi-device-monitor/rssi.tsv 2>/dev/null
echo '@@dev'; cat /tmp/mi-device-monitor/devices.tsv 2>/dev/null
echo '@@types'; cat /tmp/mi-device-monitor/types.tsv 2>/dev/null
'''
        rc, out = r.run(cmd)
        sec, data = None, {}
        for line in out.splitlines():
            if line.startswith("@@"):
                sec = line[2:].strip()
                data.setdefault(sec, [])
            elif sec:
                data[sec].append(line)
        return data


# --------------------------------------------------------------------------
# 配置读写
# --------------------------------------------------------------------------

def load_cfg():
    cfg = {}
    if os.path.exists(CONF_PATH):
        try:
            with open(CONF_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    cfg.setdefault("soft_host", "")
    cfg.setdefault("soft_port", 22)
    cfg.setdefault("soft_user", "root")
    cfg.setdefault("soft_pass", "")
    cfg.setdefault("xiaomi_host", "192.168.31.1")
    cfg.setdefault("xiaomi_port", 22)
    cfg.setdefault("xiaomi_user", "root")
    cfg.setdefault("xiaomi_pass", "")
    cfg.setdefault("ipk", find_ipk())
    cfg.setdefault("hook_host", "")
    cfg.setdefault("event_port", 5199)
    cfg.setdefault("probe_sec", 20)
    cfg.setdefault("save_pass", False)
    return cfg


def save_cfg(cfg):
    data = dict(cfg)
    if not data.get("save_pass"):
        data["soft_pass"] = ""
        data["xiaomi_pass"] = ""
    with open(CONF_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def cli_main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="小米设备监控部署工具（无界面）")
    ap.add_argument("--soft-host", default="")
    ap.add_argument("--soft-port", type=int, default=22)
    ap.add_argument("--soft-user", default="root")
    ap.add_argument("--soft-pass", default="")
    ap.add_argument("--xiaomi-host", default="")
    ap.add_argument("--xiaomi-port", type=int, default=22)
    ap.add_argument("--xiaomi-user", default="root")
    ap.add_argument("--xiaomi-pass", default="")
    ap.add_argument("--ipk", default="")
    ap.add_argument("--event-port", type=int, default=5199)
    ap.add_argument("--probe-sec", type=int, default=20)
    ap.add_argument("--xiaomi-only", action="store_true",
                    help="只重新下发小米侧脚本（钩子/探活/自愈），不装 ipk；每次都强制覆盖并校验 md5")
    a = ap.parse_args(argv)

    cfg = load_cfg()
    for k in ("soft_host", "soft_user", "soft_pass", "xiaomi_host", "xiaomi_user", "xiaomi_pass", "ipk"):
        v = getattr(a, k)
        if v:
            cfg[k] = v
    cfg["soft_port"] = a.soft_port
    cfg["xiaomi_port"] = a.xiaomi_port
    cfg["event_port"] = a.event_port
    cfg["probe_sec"] = a.probe_sec

    def log(msg):
        print(msg, flush=True)

    d = Deployer(cfg, log)
    if a.xiaomi_only:
        soft = d.soft()
        rc, out = soft.run("uci -q get mi-device-monitor.main.event_key")
        key = out.strip()
        if not key:
            raise SystemExit("读不到软路由上的 event_key，先在页面上保存一次配置")
        rc, out = soft.run("uci -q get network.lan.ipaddr")
        lan = (cfg.get("hook_host") or "").strip() or out.strip() or cfg["soft_host"]
        d.deploy_xiaomi(key, lan, cfg.get("event_port") or 5199, cfg.get("probe_sec") or 20)
        return 0

    d.run_all()
    return 0


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

def gui_main():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, scrolledtext

    cfg = load_cfg()
    logq = queue.Queue()
    root = tk.Tk()
    root.title("小米设备监控 · 部署与配置")
    root.geometry("980x720")
    root.minsize(900, 640)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    try:
        style.configure(".", font=("Microsoft YaHei UI", 9))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 16, "bold"))
        style.configure("Sub.TLabel", foreground="#6b7280")
        style.configure("Card.TLabelframe", padding=10)
        style.configure("Card.TLabelframe.Label", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                        borderwidth=0, padding=(16, 8), font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Accent.TButton", background=[("active", "#1f6fd0"), ("disabled", "#9bbce8")])
        style.configure("TButton", padding=(10, 6))
        style.configure("TNotebook.Tab", padding=(16, 7))
        style.configure("Treeview", rowheight=24)
    except Exception:
        pass

    header = tk.Frame(root, bg="#f4f7fb")
    header.pack(fill="x")
    tk.Label(header, text="小米设备监控", bg="#f4f7fb", fg="#111827",
             font=("Microsoft YaHei UI", 16, "bold")).pack(side="left", padx=(16, 8), pady=12)
    tk.Label(header, text="一键部署 · 事件通道 · 快速探活", bg="#f4f7fb", fg="#6b7280",
             font=("Microsoft YaHei UI", 9)).pack(side="left", pady=16)
    ver_lbl = tk.Label(header, text="未连接", bg="#f4f7fb", fg="#6b7280", font=("Microsoft YaHei UI", 9))
    ver_lbl.pack(side="right", padx=16)

    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=12, pady=(8, 12))

    logq_local = logq

    def log(msg):
        logq_local.put(str(msg))

    def pump():
        try:
            while True:
                msg = logq_local.get_nowait()
                logbox.insert("end", msg + "\n")
                logbox.see("end")
        except queue.Empty:
            pass
        root.after(120, pump)

    # ---------- 连接 ----------
    tab_conn = ttk.Frame(nb)
    nb.add(tab_conn, text="连接")

    def field(parent, text, var, row, col=0, show=None, width=26):
        ttk.Label(parent, text=text).grid(row=row, column=col * 2, sticky="w", padx=(0, 8), pady=4)
        e = ttk.Entry(parent, textvariable=var, show=show, width=width)
        e.grid(row=row, column=col * 2 + 1, sticky="we", padx=(0, 18), pady=4)
        return e

    soft_box = ttk.LabelFrame(tab_conn, text="软路由（装插件、跑监控）", style="Card.TLabelframe")
    soft_box.pack(fill="x", padx=14, pady=(12, 6))
    sv_host = tk.StringVar(value=cfg["soft_host"])
    sv_port = tk.StringVar(value=str(cfg["soft_port"]))
    sv_user = tk.StringVar(value=cfg["soft_user"])
    sv_pass = tk.StringVar(value=cfg["soft_pass"])
    field(soft_box, "IP", sv_host, 0, 0)
    field(soft_box, "SSH 端口", sv_port, 0, 1)
    field(soft_box, "用户", sv_user, 1, 0)
    field(soft_box, "密码", sv_pass, 1, 1, show="*")

    xm_box = ttk.LabelFrame(tab_conn, text="小米路由（被监控的主路由）", style="Card.TLabelframe")
    xm_box.pack(fill="x", padx=14, pady=6)
    xv_host = tk.StringVar(value=cfg["xiaomi_host"])
    xv_port = tk.StringVar(value=str(cfg["xiaomi_port"]))
    xv_user = tk.StringVar(value=cfg["xiaomi_user"])
    xv_pass = tk.StringVar(value=cfg["xiaomi_pass"])
    field(xm_box, "IP", xv_host, 0, 0)
    field(xm_box, "SSH 端口", xv_port, 0, 1)
    field(xm_box, "用户", xv_user, 1, 0)
    field(xm_box, "密码", xv_pass, 1, 1, show="*")

    misc = ttk.LabelFrame(tab_conn, text="安装包与地址", style="Card.TLabelframe")
    misc.pack(fill="x", padx=14, pady=6)
    iv_ipk = tk.StringVar(value=cfg["ipk"])
    ttk.Label(misc, text="ipk").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
    ttk.Entry(misc, textvariable=iv_ipk, width=58).grid(row=0, column=1, sticky="we", padx=(0, 8))
    ttk.Button(misc, text="选择…", command=lambda: iv_ipk.set(
        filedialog.askopenfilename(filetypes=[("ipk", "*.ipk"), ("所有文件", "*.*")]))).grid(row=0, column=2)
    hv_host = tk.StringVar(value=cfg["hook_host"])
    ttk.Label(misc, text="本机地址").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
    ttk.Entry(misc, textvariable=hv_host, width=58).grid(row=1, column=1, sticky="we", padx=(0, 8))
    ttk.Label(misc, text="小米访问软路由用，留空自动取").grid(row=1, column=2, sticky="w")
    misc.columnconfigure(1, weight=1)

    save_pass = tk.BooleanVar(value=cfg.get("save_pass", False))
    ttk.Checkbutton(tab_conn, text="记住密码（明文保存在 deploy_gui.json）",
                    variable=save_pass).pack(anchor="w", padx=16, pady=8)

    # ---------- 部署 ----------
    tab_dep = ttk.Frame(nb)
    nb.add(tab_dep, text="部署")

    bar = ttk.Frame(tab_dep)
    bar.pack(fill="x", padx=14, pady=10)
    b_all = ttk.Button(bar, text="一键部署", style="Accent.TButton")
    b_soft = ttk.Button(bar, text="只装软路由")
    b_xm = ttk.Button(bar, text="只推小米脚本")
    b_check = ttk.Button(bar, text="自检")
    for b in (b_all, b_soft, b_xm, b_check):
        b.pack(side="left", padx=(0, 8))

    ttk.Label(tab_dep, text="顺序：软路由装 ipk → 读事件密钥 → 生成并推送小米侧钩子/探活/自愈 → 自检。",
              style="Sub.TLabel").pack(anchor="w", padx=16)
    logbox = scrolledtext.ScrolledText(tab_dep, height=22, font=("Consolas", 9),
                                       bg="#0f172a", fg="#e2e8f0", insertbackground="#e2e8f0",
                                       relief="flat", padx=10, pady=8)
    logbox.pack(fill="both", expand=True, padx=14, pady=10)

    # ---------- 参数 ----------
    tab_par = ttk.Frame(nb)
    nb.add(tab_par, text="参数")

    ev_box = ttk.LabelFrame(tab_par, text="事件通道（小米路由 → 软路由，秒级上下线）", style="Card.TLabelframe")
    ev_box.pack(fill="x", padx=14, pady=(12, 6))
    ev_on = tk.BooleanVar(value=True)
    ev_port = tk.StringVar(value=str(cfg["event_port"]))
    ev_key = tk.StringVar(value="")
    ev_grace = tk.StringVar(value="60")
    ttk.Checkbutton(ev_box, text="启用事件接收", variable=ev_on).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
    ttk.Label(ev_box, text="监听端口").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
    ttk.Entry(ev_box, textvariable=ev_port, width=12).grid(row=1, column=1, sticky="w")
    ttk.Label(ev_box, text="抖动宽限（秒）").grid(row=1, column=2, sticky="w", padx=(18, 8))
    ttk.Entry(ev_box, textvariable=ev_grace, width=12).grid(row=1, column=3, sticky="w")
    ttk.Label(ev_box, text="密钥").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=3)
    ttk.Entry(ev_box, textvariable=ev_key, width=34).grid(row=2, column=1, columnspan=2, sticky="w")
    ttk.Button(ev_box, text="随机生成", command=lambda: ev_key.set(os.urandom(8).hex())).grid(row=2, column=3, sticky="w")

    pb_box = ttk.LabelFrame(tab_par, text="快速探活（RSSI + ping 判死）", style="Card.TLabelframe")
    pb_box.pack(fill="x", padx=14, pady=6)
    pb_on = tk.BooleanVar(value=True)
    pb_sec = tk.StringVar(value=str(cfg["probe_sec"]))
    pb_fail = tk.StringVar(value="3")
    pb_grace = tk.StringVar(value="30")
    ttk.Checkbutton(pb_box, text="启用快速探活", variable=pb_on).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
    ttk.Label(pb_box, text="周期（秒）").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
    ttk.Entry(pb_box, textvariable=pb_sec, width=12).grid(row=1, column=1, sticky="w")
    ttk.Label(pb_box, text="判死阈值").grid(row=1, column=2, sticky="w", padx=(18, 8))
    ttk.Entry(pb_box, textvariable=pb_fail, width=12).grid(row=1, column=3, sticky="w")
    ttk.Label(pb_box, text="静默宽限（秒）").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=3)
    ttk.Entry(pb_box, textvariable=pb_grace, width=12).grid(row=2, column=1, sticky="w")

    par_bar = ttk.Frame(tab_par)
    par_bar.pack(fill="x", padx=14, pady=10)
    b_read = ttk.Button(par_bar, text="读取当前")
    b_apply = ttk.Button(par_bar, text="保存并应用", style="Accent.TButton")
    b_read.pack(side="left", padx=(0, 8))
    b_apply.pack(side="left")
    auto_repush = tk.BooleanVar(value=True)
    ttk.Checkbutton(par_bar, text="密钥/端口/周期变了自动重推小米脚本", variable=auto_repush).pack(side="left", padx=14)
    ttk.Label(tab_par, text="保存会执行 uci commit、重建事件接收实例并重启服务；重启约 1 秒。",
              style="Sub.TLabel").pack(anchor="w", padx=16)

    # ---------- 状态 ----------
    tab_st = ttk.Frame(nb)
    nb.add(tab_st, text="状态")
    st_bar = ttk.Frame(tab_st)
    st_bar.pack(fill="x", padx=14, pady=8)
    b_refresh = ttk.Button(st_bar, text="刷新")
    b_refresh.pack(side="left")
    st_sum = ttk.Label(st_bar, text="", style="Sub.TLabel")
    st_sum.pack(side="left", padx=12)

    cols = ("name", "ip", "mac", "signal", "type")
    tree = ttk.Treeview(tab_st, columns=cols, show="headings", height=16)
    for c, t, w in (("name", "设备", 220), ("ip", "IP", 130), ("mac", "MAC", 160),
                    ("signal", "信号", 100), ("type", "连接", 80)):
        tree.heading(c, text=t)
        tree.column(c, width=w, anchor="w")
    tree.pack(fill="both", expand=True, padx=14, pady=(0, 10))

    # ---------- 收集配置 ----------
    def collect():
        return {
            "soft_host": sv_host.get().strip(), "soft_port": int(sv_port.get() or 22),
            "soft_user": sv_user.get().strip() or "root", "soft_pass": sv_pass.get(),
            "xiaomi_host": xv_host.get().strip(), "xiaomi_port": int(xv_port.get() or 22),
            "xiaomi_user": xv_user.get().strip() or "root", "xiaomi_pass": xv_pass.get(),
            "ipk": iv_ipk.get().strip(), "hook_host": hv_host.get().strip(),
            "event_port": int(ev_port.get() or 5199), "probe_sec": int(pb_sec.get() or 20),
            "save_pass": save_pass.get(),
        }

    busy = {"n": False}

    def run_async(fn):
        if busy["n"]:
            messagebox.showinfo("提示", "上一个操作还没结束")
            return
        busy["n"] = True
        cfg2 = collect()
        save_cfg(cfg2)

        def worker():
            try:
                fn(Deployer(cfg2, log))
                log("✔ 完成")
            except Exception as e:
                log("✘ 失败：" + str(e))
            finally:
                busy["n"] = False

        threading.Thread(target=worker, daemon=True).start()

    def do_all(dep):
        info = dep.deploy_soft()
        dep.deploy_xiaomi(info["key"], info["lan"])
        dep.self_check(info["key"], info["lan"])

    b_all.config(command=lambda: run_async(do_all))
    b_soft.config(command=lambda: run_async(lambda dep: dep.deploy_soft()))
    b_check.config(command=lambda: run_async(lambda dep: dep.self_check()))

    def do_xm_only(dep):
        soft = dep.soft()
        rc, out = soft.run("uci -q get mi-device-monitor.main.event_key")
        key = out.strip()
        if not key:
            raise RuntimeError("从软路由读取 event_key 失败，请先部署软路由")
        rc, out = soft.run("uci -q get network.lan.ipaddr")
        dep.deploy_xiaomi(key, (dep.cfg.get("hook_host") or "").strip() or out.strip() or dep.cfg["soft_host"])

    b_xm.config(command=lambda: run_async(do_xm_only))

    # 参数读取/保存
    def read_params_ui(dep):
        p = dep.read_params()
        def apply_ui():
            ev_on.set(p.get("event_enable", "1") == "1")
            ev_port.set(p.get("event_port", "5199"))
            ev_key.set(p.get("event_key", ""))
            ev_grace.set(p.get("event_grace", "60"))
            pb_on.set(p.get("probe_enable", "1") == "1")
            pb_sec.set(p.get("probe_sec", "20"))
            pb_fail.set(p.get("probe_fail", "3"))
            pb_grace.set(p.get("silent_grace", "30"))
            log("已读取当前参数")
        root.after(0, apply_ui)

    b_read.config(command=lambda: run_async(read_params_ui))

    def save_params_async():
        if busy["n"]:
            messagebox.showinfo("提示", "上一个操作还没结束")
            return
        p = {
            "event_enable": "1" if ev_on.get() else "0",
            "event_port": ev_port.get().strip() or "5199",
            "event_key": ev_key.get().strip(),
            "event_grace": ev_grace.get().strip() or "60",
            "probe_enable": "1" if pb_on.get() else "0",
            "probe_sec": pb_sec.get().strip() or "20",
            "probe_fail": pb_fail.get().strip() or "3",
            "silent_grace": pb_grace.get().strip() or "30",
        }
        cfg2 = collect()
        save_cfg(cfg2)
        busy["n"] = True

        def worker():
            try:
                dep = Deployer(cfg2, log)
                old = dep.read_params()
                rc, out = dep.apply_params(p)
                log("参数已写入" if rc == 0 else ("写入失败：" + out.strip()[:300]))
                changed = any(old.get(k) != p.get(k) for k in ("event_key", "event_port", "probe_sec"))
                if rc == 0 and changed and auto_repush.get():
                    log("检测到密钥/端口/周期变化，重推小米脚本 ...")
                    rc2, lan = dep.soft().run("uci -q get network.lan.ipaddr")
                    dep.deploy_xiaomi(p["event_key"], (cfg2.get("hook_host") or "").strip() or lan.strip(), p["event_port"], p["probe_sec"])
                log("✔ 完成")
            except Exception as e:
                log("✘ 失败：" + str(e))
            finally:
                busy["n"] = False

        threading.Thread(target=worker, daemon=True).start()

    b_apply.config(command=save_params_async)

    def refresh_status_async():
        if busy["n"]:
            return
        busy["n"] = True
        cfg2 = collect()

        def worker():
            try:
                dep = Deployer(cfg2, log)
                d = dep.status()
                ver = (d.get("ver") or ["?"])[0]
                svc = (d.get("svc") or [""])[0]
                rssi = {}
                for ln in d.get("rssi") or []:
                    p = ln.split("\t")
                    if len(p) >= 2:
                        rssi[p[0].strip().lower()] = p[1].strip()
                types = {}
                for ln in d.get("types") or []:
                    p = ln.split("\t")
                    if len(p) >= 2:
                        types[p[0].strip().lower()] = p[1].strip()
                rows = []
                for ln in d.get("dev") or []:
                    p = ln.split("\t")
                    if len(p) < 4:
                        continue
                    mac = p[0].strip().lower()
                    ip = p[3].strip()
                    name = (p[4].strip() if len(p) >= 5 else "") or mac
                    sig = rssi.get(mac) or (p[5].strip() if len(p) >= 6 else "")
                    t = types.get(mac, "")
                    rows.append((name, ip, mac, sig, t))

                def apply_ui():
                    ver_lbl.config(text=ver)
                    st_sum.config(text="服务：%s · 在线 %d 台 · 有信号 %d 台" % (svc, len(rows), sum(1 for r in rows if r[3])))
                    tree.delete(*tree.get_children())
                    for name, ip, mac, sig, t in rows:
                        if t == "line":
                            disp = "有线"
                        else:
                            disp = (sig + " dBm") if sig else "-"
                        tree.insert("", "end", values=(name, ip, mac, disp, "有线" if t == "line" else "无线"))
                    log("状态已刷新：%s" % ver)
                root.after(0, apply_ui)
            except Exception as e:
                log("✘ 状态读取失败：" + str(e))
            finally:
                busy["n"] = False

        threading.Thread(target=worker, daemon=True).start()

    b_refresh.config(command=refresh_status_async)

    def on_tab(_evt=None):
        if nb.index(nb.select()) == 2:
            pass
    nb.bind("<<NotebookTabChanged>>", on_tab)

    def on_close():
        save_cfg(collect())
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    pump()
    root.mainloop()
    return 0


if __name__ == "__main__":
    if "--cli" in sys.argv:
        sys.exit(cli_main([a for a in sys.argv[1:] if a != "--cli"]))
    sys.exit(gui_main())
