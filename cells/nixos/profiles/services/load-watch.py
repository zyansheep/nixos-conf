#!/usr/bin/env python3
"""load-watch: host load, memory/swap, I/O and thermal watchdog that alerts dither-chat.

Reads /proc and /sys directly (zero subprocesses in steady state) and posts alerts to the
dither-chat approvals API (`POST /api/approvals`, kind="alert") using the host's dither-ask token.
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
CLK_TCK = os.sysconf("SC_CLK_TCK")
NPROC = os.cpu_count() or 1
HOST = socket.gethostname()
SEVERITY_RANK = {"ok": 0, "normal": 1, "high": 2}
CAUSE_PRIORITY = {"memory": 0, "io": 1, "thermal": 2, "cpu": 3, "logs": 4}
GLIBC_STORE_RE = re.compile(rb"/nix/store/[a-z0-9]{32}-glibc-[0-9][^:\x00/\"' ]*")


@dataclasses.dataclass
class PsiMetric:
    some_10: float = 0.0
    some_60: float = 0.0
    some_300: float = 0.0
    full_10: float = 0.0
    full_60: float = 0.0
    full_300: float = 0.0


@dataclasses.dataclass
class CpuTimes:
    user: int = 0
    nice: int = 0
    system: int = 0
    idle: int = 0
    iowait: int = 0
    irq: int = 0
    softirq: int = 0
    steal: int = 0

    @property
    def total(self) -> int:
        return (
            self.user
            + self.nice
            + self.system
            + self.idle
            + self.iowait
            + self.irq
            + self.softirq
            + self.steal
        )


@dataclasses.dataclass
class RawCounters:
    ts: float
    cpu: CpuTimes
    pswpin: int
    pswpout: int
    pgmajfault: int
    pid_ticks: dict[int, int]
    pid_majflt: dict[int, int] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class Sample:
    ts: float
    load1: float
    load5: float
    load15: float
    runnable: int
    total_tasks: int
    d_state: int
    cpu_us: float
    cpu_sy: float
    cpu_wa: float
    cpu_id: float
    mem_total_b: int
    mem_avail_b: int
    arc_size_b: int
    arc_reclaimable_b: int
    eff_avail_b: int
    swap_total_b: int
    swap_used_b: int
    zram_compr_b: int | None
    swap_in_mbs: float
    swap_out_mbs: float
    majfault_s: float
    psi_cpu: PsiMetric
    psi_mem: PsiMetric
    psi_io: PsiMetric
    cpu_temp_c: float | None
    nvme_temp_c: float | None
    gpu_temp_c: float | None
    fans: list[tuple[str, int]]
    swap_is_zram_only: bool = False
    journal_mb_min: float = 0.0

    @property
    def mem_used_b(self) -> int:
        return max(0, self.mem_total_b - self.mem_avail_b)

    @property
    def eff_avail_pct(self) -> float:
        return (100.0 * self.eff_avail_b / self.mem_total_b) if self.mem_total_b else 100.0

    @property
    def swap_used_pct(self) -> float:
        return (100.0 * self.swap_used_b / self.swap_total_b) if self.swap_total_b else 0.0

    @property
    def swap_io_mbs(self) -> float:
        return self.swap_in_mbs + self.swap_out_mbs


@dataclasses.dataclass
class ProcInfo:
    pid: int
    comm: str
    state: str
    rss_b: int
    swap_b: int
    cpu_pct: float
    unit: str
    cmdline: str
    majflt_s: float = 0.0


@dataclasses.dataclass
class Finding:
    cause: str  # memory | io | cpu | thermal
    severity: str  # normal | high
    summary: str


@dataclasses.dataclass
class Config:
    url: str
    fallback_url: str | None
    token_file: Path
    state_file: Path
    interval: int = 20
    sustained: int = 3
    cooldown: int = 900
    recovery_samples: int = 9
    notify_recovery: bool = True
    # Thresholds
    mem_some_warn: float = 15.0
    mem_full_warn: float = 5.0
    mem_full_warn_high_avail: float = 8.0
    mem_some_crit: float = 30.0
    mem_full_crit: float = 15.0
    swap_io_warn_mbs: float = 10.0
    swap_io_crit_mbs: float = 25.0
    eff_avail_warn_pct: float = 12.0
    eff_avail_crit_pct: float = 8.0
    swap_used_warn_pct: float = 75.0
    swap_used_crit_pct: float = 88.0
    io_some_warn: float = 50.0
    io_full_warn: float = 10.0
    io_full_crit: float = 25.0
    d_state_warn: int = 6
    d_state_crit: int = 12
    d_state_crit_uncond: int = 18
    d_state_io_some_min: float = 15.0
    d_state_io_full_min: float = 5.0
    cpu_some_warn: float = 50.0
    cpu_some_crit: float = 75.0
    load5_warn_mult: float = 2.0
    load5_crit_mult: float = 3.0
    cpu_temp_warn: float = 88.0
    cpu_temp_crit: float = 95.0
    nvme_temp_warn: float = 70.0
    nvme_temp_crit: float = 78.0
    journal_window_s: int = 300
    journal_warn_mb_min: float = 6.0
    journal_crit_mb_min: float = 15.0


def read_text(path: str | Path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def parse_psi(path: str) -> PsiMetric:
    text = read_text(path)
    m = PsiMetric()
    if not text:
        return m
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        kind = parts[0]
        vals: dict[str, float] = {}
        for tok in parts[1:]:
            if "=" in tok:
                k, v = tok.split("=", 1)
                try:
                    vals[k] = float(v)
                except ValueError:
                    pass
        if kind == "some":
            m.some_10 = vals.get("avg10", 0.0)
            m.some_60 = vals.get("avg60", 0.0)
            m.some_300 = vals.get("avg300", 0.0)
        elif kind == "full":
            m.full_10 = vals.get("avg10", 0.0)
            m.full_60 = vals.get("avg60", 0.0)
            m.full_300 = vals.get("avg300", 0.0)
    return m


def read_cpu_times() -> CpuTimes:
    text = read_text("/proc/stat")
    if not text:
        return CpuTimes()
    for line in text.splitlines():
        if line.startswith("cpu "):
            cols = [int(x) for x in line.split()[1:9]]
            cols += [0] * (8 - len(cols))
            return CpuTimes(*cols[:8])
    return CpuTimes()


def read_vmstat() -> tuple[int, int, int]:
    text = read_text("/proc/vmstat")
    pswpin = pswpout = pgmajfault = 0
    if not text:
        return 0, 0, 0
    for line in text.splitlines():
        if line.startswith("pswpin "):
            pswpin = int(line.split()[1])
        elif line.startswith("pswpout "):
            pswpout = int(line.split()[1])
        elif line.startswith("pgmajfault "):
            pgmajfault = int(line.split()[1])
    return pswpin, pswpout, pgmajfault


def read_meminfo() -> tuple[int, int, int, int]:
    text = read_text("/proc/meminfo")
    vals: dict[str, int] = {}
    if text:
        for line in text.splitlines():
            if ":" not in line:
                continue
            k, rest = line.split(":", 1)
            toks = rest.split()
            if toks:
                try:
                    vals[k] = int(toks[0]) * 1024
                except ValueError:
                    pass
    mem_total = vals.get("MemTotal", 0)
    mem_avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    swap_total = vals.get("SwapTotal", 0)
    swap_free = vals.get("SwapFree", 0)
    return mem_total, mem_avail, swap_total, max(0, swap_total - swap_free)


def read_zfs_arc() -> tuple[int, int]:
    """Return (arc_size_bytes, reclaimable_arc_bytes)."""
    text = read_text("/proc/spl/kstat/zfs/arcstats")
    if not text:
        return 0, 0
    size = c_min = 0
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        if parts[0] == "size":
            size = int(parts[2])
        elif parts[0] == "c_min":
            c_min = int(parts[2])
    return size, max(0, size - c_min)


def read_zram_compr() -> int | None:
    total = 0
    found = False
    block_dir = Path("/sys/block")
    if not block_dir.is_dir():
        return None
    for entry in block_dir.iterdir():
        if not entry.name.startswith("zram"):
            continue
        mm = read_text(entry / "mm_stat")
        if mm:
            parts = mm.split()
            if len(parts) >= 3:
                try:
                    total += int(parts[2])  # mem_used_total
                    found = True
                except ValueError:
                    pass
    return total if found else None


def read_swap_is_zram_only() -> bool:
    """Return True when swap is enabled and every active swap device is /dev/zram*."""
    text = read_text("/proc/swaps")
    if not text:
        return False
    devices: list[str] = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if parts:
            devices.append(parts[0])
    return bool(devices) and all(d.startswith("/dev/zram") for d in devices)


def scan_journal_inodes() -> dict[tuple[int, int], int]:
    """Return {(st_dev, st_ino): st_size} for all readable systemd journal files."""
    out: dict[tuple[int, int], int] = {}
    for pattern in ("/var/log/journal/*/*.journal", "/run/log/journal/*/*.journal"):
        for path in glob.glob(pattern):
            try:
                st = os.stat(path)
                out[(st.st_dev, st.st_ino)] = st.st_size
            except OSError:
                pass
    return out


class JournalRateTracker:
    """Tracks journal byte growth (MiB/min) over a sliding window without subprocesses.

    Keying by (st_dev, st_ino) handles journal rotation renames cleanly (same inode -> 0 extra
    bytes) and dividing by at least `window_s` avoids false spikes from single 8 MiB file
    preallocations right after startup.
    """

    def __init__(self, window_s: int = 300) -> None:
        self.window_s = max(60, window_s)
        self._prev: dict[tuple[int, int], int] | None = None
        self._deltas: collections.deque[tuple[float, int]] = collections.deque()

    def update(self, ts: float, inodes: dict[tuple[int, int], int]) -> float:
        if self._prev is None:
            self._prev = dict(inodes)
            return 0.0
        delta_b = 0
        for key, size in inodes.items():
            prev_size = self._prev.get(key, 0)
            if size > prev_size:
                delta_b += size - prev_size
        self._prev = dict(inodes)
        self._deltas.append((ts, delta_b))
        cutoff = ts - self.window_s
        while self._deltas and self._deltas[0][0] < cutoff:
            self._deltas.popleft()
        total_b = sum(b for _, b in self._deltas)
        span_s = max(float(self.window_s), ts - self._deltas[0][0]) if self._deltas else float(self.window_s)
        return (total_b / (1024 * 1024)) / (span_s / 60.0)


def top_journal_spammers(since: str = "5 minutes ago", limit: int = 4000) -> list[tuple[str, int, float]]:
    """Query journalctl only when a log flood is detected to identify the top spamming units."""
    try:
        res = subprocess.run(
            [
                "journalctl",
                "--since",
                since,
                "-n",
                str(limit),
                "--output=json",
                "--output-fields=_SYSTEMD_UNIT,_SYSTEMD_USER_UNIT,SYSLOG_IDENTIFIER",
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    counts: collections.Counter[str] = collections.Counter()
    total = 0
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        unit = obj.get("_SYSTEMD_UNIT") or ""
        user_unit = obj.get("_SYSTEMD_USER_UNIT") or ""
        ident = obj.get("SYSLOG_IDENTIFIER") or ""
        if unit.startswith("user@") and user_unit:
            name = user_unit
        else:
            name = unit or user_unit or ident or "unknown"
        counts[name] += 1
        total += 1
    if not total:
        return []
    return [(name, cnt, 100.0 * cnt / total) for name, cnt in counts.most_common(5)]


@dataclasses.dataclass
class StaleGreetd:
    running_bin: str
    unit_bin: str
    running_glibc: str
    unit_glibc: str
    greeter_only: bool

    @property
    def key(self) -> str:
        return f"{self.running_bin}->{self.unit_bin}"


def _parse_unit_execstart(unit_text: str) -> str | None:
    for line in unit_text.splitlines():
        s = line.strip()
        if not s.startswith("ExecStart="):
            continue
        rhs = s.split("=", 1)[1].strip()
        if not rhs:
            continue
        tok = rhs.split()[0].lstrip("-@+!:")
        if tok:
            return tok
    return None


def _extract_glibc_label(bin_path: str) -> str | None:
    try:
        data = Path(bin_path).read_bytes()
    except OSError:
        return None
    matches = sorted({m.decode("ascii", errors="ignore") for m in GLIBC_STORE_RE.findall(data)})
    if not matches:
        return None
    # Strip /nix/store/<32-char hash>- prefix for readable output (e.g. glibc-2.44-57).
    return ",".join(m.rsplit("/", 1)[-1].split("-", 1)[-1] for m in matches)


def _find_running_greetd_bin() -> str | None:
    fallback: str | None = None
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    for name in entries:
        if not name.isdigit():
            continue
        comm = (read_text(f"/proc/{name}/comm") or "").strip()
        if comm != "greetd":
            continue
        try:
            parts = [p.decode("utf-8", errors="replace") for p in Path(f"/proc/{name}/cmdline").read_bytes().split(b"\x00") if p]
        except OSError:
            continue
        if not parts:
            continue
        if "--session-worker" not in parts:
            return parts[0]
        if fallback is None:
            fallback = parts[0]
    return fallback


def _parse_seat_greeter_only(loginctl_output: str) -> bool:
    """Return True when seat0 has a greeter session and no active graphical user session."""
    saw_greeter = False
    for line in loginctl_output.splitlines():
        cols = line.split()
        # Columns: SESSION UID USER SEAT LEADER CLASS [TTY ...]
        if len(cols) < 6:
            continue
        seat, cls = cols[3], cols[5]
        if seat.startswith("seat"):
            if cls == "greeter":
                saw_greeter = True
            elif cls in ("user", "user-early", "user-incomplete"):
                return False
    return saw_greeter


def seat0_is_greeter_only() -> bool:
    try:
        res = subprocess.run(
            ["loginctl", "list-sessions", "--no-legend", "--no-pager"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return _parse_seat_greeter_only(res.stdout)


def check_stale_greetd() -> StaleGreetd | None:
    """Detect when running greetd lags /etc/systemd/system/greetd.service across a glibc bump."""
    unit_text = read_text("/etc/systemd/system/greetd.service")
    if not unit_text:
        return None
    unit_bin = _parse_unit_execstart(unit_text)
    if not unit_bin:
        return None
    running_bin = _find_running_greetd_bin()
    if not running_bin or running_bin == unit_bin:
        return None
    running_glibc = _extract_glibc_label(running_bin)
    unit_glibc = _extract_glibc_label(unit_bin)
    if not running_glibc or not unit_glibc or running_glibc == unit_glibc:
        return None
    return StaleGreetd(
        running_bin=running_bin,
        unit_bin=unit_bin,
        running_glibc=running_glibc,
        unit_glibc=unit_glibc,
        greeter_only=seat0_is_greeter_only(),
    )


def read_hwmon() -> tuple[float | None, float | None, float | None, list[tuple[str, int]]]:
    cpu_temp: float | None = None
    nvme_temp: float | None = None
    gpu_temp: float | None = None
    fans: list[tuple[str, int]] = []
    hwmon_root = Path("/sys/class/hwmon")
    if not hwmon_root.is_dir():
        return None, None, None, fans

    for d in sorted(hwmon_root.iterdir()):
        name = (read_text(d / "name") or "").strip()
        # Temps
        for tf in sorted(d.glob("temp*_input")):
            raw = read_text(tf)
            if not raw:
                continue
            try:
                temp_c = int(raw.strip()) / 1000.0
            except ValueError:
                continue
            if temp_c <= 0 or temp_c > 150:
                continue
            prefix = tf.name[:-6]
            label = (read_text(d / f"{prefix}_label") or "").strip()
            if name == "k10temp" and (label in ("Tctl", "") or cpu_temp is None):
                cpu_temp = temp_c
            elif name == "coretemp" and label.startswith("Package"):
                cpu_temp = max(cpu_temp or 0.0, temp_c)
            elif name == "asus_wmi_sensors" and label == "CPU Temperature" and cpu_temp is None:
                cpu_temp = temp_c
            elif name == "nvme":
                nvme_temp = max(nvme_temp or 0.0, temp_c)
            elif name == "amdgpu" and label in ("edge", "junction"):
                gpu_temp = max(gpu_temp or 0.0, temp_c)
        # Fans
        for ff in sorted(d.glob("fan*_input")):
            raw = read_text(ff)
            if not raw:
                continue
            try:
                rpm = int(raw.strip())
            except ValueError:
                continue
            if rpm <= 0:
                continue
            prefix = ff.name[:-6]
            label = (read_text(d / f"{prefix}_label") or f"{name}:{prefix}").strip()
            fans.append((label, rpm))
    return cpu_temp, nvme_temp, gpu_temp, fans


def scan_proc_light() -> tuple[int, dict[int, int], dict[int, int]]:
    """Fast /proc scan: returns (d_state_count, {pid: utime+stime}, {pid: majflt})."""
    d_state = 0
    ticks: dict[int, int] = {}
    majflts: dict[int, int] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0, ticks, majflts
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        raw = read_text(f"/proc/{pid}/stat")
        if not raw:
            continue
        rparen = raw.rfind(")")
        if rparen < 0:
            continue
        fields = raw[rparen + 2 :].split()
        if len(fields) < 13:
            continue
        if fields[0] == "D":
            d_state += 1
        try:
            majflts[pid] = int(fields[9])
            ticks[pid] = int(fields[11]) + int(fields[12])
        except ValueError:
            pass
    return d_state, ticks, majflts


def short_cgroup_unit(pid: int) -> str:
    raw = read_text(f"/proc/{pid}/cgroup")
    if not raw:
        return ""
    for line in raw.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        path = parts[2].strip("/")
        if not path:
            continue
        segs = [s for s in path.split("/") if s]
        if not segs:
            continue
        leaf = segs[-1]
        for suffix in (".service", ".scope"):
            if leaf.endswith(suffix):
                leaf = leaf[: -len(suffix)]
        if leaf.startswith("dither-accounts-x-"):
            return "dither-accounts"
        if leaf.startswith("t3code-acp-"):
            return "t3code-acp"
        if len(leaf) > 24:
            leaf = leaf[:24]
        return leaf
    return ""


def collect_processes(
    prev_ticks: dict[int, int] | None,
    dt: float,
    prev_majflt: dict[int, int] | None = None,
) -> list[ProcInfo]:
    """Full /proc pass used only when rendering a report/alert."""
    procs: list[ProcInfo] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return procs

    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        stat_raw = read_text(f"/proc/{pid}/stat")
        if not stat_raw:
            continue
        lparen = stat_raw.find("(")
        rparen = stat_raw.rfind(")")
        if lparen < 0 or rparen < 0:
            continue
        comm = stat_raw[lparen + 1 : rparen]
        fields = stat_raw[rparen + 2 :].split()
        if len(fields) < 13:
            continue
        state = fields[0]
        try:
            cur_majflt = int(fields[9])
            cur_ticks = int(fields[11]) + int(fields[12])
        except ValueError:
            cur_majflt = 0
            cur_ticks = 0

        cpu_pct = 0.0
        if prev_ticks is not None and pid in prev_ticks and dt > 0:
            delta_ticks = max(0, cur_ticks - prev_ticks[pid])
            cpu_pct = 100.0 * (delta_ticks / CLK_TCK) / dt

        majflt_s = 0.0
        if prev_majflt is not None and pid in prev_majflt and dt > 0:
            majflt_s = max(0, cur_majflt - prev_majflt[pid]) / dt

        status_raw = read_text(f"/proc/{pid}/status") or ""
        rss_b = swap_b = 0
        for line in status_raw.splitlines():
            if line.startswith("VmRSS:"):
                toks = line.split()
                if len(toks) >= 2:
                    rss_b = int(toks[1]) * 1024
            elif line.startswith("VmSwap:"):
                toks = line.split()
                if len(toks) >= 2:
                    swap_b = int(toks[1]) * 1024

        try:
            cmd_bytes = Path(f"/proc/{pid}/cmdline").read_bytes()
            cmdline = " ".join(
                p.decode("utf-8", errors="replace") for p in cmd_bytes.split(b"\x00") if p
            )
        except OSError:
            cmdline = ""
        if not cmdline:
            cmdline = f"[{comm}]"
        # Trim Nix store hashes to keep lines readable on a phone screen.
        cmdline = _shorten_cmdline(cmdline)
        unit = short_cgroup_unit(pid)
        procs.append(
            ProcInfo(
                pid=pid,
                comm=comm,
                state=state,
                rss_b=rss_b,
                swap_b=swap_b,
                cpu_pct=cpu_pct,
                unit=unit,
                cmdline=cmdline,
                majflt_s=majflt_s,
            )
        )
    return procs


def _shorten_cmdline(cmd: str) -> str:
    parts = cmd.split()
    out: list[str] = []
    for p in parts[:6]:
        if p.startswith("/nix/store/") or p.startswith("/opt/elan/toolchains/"):
            p = p.rsplit("/", 1)[-1]
        out.append(p)
    joined = " ".join(out)
    if len(parts) > 6:
        joined += " ..."
    if len(joined) > 84:
        joined = joined[:81] + "..."
    return joined


def take_sample(prev: RawCounters | None) -> tuple[Sample, RawCounters]:
    now = time.monotonic()
    cpu = read_cpu_times()
    pswpin, pswpout, pgmajfault = read_vmstat()
    d_state, pid_ticks, pid_majflt = scan_proc_light()

    dt = (now - prev.ts) if prev else 0.0
    cpu_us = cpu_sy = cpu_wa = cpu_id = 0.0
    swap_in_mbs = swap_out_mbs = majfault_s = 0.0

    if prev and dt > 0:
        d_tot = max(1, cpu.total - prev.cpu.total)
        cpu_us = 100.0 * ((cpu.user - prev.cpu.user) + (cpu.nice - prev.cpu.nice)) / d_tot
        cpu_sy = (
            100.0
            * (
                (cpu.system - prev.cpu.system)
                + (cpu.irq - prev.cpu.irq)
                + (cpu.softirq - prev.cpu.softirq)
            )
            / d_tot
        )
        cpu_wa = 100.0 * (cpu.iowait - prev.cpu.iowait) / d_tot
        cpu_id = 100.0 * (cpu.idle - prev.cpu.idle) / d_tot
        swap_in_mbs = max(0, pswpin - prev.pswpin) * PAGE_SIZE / (1024 * 1024) / dt
        swap_out_mbs = max(0, pswpout - prev.pswpout) * PAGE_SIZE / (1024 * 1024) / dt
        majfault_s = max(0, pgmajfault - prev.pgmajfault) / dt

    load_raw = (read_text("/proc/loadavg") or "0 0 0 0/0").split()
    load1, load5, load15 = float(load_raw[0]), float(load_raw[1]), float(load_raw[2])
    rt = load_raw[3].split("/")
    runnable, total_tasks = int(rt[0]), int(rt[1])

    mem_total, mem_avail, swap_total, swap_used = read_meminfo()
    arc_size, arc_reclaim = read_zfs_arc()
    eff_avail = min(mem_total, mem_avail + arc_reclaim)
    zram_compr = read_zram_compr()
    swap_is_zram_only = read_swap_is_zram_only()

    psi_cpu = parse_psi("/proc/pressure/cpu")
    psi_mem = parse_psi("/proc/pressure/memory")
    psi_io = parse_psi("/proc/pressure/io")
    cpu_temp, nvme_temp, gpu_temp, fans = read_hwmon()

    sample = Sample(
        ts=now,
        load1=load1,
        load5=load5,
        load15=load15,
        runnable=runnable,
        total_tasks=total_tasks,
        d_state=d_state,
        cpu_us=cpu_us,
        cpu_sy=cpu_sy,
        cpu_wa=cpu_wa,
        cpu_id=cpu_id,
        mem_total_b=mem_total,
        mem_avail_b=mem_avail,
        arc_size_b=arc_size,
        arc_reclaimable_b=arc_reclaim,
        eff_avail_b=eff_avail,
        swap_total_b=swap_total,
        swap_used_b=swap_used,
        zram_compr_b=zram_compr,
        swap_in_mbs=swap_in_mbs,
        swap_out_mbs=swap_out_mbs,
        majfault_s=majfault_s,
        psi_cpu=psi_cpu,
        psi_mem=psi_mem,
        psi_io=psi_io,
        cpu_temp_c=cpu_temp,
        nvme_temp_c=nvme_temp,
        gpu_temp_c=gpu_temp,
        fans=fans,
        swap_is_zram_only=swap_is_zram_only,
    )
    counters = RawCounters(
        ts=now,
        cpu=cpu,
        pswpin=pswpin,
        pswpout=pswpout,
        pgmajfault=pgmajfault,
        pid_ticks=pid_ticks,
        pid_majflt=pid_majflt,
    )
    return sample, counters


def evaluate(sample: Sample, cfg: Config, nproc: int = NPROC) -> list[Finding]:
    """Return all triggered findings sorted by severity (high first) then cause priority."""
    findings: list[Finding] = []

    # 1. Memory / swap thrashing (ZFS ARC & zram aware)
    mem_sev: str | None = None
    mem_reasons: list[str] = []
    # On zram-only hosts (in-RAM compression, no disk swap), high swap-out or a single cgroup-capped
    # job churning its own swap quota can push 50-120 MB/s while the host still has plenty of RAM and
    # low memory PSI. Require host-level pressure before treating swap I/O as critical there.
    zram_swap_crit = sample.swap_is_zram_only and (
        (sample.eff_avail_pct < cfg.eff_avail_crit_pct and sample.swap_io_mbs >= cfg.swap_io_crit_mbs)
        or (sample.eff_avail_pct < cfg.eff_avail_warn_pct and sample.swap_in_mbs >= cfg.swap_io_crit_mbs)
        or (sample.psi_mem.some_60 >= 10.0 and sample.swap_in_mbs >= cfg.swap_io_crit_mbs)
    )
    disk_swap_crit = (not sample.swap_is_zram_only) and sample.swap_io_mbs >= cfg.swap_io_crit_mbs

    if sample.psi_mem.full_60 >= cfg.mem_full_crit:
        mem_sev = "high"
        mem_reasons.append(f"PSI full={sample.psi_mem.full_60:.1f}%")
    elif sample.psi_mem.some_60 >= cfg.mem_some_crit:
        mem_sev = "high"
        mem_reasons.append(f"PSI some={sample.psi_mem.some_60:.1f}%")
    elif zram_swap_crit or disk_swap_crit:
        mem_sev = "high"
        if sample.swap_is_zram_only:
            mem_reasons.append(
                f"zram swap in {sample.swap_in_mbs:.1f} MB/s (total {sample.swap_io_mbs:.1f} MB/s)"
            )
        else:
            mem_reasons.append(f"swap I/O {sample.swap_io_mbs:.1f} MB/s")
    elif sample.swap_used_pct >= cfg.swap_used_crit_pct and sample.eff_avail_pct < cfg.eff_avail_crit_pct:
        mem_sev = "high"
        mem_reasons.append(
            f"swap {sample.swap_used_pct:.0f}% full & eff avail {sample.eff_avail_pct:.0f}%"
        )
    else:
        if sample.psi_mem.some_60 >= cfg.mem_some_warn:
            mem_sev = "normal"
            mem_reasons.append(f"PSI some={sample.psi_mem.some_60:.1f}%")
        full_warn_thresh = (
            cfg.mem_full_warn if sample.eff_avail_pct < 25.0 else cfg.mem_full_warn_high_avail
        )
        if sample.psi_mem.full_60 >= full_warn_thresh:
            mem_sev = "normal"
            mem_reasons.append(f"PSI full={sample.psi_mem.full_60:.1f}%")
        swap_warn_hit = (
            (sample.swap_in_mbs >= cfg.swap_io_warn_mbs or sample.swap_io_mbs >= cfg.swap_io_crit_mbs)
            if sample.swap_is_zram_only
            else (sample.swap_io_mbs >= cfg.swap_io_warn_mbs)
        )
        if sample.eff_avail_pct < cfg.eff_avail_warn_pct and swap_warn_hit:
            mem_sev = "normal"
            mem_reasons.append(
                f"eff avail {sample.eff_avail_pct:.0f}% & swap I/O {sample.swap_io_mbs:.1f} MB/s"
            )
        if sample.swap_used_pct >= cfg.swap_used_warn_pct and sample.eff_avail_pct < 15.0:
            mem_sev = "normal"
            mem_reasons.append(f"swap {sample.swap_used_pct:.0f}% full")
    if mem_sev:
        if sample.swap_io_mbs >= 1.0 and not any("swap" in r for r in mem_reasons):
            mem_reasons.append(f"swap {sample.swap_io_mbs:.1f} MB/s")
        findings.append(Finding("memory", mem_sev, ", ".join(mem_reasons)))

    # 2. I/O stall
    io_sev: str | None = None
    io_reasons: list[str] = []
    io_psi_elevated = (
        sample.psi_io.some_60 >= cfg.d_state_io_some_min
        or sample.psi_io.full_60 >= cfg.d_state_io_full_min
    )
    if sample.psi_io.full_60 >= cfg.io_full_crit:
        io_sev = "high"
        io_reasons.append(f"PSI full={sample.psi_io.full_60:.1f}% some={sample.psi_io.some_60:.1f}%")
    if sample.d_state >= cfg.d_state_crit_uncond or (
        sample.d_state >= cfg.d_state_crit and io_psi_elevated
    ):
        io_sev = "high"
        io_reasons.append(f"{sample.d_state} procs in D-state")
    if io_sev is None:
        if sample.psi_io.some_60 >= cfg.io_some_warn and sample.psi_io.full_60 >= cfg.io_full_warn:
            io_sev = "normal"
            io_reasons.append(f"PSI full={sample.psi_io.full_60:.1f}% some={sample.psi_io.some_60:.1f}%")
        if sample.d_state >= cfg.d_state_warn and io_psi_elevated:
            io_sev = "normal"
            io_reasons.append(f"{sample.d_state} procs in D-state")
    if io_sev:
        findings.append(Finding("io", io_sev, ", ".join(io_reasons)))

    # 3. CPU saturation / runaway load
    cpu_sev: str | None = None
    if sample.psi_cpu.some_60 >= cfg.cpu_some_crit and sample.load5 >= cfg.load5_crit_mult * nproc:
        cpu_sev = "high"
    elif sample.psi_cpu.some_60 >= cfg.cpu_some_warn and sample.load5 >= cfg.load5_warn_mult * nproc:
        cpu_sev = "normal"
    if cpu_sev:
        findings.append(
            Finding(
                "cpu",
                cpu_sev,
                f"PSI some={sample.psi_cpu.some_60:.1f}%, load5={sample.load5:.1f} ({nproc} cores)",
            )
        )

    # 4. Thermal
    therm_sev: str | None = None
    therm_reasons: list[str] = []
    if sample.cpu_temp_c is not None:
        if sample.cpu_temp_c >= cfg.cpu_temp_crit:
            therm_sev = "high"
            therm_reasons.append(f"CPU {sample.cpu_temp_c:.1f}C")
        elif sample.cpu_temp_c >= cfg.cpu_temp_warn:
            therm_sev = therm_sev or "normal"
            therm_reasons.append(f"CPU {sample.cpu_temp_c:.1f}C")
    if sample.nvme_temp_c is not None:
        if sample.nvme_temp_c >= cfg.nvme_temp_crit:
            therm_sev = "high"
            therm_reasons.append(f"NVMe {sample.nvme_temp_c:.1f}C")
        elif sample.nvme_temp_c >= cfg.nvme_temp_warn:
            therm_sev = therm_sev or "normal"
            therm_reasons.append(f"NVMe {sample.nvme_temp_c:.1f}C")
    if therm_sev:
        findings.append(Finding("thermal", therm_sev, ", ".join(therm_reasons)))

    # 5. Journald log flood
    log_sev: str | None = None
    if sample.journal_mb_min >= cfg.journal_crit_mb_min:
        log_sev = "high"
    elif sample.journal_mb_min >= cfg.journal_warn_mb_min:
        log_sev = "normal"
    if log_sev:
        gib_day = sample.journal_mb_min * 1440.0 / 1024.0
        findings.append(
            Finding("logs", log_sev, f"journal growing {sample.journal_mb_min:.1f} MiB/min (~{gib_day:.0f} GiB/day)")
        )

    findings.sort(key=lambda f: (-SEVERITY_RANK[f.severity], CAUSE_PRIORITY.get(f.cause, 99)))
    return findings


def fmt_gib(b: int) -> str:
    return f"{b / (1024 ** 3):.1f} GiB"


def fmt_mib_or_gib(b: int) -> str:
    if b >= 1024 ** 3:
        return f"{b / (1024 ** 3):.1f}G"
    return f"{b / (1024 ** 2):.0f}M"


def group_processes(procs: list[ProcInfo]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for p in procs:
        g = groups.setdefault(
            p.comm,
            {"comm": p.comm, "count": 0, "rss": 0, "swap": 0, "cpu": 0.0, "d_state": 0, "majflt_s": 0.0},
        )
        g["count"] += 1
        g["rss"] += p.rss_b
        g["swap"] += p.swap_b
        g["cpu"] += p.cpu_pct
        g["majflt_s"] += p.majflt_s
        if p.state == "D":
            g["d_state"] += 1
    return list(groups.values())


def pick_culprit(
    findings: list[Finding],
    procs: list[ProcInfo],
    journal_spammers: list[tuple[str, int, float]] | None = None,
) -> tuple[str, str]:
    """Return (group_name, short_label) for the most relevant culprit."""
    primary = findings[0].cause if findings else "memory"
    if primary == "logs" and journal_spammers:
        name, _, pct = journal_spammers[0]
        return (name, f"{name} ({pct:.0f}% of recent lines)")
    if not procs:
        return ("unknown", "unknown")
    groups = group_processes(procs)
    if primary in ("cpu", "thermal"):
        groups.sort(key=lambda g: g["cpu"], reverse=True)
        top = groups[0]
        return (top["comm"], f"{top['comm']} ({top['cpu']:.0f}% CPU)")
    if primary == "io":
        d_groups = [g for g in groups if g["d_state"] > 0]
        if d_groups:
            d_groups.sort(key=lambda g: (g["d_state"], g["rss"] + g["swap"]), reverse=True)
            top = d_groups[0]
            return (top["comm"], f"{top['comm']} ({top['d_state']} D, {fmt_gib(top['rss'])})")
    if primary == "memory":
        faulting = [g for g in groups if g["majflt_s"] >= 20.0]
        if faulting:
            faulting.sort(key=lambda g: (g["majflt_s"], g["rss"] + g["swap"]), reverse=True)
            top = faulting[0]
            return (top["comm"], f"{top['comm']} ({top['majflt_s']:.0f} flt/s, {fmt_gib(top['rss'])})")
    groups.sort(key=lambda g: g["rss"] + g["swap"], reverse=True)
    top = groups[0]
    return (top["comm"], f"{top['comm']} ({fmt_gib(top['rss'])})")


def format_snapshot(
    sample: Sample,
    procs: list[ProcInfo],
    primary_cause: str = "memory",
    journal_spammers: list[tuple[str, int, float]] | None = None,
) -> str:
    lines: list[str] = []
    lines.append("Host snapshot:")
    lines.append(
        f"  Load: {sample.load1:.2f} / {sample.load5:.2f} / {sample.load15:.2f}"
        f" ({NPROC} cores, {sample.runnable} run, {sample.d_state} D-state)"
    )
    lines.append(
        f"  CPU:  {sample.cpu_us:.0f}% us, {sample.cpu_sy:.0f}% sy,"
        f" {sample.cpu_wa:.0f}% wa, {sample.cpu_id:.0f}% id"
    )
    arc_note = ""
    if sample.arc_size_b > 0:
        arc_note = (
            f" (+{fmt_gib(sample.arc_reclaimable_b)} reclaimable ARC,"
            f" eff {fmt_gib(sample.eff_avail_b)} = {sample.eff_avail_pct:.0f}%)"
        )
    lines.append(
        f"  RAM:  {fmt_gib(sample.mem_used_b)}/{fmt_gib(sample.mem_total_b)} used"
        f" | avail {fmt_gib(sample.mem_avail_b)}{arc_note}"
    )
    if sample.swap_total_b > 0:
        if sample.zram_compr_b is not None:
            kind = "zram-only" if sample.swap_is_zram_only else "zram"
            zram_note = f" ({kind} compr {fmt_gib(sample.zram_compr_b)})"
        else:
            zram_note = ""
        lines.append(
            f"  Swap: {fmt_gib(sample.swap_used_b)}/{fmt_gib(sample.swap_total_b)}{zram_note}"
            f" | in {sample.swap_in_mbs:.1f} MB/s, out {sample.swap_out_mbs:.1f} MB/s"
        )
    lines.append(
        f"  PSI:  mem {sample.psi_mem.some_10:.1f}/{sample.psi_mem.some_60:.1f}%"
        f" (full {sample.psi_mem.full_10:.1f}/{sample.psi_mem.full_60:.1f}%)"
        f" | io {sample.psi_io.some_10:.1f}/{sample.psi_io.some_60:.1f}%"
        f" (full {sample.psi_io.full_10:.1f}/{sample.psi_io.full_60:.1f}%)"
        f" | cpu {sample.psi_cpu.some_10:.1f}/{sample.psi_cpu.some_60:.1f}%"
    )
    temp_parts: list[str] = []
    if sample.cpu_temp_c is not None:
        cpu_fan = next((rpm for lbl, rpm in sample.fans if "cpu" in lbl.lower()), None)
        fan_s = f" ({cpu_fan} RPM)" if cpu_fan else ""
        temp_parts.append(f"CPU {sample.cpu_temp_c:.1f}C{fan_s}")
    if sample.nvme_temp_c is not None:
        temp_parts.append(f"NVMe {sample.nvme_temp_c:.1f}C")
    if sample.gpu_temp_c is not None:
        temp_parts.append(f"GPU {sample.gpu_temp_c:.1f}C")
    if temp_parts:
        lines.append("  Temp: " + " | ".join(temp_parts))
    if sample.journal_mb_min >= 1.0:
        gib_day = sample.journal_mb_min * 1440.0 / 1024.0
        lines.append(f"  Logs: journal growing {sample.journal_mb_min:.1f} MiB/min (~{gib_day:.1f} GiB/day)")

    if journal_spammers:
        lines.append("")
        lines.append("Top journal writers (recent sample):")
        for name, cnt, pct in journal_spammers[:5]:
            lines.append(f"  {name:<32} {cnt:>5} lines ({pct:>4.1f}%)")

    if not procs:
        return "\n".join(lines)

    groups = group_processes(procs)
    if primary_cause in ("cpu", "thermal"):
        groups.sort(key=lambda g: g["cpu"], reverse=True)
        group_hdr = "Top process groups (by CPU):"
        top_procs = sorted(procs, key=lambda p: p.cpu_pct, reverse=True)[:5]
    else:
        groups.sort(key=lambda g: g["rss"] + g["swap"], reverse=True)
        group_hdr = "Top process groups (by RAM+Swap):"
        top_procs = sorted(procs, key=lambda p: p.rss_b + p.swap_b, reverse=True)[:5]

    lines.append("")
    lines.append(group_hdr)
    for g in groups[:5]:
        d_s = f" | {g['d_state']} D" if g["d_state"] else ""
        flt_s = f" | {g['majflt_s']:.0f} flt/s" if g["majflt_s"] >= 5.0 else ""
        lines.append(
            f"  {g['comm']:<16} {g['count']:>3}x | {fmt_mib_or_gib(g['rss']):>6} RSS"
            f" | {fmt_mib_or_gib(g['swap']):>6} swp | {g['cpu']:>5.0f}% CPU{flt_s}{d_s}"
        )

    lines.append("")
    lines.append("Top individual processes:")
    for p in top_procs:
        unit_s = f"[{p.unit}] " if p.unit else ""
        flt_s = f" {p.majflt_s:.0f}flt/s" if p.majflt_s >= 5.0 else ""
        lines.append(
            f"  PID {p.pid:<7} {fmt_mib_or_gib(p.rss_b):>6} RSS {fmt_mib_or_gib(p.swap_b):>6} swp"
            f" {p.cpu_pct:>5.0f}% CPU{flt_s}  {unit_s}{p.cmdline}"
        )

    faulting_procs = [p for p in procs if p.majflt_s >= 20.0]
    if faulting_procs:
        faulting_procs.sort(key=lambda p: p.majflt_s, reverse=True)
        lines.append("")
        lines.append("Top major page-faulting processes:")
        for p in faulting_procs[:5]:
            unit_s = f"[{p.unit}] " if p.unit else ""
            lines.append(
                f"  PID {p.pid:<7} {p.majflt_s:>5.0f} flt/s {fmt_mib_or_gib(p.rss_b):>6} RSS"
                f" {fmt_mib_or_gib(p.swap_b):>6} swp  {unit_s}{p.cmdline}"
            )

    d_procs = [p for p in procs if p.state == "D"]
    if d_procs:
        d_procs.sort(key=lambda p: p.rss_b + p.swap_b, reverse=True)
        lines.append("")
        lines.append(f"D-state (I/O blocked, {len(d_procs)} total):")
        for p in d_procs[:5]:
            unit_s = f"[{p.unit}] " if p.unit else ""
            lines.append(
                f"  PID {p.pid:<7} {p.comm} ({fmt_mib_or_gib(p.rss_b)} RSS,"
                f" {fmt_mib_or_gib(p.swap_b)} swp) {unit_s}{p.cmdline}"
            )
    return "\n".join(lines)


def build_alert_message(
    findings: list[Finding],
    sample: Sample,
    procs: list[ProcInfo],
    sustained_s: int,
    escalated: bool = False,
    journal_spammers: list[tuple[str, int, float]] | None = None,
) -> tuple[str, str, str, str]:
    """Return (urgency, title, body, culprit_name)."""
    primary = findings[0]
    urgency = primary.severity
    culprit_name, culprit_label = pick_culprit(findings, procs, journal_spammers=journal_spammers)

    cause_titles = {
        "memory": "memory/swap pressure",
        "io": "I/O stall",
        "cpu": "CPU saturation",
        "thermal": "high temperature",
        "logs": "journal log flood",
    }
    cause_label = cause_titles.get(primary.cause, primary.cause)
    if primary.cause == "memory" and (
        sample.swap_in_mbs >= 10.0
        or (not sample.swap_is_zram_only and sample.swap_io_mbs >= 10.0)
    ):
        cause_label = "swap thrashing"

    esc_prefix = "ESCALATED: " if escalated else ""
    title = f"{HOST}: {esc_prefix}{cause_label} ({primary.summary}) — {culprit_label}"
    if len(title) > 195:
        title = title[:192] + "..."

    body_lines = [f"Triggered ({urgency}, sustained {sustained_s}s):"]
    for f in findings:
        body_lines.append(f"  - {f.cause} [{f.severity}]: {f.summary}")
    body_lines.append("")
    body_lines.append(
        format_snapshot(
            sample,
            procs,
            primary_cause=primary.cause,
            journal_spammers=journal_spammers,
        )
    )
    return urgency, title, "\n".join(body_lines), culprit_name


def build_stale_greetd_alert(stale: StaleGreetd) -> tuple[str, str, str]:
    """Return (urgency, title, body) for a one-shot stale-greetd glibc warning."""
    urgency = "normal"
    title = f"{HOST}: stale greetd ({stale.running_glibc} vs {stale.unit_glibc}) — PAM risk"
    if stale.greeter_only:
        action = "Only a greeter session is on seat0 — safe to fix now:\n  sudo systemctl restart greetd"
    else:
        action = (
            "An active graphical session is on seat0 (restarting greetd would end it) — "
            "restart greetd when idle or reboot to keep PAM working."
        )
    body = (
        f"greetd is still running an older glibc build than /etc/systemd/system/greetd.service "
        f"(NixOS does not restart display managers on switch). PAM dlopen calls can fail in a tight loop "
        f"and flood the journal.\n\n"
        f"  Running: {stale.running_bin} ({stale.running_glibc})\n"
        f"  Unit:    {stale.unit_bin} ({stale.unit_glibc})\n\n"
        f"{action}"
    )
    return urgency, title, body


def post_dither_alert(cfg: Config, title: str, body: str, urgency: str) -> bool:
    token = (read_text(cfg.token_file) or "").strip()
    if not token:
        print(f"load-watch: missing token at {cfg.token_file}", file=sys.stderr, flush=True)
        _notify_send_fallback(title, body, urgency)
        return False

    payload = json.dumps(
        {"kind": "alert", "title": title, "body": body, "urgency": urgency}
    ).encode("utf-8")

    urls = [cfg.url.rstrip("/") + "/api/approvals"]
    if cfg.fallback_url:
        fb = cfg.fallback_url.rstrip("/") + "/api/approvals"
        if fb not in urls:
            urls.append(fb)

    last_err = ""
    for url in urls:
        for attempt in range(2):
            req = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    if 200 <= resp.status < 300:
                        return True
                    last_err = f"HTTP {resp.status} from {url}"
            except (TimeoutError, socket.timeout) as exc:
                # A read timeout after connecting means the hub may have already accepted the POST
                # while flushing SQLite during an I/O stall; do not re-POST duplicates.
                print(
                    f"load-watch: timed out waiting for reply from {url} ({exc}); skipping retry to avoid duplicates",
                    file=sys.stderr,
                    flush=True,
                )
                return False
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                    print(
                        f"load-watch: timed out waiting for reply from {url} ({exc}); skipping retry to avoid duplicates",
                        file=sys.stderr,
                        flush=True,
                    )
                    return False
                last_err = f"{url}: {exc}"
            except OSError as exc:
                last_err = f"{url}: {exc}"
            time.sleep(1.5)

    print(f"load-watch: failed to post alert to dither-chat ({last_err})", file=sys.stderr, flush=True)
    _notify_send_fallback(title, body, urgency)
    return False


def _notify_send_fallback(title: str, body: str, urgency: str) -> None:
    ns_urg = "critical" if urgency == "high" else urgency
    try:
        subprocess.run(
            ["notify-send", "--app-name", "load-watch", "--urgency", ns_urg, title, body[:500]],
            check=False,
            timeout=5,
        )
    except OSError:
        pass


def load_state(path: Path) -> dict[str, Any]:
    raw = read_text(path)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        print(f"load-watch: could not save state: {exc}", file=sys.stderr, flush=True)


def should_send_alert(
    state: dict[str, Any],
    now_wall: float,
    severity: str,
    cause: str,
    culprit: str,
    cooldown: int,
) -> tuple[bool, bool]:
    """Return (should_send, is_escalation)."""
    last_ts = float(state.get("last_alert_ts") or 0.0)
    last_sev = str(state.get("last_severity") or "ok")
    last_cause = str(state.get("last_cause") or "")
    last_culprit = str(state.get("last_culprit") or "")

    if last_ts <= 0:
        return True, False
    age = now_wall - last_ts
    if SEVERITY_RANK.get(severity, 0) > SEVERITY_RANK.get(last_sev, 0):
        return True, True
    if cause != last_cause and age >= 120:
        return True, False
    if culprit != last_culprit and age >= 180:
        return True, False
    if age >= cooldown:
        return True, False
    return False, False


def _maybe_notify_stale_greetd(cfg: Config, state: dict[str, Any]) -> None:
    stale = check_stale_greetd()
    if stale is None:
        if state.pop("stale_greetd_key", None) is not None:
            save_state(cfg.state_file, state)
        return
    if state.get("stale_greetd_key") == stale.key:
        return
    urgency, title, body = build_stale_greetd_alert(stale)
    print(f"load-watch: alerting [{urgency}] {title}", file=sys.stderr, flush=True)
    if post_dither_alert(cfg, title, body, urgency):
        state["stale_greetd_key"] = stale.key
        save_state(cfg.state_file, state)


def run_daemon(cfg: Config) -> int:
    state = load_state(cfg.state_file)
    bad_streak = 0
    clear_streak = 0
    active_incident = bool(state.get("active_incident", False))
    journal_tracker = JournalRateTracker(window_s=cfg.journal_window_s)
    greetd_check_ticks = 0

    _, prev_counters = take_sample(None)
    journal_tracker.update(prev_counters.ts, scan_journal_inodes())
    print(
        f"load-watch: started on {HOST} (interval={cfg.interval}s, sustained={cfg.sustained},"
        f" cooldown={cfg.cooldown}s, url={cfg.url})",
        file=sys.stderr,
        flush=True,
    )
    _maybe_notify_stale_greetd(cfg, state)

    while True:
        time.sleep(cfg.interval)
        sample, cur_counters = take_sample(prev_counters)
        sample.journal_mb_min = journal_tracker.update(cur_counters.ts, scan_journal_inodes())
        dt = max(1.0, cur_counters.ts - prev_counters.ts)
        findings = evaluate(sample, cfg)

        greetd_check_ticks += 1
        if greetd_check_ticks >= max(1, 300 // max(1, cfg.interval)):
            greetd_check_ticks = 0
            _maybe_notify_stale_greetd(cfg, state)

        if findings:
            bad_streak += 1
            clear_streak = 0
            if bad_streak >= cfg.sustained:
                procs = collect_processes(prev_counters.pid_ticks, dt, prev_counters.pid_majflt)
                primary = findings[0]
                has_log_finding = any(f.cause == "logs" for f in findings)
                spammers = top_journal_spammers() if has_log_finding else None
                culprit_name, _ = pick_culprit(findings, procs, journal_spammers=spammers)
                now_wall = time.time()
                send, escalated = should_send_alert(
                    state, now_wall, primary.severity, primary.cause, culprit_name, cfg.cooldown
                )
                if send:
                    sustained_s = bad_streak * cfg.interval
                    urgency, title, body, culprit_name = build_alert_message(
                        findings,
                        sample,
                        procs,
                        sustained_s,
                        escalated=escalated,
                        journal_spammers=spammers,
                    )
                    print(f"load-watch: alerting [{urgency}] {title}", file=sys.stderr, flush=True)
                    post_dither_alert(cfg, title, body, urgency)
                    if not active_incident:
                        state["incident_start_ts"] = now_wall
                    active_incident = True
                    state.update(
                        {
                            "active_incident": True,
                            "last_alert_ts": now_wall,
                            "last_severity": urgency,
                            "last_cause": primary.cause,
                            "last_culprit": culprit_name,
                        }
                    )
                    save_state(cfg.state_file, state)
        else:
            bad_streak = 0
            if active_incident:
                clear_streak += 1
                if clear_streak >= cfg.recovery_samples:
                    now_wall = time.time()
                    dur_m = max(1, int((now_wall - float(state.get("incident_start_ts") or now_wall)) // 60))
                    if cfg.notify_recovery:
                        procs = collect_processes(prev_counters.pid_ticks, dt, prev_counters.pid_majflt)
                        title = f"{HOST}: load recovered (after ~{dur_m}m)"
                        body = (
                            f"Previous issue ({state.get('last_cause', 'load')},"
                            f" {state.get('last_culprit', 'unknown')}) cleared for"
                            f" {cfg.recovery_samples * cfg.interval}s.\n\n"
                            + format_snapshot(sample, procs)
                        )
                        print(f"load-watch: recovered: {title}", file=sys.stderr, flush=True)
                        post_dither_alert(cfg, title, body, "low")
                    active_incident = False
                    clear_streak = 0
                    stale_key = state.get("stale_greetd_key")
                    state = {"active_incident": False, "last_recovered_ts": now_wall}
                    if stale_key:
                        state["stale_greetd_key"] = stale_key
                    save_state(cfg.state_file, state)

        prev_counters = cur_counters


def cmd_status(cfg: Config, as_json: bool = False) -> int:
    _, c1 = take_sample(None)
    time.sleep(1.0)
    sample, c2 = take_sample(c1)
    dt = max(0.5, c2.ts - c1.ts)
    findings = evaluate(sample, cfg)
    procs = collect_processes(c1.pid_ticks, dt, c1.pid_majflt)
    stale_greetd = check_stale_greetd()
    if as_json:
        print(
            json.dumps(
                {
                    "host": HOST,
                    "findings": [dataclasses.asdict(f) for f in findings],
                    "stale_greetd": dataclasses.asdict(stale_greetd) if stale_greetd else None,
                    "load": [sample.load1, sample.load5, sample.load15],
                    "d_state": sample.d_state,
                    "mem_used_gib": round(sample.mem_used_b / 1024**3, 2),
                    "mem_total_gib": round(sample.mem_total_b / 1024**3, 2),
                    "eff_avail_pct": round(sample.eff_avail_pct, 1),
                    "arc_reclaimable_gib": round(sample.arc_reclaimable_b / 1024**3, 2),
                    "swap_used_pct": round(sample.swap_used_pct, 1),
                    "swap_io_mbs": round(sample.swap_io_mbs, 2),
                    "swap_is_zram_only": sample.swap_is_zram_only,
                    "psi_mem": dataclasses.asdict(sample.psi_mem),
                    "psi_io": dataclasses.asdict(sample.psi_io),
                    "psi_cpu": dataclasses.asdict(sample.psi_cpu),
                },
                indent=2,
            )
        )
        return 0
    if findings or stale_greetd:
        print("Status: ALERTING")
        for f in findings:
            print(f"  - {f.cause} [{f.severity}]: {f.summary}")
        if stale_greetd:
            note = "greeter-only on seat0, safe to restart" if stale_greetd.greeter_only else "active seat0 session"
            print(
                f"  - greetd [normal]: running {stale_greetd.running_glibc} vs unit {stale_greetd.unit_glibc} ({note})"
            )
    else:
        print("Status: OK (no thresholds crossed)")
    print()
    print(format_snapshot(sample, procs, primary_cause=findings[0].cause if findings else "memory"))
    return 0


def cmd_test_alert(cfg: Config, urgency: str) -> int:
    _, c1 = take_sample(None)
    time.sleep(1.0)
    sample, c2 = take_sample(c1)
    procs = collect_processes(c1.pid_ticks, max(0.5, c2.ts - c1.ts), c1.pid_majflt)
    title = f"{HOST}: load-watch test alert ({urgency})"
    body = "Manual test alert from load-watch.\n\n" + format_snapshot(sample, procs)
    ok = post_dither_alert(cfg, title, body, urgency)
    print("sent" if ok else "failed")
    return 0 if ok else 1


def run_self_test() -> int:
    cfg = Config(
        url="http://127.0.0.1:1",
        fallback_url=None,
        token_file=Path("/nonexistent"),
        state_file=Path("/nonexistent"),
    )

    def make_sample(**kw: Any) -> Sample:
        base = dict(
            ts=100.0,
            load1=2.0,
            load5=2.0,
            load15=2.0,
            runnable=2,
            total_tasks=400,
            d_state=0,
            cpu_us=10.0,
            cpu_sy=5.0,
            cpu_wa=1.0,
            cpu_id=84.0,
            mem_total_b=46 * 1024**3,
            mem_avail_b=4 * 1024**3,
            arc_size_b=15 * 1024**3,
            arc_reclaimable_b=13 * 1024**3,
            eff_avail_b=17 * 1024**3,
            swap_total_b=23 * 1024**3,
            swap_used_b=11 * 1024**3,
            zram_compr_b=3 * 1024**3,
            swap_in_mbs=0.0,
            swap_out_mbs=0.0,
            majfault_s=0.0,
            psi_cpu=PsiMetric(),
            psi_mem=PsiMetric(),
            psi_io=PsiMetric(),
            cpu_temp_c=55.0,
            nvme_temp_c=40.0,
            gpu_temp_c=43.0,
            fans=[("CPU Fan", 1800)],
            swap_is_zram_only=True,
        )
        base.update(kw)
        return Sample(**base)

    # 1. Idle host with large ZFS ARC and warm zram should NOT fire
    assert evaluate(make_sample(), cfg, nproc=16) == [], "ZFS ARC + idle zram must not false-alarm"

    # 2. Healthy parallel build (load 16, no PSI contention) should NOT fire
    assert evaluate(make_sample(load1=18.0, load5=16.0, psi_cpu=PsiMetric(some_60=12.0)), cfg, nproc=16) == []

    # 3. Warning tier: moderate memory PSI (when RAM is actually getting tighter)
    f_warn = evaluate(
        make_sample(
            eff_avail_b=9 * 1024**3,
            psi_mem=PsiMetric(some_60=18.0, full_60=6.0),
        ),
        cfg,
        nproc=16,
    )
    assert len(f_warn) == 1 and f_warn[0].cause == "memory" and f_warn[0].severity == "normal", f_warn

    # 3b. Single cgroup-capped job churning zram with plenty of host RAM and low PSI must NOT fire
    cgroup_zram = make_sample(
        mem_avail_b=8 * 1024**3,
        arc_reclaimable_b=6 * 1024**3,
        eff_avail_b=14 * 1024**3,
        swap_in_mbs=3.0,
        swap_out_mbs=90.7,
        psi_mem=PsiMetric(some_10=6.7, some_60=3.0, full_10=6.7, full_60=3.0),
        swap_is_zram_only=True,
    )
    assert evaluate(cgroup_zram, cfg, nproc=16) == [], "single cgroup zram churn must not false-alarm"

    # 3c. Proactive vm.swappiness=100 zram compression must NOT fire
    swappiness_zram = make_sample(
        mem_avail_b=14 * 1024**3,
        arc_reclaimable_b=12 * 1024**3,
        eff_avail_b=26 * 1024**3,
        swap_in_mbs=2.5,
        swap_out_mbs=40.6,
        psi_mem=PsiMetric(some_60=2.3, full_60=2.3),
        swap_is_zram_only=True,
    )
    assert evaluate(swappiness_zram, cfg, nproc=16) == [], "proactive zram swap-out must not false-alarm"

    # 3d. Disk-backed swap at 35 MB/s STILL fires high
    disk_swap = make_sample(
        swap_in_mbs=15.0,
        swap_out_mbs=20.0,
        swap_is_zram_only=False,
    )
    f_disk = evaluate(disk_swap, cfg, nproc=16)
    assert len(f_disk) == 1 and f_disk[0].cause == "memory" and f_disk[0].severity == "high", f_disk

    # 3e. Brief D-state cluster without elevated IO PSI must NOT fire; with IO PSI it DOES fire
    assert evaluate(
        make_sample(d_state=6, psi_io=PsiMetric(some_60=9.2, full_60=2.0)), cfg, nproc=16
    ) == [], "low-PSI D-state cluster must not false-alarm"
    f_io_d = evaluate(make_sample(d_state=9, psi_io=PsiMetric(some_60=21.0, full_60=16.6)), cfg, nproc=16)
    assert len(f_io_d) == 1 and f_io_d[0].cause == "io" and f_io_d[0].severity == "normal", f_io_d

    # 4. Critical tier: today's exact swap thrashing + IO stall
    today = make_sample(
        load1=53.06,
        load5=32.38,
        load15=23.76,
        runnable=16,
        d_state=22,
        mem_avail_b=3 * 1024**3,
        arc_reclaimable_b=1 * 1024**3,
        eff_avail_b=4 * 1024**3,
        swap_used_b=16 * 1024**3,
        swap_in_mbs=31.0,
        swap_out_mbs=12.9,
        psi_mem=PsiMetric(some_10=28.0, some_60=31.2, full_10=23.5, full_60=23.7),
        psi_io=PsiMetric(some_10=91.5, some_60=49.3, full_10=69.3, full_60=35.5),
    )
    f_crit = evaluate(today, cfg, nproc=16)
    assert f_crit[0].cause == "memory" and f_crit[0].severity == "high", f_crit
    assert any(f.cause == "io" and f.severity == "high" for f in f_crit), f_crit

    # 5. Message formatting includes culprit and ZFS ARC info
    fake_procs = [
        ProcInfo(3166289, "lean", "S", 14 * 1024**3, 0, 52.0, "user@1000", "lean /workspace/Ramsey/IsoData6.lean"),
        ProcInfo(218035, "bun", "D", 275 * 1024**2, 774 * 1024**2, 63.0, "dither-accounts", "bun main.ts"),
    ]
    urg, title, body, culprit = build_alert_message(f_crit, today, fake_procs, 60)
    assert urg == "high" and culprit == "lean" and "swap thrashing" in title and "IsoData6.lean" in body
    assert "D-state" in body and "reclaimable ARC" in body

    # 5b. Active page-faulting culprit beats idle high-RSS process group (e.g. chromium)
    fault_procs = [
        ProcInfo(1001, "chromium", "S", 12 * 1024**3, 6 * 1024**3, 5.0, "dither-accounts", "chromium", majflt_s=0.0),
        ProcInfo(2002, "node", "R", 6 * 1024**3, 1 * 1024**3, 100.0, "run-p2000", "node (vitest)", majflt_s=180.0),
    ]
    _, title_flt, body_flt, culprit_flt = build_alert_message(f_crit, today, fault_procs, 60)
    assert culprit_flt == "node" and "180 flt/s" in title_flt and "Top major page-faulting" in body_flt, title_flt

    # 6. Cooldown and escalation logic
    st = {"last_alert_ts": 1000.0, "last_severity": "normal", "last_cause": "memory", "last_culprit": "lean"}
    assert should_send_alert(st, 1060.0, "normal", "memory", "lean", 900) == (False, False)
    assert should_send_alert(st, 1060.0, "high", "memory", "lean", 900) == (True, True)
    assert should_send_alert(st, 1200.0, "normal", "memory", "chromium", 900) == (True, False)
    assert should_send_alert(st, 1950.0, "normal", "memory", "lean", 900) == (True, False)

    # 7. Journal flood tracking: single 8 MiB chunk & rotation rename don't spike; 30 MiB/min flood fires high
    jt = JournalRateTracker(window_s=300)
    assert jt.update(1000.0, {(1, 10): 80 * 1024**2}) == 0.0
    # Single 8 MiB preallocation in 20s -> 8 MiB / 5 min = 1.6 MiB/min (quiet)
    rate_chunk = jt.update(1020.0, {(1, 10): 88 * 1024**2})
    assert abs(rate_chunk - 1.6) < 0.01, rate_chunk
    assert evaluate(make_sample(journal_mb_min=rate_chunk), cfg, nproc=16) == []
    # Rotation rename keeps inode (1, 10) at 88M and opens a new inode (1, 11) at 8M -> +8M only
    rate_rot = jt.update(1040.0, {(1, 10): 88 * 1024**2, (1, 11): 8 * 1024**2})
    assert abs(rate_rot - 3.2) < 0.01, rate_rot
    # Sustained 30 MiB/min flood (like greetd PAM loop) -> high finding + greetd culprit
    f_log = evaluate(make_sample(journal_mb_min=30.0), cfg, nproc=16)
    assert len(f_log) == 1 and f_log[0].cause == "logs" and f_log[0].severity == "high", f_log
    urg_l, title_l, body_l, culp_l = build_alert_message(
        f_log,
        make_sample(journal_mb_min=30.0),
        fake_procs,
        60,
        journal_spammers=[("greetd.service", 3980, 99.5)],
    )
    assert urg_l == "high" and culp_l == "greetd.service" and "journal log flood" in title_l
    assert "greetd.service" in title_l and "Top journal writers" in body_l

    # 8. Stale greetd ExecStart & loginctl seat parsing
    unit_sample = "[Service]\nExecStart=-/nix/store/abc-greetd-0.10.3/bin/greetd --config /nix/store/cfg\n"
    assert _parse_unit_execstart(unit_sample) == "/nix/store/abc-greetd-0.10.3/bin/greetd"
    greeter_only_sessions = (
        "   1 1000 alice -     1417 manager -    no -\n"
        "2509 1000 alice -    40110 user    -    no -\n"
        "2511 1000 alice seat0 5342 greeter tty1 yes 1d ago\n"
    )
    assert _parse_seat_greeter_only(greeter_only_sessions) is True
    active_gui_sessions = greeter_only_sessions + "2512 1000 alice seat0 5400 user tty1 no -\n"
    assert _parse_seat_greeter_only(active_gui_sessions) is False
    stale = StaleGreetd(
        running_bin="/nix/store/old-greetd/bin/greetd",
        unit_bin="/nix/store/new-greetd/bin/greetd",
        running_glibc="glibc-2.42-84",
        unit_glibc="glibc-2.44-57",
        greeter_only=True,
    )
    urg_g, title_g, body_g = build_stale_greetd_alert(stale)
    assert urg_g == "normal" and "glibc-2.42-84 vs glibc-2.44-57" in title_g and "sudo systemctl restart greetd" in body_g

    print("load-watch self-test: all assertions passed")
    return 0


def build_config(args: argparse.Namespace) -> Config:
    state_dir = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / "load-watch"
    fallback_raw = (
        args.fallback_url
        if args.fallback_url is not None
        else os.environ.get("LOAD_WATCH_FALLBACK_URL", "http://127.0.0.1:8460")
    )
    return Config(
        url=args.url or os.environ.get("DITHER_ASK_URL") or "https://chat.tn.zyancraft.net",
        fallback_url=fallback_raw or None,
        token_file=Path(
            args.token_file
            or os.environ.get("DITHER_ASK_TOKEN_FILE")
            or str(Path.home() / ".config" / "dither-ask" / "token")
        ).expanduser(),
        state_file=state_dir / "state.json",
        interval=args.interval,
        sustained=args.sustained,
        cooldown=args.cooldown,
        recovery_samples=args.recovery_samples,
        notify_recovery=not args.no_recovery,
    )


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="load-watch", description="Host load/pressure watchdog for dither-chat")
    p.add_argument("--url", help="dither-chat hub URL (default: $DITHER_ASK_URL)")
    p.add_argument("--fallback-url", help="local hub URL fallback (default: http://127.0.0.1:8460)")
    p.add_argument("--token-file", help="dither-ask token file (default: $DITHER_ASK_TOKEN_FILE)")
    p.add_argument("--interval", type=int, default=int(os.environ.get("LOAD_WATCH_INTERVAL", "20")))
    p.add_argument("--sustained", type=int, default=int(os.environ.get("LOAD_WATCH_SUSTAINED", "3")))
    p.add_argument("--cooldown", type=int, default=int(os.environ.get("LOAD_WATCH_COOLDOWN", "900")))
    p.add_argument(
        "--recovery-samples", type=int, default=int(os.environ.get("LOAD_WATCH_RECOVERY_SAMPLES", "9"))
    )
    p.add_argument("--no-recovery", action="store_true")

    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the watchdog daemon")
    sp_st = sub.add_parser("status", help="print current host snapshot and trigger evaluation")
    sp_st.add_argument("--json", action="store_true")
    sp_t = sub.add_parser("test-alert", help="send a manual test alert to dither-chat")
    sp_t.add_argument("--urgency", choices=["low", "normal", "high"], default="low")
    sub.add_parser("self-test", help="run built-in unit tests")

    args = p.parse_args(argv)
    if args.cmd == "self-test":
        return run_self_test()
    cfg = build_config(args)
    if args.cmd == "run":
        return run_daemon(cfg)
    if args.cmd == "status":
        return cmd_status(cfg, as_json=args.json)
    if args.cmd == "test-alert":
        return cmd_test_alert(cfg, urgency=args.urgency)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
