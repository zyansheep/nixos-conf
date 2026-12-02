#!/usr/bin/env python3
"""demo-reaper: automatic cleanup for transient demo hubs and idle lab extractors.

- Stops transient (`systemd-run`) user services matching `*-demo.service` once they are
  older than `DEMO_REAPER_MAX_AGE` (default 24h) and have had no established client
  connections for `DEMO_REAPER_IDLE_GRACE` (default 1h). Units with `DEMO_REAPER_KEEP=1`
  in their environment are left alone.
- Disables enabled extractors in `dither-lab-accounts.service` (never live `dither-accounts`)
  once no external/browser client has connected to the lab hub/accounts ports for
  `DEMO_REAPER_LAB_IDLE` (default 2h).

Subcommands:
  demo-reaper status [--json]   Show tracked transient demos, lab extractors, and idle timers
  demo-reaper run [--dry-run]   Evaluate once and reap eligible demos / idle lab extractors
  demo-reaper self-test         Run built-in unit tests
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

IN_PROCESS_KINDS = {"approver", "notices"}


@dataclass(frozen=True)
class Config:
    patterns: tuple[str, ...]
    max_age_s: int
    idle_grace_s: int
    lab_idle_s: int
    lab_accounts_port: int
    lab_hub_port: int
    lab_data_dir: Path
    state_file: Path


@dataclass(frozen=True)
class TransientUnit:
    name: str
    fragment_path: str
    age_s: float
    keep: bool
    cgroup_pids: frozenset[int]
    listen_ports: frozenset[int]


def load_config() -> Config:
    state_dir = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / "demo-reaper"
    pats = tuple(p.strip() for p in os.environ.get("DEMO_REAPER_PATTERNS", "*-demo.service").split(",") if p.strip())
    return Config(
        patterns=pats or ("*-demo.service",),
        max_age_s=int(os.environ.get("DEMO_REAPER_MAX_AGE", str(24 * 3600))),
        idle_grace_s=int(os.environ.get("DEMO_REAPER_IDLE_GRACE", str(3600))),
        lab_idle_s=int(os.environ.get("DEMO_REAPER_LAB_IDLE", str(2 * 3600))),
        lab_accounts_port=int(os.environ.get("DEMO_REAPER_LAB_ACCOUNTS_PORT", "8496")),
        lab_hub_port=int(os.environ.get("DEMO_REAPER_LAB_HUB_PORT", "8497")),
        lab_data_dir=Path(os.environ.get("DEMO_REAPER_LAB_DATA", str(Path.home() / ".local" / "share" / "dither-lab" / "accounts"))),
        state_file=state_dir / "state.json",
    )


def _run(cmd: list[str], timeout: int = 10) -> str:
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    if r.returncode != 0:
        return ""
    return r.stdout


def read_cgroup_pids(unit: str) -> frozenset[int]:
    cg = _run(["systemctl", "--user", "show", unit, "-p", "ControlGroup", "--value"]).strip()
    if not cg:
        return frozenset()
    p = Path("/sys/fs/cgroup") / cg.lstrip("/") / "cgroup.procs"
    try:
        return frozenset(int(x) for x in p.read_text().split() if x.isdigit())
    except OSError:
        return frozenset()


def parse_ss_listeners(ss_out: str) -> dict[int, set[int]]:
    """Map pid -> set of listening TCP ports from `ss -H -t -l -n -p`."""
    out: dict[int, set[int]] = {}
    for line in ss_out.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        local = parts[3]
        port_s = local.rsplit(":", 1)[-1]
        if not port_s.isdigit():
            continue
        port = int(port_s)
        for m in re.finditer(r"pid=(\d+)", line):
            out.setdefault(int(m.group(1)), set()).add(port)
    return out


def parse_ss_established(ss_out: str) -> list[tuple[str, int, str, int, set[int]]]:
    """Return list of (local_ip, local_port, peer_ip, peer_port, pids) from `ss -H -t -n -p state established`."""
    rows: list[tuple[str, int, str, int, set[int]]] = []
    for line in ss_out.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        local, peer = parts[2], parts[3]
        if ":" not in local or ":" not in peer:
            continue
        lip, lps = local.rsplit(":", 1)
        pip, pps = peer.rsplit(":", 1)
        if not (lps.isdigit() and pps.isdigit()):
            continue
        pids = {int(m.group(1)) for m in re.finditer(r"pid=(\d+)", line)}
        rows.append((lip.strip("[]"), int(lps), pip.strip("[]"), int(pps), pids))
    return rows


def is_loopback(ip: str) -> bool:
    return ip == "127.0.0.1" or ip == "::1" or ip.startswith("127.")


def list_transient_demos(cfg: Config) -> list[TransientUnit]:
    out = _run(["systemctl", "--user", "list-units", "--type=service", "--state=running", "--no-legend", "--plain"])
    if not out:
        return []
    ss_listen = parse_ss_listeners(_run(["ss", "-H", "-t", "-l", "-n", "-p"]))
    now_mono_us = int(time.monotonic() * 1_000_000)
    units: list[TransientUnit] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        name = line.split()[0]
        if not any(fnmatch.fnmatch(name, pat) for pat in cfg.patterns):
            continue
        props_raw = _run([
            "systemctl", "--user", "show", name,
            "-p", "FragmentPath",
            "-p", "ActiveEnterTimestampMonotonic",
            "-p", "Environment",
        ])
        props: dict[str, str] = {}
        for pl in props_raw.splitlines():
            if "=" in pl:
                k, v = pl.split("=", 1)
                props[k] = v
        frag = props.get("FragmentPath", "")
        is_transient = frag.startswith("/run/user/") and "/systemd/transient/" in frag
        is_user_local = frag.startswith(str(Path.home() / ".config" / "systemd" / "user") + "/")
        if not (is_transient or is_user_local):
            continue
        enter_us = int(props.get("ActiveEnterTimestampMonotonic") or 0)
        age_s = max(0.0, (now_mono_us - enter_us) / 1_000_000.0) if enter_us > 0 else 0.0
        env = props.get("Environment", "")
        keep = "DEMO_REAPER_KEEP=1" in env.split()
        pids = read_cgroup_pids(name)
        ports: set[int] = set()
        for pid in pids:
            ports.update(ss_listen.get(pid, ()))
        units.append(TransientUnit(
            name=name,
            fragment_path=frag,
            age_s=age_s,
            keep=keep,
            cgroup_pids=pids,
            listen_ports=frozenset(ports),
        ))
    return units


def unit_has_active_client(unit: TransientUnit, established: list[tuple[str, int, str, int, set[int]]]) -> bool:
    if not unit.listen_ports:
        return False
    for _lip, lport, pip, _pport, pids in established:
        if lport in unit.listen_ports:
            # A non-loopback peer (e.g. tailnet browser) is always an active client.
            if not is_loopback(pip):
                return True
            # On loopback, ignore purely self-owned internal sockets where all pids are inside the unit.
            if pids and pids.issubset(unit.cgroup_pids):
                continue
            return True
    return False


def lab_has_external_client(
    cfg: Config,
    established: list[tuple[str, int, str, int, set[int]]],
    internal_pids: frozenset[int],
) -> bool:
    """True when an external/browser client is connected to lab hub or lab accounts."""
    lab_ports = {cfg.lab_hub_port, cfg.lab_accounts_port}
    for _lip, lport, pip, _pport, pids in established:
        if lport not in lab_ports:
            continue
        if not is_loopback(pip):
            return True
        # Loopback connection: ignore known lab hub <-> lab manager <-> lab extractor sockets
        if pids and not pids.issubset(internal_pids):
            return True
    return False


def unit_age_seconds(unit: str) -> float | None:
    raw = _run(["systemctl", "--user", "show", unit, "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic"])
    props: dict[str, str] = {}
    for line in raw.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k] = v
    if props.get("ActiveState") != "active":
        return None
    enter_us = int(props.get("ActiveEnterTimestampMonotonic") or 0)
    if enter_us <= 0:
        return 0.0
    return max(0.0, (time.monotonic() * 1_000_000 - enter_us) / 1_000_000.0)


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"last_active": {}}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def decide_demo_action(
    age_s: float,
    keep: bool,
    active_now: bool,
    last_active_ts: float | None,
    now_ts: float,
    max_age_s: int,
    idle_grace_s: int,
) -> tuple[str, str]:
    """Return (action, reason) where action is 'keep' or 'stop'."""
    if keep:
        return "keep", "marked DEMO_REAPER_KEEP=1"
    if active_now:
        return "keep", "active client connected"
    if age_s < max_age_s:
        rem = int(max_age_s - age_s)
        return "keep", f"younger than max age ({rem // 3600}h {(rem % 3600) // 60}m left)"
    idle_s = (now_ts - last_active_ts) if last_active_ts is not None else age_s
    if idle_s < idle_grace_s:
        rem = int(idle_grace_s - idle_s)
        return "keep", f"recent client activity ({rem // 60}m grace left)"
    return "stop", f"age {age_s / 3600:.1f}h >= {max_age_s / 3600:.1f}h and idle {idle_s / 3600:.1f}h"


def lab_api(port: int, token: str, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"x-dither-accounts-cli": token}
    if data is not None:
        headers["content-type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def read_lab_internal_pids() -> frozenset[int]:
    pids: set[int] = set()
    pids.update(read_cgroup_pids("dither-lab-accounts.service"))
    pids.update(read_cgroup_pids("dither-lab-hub.service"))
    # Include extractor scope PIDs so manager <-> extractor loopback sockets don't look like browser clients
    app_slice = Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice")
    if app_slice.is_dir():
        for d in app_slice.glob("dither-accounts-x-*.scope"):
            try:
                pids.update(int(x) for x in (d / "cgroup.procs").read_text().split() if x.isdigit())
            except OSError:
                pass
    return frozenset(pids)


def evaluate_and_act(cfg: Config, dry_run: bool, act: bool) -> dict[str, Any]:
    now_ts = time.time()
    state = load_state(cfg.state_file)
    last_active: dict[str, float] = dict(state.get("last_active") or {})

    established = parse_ss_established(_run(["ss", "-H", "-t", "-n", "-p", "state", "established"]))
    demos = list_transient_demos(cfg)
    active_keys: set[str] = set()
    demo_reports: list[dict[str, Any]] = []

    for u in demos:
        active_keys.add(u.name)
        active_now = unit_has_active_client(u, established)
        if active_now:
            last_active[u.name] = now_ts
        action, reason = decide_demo_action(
            age_s=u.age_s,
            keep=u.keep,
            active_now=active_now,
            last_active_ts=last_active.get(u.name),
            now_ts=now_ts,
            max_age_s=cfg.max_age_s,
            idle_grace_s=cfg.idle_grace_s,
        )
        stopped = False
        if act and action == "stop" and not dry_run:
            r = subprocess.run(["systemctl", "--user", "stop", u.name], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            stopped = r.returncode == 0
            print(f"demo-reaper: stopped {u.name} ({reason})", file=sys.stderr, flush=True)
        elif act and action == "stop" and dry_run:
            print(f"demo-reaper: [dry-run] would stop {u.name} ({reason})", file=sys.stderr, flush=True)
        demo_reports.append({
            "unit": u.name,
            "age_hours": round(u.age_s / 3600, 2),
            "ports": sorted(u.listen_ports),
            "active_now": active_now,
            "action": action,
            "reason": reason,
            "stopped": stopped,
        })

    # Lab extractors cleanup (only dither-lab-accounts, never live dither-accounts)
    lab_report: dict[str, Any] = {"running": False}
    lab_age = unit_age_seconds("dither-lab-accounts.service")
    tok_path = cfg.lab_data_dir / "cli.token"
    if lab_age is not None and tok_path.is_file():
        active_keys.add("dither-lab")
        internal_pids = read_lab_internal_pids()
        ext_active = lab_has_external_client(cfg, established, internal_pids)
        if ext_active or "dither-lab" not in last_active:
            # First time seeing a running lab manager: start its idle clock from when the unit started
            if ext_active:
                last_active["dither-lab"] = now_ts
            else:
                last_active["dither-lab"] = now_ts - min(lab_age, cfg.lab_idle_s)
        idle_s = now_ts - last_active["dither-lab"]
        enabled_kinds: list[str] = []
        disabled_kinds: list[str] = []
        try:
            tok = tok_path.read_text().strip()
            st = lab_api(cfg.lab_accounts_port, tok, "GET", "/api/state")
            enabled_accs = [
                a for a in (st.get("accounts") or [])
                if a.get("enabled") and a.get("kind") not in IN_PROCESS_KINDS
            ]
            enabled_kinds = [str(a.get("kind")) for a in enabled_accs]
            should_disable = (not ext_active) and (idle_s >= cfg.lab_idle_s) and bool(enabled_accs)
            if act and should_disable:
                for a in enabled_accs:
                    if dry_run:
                        print(f"demo-reaper: [dry-run] would disable lab extractor kind={a.get('kind')}", file=sys.stderr, flush=True)
                    else:
                        lab_api(cfg.lab_accounts_port, tok, "PATCH", f"/api/accounts/{a['id']}", {"enabled": False})
                        disabled_kinds.append(str(a.get("kind")))
                if disabled_kinds:
                    print(f"demo-reaper: disabled {len(disabled_kinds)} idle lab extractors ({', '.join(disabled_kinds)})", file=sys.stderr, flush=True)
            lab_report = {
                "running": True,
                "age_hours": round(lab_age / 3600, 2),
                "idle_minutes": round(idle_s / 60, 1),
                "external_client": ext_active,
                "enabled_extractors": enabled_kinds,
                "disabled_extractors": disabled_kinds,
            }
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            lab_report = {"running": True, "error": str(exc)}

    # Prune dead unit keys and persist
    if act and not dry_run:
        cleaned = {k: v for k, v in last_active.items() if k in active_keys}
        save_state(cfg.state_file, {"last_active": cleaned})

    return {"demos": demo_reports, "lab": lab_report}


def self_test() -> None:
    # 1. Young demo kept
    act, _ = decide_demo_action(3600, False, False, None, 10000, 86400, 3600)
    assert act == "keep", f"expected keep for young demo, got {act}"
    # 2. Old demo with active client kept
    act, _ = decide_demo_action(90000, False, True, 10000, 10000, 86400, 3600)
    assert act == "keep", f"expected keep for active demo, got {act}"
    # 3. Old demo with recent client within grace kept
    act, _ = decide_demo_action(90000, False, False, 9000, 10000, 86400, 3600)
    assert act == "keep", f"expected keep during idle grace, got {act}"
    # 4. Old demo with DEMO_REAPER_KEEP=1 kept
    act, _ = decide_demo_action(200000, True, False, 0, 200000, 86400, 3600)
    assert act == "keep", f"expected keep for opted-out demo, got {act}"
    # 5. Old idle demo stopped
    act, _ = decide_demo_action(90000, False, False, 1000, 10000, 86400, 3600)
    assert act == "stop", f"expected stop for old idle demo, got {act}"
    # 6. ss parsing
    sample_listen = 'LISTEN 0 512 0.0.0.0:8542 0.0.0.0:* users:(("bun",pid=1234,fd=21))\n'
    assert parse_ss_listeners(sample_listen) == {1234: {8542}}
    sample_est = (
        '0 0 127.0.0.1:8496 127.0.0.1:34100 users:(("bun",pid=100,fd=12))\n'
        '0 0 100.64.0.4:8542 100.64.0.5:51234 users:(("bun",pid=1234,fd=25))\n'
    )
    est = parse_ss_established(sample_est)
    assert len(est) == 2
    u = TransientUnit("foo-demo.service", "/run/user/1000/systemd/transient/foo-demo.service", 90000, False, frozenset({1234}), frozenset({8542}))
    assert unit_has_active_client(u, est) is True
    cfg = load_config()
    assert lab_has_external_client(cfg, est, frozenset({100})) is False
    est_ext = est + [("100.64.0.4", 8497, "100.64.0.5", 55555, {200})]
    assert lab_has_external_client(cfg, est_ext, frozenset({100, 200})) is True
    print("demo-reaper self-test: all assertions passed")


def main() -> int:
    p = argparse.ArgumentParser(prog="demo-reaper", description="Reap old transient demo hubs and idle lab extractors")
    sub = p.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status", help="Show tracked transient demos and lab status")
    st.add_argument("--json", action="store_true")
    rn = sub.add_parser("run", help="Run one cleanup pass")
    rn.add_argument("--dry-run", action="store_true")
    sub.add_parser("self-test", help="Run built-in unit tests")
    args = p.parse_args()

    if args.cmd == "self-test":
        self_test()
        return 0

    cfg = load_config()
    if args.cmd == "status":
        res = evaluate_and_act(cfg, dry_run=True, act=False)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Transient demos ({len(res['demos'])}):")
            for d in res["demos"]:
                print(f"  {d['unit']:<38} age={d['age_hours']:5.1f}h ports={d['ports']} -> {d['action']} ({d['reason']})")
            lab = res["lab"]
            if lab.get("running"):
                print(f"dither-lab: age={lab.get('age_hours')}h idle={lab.get('idle_minutes')}m enabled={lab.get('enabled_extractors')}")
            else:
                print("dither-lab: not running")
        return 0

    if args.cmd == "run":
        evaluate_and_act(cfg, dry_run=args.dry_run, act=True)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
