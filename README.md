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
- **自愈**：小米 `/etc` 是内存盘，`ensure.sh` 每分钟从 `/data/mdm` 补回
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

> Windows 上用 Python `tarfile` 打的包在部分 `opkg` 上会 segfault。
> 推荐把源码推到软路由上用 `tools/build_on_router.sh` 现场打包：

```bash
ssh root@软路由 'rm -rf /tmp/stage && mkdir -p /tmp/stage/src'
scp -r root ucode root@软路由:/tmp/stage/src/
scp tools/build_on_router.sh root@软路由:/tmp/stage/build.sh
ssh root@软路由 'sh /tmp/stage/build.sh'
ssh root@软路由 'opkg install /tmp/stage/mdm-*.ipk'
```

### 方式二：deploy_gui.py（推荐）

```bash
python deploy_gui.py
```

四个页签：

| 页签 | 内容 |
|---|---|
| 连接 | 两台路由的 IP / SSH 端口 / 账号密码、ipk、本机地址 |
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

---

## 设备侧 HTTP 接口

事件接收实例监听 `5199`，全部用 `event_key` 鉴权：

```text
GET /cgi-bin/ev?k=KEY&m=<mac>&a=<ACTION>&ip=<ip>&nm=<name>&i=<iface>
GET /cgi-bin/alive?k=KEY&m=<mac,mac>&n=<count>&r=<mac~rssi,...>
                  &c=<cpu%>&ld=<load>&mu=<mem%>&mt=<memMB>&tp=<temp℃>
GET /cgi-bin/cfg?k=KEY          →  iv=<秒>\npe=<0|1>
```

- `ev`：只接收，转给 worker 异步处理
- `alive`：`m/n/r` 是 ping 与 RSSI；`c/ld/mu/mt/tp` 是真实系统指标（5 分钟内有效）
- `cfg`：下发探活周期与开关

---

## 判定逻辑

- **Wi-Fi 上线**：`ASSOC`/`AUTHORIZE` 事件；`ASSOC` 后紧跟的 `AUTHORIZE` 按 MAC 去重
- **Wi-Fi 下线**：`DISASSOC` 先进挂起表，`event_grace` 秒内回连不报；被踢/拉黑用更短宽限
- **走远（无响应）**：实时 RSSI 从 hostapd 消失 + ping 明确失败，连续 `probe_fail` 拍
- **列表消失（未检测到）**：小米设备列表连续 2 拍没有它；有线设备 1 拍即判
- **深睡手机**：RSSI 还在 → 不判死（`probe_skip` 可跳过休眠就断网的设备）
- **墓碑**：判死后 10 分钟内不重复判；期间回来会补一条上线
- **同备注别名多 MAC**：合并成一条推送；另一条在线时，单条下线不推（换链路）
- **新设备**：探活一拍内补进在线表并推上线（Wi-Fi 事件通常更快，`state_has` 去重）

---

## 运行时数据

```text
/tmp/mi-device-monitor/
  devices.tsv       在线表：mac since last ip name rssi
  probe.tsv         探活账本：fail seen last_ok miss state rssi saw
  off_pending.tsv   挂起中的下线
  off_recent.tsv    墓碑（判死 10 分钟）
  rssi.tsv          小米侧实时 RSSI（90 秒左右有效）
  sysinfo           CPU/负载/内存/温度（小米侧上报，5 分钟有效）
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

