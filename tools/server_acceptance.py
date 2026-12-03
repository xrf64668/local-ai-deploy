#!/usr/bin/env python3
"""Ubuntu SSH hardware monitor. Run python3 server_acceptance.py --help."""
import json
import math
import argparse
import curses
import ipaddress
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import termios
import sys
from concurrent.futures import Future
import time
import unicodedata
from collections import Counter, deque

SYSNET = Path("/sys/class/net")
LOGS = Path(__file__).resolve().parent / "server-tui-logs"


def text(path, default=""):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


CPU_SYS = Path("/sys/devices/system/cpu")
NODE_SYS = Path("/sys/devices/system/node")
HWMON = Path("/sys/class/hwmon")


def cpu_list(value):
    ids = set()
    for part in value.split(","):
        if not re.fullmatch(r"\d+(?:-\d+)?", part):
            continue
        start, _, end = part.partition("-")
        ids.update(range(int(start), int(end or start) + 1))
    return ids


def number(value):
    return int(value) if value.isdigit() else None


def topology(ids, root=CPU_SYS, proc="/proc/cpuinfo"):
    # cpuN numbers can interleave sockets, especially with SMT.
    fallback = {}
    for block in text(proc).split("\n\n"):
        values = fields(block)
        idx = number(values.get("processor", ""))
        if idx is not None:
            fallback[idx] = (number(values.get("physical id", "")), number(values.get("core id", "")))
    result = {}
    for idx in ids:
        path = root / f"cpu{idx}" / "topology"
        pkg, core = fallback.get(idx, (None, None))
        socket_id = number(text(path / "physical_package_id"))
        core_id = number(text(path / "core_id"))
        result[idx] = (pkg if socket_id is None else socket_id,
                       core if core_id is None else core_id,
                       number(text(path / "die_id")))
    return result


def sensor_device(chip):
    link = chip / "device"
    if link.exists():
        return link.resolve()
    # Some hwmon layouts provide only the class symlink into the PCI device.
    return next((d for d in chip.resolve().parents
                 if re.fullmatch(r"[0-9a-fA-F]{4,8}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", d.name)), chip)


def cpu_probes(topo, overrides, hwmon=HWMON, nodes=NODE_SYS):
    packages = {row[0] for row in topo.values() if row[0] is not None}
    groups = []
    for chip in sorted(hwmon.glob("hwmon*")):
        driver = text(chip / "name")
        if driver not in ("k10temp", "coretemp", "zenpower", "cpu_thermal"):
            continue
        device = sensor_device(chip)
        key = device.name
        channels = [(sensor, text(sensor.with_name(sensor.name.replace("_input", "_label")),
                                  sensor.name.split("_")[0]))
                    for sensor in sorted(chip.glob("temp*_input"))]
        if not channels:
            continue
        explicit = {int(m[1]) for _, label in channels
                    if (m := re.fullmatch(r"Package id (\d+)", label))}
        direct = explicit & packages
        locality = []
        node = number(text(device / "numa_node"))
        sources = [text(device / "local_cpulist")]
        if node is not None:
            sources.append(text(nodes / f"node{node}" / "cpulist"))
        for source in sources:
            matches = {topo[i][0] for i in cpu_list(source) if i in topo}
            if matches:
                locality.append(matches)
        pkg, method = None, "未定位"
        if key in overrides and overrides[key] in packages:
            pkg, method = overrides[key], "手动映射"
        elif len(direct) == 1:
            pkg, method = next(iter(direct)), "封装标签"
        elif len(packages) == 1 and all(v[0] is not None for v in topo.values()):
            pkg, method = next(iter(packages)), "单插槽"
        elif locality:
            common = set.intersection(*locality)
            if len(common) == 1 and None not in common:
                pkg, method = next(iter(common)), "设备拓扑"
        groups.append([driver, key, pkg, method, channels])
    # Shared PCI root locality can point both AMD sensors at the same socket.
    # Do not assign either on locality alone when an entire socket is missing.
    for driver in ("k10temp", "zenpower"):
        group = [g for g in groups if g[0] == driver]
        assigned = [g[2] for g in group if g[2] is not None]
        if len(packages) > 1 and packages.difference(assigned):
            for g in group:
                if g[3] == "设备拓扑" and assigned.count(g[2]) > 1:
                    g[2:4] = [None, "定位冲突"]
    return groups


def thermal_sample(probes):
    data = []
    for driver, key, pkg, method, channels in probes:
        for path, label in channels:
            raw = text(path)
            value = int(raw) / 1000 if re.fullmatch(r"-?\d+", raw) else None
            data.append((pkg, key, label, value, method))
    return data


def pct(value):
    return "—" if value is None else f"{value:.1f}%"


def degrees(value):
    return "—" if value is None else f"{value:.1f}°C"


def averaged(ids, deltas):
    total = idle = 0
    for i in ids:
        dt, di = deltas.get(i, (0, 0))
        total += dt
        idle += di
    return 100 * (1 - idle / total) if total else None


def cpu_delta(previous, current):
    result = {}
    for name, (total, idle) in current.items():
        if name == "cpu" or name not in previous:
            continue
        dt, di = total - previous[name][0], idle - previous[name][1]
        if dt > 0 and 0 <= di <= dt:
            result[int(name[3:])] = (dt, di)
    return result


def package_reading(sensors):
    for pattern in (r"Package id \d+", "Tdie", "Tctl"):
        valid = [(label, val) for _, _, label, val, _ in sensors
                 if val is not None and re.fullmatch(pattern, label)]
        if valid:
            return max(valid, key=lambda item: item[1])
    valid = [val for _, _, _, val, _ in sensors if val is not None]
    return ("探头最高", max(valid)) if valid else ("温度", None)


def spark(history, ceiling, width):
    levels = "▁▂▃▄▅▆▇█"
    return "".join("·" if n is None else levels[round(7 * max(0, min(1, n / ceiling)))]
                   for n in list(history)[-width:])


class CpuView:
    def __init__(self, ticks, overrides):
        self.overrides = overrides
        self.history = {}
        self.index = 0
        self.page = 0
        self.refresh(ticks)

    def refresh(self, ticks):
        self.ids = {int(k[3:]) for k in ticks if k != "cpu"}
        self.topo = topology(self.ids)
        self.members = {}
        for idx in sorted(self.ids):
            self.members.setdefault(self.topo[idx][0], []).append(idx)
        self.packages = sorted(self.members, key=lambda p: (p is None, p or 0))
        self.index %= max(1, len(self.packages))
        self.probes = cpu_probes(self.topo, self.overrides)
        self.temps = thermal_sample(self.probes)
        self.deltas = {}
        self.mhz = {}
        self.history = {p: (deque(maxlen=60), deque(maxlen=60)) for p in self.packages}

    def sensors(self, p):
        return [r for r in self.temps if p is not None and r[0] == p]

    def sample(self, previous, current):
        ids = {int(k[3:]) for k in current if k != "cpu"}
        if ids != self.ids:
            self.refresh(current)
        self.deltas = cpu_delta(previous, current)
        self.temps = thermal_sample(self.probes)
        self.mhz = cpu_frequencies()
        result = {}
        for p, members in self.members.items():
            util = averaged(members, self.deltas)
            label, temp = package_reading(self.sensors(p))
            history = self.history[p]
            history[0].append(util)
            history[1].append(temp)
            result[str(p) if p is not None else "unknown"] = dict(util_pct=util,
                temp_label=label, temp_C=temp, frequency_MHz=frequency_range(self.mhz, members))
        return result

    def summary(self, put, x, half, h):
        # Leave space for the detail panel on small terminals. Large machines can
        # cycle the selection through sockets outside the visible range.
        visible = max(1, min(len(self.packages), (h - 13) // 2))
        start = (self.index // visible) * visible
        for offset, p in enumerate(self.packages[start:start+visible]):
            idx = start + offset
            name = f"CPU {p}" if p is not None else "未知插槽"
            a, b = self.history[p]
            label, temp = package_reading(self.sensors(p))
            used = averaged(self.members[p], self.deltas)
            clocks = frequency_range(self.mhz, self.members[p])
            freq = f"  {clocks[0]:.0f}–{clocks[1]:.0f} MHz" if clocks else ""
            y = 2 + offset * 2
            put(y,x,clipped(f"{'›' if idx == self.index else ' '} {name}  {pct(used)}{freq}", half), 2, True)
            put(y,x+half+2,clipped(f"{name}  {label} {degrees(temp)}",half), 3, True)
            put(y+1,x,spark(a,100,half),2)
            put(y+1,x+half+2,spark(b,100,half),3)
        y = 2 + visible * 2
        unknown = {}
        for reading in self.temps:
            if reading[0] is None:
                unknown.setdefault(reading[1], []).append(reading)
        for key, readings in unknown.items():
            if y >= h-10:
                break
            label, value = package_reading(readings)
            put(y,x,f"未定位探头  {key}   {label} {degrees(value)}",3)
            y += 1
        if not self.temps:
            put(y,x,"未发现 CPU 温度探头。可运行 --diagnose-sensors 检查。",3)
            y += 1
        elif all(r[3] is None for r in self.temps):
            put(y,x,"已发现探头，但本次读取无有效温度。",3)
            y += 1
        return y + 1

    def rows(self, inv, freq):
        if not self.packages:
            return [("没有可读取的逻辑 CPU",3)]
        p = self.packages[self.index]
        title = f"CPU {p}" if p is not None else "未知插槽"
        rows = [(f"{title}   ←→/HL 切插槽   V 切换：核心 / 温度 / 规格",1)]
        sensors = self.sensors(p)
        unknown = [r for r in self.temps if r[0] is None]
        if self.page == 2:
            return rows + cpu_inventory_rows(inv, freq)
        if self.page == 1:
            for name, entries in ((title+" 温度探头", sensors), ("归属未确认的探头", unknown)):
                rows.append((name,1))
                rows.extend((f"{key}  {label}  {degrees(value)}  {method}",0)
                            for _, key, label, value, method in entries)
                if not entries:
                    rows.append(("无",0))
            return rows
        rows.append((inv.get("Model name",NA),1))
        groups = {}
        for idx in self.members[p]:
            _, core, die = self.topo[idx]
            groups.setdefault((die, core, idx if core is None else -1), []).append(idx)
        rows.append((f"{len(self.members[p])} 个逻辑 CPU  ·  核心利用率按所属线程的 CPU 时间计算",0))
        if not any(re.fullmatch(r"Core \d+",r[2]) for r in sensors):
            rows.append(("逐核温度未提供。按 V 查看封装、CCD 或未定位的探头。",3))
        core_counts = Counter(group[1] for group in groups)
        for (die, core, _), ids in sorted(groups.items(), key=lambda item: tuple(-1 if n is None else n for n in item[0])):
            name = f"核 {core}" if core is not None else "未知核心"
            if die is not None:
                name = f"D{die} {name}"
            temps = [r[3] for r in sensors if r[2] == f"Core {core}" and r[3] is not None]
            unique_core = core_counts[core] == 1
            temp = f"  {degrees(temps[0])}" if unique_core and len(temps) == 1 else ""
            threads = "   ".join(f"CPU{i} {pct(averaged([i], self.deltas))}" for i in ids)
            rows.append((f"{name}  {pct(averaged(ids,self.deltas))}{temp}   │   {threads}",0))
        return rows


def interfaces():
    names = [line.split(":", 1)[0].strip() for line in text("/proc/net/dev").splitlines() if ":" in line]
    return sorted(name for name in names if name != "lo")


PALETTE = (curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_MAGENTA)


def clipped(value, width):
    chars = []
    for char in value:
        size = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if width < size:
            break
        chars.append(char)
        width -= size
    return "".join(chars)


def chart(put, x, y, width, height, label, value, samples, ceiling, color):
    put(y, x, clipped(label + "   " + value, width), color, True)
    cols = min(width, 60)
    data = list(samples)[-cols:]
    levels = " ▁▂▃▄▅▆▇█"
    for row in range(height):
        floor = (height - row - 1) * 8
        cells = []
        for sample in data:
            if sample is None:
                cells.append(" ")
                continue
            level = round(max(0, min(1, sample / ceiling)) * height * 8)
            cells.append("·" if level == 0 and floor == 0 else levels[max(0, min(8, level-floor))])
        put(y+1+row, x, " " * (cols-len(data)) + "".join(cells), color)
    put(y+1+height, x, "─" * cols, color)


NA = "未提供"
ENV = {**os.environ, "LC_ALL": "C"}


def output(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                                env=ENV, timeout=8, stdin=subprocess.DEVNULL)
        return result.stdout if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def fields(lines):
    result = {}
    for line in lines.splitlines():
        key, sep, value = line.strip().partition(":")
        if sep:
            result[key.strip()] = value.strip()
    return result


def cpu_inventory():
    raw = fields(output(["lscpu"]))
    proc = fields(text("/proc/cpuinfo").split("\n\n")[0])
    if not raw.get("Model name"):
        raw["Model name"] = proc.get("model name", NA)
    raw.setdefault("CPU(s)", str(os.cpu_count() or NA))
    return raw


def dimm_inventory():
    exe = shutil.which("dmidecode")
    if not exe and os.access("/usr/sbin/dmidecode", os.X_OK):
        exe = "/usr/sbin/dmidecode"
    dump = output([exe, "-t", "memory"]) if exe else ""
    if exe and "Memory Device" not in dump and os.geteuid() != 0:
        dump = output(["sudo", "-n", exe, "-t", "memory"])
    if not exe:
        hint = "安装内存读取工具：sudo apt install dmidecode"
    elif not dump and os.geteuid() != 0:
        hint = "请退出面板，在同一 SSH 终端运行 sudo -v，再打开面板。用 sudo dmidecode -t 17 核对。"
    else:
        hint = "固件数据中未读到 DIMM 记录。请检查 sudo dmidecode -t 17 的输出。"

    devices, arrays = [], []
    for block in re.split(r"(?m)^Handle ", dump):
        if re.search(r"(?m)^Memory Device\s*$", block):
            devices.append(fields(block))
        elif re.search(r"(?m)^Physical Memory Array\s*$", block):
            arrays.append(fields(block))
    return {"slots": devices, "arrays": arrays, "hint": hint if not devices else ""}


def network_stats(iface):
    for line in text("/proc/net/dev").splitlines():
        name, sep, values = line.partition(":")
        if sep and name.strip() == iface:
            v = list(map(int,values.split()))
            return dict(zip(("rx_bytes","tx_bytes","rx_errors","tx_errors","rx_drops","tx_drops"),
                            (v[0],v[8],v[2],v[10],v[3],v[11])))
    return {}


def route_info(peer, source=None):
    if not peer:
        return {}
    args = ["ip", "-j", "-4", "route", "get", str(peer)]
    if source:
        args += ["from", source]
    rows = json.loads(output(args) or "[]")
    return rows[0] if rows else {}


def port_info(iface, peer):
    base = SYSNET / iface
    info = {field:text(base/field,NA) for field in ("address","mtu","speed","duplex","operstate","carrier")}
    info["numa"] = text(base/"device/numa_node",NA)
    info["local_cpus"] = text(base/"device/local_cpulist",NA)
    info["driver"] = fields(output(["ethtool","-i",iface]))
    info["route"] = route_info(peer)
    addresses = json.loads(output(["ip","-j","-4","addr","show","dev",iface]) or "[]")
    info["ipv4"] = [item["local"] for row in addresses for item in row.get("addr_info",[]) if "local" in item]
    return info


def capacity_mib(available_kib):
    available = available_kib // 1024
    # Account for inherited cgroup v2 limits as well as the host's MemAvailable.
    root = Path("/sys/fs/cgroup")
    rel = next((s[3:] for s in text("/proc/self/cgroup").splitlines() if s.startswith("0::")), "/")
    path = (root / rel.lstrip("/")).resolve()
    for folder in [path,*path.parents]:
        if folder != root and root not in folder.parents:
            continue
        cap, used = text(folder/"memory.max"), text(folder/"memory.current")
        if cap.isdigit() and used.isdigit():
            available = min(available, max(0,int(cap)-int(used))//1048576)
    return available


def vm_target(available_kib, requested_gib):
    available = capacity_mib(available_kib)
    target = int(requested_gib*1024) if requested_gib else min(16384,available//4)
    if target < 16 or target > available*0.75:
        raise ValueError(f"目标 {target} MiB；可用预算 {available} MiB，需保留至少 25%")
    return target


def worker_rss(pid):
    # A single VM worker can fork a child. Use largest anonymous RSS, not a sum of shared pages.
    stack, seen, sizes = [pid], set(), []
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        base = Path("/proc")/str(p)
        mem = fields(text(base/"status")).get("RssAnon","").split()
        if mem and mem[0].isdigit():
            sizes.append(int(mem[0])/1024)
        stack.extend(int(n) for n in text(base/"task"/str(p)/"children").split() if n.isdigit())
    return max(sizes) if sizes else None


def cpustat():
    data = {}
    for row in text("/proc/stat").splitlines():
        if not row.startswith("cpu"):
            break
        name, *nums = row.split()
        v = list(map(int,nums[:8]))
        data[name] = sum(v), v[3]+v[4]
    return data


def usage(before, after):
    result = {}
    for k, (total, idle) in after.items():
        if k in before and total > before[k][0]:
            result[k] = max(0,min(100,100*(1-(idle-before[k][1])/(total-before[k][0]))))
    return result


def cpu_frequencies():
    values = {}
    for block in text("/proc/cpuinfo").split("\n\n"):
        row = fields(block)
        idx = number(row.get("processor", ""))
        mhz = row.get("cpu MHz", "")
        if idx is not None and re.fullmatch(r"\d+(?:\.\d+)?", mhz):
            values[idx] = float(mhz)
    return values


def frequency_range(values, ids):
    clocks = [values[i] for i in ids if i in values]
    return (min(clocks), max(clocks)) if clocks else None


def pretty_rate(mbps):
    if mbps is None:
        return "等待采样"
    if mbps >= 1000:
        return f"{mbps/1000:.2f} Gb/s"
    if mbps >= 1:
        return f"{mbps:.2f} Mb/s"
    if mbps >= .001:
        return f"{mbps*1000:.1f} kb/s"
    return f"{mbps*1e6:.0f} b/s"


def net_delta(before, after):
    return {k:after[k]-v for k,v in before.items() if k in after and after[k]>=v}


def edac_counts():
    counts = {}
    for mc in Path("/sys/devices/system/edac/mc").glob("mc[0-9]*"):
        for key in ("ce_count", "ue_count"):
            value = text(mc / key)
            if value.isdigit():
                counts[f"{mc.name}/{key}"] = int(value)
    return counts


def ping_update(log):
    with log.open("rb") as f:
        f.seek(max(0, log.stat().st_size - 8192))
        lines = f.read().decode(errors="replace")
    replies = re.findall(r"icmp_seq=(\d+).*?time([=<])([\d.]+)\s*ms", lines)
    if not replies:
        return "等待 ICMP 回复"
    seq, comparison, delay = replies[-1]
    return f"最近回复  seq={seq}   RTT{comparison}{delay} ms"


def result_for(kind, rc, body, minimum):
    if kind in ("tx","rx"):
        try:
            doc = json.loads(body)
            if doc.get("error"):
                return "失败", {"原因":doc["error"]}
            end = doc["end"]
            gbps = end["sum_received"]["bits_per_second"]/1e9
            metrics = {"接收端_Gbps":round(gbps,4),"TCP_重传":end["sum_sent"].get("retransmits"),
                       "最低_Gbps":minimum}
            if rc:
                return "失败", metrics
            if minimum is None:
                return "已测量（未设带宽门限）",metrics
            return ("通过" if gbps >= minimum else "未达标"),metrics
        except (ValueError,KeyError,TypeError):
            return "无有效吞吐结果", {"原因":body.strip()[-200:]}
    if kind == "ping":
        match = re.search(r"(\d+) packets transmitted, (\d+) received,.*?([\d.]+)% packet loss",body)
        if not match:
            return "无有效收包结果", {"原因":body.strip()[-200:]}
        sent,recv,loss = match.groups()
        metrics = {"发送":int(sent),"接收":int(recv),"丢包率_pct":float(loss)}
        rtt = re.search(r"min/avg/max/\w+ = ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)",body)
        if rtt:
            metrics["平均_RTT_ms"] = float(rtt[2])
        return ("通过" if not rc and float(loss)==0 and int(recv)>0 else "未通过"),metrics
    if rc:
        return "失败或未完成", {"退出码":rc,"末行":body.strip().splitlines()[-1:] }
    passed = re.search(r"passed:\s*([1-9]\d*)",body,re.I)
    skipped = re.search(r"skipped:\s*([1-9]\d*)",body,re.I)
    if skipped or not passed:
        return "工具已退出，需复核日志",{}
    return "工具校验通过",{"通过的工作进程":int(passed[1])}


class Run:
    def __init__(self):
        self.proc = self.log = None
        self.status = "监控中"
        self.detail = ""
        self.throughput = {}
        self.kind = ""
        self.started = 0
        self.rss = None
        self.peak = 0
        self.stop_at = None

    def start(self, kind, title, cmd, metadata):
        if not shutil.which(cmd[0]):
            raise ValueError("缺少工具 " + cmd[0] + "，请先安装")
        LOGS.mkdir(exist_ok=True)
        self.handle = tempfile.NamedTemporaryFile(mode="w",dir=LOGS,suffix=".log",
                    prefix=time.strftime("%Y%m%d-%H%M%S-")+kind+"-",delete=False)
        self.log = Path(self.handle.name)
        self.meta = dict(metadata, kind=kind, command=cmd, host=socket.gethostname(),
                         start=time.strftime("%Y-%m-%dT%H:%M:%S%z"), version="2.3")
        try:
            self.proc = subprocess.Popen(cmd,stdout=self.handle,stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL,start_new_session=True,env=ENV)
        except BaseException:
            self.handle.close()
            raise
        self.stop_at = None
        self.kind, self.title, self.started = kind,title,time.monotonic()
        self.status, self.detail, self.peak, self.rss = title+" · 运行中","",0,None
        self.edac_before = edac_counts()
        self.before = network_stats(metadata["interface"])
        self.samples = []

    def sample(self, load, temp, available, rx, tx, packages):
        row = dict(seconds=round(time.monotonic()-self.started,1),cpu_pct=load,
                   max_cpu_temp_C=temp,cpu_packages=packages,available_KiB=available,rx_Mbps=rx,tx_Mbps=tx)
        if self.kind=="ram":
            self.rss = worker_rss(self.proc.pid)
            if self.rss is not None:
                self.peak = max(self.peak,self.rss)
            row["worker_max_anon_MiB"] = self.rss
        if self.kind == "ping":
            self.detail = ping_update(self.log)
        elif self.kind in ("tx", "rx"):
            self.detail = f"接口总流量  RX {pretty_rate(rx)}   TX {pretty_rate(tx)}；任务带宽在结束后统计"
        self.samples.append(row)

    def finish(self, interrupted=False):
        rc = self.proc.wait()
        self.handle.close()
        self.proc = None
        body = self.log.read_text(errors="replace")
        verdict, metrics = result_for(self.kind,rc,body,self.meta["minimum_gbps"])
        if interrupted:
            verdict = "手动停止"
        if self.kind in ("cpu","ram"):
            for line in body.splitlines():
                # stress-ng --metrics-brief table: name, bogo ops, real time, user, system, rates.
                match = re.search(r"\]\s+(cpu|vm)\s+(\d+)\s+[\d.]+\s+[\d.]+\s+[\d.]+\s+([\d.]+)",line)
                if match:
                    metrics["bogo_ops"] = int(match[2])
                    metrics["bogo_ops_per_s_real"] = float(match[3])
        if self.kind=="ram":
            metrics["单进程匿名内存峰值_MiB"] = self.peak if self.rss is not None or self.peak else None
        delta = net_delta(self.before,network_stats(self.meta["interface"]))
        edac_after = edac_counts()
        edac_delta = net_delta(self.edac_before, edac_after)
        if self.kind in ("cpu","ram") and any(edac_delta.values()) and not interrupted:
            verdict = "出现新增 ECC 事件，需复核"
        if self.kind in ("tx","rx","ping") and any(delta.get(k,0) for k in ("rx_errors","tx_errors")) and not interrupted:
            verdict = "网口错误计数增加，需复核"
        verdict_detail = "  ".join(f"{k}={v}" for k,v in metrics.items() if v is not None)
        self.status = self.title+" · "+verdict
        self.detail = verdict_detail
        self.detail = self.detail or verdict
        if self.kind in ("tx", "rx"):
            key = (self.meta["interface"], self.kind)
            if not interrupted and rc == 0 and "接收端_Gbps" in metrics:
                self.throughput[key] = f"接收端平均 {metrics['接收端_Gbps']:.4f} Gb/s · {verdict}"
            else:
                self.throughput[key] = f"{verdict} · 无有效带宽"
                if not interrupted and "connection refused" in body.lower():
                    port = self.meta["port"]
                    self.detail = f"{self.meta['peer']}:{port} 拒绝连接。请检查对端 iperf3 -s -p {port} 是否监听，以及端口访问规则。"

        report = dict(self.meta, elapsed_seconds=round(time.monotonic()-self.started,1),
                      end=time.strftime("%Y-%m-%dT%H:%M:%S%z"),exit_code=rc,result=verdict,
                      metrics=metrics,interface_counter_delta=delta,edac_start=self.edac_before or None,
                      edac_end=edac_after or None,edac_delta=edac_delta or None,samples=self.samples,raw_log=self.log.name)
        target=self.log.with_suffix(".json")
        tmp=target.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(report,ensure_ascii=False,indent=2))
            tmp.replace(target)
        except OSError as exc:
            self.detail = f"报告保存失败：{exc}"

    def request_stop(self):
        if self.proc and self.proc.poll() is None and self.stop_at is None:
            self.stop_at = time.monotonic()
            self.status = self.title + " · 正在停止"
            self.signal_group(signal.SIGTERM)

    def signal_group(self, sig):
        try:
            os.killpg(self.proc.pid, sig)
        except ProcessLookupError:
            pass

    def poll(self):
        if self.proc is None:
            return
        if self.proc.poll() is not None:
            self.finish(self.stop_at is not None)
        elif self.stop_at is not None and time.monotonic() - self.stop_at >= 3:
            self.signal_group(signal.SIGKILL)

    def stop(self):
        # Final cleanup when leaving curses, including signal-triggered exits.
        if self.proc:
            self.request_stop()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.signal_group(signal.SIGKILL)
            self.finish(self.stop_at is not None)


ACTIONS = ("实时总览","CPU 压测","内存校验","网络连通","吞吐 · 发送","吞吐 · 接收")
KINDS = ("","cpu","ram","ping","tx","rx")


def cpu_inventory_rows(inv, freq):
    rows = [("处理器  "+inv.get("Model name",NA),1),
            (f"插槽 {inv.get('Socket(s)',NA)}   每插槽核心 {inv.get('Core(s) per socket',NA)}   每核线程 {inv.get('Thread(s) per core',NA)}   逻辑 CPU {inv['CPU(s)']}",0),
            (f"采样频率范围 {freq}   当前进程可用逻辑 CPU {len(os.sched_getaffinity(0))}",0)]
    for key,value in inv.items():
        if key not in ("Flags","Model name") and not key.startswith("Vulnerability "):
            rows.append((f"{key}   {value}",0))
    if inv.get("Flags"):
        rows.append(("指令集",1))
        words = inv["Flags"].split()
        rows.extend((" ".join(words[i:i+5]),0) for i in range(0,len(words),5))
    return rows


def ram_rows(inv, info):
    def gib(key):
        return f"{int(info[key].split()[0])/1048576:.2f}" if key in info else NA
    slots=inv["slots"]
    present=[s for s in slots if re.match(r"^[1-9]\d*\s",s.get("Size",""))]
    rows=[(f"系统可见 {gib('MemTotal')} GiB   当前可用 {gib('MemAvailable')} GiB",1),
          (f"空闲 {gib('MemFree')}   缓存 {gib('Cached')}   缓冲 {gib('Buffers')}   Swap 可用 {gib('SwapFree')} GiB",0)]
    if not slots:
        rows.append((inv.get("hint") or "无法读取 DIMM 资料，请检查 sudo dmidecode -t 17。",3))
    else:
        rows.append((f"固件报告 {len(slots)} 个槽位，其中 {len(present)} 个报告了有效容量",1))
    for array in inv["arrays"]:
        rows.append((f"{array.get('Location',NA)}   ECC {array.get('Error Correction Type',NA)}   最大容量 {array.get('Maximum Capacity',NA)}",0))
    for slot in slots:
        rows.append((f"{slot.get('Locator',NA)}   {slot.get('Size',NA)}   {slot.get('Type',NA)}   {slot.get('Configured Memory Speed',slot.get('Configured Clock Speed',NA))}",2))
        if slot in present:
            for keys in [("Manufacturer","Part Number"),("Speed","Rank","Form Factor"),
                         ("Data Width","Total Width","Bank Locator"),("Serial Number","Configured Voltage")]:
                rows.append(("   ".join(f"{k} {slot.get(k,NA)}" for k in keys),0))
    return rows


def net_rows(port,iface,peer,stats):
    route=port["route"]
    return [(f"{iface}   {port['operstate']}   链路 {port['speed']} Mb/s   双工 {port['duplex']}",1),
            (f"IPv4 {', '.join(port['ipv4']) or NA}   MTU {port['mtu']}",0),
            (f"对端 {peer or NA}   系统出口 {route.get('dev',NA)}   源 {route.get('prefsrc',route.get('src',NA))}",0),
            (f"下一跳 {route.get('gateway','直连或未报告')}   MAC {port['address']}",0),
            (f"驱动 {port['driver'].get('driver',NA)}   PCI {port['driver'].get('bus-info',NA)}   NUMA {port['numa']}",0),
            ("本地 CPU "+port["local_cpus"],0),
            (f"累计 RX 错误 {stats.get('rx_errors',NA)} / 丢弃 {stats.get('rx_drops',NA)}   TX 错误 {stats.get('tx_errors',NA)} / 丢弃 {stats.get('tx_drops',NA)}",0),
            ("连通测试显示丢包和 RTT；吞吐测试使用接收端统计。",0)]


def prepare(idx, args, iface, inventory, available, requested_gib):
    kind = KINDS[idx]
    meta = dict(interface=iface,peer=str(args.peer) if args.peer else None,
                duration_s=args.seconds,minimum_gbps=args.min_gbps,inventory=inventory)
    if kind=="cpu":
        workers=len(os.sched_getaffinity(0))
        meta["worker_count"]=workers
        cmd=["stress-ng","--cpu",str(workers),"--verify"]
        title=f"CPU · {workers} 个工作进程"
    elif kind=="ram":
        target=vm_target(available,requested_gib)
        meta["target_MiB"]=target
        cmd=["stress-ng","--vm","1","--vm-bytes",f"{target}M","--vm-keep","--verify"]
        title=f"内存 · 目标 {target/1024:.2f} GiB"
    else:
        if not args.peer or args.peer.is_loopback or args.peer.is_multicast or args.peer.is_unspecified:
            raise ValueError("启动面板时请用 --peer 设置独立对端的单播 IPv4")
        port=port_info(iface,args.peer)
        route=port["route"]
        src=route.get("prefsrc") or route.get("src")
        if route.get("type")=="local" or route.get("dev")!=iface or src not in port["ipv4"]:
            raise ValueError(f"到 {args.peer} 的出口为 {route.get('dev',NA)}；请核对所选接口和源地址")
        if route_info(args.peer,src).get("dev")!=iface or port["carrier"]=="0":
            raise ValueError("源地址路由或物理链路不可用")
        meta.update(source=src, port_info=port)
        if kind=="ping":
            cmd=["ping","-n","-I",iface,"-c",str(args.seconds),"-w",str(args.seconds+2),str(args.peer)]
        else:
            meta["port"] = args.port
            cmd=["iperf3","-4","-c",str(args.peer),"-B",src,"-p",str(args.port),"-P",str(args.streams),
                 "--connect-timeout","3000","-t",str(args.seconds),"-J"]
            if kind=="rx":
                cmd.append("-R")
        title=f"{ACTIONS[idx]} · {iface}"
    if kind in ("cpu","ram"):
        cmd+=["--timeout",f"{args.seconds}s","--metrics-brief"]
    meta["available_KiB_at_start"] = available
    if not shutil.which(cmd[0]):
        raise ValueError("缺少工具 " + cmd[0] + "，请先安装")
    meta["engine_version"] = output([cmd[0], "-V" if kind=="ping" else "--version"]).splitlines()[:1]
    return kind,title,cmd,meta


def read_inventory():
    return {"cpu": cpu_inventory(), "memory": dimm_inventory()}


def initial_data(args):
    ports=interfaces()
    iface=args.iface or route_info(args.peer).get("dev")
    if iface not in ports:
        iface=next((p for p in ports if text(SYSNET/p/"operstate")=="up"),next(iter(ports),"lo"))
    inventory=read_inventory()
    port=port_info(iface,args.peer)
    ticks=cpustat()
    cpu = CpuView(ticks, dict(args.sensor_socket))
    return iface, inventory, port, ticks, cpu


def refreshed_data(iface, args):
    ticks = cpustat()
    return read_inventory(), port_info(iface,args.peer), CpuView(ticks,dict(args.sensor_socket))


def background(fn, *args):
    # Only read-only prechecks run here. Child tests are launched on the UI
    # thread after it accepts the result, so cancellation cannot start a test.
    future = Future()
    def work():
        try:
            future.set_result(fn(*args))
        except Exception as exc:
            future.set_exception(exc)
    threading.Thread(target=work, daemon=True).start()
    return future


def screen(win,args,test):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    win.keypad(True)
    win.timeout(100)
    colors={0:0}
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            bg=-1
        except curses.error:
            bg=curses.COLOR_BLACK
        for idx,fg in enumerate(PALETTE,1):
            curses.init_pair(idx,fg,bg)
            colors[idx]=curses.color_pair(idx)
    def put(y,x,value,color=0,bold=False):
        h,w=win.getmaxyx()
        if 0<=y<h and 0<=x<w-1:
            try:
                win.addstr(y,x,clipped(str(value),w-x-1),colors.get(color,0)|(curses.A_BOLD if bold else 0))
            except curses.error:
                pass

    loading = background(initial_data, args)
    boot_message = "正在读取 CPU、内存和网口资料…   Q 退出"
    while not loading.done():
        win.erase()
        put(1,1,boot_message,1)
        win.refresh()
        key = win.getch()
        if key in (ord("q"),ord("Q"),27):
            return
        if key in (10,13,curses.KEY_ENTER,ord("s"),ord("S"),19):
            boot_message = "初始化中，当前没有测试。主界面出现后选中项目，再按 Enter。"
    iface, inventory, port, ticks, cpu = loading.result()
    pending = None
    operation = ""
    next_iface = iface
    stats=network_stats(iface)
    samples={key:deque(maxlen=60) for key in ("cpu","mem","temp","rx","tx","rss")}
    last=time.monotonic()
    selected=scroll=0
    sizes=[0,1,4,16,32,64]
    requested=args.ram_gib
    loads={}
    freq=NA
    message=""
    info=fields(text("/proc/meminfo"))
    while True:
        test.poll()
        if pending is not None and pending.done():
            try:
                result = pending.result()
                if operation == "启动":
                    test.start(*result)
                    samples["rss"].clear()
                    message = ""
                elif operation == "刷新":
                    inventory, port, fresh_cpu = result
                    fresh_cpu.page = cpu.page
                    if cpu.packages and cpu.packages[cpu.index] in fresh_cpu.packages:
                        fresh_cpu.index = fresh_cpu.packages.index(cpu.packages[cpu.index])
                    cpu = fresh_cpu
                    message = "硬件资料已刷新"
                elif operation == "网口":
                    iface, port = next_iface, result
                    stats = network_stats(iface)
                    samples["rx"].clear()
                    samples["tx"].clear()
                    last, ticks = time.monotonic(), cpustat()
                    message = "当前网口 " + iface
            except (OSError, ValueError) as exc:
                message = str(exc)
            pending = None
            operation = ""
        now=time.monotonic()
        if now-last>=1:
            updated=cpustat()
            loads=usage(ticks,updated)
            packages=cpu.sample(ticks,updated)
            ticks=updated
            info=fields(text("/proc/meminfo"))
            total,avail=(int(info[k].split()[0]) for k in ("MemTotal","MemAvailable"))
            current=network_stats(iface)
            changes=net_delta(stats,current)
            rx,tx=[changes[k]*8/(now-last)/1e6 if k in changes else None for k in ("rx_bytes","tx_bytes")]
            stats,last=current,now
            temp=max((r[3] for r in cpu.temps if r[3] is not None), default=None)
            clocks=frequency_range(cpu.mhz,cpu.ids)
            freq=f"{clocks[0]:.0f}–{clocks[1]:.0f} MHz" if clocks else NA
            if test.proc:
                test.sample(loads.get("cpu"),temp,avail,rx,tx,packages)
            for key,v in dict(cpu=loads.get("cpu"),mem=100*(1-avail/total),temp=temp,rx=rx,tx=tx,
                              rss=test.rss if test.proc and test.kind=="ram" else None).items():
                samples[key].append(v)
        total,avail=(int(info[k].split()[0]) for k in ("MemTotal","MemAvailable"))
        h,w=win.getmaxyx()
        win.erase()
        put(0,1,"硬件测试  /  "+socket.gethostname(),1,True)
        if h<22 or w<78:
            put(2,1,"请放大至 78 列 × 22 行；S 停止，Q 退出",3)
        else:
            x=20
            width=w-x-2
            half=(width-2)//2
            for y in range(2,h-4):
                put(y,x-2,"│",1)
            for i,action in enumerate(ACTIONS):
                put(3+i,1,("› " if i==selected else "  ")+action,2 if i==selected else 0,i==selected)
            put(11,1,clipped(iface,16))
            put(12,1,port["operstate"])
            put(14,1,f"时长 {args.seconds}s")
            put(16,1,"内存目标")
            put(17,1,f"{requested:g} GiB" if requested else "自动 ≤16 GiB",3)
            def latest(key):
                return samples[key][-1] if samples[key] else None
            def numeric(key,unit):
                v=latest(key)
                return NA if v is None else f"{v:.1f}{unit}"
            plot_h=min(5,max(2,(h-18)//2))
            def plot(left,top,name,value,key,scale,color):
                chart(put,left,top,half,plot_h,name,value,samples[key],max(0.001,scale),color)
            scale=max([0.001]+[v for k in ("rx","tx") for v in samples[k] if v is not None])
            body=plot_h+5
            if selected==1:
                body=cpu.summary(put,x,half,h)
            elif selected==0:
                plot(x,2,"CPU",numeric("cpu","%"),"cpu",100,2)
                plot(x+half+2,2,"最高温度",numeric("temp","°C"),"temp",max(100,latest("temp") or 0),3)
            elif selected==2:
                plot(x,2,"整机已用",f"{(total-avail)/1048576:.1f} GiB","mem",100,1)
                target=test.meta["target_MiB"] if test.kind=="ram" and test.proc else None
                if not target:
                    try:
                        target=vm_target(avail,requested)
                    except ValueError:
                        target=0
                plot(x+half+2,2,"测试进程",numeric("rss"," MiB"),"rss",max(target,1),2)
            else:
                plot(x,2,"网口总接收",pretty_rate(latest("rx")),"rx",scale,1)
                plot(x+half+2,2,"网口总发送",pretty_rate(latest("tx")),"tx",scale,4)
            if selected==0:
                plot(x,body,"内存",f"{(total-avail)/1048576:.1f}/{total/1048576:.1f} GiB","mem",100,1)
                plot(x+half+2,body,"网口接收",pretty_rate(latest("rx")),"rx",scale,4)
                put(body+plot_h+2,x,"网口发送  "+pretty_rate(latest("tx")),4)
            else:
                if selected==1:
                    rows=cpu.rows(inventory["cpu"],freq)
                elif selected==2:
                    rows=ram_rows(inventory["memory"],info)
                    rows.insert(0,(f"测试目标 {target/1024:.2f} GiB   最大工作进程匿名 RSS 峰值 {test.peak:.0f} MiB" if test.kind=="ram" else f"下次测试目标 {target/1024:.2f} GiB",2))
                else:
                    rows=net_rows(port,iface,args.peer,stats)
                    kind = KINDS[selected]
                    if kind == "ping":
                        rows.insert(0,("Ping 连通测试  ·  查看 RTT 和丢包率",1))
                    else:
                        outcome = test.throughput.get((iface,kind), "尚未测量")
                        if test.proc and test.kind == kind and test.meta["interface"] == iface:
                            outcome = "进行中，结束后统计接收端平均吞吐"
                        rows.insert(0,(f"本次会话 · {ACTIONS[selected]}  {args.peer or NA}:{args.port}   {outcome}",2))

                # Wrap using actual terminal cell widths so long model numbers remain readable.
                wrapped=[]
                for line,color in rows:
                    while line:
                        part=clipped(line,width)
                        wrapped.append((part,color))
                        line=line[len(part):]
                count=max(1,h-5-body)
                scroll=min(scroll,max(0,len(wrapped)-count))
                for i,(line,color) in enumerate(wrapped[scroll:scroll+count]):
                    put(body+i,x,line,color)
                put(h-5,x,f"资料 {scroll+1}–{min(scroll+count,len(wrapped))}/{len(wrapped)}   PgUp/PgDn 翻页",1)
            remain=f"   剩余 {max(0,args.seconds-int(now-test.started))}s" if test.proc and test.stop_at is None else ""
            put(h-4,1,"任务  "+test.status+remain,2,True)
            put(h-3,1,message or test.detail or (test.log.name if test.log else "选择测试查看硬件信息，回车开始"),3)
            put(h-2,1,"↑↓/JK 选择   Enter 开始   N/P 翻页   [ ] 内存容量   Tab 网口")
            put(h-1,1,"S 停止   Q 退出   R 刷新   0 总览   1–5 开测",1)
        win.refresh()
        key=win.getch()
        aliases = {"j":curses.KEY_DOWN, "k":curses.KEY_UP, "h":curses.KEY_LEFT,
                   "l":curses.KEY_RIGHT, "n":curses.KEY_NPAGE, "p":curses.KEY_PPAGE}
        if 0 <= key < 128:
            key = aliases.get(chr(key).lower(), key)
        if key in (ord("q"),ord("Q"),27):
            return
        if key in (ord("s"),ord("S"),19):
            if operation == "启动" and pending is not None:
                operation = "已取消"
                message = "已取消启动"
            elif test.proc:
                test.request_stop()
                message = ""
            else:
                message = "当前没有运行中的测试"
        elif key == 17:
            win.clearok(True)
            message = "已恢复终端显示"
        elif key in (curses.KEY_UP,curses.KEY_DOWN):
            message="" if pending is None else message
            selected=(selected+(1 if key==curses.KEY_DOWN else -1))%len(ACTIONS)
            scroll=0
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT,ord("v"),ord("V")) and selected != 1:
            message = "切换插槽或温度视图请先用上下键选中 CPU 压测"
        elif selected == 1 and key in (curses.KEY_LEFT, curses.KEY_RIGHT) and cpu.packages:
            cpu.index = (cpu.index + (1 if key == curses.KEY_RIGHT else -1)) % len(cpu.packages)
            message = f"当前插槽 {cpu.packages[cpu.index]}"
            scroll = 0
        elif selected == 1 and key in (ord("v"),ord("V")):
            cpu.page = (cpu.page + 1) % 3
            message = ("核心利用率","温度探头","处理器规格")[cpu.page]
            scroll = 0
        elif key in (curses.KEY_PPAGE,curses.KEY_NPAGE):
            if selected and h>=22 and w>=78:
                prev = scroll
                step = count if key == curses.KEY_NPAGE else -count
                scroll = max(0, min(scroll + step, len(wrapped) - count))
                message = ("已到页面边界" if scroll == prev else f"当前从第 {scroll+1} 行显示")
            else:
                message = "请选择具体测试项目后翻页"
        elif key==ord("0"):
            selected=scroll=0
            message = "实时总览"
        elif key in (ord("r"),ord("R")):
            if pending is None:
                pending = background(refreshed_data, iface, args)
                operation = "刷新"
            message = f"正在处理：{operation}"
        elif (key in (ord("["),ord("]"),9)) and (test.proc or pending is not None):
            message = "测试期间已锁定网口和容量，S 可停止" if test.proc else f"请等待当前操作：{operation}"
        elif key in (ord("["),ord("]")):
            options=sorted(set(sizes+[requested]))
            requested=options[(options.index(requested)+(1 if key==ord("]") else -1))%len(options)]
            message="已调整下次内存校验容量"
        elif key==9 and not test.proc:
            ports=interfaces() or ["lo"]
            next_iface=ports[(ports.index(iface)+1)%len(ports)] if iface in ports else ports[0]
            if next_iface == iface:
                message = f"只有一个可选网口：{iface}"
            else:
                operation = "网口"
                pending = background(port_info, next_iface, args.peer)
                message = "正在读取网口 " + next_iface
        elif key in (10,13,curses.KEY_ENTER) or key in range(ord("1"),ord("6")):
            if h<22 or w<78:
                continue
            if key in range(ord("1"),ord("6")):
                selected=key-ord("0")
                scroll=0
            if selected==0:
                message = "实时总览。请用 ↓ 选择测试项目，再按 Enter；S 停止当前任务"
            elif test.proc:
                message="已有测试运行，按 S 停止后再启动"
            elif pending is not None:
                message = f"请等待当前操作：{operation}"
            else:
                operation = "启动"
                pending = background(prepare,selected,args,iface,inventory,avail,requested)
                message = f"正在准备{ACTIONS[selected]}，S 可取消"
        elif key not in (-1,curses.KEY_RESIZE):
            message = "未识别的按键，请参照底部快捷键"


def sensor_socket(value):
    key, sep, pkg = value.partition("=")
    if not sep or not key or not pkg.isdigit():
        raise argparse.ArgumentTypeError("格式为设备标识=物理插槽编号")
    return key, int(pkg)


def diagnose_sensors(overrides):
    ticks = cpustat()
    topo = topology({int(k[3:]) for k in ticks if k != "cpu"})
    packages = sorted({p for p, _, _ in topo.values() if p is not None})
    print("Linux CPU 插槽:", packages)
    probes = cpu_probes(topo, overrides)
    for chip in sorted(HWMON.glob("hwmon*")):
        device = sensor_device(chip)
        print(f"{chip.name}  {text(chip/'name', NA)}  {device.name}  "
              f"numa={text(device/'numa_node', NA)}  local_cpulist={text(device/'local_cpulist', NA)}")
    if not probes:
        print("没有发现支持的 CPU 温度探头。AMD 可先检查 k10temp 驱动和 sensors 输出。")
    for pkg, key, label, value, method in thermal_sample(probes):
        print(f"{key}  {label}  {degrees(value)}  插槽={pkg if pkg is not None else '未知'}  {method}")


def main():
    p=argparse.ArgumentParser(description="Ubuntu 硬件测试台 2.3")
    p.add_argument("--seconds",type=int,default=60)
    p.add_argument("--iface",choices=interfaces())
    p.add_argument("--peer",type=ipaddress.IPv4Address)
    p.add_argument("--port",type=int,default=5201)
    p.add_argument("--streams",type=int,default=4)
    p.add_argument("--ram-gib",type=float,default=0,help="0 为自动；也可在界面内用 [ ] 切换")
    p.add_argument("--min-gbps",type=float,help="每个方向接收端带宽验收下限，省略仅记录实测值")
    p.add_argument("--sensor-socket", action="append", type=sensor_socket, default=[],
                   metavar="DEVICE=SOCKET", help="按已核实的硬件对应关系指定探头插槽，可重复")
    p.add_argument("--diagnose-sensors",action="store_true",help="打印温度探头、设备归属及原始标签后退出")
    args=p.parse_args()
    if args.diagnose_sensors:
        diagnose_sensors(dict(args.sensor_socket))
        return
    if not (1<=args.seconds<=86400 and 1<=args.port<=65535 and 1<=args.streams<=64
            and math.isfinite(args.ram_gib) and args.ram_gib>=0
            and (args.min_gbps is None or math.isfinite(args.min_gbps) and args.min_gbps>0)):
        p.error("请检查时长、端口、并发数、内存及带宽参数")
    def terminate(signum,frame):
        raise SystemExit(128+signum)
    for sig in (signal.SIGHUP,signal.SIGTERM):
        signal.signal(sig,terminate)
    run=Run()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        p.exit(2, "需要交互式终端，请在 SSH 登录后运行，或使用 ssh -t。\n")
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    mode = termios.tcgetattr(fd)
    mode[0] &= ~termios.IXON
    try:
        termios.tcsetattr(fd, termios.TCSANOW, mode)
        curses.wrapper(screen,args,run)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            termios.tcsetattr(fd,termios.TCSANOW,original)
        finally:
            run.stop()


if __name__=="__main__":
    main()
