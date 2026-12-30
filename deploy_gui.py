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
import re
import getpass
from contextlib import contextmanager
from pathlib import Path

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
    "-o", "StrictHostKeyChecking=yes",
    "-o", "HostKeyAlgorithms=+ssh-rsa",
    "-o", "ConnectTimeout=10",
]


def ssh_check_result(ok, output):
    """Classify OpenSSH output without accepting or changing its trust records."""
    text = output.lower()
    if ok:
        return "ready", "SSH 已连接"
    if "remote host identification has changed" in text or "offending " in text:
        return "changed", "指纹不一致 · 已拦截"
    if re.search(r"no [^\r\n]+ host key is known for", text):
        return "unknown", "首次连接 · 待核对指纹"
    if "host key verification failed" in text:
        return "trust", "主机身份无法验证 · 已拦截"
    if "mdm_probe_no_marker" in text:
        return "error", "SSH 已登录，但无法执行部署命令"
    if "permission denied" in text or "authentication failed" in text:
        return "auth", "认证失败 · 检查 SSH 密码或密钥"
    if "timed out" in text or "超时" in text:
        return "network", "连接超时 · 检查 IP、端口与网络"
    if "connection refused" in text or "could not resolve" in text or "no route to host" in text:
        return "network", "无法连接 · 检查地址、端口和 SSH 服务"
    return "error", "SSH 检查失败 · 查看详情"


def scan_ssh_host_key(router):
    """Read the presented host key without changing known_hosts."""
    keyscan, keygen = shutil.which("ssh-keyscan"), shutil.which("ssh-keygen")
    if not keyscan or not keygen:
        raise RuntimeError("找不到 Windows OpenSSH 的 ssh-keyscan/ssh-keygen")
    target = router.host if router.port == 22 else "[%s]:%d" % (router.host, router.port)
    try:
        p = subprocess.run([keyscan, "-T", "8", "-p", str(router.port), router.host],
                           capture_output=True, timeout=15)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("无法取得对端主机密钥：ssh-keyscan 超时") from e
    except OSError as e:
        raise RuntimeError("无法取得对端主机密钥：无法启动 ssh-keyscan（%s）" % e) from e
    lines = [x for x in p.stdout.decode("utf-8", "replace").splitlines()
             if x and not x.startswith("#")]
    if not lines:
        detail = (p.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError("无法取得对端主机密钥：ssh-keyscan 未返回公钥（退出码 %d）%s" % (
            p.returncode, "\n" + detail if detail else "，且没有输出错误详情。"))
    keys = {}
    for line in lines:
        fp = subprocess.run([keygen, "-lf", "-"], input=(line + "\n").encode(),
                            capture_output=True, timeout=5)
        if fp.returncode == 0:
            fields = fp.stdout.decode("utf-8", "replace").split()
            parts = line.split()
            if len(fields) >= 2 and fields[1].startswith("SHA256:") and len(parts) == 3:
                keys[fields[1]] = "%s %s %s" % (target, parts[1], parts[2])
    if not keys:
        raise RuntimeError("无法解析对端主机指纹")
    return target, keys


def capture_reported_host_key(router, target, ssh_output):
    """Collect into an isolated scratch record, with all credential methods disabled."""
    offered = set(re.findall(r"SHA256:[A-Za-z0-9+/]{43}(?![A-Za-z0-9+/])", ssh_output))
    if len(offered) != 1:
        raise RuntimeError("无法从严格检查结果确定唯一的新指纹；未修改 SSH 信任记录。")
    with tempfile.TemporaryDirectory(prefix="mdm-ssh-") as folder:
        scratch = Path(folder) / "probe_hosts"
        args = ["ssh", "-F", "none", "-n", "-T", "-p", str(router.port),
                "-o", 'UserKnownHostsFile="' + scratch.as_posix() + '"', "-o", "GlobalKnownHostsFile=none",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "HashKnownHosts=no",
                "-o", "UpdateHostKeys=no", "-o", "BatchMode=yes", "-o", "IdentityAgent=none",
                "-o", "PreferredAuthentications=none",
                "-o", "PubkeyAuthentication=no", "-o", "PasswordAuthentication=no",
                "-o", "KbdInteractiveAuthentication=no", "-o", "HostbasedAuthentication=no",
                "-o", "GSSAPIAuthentication=no", "-o", "HostKeyAlgorithms=+ssh-rsa",
                "-o", "ConnectTimeout=8", "--", "%s@%s" % (router.user, router.host), "exit"]
        p = subprocess.run(args, capture_output=True, timeout=12)
        if not scratch.is_file():
            raise RuntimeError("OpenSSH 也未取得临时主机密钥：\n" + p.stderr.decode("utf-8", "replace").strip())
        lines = [line.split() for line in scratch.read_text(encoding="ascii").splitlines() if line.strip()]
    if len(lines) != 1 or len(lines[0]) != 3 or lines[0][0].lower() != target.lower():
        raise RuntimeError("OpenSSH 临时记录的目标不匹配；未修改 SSH 信任记录。")
    line = " ".join(lines[0])
    fp = subprocess.run(["ssh-keygen", "-E", "sha256", "-lf", "-"],
                        input=(line + "\n").encode("ascii"), capture_output=True, timeout=5)
    fields = fp.stdout.decode("utf-8", "replace").split()
    if fp.returncode != 0 or len(fields) < 2 or fields[1] not in offered:
        raise RuntimeError("两次 SSH 检查得到的指纹不匹配；未修改 SSH 信任记录。")
    return {fields[1]: line}


def known_hosts_path():
    return Path.home() / ".ssh" / "known_hosts"


def known_hosts_snapshot():
    try:
        return known_hosts_path().read_bytes()
    except FileNotFoundError:
        return None


def saved_ssh_fingerprints(target, snapshot):
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        raise RuntimeError("找不到 ssh-keygen")
    if not snapshot:
        return []
    with tempfile.TemporaryDirectory() as folder:
        snapshot_file = Path(folder) / "known_hosts"
        snapshot_file.write_bytes(snapshot)
        p = subprocess.run([keygen, "-F", target, "-f", str(snapshot_file)], capture_output=True, timeout=5)
    lines = [x for x in p.stdout.decode("utf-8", "replace").splitlines()
             if x and not x.startswith("#") and len(x.split()) >= 3]
    if any(line.startswith("@") or "," in line.split()[0] or
           any(ch in line.split()[0] for ch in "*?!") for line in lines):
        raise RuntimeError("此主机使用共享或特殊 SSH 信任记录，工具不会自动修改；请先手动核对。")
    fingerprints = []
    for line in lines:
        fp = subprocess.run([keygen, "-lf", "-"], input=(line + "\n").encode(),
                            capture_output=True, timeout=5)
        if fp.returncode == 0:
            fields = fp.stdout.decode("utf-8", "replace").split()
            if len(fields) >= 2 and fields[1].startswith("SHA256:") and fields[1] not in fingerprints:
                fingerprints.append(fields[1])
    return fingerprints


def replace_saved_ssh_host_key(target, key_line, previous):
    """Preserve other hosts and replace only the key explicitly approved in the UI."""
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        raise RuntimeError("找不到 ssh-keygen")
    dest = known_hosts_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    current = known_hosts_snapshot()
    if current != previous:
        raise RuntimeError("SSH 信任记录在确认期间已变化，请重新检查")
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        staged = Path(folder) / "known_hosts"
        staged.write_bytes(current or b"")
        if current:
            subprocess.run([keygen, "-R", target, "-f", str(staged)],
                           capture_output=True, timeout=10, check=True)
        with staged.open("ab") as f:
            prefix = staged.read_bytes()
            if prefix and not prefix.endswith(b"\n"):
                f.write(b"\n")
            f.write((key_line + "\n").encode("ascii"))
        if known_hosts_snapshot() != current:
            raise RuntimeError("SSH 信任记录刚刚被其他程序修改，请重新检查")
        staged.replace(dest)


def _shell_single_quote(value, name):
    """Quote a value embedded in a generated POSIX shell script."""
    value = str(value)
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError("%s 不能包含换行或空字符" % name)
    return "'" + value.replace("'", "'\\''") + "'"


def _validate_host(value):
    value = str(value).strip()
    if not value or len(value) > 253 or not re.fullmatch(r"[A-Za-z0-9_.:\[\]-]+", value):
        raise ValueError("软路由地址包含非法字符")
    return value


def _validate_key(value):
    value = str(value).strip()
    if not re.fullmatch(r"[0-9A-Fa-f]{16,128}", value):
        raise ValueError("事件密钥必须是十六进制字符串")
    return value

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

    def _env(self, use_password=False):
        env = os.environ.copy()
        if use_password:
            env["SSH_ASKPASS"] = ensure_askpass()
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env["DISPLAY"] = ":0"
            env["MDM_PW"] = self.password
        return env

    def _auth_opts(self, use_password=False):
        if use_password:
            return ["-o", "BatchMode=no", "-o", "PreferredAuthentications=keyboard-interactive,password",
                    "-o", "KbdInteractiveAuthentication=yes",
                    "-o", "PasswordAuthentication=yes", "-o", "NumberOfPasswordPrompts=1"]
        return ["-o", "BatchMode=yes"]

    def _execute(self, command, operands, timeout):
        def attempt(use_password=False):
            return subprocess.run(command + SSH_OPTS + self._auth_opts(use_password) + operands,
                                  capture_output=True, timeout=timeout, env=self._env(use_password))

        def output(p):
            return ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "replace")

        try:
            p = attempt()
            if self.password and p.returncode == 255 and ssh_check_result(False, output(p))[0] == "auth":
                p = attempt(use_password=True)
        except subprocess.TimeoutExpired:
            return -1, "SSH 操作超时：%s:%d" % (self.host, self.port)
        return p.returncode, output(p)

    def run(self, cmd, timeout=90):
        return self._execute(["ssh", "-p", str(self.port)], ["%s@%s" % (self.user, self.host), cmd], timeout)

    def check(self):
        rc, out = self.run("printf '%s\\n' MDM_OK", timeout=30)
        if rc == 0 and "MDM_OK" not in [line.strip() for line in out.splitlines()]:
            return False, "MDM_PROBE_NO_MARKER：登录进程已退出，但远程命令没有返回标记。请检查账号是否允许执行非交互式 SSH 命令。\n" + out
        return rc == 0, out

    def put(self, remote, data):
        # The caller owns and cleans the private deployment directory.
        if isinstance(data, str):
            data = data.encode("utf-8")
        b64 = base64.b64encode(data).decode("ascii")
        tmp = _shell_single_quote(remote + ".b64", "上传暂存文件")
        dest = _shell_single_quote(remote, "上传目标")
        rc, out = self.run("umask 077; : > " + tmp)
        if rc != 0:
            raise RuntimeError("创建上传暂存文件失败：" + out.strip()[:200])
        for i in range(0, len(b64), 3000):
            rc, _ = self.run("printf '%%s' '%s' >> %s" % (b64[i:i + 3000], tmp))
            if rc != 0:
                raise RuntimeError("上传分片失败（退出码 %s）" % rc)
        rc, out = self.run("umask 077; base64 -d %s > %s && rm -f %s" % (tmp, dest, tmp))
        if rc != 0:
            raise RuntimeError("解码失败：%s" % out.strip()[:200])

    def scp_put(self, local, remote):
        rc, out = self._execute(["scp", "-P", str(self.port)],
                                [local, "%s@%s:%s" % (self.user, self.host, remote)], 300)
        if rc != 0:
            raise RuntimeError("scp 失败：" + out[:300])

    def scp_dir(self, local_dir, remote_path):
        """递归推目录到远程（remote_path 是目标目录路径，不含 source 名）"""
        rc, out = self._execute(["scp", "-r", "-P", str(self.port)],
                                [local_dir, "%s@%s:%s" % (self.user, self.host, remote_path)], 600)
        if rc != 0:
            raise RuntimeError("scp -r 失败：" + out[:300])


# --------------------------------------------------------------------------
# 脚本渲染 / 安装脚本
# --------------------------------------------------------------------------

def _read_text(rel):
    with open(os.path.join(BASE, rel), "r", encoding="utf-8") as f:
        return f.read()


def render_probe(host, port, key, iv):
    host = _validate_host(host)
    key = _validate_key(key)
    s = _read_text(os.path.join("root", "usr", "lib", "mdm", "mdm-xiaomi-probe.sh.tpl"))
    return (s.replace("__HOST__", _shell_single_quote(host, "主机地址")[1:-1])
             .replace("__PORT__", str(int(port))).replace("__KEY__", _shell_single_quote(key, "事件密钥")[1:-1])
             .replace("__IV__", str(int(iv)))
             .replace("__VER__", VERSION))


def render_hook(host, port, key):
    host = _validate_host(host)
    key = _validate_key(key)
    s = _read_text(os.path.join("root", "usr", "lib", "mdm", "mdm-hook.sh.tpl"))
    return (s.replace("__HOST__", _shell_single_quote(host, "主机地址")[1:-1])
             .replace("__PORT__", str(int(port))).replace("__KEY__", _shell_single_quote(key, "事件密钥")[1:-1])
             .replace("__VER__", VERSION))


def render_ensure():
    return _read_text(os.path.join("root", "usr", "lib", "mdm", "mdm-ensure.sh"))


CRON_MODES = {"keep": "保持现状", "enable": "启用每分钟自愈", "disable": "关闭本插件定时自愈"}
BOOT_MODES = {"keep": "保持现状", "enable": "启用监控开机启动", "disable": "关闭监控开机启动"}


def render_watchdog_schedule(mode):
    if mode not in CRON_MODES:
        raise ValueError("未知的定时自愈模式")
    if mode == "keep":
        return ""
    return "\n".join([
        "CRON=/etc/crontabs/root",
        "if [ -f \"$CRON\" ] || [ '%s' = enable ]; then" % mode,
        "  mkdir -p /etc/crontabs",
        "  TMP_CRON=$(mktemp /etc/crontabs/.mdm-cron.XXXXXXXX)",
        "  trap 'rm -f \"$TMP_CRON\"' EXIT",
        "  [ ! -f \"$CRON\" ] || awk '! (NF == 6 && ($1 == \"*/1\" || $1 == \"*\") && $2 == \"*\" && $3 == \"*\" && $4 == \"*\" && $5 == \"*\" && $6 == \"/data/mdm/ensure.sh\")' \"$CRON\" > \"$TMP_CRON\"",
        *(["  printf '%s\\n' '*/1 * * * * /data/mdm/ensure.sh' >> \"$TMP_CRON\""] if mode == "enable" else []),
        "  if ! cmp -s \"$TMP_CRON\" \"$CRON\"; then cat \"$TMP_CRON\" > \"$CRON\"; fi",
        "  rm -f \"$TMP_CRON\"",
        "  trap - EXIT",
        "fi",
        "",
    ])


def render_boot_schedule(mode):
    if mode not in BOOT_MODES:
        raise ValueError("未知的开机启动模式")
    if mode == "keep":
        return ""
    section = "firewall.mdm_monitor_boot"
    path = "/data/mdm/firewall-start.sh"
    lines = [
        'MDM_SECTION=' + section,
        'MDM_PATH=' + path,
        'if uci -q get "$MDM_SECTION" >/dev/null; then',
        '  if [ "$(uci -q get "$MDM_SECTION")" != include ] || [ "$(uci -q get "$MDM_SECTION.path")" != "$MDM_PATH" ]; then',
        '    echo "开机启动配置同名但不属于本插件，未变更" >&2; exit 1',
        '  fi',
        'fi',
        'if [ -n "$(uci -q changes firewall)" ]; then',
        '  echo "防火墙有未保存的修改，请先处理，再设置监控开机启动" >&2; exit 1',
        'fi',
    ]
    if mode == "enable":
        lines += [
            'cat > "$MDM_PATH" <<\'MDM_BOOT\'',
            '#!/bin/sh',
            'if [ -r /data/mdm/ensure.sh ]; then',
            '    (sh /data/mdm/ensure.sh </dev/null >/dev/null 2>&1) &',
            'fi',
            'MDM_BOOT',
            'chmod 755 "$MDM_PATH"',
            'uci set "$MDM_SECTION=include"',
            'uci set "$MDM_SECTION.type=script"',
            'uci set "$MDM_SECTION.path=$MDM_PATH"',
            'uci set "$MDM_SECTION.enabled=1"',
            'uci commit firewall',
        ]
    else:
        lines += [
            'if uci -q get "$MDM_SECTION" >/dev/null; then',
            '  uci delete "$MDM_SECTION"',
            '  uci commit firewall',
            'fi',
        ]
    return "\n".join(lines) + "\n"


def build_install_script(soft_ip, key, port, iv, watchdog="keep", boot="keep"):
    hook = render_hook(soft_ip, port, key)
    probe = render_probe(soft_ip, port, key, iv)
    ensure = render_ensure()
    s = "#!/bin/sh\n"
    s += "# 小米设备监控 · 一键安装到小米路由（事件钩子 + RSSI 探活 + 开机自愈）\n"
    s += "set -e\n"
    s += "mkdir -p /data/mdm /etc/iwevent.d\n"
    s += "cat > /data/mdm/mdm.sh <<'MDM_HOOK'\n" + hook + "\nMDM_HOOK\n"
    s += "cat > /data/mdm/xiaomi-probe.sh <<'MDM_PROBE'\n" + probe + "\nMDM_PROBE\n"
    s += "cat > /data/mdm/ensure.sh <<'MDM_ENSURE'\n" + ensure + "\nMDM_ENSURE\n"
    s += "chmod 755 /data/mdm/mdm.sh /data/mdm/xiaomi-probe.sh /data/mdm/ensure.sh\n"
    s += "cp -f /data/mdm/mdm.sh /etc/iwevent.d/mdm.sh\n"
    s += "chmod 755 /etc/iwevent.d/mdm.sh\n"
    s += render_boot_schedule(boot)
    s += render_watchdog_schedule(watchdog)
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

    @contextmanager
    def deployment_workspace(self, router):
        rc, out = router.run("umask 077; mktemp -d /tmp/mdm-deploy.XXXXXXXX", timeout=20)
        matches = [path for path in out.splitlines() if re.fullmatch(r"/tmp/mdm-deploy\.[A-Za-z0-9]{8}", path)]
        if rc != 0 or len(matches) != 1:
            raise RuntimeError("无法创建独立的部署暂存目录：" + out.strip()[:300])
        path = matches[0]
        quoted = _shell_single_quote(path, "部署暂存目录")
        try:
            yield path
        finally:
            try:
                rc, _ = router.run("rm -rf " + quoted + " && [ ! -e " + quoted + " ]", timeout=20)
            except Exception:
                rc = -1
            if rc == 0:
                self.log("   已清理本次部署暂存目录。")
            else:
                self.log("   警告：无法确认本次部署目录已清理：" + path)

    def deploy_soft(self):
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

        with self.deployment_workspace(r) as stage:
            self.log("   上传源码到软路由独立暂存目录 ...")
            rc, out = r.run("mkdir " + _shell_single_quote(stage + "/src", "源码暂存目录"))
            if rc != 0:
                raise RuntimeError("创建源码暂存目录失败：" + out.strip()[:300])
            for sub in ("root", "ucode"):
                src_dir = os.path.join(BASE, sub)
                if not os.path.isdir(src_dir):
                    raise RuntimeError("找不到源码目录 %s" % src_dir)
                r.scp_dir(src_dir, stage + "/src/")
            build = _shell_single_quote(stage + "/build.sh", "构建脚本")
            r.scp_put(build_sh, stage + "/build.sh")

            self.log("   在路由器上构建 ipk ...")
            rc, out = r.run("sh " + build + " " + _shell_single_quote(stage, "部署暂存目录") + " 2>&1", timeout=120)
            if rc != 0 or "BUILD_OK" not in out.splitlines():
                self.log(out.strip()[-900:])
                raise RuntimeError("路由器侧构建失败")
            self.log("   安装中（opkg install）...")
            ipk = _shell_single_quote(stage + "/mdm-1.24.ipk", "IPK 路径")
            rc, out = r.run("opkg install " + ipk + " 2>&1", timeout=240)
            rc2, ver = r.run("opkg list-installed 2>/dev/null | grep mi-device")
            if rc != 0 or rc2 != 0 or "luci-app-mi-device-monitor" not in ver:
                self.log(out.strip()[-900:])
                raise RuntimeError("opkg install 失败")
            self.log("   " + ver.strip())

        return self.xiaomi_target()

    def xiaomi_target(self):
        params = self.read_params()
        key = params.get("event_key", "")
        if not key:
            raise RuntimeError("读不到软路由上的事件密钥，请先配置软路由插件")
        rc, out = self.soft().run("uci -q get network.lan.ipaddr")
        lan = (self.cfg.get("hook_host") or "").strip()
        lan = lan or (out.strip().split('/')[0] if rc == 0 else "") or self.cfg["soft_host"]
        return {"key": key, "lan": lan, "port": int(params.get("event_port") or 5199),
                "iv": int(params.get("probe_sec") or 20)}

    def deploy_xiaomi(self, key, lan, port=None, iv=None):
        r = self.xiaomi()
        self.log("② 连接小米路由 %s ..." % r.host)
        ok, out = r.check()
        if not ok:
            raise RuntimeError("连不上小米路由：%s" % out.strip()[:200])
        self.log("   已连接")
        self.log("   上报目标：%s:%s" % (lan, port or self.cfg.get("event_port") or 5199))
        watchdog = self.cfg.get("xiaomi_watchdog", "keep")
        boot = self.cfg.get("xiaomi_boot", "keep")
        script = build_install_script(lan, key, port or self.cfg.get("event_port") or 5199,
                                       iv or self.cfg.get("probe_sec") or 20, watchdog, boot)
        self.log("   小米侧定时自愈：" + CRON_MODES[watchdog])
        self.log("   小米侧开机启动：" + BOOT_MODES[boot])
        self.log("   生成安装脚本（钩子 + 探活 + 自愈）...")
        with self.deployment_workspace(r) as stage:
            installer = stage + "/install.sh"
            quoted = _shell_single_quote(installer, "小米部署脚本")
            r.put(installer, script)
            rc, out = r.run("sh -n " + quoted + " && sh " + quoted, timeout=120)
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
        soft, xm = self.soft(), self.xiaomi()
        for label, router in (("软路由", soft), ("小米路由", xm)):
            ok, out = router.check()
            if not ok:
                raise RuntimeError("%s SSH 检查失败：\n%s" % (label, out.strip()))
        rc, out = soft.run("opkg list-installed 2>/dev/null | grep mi-device")
        if rc != 0:
            raise RuntimeError("未能确认软路由插件已安装：\n" + out.strip())
        self.log("   软路由：%s" % out.strip())
        port = int(self.read_params().get("event_port") or 5199)
        rc, out = soft.run("netstat -ln 2>/dev/null | grep -c ':%d '" % port)
        self.log("   事件端口 %d：%s 个监听" % (port, out.strip()))
        rc, out = soft.run("/etc/init.d/mi-device-monitor status 2>&1 | head -1")
        self.log("   服务：%s" % out.strip())
        rc, out = soft.run("cat /tmp/mi-device-monitor/rssi.tsv 2>/dev/null")
        self.log("   RSSI：" + ("\n   " + out.strip().replace("\n", "\n   ") if out.strip() else "暂无数据"))
        rc, out = xm.run("ls -l /etc/iwevent.d/mdm.sh /data/mdm/xiaomi-probe.sh; "
                         "grep -m1 '^V=' /data/mdm/xiaomi-probe.sh; "
                         "grep -m1 'mdm-probe.last' /data/mdm/xiaomi-probe.sh; "
                         "cat /tmp/mdm-probe.hb /tmp/mdm-probe.last 2>/dev/null; "
                         "tail -n 8 /tmp/mdm-probe.log 2>/dev/null")
        self.log("   小米路由：\n   " + out.strip().replace("\n", "\n   "))
        rc, out = soft.run("/usr/bin/mi-device-monitor diag 2>&1")
        if rc != 0:
            raise RuntimeError("读取软路由诊断失败：\n" + out.strip())
        self.log("   软路由诊断：\n   " + out.strip().replace("\n", "\n   "))
        diag = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if diag.get("probe_on") == "0":
            self.log("   快速探活已关闭，不要求小米侧上报。")
            return
        try:
            age = int(diag.get("probe_hb_age", "-1"))
            window = max(180, int(diag.get("probe_sec", "20")) * 3)
        except ValueError:
            age, window = -1, 180
        if 0 <= age <= window and diag.get("ver_xiaomi"):
            self.log("   已收到小米探活：%s 秒前，脚本 v%s。" % (age, diag["ver_xiaomi"]))
            return
        target = self.xiaomi_target()
        reachability = self.check_probe_endpoint(xm, target)
        self.log("   从小米访问探活配置接口：" + reachability)
        raise RuntimeError("探活上报未验证：软路由尚无近期、带版本号的心跳。"
                           "若刚部署，等一个探活周期再自检。")

    def check_probe_endpoint(self, xm, target):
        # Read-only endpoint: do not synthesize a heartbeat that masks the problem.
        url = "http://%s:%d/cgi-bin/cfg?k=%s" % (
            _validate_host(target["lan"]), target["port"], _validate_key(target["key"]))
        rc, out = xm.run("command -v curl >/dev/null 2>&1 || exit 127; "
                         "curl -sS -m 5 -o /dev/null -w '%{http_code}' " + _shell_single_quote(url, "上报地址"),
                         timeout=15)
        match = re.search(r"(?<!\d)([1-5]\d\d)$", out.strip())
        if rc == 127:
            return "小米路由未找到 curl"
        if rc == 0 and match:
            status = match[1]
            return {"200": "HTTP 200，地址和当前密钥可用；继续检查探活脚本上报日志",
                    "403": "HTTP 403，请核对事件密钥和 uhttpd 访问限制",
                    "404": "HTTP 404，请核对 uhttpd 实例和 CGI 路径"}.get(status, "HTTP " + status)
        return "连接失败（退出码 %s）；检查两台路由之间的端口可达性" % rc

    def run_all(self):
        self.log("=== 开始部署 ===")
        info = self.deploy_soft()
        self.deploy_xiaomi(**info)
        self.self_check(info["key"], info["lan"])
        self.log("=== 完成 ===")

    # -- 参数 / 状态 --
    def read_params(self):
        r = self.soft()
        cmd = "for k in " + " ".join(PARAM_KEYS) + \
              '; do printf "%s=%s\\n" "$k" "$(uci -q get mi-device-monitor.main.$k)"; done'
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
    cfg["xiaomi_watchdog"] = "keep"  # 修改 cron 必须在本次会话明确选择
    cfg["xiaomi_boot"] = "keep"
    cfg.setdefault("save_pass", False)
    return cfg


def save_cfg(cfg):
    data = dict(cfg)
    if not data.get("save_pass"):
        data["soft_pass"] = ""
        data["xiaomi_pass"] = ""
    with open(CONF_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    # deploy_gui.json is ignored by Git; also remove inherited ACL entries so
    # saved router credentials are readable only by the current Windows user.
    if os.name == "nt":
        try:
            subprocess.run(
                ["icacls", CONF_PATH, "/inheritance:r", "/grant:r",
                 "%s:(F)" % getpass.getuser()],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                check=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass


def try_save_cfg(cfg, warn):
    """Saving local preferences is optional; the current form stays usable."""
    try:
        save_cfg(cfg)
    except OSError as e:
        reason = e.strerror or type(e).__name__
        warn("无法保存本地配置（%s）。" % reason)
        return False
    return True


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
    ap.add_argument("--xiaomi-watchdog", choices=CRON_MODES, default="keep",
                    help="小米侧定时自愈：keep 保持现状、enable 启用、disable 关闭")
    ap.add_argument("--xiaomi-boot", choices=BOOT_MODES, default="keep",
                    help="小米侧监控开机启动：keep 保持现状、enable 启用、disable 关闭")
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
    cfg["xiaomi_watchdog"] = a.xiaomi_watchdog
    cfg["xiaomi_boot"] = a.xiaomi_boot

    def log(msg):
        print(msg, flush=True)

    d = Deployer(cfg, log)
    if a.xiaomi_only:
        d.deploy_xiaomi(**d.xiaomi_target())
        return 0

    d.run_all()
    return 0


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

def gui_main():
    import tkinter as tk
    from tkinter import ttk, messagebox, scrolledtext

    cfg = load_cfg()
    logq = queue.Queue()
    root = tk.Tk()
    root.title("小米设备监控 · 部署与配置")
    root.geometry("1000x730")
    root.minsize(875, 645)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    try:
        style.configure(".", font=("Microsoft YaHei UI", 9))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 16, "bold"))
        style.configure("Sub.TLabel", foreground="#6b7280")
        style.configure("Card.TLabelframe", padding=14)
        for name, color in (("Ready", "#087443"), ("Warn", "#925407"), ("Error", "#b42318")):
            style.configure(name + ".TLabel", foreground=color, font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Card.TLabelframe.Label", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                        borderwidth=0, padding=(16, 8), font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Accent.TButton", background=[("active", "#1f6fd0"), ("disabled", "#9bbce8")])
        style.configure("TButton", padding=(10, 6))
        style.configure("TNotebook.Tab", padding=(16, 7))
        style.configure("Treeview", rowheight=24)
    except Exception:
        pass

    header = tk.Frame(root, bg="#101e35")
    header.pack(fill="x")
    tk.Label(header, text="小米设备监控", bg="#101e35", fg="#ffffff",
             font=("Microsoft YaHei UI", 17, "bold")).pack(side="left", padx=(22, 14), pady=15)
    tk.Label(header, text="部署控制台", bg="#101e35", fg="#a8bedc",
             font=("Microsoft YaHei UI", 10)).pack(side="left", pady=16)
    ver_lbl = tk.Label(header, text="等待连接检查", bg="#101e35", fg="#d0e0f8", font=("Microsoft YaHei UI", 9))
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
    nb.add(tab_conn, text="1 连接检查")
    intro = ttk.Frame(tab_conn, padding=(16, 12, 16, 4))
    intro.pack(fill="x")
    ttk.Label(intro, text="连接你的两台路由器", style="Title.TLabel").pack(anchor="w")
    ttk.Label(intro, text="使用各自的 SSH 账号；如果使用 SSH 密钥，密码留空。验证成功后再前往部署。",
              style="Sub.TLabel").pack(anchor="w", pady=(3, 0))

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

    router_cards = {
        "soft": ("软路由", soft_box, (sv_host, sv_port, sv_user, sv_pass)),
        "xiaomi": ("小米路由", xm_box, (xv_host, xv_port, xv_user, xv_pass)),
    }
    connection = {}
    connection_pending = {"active": False, "remaining": []}
    connection_actions = []
    both_routers = ("soft", "xiaomi")
    for name, (_, box, variables) in router_cards.items():
        box.columnconfigure(1, weight=1)
        box.columnconfigure(3, weight=1)
        status = ttk.Label(box, text="未检查", style="Sub.TLabel")
        status.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        check = ttk.Button(box, text="检查 SSH")
        check.grid(row=2, column=3, sticky="e", pady=(8, 0))
        detail = ttk.Button(box, text="详情", state="disabled")
        detail.grid(row=2, column=2, sticky="e", padx=(0, 8), pady=(8, 0))
        connection[name] = {"status": status, "check": check, "detail": detail,
                            "state": "idle", "output": "", "revision": 0}

    misc = ttk.LabelFrame(tab_conn, text="可选设置", style="Card.TLabelframe")
    misc.pack(fill="x", padx=14, pady=6)
    iv_ipk = tk.StringVar(value=cfg["ipk"])
    hv_host = tk.StringVar(value=cfg["hook_host"])
    ttk.Label(misc, text="上报地址").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
    ttk.Entry(misc, textvariable=hv_host, width=26).grid(row=0, column=1, sticky="we", padx=(0, 8))
    ttk.Label(misc, text="小米访问软路由的地址；留空自动读取 LAN IP。", style="Sub.TLabel").grid(row=0, column=2, sticky="w")
    misc.columnconfigure(1, weight=1)

    save_pass = tk.BooleanVar(value=cfg.get("save_pass", False))
    ttk.Checkbutton(tab_conn, text="记住密码（明文保存在 deploy_gui.json）",
                    variable=save_pass).pack(anchor="w", padx=16, pady=(3, 0))
    next_bar = ttk.Frame(tab_conn, padding=(16, 10))
    next_bar.pack(fill="x")
    b_check_all = ttk.Button(next_bar, text="检查两台路由器", style="Accent.TButton")
    b_check_all.pack(side="left", padx=(0, 8))
    b_continue = ttk.Button(next_bar, text="前往部署 →", state="disabled")
    b_continue.pack(side="left", padx=(0, 12))
    flow_status = ttk.Label(next_bar, text="等待检查", style="Sub.TLabel")
    flow_status.pack(side="left")

    # ---------- 部署 ----------
    tab_dep = ttk.Frame(nb)
    nb.add(tab_dep, text="2 部署")
    ttk.Label(tab_dep, text="选择部署方式", style="Title.TLabel").pack(anchor="w", padx=16, pady=(12, 2))
    ttk.Label(tab_dep, text="已在 iStore 安装 IPK？请选择「只推小米脚本」，不会重装软路由。",
              style="Sub.TLabel").pack(anchor="w", padx=16)

    bar = ttk.Frame(tab_dep)
    bar.pack(fill="x", padx=14, pady=10)
    b_all = ttk.Button(bar, text="一键部署", style="Accent.TButton")
    b_soft = ttk.Button(bar, text="只装软路由")
    b_xm = ttk.Button(bar, text="只推小米脚本")
    b_check = ttk.Button(bar, text="部署后自检")
    for b in (b_all, b_soft, b_xm, b_check):
        b.pack(side="left", padx=(0, 8))

    mode_bar = ttk.Frame(tab_dep)
    mode_bar.pack(fill="x", padx=16, pady=(0, 8))
    ttk.Label(mode_bar, text="小米侧定时自愈：").pack(side="left")
    watchdog_mode = tk.StringVar(value=CRON_MODES["keep"])
    ttk.Combobox(mode_bar, textvariable=watchdog_mode, values=list(CRON_MODES.values()),
                 state="readonly", width=21).pack(side="left", padx=(0, 10))
    ttk.Label(mode_bar, text="关闭后需有其他启动方式才能在重启后自动恢复。",
              style="Sub.TLabel").pack(side="left")
    boot_bar = ttk.Frame(tab_dep)
    boot_bar.pack(fill="x", padx=16, pady=(0, 8))
    ttk.Label(boot_bar, text="小米侧开机启动：").pack(side="left")
    boot_mode = tk.StringVar(value=BOOT_MODES["keep"])
    ttk.Combobox(boot_bar, textvariable=boot_mode, values=list(BOOT_MODES.values()),
                 state="readonly", width=21).pack(side="left", padx=(0, 10))
    ttk.Label(boot_bar, text="独立启动项，不改 SSH 启动，也不重启防火墙。",
              style="Sub.TLabel").pack(side="left")

    def connection_cfg(name):
        host, port, user, password = (v.get() for v in router_cards[name][2])
        host, port = _validate_host(host), int(port or 22)
        user = user.strip() or "root"
        if host.startswith("-") or user.startswith("-") or not 1 <= port <= 65535:
            raise ValueError("请输入有效的路由器地址及 1–65535 的 SSH 端口。")
        return Router(host.strip("[]"), port, user, password)

    def set_connection(name, state, text, output=""):
        item = connection[name]
        item["state"], item["output"] = state, output
        item["status"].config(text=text, style={"ready":"Ready.TLabel", "changed":"Error.TLabel",
            "auth":"Error.TLabel", "unknown":"Warn.TLabel", "trust":"Error.TLabel",
            "network":"Error.TLabel", "error":"Error.TLabel"}.get(state, "Sub.TLabel"))
        item["detail"].config(state="normal" if output else "disabled")
        good = all(connection[n]["state"] == "ready" for n in connection)
        b_continue.config(state="normal" if good else "disabled")
        for action, required in connection_actions:
            action.config(state="normal" if all(connection[n]["state"] == "ready" for n in required)
                          else "disabled")
        flow_status.config(text="两台 SSH 已验证，可以部署" if good else "需先成功验证两台 SSH",
                           style="Ready.TLabel" if good else "Sub.TLabel")
        ver_lbl.config(text="两台路由器已连接" if good else "连接检查未完成")

    def show_connection_detail(name):
        item = connection[name]
        text = item["output"] or "没有附加信息。"
        messagebox.showinfo(router_cards[name][0] + " · 连接详情", text, parent=root)

    def check_connection(name):
        if connection_pending["active"]:
            return
        item = connection[name]
        item["revision"] += 1
        revision = item["revision"]
        try:
            router = connection_cfg(name)
        except ValueError:
            set_connection(name, "error", "请检查路由器地址和 SSH 端口")
            next_connection()
            return
        set_connection(name, "checking", "正在检查…")
        connection_pending["active"] = True
        for check_item in connection.values():
            check_item["check"].config(state="disabled")
        b_check_all.config(state="disabled")
        flow_status.config(text="正在检查 SSH…", style="Sub.TLabel")

        def worker(accepted=None):
            output = "（尚未取得 OpenSSH 检查输出）"
            try:
                if accepted is not None:
                    try:
                        replace_saved_ssh_host_key(*accepted)
                    except Exception as e:
                        raise RuntimeError("保存已确认的 SSH 主机指纹失败：%s" % e) from e
                ok, output = router.check()
                state, summary = ssh_check_result(ok, output)
                if accepted is not None and not ok:
                    output = ("主机指纹已按你的确认保存，但 SSH 登录仍失败。\n"
                              "请检查账号、认证方式和远程命令权限。\n\n" + output)
                if accepted is None and state in ("unknown", "changed"):
                    target = router.host if router.port == 22 else "[%s]:%d" % (router.host, router.port)
                    snapshot = known_hosts_snapshot()
                    saved = saved_ssh_fingerprints(target, snapshot)
                    if state == "changed" and not saved:
                        raise RuntimeError("找不到此主机在默认 SSH 信任文件中的旧记录；未修改任何记录。\n" + output)
                    try:
                        _, keys = scan_ssh_host_key(router)
                    except RuntimeError as e:
                        try:
                            keys = capture_reported_host_key(router, target, output)
                        except (RuntimeError, OSError, subprocess.SubprocessError) as fallback:
                            raise RuntimeError("%s\n\n备用检查：%s" % (e, fallback)) from fallback
                    root.after(0, lambda: ask_user(state, target, keys, snapshot, saved, output))
                    return
                if not ok:
                    output = ("目标：%s@%s；SSH 端口：%d\n\n%s" %
                              (router.user, router.host, router.port, output.strip()))
                root.after(0, lambda: finish_connection(name, revision, state, summary, output.strip()))
            except Exception as e:
                detail = str(e)
                if "保存已确认的 SSH 主机指纹失败" in detail:
                    summary = "保存已确认的主机指纹失败"
                elif "共享或特殊 SSH 信任记录" in detail:
                    summary = "此信任记录格式不支持自动更新"
                elif "无法取得对端主机密钥" in detail:
                    summary = "读取 SSH 主机指纹失败"
                    detail = ("目标：%s@%s；SSH 端口：%d\n\n%s\n\n"
                              "OpenSSH 首次检查输出：\n%s\n\n"
                              "如果你使用其他 SSH 客户端，请确认它连接到同一 IP 和端口。"
                              "此检查不会修改 known_hosts。") % (
                                  router.user, router.host, router.port, detail, output.strip())
                elif "无法解析对端主机指纹" in detail:
                    summary = "解析 SSH 主机指纹失败"
                elif "找不到此主机" in detail:
                    summary = "定位旧 SSH 指纹失败"
                else:
                    summary = "检查 SSH 时出错"
                root.after(0, lambda error=detail, text=summary: finish_connection(
                    name, revision, "error", text, error))

        def ask_user(state, target, keys, snapshot, saved, output):
            if item["revision"] != revision:
                finish_connection(name, revision, state, "", "")
                return
            set_connection(name, state, "等待核对主机指纹", output.strip())
            reported = set(re.findall(r"SHA256:[A-Za-z0-9+/]{43}(?![A-Za-z0-9+/])", output))
            if reported and not reported.intersection(keys):
                finish_connection(name, revision, state, "两次检查的指纹不同 · 未修改", output.strip())
                return
            candidates = [fp for fp in keys if not reported or fp in reported]
            chosen = next((fp for fp in candidates if keys[fp].split()[1] == "ssh-ed25519"), candidates[0])
            detail = ("目标：%s\n\n已保存指纹：\n%s\n\n当前指纹：\n%s\n\n"
                      "确认是你的路由器后，按「是」接受并继续登录；按「否」取消，不修改记录。") % (
                          target, "\n".join(saved) or "无（首次连接）", chosen)
            title = ("SSH 主机指纹已变化" if state == "changed" else "首次连接 SSH")
            if not messagebox.askyesno(title + " · " + router_cards[name][0], detail,
                                      parent=root, icon="warning", default="no"):
                finish_connection(name, revision, state, "未接受指纹 · 已取消", detail)
                return
            if item["revision"] != revision:
                finish_connection(name, revision, state, "", "")
                return
            set_connection(name, "checking", "保存已确认指纹并重试…")
            threading.Thread(target=worker, args=((target, keys[chosen], snapshot),), daemon=True).start()

        threading.Thread(target=worker, daemon=True).start()

    def finish_connection(name, revision, state, summary, detail):
        item = connection[name]
        if item["revision"] == revision:
            set_connection(name, state, summary, detail)
        connection_pending["active"] = False
        for check_item in connection.values():
            check_item["check"].config(state="normal")
        b_check_all.config(state="normal")
        next_connection()

    for name, item in connection.items():
        item["check"].config(command=lambda n=name: check_connection(n))
        item["detail"].config(command=lambda n=name: show_connection_detail(n))
        for var in router_cards[name][2]:
            var.trace_add("write", lambda *_args, n=name: invalidate_connection(n))

    def invalidate_connection(name):
        item = connection[name]
        item["revision"] += 1
        set_connection(name, "idle", "配置已改变 · 请重新检查")

    def check_both():
        if not connection_pending["active"]:
            connection_pending["remaining"] = ["soft", "xiaomi"]
            next_connection()

    def next_connection():
        remaining = connection_pending["remaining"]
        if remaining:
            check_connection(remaining.pop(0))

    def continue_to_deploy():
        if not all(connection[n]["state"] == "ready" for n in connection):
            return
        nb.select(tab_dep)

    b_check_all.config(command=check_both)
    b_continue.config(command=continue_to_deploy)

    connection_actions.append((b_soft, ("soft",)))
    connection_actions.extend((action, both_routers) for action in (b_all, b_xm, b_check))
    for action in (b_all, b_soft, b_xm, b_check):
        action.config(state="disabled")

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
            "xiaomi_watchdog": next(k for k, v in CRON_MODES.items() if v == watchdog_mode.get()),
            "xiaomi_boot": next(k for k, v in BOOT_MODES.items() if v == boot_mode.get()),
        }

    busy = {"n": False}

    def collect_for_action():
        try:
            cfg2 = collect()
        except ValueError:
            messagebox.showerror("参数无效", "请检查 SSH 端口、事件端口和探活周期是否为整数。")
            return None
        try_save_cfg(cfg2, lambda warning: log(warning + "本次仍使用窗口中的连接信息。"))
        return cfg2

    def require_ssh(names):
        missing = [router_cards[n][0] for n in names if connection[n]["state"] != "ready"]
        if missing:
            messagebox.showwarning("尚未验证连接", "请先成功验证：" + "、".join(missing), parent=root)
            nb.select(tab_conn)
        return not missing

    def run_async(fn, names=both_routers):
        if busy["n"]:
            messagebox.showinfo("提示", "上一个操作还没结束")
            return
        if not require_ssh(names):
            return
        cfg2 = collect_for_action()
        if cfg2 is None:
            return
        busy["n"] = True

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
        dep.deploy_xiaomi(**info)
        dep.self_check(info["key"], info["lan"])

    b_all.config(command=lambda: run_async(do_all))
    b_soft.config(command=lambda: run_async(lambda dep: dep.deploy_soft(), ("soft",)))
    b_check.config(command=lambda: run_async(lambda dep: dep.self_check()))

    def do_xm_only(dep):
        dep.deploy_xiaomi(**dep.xiaomi_target())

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

    b_read.config(command=lambda: run_async(read_params_ui, ("soft",)))

    def save_params_async():
        if busy["n"]:
            messagebox.showinfo("提示", "上一个操作还没结束")
            return
        repush = auto_repush.get()
        if not require_ssh(both_routers if repush else ("soft",)):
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
        cfg2 = collect_for_action()
        if cfg2 is None:
            return
        busy["n"] = True

        def worker():
            try:
                dep = Deployer(cfg2, log)
                old = dep.read_params()
                rc, out = dep.apply_params(p)
                log("参数已写入" if rc == 0 else ("写入失败：" + out.strip()[:300]))
                changed = any(old.get(k) != p.get(k) for k in ("event_key", "event_port", "probe_sec"))
                if rc == 0 and changed and repush:
                    log("检测到密钥/端口/周期变化，重推小米脚本 ...")
                    dep.deploy_xiaomi(**dep.xiaomi_target())
                log("✔ 完成")
            except Exception as e:
                log("✘ 失败：" + str(e))
            finally:
                busy["n"] = False

        threading.Thread(target=worker, daemon=True).start()

    b_apply.config(command=save_params_async)

    def refresh_status_async():
        if busy["n"] or not require_ssh(("soft",)):
            return
        cfg2 = collect_for_action()
        if cfg2 is None:
            return
        busy["n"] = True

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
        try:
            cfg2 = collect()
        except ValueError:
            cfg2 = None
        if cfg2 is not None:
            try_save_cfg(cfg2, lambda warning: messagebox.showwarning("本地配置未保存", warning))
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    pump()
    root.mainloop()
    return 0


if __name__ == "__main__":
    if "--cli" in sys.argv:
        sys.exit(cli_main([a for a in sys.argv[1:] if a != "--cli"]))
    sys.exit(gui_main())
