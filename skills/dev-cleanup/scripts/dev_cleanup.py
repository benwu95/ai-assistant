#!/usr/bin/env python3
"""Find and remove leftover development resources without touching ones in use.

Covers git worktrees and Docker containers, images, volumes and build cache.
Ownership is never assumed from who created a resource: every resource is
classified from what can be observed right now, and anything that cannot be
shown to be idle is kept.

States:
  in-use     something is using it, or it changed inside the quiet window
  review     nothing is using it, but removing it needs an explicit decision
  removable  idle, and nothing unique would be lost

Subcommands:
  scan    Read-only report of every resource and the reasons behind its state
  apply   Remove removable resources, re-checking each right before removal
"""
import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime

IN_USE, REVIEW, REMOVABLE = "in-use", "review", "removable"
STATE_RANK = {REMOVABLE: 0, REVIEW: 1, IN_USE: 2}
ID_KINDS = ("worktree", "container", "image", "volume", "volumes", "buildcache")

IN_PROGRESS_MARKERS = (
    "rebase-merge",
    "rebase-apply",
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
)
# Reasons that describe lost work; removing past them needs `git worktree remove --force`.
FORCE_CODES = ("dirty", "in-progress")
TESTCONTAINERS_SESSION_LABELS = ("org.testcontainers.session-id", "org.testcontainers.sessionId")
COMPOSE_DIR_LABEL = "com.docker.compose.project.working_dir"
ANONYMOUS_VOLUME_LABEL = "com.docker.volume.anonymous"

SIZE_UNITS = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}
SIZE_RE = re.compile(r"\s*([\d.]+)\s*([kKMGT]?B)\s*")
TIME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?")


# === Primitives =============================================================

def run(cmd, timeout=120):
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr.strip()


def git(cwd, *args):
    # Optional locks let read-only commands rewrite the index, which would
    # make the scan itself look like activity to the next scan.
    return run(["git", "--no-optional-locks", "-C", str(cwd), *args], timeout=60)


def docker(*args, timeout=120):
    return run(["docker", *args], timeout=timeout)


def parse_size(text):
    match = SIZE_RE.fullmatch(text or "")
    return int(float(match[1]) * SIZE_UNITS[match[2]]) if match else None


def format_size(size):
    if size is None:
        return "-"
    value = float(size)
    for unit in ("B", "kB", "MB"):
        if value < 1000:
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1000
    return f"{value:.2f}GB"


def parse_time(text):
    """Epoch seconds for the timestamp formats git and Docker emit; None when unparseable."""
    match = TIME_RE.match(text or "")
    if not match:
        return None
    offset = "+0000" if match[3] in (None, "Z") else match[3].replace(":", "")
    try:
        return datetime.strptime(f"{match[1]} {match[2]} {offset}", "%Y-%m-%d %H:%M:%S %z").timestamp()
    except (ValueError, OverflowError):
        return None


def is_recent(timestamps, cutoff):
    """True when the newest timestamp is after cutoff, or when none can be read."""
    known = [t for t in map(parse_time, timestamps) if t is not None]
    return not known or max(known) > cutoff


def is_inside(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def reason(state, code, text, waivable=False):
    """waivable: the reason only reflects unknown ownership, so a declared owner may skip it."""
    return {"state": state, "code": code, "text": text, "waivable": waivable}


def resource(rid, kind, reasons, owned=False, size=None, detail="", **extra):
    kept = [r for r in reasons if not (owned and r["waivable"])]
    state = max((r["state"] for r in kept), key=STATE_RANK.get, default=REMOVABLE)
    return {"id": rid, "kind": kind, "state": state, "reasons": kept, "size": size, "detail": detail, **extra}


def recent_reason(window):
    return reason(IN_USE, "recent", f"changed within the last {window:g}h", waivable=True)


def normalize_id(text):
    kind, sep, rest = text.partition(":")
    if sep and kind == "worktree":
        return "worktree:" + os.path.realpath(os.path.expanduser(rest))
    if text == "buildcache" or (sep and kind in ID_KINDS):
        return text
    if text.startswith(("/", "~", ".")):
        return "worktree:" + os.path.realpath(os.path.expanduser(text))
    raise ValueError(f"unrecognized resource id: {text}")


# === Liveness signals =======================================================

def process_cwds():
    """pid -> working directory for every visible process; None when it cannot be read."""
    cwds = {}
    if sys.platform.startswith("linux") and os.path.isdir("/proc"):
        for name in os.listdir("/proc"):
            if name.isdigit():
                with contextlib.suppress(OSError):
                    cwds[int(name)] = os.readlink(f"/proc/{name}/cwd")
        return cwds or None
    _, out, _ = run(["lsof", "-a", "-d", "cwd", "-Fpn"], timeout=60)
    pid = None
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            cwds[pid] = line[1:]
    return cwds or None


def tree_activity(roots, cutoff):
    """(anything changed after cutoff, total bytes) across the given directory trees."""
    changed, total = False, 0
    stack = []
    for root in roots:
        try:
            changed = changed or os.lstat(root).st_mtime > cutoff
        except OSError:
            continue
        stack.append(root)
    while stack:
        try:
            entries = os.scandir(stack.pop())
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                changed = changed or stat.st_mtime > cutoff
                total += stat.st_blocks * 512
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
    return changed, total


def temp_roots():
    candidates = (tempfile.gettempdir(), "/tmp", "/var/tmp", os.environ.get("TMPDIR"))
    return sorted({os.path.realpath(p) for p in candidates if p})


# === Docker snapshot ========================================================

def docker_inspect(kind, ids):
    found = []
    for start in range(0, len(ids), 100):
        _, out, _ = docker(kind, "inspect", *ids[start:start + 100])
        with contextlib.suppress(ValueError):
            found += json.loads(out or "[]")
    return found


def docker_ids(*args):
    return docker(*args)[1].split()


def docker_usage():
    """`docker system df -v` as a dict; None when it cannot be read."""
    rc, out, _ = docker("system", "df", "-v", "--format", "{{json .}}", timeout=300)
    try:
        return json.loads(out) if rc == 0 else None
    except ValueError:
        return None


def load_docker():
    """Snapshot of Docker state; None when the daemon is unreachable."""
    if docker("version", "--format", "{{.Server.Version}}", timeout=15)[0]:
        return None
    return {
        "containers": docker_inspect("container", docker_ids("ps", "-aq", "--no-trunc")),
        "images": docker_inspect("image", sorted(set(docker_ids("images", "-q", "--no-trunc")))),
        "dangling_images": set(docker_ids("images", "-q", "--no-trunc", "--filter", "dangling=true")),
        "volumes": docker_inspect("volume", docker_ids("volume", "ls", "-q")),
        "dangling_volumes": set(docker_ids("volume", "ls", "-q", "--filter", "dangling=true")),
        "usage": docker_usage() or {},
    }


def container_name(container):
    return (container.get("Name") or "").lstrip("/") or container.get("Id", "")[:12]


def container_labels(container):
    return (container.get("Config") or {}).get("Labels") or {}


def container_running(container):
    state = container.get("State") or {}
    return bool(state.get("Running") or state.get("Paused") or state.get("Restarting"))


def testcontainers_session(container):
    labels = container_labels(container)
    return next((labels[k] for k in TESTCONTAINERS_SESSION_LABELS if labels.get(k)), None)


def running_container_paths(containers):
    """(container name, host path) for every host directory a running container depends on."""
    paths = []
    for container in containers:
        if not container_running(container):
            continue
        name = container_name(container)
        sources = [m.get("Source") for m in container.get("Mounts") or [] if m.get("Type") == "bind"]
        sources.append(container_labels(container).get(COMPOSE_DIR_LABEL))
        paths += [(name, s[len("/host_mnt"):] if s.startswith("/host_mnt/") else s) for s in sources if s]
    return paths


# === Worktrees ==============================================================

def parse_worktree_list(text):
    entries, current = [], {}
    for line in [*text.splitlines(), ""]:
        if not line:
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value or True
    return entries


def discover_repos(roots, extra_paths=()):
    """Common git dir -> a checkout of it, for repos at a root, directly under one, or at an extra path."""
    candidates = list(extra_paths)
    for root in roots:
        candidates.append(root)
        with contextlib.suppress(OSError):
            candidates += sorted(e.path for e in os.scandir(root) if e.is_dir())
    repos = {}
    for candidate in candidates:
        if not os.path.exists(os.path.join(candidate, ".git")):
            continue
        rc, out, _ = git(candidate, "rev-parse", "--git-common-dir")
        if rc == 0:
            repos.setdefault(os.path.realpath(os.path.join(candidate, out.strip())), candidate)
    return repos


def linked_worktrees(checkout):
    """(main worktree path, porcelain entries of the linked worktrees)."""
    rc, out, _ = git(checkout, "worktree", "list", "--porcelain")
    entries = parse_worktree_list(out) if rc == 0 else []
    return (entries[0]["worktree"], entries[1:]) if entries else (None, [])


def worktree_data_reasons(path, admin_dir):
    reasons = []
    rc, out, err = git(path, "status", "--porcelain")
    if rc:
        reasons.append(reason(REVIEW, "unreadable", f"git status failed: {err}"))
    elif out.strip():
        lines = out.splitlines()
        reasons.append(reason(
            REVIEW, "dirty", f"{len(lines)} uncommitted or untracked path(s), e.g. {lines[0][3:]}"))
    marker = next((m for m in IN_PROGRESS_MARKERS if os.path.exists(os.path.join(admin_dir, m))), None)
    if marker:
        reasons.append(reason(REVIEW, "in-progress", f"operation in progress ({marker})"))
    rc, out, _ = git(path, "for-each-ref", "--count=1", "--contains", "HEAD", "refs/remotes")
    if rc or not out.strip():
        reasons.append(reason(REVIEW, "unpushed", "HEAD commit is not on any remote-tracking branch"))
    return reasons


def classify_worktree(entry, main, ctx, owned_ids=()):
    path = os.path.realpath(entry["worktree"])
    rid = "worktree:" + path
    owned = rid in owned_ids
    head = (entry.get("branch") or "").replace("refs/heads/", "") or f"detached {str(entry.get('HEAD', ''))[:9]}"
    common = {"repo": main, "path": path}
    reasons = []
    if "locked" in entry:
        note = entry["locked"] if isinstance(entry["locked"], str) else "no reason given"
        reasons.append(reason(IN_USE, "locked", f"locked with git worktree lock ({note})"))
    if not os.path.isdir(path):
        return resource(rid, "worktree", reasons, owned, prunable=True,
                        detail=f"{head}; directory is gone, only git metadata remains", **common)

    if ctx["cwds"] is not None:
        pids = sorted(pid for pid, cwd in ctx["cwds"].items() if is_inside(cwd, path))
        if pids:
            shown = ", ".join(map(str, pids[:5]))
            reasons.append(reason(IN_USE, "process", f"working directory of process {shown}"))
    users = sorted({name for name, host_path in ctx["container_paths"] if is_inside(host_path, path)})
    if users:
        reasons.append(reason(IN_USE, "container", f"mounted by running container {', '.join(users)}"))

    rc, out, _ = git(path, "rev-parse", "--absolute-git-dir")
    admin_dir = out.strip() if rc == 0 else None
    changed, size = tree_activity([path, admin_dir] if admin_dir else [path], ctx["cutoff"])
    if changed:
        reasons.append(recent_reason(ctx["window"]))
    if admin_dir:
        reasons += worktree_data_reasons(path, admin_dir)
    else:
        reasons.append(reason(REVIEW, "unreadable", "git cannot read this worktree"))
    if not any(is_inside(path, root) for root in ctx["temp_roots"]):
        reasons.append(reason(
            REVIEW, "outside-temp", "outside temporary directories; may be kept on purpose", waivable=True))
    return resource(rid, "worktree", reasons, owned, size=size,
                    detail=f"{head}, repo {os.path.basename(main)}", **common)


def scan_worktrees(repos, ctx, owned_ids):
    resources = []
    for checkout in repos.values():
        main, entries = linked_worktrees(checkout)
        resources += [classify_worktree(entry, main, ctx, owned_ids) for entry in entries]
    return resources


# === Docker classification ==================================================

def classify_container(container, containers, sizes, ctx, owned_ids=()):
    name = container_name(container)
    rid = "container:" + name
    state = container.get("State") or {}
    image = (container.get("Config") or {}).get("Image", "")
    detail = f"{image} ({state.get('Status', 'unknown')})"
    reasons = []
    if container_running(container):
        reasons.append(reason(IN_USE, "running", "running"))
    session = testcontainers_session(container)
    if session and any(
        other is not container and container_running(other)
        and (testcontainers_session(other) == session or session in container_name(other))
        for other in containers
    ):
        reasons.append(reason(IN_USE, "session", f"testcontainers session {session} still has a running container"))
    if is_recent([container.get("Created"), state.get("StartedAt"), state.get("FinishedAt")], ctx["cutoff"]):
        reasons.append(recent_reason(ctx["window"]))

    project_dir = container_labels(container).get(COMPOSE_DIR_LABEL)
    if project_dir and os.path.isdir(project_dir):
        reasons.append(reason(REVIEW, "compose-project", f"belongs to the compose project at {project_dir}",
                              waivable=True))
    elif project_dir:
        detail += f"; compose project directory {project_dir} is gone"
    elif session:
        detail += f"; testcontainers session {session} has nothing running"
    else:
        reasons.append(reason(REVIEW, "unowned", "no label identifies what created it", waivable=True))
    return resource(rid, "container", reasons, rid in owned_ids, size=sizes.get(container.get("Id")),
                    detail=detail, docker_id=container.get("Id"))


def classify_image(image, used_ids, dangling_ids, ctx, owned_ids=()):
    """One resource per tag: removing a tag leaves the image's other tags in place."""
    image_id = image.get("Id", "")
    tags = image.get("RepoTags") or []
    size = image.get("Size")
    used = image_id in used_ids
    reasons = []
    if used:
        reasons.append(reason(IN_USE, "container", "used by a container"))
    if is_recent([image.get("Created"), (image.get("Metadata") or {}).get("LastTagTime")], ctx["cutoff"]):
        reasons.append(recent_reason(ctx["window"]))

    if image_id in dangling_ids or not tags:
        rid = "image:" + image_id.split(":")[-1][:12]
        if image_id not in dangling_ids:
            reasons.append(reason(REVIEW, "tagged", "untagged, but Docker does not report it as dangling",
                                  waivable=True))
        return [resource(rid, "image", reasons, rid in owned_ids, size=size, detail="untagged", ref=image_id)]

    if not used:
        reasons.append(reason(REVIEW, "tagged", "tagged image no container uses; removing it means pulling or "
                              "building it again", waivable=True))
    shared = len(tags) > 1
    return [
        resource("image:" + tag, "image", reasons, "image:" + tag in owned_ids, ref=tag,
                 size=None if shared else size,
                 detail="one of several tags on the same image; space is freed with the last one" if shared else "")
        for tag in tags
    ]


def scan_volumes(snapshot, ctx, owned_ids, notes):
    sizes = {v.get("Name"): parse_size(v.get("Size")) for v in snapshot["usage"].get("Volumes") or []}
    resources, anonymous, recent_anonymous = [], [], 0
    for volume in snapshot["volumes"]:
        name = volume.get("Name", "")
        if name not in snapshot["dangling_volumes"]:
            continue
        recent = is_recent([volume.get("CreatedAt")], ctx["cutoff"])
        if ANONYMOUS_VOLUME_LABEL in (volume.get("Labels") or {}) or re.fullmatch(r"[0-9a-f]{64}", name):
            if recent:
                recent_anonymous += 1
            else:
                anonymous.append(name)
            continue
        rid = "volume:" + name
        reasons = [reason(REVIEW, "named-volume", "named volume; its data cannot be restored once removed")]
        if recent:
            reasons.append(recent_reason(ctx["window"]))
        resources.append(resource(rid, "volume", reasons, rid in owned_ids, size=sizes.get(name),
                                  detail="no container references it", name=name))
    if anonymous:
        resources.append(resource(
            "volumes:anonymous", "volumes", [], size=sum(sizes.get(n) or 0 for n in anonymous),
            detail=f"{len(anonymous)} anonymous volume(s) no container references", names=anonymous))
    referenced = len(snapshot["volumes"]) - len(snapshot["dangling_volumes"] & {v.get("Name") for v in snapshot["volumes"]})
    if referenced:
        notes.append(f"{referenced} volume(s) referenced by a container were kept.")
    if recent_anonymous:
        notes.append(f"{recent_anonymous} unreferenced anonymous volume(s) created within the window were kept.")
    return resources


def idle_build_cache(records, cutoff):
    """Records that are idle together with everything built on them.

    A record is only deletable after its children, and deleting a child marks
    its parent as just used, so a time filter on the prune itself strands the
    parents. Selecting whole idle subtrees up front and pruning them by id
    keeps the window exact.
    """
    by_id = {r.get("ID"): r for r in records}
    stack = [
        rid for rid, r in by_id.items()
        if str(r.get("InUse")).lower() == "true"
        or str(r.get("Shared")).lower() == "true"
        or r.get("CacheType") in ("internal", "frontend")
        or is_recent([r.get("LastUsedAt"), r.get("CreatedAt")], cutoff)
    ]
    kept = set()
    while stack:
        rid = stack.pop()
        if rid in kept or rid not in by_id:
            continue
        kept.add(rid)
        stack += re.findall(r"[a-z0-9]+", by_id[rid].get("Parent") or "")
    return [r for rid, r in by_id.items() if rid not in kept]


def scan_build_cache(snapshot, ctx):
    records = snapshot["usage"].get("BuildCache") or []
    idle = idle_build_cache(records, ctx["cutoff"])
    if not idle:
        return []
    return [resource(
        "buildcache", "buildcache", [], size=sum(parse_size(r.get("Size")) or 0 for r in idle),
        detail=f"{len(idle)} of {len(records)} build cache record(s); neither they nor anything built on them "
               f"was used in the last {ctx['window']:g}h",
        ids=[r.get("ID") for r in idle])]


def scan_docker(snapshot, ctx, owned_ids, notes):
    containers = snapshot["containers"]
    usage = snapshot["usage"]
    sizes = {c.get("ID"): parse_size(c.get("Size")) for c in usage.get("Containers") or []}
    used_images = {c.get("Image") for c in containers}
    resources = [classify_container(c, containers, sizes, ctx, owned_ids) for c in containers]
    for image in snapshot["images"]:
        resources += classify_image(image, used_images, snapshot["dangling_images"], ctx, owned_ids)
    resources += scan_volumes(snapshot, ctx, owned_ids, notes)
    resources += scan_build_cache(snapshot, ctx)
    return resources


# === Scan ===================================================================

def default_roots():
    main, _ = linked_worktrees(os.getcwd())
    return [os.path.dirname(os.path.realpath(main))] if main else [os.getcwd()]


def scan(args, owned_ids=(), extra_ids=()):
    notes = []
    cutoff = time.time() - args.window * 3600
    snapshot = None if "docker" in args.skip else load_docker()
    if snapshot is None and "docker" not in args.skip:
        notes.append("Docker daemon is unreachable; Docker resources were not scanned.")
    ctx = {
        "cutoff": cutoff,
        "window": args.window,
        "cwds": process_cwds(),
        "container_paths": running_container_paths(snapshot["containers"]) if snapshot else [],
        "temp_roots": temp_roots(),
    }
    resources = []
    if "worktrees" not in args.skip:
        if ctx["cwds"] is None:
            notes.append("Process working directories could not be read; worktrees rely on the quiet window alone.")
        roots = [os.path.realpath(os.path.expanduser(r)) for r in args.root] or default_roots()
        extra = [i.split(":", 1)[1] for i in [*owned_ids, *extra_ids] if i.startswith("worktree:")]
        resources += scan_worktrees(discover_repos(roots, extra), ctx, owned_ids)
        notes.append("Worktree roots scanned: " + ", ".join(roots))
    if snapshot:
        resources += scan_docker(snapshot, ctx, owned_ids, notes)
    return resources, notes, ctx


def print_report(resources, notes, window):
    print(f"Quiet window: {window:g}h (anything changed inside it counts as in use)")
    sections = (
        (REMOVABLE, "REMOVABLE — `apply` removes these"),
        (REVIEW, "REVIEW — kept until approved with `apply --approve <id>`"),
        (IN_USE, "IN USE — kept"),
    )
    for state, title in sections:
        group = [r for r in resources if r["state"] == state]
        total = sum(r["size"] or 0 for r in group)
        print(f"\n{title} ({len(group)}, {format_size(total)})")
        for item in sorted(group, key=lambda r: -(r["size"] or 0)):
            print(f"  {item['id']}  [{format_size(item['size'])}]  {item['detail']}".rstrip())
            for why in item["reasons"]:
                print(f"      - {why['text']}")
    if notes:
        print("\nNotes")
        for note in notes:
            print(f"  - {note}")


def cmd_scan(args):
    resources, notes, _ = scan(args)
    if args.json:
        json.dump({"window_hours": args.window, "resources": resources, "notes": notes}, sys.stdout, indent=2)
        print()
    else:
        print_report(resources, notes, args.window)
    return 0


# === Apply ==================================================================

def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextlib.contextmanager
def apply_lock():
    """Let one cleanup remove things at a time; a lock whose holder has exited is taken over."""
    lock_dir = f"/tmp/dev-cleanup-{os.getuid()}.lock"
    pid_file = os.path.join(lock_dir, "pid")
    for _ in range(2):
        try:
            os.mkdir(lock_dir)
            break
        except FileExistsError:
            try:
                with open(pid_file) as handle:
                    holder = int(handle.read().strip())
            except (OSError, ValueError):
                holder = None
            fresh = time.time() - os.stat(lock_dir).st_mtime < 10 if os.path.isdir(lock_dir) else False
            if (holder and pid_alive(holder)) or (holder is None and fresh):
                sys.exit(f"another cleanup is running (pid {holder or 'unknown'}); retry after it finishes")
            shutil.rmtree(lock_dir, ignore_errors=True)
    else:
        sys.exit("could not take the cleanup lock; retry")
    try:
        with open(pid_file, "w") as handle:
            handle.write(str(os.getpid()))
        yield
    finally:
        shutil.rmtree(lock_dir, ignore_errors=True)


def eligible(item, approved_ids):
    return item["state"] == REMOVABLE or (item["state"] == REVIEW and item["id"] in approved_ids)


def describe(item):
    return "; ".join(r["text"] for r in item["reasons"]) or item["state"]


def remove_worktree(item, ctx, owned_ids, approved_ids):
    repo, path = item["repo"], item["path"]
    if item.get("prunable"):
        if os.path.isdir(path):
            return False, "directory reappeared"
        rc, _, err = run(["git", "-C", repo, "worktree", "prune"])
        return rc == 0, err
    _, entries = linked_worktrees(repo)
    entry = next((e for e in entries if os.path.realpath(e["worktree"]) == path), None)
    if entry is None:
        return False, "no longer registered as a worktree"
    live = dict(ctx, cwds=process_cwds(), container_paths=running_container_paths(
        docker_inspect("container", docker_ids("ps", "-q", "--no-trunc")) if ctx["docker"] else []))
    fresh = classify_worktree(entry, repo, live, owned_ids)
    if not eligible(fresh, approved_ids):
        return False, "state changed since the scan: " + describe(fresh)
    force = ["--force"] if any(r["code"] in FORCE_CODES for r in fresh["reasons"]) else []
    rc, _, err = run(["git", "-C", repo, "worktree", "remove", *force, path])
    return rc == 0, err


def remove_container(item, *_):
    current = docker_inspect("container", [item["docker_id"]])
    if not current:
        return False, "no longer exists"
    if container_running(current[0]):
        return False, "started running since the scan"
    rc, _, err = docker("rm", "--volumes", item["docker_id"])
    return rc == 0, err


def remove_image(item, *_):
    rc, _, err = docker("rmi", item["ref"])
    return rc == 0, err


def remove_volume(item, *_):
    rc, _, err = docker("volume", "rm", item["name"])
    return rc == 0, err


def remove_anonymous_volumes(item, *_):
    dangling = set(docker_ids("volume", "ls", "-q", "--filter", "dangling=true"))
    names = [n for n in item["names"] if n in dangling]
    removed = 0
    for start in range(0, len(names), 50):
        _, out, _ = docker("volume", "rm", *names[start:start + 50])
        removed += len(out.split())
    return removed == len(names), f"removed {removed} of {len(item['names'])} volume(s)"


def remove_build_cache(item, ctx, *_):
    usage = docker_usage()
    if usage is None:
        return False, "could not read the build cache records"
    records = usage.get("BuildCache") or []
    sizes = {r.get("ID"): parse_size(r.get("Size")) or 0 for r in records}
    still_idle = {r.get("ID") for r in idle_build_cache(records, ctx["cutoff"])}
    remaining = [i for i in item["ids"] if i in still_idle]
    deleted = []
    # A record in one batch can wait on a child in a later batch, so repeat until a pass deletes nothing.
    while remaining:
        for start in range(0, len(remaining), 400):
            pattern = "|".join(remaining[start:start + 400])
            rc, _, err = docker("buildx", "prune", "--force", "--filter", f"id~=^({pattern})$", timeout=600)
            if rc:
                return False, err
        usage = docker_usage()
        if usage is None:
            return False, "could not confirm which build cache records were deleted"
        present = {r.get("ID") for r in usage.get("BuildCache") or []}
        gone = [i for i in remaining if i not in present]
        if not gone:
            break
        deleted += gone
        remaining = [i for i in remaining if i in present]
    item["size"] = sum(sizes.get(i, 0) for i in deleted)
    return not remaining, f"deleted {len(deleted)} of {len(item['ids'])} record(s)"


REMOVERS = {
    "worktree": remove_worktree,
    "container": remove_container,
    "image": remove_image,
    "volume": remove_volume,
    "volumes": remove_anonymous_volumes,
    "buildcache": remove_build_cache,
}


def cmd_apply(args):
    try:
        owned_ids = {normalize_id(i) for i in args.mine}
        approved_ids = {normalize_id(i) for i in args.approve}
        only_ids = {normalize_id(i) for i in args.only}
    except ValueError as exc:
        sys.exit(str(exc))
    named_ids = owned_ids | approved_ids | only_ids

    with apply_lock():
        resources, notes, ctx = scan(args, owned_ids, named_ids)
        ctx["docker"] = "docker" not in args.skip
        by_id = {r["id"]: r for r in resources}
        failed = False
        for missing in sorted(named_ids - set(by_id)):
            print(f"not found   {missing}")
            failed = True

        scope = owned_ids | only_ids
        candidates = [r for r in resources if not scope or r["id"] in scope or r["id"] in approved_ids]
        reclaimed = 0
        removed = 0
        for item in sorted(candidates, key=lambda r: -(r["size"] or 0)):
            if not eligible(item, approved_ids):
                if item["id"] in named_ids:
                    print(f"kept        {item['id']}: {describe(item)}")
                    failed = True
                continue
            ok, message = REMOVERS[item["kind"]](item, ctx, owned_ids, approved_ids)
            suffix = f": {message}" if message else ""
            if ok:
                removed += 1
                reclaimed += item["size"] or 0
                print(f"removed     {item['id']} [{format_size(item['size'])}]{suffix}")
            else:
                failed = True
                print(f"not removed {item['id']}{suffix}")

        print(f"\nRemoved {removed} resource(s), about {format_size(reclaimed)}.")
        pending = [r for r in resources if r["state"] == REVIEW and r["id"] not in approved_ids
                   and (not scope or r["id"] in scope)]
        if pending:
            print(f"{len(pending)} resource(s) still need a decision; run `scan` to list them.")
        for note in notes:
            print(f"note: {note}")
    return 1 if failed else 0


# === CLI ====================================================================

def main():
    if os.name == "nt":
        sys.exit("dev-cleanup supports macOS and Linux only")
    parser = argparse.ArgumentParser(prog="dev-cleanup", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", action="append", default=[], metavar="DIR",
                        help="directory holding git repos (the repo itself or its direct children); repeatable. "
                             "Default: the parent directory of the current repository")
    common.add_argument("--window", type=float, default=24.0, metavar="HOURS",
                        help="quiet window; anything changed inside it counts as in use (default: 24)")
    common.add_argument("--skip", action="append", default=[], choices=("worktrees", "docker"),
                        help="leave one resource family out; repeatable")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan", parents=[common], help="read-only report")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("apply", parents=[common], help="remove removable resources")
    p.add_argument("--mine", action="append", default=[], metavar="ID",
                   help="a resource this session created: limits the run to the named ids and skips the "
                        "ownership-only checks (quiet window, unknown creator) for them; repeatable")
    p.add_argument("--approve", action="append", default=[], metavar="ID",
                   help="a review-state resource the user explicitly approved for removal; repeatable")
    p.add_argument("--only", action="append", default=[], metavar="ID",
                   help="limit the run to the named ids without skipping any check; repeatable")
    p.set_defaults(func=cmd_apply)

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
