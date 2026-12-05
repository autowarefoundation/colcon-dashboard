"""One server per machine: the workspace registry and discovery.

Holds a BuildMonitor per (workspace, pinned build), the persisted recents
list, and the home-directory scan for colcon workspaces.
"""

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.request
from urllib.parse import quote

from . import __version__, browser, notify
from .config import CONFIG
from .events import BUILD_DIR_RE, parse_build_id_time, run_start_time
from .monitor import BuildMonitor
from .remote import (RemoteBuildMonitor, RemoteError, canonical_workspace,
                     parse_remote_workspace)

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache",
                         "colcon-dashboard")
SERVER_FILE = os.path.join(CACHE_DIR, "server.json")
REGISTRY_FILE = os.path.join(CACHE_DIR, "workspaces.json")
GLOBAL_PORT = 8642
NOTIFY_MODES = ("off", "on", "sound")


class Registry:
    """Monitors for any number of workspaces, plus the recents list."""

    def __init__(self, log_base="log"):
        self.log_base = log_base
        self.lock = threading.Lock()
        self.monitors = {}
        self.stats_cache = {}
        try:
            with open(REGISTRY_FILE) as f:
                self.recents = json.load(f)
        except (OSError, ValueError):
            self.recents = []
        # a damaged file must not stop the server or a request
        self.recents = [self._clean_entry(r, r["path"])
                        for r in (self.recents if isinstance(self.recents, list) else [])
                        if isinstance(r, dict) and isinstance(r.get("path"), str)]
        self.hidden = self._load_hidden()
        # an older server (a downgrade) ignores the hidden list and can
        # list a workspace again. The workspace stays hidden, and its
        # saved entry takes the newer one. A star or a remote
        # registration of either entry stays: the older server writes a
        # plain entry for a page request.
        hidden = {h["path"]: h for h in self.hidden}
        for r in self.recents:
            if isinstance(r, dict) and r.get("path") in hidden:
                h = hidden[r["path"]]
                saved = h["recent"] if isinstance(h.get("recent"), dict) else {}
                h["recent"] = {**saved, **r}
                for flag in ("fav", "remote_registered"):
                    if saved.get(flag) or r.get(flag):
                        h["recent"][flag] = True
        self.recents = [r for r in self.recents
                        if not (isinstance(r, dict) and r.get("path") in hidden)]
        self.base_url = None  # set in main(): what a click on a notification opens
        self.notify_mode = self._load_notify()

    @staticmethod
    def _clean_entry(entry, path):
        """A recents entry from a file, with the fields that the code reads
        in the types that it expects."""
        used = entry.get("last_used")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            used = 0
        return {**entry, "path": path, "last_used": used}

    def _save(self):
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(REGISTRY_FILE, "w") as f:
                json.dump(self.recents, f)
        except OSError:
            pass

    def touch(self, ws, register_remote=False):
        with self.lock:
            if self._hidden_entry(ws):
                return  # only an explicit action shows it again
            head = self.recents[0] if self.recents else None
            if head and head["path"] == ws and \
                    (not register_remote or head.get("remote_registered")) and \
                    time.time() - head["last_used"] < 60:
                return
            old = next((r for r in self.recents if r["path"] == ws), None)
            self.recents = [r for r in self.recents if r["path"] != ws]
            entry = {"path": ws, "last_used": time.time()}
            if old and old.get("fav"):
                entry["fav"] = True
            if register_remote or (old and old.get("remote_registered")):
                entry["remote_registered"] = True
            self.recents.insert(0, entry)
            del self.recents[24:]
            self._save()

    def set_favorite(self, ws, fav):
        names = self._names(ws)
        for _ in range(3):
            with self.lock:
                hidden = self._hidden_named(names)
                if hidden is None:
                    # in the lock section of that look: a hide between the
                    # two leaves the workspace in both lists
                    for r in self.recents:
                        if r["path"] == ws:
                            r["fav"] = bool(fav)
                            break
                    else:
                        self.recents.insert(
                            0, {"path": ws, "last_used": time.time(),
                                "fav": bool(fav)})
                    self._save()
                    return
                # a page with an old list: the saved entry takes the star
                recent = hidden.get("recent")
                if isinstance(recent, dict):
                    recent["fav"] = bool(fav)
                elif fav:
                    hidden["recent"] = {"path": hidden["path"],
                                        "last_used": time.time(), "fav": True}
                self._save_hidden()
            if not fav:
                return  # an unstar keeps it hidden
            if self.unhide(ws) is not None:
                return  # a star shows the workspace again
            # another request took it off the hidden list in between: the
            # next look finds it in the recents, or nowhere

    def stats(self, ws):
        """Build count, log size, and last build time, cached briefly."""
        now = time.time()
        cached = self.stats_cache.get(ws)
        if cached and now - cached[0] < 60:
            return cached[1]
        out = {"builds": 0, "log_size": 0, "last_build": None,
               "last_outcome": None}
        log_dir = os.path.join(ws, self.log_base)
        newest = newest_name = None
        try:
            for name in os.listdir(log_dir):
                if name.startswith("build_"):
                    out["builds"] += 1
                    t = parse_build_id_time(name)
                    if t and (newest is None or t > newest):
                        newest, newest_name = t, name
        except OSError:
            pass
        if newest_name:
            # the newest name, as in the run list, but its real start:
            # a container run names itself in its own time zone
            out["last_build"] = run_start_time(os.path.join(log_dir, newest_name))
            # only the outcome the monitor already cached: a cold
            # events.log pass per listed workspace costs too much here
            try:
                with open(os.path.join(log_dir, newest_name,
                                       BuildMonitor.OUTCOME_FILE)) as f:
                    info = json.load(f)
                if info.get("v") == BuildMonitor.OUTCOME_V:
                    out["last_outcome"] = info.get("outcome")
            except (OSError, ValueError, AttributeError):
                pass
        total = 0
        for dirpath, _dirnames, filenames in os.walk(log_dir):
            for fn in filenames:
                try:
                    total += os.stat(os.path.join(dirpath, fn)).st_size
                except OSError:
                    pass
        out["log_size"] = total
        self.stats_cache[ws] = (now, out)
        return out

    def monitor(self, ws, build=None, touch=True, register_remote=False):
        remote = None
        try:
            remote = parse_remote_workspace(ws)
            ws = remote.uri if remote else canonical_workspace(ws)
        except (OSError, ValueError, TypeError):
            return None
        if remote is None and not os.path.isdir(ws):
            return None
        if build and not BUILD_DIR_RE.fullmatch(build):
            return None
        key = (ws, build)
        live_key = (ws, None)
        with self.lock:
            idle = self._take_idle_pinned()
            mon = self.monitors.get(key)
            if remote:
                live = self.monitors.get(live_key)
                if live is None and register_remote:
                    try:
                        live = RemoteBuildMonitor(remote, self.log_base)
                    except (OSError, RemoteError):
                        pass
                    else:
                        self._start_monitor(live_key, live)
                if live is not None and mon is None:
                    mon = live if build is None else RemoteBuildMonitor(
                        remote, self.log_base, pin_build=build, mirror=live.mirror)
                    if build is not None:
                        self._start_monitor(key, mon)
            elif mon is None:
                mon = BuildMonitor(ws, self.log_base, pin_build=build)
                self._start_monitor(key, mon)
            if mon is not None and touch:
                mon.last_request = time.time()
        for old in idle:
            old.stop()
        if mon is not None and touch:
            self.touch(ws, register_remote=bool(remote and register_remote))
        return mon

    def _start_monitor(self, key, mon):
        ws, build = key
        if build is None:
            mon.on_prune = lambda deleted: self._auto_pruned(ws, deleted)
            mon.on_event = lambda kind, data: self._build_event(ws, kind, data)
        self.monitors[key] = mon
        threading.Thread(target=mon.run, daemon=True).start()

    PINNED_IDLE = 600  # seconds without a request before a pinned monitor stops

    def _take_idle_pinned(self):
        """Detach idle pinned monitors under self.lock for the caller to stop.
        A page of a hidden workspace starts its live monitor again: that
        monitor goes the same way when the page closes."""
        now = time.time()
        idle = []
        for key, mon in list(self.monitors.items()):
            pinned = key[1] is not None or self._hidden_entry(key[0])
            if pinned and now - mon.last_request > self.PINNED_IDLE:
                del self.monitors[key]
                idle.append(mon)
        return idle

    def _auto_pruned(self, ws, deleted):
        """After a monitor auto-prunes: mirror the manual-prune cleanup."""
        for name in deleted:
            self.drop_pinned(ws, name)
        self.stats_cache.pop(ws, None)

    def drop_pinned(self, ws, build):
        with self.lock:
            mon = self.monitors.pop((ws, build), None)
        if mon is not None:
            mon.stop()  # its scan thread ends on the next tick
        return mon is not None

    # -- hidden workspaces --------------------------------------------------
    # A hidden workspace leaves the recents and the scan finds, and keeps
    # its recents entry (star, remote registration) for the way back. A
    # page request does not unhide it, because an open tab of the
    # workspace asks every second. Only register, star, or unhide do.

    HIDDEN_MAX = 200

    @staticmethod
    def _hidden_file():
        return os.path.join(CACHE_DIR, "hidden.json")

    def _load_hidden(self):
        try:
            with open(self._hidden_file()) as f:
                hidden = json.load(f)
        except (OSError, ValueError):
            return []
        if not isinstance(hidden, list):
            return []
        out = []
        for h in hidden:
            if not (isinstance(h, dict) and isinstance(h.get("path"), str)):
                continue
            # the saved entry goes back into the recents at an unhide
            if isinstance(h.get("recent"), dict):
                h["recent"] = self._clean_entry(h["recent"], h["path"])
            else:
                h.pop("recent", None)
            out.append(h)
        return out

    def _save_hidden(self):
        # this file has the only copy of the star and the remote
        # registration of a hidden workspace: never leave half a file
        tmp = self._hidden_file() + ".tmp"
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(tmp, "w") as f:
                json.dump(self.hidden, f)
            os.replace(tmp, self._hidden_file())
        except OSError:
            pass

    def _hidden_entry(self, ws):
        """The hidden entry of a canonical path (a monitor's workspace)."""
        return next((h for h in self.hidden if h["path"] == ws), None)

    def _hidden_named(self, names):
        """The hidden entry of a path as a request gave it: names is its
        _names(), which the caller reads from the disk before the lock.
        The list names paths, not directories: a hidden directory that
        moves later and leaves a link is a new workspace."""
        return next((h for h in self.hidden if h["path"] in names), None)

    def hidden_paths(self):
        with self.lock:
            return {h["path"] for h in self.hidden}

    def is_hidden(self, ws):
        names = self._names(ws)
        with self.lock:
            return self._hidden_named(names) is not None

    @staticmethod
    def _dir_missing(path):
        """True for a local workspace whose directory is gone."""
        try:
            remote = parse_remote_workspace(path)
        except ValueError:
            return False
        return not remote and not os.path.isdir(path)

    @staticmethod
    def _names(ws):
        """The path as given and its canonical form: a recents entry keeps
        the path of the time when it was stored."""
        try:
            return {ws, canonical_workspace(ws)}
        except (OSError, ValueError, TypeError):
            return {ws}

    def hide(self, ws):
        """Move a workspace to the hidden list and stop its monitors.
        Returns the hidden path, or None for a path that is neither a
        recent workspace nor a directory."""
        names = self._names(ws)
        with self.lock:
            old = next((r for r in self.recents if r.get("path") in names), None)
            prev = self._hidden_named(names)
        # the file work runs outside the lock: a mount that hangs must not
        # stop every request
        if old is None and prev is not None:
            # hidden already (a double click, a page with an old list)
            path = prev["path"]
        else:
            # the canonical path, as a monitor names the workspace: a
            # recents entry can have an older path (a directory that
            # moved and left a link), and a page request must still
            # find the workspace hidden
            path = canonical_workspace(ws)
            if old:
                try:
                    path = canonical_workspace(old["path"])
                except ValueError:
                    path = old["path"]
            elif not (parse_remote_workspace(path) or os.path.isdir(path)):
                return None
        names.add(path)
        with self.lock:
            # the lists as they are now: the entry that this hide saves is
            # the recents entry, or the one that an earlier hide saved
            same = [r for r in self.recents if r.get("path") in names]
            old = same[0] if same else None
            if old is None:
                prev = self._hidden_named(names)
                old = prev.get("recent") if prev else None
            elif len(same) > 1:
                # two entries name one directory (it moved and left a
                # link): a star of either entry stays
                old = dict(old)
                for flag in ("fav", "remote_registered"):
                    if any(r.get(flag) for r in same):
                        old[flag] = True
            self.recents = [r for r in self.recents if r.get("path") not in names]
            self.hidden = [h for h in self.hidden if h["path"] not in names]
            entry = {"path": path, "hidden_at": time.time()}
            if isinstance(old, dict):
                entry["recent"] = {**old, "path": path}
            self.hidden.insert(0, entry)
            del self.hidden[self.HIDDEN_MAX:]
            keys = [k for k in self.monitors if k[0] in names]
            # pinned first: the live monitor of a remote owns the connection
            keys.sort(key=lambda k: k[1] is None)
            stopped = [self.monitors.pop(k) for k in keys]
            for name in names:
                self.stats_cache.pop(name, None)
            # the hidden list first: a crash between the two writes then
            # keeps the workspace in one of the lists
            self._save_hidden()
            self._save()
        if stopped:
            # a remote monitor can wait for its connection: not in the request
            threading.Thread(target=lambda: [m.stop() for m in stopped],
                             daemon=True).start()
        return path

    def unhide(self, ws, remove=False):
        """Take a workspace off the hidden list and put its recents entry
        back. Returns the entry of the hidden list, or None when the
        workspace is not hidden or the request does not fit its directory.

        A local workspace whose directory is gone stays hidden: the
        recents drop a missing workspace at once. A starred one goes
        back, because a starred workspace can show as missing. With
        remove, a missing workspace leaves the hidden list and nothing
        else changes (the entry says removed). remove is the user's
        click on Remove: the state of the disk alone never deletes."""
        names = self._names(ws)
        with self.lock:
            entry = self._hidden_named(names)
        if entry is None:
            return None
        missing = self._dir_missing(entry["path"])
        if remove and not missing:
            return None  # the directory is back: this is an unhide now
        with self.lock:
            if not any(h is entry for h in self.hidden):
                return None  # another request took it
            # the saved entry as it is now: a star can come after the first look
            recent = entry.get("recent")
            if not isinstance(recent, dict):
                recent = None
            if missing and not remove and not (recent and recent.get("fav")):
                return None
            self.hidden.remove(entry)
            if remove:
                self._save_hidden()
                return {**entry, "removed": True}
            if recent and not any(r.get("path") == entry["path"] for r in self.recents):
                # at the front: at its old place, a full list cuts it at once
                self.recents.insert(0, self._clean_entry(recent, entry["path"]))
                del self.recents[24:]
            self._save()
            self._save_hidden()
        if recent and not missing:
            if recent.get("remote_registered"):
                self.monitor(entry["path"], touch=False, register_remote=True)
            elif self.watching():
                self.monitor(entry["path"], touch=False)  # as watch_recents does
        return entry

    def register(self, ws):
        """An explicit request for a workspace (the CLI, the picker): it
        shows a hidden workspace again, once the workspace checks out."""
        mon = self.monitor(ws, touch=False, register_remote=True)
        if mon is None:
            return None
        self.unhide(ws)
        mon.last_request = time.time()
        remote = parse_remote_workspace(mon.workspace_id)
        self.touch(mon.workspace_id, register_remote=bool(remote))
        return mon

    # -- desktop notifications from the server ----------------------------
    # A page on this machine hands its bell to the server (notify.js), so
    # that the notifications come also with no page open. None: no page
    # chose yet.

    @staticmethod
    def _notify_file():
        return os.path.join(CACHE_DIR, "notify.json")

    def _load_notify(self):
        try:
            with open(self._notify_file()) as f:
                mode = json.load(f).get("mode")
        except (OSError, ValueError, AttributeError):
            return None
        return mode if mode in NOTIFY_MODES else None

    def set_notify_mode(self, mode):
        if mode not in NOTIFY_MODES:
            return False
        self.notify_mode = mode
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(self._notify_file(), "w") as f:
                json.dump({"mode": mode}, f)
        except OSError:
            pass
        if self.notifying():
            self.watch_recents()
        return True

    def notifying(self):
        return self.notify_mode in ("on", "sound")

    def watching(self):
        """True when the server watches the recents with no page open: to
        auto-prune them, to run the [notify] command, and to notify."""
        return bool((CONFIG.auto_prune_keep and CONFIG.auto_prune_keep >= 1)
                    or CONFIG.notify_command or self.notifying())

    def restore_remote_workspaces(self):
        for entry in list(self.recents):
            if entry.get("remote_registered"):
                self.monitor(entry.get("path"), touch=False, register_remote=True)

    def watch_recents(self):
        """Watch every recent workspace, also with no page open: auto-prune,
        the [notify] command, and the desktop notifications need it."""
        for entry in list(self.recents):
            path = entry.get("path", "")
            if path:
                self.monitor(path, touch=False)

    def _build_event(self, ws, kind, data):
        if not self.notifying() or not notify.available():
            return
        with self.lock:
            if self._hidden_entry(ws):
                return
        name = os.path.basename(ws) or "colcon"
        if kind == "failed":
            title, body = f"✗ {data['name']} failed", f"the first failure in {name}"
        else:
            c, total = data["counts"], data["total"]
            if not total:
                return
            if c.get("failed"):
                title, body = f"✗ {name}: build failed", f"{c['failed']} of {total} packages failed"
            elif c.get("done", 0) == total:
                mins, secs = divmod(int(round(data["elapsed"] or 0)), 60)
                took = f"{mins}m {secs}s" if mins else f"{secs}s"
                title, body = f"✓ {name}: build complete", f"{total} packages in {took}"
            else:
                title = f"◌ {name}: build stopped"
                body = f"{c.get('done', 0)}/{total} done, {c.get('aborted', 0)} aborted"
        url = self.base_url and self.base_url + "?ws=" + quote(ws, safe="")
        notify.send(title, body, urgent=title.startswith("✗"),
                    on_click=(lambda: browser.open_dashboard(url)) if url else None)

    def test_notify(self):
        return notify.send("Colcon Dashboard", "Notifications work.",
                           on_click=(lambda: browser.open_dashboard(self.base_url))
                           if self.base_url else None)

    def busy(self, grace):
        """True while a restart would cut off work: an AI analysis runs,
        or a watched build runs or wrote its log less than grace seconds
        ago. The notification, the [notify] command, and the prune run
        right after the end of a build."""
        with self.lock:
            monitors = list(self.monitors.values())
        for mon in monitors:
            with mon.lock:
                analyses = list(mon.analyses.values())
            if any(a.running for a in analyses):
                return True
        now = time.time()
        for w in self.live():
            if w["active"]:
                return True
            if not w["build_id"]:
                continue
            if parse_remote_workspace(w["path"]):
                continue
            log = os.path.join(w["path"], self.log_base, w["build_id"], "events.log")
            try:
                if now - os.stat(log).st_mtime < grace:
                    return True
            except OSError:
                pass
        return False

    def live(self):
        """The watched workspaces and their builds, cheap enough for the
        tray to ask every few seconds (overview() reads the log sizes)."""
        with self.lock:
            monitors = [(k[0], m) for k, m in self.monitors.items() if k[1] is None]
        out = []
        for ws, mon in monitors:
            try:
                with mon.lock:
                    state = json.loads(mon.state_json)
            except ValueError:
                continue
            counts = state.get("counts") or {}
            out.append({"path": ws, "build_id": state.get("build_id"),
                        "active": bool(state.get("active")), "total": state.get("total") or 0,
                        "done": counts.get("done", 0), "failed": counts.get("failed", 0)})
        out.sort(key=lambda e: (not e["active"], e["path"]))
        return out

    def last_workspace(self):
        """The most recently viewed workspace that still exists, or None.
        Every page request with a workspace moves it to the front."""
        with self.lock:
            recents = list(self.recents)
            monitors = self.monitors.copy()
        for entry in recents:
            path = entry.get("path", "")
            try:
                remote = parse_remote_workspace(path)
            except ValueError:
                continue
            if ((remote and (remote.uri, None) in monitors)
                    or (not remote and os.path.isdir(path))):
                return entry["path"]
        return None

    def _drop_missing(self):
        """A recent local workspace whose directory is gone leaves the
        list. Opening it again, or a scan that finds it, brings it back.
        A starred one stays, as missing, and so do the hidden entries:
        they are the user's choice, and a drive can come back."""
        with self.lock:
            paths = [r.get("path") for r in self.recents
                     if isinstance(r, dict) and not r.get("fav")]
        missing = set()
        for path in paths:
            if not isinstance(path, str):
                continue
            try:
                remote = parse_remote_workspace(path)
            except ValueError:
                continue
            if not remote and not os.path.isdir(path):
                missing.add(path)
        if not missing:
            return
        with self.lock:
            # the star again: a request can star it after the first look
            missing = {r.get("path") for r in self.recents
                       if isinstance(r, dict) and r.get("path") in missing
                       and not r.get("fav")}
            if not missing:
                return
            self.recents = [r for r in self.recents
                            if not (isinstance(r, dict) and r.get("path") in missing)]
            stopped = [self.monitors.pop(k) for k in list(self.monitors) if k[0] in missing]
            for path in missing:
                self.stats_cache.pop(path, None)
            self._save()
        for mon in stopped:
            mon.stop()

    def overview(self):
        self._drop_missing()
        with self.lock:
            recents = [dict(r) for r in self.recents]
            hidden = list(self.hidden)
            monitors = dict(self.monitors)
        out = []
        for r in recents:
            try:
                remote = parse_remote_workspace(r["path"])
            except ValueError:
                remote = None
            entry = {"path": r["path"], "last_used": r.get("last_used"),
                     "fav": bool(r.get("fav")),
                     "exists": True if remote else os.path.isdir(r["path"])}
            if remote:
                entry["remote"] = {
                    "scheme": remote.scheme, "host": remote.host,
                    "container": remote.container, "path": remote.path,
                }
                entry["registered"] = (remote.uri, None) in monitors
            elif entry["exists"]:
                entry.update(self.stats(r["path"]))
            mon = monitors.get((r["path"], None))
            if mon is not None:
                try:
                    with mon.lock:
                        state = json.loads(mon.state_json)
                    entry["build_id"] = state.get("build_id")
                    entry["active"] = state.get("active")
                    entry["done"] = (state.get("counts") or {}).get("done")
                    entry["total"] = state.get("total")
                except ValueError:
                    pass
            out.append(entry)
        # building right now first, then favorites, then the recently used
        out.sort(key=lambda e: (not e.get("active"), not e["fav"],
                                -(e.get("last_used") or 0)))
        return {"workspaces": out, "hidden": [self._hidden_info(h) for h in hidden]}

    @staticmethod
    def _hidden_info(h):
        try:
            remote = parse_remote_workspace(h["path"])
        except ValueError:
            remote = None
        recent = h.get("recent") if isinstance(h.get("recent"), dict) else {}
        info = {"path": h["path"], "hidden_at": h.get("hidden_at"),
                "fav": bool(recent.get("fav")),
                "exists": True if remote else os.path.isdir(h["path"])}
        if remote:
            info["remote"] = {"scheme": remote.scheme, "host": remote.host,
                              "container": remote.container, "path": remote.path}
        return info


PYPI_URL = "https://pypi.org/pypi/colcon-dashboard/json"
DEB_PACKAGE = "python3-colcon-dashboard"
DEB_DIR = "/usr/lib/python3/dist-packages"
PKG_DIR = os.path.dirname(os.path.abspath(__file__))
# seconds between checks: PyPI is a network request, and apt-cache only
# reads the package lists that apt refreshes by itself
UPDATE_INTERVAL = {"pypi": 86400, "apt": 3600}
UPGRADE_COMMAND = {
    "apt": f"sudo apt install --only-upgrade {DEB_PACKAGE}",
    "pipx": "pipx upgrade colcon-dashboard",
    # the pip of this Python: a venv install is not on PATH, and the
    # system pip refuses or installs into ~/.local instead
    "pip": "%s -m pip install --upgrade colcon-dashboard"
           % shlex.quote(sys.executable or "python3"),
}
_update_thread = None


def install_source():
    """How this copy was installed: "apt" (the deb package), "pipx", or
    "pip" (pip, a venv, or a source checkout)."""
    if os.path.realpath(PKG_DIR).startswith(DEB_DIR + os.sep):
        return "apt"
    if f"{os.sep}pipx{os.sep}venvs{os.sep}" in sys.prefix + os.sep:
        return "pipx"
    return "pip"


def update_check_on():
    """check_updates from config.ini. When it is unset, the deb package
    checks and other installs do not: apt-cache sends nothing over the
    network, and a PyPI request does."""
    if CONFIG.check_updates is not None:
        return CONFIG.check_updates
    return install_source() == "apt"


def _ver_key(version):
    nums = [int(x) for x in re.findall(r"\d+", version or "")[:3]]
    return tuple(nums + [0] * (3 - len(nums)))


def _upstream(deb_version):
    """0.11.2 from the deb version 0.11.2ppa1~ubuntu24.04.1; None from
    "(none)", the answer of apt-cache for an unknown package."""
    m = re.match(r"(?:\d+:)?(\d+(?:\.\d+)*)", deb_version or "")
    return m.group(1) if m else None


def _apt_candidate():
    """The version that an apt upgrade installs, from the local package
    lists. LC_ALL=C, because apt-cache translates the field names."""
    try:
        out = subprocess.run(
            ["apt-cache", "policy", DEB_PACKAGE], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=dict(os.environ, LC_ALL="C"), timeout=30, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(rb"^\s*Candidate:\s*(\S+)", out, re.M)
    return _upstream(m.group(1).decode("ascii", "replace")) if m else None


def _disk_version():
    """__version__ of the files on disk. An upgrade replaces them under
    a running server, and the server keeps the old code until it
    restarts."""
    try:
        with open(os.path.join(PKG_DIR, "__init__.py")) as f:
            m = re.search(r"""__version__\s*=\s*["']([^"']+)""", f.read())
    except OSError:
        return None
    return m.group(1) if m else None


def _read_update():
    try:
        with open(os.path.join(CACHE_DIR, "update.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _check_update_now(source):
    """Ask apt or PyPI for the newest version and cache the answer.
    Returns the answer, or None when the check failed."""
    data = {"checked_at": time.time(), "source": source}
    latest = None
    if source == "apt":
        latest = _apt_candidate()
    else:
        try:
            with urllib.request.urlopen(PYPI_URL, timeout=6) as r:
                latest = json.load(r)["info"]["version"]
        except (OSError, ValueError, KeyError):
            pass
    fresh = latest
    if latest is None:
        old = _read_update()  # keep a stale answer over none
        if old and old.get("source", "pypi") == source:
            latest = old.get("latest")
    if latest:
        data["latest"] = latest
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(os.path.join(CACHE_DIR, "update.json"), "w") as f:
            json.dump(data, f)
    except OSError:
        pass
    return fresh


def _update_source():
    """The install kind, and where its updates come from: the deb
    package asks apt, other installs ask PyPI."""
    install = install_source()
    return install, "apt" if install == "apt" else "pypi"


def _cached_update(source):
    data = _read_update()
    if data and data.get("source", "pypi") != source:
        return None  # the install changed: the old answer does not apply
    return data


UPGRADE_LOOK = 30  # seconds between looks at the files on disk
UPGRADE_GRACE = 120  # seconds after the end of a build without a restart
_upgrade = {"seen": None, "error": None}


def auto_restart_on():
    """auto_restart from config.ini: on unless the user turned it off."""
    return CONFIG.auto_restart is not False


def _pkg_stamp():
    """The file count, the total size, and the newest mtime of the
    package files. An upgrade that still writes files changes it."""
    count = size = newest = 0
    for root, dirs, files in os.walk(PKG_DIR):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            try:
                st = os.stat(os.path.join(root, name))
            except OSError:
                continue
            count += 1
            size += st.st_size
            newest = max(newest, st.st_mtime)
    return count, size, newest


def _new_code_loads(version):
    """(True, None) when a fresh Python imports the server code of
    version, else (False, the reason). A restart into a half-written or
    broken install would end the server for good."""
    code = ("import colcon_dashboard.cli, colcon_dashboard; "
            "print(colcon_dashboard.__version__)")
    try:
        r = subprocess.run([sys.executable, "-c", code],
                           stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    if r.returncode != 0:
        lines = r.stderr.strip().splitlines()
        return False, lines[-1] if lines else "exit code %d" % r.returncode
    loaded = r.stdout.strip()
    if loaded != version:
        return False, "it loads version %s" % loaded
    return True, None


def upgrade_ready(registry):
    """One look at the files on disk: True when the server can restart
    into the newer version that an upgrade put there.

    Two looks in a row must see the same files, so that the upgrade is
    done. The server must not be busy (Registry.busy): the end of a build
    still gets its notification and its prune, and an AI analysis keeps
    its answer. Then a fresh Python must load the new code."""
    disk = _disk_version()
    if not disk or _ver_key(disk) <= _ver_key(__version__):
        _upgrade["seen"] = None
        return False
    stamp = (disk, _pkg_stamp())
    if stamp != _upgrade["seen"]:
        _upgrade["seen"] = stamp  # the upgrade can still write files
        return False
    if registry.busy(UPGRADE_GRACE):
        return False
    ok, err = _new_code_loads(disk)
    if not ok:
        if err != _upgrade["error"]:
            print(f"auto restart: version {disk} does not load: {err}",
                  file=sys.stderr, flush=True)
        _upgrade["error"] = err
        _upgrade["seen"] = None  # look again: a fix can follow
        return False
    _upgrade["error"] = None
    return True


def watch_upgrade(registry, restart, look=UPGRADE_LOOK):
    """Call restart once an upgrade is ready (upgrade_ready). An
    upgrade replaces the files under this process, and the pages that it
    serves then come from the new version: a restart makes the server
    match them again. Runs in a daemon thread."""
    while True:
        time.sleep(look)
        try:
            ready = upgrade_ready(registry)
        except Exception as e:  # the watch must never stop the server
            print(f"auto restart: {e}", file=sys.stderr, flush=True)
            continue
        if ready:
            print(f"auto restart: version {_disk_version()} is installed,"
                  " restarting", file=sys.stderr, flush=True)
            restart()
            return


def _auto_restarts():
    """True when this server restarts by itself into a newer version."""
    return auto_restart_on() and not _upgrade["error"]


def update_status():
    """The note for the workspace picker, or None.

    kind "restart": an upgrade replaced the files on disk, and this
    server still runs the old code. kind "upgrade": a newer version is
    out. The deb package asks apt, so the note appears only when apt can
    install the version. Other installs ask PyPI. The check runs in the
    background at most once per UPDATE_INTERVAL: no request waits on it.
    """
    global _update_thread
    disk = _disk_version()
    if disk and _ver_key(disk) > _ver_key(__version__):
        return {"kind": "restart", "latest": disk, "current": __version__,
                "auto": _auto_restarts()}
    if not update_check_on():
        return None
    install, source = _update_source()
    data = _cached_update(source)
    stale = data is None \
        or time.time() - data.get("checked_at", 0) > UPDATE_INTERVAL[source]
    if stale and (_update_thread is None or not _update_thread.is_alive()):
        _update_thread = threading.Thread(target=_check_update_now,
                                          args=(source,), daemon=True)
        _update_thread.start()
    latest = (data or {}).get("latest")
    if latest and _ver_key(latest) > _ver_key(__version__):
        return {"kind": "upgrade", "latest": latest, "current": __version__,
                "source": source, "command": UPGRADE_COMMAND[install]}
    return None


def update_info():
    """The version state for the About section of the settings: the
    newest version from the last check, the time of that check, and the
    command that upgrades this install. "installed" is a newer version
    that an upgrade put on disk while this server runs."""
    install, source = _update_source()
    data = _cached_update(source) or {}
    latest = data.get("latest")
    disk = _disk_version()
    return {
        "current": __version__,
        "installed": disk if disk and _ver_key(disk) > _ver_key(__version__) else None,
        "auto_restart": _auto_restarts(),
        "latest": latest,
        "newer": bool(latest) and _ver_key(latest) > _ver_key(__version__),
        "checked_at": data.get("checked_at"),
        "auto": update_check_on(),
        "source": source,
        "command": UPGRADE_COMMAND[install],
    }


def check_update():
    """Check for a newer version now, because the user clicked "Check
    now". This also runs when check_updates is off: the click asks for
    the one request."""
    ok = _check_update_now(_update_source()[1]) is not None
    return dict(update_info(), ok=ok)


SCAN_PRUNE = {"node_modules", "__pycache__", "build", "install", "log",
              "src", "snap", "Downloads", "Pictures", "Music", "Videos"}


def looks_like_workspace(d, names=None):
    """True for a directory that looks like a colcon workspace. names is
    its listing, when the caller has it."""
    if names is None:
        try:
            names = set(os.listdir(d))
        except OSError:
            return False
    if "log" not in names and "build" not in names:
        return False
    has_build_logs = False
    try:
        has_build_logs = any(
            n == "latest_build" or n.startswith("build_")
            for n in os.listdir(os.path.join(d, "log")))
    except OSError:
        pass
    return has_build_logs or ("src" in names and "install" in names)


def discover_workspaces(root=None, max_depth=4):
    """Directories under root that look like colcon workspaces."""
    root = root or os.path.expanduser("~")
    found = []

    def walk(d, depth):
        try:
            names = set(os.listdir(d))
        except OSError:
            return
        if looks_like_workspace(d, names):
            found.append(d)
            return  # a workspace does not nest more workspaces
        if depth >= max_depth:
            return
        for n in sorted(names):
            if n.startswith(".") or n in SCAN_PRUNE:
                continue
            p = os.path.join(d, n)
            if os.path.isdir(p) and not os.path.islink(p):
                walk(p, depth + 1)

    walk(root, 0)
    return found


def discover_all(extra_roots=(), home=True):
    """discover_workspaces over extra_roots, and over the home directory
    when home is true (the user allowed it: config scan_home).

    Overlapping roots find a workspace twice; keep its first find.
    """
    found, seen = [], set()
    roots = [os.path.expanduser("~")] if home else []
    for root in [*roots, *extra_roots]:
        for d in discover_workspaces(root):
            real = os.path.realpath(d)
            if real not in seen:
                seen.add(real)
                found.append(d)
    return found
