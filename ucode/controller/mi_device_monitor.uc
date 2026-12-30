// luci-app-mi-device-monitor — ucode controller
// 页面与接口由 /usr/share/luci/menu.d/luci-app-mi-device-monitor.json 声明

'use strict';

import { cursor } from 'uci';
import { open, readfile, popen } from 'fs';

const CONF = 'mi-device-monitor';
const LOGF = '/tmp/mi-device-monitor/monitor.log';
const STATE = '/tmp/mi-device-monitor/devices.tsv';
const RUNDIR = '/tmp/mi-device-monitor';
const DD_URL = 'https://oapi.dingtalk.com/robot/send?access_token=';

const OPTS = [
	'enabled', 'gw_ip', 'mi_user', 'mi_password', 'mi_account', 'interval',
	'notify_online', 'notify_offline', 'quiet_minutes',
	'digest_enable', 'digest_hour', 'digest_minute',
	'digest_devices', 'digest_router',
	'notify_dingtalk', 'dd_secret', 'dd_keyword',
	'notify_bark', 'bark_url', 'ui_color',
	'font_title', 'font_ok', 'font_fail', 'font_info', 'table_format',
	'log_enable', 'log_max_kb', 'log_keep_days',
	'event_enable', 'event_port', 'event_key', 'event_grace',
	'probe_enable', 'probe_sec', 'probe_fail', 'silent_grace', 'rssi_thresh',
	'lan_miss', 'tomb_ttl', 'flap_window', 'notify_cooldown', 'group_window', 'probe_cap'
];

const FLAGS = [
	'enabled', 'notify_online', 'notify_offline',
	'digest_enable', 'digest_devices', 'digest_router',
	'notify_dingtalk', 'notify_bark', 'table_format',
	'log_enable', 'event_enable', 'probe_enable'
];

const DEFAULTS = {
	font_title: '#6A65FF',
	font_ok: '#92D050',
	font_fail: '#FF6666',
	font_info: '#76CCFF',
	table_format: '0',
	log_enable: '1',
	log_max_kb: '200',
	log_keep_days: '7',
	digest_minute: '0',
	digest_devices: '1',
	digest_router: '1',
	event_enable: '1',
	event_port: '5199',
	event_grace: '60',
	probe_enable: '1',
	probe_sec: '20',
	probe_fail: '3',
	silent_grace: '30',
	rssi_thresh: '-88',
	lan_miss: '1',
	tomb_ttl: '1800',
	flap_window: '1800',
	notify_cooldown: '900',
	group_window: '600',
	probe_cap: '32'
};

function sq(s) {
	return "'" + replace("" + (s ?? ""), /'/g, "'\\''") + "'";
}

function run(cmd) {
	try {
		let f = popen(cmd, "r");
		let out = "";

		if (f) {
			out = f.read("all") ?? "";
			f.close();
		}

		return out;
	}
	catch (e) {
		return "";
	}
}

function json_out(obj) {
	http.prepare_content("application/json");
	http.write_json(obj);
}

/* ---- 小工具 ---- */

function to_num(v) {
	let n = 0 + v;

	return (n == n) ? n : 0;    // NaN 兜底
}

/* 取整除法：只用 % 和 /，不依赖 int() 之类可能在旧版 ucode 里没有的函数 */
function idiv(a, b) {
	return (a - (a % b)) / b;
}

function human(sec) {
	if (sec < 0) sec = 0;

	let d = idiv(sec, 86400);
	let h = idiv(sec % 86400, 3600);
	let m = idiv(sec % 3600, 60);

	if (d > 0) return d + "天" + h + "小时" + m + "分";
	if (h > 0) return h + "小时" + m + "分";
	if (m > 0) return m + "分";

	return (sec % 60) + "秒";
}

/* ucode 的 index() 对数组在找不到时返回 -1（不是 null），不能用 != null 判成员，
   这里用逐项比较，保证语义确定 */
function in_list(arr, x) {
	for (let i = 0; i < length(arr); i++)
		if (arr[i] == x)
			return true;

	return false;
}

function nick(mac, xname, alias) {	let a = alias[mac];

	if (a != null && length(a) > 0) return a;
	if (xname != null && length(xname) > 0) return xname;

	return mac;
}

/* ---- 读取 alias 映射 ---- */

function alias_map() {
	let u = cursor();
	let m = {};
	let al = u.get(CONF, "alias", "item") ?? [];

	if (type(al) != 'array')
		al = (length(al) > 0) ? [ al ] : [];

	for (let i = 0; i < length(al); i++) {
		let p = split(al[i], /=/);

		if (length(p) < 2)
			continue;

		let mac = lc(trim(p[0]));
		let nm = trim(substr(al[i], length(p[0]) + 1));

		if (length(mac) > 0)
			m[mac] = nm;
	}

	return m;
}

/* ---- 读设备连接类型（types.tsv）---- */

function type_map() {
	let txt = readfile(RUNDIR + "/types.tsv") ?? "";
	let lines = split(txt, /\n/);
	let rows = {};

	for (let i = 0; i < length(lines); i++) {
		let p = split(lines[i], /\t/);

		if (length(p) < 2)
			continue;

		let mac = lc(trim(p[0] ?? ""));

		if (length(mac) == 0)
			continue;

		rows[mac] = trim(p[1]);
	}

	return rows;
}

/* ---- 读连接方式（conn.tsv：worker 归一后的结论，优先于小米接口的 type）---- */

function conn_map() {
	let txt = readfile(RUNDIR + "/conn.tsv") ?? "";
	let lines = split(txt, /\n/);
	let rows = {};

	for (let i = 0; i < length(lines); i++) {
		let p = split(lines[i], /\t/);
		if (length(p) < 2) continue;
		let mac = lc(trim(p[0] ?? ""));
		if (length(mac) == 0) continue;
		rows[mac] = { conn: trim(p[1]), src: trim(p[2] ?? "") };
	}

	return rows;
}

/* ---- 读墓碑（最近判死的设备，页面上显示成「已判死 + 原因」）---- */

function tomb_map() {
	let txt = readfile(RUNDIR + "/off_recent.tsv") ?? "";
	let lines = split(txt, /\n/);
	let rows = {};
	let now = time();

	for (let i = 0; i < length(lines); i++) {
		let p = split(lines[i], /\t/);
		if (length(p) < 3) continue;
		let mac = lc(trim(p[0] ?? ""));
		if (length(mac) == 0) continue;
		rows[mac] = {
			ts: to_num(p[1]),
			reason: trim(p[2]),
			ip: trim(p[3] ?? "-"),
			xname: trim(p[4] ?? ""),
			age: now - to_num(p[1])
		};
	}

	return rows;
}

/* ---- 判死原因 → 给人看的词（与 worker 的 reason_text 保持一致）---- */

function reasonText(code) {
	let c = trim(code ?? "");

	if (c == 'LAN_GONE') return '有线：网线断开/不在列表';
	if (c == 'WEAK') return '无线：信号弱 + 连续 ping 不通';
	if (c == 'SILENT') return '无线：实时信号消失 + 连续 ping 不通';
	if (c == 'GONE') return '未检测到';
	if (c == 'KICK') return '被踢下线';
	if (c == 'DISALLOW') return '被拒绝接入';
	if (c == 'DISASSOC') return '断开';

	return c;
}

function state_map() {
	let txt = readfile(STATE) ?? "";
	let lines = split(txt, /\n/);
	let rows = {};

	for (let i = 0; i < length(lines); i++) {
		if (length(lines[i]) < 8)
			continue;

		let p = split(lines[i], /\t/);

		if (length(p) < 5)
			continue;

		let mac = lc(trim(p[0]));

		if (length(mac) == 0)
			continue;

		rows[mac] = {
			mac: mac,
			since: to_num(p[1]),
			last: to_num(p[2]),
			ip: trim(p[3]),
			xname: trim(p[4]),
			rssi: (length(p) >= 6) ? trim(p[5]) : ""
		};
	}

	return rows;
}

/* ---- 读取 probe.tsv（探活记账，给页面显示信号和状态用）---- */

function probe_map() {
	let txt = readfile(RUNDIR + "/probe.tsv") ?? "";
	let lines = split(txt, /\n/);
	let rows = {};

	for (let i = 0; i < length(lines); i++) {
		if (length(lines[i]) == 0)
			continue;

		let p = split(lines[i], /\t/);
		let mac = lc(trim(p[0] ?? ""));

		if (length(mac) == 0)
			continue;

		rows[mac] = {
			fail: to_num(p[1]),
			seen: to_num(p[2]),
			last_ok: to_num(p[3]),
			miss: to_num(p[4]),
			state: trim(p[5] ?? ""),
			rssi: trim(p[6] ?? "")
		};
	}

	return rows;
}

/* ---- 读取挂起表（正在宽限期里的设备，页面要显示「正在确认」）---- */

function pend_map() {
	let txt = readfile(RUNDIR + "/off_pending.tsv") ?? "";
	let lines = split(txt, /\n/);
	let rows = {};
	let now = time();

	for (let i = 0; i < length(lines); i++) {
		if (length(lines[i]) == 0)
			continue;

		let p = split(lines[i], /\t/);
		let mac = lc(trim(p[0] ?? ""));

		if (length(mac) == 0)
			continue;

		rows[mac] = {
			ts: to_num(p[1]),
			age: now - to_num(p[1]),
			reason: trim(p[4] ?? "DISASSOC")
		};
	}

	return rows;
}

let ACTS = {
	/* 读取全部配置（页面加载时调用） */
	act_getconfig: function() {
		let u = cursor();
		let out = {};

		for (let i = 0; i < length(OPTS); i++)
			out[OPTS[i]] = u.get(CONF, "main", OPTS[i]) ?? "";

		for (let k, v in DEFAULTS)
			if (length(out[k] ?? "") == 0)
				out[k] = v;

		/* 前端只认 access_token，后端照旧存完整 URL */
		let hook = u.get(CONF, "main", "dd_webhook") ?? "";
		let tk = hook;

		let pos = index(hook, "access_token=");

		if (pos >= 0) {
			tk = substr(hook, pos + 13);
			let amp = index(tk, "&");

			if (amp >= 0) tk = substr(tk, 0, amp);
		}

		out.dd_token = tk;
		out.alias = join("\n", u.get(CONF, "alias", "item") ?? []);

		json_out(out);
	},

	/* 保存配置（表单里的东西一次存完；备注单独走 act_alias）
	   结构上刻意做成三段：真正的写入 + 提交放第一段，写日志和重启服务
	   放后面两段且各自兜异常 —— 诊断/副作用无论出什么问题都不许把保存搞挂 */
	act_save: function() {
		let dbg = [];
		let err = null;
		let old_port = cursor().get(CONF, "main", "event_port") ?? "5199";

		try {
			for (let i = 0; i < length(OPTS); i++) {
				let o = OPTS[i];
				let v = http.formvalue(o);

				if (in_list(FLAGS, o)) {
					/* 开关：只有明确为 1 才算开，其它一律存 0 */
					if (v == null)
					continue;

				let on = (v == "1" || v == "on" || v == "true");

					push(dbg, o + "=" + (on ? "1" : "0"));
					run("/sbin/uci -q set " + CONF + ".main." + o + "=" + sq(on ? "1" : "0") + " 2>&1");
					continue;
				}

				/* 普通项：留空就不动原值，避免把密码/网关刷成空或 0 */
				if (v == null) {
					push(dbg, o + "=<nil>");
					continue;
				}

				v = trim(v);

				if (length(v) == 0) {
					push(dbg, o + "=<empty>");
					continue;
				}

				push(dbg, o + "=" + (o == 'mi_password' ? '***' : v));
				run("/sbin/uci -q set " + CONF + ".main." + o + "=" + sq(v) + " 2>&1");
			}

			/* Webhook 只填密钥：拼成完整地址再落盘 */
			let tk = trim(http.formvalue("dd_token") ?? "");

			push(dbg, "token=" + length(tk));

			if (length(tk) > 0) {
				let pos = index(tk, "access_token=");

				if (pos >= 0) {
					tk = substr(tk, pos + 13);
					let amp = index(tk, "&");

					if (amp >= 0) tk = substr(tk, 0, amp);
				}

				/* 只认纯 64 位十六进制 token；带空格/引号/换行的脏值一律不落盘，
				   免得把原本可用的密钥覆盖成坏值 */
				tk = replace(tk, /[^0-9A-Fa-f]/g, "");

				if (length(tk) == 64)
					run("/sbin/uci -q set " + CONF + ".main.dd_webhook=" + sq(DD_URL + tk));
				else
					push(dbg, "token<bad:" + length(tk) + ">");
			}

			run("/sbin/uci -q commit " + CONF);
		}
		catch (e) {
			err = "" + e;
		}

		try {
			trace("SAVE" + (err ? " ERR=" + err : "") + " :: " + join(" | ", dbg));
		}
		catch (e) {
		}

		try {
			let new_port = cursor().get(CONF, "main", "event_port") ?? "5199";
			if (new_port != old_port)
				run("/usr/lib/mdm/setup-uhttpd.sh >/dev/null 2>&1");
			run("/etc/init.d/mi-device-monitor restart >/dev/null 2>&1");
		}
		catch (e) {
		}

		json_out({ ok: (err == null), error: err ?? "", done: join(", ", dbg) });
	},

	/* 只保存备注（表格里改一行就存，不动其它配置） */
	act_alias: function() {
		try {
			let body = http.formvalue("list") ?? "";
			let lines = split(body, /[\r\n]+/);
			let kept = [];
			let mac, nm, p;

			for (let i = 0; i < length(lines); i++) {
				p = split(lines[i], /=/);

				if (length(p) < 1)
					continue;

				mac = lc(trim(replace(p[0], /[^0-9A-Fa-f:]/g, "")));
				nm = trim(substr(lines[i], length(p[0]) + 1));

				if (length(mac) >= 11 && length(nm) > 0)
					push(kept, mac + "=" + nm);
			}

			run("/sbin/uci -q delete " + CONF + ".alias");
			run("/sbin/uci -q set " + CONF + ".alias=alias");

			for (let i = 0; i < length(kept); i++)
				run("/sbin/uci -q add_list " + CONF + ".alias.item=" + sq(kept[i]));

			run("/sbin/uci -q commit " + CONF);

			json_out({ ok: true, count: length(kept) });
		} catch (e) {
			json_out({ ok: false, error: "" + e });
		}
	},

	/* 设备列表（在线设备 + 只有备注的老设备），给表格用 */
	act_devices: function() {
		try {
			let st = state_map();
			let am = alias_map();
			let tm = type_map();
			let cm = conn_map();
			let km = tomb_map();
			let pm = probe_map();
			let gm = pend_map();
			let now = time();
			let rows = [];
			let mac, r, dur, online;
			let iv = to_num(cursor().get(CONF, "main", "interval") ?? "1");
			let probe_on = (cursor().get(CONF, "main", "probe_enable") ?? "1") != "0";

			if (iv < 1) iv = 1;

			/* STATE 里的设备本来就是“上一轮检测时在线”的那批，
			   所以在线 = 数据没过期。过期阈值 = 一个检测周期 + 120 秒宽限
			   （给一次检测的耗时和页面刷新留余量），不再用固定的 180 秒。 */
			let lck = to_num(trim(readfile(RUNDIR + "/last_check") ?? "0"));
			let ttl = iv * 60 + 120;
			let fresh = (lck > 0) ? ((now - lck) <= ttl) : true;

			/* 事件驱动：最近有事件进来，状态就是活的，不用等下一轮对账 */
			let ev = split(trim(readfile(RUNDIR + "/last_event") ?? ""), /\t/);
			let ev_ts = (length(ev) >= 3) ? to_num(ev[0]) : 0;
			let ev_mac = (length(ev) >= 3) ? ev[1] : "";
			let ev_act = (length(ev) >= 3) ? ev[2] : "";

			if (!fresh && ev_ts > 0 && (now - ev_ts) <= ttl)
				fresh = true;

			for (let m in st) {
				r = st[m];
				dur = now - r.since;
				online = fresh;

				/* 探活认为它在变弱 / 已经挂起 → 页面上标出来，
				   别让人以为「显示在线就真的在线」 */
				let pr = pm[r.mac];
				let pg = gm[r.mac];
				let pst = "";
				let reason = "";

				if (pg != null) {
					pst = "pending";
					reason = pg.reason;
				}
				else if (pr != null && pr.state == "weak") {
					pst = "weak";
					reason = "SILENT";
				}
				else if (pr != null) {
					pst = "ok";
				}

				push(rows, {
					mac: r.mac,
					name: nick(r.mac, r.xname, am),
					xname: r.xname,
					memo: am[r.mac] ?? "",
					ip: r.ip,
					online: online,
					dead: false,
					dur: human(dur),
					live: human(now - r.last),
					rssi: (length(r.rssi) > 0) ? r.rssi : ((pr != null) ? pr.rssi : ""),
					conn: (cm[r.mac] != null) ? cm[r.mac].conn : "",
					conn_src: (cm[r.mac] != null) ? cm[r.mac].src : "",
					type: tm[r.mac] ?? "",
					probe: pst,
					reason: reason,
					miss: (pr != null) ? pr.miss : 0,
					fail: (pr != null) ? pr.fail : 0,
					page: (pg != null) ? pg.age : -1
				});
			}

			for (let m in am) {
				mac = lc(m);

				if (st[mac] != null)
					continue;

				push(rows, {
					mac: mac,
					name: am[m],
					xname: "",
					memo: am[m],
					ip: (km[mac] != null) ? km[mac].ip : "",
					online: false,
					dead: (km[mac] != null),
					dur: "",
					live: "",
					rssi: "",
					conn: (cm[mac] != null) ? cm[mac].conn : "",
					conn_src: (cm[mac] != null) ? cm[mac].src : "",
					type: tm[mac] ?? "",
					probe: "",
					reason: (km[mac] != null) ? reasonText(km[mac].reason) : "",
					miss: 0,
					fail: 0,
					page: -1
				});
			}

			/* 墓碑里还有、但既不在在线表也没有备注的设备：显示成「已判死」，
			   省得那台 −94dBm 的机器一判死就从页面上消失，让人以为数据丢了 */
			for (let m in km) {
				let dup = false;

				for (let i = 0; i < length(rows); i++)
					if (rows[i].mac == m) { dup = true; break; }

				if (st[m] != null || dup)
					continue;
				push(rows, {
					mac: m,
					name: km[m].xname != "" ? km[m].xname : m,
					xname: km[m].xname,
					memo: "",
					ip: km[m].ip,
					online: false,
					dead: true,
					dur: "",
					live: "",
					rssi: "",
					conn: (cm[m] != null) ? cm[m].conn : "",
					conn_src: (cm[m] != null) ? cm[m].src : "",
					type: tm[m] ?? "",
					probe: "",
					reason: reasonText(km[m].reason),
					miss: 0,
					fail: 0,
					page: -1
				});
			}

			json_out({
				ok: true,
				rows: rows,
				total: length(rows),
				online: (fresh ? length(st) : 0),
				checked: lck,
				age: (lck > 0) ? (now - lck) : 0,
				interval: iv,
				fresh: fresh,
				probe_enable: probe_on,
				ev_ts: ev_ts,
				ev_mac: ev_mac,
				ev_act: ev_act,
				ev_age: (ev_ts > 0) ? (now - ev_ts) : -1,
				ts: now
			});
		} catch (e) {
			json_out({ ok: false, error: "" + e, rows: [] });
		}
	},

	/* 诊断：两侧脚本版本、连接方式分布、小米侧驱动事件计数 */
	act_diag: function() {
		let out = trim(run("/usr/bin/mi-device-monitor diag 2>&1"));
		let lines = split(out, /\n/);
		let items = {};

		for (let i = 0; i < length(lines); i++) {
			let ln = trim(lines[i]);

			if (length(ln) == 0)
				continue;

			let eq = index(ln, '=');

			if (eq < 0)
				continue;

			items[trim(substr(ln, 0, eq))] = trim(substr(ln, eq + 1));
		}

		json_out({ ok: true, items: items });
	},

	/* 小米路由自身状态（CPU / 内存 / 运行时长 / WAN） */
	act_sys: function() {
		let out = trim(run("/usr/bin/mi-device-monitor sys 2>&1"));
		let lines = split(out, /\n/);
		let items = {};
		let err = null;

		for (let i = 0; i < length(lines); i++) {
			let ln = trim(lines[i]);

			if (length(ln) == 0)
				continue;

			let eq = index(ln, '=');

			if (eq < 0)
				continue;

			let k = trim(substr(ln, 0, eq));
			let v = trim(substr(ln, eq + 1));

			if (k == 'err') {
				if (length(v) > 0) err = v;
			}
			else {
				items[k] = v;
			}
		}

		json_out({ ok: (err == null), error: err, items: items });
	},

	/* 立即检测一次 */
	act_check: function() {
		let out = run("/usr/bin/mi-device-monitor check 2>&1");

		json_out({ ok: true, output: out, log: readfile(LOGF) ?? "" });
	},

	/* 立即推送一次在线时长汇总 */
	act_digest: function() {
		let out = run("/usr/bin/mi-device-monitor digest 2>&1");

		json_out({ ok: true, output: out });
	},

	/* 发送测试推送 */
	act_test: function() {
		let out = run("/usr/bin/mi-device-monitor test 2>&1");

		json_out({ ok: true, output: out });
	},

	/* 读取运行日志 */
	act_log: function() {
		http.prepare_content("text/plain; charset=UTF-8");
		http.write(readfile(LOGF) ?? "暂无日志");
	},

	/* 清空日志 */
	act_clearlog: function() {
		let f = open(LOGF, "w");

		if (f) { f.write(""); f.close(); }

		json_out({ ok: true });
	},

	/* 快速探活状态：当前有实时信号的设备（页面只读展示） */
	act_rssi: function() {
		let st = state_map();
		let am = alias_map();
		let txt = readfile(RUNDIR + "/rssi.tsv") ?? "";
		let lines = split(txt, /\n/);
		let now = time();
		let fresh = {};
		let rows = [];
		let total = 0;

		for (let i = 0; i < length(lines); i++) {
			let p = split(lines[i], /\t/);

			if (length(p) < 3)
				continue;

			if ((now - to_num(p[2])) > 90)
				continue;

			fresh[lc(trim(p[0]))] = trim(p[1]);
		}

		for (let m in st) {
			total++;

			let v = fresh[m] ?? trim(st[m].rssi ?? "");

			if (length(v) == 0 || to_num(v) == 0)
				continue;

			push(rows, { mac: m, ip: st[m].ip, name: nick(m, st[m].xname, am), rssi: v });
		}

		for (let i = 0; i < length(rows); i++)
			for (let j = i + 1; j < length(rows); j++)
				if (to_num(rows[j].rssi) > to_num(rows[i].rssi)) {
					let t = rows[i]; rows[i] = rows[j]; rows[j] = t;
				}

		json_out({ ok: true, total: total, rows: rows });
	},

	/* 运行状态 */
	act_status: function() {
		let pid = trim(run("pidof mi-device-monitor 2>/dev/null"));
		let enabled = cursor().get(CONF, "main", "enabled") ?? "0";
		let cnt = trim(run("wc -l < " + STATE + " 2>/dev/null"));
		let hook = cursor().get(CONF, "main", "dd_webhook") ?? "";
		let iv = to_num(cursor().get(CONF, "main", "interval") ?? "5");
		let ev_on = cursor().get(CONF, "main", "event_enable") ?? "1";
		let ev_port = trim(cursor().get(CONF, "main", "event_port") ?? "5199");

		if (iv < 1) iv = 5;
		if (length(ev_port) == 0) ev_port = "5199";

		let lc = to_num(trim(readfile(RUNDIR + "/last_check") ?? "0"));
		let ev = split(trim(readfile(RUNDIR + "/last_event") ?? ""), /\t/);
		let ev_ts = (length(ev) >= 3) ? to_num(ev[0]) : 0;

		let p_on = cursor().get(CONF, "main", "probe_enable") ?? "1";
		let p_sec = to_num(cursor().get(CONF, "main", "probe_sec") ?? "20");
		let p_fail = to_num(cursor().get(CONF, "main", "probe_fail") ?? "3");
		let p_pend = 0;

		if (p_sec < 10) p_sec = 20;
		if (p_fail < 2) p_fail = 3;

		/* 挂起表里有几台正在等确认 */
		let pl = split(readfile(RUNDIR + "/off_pending.tsv") ?? "", /\n/);

		for (let i = 0; i < length(pl); i++)
			if (length(trim(pl[i])) > 0) p_pend++;

		let ver = "unknown";
		let ctl = readfile("/usr/lib/opkg/info/luci-app-mi-device-monitor.control") ?? "";
		let ctlLines = split(ctl, /\n/);
		for (let ci = 0; ci < length(ctlLines); ci++) {
			let cl = trim(ctlLines[ci]);
			if (substr(cl, 0, 8) == "Version:") ver = trim(replace(cl, /^Version:[ ]*/, ""));
		}
		let hb = to_num(trim(readfile(RUNDIR + "/arp_hb") ?? "0"));
		let rc = to_num(trim(run("wc -l < " + RUNDIR + "/rssi.tsv 2>/dev/null")));

		/* 这一拍「在线但没 ping 通」的设备：心跳数量掉下去时能立刻知道是谁 */
		let pmiss = [];
		let pmRaw = trim(readfile(RUNDIR + "/probe_missing.tsv") ?? "");

		if (length(pmRaw) > 0) {
			let pmLines = split(pmRaw, /\n/);

			for (let pi = 0; pi < length(pmLines); pi++) {
				let pl2 = trim(pmLines[pi]);

				if (length(pl2) == 0) continue;

				let pf = split(pl2, /\t/);

				push(pmiss, {
					mac: pf[0] ?? "",
					name: (length(pf) > 1 && length(pf[1]) > 0) ? pf[1] : (pf[0] ?? "")
				});
			}
		}

		json_out({
			enabled: enabled,
			running: (length(pid) > 0),
			pid: split(pid, " ")[0] ?? "",
			count: cnt,
			interval: iv,
			age: (lc > 0) ? (time() - lc) : -1,
			dd_ok: (length(hook) > 0),
			event_enable: ev_on,
			event_port: ev_port,
			ev_age: (ev_ts > 0) ? (time() - ev_ts) : -1,
			ev_act: (length(ev) >= 3) ? ev[2] : "",
			probe_enable: p_on,
			probe_sec: p_sec,
			silent_grace: trim(cursor().get(CONF, "main", "silent_grace") ?? "30"),
			rssi_thresh: trim(cursor().get(CONF, "main", "rssi_thresh") ?? "-88"),
			probe_fail: p_fail,
			pending: p_pend,
			version: ver,
			probe_hb: (hb > 0) ? (time() - hb) : -1,
			rssi: rc,
			probe_miss: pmiss
		});
	}
};

/* ---- 诊断包装：任何异常都写日志并回传原文，避免出现光秃秃的 500 ---- */
/* 写日志是「尽力而为」：某些 ucode 环境下 open/write 会抛
   “Invalid level specified”，以前它掉进 act_save 的 try 里，
   表现出来就是「保存失败：Invalid level specified」。这里整段吞掉，
   日志写不进去也绝不影响主流程 */
function trace(s) {
	try {
		let f = open('/tmp/mi-dm-err.log', 'a');

		if (f) {
			f.write(s + "\n");
			f.close();
		}
	}
	catch (e) {
	}
}

function guard(tag, fn) {
	return function() {
		try {
			fn();
		}
		catch (e) {
			trace("ERR " + tag + ": " + ("" + e));

			try {
				json_out({ ok: false, error: "" + e });
			}
			catch (e2) {
				trace("ERR2 " + tag + ": " + ("" + e2));
			}
		}
	};
}

let OUT = {};

for (let k in ACTS)
	OUT[k] = guard(k, ACTS[k]);

return OUT;
