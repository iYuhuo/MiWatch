# luci-app-mi-device-monitor
借助deepseek生成的小米设备监控插件
在**旁路软路由**上监控**小米路由器**的在线设备：读取小米后台接口 + Wi-Fi 事件通道，
设备上线/下线推送到钉钉或 Bark，附带在线时长、实时信号、每日汇总和小米路由状态。

> 适用场景：光猫桥接 / 小米路由拨号，另有一台 OpenWrt 软路由做旁路网关。
> 软路由看不到小米 WLAN 客户端的 ARP，本项目通过小米侧钩子和探活脚本补齐这两路证据。

---

## 特性

- **上下线提醒**：上线、下线（含在线时长），支持钉钉（关键词 / 加签）、Bark
- **Wi-Fi 事件通道**：小米 `iwevent` 钩子 → 软路由，秒级上下线，不走轮询
- **快速探活**：小米侧脚本并发 ping + hostapd 实时 RSSI，周期由软路由下发
- **防误报**：实时信号还在就不判死（深睡手机安全）；可把休眠断网设备加入跳过名单
- **Wi-Fi 7 / MLO**：用 `iwinfo assoclist` 的 MLD 地址合并链路 MAC，信号不再对不上
- **同别名合并**：同一备注别名的多条 MAC 只推一条；另一条在线时不因换链路误报
- **有线设备**：列表消失一拍即判下线，新设备一拍内上线
- **每日汇总**：时间可选（时:分），内容可选（设备清单 / 路由状态）
- **路由状态**：真实 CPU 使用率、负载、内存、温度、运行时长（读 `/proc` 与 thermal）
- **可选定时自愈**：小米 `/etc` 是内存盘，可用 cron 每分钟调用 `ensure.sh`，从 `/data/mdm` 补回钩子和探活进程
- **页面**：设备表、信号、备注、日志等级筛选、外观配色
- **一键部署**：`deploy_gui.py` 自动装 ipk、推小米侧脚本、自检

---

## 工作原理

```
        小米路由器 (默认 192.168.31.1)                 旁路软路由 (OpenWrt)
 ┌──────────────────────────────────┐          ┌──────────────────────────────┐
 │ /etc/iwevent.d/mdm.sh            │  事件    │ uhttpd 第二实例 :5199        │
 │   └─ ASSOC/DISASSOC… ────────────┼─────────►│   /cgi-bin/ev                │
 │                                  │          │   /cgi-bin/alive             │
 │ /data/mdm/xiaomi-probe.sh        │  alive   │   /cgi-bin/cfg               │
 │   ├─ 并发 ping                   │─────────►│                              │
 │   ├─ hostapd 实时 RSSI           │          │ mi-device-monitor worker     │
 │   └─ CPU/内存/温度 (/proc)       │          │   ├─ devices.tsv / probe.tsv │
 │                                  │  cfg     │   ├─ off_pending / off_recent│
 │ ensure.sh (cron 每分钟自愈)      │◄─────────│   └─ monitor.log             │
 └──────────────────────────────────┘          │            │                 │
                                               │            ▼                 │
                                               │  LuCI 页面 / 钉钉 / Bark     │
                                               └──────────────────────────────┘
```

- **事件通道**：Wi-Fi 连/断时小米钩子立刻 POST 到软路由 `:5199/cgi-bin/ev`
- **探活通道**：小米侧脚本每 N 秒并发 ping 局域网设备、采集 RSSI 与系统指标，
  POST 到 `/cgi-bin/alive`；周期和开关从 `/cgi-bin/cfg` 拉取（改参数不用重推脚本）
- **兜底对账**：软路由按 `interval` 分钟读取小米设备列表，补漏、回填 IP/名称
- **判死**：实时 RSSI 消失 + ping 连续失败 → 无响应；小米列表消失 → 未检测到

---

## 目录结构

```
root/                        打进 ipk 的文件
  etc/config/mi-device-monitor      默认配置
  etc/init.d/mi-device-monitor      procd 服务
  etc/uci-defaults/…                安装后初始化（菜单缓存、默认项）
  usr/bin/mi-device-monitor         主程序（worker，ash）
  usr/lib/mdm/mdm-hook.sh.tpl       小米侧事件钩子模板
  usr/lib/mdm/mdm-xiaomi-probe.sh.tpl  小米侧探活脚本模板
  usr/lib/mdm/mdm-ensure.sh         小米侧自愈脚本
  usr/lib/mdm/setup-uhttpd.sh       软路由事件接收实例
  usr/lib/mdm-www/cgi-bin/{ev,alive,cfg}  事件/探活/参数下发接口
  usr/share/luci/…                 菜单与 ACL
ucode/                       LuCI 控制器与页面
  controller/mi_device_monitor.uc
  template/mi-device-monitor/overview.ut
tools/                       构建与维护脚本
  build_on_router.sh         在路由器上现场打包（推荐）
  sanitize.py                发布前清理示例数据
build_ipk.py                 本地 Python 打包
build_ipk.sh / Makefile      本地打包入口
deploy_gui.py                图形化一键部署（Windows OpenSSH）
```

---

## 环境要求

- **小米路由器**：OpenWrt 18.06 底包，支持 `iwevent-call`（小米 BE 系列实测）
- **软路由**：OpenWrt 24.10 + LuCI（ucode）、`curl`、`jq`
- **桌面部署**：Windows 10/11 自带 OpenSSH；Python 3.9+（GUI 用 tkinter，无需 pip 包）

---

## 安装

### 方式一：编译 ipk

```bash
python build_ipk.py          # 生成 luci-app-mi-device-monitor_x.y-r1_all.ipk
# 或
sh build_ipk.sh
make
```

> 旧版 Python 打包器生成的包在部分设备上安装时曾出现段错误。如果要保留旧包做对照，
> 可用 `python build_ipk.py --output-dir dist` 输出到新目录。若仍失败，可把源码推到软路由上，
> 用 `tools/build_on_router.sh` 现场打包：

```bash
router='root@软路由'
stage=$(ssh "$router" 'umask 077; mktemp -d /tmp/mdm-deploy.XXXXXXXX') || exit 1
case "$stage" in /tmp/mdm-deploy.????????) ;; *) exit 1 ;; esac
case "${stage#/tmp/mdm-deploy.}" in *[!a-zA-Z0-9]*) exit 1 ;; esac
trap 'ssh "$router" "rm -rf $stage"' EXIT
ssh "$router" "mkdir '$stage/src'" &&
scp -r root ucode "$router:$stage/src/" &&
scp tools/build_on_router.sh "$router:$stage/build.sh" &&
ssh "$router" "sh '$stage/build.sh' '$stage' && opkg install '$stage/mdm-1.24.ipk'"
```

### 方式二：deploy_gui.py（推荐）

```bash
python deploy_gui.py
```

页签分为连接检查、部署、参数和状态：

| 页签 | 内容 |
|---|---|
| 1 连接检查 | 分别检测两台 SSH；首次或指纹变化时显示指纹，可选择接受或取消，配置变化后必须重验 |
| 部署 | 一键部署 / 只装软路由 / 只推小米脚本 / 自检 |
| 参数 | 事件端口·密钥·宽限；探活周期·阈值·静默宽限；保存后自动重启并按需重推脚本 |
| 状态 | 插件版本、服务状态、在线设备与实时信号 |

无界面：

```bash
python deploy_gui.py --cli \
  --soft-host <软路由IP> --soft-pass '你的密码' \
  --xiaomi-host <小米路由IP> --xiaomi-pass '你的密码'
```

脚本会：软路由装 ipk → 读事件密钥 → 生成并推送小米侧钩子/探活/自愈 → 自检。
每次部署只使用自己的 `/tmp/mdm-deploy.*` 暂存目录；无论部署成功或报错，工具都会尝试清理本次目录。

如果已在 iStore 手动安装 IPK，只需要在部署页点「只推小米脚本」（不重装软路由插件）。
部署页的「小米侧定时自愈」默认保持现状，也可显式启用或关闭项目生成的每分钟 cron 条目。
也可独立启用「小米侧开机启动」：安装本插件的防火墙 include，加载防火墙时启动监控，
不覆盖其他 include、不主动重启防火墙。使用 `--xiaomi-boot keep|enable|disable`（三选一）也可设置。
如果选择开机启动但关闭 cron，开机仍会尝试启动监控，但运行中意外退出不再由 cron 拉起。
命令行也可使用 `--xiaomi-watchdog keep|enable|disable`（三选一）。
普通 LuCI IPK 不自带 iStore 商店应用元数据；可在「服务 → 小米设备监控」打开页面，
用 `opkg status luci-app-mi-device-monitor` 确认软件包是否登记为已安装。
所有部署动作必须先通过连接页 SSH 检查。主机指纹变化时，工具只显示旧/新指纹，
用户确认并选择接受后才替换该主机记录；取消不会修改 SSH 信任记录。

---

## 首次配置

进入 LuCI：**服务 → 小米路由设备监控**。

1. **基础**：小米网关、后台用户名/密码、对账间隔
2. **推送**：钉钉机器人 `access_token`（或加签 secret + 关键词）、Bark URL
3. **快速探活与事件通道**
   - 探活周期（默认 20 秒，范围 10–300）
   - 判死阈值（连续几拍，默认 3）
   - 静默宽限（无响应后再等多久才推，默认 30 秒）
   - 事件端口（默认 5199）、事件密钥、事件宽限（默认 60 秒）
   - 探活周期会通过 `/cgi-bin/cfg` 下发小米侧，**改完下一拍生效，无需重推脚本**
4. **每日汇总**：时间（时:分）+ 内容（设备清单 / 路由状态）
5. **日志**：等级筛选（推送+错误 / 全部 / 仅推送 / 仅错误 / 其他 / 仅调试）

> 相关时间窗口随探活周期自动联动：
> rssi 窗口 = `max(90, 1.5×周期)`，小米心跳窗口 = `max(180, 3×周期)`。
> 页面会显示按当前参数估算的判死时间。

---

## 小米侧脚本

| 文件 | 作用 |
|---|---|
| `/etc/iwevent.d/mdm.sh` | Wi-Fi 事件钩子（由 `/data/mdm/mdm.sh` 复制） |
| `/data/mdm/xiaomi-probe.sh` | 并发 ping + RSSI + 系统指标，周期从软路由拉取 |
| `/data/mdm/ensure.sh` | 每分钟检查钩子/探活是否在，掉了就拉起 |
| `/etc/crontabs/root` | `*/1 * * * * /data/mdm/ensure.sh` |

`/etc` 是内存盘，重启后 `ensure.sh` 会从 `/data/mdm` 补回钩子和进程。

**版本自检（1.24）**：三个脚本都带版本号（钩子/探活里的 `V='1.24'`），
探活每拍随 `alive` 上报 `v=`，worker 写进 `xiaomi_ver`。
页面「设置 → 诊断」里两侧版本不一致时顶部会出红条，`deploy_gui.py` 部署完也会
逐个文件比对 md5 —— 上一版就是因为 `/data/mdm` 与 `/etc/iwevent.d` 一起停在旧版本，
全零 MAC 才一直往软路由报。`ensure.sh` 现在也是**内容不一致就覆盖**，不再只看文件是否存在。

---

## 设备侧 HTTP 接口

事件接收实例监听 `5199`，全部用 `event_key` 鉴权：

```text
GET /cgi-bin/ev?k=KEY&v=<版本>&m=<mac>&a=<ACTION>&ip=<ip>&nm=<name>&i=<iface>
GET /cgi-bin/alive?k=KEY&v=<版本>&m=<mac,mac>&n=<count>&r=<mac~rssi,...>
                  &c=<cpu%>&ld=<load>&mu=<mem%>&mt=<memMB>&tp=<temp℃>
                  &wd=<deauth数>&wm=<MLO报错数>&lf=<网口断链数>
GET /cgi-bin/cfg?k=KEY          →  iv=<秒>\npe=<0|1>
```

- `ev`：只接收，转给 worker 异步处理；`v` 用于版本自检
- `alive`：`m/n/r` 是 ping 与 RSSI；`c/ld/mu/mt/tp` 是真实系统指标（5 分钟内有效）；
  `wd/wm/lf` 是小米侧 dmesg 计数，只用于页面「诊断」展示，不参与判定
- `cfg`：下发探活周期与开关

---

## 判定逻辑

> 1.24 起**有线与无线是两套完全独立的判定**，证据源、阈值、宽限、复活条件都不共用。
> 原因很简单：小米侧的**有线**在线列表是**及时**的，而**无线**列表有十几分钟延迟。

### 有线（`judge_lan`）

- **在线**：本拍在小米设备列表里（`online != 0`）
- **下线**：不在列表 → 立刻判死，原因 `LAN_GONE`（文案「网线断开/不在列表」），
  拍数由 `lan_miss` 控制（默认 1，即 1 拍即判）
- **不参与**：ping、RSSI、信号阈值一律不参与有线判定（有线可能屏蔽 ICMP）
- **回来**：重新出现在列表即视为回来；推不推由推送闸门决定
- 收到 `DISASSOC` 而类型是有线 → 说明类型判错，自动纠正为无线并按无线规则走

### 无线（`judge_wlan`）

- **在线**：`ASSOC`/`AUTHORIZE` 事件；或 ping 通；或实时 RSSI 存在且高于阈值
- **判死**（两条任一，且都必须连续 `probe_fail` 拍 ping 明确失败）：
  - 信号低于 `rssi_thresh` → `WEAK`（信号弱）
  - 实时 RSSI 通道明确没有它（且它历史上报过实时值）→ `SILENT`（未检测到）
- **深睡手机**：RSSI 还在（高于阈值）时 ping 不通一律算休眠，不判死
- **列表消失不算证据**：无线列表本身有延迟，缺席只在「列表也缺席 + ping 也失败」时才用
- **没 ping 过就不判**：无 IP / 在 `probe_skip` / 本拍被并发上限轮空 → 绝不判死
- **复活要求强证据**：只要这台设备「死过」，再回来必须有 ping 通 / 事件 / 信号高于阈值，
  否则一直保持离线（避免一条 −94dBm 的边缘设备每 10 分钟刷一次上下线）

### 推送与防抖

- **墓碑** `tomb_ttl`（默认 1800 秒）：判死后重新计时，期间列表里还挂着不会复活；
  墓碑过期时会把「判死过」先写进 `history.tsv`，避免它再过一会儿被当成全新设备推上线
- **抖动窗口** `flap_window`（默认 1800 秒）：窗口内复活 → 只入表、不推送
- **推送冷却** `notify_cooldown`（默认 900 秒）：同一设备的上/下线各最多推一次，其余只记日志
- **不稳定设备**：24 小时内掉线 ≥3 次会被标记，之后只记日志 + 每天一条汇总
- **探活降频** `ping_backoff`（默认 3）：小米侧连续失败这么多次的 MAC 降为每 5 轮才试一次
- **日志限流**：同一设备「证据不足」这类日志 30 分钟最多一条，不刷屏
- **换 MAC 合并** `group_window`（默认 600 秒）：同一备注别名下另一条 MAC 刚下线，
  新出现的 MAC 视为同一台设备换 MAC，不推「新设备上线」
- **别名匹配改为精确相等**：以前用子串匹配，备注「爸」会误匹配「爸2」，把真实下线静默掉了

### 事件与队列

- `ASSOC` 后紧跟的 `AUTHORIZE` 按 MAC 去重；小米侧钩子再按「同 MAC 同动作 5 秒」去抖
- `DISASSOC` 先进挂起表，`event_grace` 秒内回连不报；被踢/拉黑用更短的 `silent_grace`
- 宽限实际生效值 = `max(配置, probe_sec + 5)`，避免「宽限比探活周期还短」时形同虚设

---

## 运行时数据

```text
/tmp/mi-device-monitor/
  devices.tsv       在线表：mac since last ip name rssi
  conn.tsv          连接方式：mac wlan/lan/unknown 来源 时间 曾无线
  history.tsv       入场历史：mac 首见 最后上线 最后下线 24h掉线 窗口起点 抖动
  probe.tsv         探活账本：fail seen last_ok miss state rssi saw
  off_pending.tsv   挂起中的下线（仅无线）
  off_recent.tsv    墓碑（tomb_ttl，默认 1800 秒）
  notify_gate.tsv   推送闸门：mac 上次上线推送 上次下线推送
  event_seen.tsv    收到过 Wi-Fi 事件的 MAC（7 天）
  rssi.tsv          小米侧实时 RSSI（90 秒左右有效）
  sysinfo           CPU/负载/内存/温度（小米侧上报，5 分钟有效）
  mi_diag           小米侧 deauth / MLO / 网口断链计数（仅供诊断）
  xiaomi_ver        小米侧脚本上报的版本
  fresh.tsv         本拍有实时 RSSI 的 MAC
  fresh_ever.tsv    历史上报过实时 RSSI 的 MAC
  monitor.log       运行日志（按等级过滤）
```

---

## 常见问题

**收不到推送**
- 检查钉钉「自定义关键词 / 加签」与页面配置是否一致
- 看「日志」页「推送 + 错误」筛选；`钉钉推送 [invalid]` 会写明原因

**上线/下线慢**
- Wi-Fi 事件是秒级的；有线设备走探活，最多一个探活周期
- 判死时间 = 探活周期 × 阈值 + 静默宽限，可在页面状态卡看到估算

**信号列是空的**
- 未部署小米侧探活脚本，或该设备是有线设备（显示「有线」）

**Wi-Fi 7 手机信号对不上**
- 需小米固件 `iwinfo assoclist` 最后一列给出 MLD 地址（本项目已适配）
- 非小米固件会退回 hostapd_cli，只能按链路 MAC 匹配

**小米路由重启后不推事件**
- `ensure.sh` 每分钟会补回 `/etc/iwevent.d/mdm.sh` 并拉起探活进程；确认 cron 存在

**温度显示「固件未提供」**
- 该型号的 `thermal_zone0/temp` 为空（硬件未暴露），不伪造数据

---

## 更新日志（摘要）

- **1.21** 探活周期联动 rssi/心跳窗口，页面显示预计判死时间
- **1.20** 路由状态改用 `/proc` 真实数据；汇总时间/内容可选；页面补回探活设置
- **1.19** 探活周期由软路由 `/cgi-bin/cfg` 下发，改周期无需重推脚本
- **1.18** 新设备（尤其有线）探活一拍内上线
- **1.24** 有线/无线拆成两套独立判定（有线只看及时列表、无线只认信号+ping）；
  入场防抖（history/墓碑/抖动窗口/推送冷却/换 MAC 合并）；小米侧脚本版本自检与 md5 校验；
  修「未通：MAC MAC」重复、钉钉空返回静默丢失、<1 分钟显示 0 分
- **1.17** 判死改用实时 RSSI，修「人走十几分钟才判死」
- **1.16** 事件补 IP、同别名合并推送、有线立即下线、换链路抑制
- **1.15** 修「上线推送两次」（事件上线后未清墓碑）
- **1.14** 页面只读信号状态，事件/探活配置集中到 GUI
- **1.13** 有线标记、日志默认只看「推送 + 错误」
- **1.12** 日志等级、页面版本号、状态页补全
- **1.11** 一键部署向导（后下线，改由 GUI 负责）
- **1.10** hostapd 实时 RSSI 接入

---

## 许可

[MIT](LICENSE)
