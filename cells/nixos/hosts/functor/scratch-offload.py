#!/usr/bin/env python3
"""scratch-offload: move safe, idle cache/build directories from $HOME onto /media/scratch.

Why: zpool/safe/home is snapshotted daily by sanoid (12 daily, 1 weekly, 4 yearly) and backed up
off-site. Build caches and package stores under $HOME churn gigabytes per day and linger in
snapshots long after deletion. /media/scratch (zpool/local/scratch) has no snapshots.

Safety rules:
- Refuses to move anything unless SCRATCH_DIR is on a different filesystem (st_dev != $HOME).
- Keeps at least --min-free-gib (default 10 GiB) free on SCRATCH_DIR.
- Only moves real directories (never existing symlinks) that are >= --min-size-mib (default 10 MiB),
  idle (newest file mtime >= --min-idle-minutes, default 15 min), and not open by any user process.
- Never auto-symlinks `node_modules` or `.venv`/`venv` (realpath resolution breaks workspace links
  and Python virtualenvs) or live service data dirs; `report` lists those separately for review.
- Writes `.scratch-offload-meta.json` beside each offloaded tree so `gc` can reclaim orphaned
  targets after the source project or worktree is deleted (after a 24h grace window).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

CACHEDIR_SIG = b"Signature: 8a477f597d28d172789f06886806bc55"
META_NAME = ".scratch-offload-meta.json"

# Project roots scanned for build/cache subdirectories.
DEFAULT_PROJECT_ROOTS = ("Projects", "Repos", "Sessions", "Code")

# Known home-relative pure-cache subdirectories (never credentials or user config).
HOME_CACHE_DIRS = (
    ".cargo/registry",
    ".cargo/git",
    ".npm",
    ".bun/install/cache",
    ".gradle/caches",
    ".gradle/wrapper",
    ".gradle/daemon",
    "go/pkg/mod",
    ".m2/repository",
    ".pytensor",
    ".local/share/uv",
    ".local/share/pnpm",
)

# Project-local cache directory names that are safe to symlink when validated by a sibling marker.
PROJECT_CACHE_RULES: dict[str, tuple[str, ...]] = {
    "target": ("Cargo.toml",),
    ".gradle": ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"),
    ".mypy_cache": ("pyproject.toml", "setup.py", "setup.cfg", "mypy.ini"),
    ".ruff_cache": ("pyproject.toml", "ruff.toml", ".ruff.toml"),
    ".pytest_cache": ("pyproject.toml", "pytest.ini", "setup.cfg", "setup.py"),
    ".turbo": ("package.json", "turbo.json"),
    ".parcel-cache": ("package.json",),
    ".vite": ("package.json", "vite.config.ts", "vite.config.js"),
    ".svelte-kit": ("package.json", "svelte.config.js"),
    ".nuxt": ("package.json", "nuxt.config.ts", "nuxt.config.js"),
}

# Directories reported as space hogs but NEVER auto-symlinked.
UNSAFE_PROJECT_DIRS = ("node_modules", ".venv", "venv")
LIVE_SERVICE_CACHES = (
    ".local/share/dither-chat/media-cache",
    ".local/share/jev",
    ".local/share/containers",
    ".local/share/dither-lab",
    ".local/share/dither-deploy",
    ".local/share/Steam",
    ".local/share/flatpak",
    ".local/share/baloo",
    ".elan/toolchains",
)


@dataclass
class Candidate:
    path: Path
    reason: str
    size_bytes: int
    newest_mtime: float


def human_bytes(n: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    val = float(n)
    for u in units:
        if val < 1024 or u == units[-1]:
            return f"{val:.1f} {u}" if u != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{n} B"


def has_cachedir_tag(d: Path) -> bool:
    tag = d / "CACHEDIR.TAG"
    try:
        if not tag.is_file() or tag.is_symlink():
            return False
        with tag.open("rb") as f:
            return f.read(len(CACHEDIR_SIG)) == CACHEDIR_SIG
    except OSError:
        return False


def dir_stats(root: Path, root_dev: int) -> tuple[int, float]:
    """Return (total_bytes, newest_mtime) within a directory without crossing mountpoints."""
    total = 0
    try:
        newest = root.lstat().st_mtime
    except OSError:
        return 0, 0.0
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_mtime > newest:
                        newest = st.st_mtime
                    if entry.is_dir(follow_symlinks=False):
                        if st.st_dev == root_dev:
                            stack.append(Path(entry.path))
                    else:
                        total += st.st_size
        except OSError:
            continue
    return total, newest


def open_paths_by_uid(uid: int) -> set[str]:
    """Collect real paths currently held open by processes owned by uid (via /proc)."""
    opened: set[str] = set()
    proc = Path("/proc")
    if not proc.is_dir():
        return opened
    try:
        entries = list(os.scandir(proc))
    except OSError:
        return opened
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            fd_dir = os.path.join(entry.path, "fd")
            for fd in os.scandir(fd_dir):
                try:
                    target = os.readlink(fd.path)
                    if target.startswith("/"):
                        opened.add(target)
                except OSError:
                    continue
            try:
                cwd = os.readlink(os.path.join(entry.path, "cwd"))
                if cwd.startswith("/"):
                    opened.add(cwd)
            except OSError:
                pass
        except OSError:
            continue
    return opened


def is_in_use(path: Path, opened: set[str]) -> bool:
    prefix = str(path.resolve())
    prefix_slash = prefix + os.sep
    for p in opened:
        if p == prefix or p.startswith(prefix_slash):
            return True
    return False


def offload_dest(offload_root: Path, home: Path, src: Path) -> Path:
    rel = str(src.relative_to(home))
    h = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]
    slug = "".join(c if c.isalnum() or c in "._-" else "_" for c in rel).strip("_")[:60]
    return offload_root / f"{slug}__{h}"


def discover_candidates(
    home: Path,
    project_roots: tuple[str, ...],
    max_depth: int,
    min_size_bytes: int,
    min_idle_seconds: float,
    now: float,
    home_dev: int,
    ignore_idle: bool = False,
) -> tuple[list[Candidate], list[tuple[Path, str]]]:
    """Return (eligible_candidates, skipped_reasons)."""
    found: dict[Path, str] = {}
    skipped: list[tuple[Path, str]] = []

    # 1. Known home-level pure-cache dirs.
    for rel in HOME_CACHE_DIRS:
        p = home / rel
        if p.exists() and not p.is_symlink() and p.is_dir():
            try:
                if p.lstat().st_dev == home_dev:
                    found[p] = "home-cache"
            except OSError:
                pass

    # 2. Project-local cache/build dirs and CACHEDIR.TAG dirs.
    for root_name in project_roots:
        root = home / root_name
        if not root.is_dir() or root.is_symlink():
            continue
        stack: list[tuple[Path, int]] = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            if depth > max_depth:
                continue
            try:
                entries = list(os.scandir(cur))
            except OSError:
                continue
            entry_names = {e.name for e in entries}
            for e in entries:
                if not e.is_dir(follow_symlinks=False):
                    continue
                p = Path(e.path)
                try:
                    if p.lstat().st_dev != home_dev:
                        continue
                except OSError:
                    continue
                if e.name in (".git", "node_modules", ".venv", "venv"):
                    continue
                if has_cachedir_tag(p):
                    found[p] = "CACHEDIR.TAG"
                    continue
                markers = PROJECT_CACHE_RULES.get(e.name)
                if markers and any(m in entry_names for m in markers):
                    found[p] = f"project:{e.name}"
                    continue
                if e.name == ".next" and "package.json" in entry_names:
                    next_cache = p / "cache"
                    if next_cache.is_dir() and not next_cache.is_symlink():
                        found[next_cache] = "project:.next/cache"
                    continue
                if depth < max_depth:
                    stack.append((p, depth + 1))

    eligible: list[Candidate] = []
    for p, reason in sorted(found.items()):
        size, newest = dir_stats(p, home_dev)
        if size < min_size_bytes:
            skipped.append((p, f"small ({human_bytes(size)})"))
            continue
        age = now - newest
        if not ignore_idle and age < min_idle_seconds:
            skipped.append((p, f"active ({int(age)}s ago)"))
            continue
        eligible.append(Candidate(path=p, reason=reason, size_bytes=size, newest_mtime=newest))

    eligible.sort(key=lambda c: c.size_bytes, reverse=True)
    return eligible, skipped


def move_to_scratch(
    cand: Candidate,
    home: Path,
    offload_root: Path,
    min_free_bytes: int,
    dry_run: bool,
) -> tuple[bool, str]:
    dest = offload_dest(offload_root, home, cand.path)
    meta_file = offload_root / f"{dest.name}{META_NAME}"
    if dry_run:
        return True, f"would move {cand.path} ({human_bytes(cand.size_bytes)}, {cand.reason}) -> {dest}"

    offload_root.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(offload_root)
    if usage.free - cand.size_bytes < min_free_bytes:
        return False, f"skip {cand.path}: insufficient free space on scratch ({human_bytes(usage.free)} free)"

    if dest.exists():
        return False, f"skip {cand.path}: destination already exists ({dest})"

    staging = offload_root / f".staging-{dest.name}-{os.getpid()}"
    backup = cand.path.with_name(f".{cand.path.name}.scratch-old-{os.getpid()}")
    if staging.exists():
        shutil.rmtree(staging)

    try:
        shutil.copytree(cand.path, staging, symlinks=True, ignore_dangling_symlinks=True)
        os.rename(staging, dest)
        meta = {
            "source": str(cand.path),
            "reason": cand.reason,
            "moved_at": time.time(),
            "size_bytes": cand.size_bytes,
        }
        meta_file.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

        os.rename(cand.path, backup)
        try:
            os.symlink(dest, cand.path)
        except OSError:
            os.rename(backup, cand.path)
            raise
        shutil.rmtree(backup)
        return True, f"moved {cand.path} ({human_bytes(cand.size_bytes)}, {cand.reason}) -> {dest}"
    except Exception as exc:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        return False, f"failed {cand.path}: {exc}"


def gc_orphans(offload_root: Path, grace_seconds: float, now: float, dry_run: bool) -> list[str]:
    actions: list[str] = []
    if not offload_root.is_dir():
        return actions
    for meta_file in sorted(offload_root.glob(f"*{META_NAME}")):
        target_name = meta_file.name[: -len(META_NAME)]
        target = offload_root / target_name
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            src = Path(meta["source"])
        except Exception:
            continue
        still_linked = False
        try:
            if src.is_symlink() and os.path.realpath(src) == os.path.realpath(target):
                still_linked = True
        except OSError:
            still_linked = False
        if still_linked:
            meta.pop("orphaned_at", None)
            if not dry_run:
                meta_file.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            continue

        orphaned_at = meta.get("orphaned_at")
        if orphaned_at is None:
            if not dry_run:
                meta["orphaned_at"] = now
                meta_file.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            actions.append(f"marked orphan: {target} (source {src} gone; grace {int(grace_seconds // 3600)}h)")
            continue

        if now - float(orphaned_at) < grace_seconds:
            remaining = int((grace_seconds - (now - float(orphaned_at))) // 3600)
            actions.append(f"waiting orphan: {target} (~{remaining}h left in grace window)")
            continue

        if dry_run:
            actions.append(f"would reclaim orphan: {target} (source {src})")
        else:
            if target.exists():
                shutil.rmtree(target)
            meta_file.unlink(missing_ok=True)
            actions.append(f"reclaimed orphan: {target} (source {src})")
    return actions


def cmd_report(home: Path, scratch_root: Path, project_roots: tuple[str, ...], max_depth: int) -> int:
    home_dev = home.lstat().st_dev
    print(f"Home:    {home}")
    print(f"Scratch: {scratch_root}")
    if scratch_root.exists():
        u = shutil.disk_usage(scratch_root)
        print(f"Scratch free: {human_bytes(u.free)} / {human_bytes(u.total)}")

    offload_root = scratch_root / "offload"
    if offload_root.is_dir():
        metas = list(offload_root.glob(f"*{META_NAME}"))
        off_size, _ = dir_stats(offload_root, offload_root.lstat().st_dev)
        print(f"Offloaded dirs: {len(metas)} ({human_bytes(off_size)} on scratch)")

    cands, _ = discover_candidates(
        home, project_roots, max_depth, min_size_bytes=10 * 1024 * 1024, min_idle_seconds=0, now=time.time(), home_dev=home_dev, ignore_idle=True
    )
    print(f"\nAuto-offloadable caches still on home ({len(cands)} dirs, {human_bytes(sum(c.size_bytes for c in cands))}):")
    for c in cands[:20]:
        print(f"  {human_bytes(c.size_bytes):>10}  [{c.reason}]  {c.path}")

    # Report non-symlinked heavy trees (node_modules, .venv, live service caches).
    manual: list[tuple[int, str, Path]] = []
    for rel in LIVE_SERVICE_CACHES:
        p = home / rel
        if p.exists() and not p.is_symlink() and p.is_dir() and p.lstat().st_dev == home_dev:
            sz, _ = dir_stats(p, home_dev)
            if sz >= 50 * 1024 * 1024:
                manual.append((sz, "live-service/manual", p))
    for root_name in project_roots:
        root = home / root_name
        if not root.is_dir() or root.is_symlink():
            continue
        stack = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            if depth > max_depth:
                continue
            try:
                entries = list(os.scandir(cur))
            except OSError:
                continue
            for e in entries:
                if not e.is_dir(follow_symlinks=False):
                    continue
                p = Path(e.path)
                if e.name == ".git":
                    continue
                if e.name in UNSAFE_PROJECT_DIRS:
                    sz, _ = dir_stats(p, home_dev)
                    if sz >= 50 * 1024 * 1024:
                        manual.append((sz, f"excluded-from-backup:{e.name}", p))
                    continue
                if depth < max_depth:
                    stack.append((p, depth + 1))

    manual.sort(key=lambda x: x[0], reverse=True)
    print(f"\nNot auto-symlinked (unsafe to symlink live; excluded from Hetzner backup): {human_bytes(sum(x[0] for x in manual))}")
    for sz, why, p in manual[:20]:
        print(f"  {human_bytes(sz):>10}  [{why}]  {p}")
    return 0


def run_self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="scratch-offload-test-") as td:
        root = Path(td)
        home = root / "home"
        scratch = root / "scratch"
        offload = scratch / "offload"
        (home / "Projects/demo/target").mkdir(parents=True)
        (home / "Projects/demo/Cargo.toml").write_text("[package]\nname='demo'\n")
        (home / "Projects/demo/target/CACHEDIR.TAG").write_bytes(CACHEDIR_SIG + b"\n")
        (home / "Projects/demo/target/blob.bin").write_bytes(b"x" * 2048)

        # node_modules must never be selected.
        (home / "Projects/web/node_modules/pkg").mkdir(parents=True)
        (home / "Projects/web/package.json").write_text("{}\n")
        (home / "Projects/web/node_modules/pkg/index.js").write_bytes(b"y" * 4096)

        # Active (recent) dir must be skipped by idle check.
        (home / "Projects/hot/.mypy_cache").mkdir(parents=True)
        (home / "Projects/hot/pyproject.toml").write_text("[project]\n")
        (home / "Projects/hot/.mypy_cache/data.bin").write_bytes(b"z" * 2048)

        old = time.time() - 3600
        for p in (home / "Projects/demo/target", home / "Projects/demo/target/blob.bin", home / "Projects/demo/target/CACHEDIR.TAG"):
            os.utime(p, (old, old))

        home_dev = home.lstat().st_dev
        cands, skipped = discover_candidates(
            home, ("Projects",), max_depth=4, min_size_bytes=1024, min_idle_seconds=600, now=time.time(), home_dev=home_dev
        )
        assert [c.path for c in cands] == [home / "Projects/demo/target"], f"unexpected cands: {cands}"
        assert any(p == home / "Projects/hot/.mypy_cache" for p, _ in skipped), f"hot not skipped: {skipped}"

        ok, msg = move_to_scratch(cands[0], home, offload, min_free_bytes=0, dry_run=False)
        assert ok, msg
        assert (home / "Projects/demo/target").is_symlink()
        assert (home / "Projects/demo/target/blob.bin").read_bytes() == b"x" * 2048

        # GC keeps linked dir, then marks & reclaims once source project is deleted.
        assert gc_orphans(offload, grace_seconds=60, now=time.time(), dry_run=False) == []
        shutil.rmtree(home / "Projects/demo")
        t0 = time.time()
        a1 = gc_orphans(offload, grace_seconds=60, now=t0, dry_run=False)
        assert any("marked orphan" in x for x in a1), a1
        a2 = gc_orphans(offload, grace_seconds=60, now=t0 + 120, dry_run=False)
        assert any("reclaimed orphan" in x for x in a2), a2
        assert list(offload.iterdir()) == []

    print("scratch-offload self-test: ok")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="scratch-offload")
    parser.add_argument("--home", type=Path, default=Path(os.environ.get("HOME", "/home/zyansheep")))
    parser.add_argument("--scratch", type=Path, default=Path(os.environ.get("SCRATCH_OFFLOAD_DIR", "/media/scratch/zyansheep")))
    parser.add_argument("--min-size-mib", type=float, default=10.0)
    parser.add_argument("--min-idle-minutes", type=float, default=15.0)
    parser.add_argument("--min-free-gib", type=float, default=10.0)
    parser.add_argument("--max-depth", type=int, default=4)
    parser.add_argument("--grace-hours", type=float, default=24.0)

    sub = parser.add_subparsers(dest="cmd")
    p_run = sub.add_parser("run", help="Offload idle safe caches and run orphan GC")
    p_run.add_argument("--dry-run", action="store_true")
    p_scan = sub.add_parser("scan", help="Dry-run scan of what would be offloaded")
    p_gc = sub.add_parser("gc", help="Reclaim orphaned offloaded directories")
    p_gc.add_argument("--dry-run", action="store_true")
    sub.add_parser("report", help="Summarize scratch usage and large remaining cache/build dirs")
    sub.add_parser("self-test", help="Run built-in unit tests")

    args = parser.parse_args()
    cmd = args.cmd or "report"

    if cmd == "self-test":
        return run_self_test()

    home = args.home.resolve()
    scratch = args.scratch
    if cmd == "report":
        return cmd_report(home, scratch, DEFAULT_PROJECT_ROOTS, args.max_depth)

    if not scratch.is_dir():
        print(f"scratch-offload: {scratch} is not mounted/available; skipping", file=sys.stderr)
        return 0

    home_dev = home.lstat().st_dev
    scratch_dev = scratch.lstat().st_dev
    if home_dev == scratch_dev:
        print(f"scratch-offload: {scratch} is on the same filesystem as {home}; refusing to run", file=sys.stderr)
        return 0

    offload_root = scratch / "offload"
    now = time.time()

    if cmd == "gc":
        for line in gc_orphans(offload_root, args.grace_hours * 3600, now, dry_run=args.dry_run):
            print(line)
        return 0

    dry_run = cmd == "scan" or getattr(args, "dry_run", False)
    cands, skipped = discover_candidates(
        home,
        DEFAULT_PROJECT_ROOTS,
        max_depth=args.max_depth,
        min_size_bytes=int(args.min_size_mib * 1024 * 1024),
        min_idle_seconds=args.min_idle_minutes * 60.0,
        now=now,
        home_dev=home_dev,
    )

    opened = open_paths_by_uid(os.getuid())
    moved_bytes = 0
    for c in cands:
        if is_in_use(c.path, opened):
            print(f"skip {c.path}: files open by a running process")
            continue
        ok, msg = move_to_scratch(
            c,
            home=home,
            offload_root=offload_root,
            min_free_bytes=int(args.min_free_gib * 1024 * 1024 * 1024),
            dry_run=dry_run,
        )
        print(msg)
        if ok:
            moved_bytes += c.size_bytes

    if not dry_run:
        for line in gc_orphans(offload_root, args.grace_hours * 3600, now, dry_run=False):
            print(line)

    verb = "would free" if dry_run else "moved"
    print(f"scratch-offload: {verb} {human_bytes(moved_bytes)} across {len(cands)} candidate(s) ({len(skipped)} skipped)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
