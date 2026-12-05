"""Remote workspace URIs, SSH transport, and a sparse local mirror."""

from dataclasses import dataclass
import hashlib
import ipaddress
import json
import os
import posixpath
import re
import select
import shlex
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import time
from urllib.parse import quote, unquote, urlsplit

from .events import BUILD_DIR_RE, parse_build_id_time
from .monitor import LOG_FILES, BuildMonitor
from .packages import PackageIndex, find_run_root, split_foreign


REMOTE_SCHEMES = ("ssh", "docker+ssh")
AGENT_TIMEOUT = 30
AGENT_READY = b"\nCOLCON_DASHBOARD_AGENT_1\n"
FRAME_LIMIT = 32 * 1024 * 1024


class RemoteError(RuntimeError):
    pass


@dataclass(frozen=True)
class RemoteWorkspace:
    scheme: str
    host: str
    path: str
    user: str = None
    port: int = None
    container: str = None

    @property
    def target(self):
        return (self.user + "@" if self.user else "") + self.host

    @property
    def uri(self):
        host = self.host
        if ":" in host and not host.startswith("["):
            host = "[" + host + "]"
        netloc = (quote(self.user, safe="") + "@" if self.user else "") + host
        if self.port:
            netloc += ":" + str(self.port)
        if self.container:
            path = "/" + quote(self.container, safe="") + quote(self.path, safe="/")
        else:
            path = quote(self.path, safe="/")
        return self.scheme + "://" + netloc + path

    @property
    def label(self):
        where = self.target
        if self.container:
            where += "/" + self.container
        return where + ":" + self.path


def parse_remote_workspace(value):
    """Parse and canonicalize a remote workspace URI, or return None."""
    if not isinstance(value, str) or "://" not in value:
        return None
    scheme = value.partition("://")[0].lower()
    if scheme not in REMOTE_SCHEMES:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("invalid control character in remote workspace URI")
    parsed = urlsplit(value)
    if parsed.password is not None:
        raise ValueError("passwords are not allowed in remote workspace URIs")
    if parsed.query or parsed.fragment:
        raise ValueError("remote workspace URIs cannot contain a query or fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid SSH port") from exc
    if port == 0:
        raise ValueError("invalid SSH port")
    host = parsed.hostname
    if not host:
        raise ValueError("remote workspace URI has no SSH host")
    user = unquote(parsed.username) if parsed.username else None
    if ":" in host:
        if "%" in host:
            raise ValueError("invalid SSH host")
        ipaddress.IPv6Address(host)
    elif not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", host):
        raise ValueError("invalid SSH host")
    if user and (user.startswith("-") or not re.fullmatch(
            r"[A-Za-z0-9_.-]+", user)):
        raise ValueError("invalid SSH user")
    raw_path = unquote(parsed.path)
    if not raw_path.startswith("/"):
        raise ValueError("remote workspace path must be absolute")
    container = None
    path = raw_path
    if parsed.scheme == "docker+ssh":
        parts = raw_path.split("/")
        if len(parts) < 3 or not parts[1]:
            raise ValueError(
                "Docker URI must be docker+ssh://host/container/absolute/path")
        container = parts[1]
        path = "/" + "/".join(parts[2:])
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container):
            raise ValueError("invalid Docker container name")
    if "\x00" in path or "\r" in path or "\n" in path:
        raise ValueError("invalid remote workspace path")
    path = posixpath.normpath("/" + path.lstrip("/"))
    if not path.startswith("/"):
        raise ValueError("remote workspace path must be absolute")
    return RemoteWorkspace(parsed.scheme, host, path, user, port, container)


def canonical_workspace(value):
    remote = parse_remote_workspace(value)
    return remote.uri if remote else os.path.realpath(os.path.expanduser(value))


class SSHAgent:
    """One serialized request stream to an in-memory remote agent."""

    BOOTSTRAP = (
        "import sys; n=int(sys.stdin.buffer.readline()); "
        "s=sys.stdin.buffer.read(n); exec(compile(s,'<colcon-dashboard-agent>','exec'))"
    )

    def __init__(self, workspace, timeout=AGENT_TIMEOUT, command=None):
        self.workspace = workspace
        self.timeout = timeout
        self.command = command
        self.process = None
        self.lock = threading.Lock()
        self.request_id = 0
        self.last_error = None
        self.retry_at = 0
        self.backoff = 1
        self.closed = False  # after shutdown(): never connect again
        self._stdout = bytearray()
        self._stderr = b""

    def _agent_source(self):
        path = os.path.join(os.path.dirname(__file__), "remote_agent.py")
        with open(path, "rb") as f:
            return f.read()

    def _argv(self):
        if self.command:
            return list(self.command)
        if shutil.which("ssh") is None:
            raise RemoteError("OpenSSH client not found: install the ssh command")
        ws = self.workspace
        argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3"]
        if ws.port:
            argv += ["-p", str(ws.port)]
        argv.append(ws.target)
        remote = ["python3", "-u", "-c", self.BOOTSTRAP]
        if ws.container:
            remote = ["docker", "exec", "-i", ws.container, *remote]
        # OpenSSH passes one command string to the remote user's shell.
        argv.append(shlex.join(remote))
        return argv

    def _start(self):
        self.close()
        self._stdout.clear()
        self._stderr = b""
        self.process = subprocess.Popen(
            self._argv(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0)
        os.set_blocking(self.process.stdin.fileno(), False)
        deadline = time.monotonic() + self.timeout
        source = self._agent_source()
        self._write(str(len(source)).encode() + b"\n" + source, deadline)
        while True:
            start = self._stdout.find(AGENT_READY)
            if start >= 0:
                del self._stdout[:start + len(AGENT_READY)]
                break
            if len(self._stdout) >= len(AGENT_READY):
                del self._stdout[:1 - len(AGENT_READY)]
            self._receive(deadline)
        self._request_unlocked("init", root=self.workspace.path)
        self.last_error = None
        self.backoff = 1

    def _failed(self, message):
        self.close()
        detail = self._stderr.decode("utf-8", "replace").strip()
        self.last_error = f"{message}: {detail}" if detail else message
        self.retry_at = time.monotonic() + self.backoff
        self.backoff = min(30, self.backoff * 2)

    def _wait(self, readers, writers, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RemoteError("remote operation timed out")
        stderr = self.process.stderr
        if not stderr.closed:
            readers = [*readers, stderr]
        ready, writable, _ = select.select(readers, writers, [], remaining)
        if not ready and not writable:
            raise RemoteError("remote operation timed out")
        if stderr in ready:
            chunk = os.read(stderr.fileno(), 65536)
            if chunk:
                self._stderr = (self._stderr + chunk)[-4096:]
            else:
                stderr.close()
            ready.remove(stderr)
        return ready, writable

    def _write(self, data, deadline):
        remaining = memoryview(data)
        stdin = self.process.stdin
        while remaining:
            _, writable = self._wait([], [stdin], deadline)
            if writable:
                try:
                    written = os.write(stdin.fileno(), remaining)
                except BlockingIOError:
                    continue
                remaining = remaining[written:]

    def _receive(self, deadline):
        stdout = self.process.stdout
        while True:
            ready, _ = self._wait([stdout], [], deadline)
            if ready:
                chunk = os.read(stdout.fileno(), 65536)
                if not chunk:
                    raise RemoteError("SSH connection closed")
                self._stdout.extend(chunk)
                return

    def _read_exact(self, size, deadline):
        while len(self._stdout) < size:
            self._receive(deadline)
        data = bytes(self._stdout[:size])
        del self._stdout[:size]
        return data

    def _request_unlocked(self, op, **params):
        self.request_id += 1
        request = {"id": self.request_id, "op": op, **params}
        deadline = time.monotonic() + self.timeout
        self._write(json.dumps(request, separators=(",", ":")).encode() + b"\n",
                    deadline)
        size, = struct.unpack("!I", self._read_exact(4, deadline))
        if not 0 < size <= FRAME_LIMIT:
            raise RemoteError("invalid remote response length")
        response = json.loads(self._read_exact(size, deadline))
        if not isinstance(response, dict) or response.get("id") != self.request_id:
            raise RemoteError("remote protocol response mismatch")
        size = response.get("data_length", 0)
        limit = min(FRAME_LIMIT, params.get("limit", 0)) if op == "read" else 0
        if type(size) is not int or not 0 <= size <= limit:
            raise RemoteError("invalid remote file length")
        data = self._read_exact(size, deadline)
        if not response.get("ok"):
            raise RemoteError(response.get("error") or "remote operation failed")
        return response.get("result"), data

    def request(self, op, **params):
        with self.lock:
            if self.closed:
                raise RemoteError("the remote workspace was closed")
            if time.monotonic() < self.retry_at:
                raise RemoteError(self.last_error or "SSH reconnect pending")
            try:
                if not self.process or self.process.poll() is not None:
                    self._start()
                return self._request_unlocked(op, **params)
            except (OSError, ValueError, subprocess.SubprocessError, RemoteError) as exc:
                self._failed(str(exc))
                raise RemoteError(self.last_error) from exc

    def close(self):
        process, self.process = self.process, None
        if not process:
            return
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                stream.close()
            except (OSError, AttributeError):
                pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def shutdown(self):
        with self.lock:
            self.closed = True
            self.close()


class RemoteMirror:
    """Small local tree containing only files needed by existing parsers."""

    LINKS = ("latest_build", "latest_test")
    RUN_FILES = ("events.log", "logger_all.log")
    TEST_CACHE = ".test-results"

    def __init__(self, workspace, log_base="log", cache_root=None, command=None):
        self.workspace = workspace
        key = hashlib.sha256(workspace.uri.encode()).hexdigest()[:20]
        base = cache_root or os.path.join(os.path.expanduser("~"), ".cache",
                                          "colcon-dashboard", "remotes")
        # Previous versions allowed remote manifests to create arbitrary links.
        self.root = os.path.join(os.path.realpath(base), key, "workspace-v2")
        self.log_base = posixpath.normpath(log_base)
        self._parts(self.log_base)
        if self.log_base.split("/")[0] == self.TEST_CACHE:
            raise RemoteError("log base conflicts with the remote test cache")
        self._cache_path(self.log_base)
        os.makedirs(self.root, exist_ok=True)
        self.agent = SSHAgent(workspace, command=command)
        self.lock = threading.Lock()
        self._package_lock = threading.RLock()
        self._run_locks = {}
        self.runs = None
        self.latest = {}
        self._clock_offset = None

    @staticmethod
    def _parts(rel):
        if not isinstance(rel, str) or "\x00" in rel:
            raise RemoteError("invalid remote relative path")
        parts = tuple(rel.split("/"))
        if any(part in ("", ".", "..") for part in parts):
            raise RemoteError("invalid remote relative path")
        return parts

    def _cache_path(self, rel):
        path = os.path.join(self.root, *self._parts(rel))
        # Also rejects symlinks already present at the destination itself.
        if os.path.realpath(path) != path:
            raise RemoteError("symlink in remote cache path")
        return path

    def _run_path(self, name):
        if not isinstance(name, str) or not BUILD_DIR_RE.fullmatch(name):
            raise RemoteError("invalid remote run name")
        return posixpath.join(self.log_base, name)

    def run_dir(self, name):
        return self._cache_path(self._run_path(name))

    def test_dir(self, name):
        return self._cache_path(posixpath.join(self.TEST_CACHE, name))

    def _run_lock(self, name):
        with self.lock:
            return self._run_locks.setdefault(name, threading.RLock())

    def _download(self, rel, file, size, offset=0):
        while offset < size:
            result, data = self.read(rel, offset, min(512 * 1024, size - offset))
            if result.get("missing") or not data:
                raise RemoteError("short remote read: " + rel)
            file.write(data)
            offset += len(data)

    def _sync_entry(self, entry, mtime_offset, content, local_rel=None):
        rel, size, mtime = entry.get("path"), entry.get("size"), entry.get("mtime")
        if (type(size) is not int or not 0 <= size < 2 ** 63
                or type(mtime) not in (int, float) or not -1e12 < mtime < 1e12):
            raise RemoteError("invalid remote file metadata")
        mtime += mtime_offset
        if content and posixpath.basename(rel).endswith(".xml") and size > FRAME_LIMIT:
            raise RemoteError("remote XML file is too large")
        local_rel = local_rel or rel
        local = self._cache_path(local_rel)
        parent = os.path.dirname(local)
        os.makedirs(parent, exist_ok=True)
        try:
            st = os.lstat(local)
        except FileNotFoundError:
            st = None
        if st and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1):
            raise RemoteError("irregular file in remote cache")
        same_size = st is not None and st.st_size == size
        if same_size and abs(st.st_mtime - mtime) < 0.001:
            return
        appendable = posixpath.basename(rel) in self.RUN_FILES
        if content and appendable and st and 0 < st.st_size < size:
            with open(self._cache_path(local_rel), "ab") as file:
                self._download(rel, file, size, st.st_size)
        elif content or not same_size:
            with tempfile.NamedTemporaryFile(dir=parent, delete=False) as file:
                tmp = file.name
                try:
                    if content:
                        self._download(rel, file, size)
                    else:
                        file.truncate(size)
                    file.close()
                    os.replace(tmp, self._cache_path(local_rel))
                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
        os.utime(self._cache_path(local_rel), (mtime, mtime))

    def _walk(self, roots, **options):
        result, _ = self.agent.request("walk", roots=roots, **options)
        if not isinstance(result, dict) or not isinstance(result.get("files"), list):
            raise RemoteError("invalid remote file list")
        now = result.get("time")
        if type(now) not in (int, float) or not -1e12 < now < 1e12:
            raise RemoteError("invalid remote clock")
        offset = time.time() - now
        with self.lock:
            if self._clock_offset is None or abs(self._clock_offset - offset) > 2:
                self._clock_offset = offset
            offset = self._clock_offset
        if any(not isinstance(entry, dict) for entry in result["files"]):
            raise RemoteError("invalid remote file entry")
        return result["files"], offset

    def refresh_runs(self):
        with self.lock:
            result, _ = self.agent.request("list", path=self.log_base, links=self.LINKS)
            if (not isinstance(result, dict)
                    or not isinstance(result.get("directories"), list)
                    or not isinstance(result.get("links"), dict)):
                raise RemoteError("invalid remote run list")
            names = frozenset(name for name in result["directories"]
                              if isinstance(name, str) and BUILD_DIR_RE.fullmatch(name))
            log = self._cache_path(self.log_base)
            os.makedirs(log, exist_ok=True)
            latest = {}
            for link in self.LINKS:
                target = result["links"].get(link)
                path = os.path.join(log, link)
                if isinstance(target, str) and target in names:
                    self.run_dir(target)
                    latest[link] = target
                    if os.path.islink(path) and os.readlink(path) == target:
                        continue
                    if os.path.lexists(path):
                        os.unlink(path)
                    os.symlink(target, path)
                elif os.path.islink(path):
                    os.unlink(path)
            changed = self.runs != names
            self.runs, self.latest = names, latest
        if changed:
            for name in os.listdir(log):
                if BUILD_DIR_RE.fullmatch(name) and name not in names:
                    lock = self._run_lock(name)
                    if lock.acquire(blocking=False):
                        try:
                            if name not in self.runs:
                                shutil.rmtree(self.run_dir(name), ignore_errors=True)
                        finally:
                            lock.release()

    def sync_run(self, name, details=True):
        rel = self._run_path(name)
        prefix = self._parts(rel)
        with self._run_lock(name):
            if name not in (self.runs or ()):
                return False
            os.makedirs(self.run_dir(name), exist_ok=True)
            entries, offset = self._walk(
                [rel] if details else [], names=list(LOG_FILES.values()),
                paths=[posixpath.join(rel, f) for f in self.RUN_FILES],
                min_depth=len(prefix) + 1, max_depth=len(prefix) + 1)
            for entry in entries:
                parts = self._parts(entry.get("path"))
                tail = parts[len(prefix):]
                content = len(tail) == 1 and tail[0] in self.RUN_FILES
                package_log = details and len(tail) == 2 and tail[1] in LOG_FILES.values()
                if parts[:len(prefix)] != prefix or not (content or package_log):
                    raise RemoteError("unexpected path in remote run")
                self._sync_entry(entry, offset, content)
        return True

    def relative_path(self, path, run_root=None):
        if not isinstance(path, str):
            return None
        path = posixpath.normpath(path)
        if path.startswith("/"):
            for root in filter(None, (self.workspace.path, run_root)):
                root = root.rstrip("/")
                if path == root or path.startswith(root + "/"):
                    path = path[len(root):].lstrip("/") or "."
                    break
            else:
                return None
        if path == ".":
            return path
        try:
            self._parts(path)
        except RemoteError:
            return None
        return path

    def sync_packages(self, base_paths):
        base_paths = [base for base in base_paths if isinstance(base, str)]
        candidates = set()
        for base in base_paths:
            if posixpath.isabs(base) and self.relative_path(base) is None:
                parts = base.strip("/").split("/")
                candidates.update(posixpath.join(*parts[i:])
                                  for i in range(1, len(parts)))
        present = set()
        if candidates:
            directories, _ = self.agent.request("directories", paths=sorted(candidates))
            if not isinstance(directories, list):
                raise RemoteError("invalid remote directory list")
            present = {p for p in directories if isinstance(p, str) and p in candidates}
        roots = []
        for base in base_paths:
            root = self.relative_path(base)
            if root is None and posixpath.isabs(base):
                _, root = split_foreign("", base, present.__contains__)
                root = root or "."
            if root is not None:
                roots.append(root)

        with self._package_lock:
            package_file = PackageIndex.PACKAGE_FILE
            entries, offset = self._walk(
                roots, names=[package_file], prune=sorted(PackageIndex.PRUNE_NAMES),
                ignore=PackageIndex.IGNORE_FILE, stop=package_file,
                max_depth=PackageIndex.MAX_DEPTH)
            expected = set()
            prefix = self._parts(self.log_base)
            for entry in entries:
                path = entry.get("path")
                parts = self._parts(path)
                if (parts[-1] != package_file or parts[0] == self.TEST_CACHE
                        or parts[:len(prefix)] == prefix):
                    raise RemoteError("unexpected path in remote package list")
                if not self._under_roots(path, roots):
                    raise RemoteError("package is outside its remote base path")
                self._sync_entry(entry, offset, True)
                expected.add(path)
            for directory, dirs, files in os.walk(self.root):
                dirs[:] = [d for d in dirs if d != self.TEST_CACHE
                           and os.path.join(directory, d) != os.path.join(self.root, self.log_base)]
                if package_file in files:
                    path = os.path.join(directory, package_file)
                    rel = os.path.relpath(path, self.root)
                    if rel not in expected and self._under_roots(rel, roots):
                        os.unlink(path)
        return roots

    @staticmethod
    def _under_roots(path, roots):
        return any(root == "." or path.startswith(root + "/") for root in roots)

    def sync_tests(self, name, paths):
        # The paths already identify the result directory or file of each
        # completed job. Only this set of packages needs to be inspected.
        paths = {path for path in paths if path != "."}
        if not paths:
            return
        with self._run_lock(name):
            entries, offset = self._walk(sorted(paths), names=["pytest.xml"], suffix=".xml")
            for entry in entries:
                path = entry.get("path")
                self._parts(path)
                if not path.endswith(".xml") or not any(
                        path == root or path.startswith(root + "/") for root in paths):
                    raise RemoteError("unexpected path in remote test results")
                self._sync_entry(entry, offset, True,
                                 posixpath.join(self.TEST_CACHE, name, path))

    def read(self, rel, offset, limit):
        result, data = self.agent.request("read", path=rel, offset=offset, limit=limit)
        if (not isinstance(result, dict) or type(result.get("size")) is not int
                or result["size"] < 0):
            raise RemoteError("invalid remote file response")
        return result, data

    def system(self):
        result, _ = self.agent.request("system")
        return result


class RemotePackageIndex(PackageIndex):
    def __init__(self, mirror):
        super().__init__(mirror.root)
        self.mirror = mirror

    def scan(self, base_paths):
        with self.mirror._package_lock:
            roots = self.mirror.sync_packages(base_paths)
            if roots:
                super().scan(roots)
            else:
                self.packages = {}
                self.scanned_at = time.time()


class RemoteBuildMonitor(BuildMonitor):
    """BuildMonitor fed by a read-only remote sparse mirror."""

    def __init__(self, workspace, log_base="log", pin_build=None,
                 cache_root=None, command=None, mirror=None):
        self.remote_workspace = workspace
        self._owns_mirror = mirror is None
        self.mirror = mirror if mirror is not None else RemoteMirror(
            workspace, log_base, cache_root, command)
        super().__init__(self.mirror.root, self.mirror.log_base, pin_build)
        self.index = RemotePackageIndex(self.mirror)
        self.workspace_id = workspace.uri
        self.workspace_name = os.path.basename(workspace.path.rstrip(os.sep))
        self.remote_error = None
        self._test_run = None
        self._synced_test_jobs = set()

    def sample_system(self):
        try:
            return self.mirror.system()
        except RemoteError:
            return None

    def _run_names(self):
        return self.mirror.runs or ()

    def resolve_latest(self):
        names = self._run_names()
        if self.pin_build:
            name = self.pin_build if self.pin_build in names else None
        else:
            candidates = tuple(self.mirror.latest.values()) or names
            name = max(candidates, key=lambda n: (parse_build_id_time(n) or 0, n),
                       default=None)
        return self.mirror.run_dir(name) if name else None

    def scan_once(self):
        try:
            if not self.pin_build or self.mirror.runs is None:
                self.mirror.refresh_runs()
            build_dir = self.resolve_latest()
            if build_dir:
                self.mirror.sync_run(os.path.basename(build_dir))
            self.remote_error = None
            super().scan_once()
            self._add_remote_state(True)
        except (OSError, RemoteError) as exc:
            self.remote_error = str(exc)
            self._add_remote_state(False, str(exc))

    def _find_run_root(self, build_dir):
        return find_run_root(os.path.join(build_dir, "logger_all.log"),
                             self.workspace, self.namespace, foreign=True)

    def _test_paths(self, name):
        if "/" in name or "\x00" in name or name in ("", ".", ".."):
            return []
        ns = self.namespace or {}
        base = self.mirror.relative_path(ns.get("test_result_base")
                                         or ns.get("build_base") or "build",
                                         self.run_root)
        if base is None:
            return []
        root = posixpath.normpath(posixpath.join(base, name))
        paths = [root] if ns.get("test_result_base") else [
            posixpath.join(root, "test_results"), posixpath.join(root, "pytest.xml")]
        return [self.mirror._cache_path(posixpath.join(
            self.mirror.TEST_CACHE, self.build_id, path)) for path in paths]

    def _refresh_test_results(self, jobs):
        if self._test_run != self.build_id:
            self._test_run = self.build_id
            self._synced_test_jobs = set()
        finished = {(name, job["ended"]) for name, job in jobs.items()
                    if job["ended"] is not None} - self._synced_test_jobs
        if finished:
            root = self.mirror.test_dir(self.build_id)
            paths = [os.path.relpath(path, root) for name, _ in finished
                     for path in self._test_paths(name)]
            self.mirror.sync_tests(self.build_id, paths)
            self._synced_test_jobs.update(finished)

    def _add_remote_state(self, connected, error=None):
        with self.lock:
            try:
                state = json.loads(self.state_json)
            except ValueError:
                state = {}
            state["workspace"] = self.workspace_id
            state["remote"] = {
                "scheme": self.remote_workspace.scheme,
                "host": self.remote_workspace.host,
                "container": self.remote_workspace.container,
                "path": self.remote_workspace.path,
                "connected": connected,
            }
            state["capabilities"] = {
                "delete": False, "prune": False, "ai": False,
                "editor": False,
            }
            state["ai"] = False
            if error:
                state["remote"]["error"] = error
                state["active"] = False
                if not state.get("build_id"):
                    state["error"] = "remote workspace: " + error
            self.state_json = json.dumps(state, separators=(",", ":"))

    def list_builds(self):
        if self.mirror.runs is None:
            try:
                self.mirror.refresh_runs()
            except (OSError, RemoteError):
                pass
        result = super().list_builds(compute_missing=False)
        result["capabilities"] = {"delete": False, "prune": False}
        result["outcomes_on_demand"] = True
        return result

    def _compute_outcome(self, build_dir):
        name = os.path.basename(build_dir)
        if self.stopped or name not in self._run_names():
            return None
        try:
            with self.mirror._run_lock(name):
                info = self._read_outcome(build_dir)
                if info is not None:
                    return info
                self.mirror._cache_path(posixpath.join(
                    self.mirror._run_path(name), self.OUTCOME_FILE))
                if self.mirror.sync_run(name, details=False):
                    self._builds_cache = None
                    return super()._compute_outcome(build_dir)
        except (OSError, RemoteError):
            return None
        return None

    def run_outcome(self, run_id):
        if run_id not in self._run_names():
            return None
        if run_id == self.build_id and self.active_flag:
            return None
        try:
            build_dir = self.mirror.run_dir(run_id)
            if not os.path.isfile(os.path.join(build_dir, "events.log")):
                if self._compute_outcome(build_dir) is None:
                    return None
        except (OSError, RemoteError):
            return None
        return super().run_outcome(run_id)

    def _auto_prune(self):
        return

    def stop(self):
        super().stop()
        if self._owns_mirror:
            self.mirror.agent.shutdown()

    def analysis(self, pkg, build=None):
        return None

    def read_log(self, pkg, which, offset, build=None, limit=None, align=False):
        if which == "tests":
            return super().read_log(pkg, which, offset, build, limit, align)
        if which not in LOG_FILES or "/" in pkg or ".." in pkg or not pkg or "\x00" in pkg:
            return None
        build_id = build if build else self.build_id
        if not build_id or not BUILD_DIR_RE.fullmatch(build_id) or pkg == ".":
            return None
        rel = posixpath.join(self.mirror._run_path(build_id), pkg, LOG_FILES[which])
        cap = min(512 * 1024, limit) if limit and limit > 0 else 512 * 1024
        try:
            # Initial reads tail the file, matching BuildMonitor.read_log.
            info, _ = self.mirror.read(rel, 0, 0)
            if info.get("missing"):
                return {"size": 0, "start": 0, "offset": 0, "data": "",
                        "reset": False, "missing": True}
            size = info["size"]
            reset = offset < 0 or offset > size
            if offset < 0:
                offset = max(0, size - 128 * 1024)
            elif offset > size:
                offset = 0
            result, raw = self.mirror.read(rel, offset, cap)
        except RemoteError:
            return {"size": 0, "start": 0, "offset": 0, "data": "",
                    "reset": False, "missing": True}
        start = offset
        end = offset + len(raw)
        if (reset or align) and offset > 0 and raw:
            i = raw.find(b"\n")
            if i >= 0:
                start += i + 1
                raw = raw[i + 1:]
        return {"size": result["size"], "start": start, "offset": end,
                "data": raw.decode("utf-8", "replace"), "reset": reset}
