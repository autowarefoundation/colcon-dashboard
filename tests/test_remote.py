"""Remote workspace URI, transport, and monitor tests without a real SSH server."""

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

from colcon_dashboard.cli import resolve_workspace
from colcon_dashboard.registry import Registry
from colcon_dashboard.remote import (
    RemoteBuildMonitor, RemoteError, RemoteWorkspace, SSHAgent, parse_remote_workspace,
)
from tests.helpers import (
    ended, event_line, make_build, queued, started, test_failure,
    write_logger_all, logger_line,
)


class WorkspaceUris(unittest.TestCase):
    def test_ssh_uri_is_canonical(self):
        ws = parse_remote_workspace("ssh://me@Payload:2222/home/q/a%20b/")
        self.assertEqual(ws.scheme, "ssh")
        self.assertEqual(ws.target, "me@payload")
        self.assertEqual(ws.port, 2222)
        self.assertEqual(ws.path, "/home/q/a b")
        self.assertEqual(ws.uri, "ssh://me@payload:2222/home/q/a%20b")

    def test_docker_uri_separates_container_and_path(self):
        ws = parse_remote_workspace(
            "docker+ssh://payload/ros2/home/q/ros2ws")
        self.assertEqual(ws.container, "ros2")
        self.assertEqual(ws.path, "/home/q/ros2ws")
        self.assertEqual(
            ws.uri, "docker+ssh://payload/ros2/home/q/ros2ws")

    def test_ipv6_and_user(self):
        ws = parse_remote_workspace("ssh://q@[2001:db8::1]/ws")
        self.assertEqual(ws.host, "2001:db8::1")
        self.assertEqual(ws.uri, "ssh://q@[2001:db8::1]/ws")

    def test_local_paths_are_not_remote(self):
        self.assertIsNone(parse_remote_workspace("/home/q/ros2ws"))

    def test_duplicate_slashes_are_canonical(self):
        self.assertEqual(parse_remote_workspace("ssh://host//ws").uri, "ssh://host/ws")
        self.assertEqual(parse_remote_workspace("docker+ssh://host/c//ws").uri,
                         "docker+ssh://host/c/ws")

    def test_cli_accepts_a_remote_uri_without_connecting(self):
        self.assertEqual(
            resolve_workspace("ssh://PAYLOAD/home/q/ros2ws/"),
            "ssh://payload/home/q/ros2ws")

    def test_registry_overview_keeps_remote_metadata(self):
        registry = Registry()
        registry.recents = [{"path": "ssh://payload/home/q/ros2ws",
                             "last_used": 1, "fav": True}]
        entry = registry.overview()["workspaces"][0]
        self.assertTrue(entry["exists"])
        self.assertEqual(entry["remote"]["host"], "payload")
        self.assertEqual(entry["remote"]["path"], "/home/q/ros2ws")

    def test_rejects_ambiguous_or_unsafe_values(self):
        bad = (
            "ssh://user:secret@host/ws",
            "ssh:///ws",
            "ssh://host/ws?x=1",
            "ssh://-oProxyCommand=x/ws",
            "ssh://bad%20user@host/ws",
            "ssh://bad;name/ws",
            "ssh://bad&name/ws",
            "ssh://bad\tname/ws",
            "docker+ssh://host/container-only",
            "docker+ssh://host/bad;name/ws",
        )
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_remote_workspace(value)

    def test_remote_command_quotes_container_and_bootstrap(self):
        ws = parse_remote_workspace(
            "docker+ssh://q@payload:2200/ros2/home/q/ros2ws")
        with mock.patch("colcon_dashboard.remote.shutil.which", return_value="/usr/bin/ssh"):
            argv = SSHAgent(ws)._argv()
        self.assertEqual(argv[:6], [
            "ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"])
        self.assertIn("-p", argv)
        self.assertIn("ServerAliveInterval=10", argv)
        self.assertIn("ServerAliveCountMax=3", argv)
        self.assertEqual(argv[-2], "q@payload")
        self.assertIn("docker exec -i ros2 python3 -u -c", argv[-1])

    def test_malformed_remote_recent_is_skipped_when_watching(self):
        registry = Registry()
        registry.recents = [{"path": "ssh://", "last_used": 1}]
        registry.watch_recents()
        self.assertFalse(registry.monitors)
        self.assertFalse(registry.overview()["workspaces"][0]["exists"])
        self.assertIsNone(registry.last_workspace())


class AgentTransport(unittest.TestCase):
    def make_agent(self, root, command, timeout=3):
        ws = RemoteWorkspace("ssh", "fake-host", root)
        agent = SSHAgent(ws, timeout=timeout, command=[sys.executable, "-u", "-c", command])
        self.addCleanup(agent.close)
        return agent

    def test_startup_skips_banner_and_drains_stderr(self):
        with tempfile.TemporaryDirectory() as root:
            agent = self.make_agent(
                root, "import sys; print('welcome'); sys.stderr.write('w' * 200000); "
                + SSHAgent.BOOTSTRAP)
            result, _ = agent.request("ping")
            self.assertIn("time", result)

    def test_partial_frame_times_out_and_only_backs_off_once(self):
        with tempfile.TemporaryDirectory() as root:
            agent = self.make_agent(
                root, "import sys, time; n = int(sys.stdin.buffer.readline()); "
                "sys.stdin.buffer.read(n); "
                "sys.stdout.buffer.write(b'\\nCOLCON_DASHBOARD_AGENT_1\\n\\0'); "
                "time.sleep(10)", timeout=0.5)
            with self.assertRaisesRegex(RemoteError, "timed out"):
                agent.request("ping")
            self.assertEqual(agent.backoff, 2)
            self.assertIsNone(agent.process)

    def test_import_never_starts_the_agent(self):
        from colcon_dashboard import remote_agent

        self.assertTrue(callable(remote_agent.main))


class RemoteMonitor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = os.path.join(self.tmp.name, "remote-ws")
        self.build_id = "build_2026-11-23_12-00-00"
        self.build = make_build(self.ws, self.build_id, [
            queued(0.1, "demo"), started(0.2, "demo"), ended(1.0, "demo"),
            event_line(1.1, "-", "EventReactorShutdown"),
        ])
        os.makedirs(os.path.join(self.build, "demo"))
        with open(os.path.join(self.build, "demo", "stdout_stderr.log"), "w") as f:
            f.write("first remote line\nsecond remote line\n")
        os.symlink(self.build_id, os.path.join(self.ws, "log", "latest_build"))
        source = os.path.join(self.ws, "src", "demo")
        os.makedirs(source)
        with open(os.path.join(source, "package.xml"), "w") as f:
            f.write("""<package><name>demo</name><version>0.0.0</version>
<description>demo</description><maintainer email="a@b">a</maintainer>
<license>Apache-2.0</license></package>""")
        self.ref = RemoteWorkspace("ssh", "fake-host", self.ws)
        self.monitor = RemoteBuildMonitor(
            self.ref, cache_root=os.path.join(self.tmp.name, "cache"),
            command=[sys.executable, "-u", "-c", SSHAgent.BOOTSTRAP])
        self.addCleanup(self.monitor.mirror.agent.close)

    def test_live_state_graph_and_log_chunks(self):
        self.monitor.scan_once()
        state = json.loads(self.monitor.state_json)
        self.assertEqual(state["workspace"], self.ref.uri)
        self.assertTrue(state["remote"]["connected"])
        self.assertEqual(state["packages"]["demo"]["s"], "done")
        self.assertFalse(state["capabilities"]["delete"])
        graph = json.loads(self.monitor.graph_json)
        self.assertEqual(graph["packages"]["demo"]["path"], "src/demo")

        tail = self.monitor.read_log("demo", "combined", -1)
        self.assertIn("second remote line", tail["data"])
        continued = self.monitor.read_log(
            "demo", "combined", tail["offset"])
        self.assertEqual(continued["data"], "")

    def test_container_base_paths_are_mapped_individually(self):
        for path, name in (("src/core/a", "a"),
                           ("src/extra/b", "b"),
                           ("tools/c", "c")):
            package = os.path.join(self.ws, path)
            os.makedirs(package)
            with open(os.path.join(package, "package.xml"), "w") as f:
                f.write(f"""<package><name>{name}</name><version>0.0.0</version>
<description>{name}</description><maintainer email="a@b">a</maintainer>
<license>Apache-2.0</license></package>""")

        self.monitor.mirror.sync_packages(["/container/src/core", "/container/tools"])
        package_paths = []
        for dirpath, _dirs, files in os.walk(self.monitor.mirror.root):
            if "package.xml" in files:
                package_paths.append(os.path.relpath(dirpath, self.monitor.mirror.root))
        self.assertEqual(set(package_paths), {"src/core/a", "tools/c"})

    def test_appended_events_are_followed(self):
        self.monitor.scan_once()
        with open(os.path.join(self.build, "events.log"), "ab") as f:
            f.write(queued(2.0, "later"))
        self.monitor.scan_once()
        state = json.loads(self.monitor.state_json)
        self.assertIn("later", state["packages"])

    def test_dropped_agent_reconnects(self):
        self.monitor.scan_once()
        process = self.monitor.mirror.agent.process
        process.kill()
        process.wait()
        self.monitor.mirror.agent.retry_at = 0
        self.monitor.scan_once()
        state = json.loads(self.monitor.state_json)
        self.assertTrue(state["remote"]["connected"])
        self.assertNotEqual(self.monitor.mirror.agent.process.pid, process.pid)

    def test_stopping_monitor_closes_agent(self):
        self.monitor.scan_once()
        process = self.monitor.mirror.agent.process
        self.monitor.stop()
        self.assertTrue(self.monitor.stopped)
        self.assertIsNotNone(process.poll())

    def test_closed_agent_never_connects_again(self):
        agent = self.monitor.mirror.agent
        agent.shutdown()
        with mock.patch.object(agent, "_start") as start:
            with self.assertRaises(RemoteError):
                agent.request("ping")
        start.assert_not_called()

    def test_remote_test_results_are_mirrored(self):
        test_id = "test_2026-11-23_13-00-00"
        test_dir = make_build(self.ws, test_id, [
            queued(0.1, "demo"), started(0.2, "demo"),
            test_failure(0.8, "demo"), ended(1.0, "demo"),
            event_line(1.1, "-", "EventReactorShutdown"),
        ])
        write_logger_all(test_dir, [logger_line(
            0.1, "Parsed command line arguments: Namespace(verb_name='test', "
                 "build_base='build', base_paths=['.'], parallel_workers=1)")])
        os.unlink(os.path.join(self.ws, "log", "latest_build"))
        os.symlink(test_id, os.path.join(self.ws, "log", "latest_test"))
        results = os.path.join(self.ws, "build", "demo", "test_results")
        os.makedirs(results)
        with open(os.path.join(results, "result.xml"), "w") as f:
            f.write('<testsuite><testcase classname="x" name="bad" time="1">'
                    '<failure message="no"/></testcase></testsuite>')
        self.monitor.scan_once()
        self.monitor.scan_once()  # namespace from the first pass locates results
        state = json.loads(self.monitor.state_json)
        self.assertEqual(state["verb"], "test")
        self.assertEqual(state["packages"]["demo"]["tr"]["f"], 1)

    def test_custom_test_results_are_fetched_only_for_finished_jobs(self):
        test_id = "test_2026-11-23_13-00-00"
        test_dir = make_build(self.ws, test_id, [
            queued(0.1, "demo"), started(0.2, "demo"), ended(1.0, "demo"),
            queued(0.1, "other"),
        ])
        write_logger_all(test_dir, [logger_line(
            0.1, "Parsed command line arguments: Namespace(verb_name='test', "
                 "test_result_base='reports', base_paths=['.'])")])
        os.symlink(test_id, os.path.join(self.ws, "log", "latest_test"))
        results = os.path.join(self.ws, "reports", "demo")
        os.makedirs(results)
        with open(os.path.join(results, "result.xml"), "w") as f:
            f.write('<testsuite><testcase name="ok" time="1"/></testsuite>')
        agent = self.monitor.mirror.agent
        with mock.patch.object(agent, "request", wraps=agent.request) as request:
            self.monitor.scan_once()
            self.monitor.scan_once()
        roots = [call.kwargs["roots"] for call in request.call_args_list
                 if call.args == ("walk",) and call.kwargs.get("suffix") == ".xml"]
        self.assertEqual(roots, [["reports/demo"]])
        state = json.loads(self.monitor.state_json)
        self.assertEqual(state["packages"]["demo"]["tr"]["t"], 1)

    def test_remote_clock_does_not_make_an_active_build_look_stopped(self):
        path = os.path.join(self.build, "events.log")
        with open(path, "wb") as file:
            file.write(queued(0.1, "demo") + started(0.2, "demo"))
        skew = 3600
        mtime = time.time() - skew
        os.utime(path, (mtime, mtime))
        agent = self.monitor.mirror.agent
        request = agent.request

        def skew_clock(op, **params):
            result, data = request(op, **params)
            if op == "walk":
                result["time"] -= skew
            return result, data

        with mock.patch.object(agent, "request", side_effect=skew_clock):
            self.monitor.scan_once()
        self.assertTrue(json.loads(self.monitor.state_json)["active"])

    def test_run_metadata_rejects_invalid_names_and_latest_targets(self):
        mirror = self.monitor.mirror
        outside = os.path.join(self.tmp.name, "outside")
        malicious = {"directories": [self.build_id, "../../../outside"],
                     "links": {"latest_build": outside, "latest_test": "test_absent"}}
        with mock.patch.object(mirror.agent, "request", return_value=(malicious, b"")):
            mirror.refresh_runs()
        self.assertEqual(mirror.runs, {self.build_id})
        self.assertFalse(os.path.exists(outside))
        self.assertFalse(os.path.lexists(os.path.join(mirror.root, "log", "latest_build")))
        self.assertFalse(os.path.lexists(os.path.join(mirror.root, "log", "latest_test")))

    def test_run_rejects_unexpected_files_and_cache_symlinks(self):
        mirror = self.monitor.mirror
        mirror.refresh_runs()
        rel = "log/" + self.build_id
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside)
        os.makedirs(mirror.run_dir(self.build_id))
        os.symlink(outside, os.path.join(mirror.run_dir(self.build_id), "demo"))
        for path in (rel + "/.colcon-dashboard.json",
                     "log/latest_build/demo/stdout.log", rel + "/demo/stdout.log"):
            result = {"time": time.time(),
                      "files": [{"path": path, "size": 1, "mtime": time.time()}]}
            with self.subTest(path=path), mock.patch.object(
                    mirror.agent, "request", return_value=(result, b"")):
                with self.assertRaises(RemoteError):
                    mirror.sync_run(self.build_id)
        self.assertEqual(os.listdir(outside), [])

    def test_history_catalog_does_not_download_logs(self):
        old_ids = ("build_2026-11-22_12-00-00", "build_2026-11-21_12-00-00")
        for name in old_ids:
            make_build(self.ws, name, [queued(0.1, "demo"), started(0.2, "demo"),
                                       ended(1, "demo"),
                                       event_line(2, "-", "EventReactorShutdown")])
        agent = self.monitor.mirror.agent
        with mock.patch.object(agent, "request", wraps=agent.request) as request:
            builds = self.monitor.list_builds()["builds"]
            self.assertEqual({build["id"] for build in builds}, {*old_ids, self.build_id})
            self.assertEqual([call.args for call in request.call_args_list], [("list",)])
            self.assertEqual(self.monitor.run_outcome(old_ids[0])["outcome"], "passed")
            paths = [call.kwargs["path"] for call in request.call_args_list
                     if call.args == ("read",)]
            self.assertTrue(paths)
            self.assertTrue(all(old_ids[0] in path for path in paths))

    def test_remote_monitor_never_prunes(self):
        old = make_build(self.ws, "build_2026-11-22_12-00-00", [])
        self.monitor._auto_prune()
        self.assertTrue(os.path.isdir(old))

    def test_pinned_historical_run_is_loaded(self):
        old_id = "build_2026-11-22_12-00-00"
        make_build(self.ws, old_id, [
            queued(0.1, "old"), started(0.2, "old"), ended(0.5, "old"),
            event_line(0.6, "-", "EventReactorShutdown"),
        ])
        pinned = RemoteBuildMonitor(
            self.ref, pin_build=old_id,
            cache_root=os.path.join(self.tmp.name, "pinned-cache"),
            command=[sys.executable, "-u", "-c", SSHAgent.BOOTSTRAP])
        self.addCleanup(pinned.mirror.agent.close)
        pinned.scan_once()
        state = json.loads(pinned.state_json)
        self.assertEqual(state["build_id"], old_id)
        self.assertEqual(state["packages"]["old"]["s"], "done")


if __name__ == "__main__":
    unittest.main()
