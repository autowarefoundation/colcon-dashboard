"""Transient read-only agent executed by the dashboard over SSH.

This module is sent over stdin and executed from memory on the remote host. It
must use only the Python standard library and must not import the dashboard.
"""

import json
import os
import stat
import struct
import sys
import time


ROOT = None
PREV_CPU = {}
READY = b"\nCOLCON_DASHBOARD_AGENT_1\n"


def _path(rel):
    if (not isinstance(rel, str) or os.path.isabs(rel)
            or ".." in rel.split(os.sep)):
        raise ValueError("expected a relative path inside the workspace")
    path = os.path.realpath(os.path.join(ROOT, rel))
    if os.path.commonpath((ROOT, path)) != ROOT:
        raise ValueError("path escapes the workspace")
    return path


def _entry(rel):
    try:
        st = os.stat(_path(rel))
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return {"path": rel, "size": st.st_size, "mtime": st.st_mtime}


def _is_dir(rel):
    try:
        return os.path.isdir(_path(rel))
    except (OSError, ValueError):
        return False


def _list(rel, links):
    directories, targets = [], {}
    try:
        root = _path(rel)
        with os.scandir(root) as children:
            directories = [child.name for child in children
                           if child.is_dir(follow_symlinks=False)]
    except (OSError, ValueError):
        return {"directories": directories, "links": targets}
    for link in links:
        if os.path.basename(link) != link:
            continue
        try:
            target = _path(os.path.join(rel, link))
            if os.path.dirname(target) == root and os.path.isdir(target):
                targets[link] = os.path.basename(target)
        except (OSError, ValueError):
            pass
    return {"directories": directories, "links": targets}


def _walk(roots, paths, names, suffix, prune, ignore, stop, min_depth, max_depth):
    entries = {}
    for path in paths:
        item = _entry(path)
        if item:
            entries[path] = item
    for rel in roots:
        try:
            root = _path(rel)
        except (OSError, ValueError):
            continue
        if not os.path.isdir(root):
            if os.path.basename(rel) in names:
                item = _entry(rel)
                if item:
                    entries[rel] = item
            continue
        for directory, dirs, files in os.walk(root):
            under_root = os.path.relpath(directory, root)
            rel_dir = os.path.normpath(os.path.join(rel, under_root))
            depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
            if (max_depth is not None and depth > max_depth) or ignore in files:
                dirs.clear()
                continue
            dirs[:] = [d for d in dirs if d not in prune
                       and not (ignore and d.startswith("."))]
            if stop in files or depth == max_depth:
                dirs.clear()
            if depth < min_depth:
                continue
            for filename in files:
                if filename in names or (suffix and filename.endswith(suffix)):
                    path = os.path.normpath(os.path.join(rel_dir, filename))
                    item = _entry(path)
                    if item:
                        entries[path] = item
    return {"files": list(entries.values()), "time": time.time()}


def _system():
    global PREV_CPU
    info = {}
    try:
        rows = []
        with open("/proc/stat") as f:
            for line in f:
                if not line.startswith("cpu"):
                    break
                parts = line.split()
                vals = [int(x) for x in parts[1:11]]
                rows.append((parts[0], sum(vals), vals[3] + vals[4]))
        old, PREV_CPU = PREV_CPU, {n: (t, i) for n, t, i in rows}
        cores = []
        for name, total, idle in rows:
            prev = old.get(name)
            if not prev or total <= prev[0]:
                continue
            pct = round(100 * (1 - (idle - prev[1]) / (total - prev[0])), 1)
            if name == "cpu":
                info["cpu"] = pct
            else:
                cores.append(round(pct))
        if cores:
            info["cores"] = cores
        info["load"] = round(os.getloadavg()[0], 1)
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                    mem[key] = int(value.strip().split()[0])
        if mem.get("MemTotal"):
            info["mem_total"] = mem["MemTotal"]
            info["mem_used"] = mem["MemTotal"] - mem.get("MemAvailable", 0)
        if mem.get("SwapTotal"):
            info["swap_total"] = mem["SwapTotal"]
            info["swap_used"] = mem["SwapTotal"] - mem.get("SwapFree", 0)
    except (OSError, ValueError):
        pass
    return info or None


def dispatch(request):
    global ROOT
    op = request.get("op")
    if op == "init":
        root = os.path.realpath(os.path.expanduser(request.get("root", "")))
        if not os.path.isdir(root):
            raise ValueError("workspace is not a directory: " + root)
        ROOT = root
        return {"root": ROOT, "python": list(sys.version_info[:3])}, None
    if ROOT is None:
        raise ValueError("agent is not initialized")
    if op == "list":
        return _list(request["path"], request.get("links", [])), None
    if op == "directories":
        return [p for p in request["paths"] if _is_dir(p)], None
    if op == "walk":
        return _walk(request["roots"], request.get("paths", []),
                     set(request.get("names", [])),
                     request.get("suffix"), set(request.get("prune", [])),
                     request.get("ignore"), request.get("stop"),
                     request.get("min_depth", 0), request.get("max_depth")), None
    if op == "read":
        path = _path(request.get("path", ""))
        offset = max(0, int(request.get("offset", 0)))
        limit = min(max(0, int(request.get("limit", 512 * 1024))), 32 * 1024 * 1024)
        try:
            st = os.stat(path)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("not a regular file")
            size = st.st_size
            with open(path, "rb") as f:
                f.seek(offset)
                data = f.read(limit)
        except OSError:
            return {"missing": True, "size": 0, "offset": 0}, None
        return {"size": size, "offset": offset + len(data)}, data
    if op == "system":
        return _system(), None
    if op == "ping":
        return {"time": time.time()}, None
    raise ValueError("unknown operation: " + str(op))


def main():
    inp, out = sys.stdin.buffer, sys.stdout.buffer
    out.write(READY)
    out.flush()
    while True:
        line = inp.readline()
        if not line:
            return
        request_id = None
        try:
            request = json.loads(line.decode("utf-8"))
            request_id = request.get("id")
            result, data = dispatch(request)
            response = {"id": request_id, "ok": True, "result": result,
                        "data_length": len(data) if data else 0}
        except Exception as exc:
            data = None
            response = {"id": request_id, "ok": False,
                        "error": "%s: %s" % (type(exc).__name__, exc),
                        "data_length": 0}
        header = json.dumps(response, separators=(",", ":")).encode()
        out.write(struct.pack("!I", len(header)))
        out.write(header)
        if data:
            out.write(data)
        out.flush()


if __name__ == "__main__":
    main()
