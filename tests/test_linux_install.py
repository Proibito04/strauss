"""Install and uninstall against disposable Codex config and Linux user-service paths."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts import strauss


class LinuxInstallTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        directory = tempfile.TemporaryDirectory(prefix="strauss ops ")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home),
            "XDG_DATA_HOME": str(self.home / "data"), "XDG_CONFIG_HOME": str(self.home / "cfg")})
        env.start()
        self.addCleanup(env.stop)
        self.available = mock.patch.object(strauss, "manager", return_value=False)
        self.available.start()
        self.addCleanup(self.available.stop)
        self.servers = []
        self.calls = []
        self.real_run = strauss.run
        self.commands = mock.patch.object(strauss, "run", side_effect=self.call)
        self.commands.start()
        self.addCleanup(self.commands.stop)
        self.which = mock.patch.object(strauss.shutil, "which", return_value="/usr/bin/test")
        self.which.start()
        self.addCleanup(self.which.stop)

    def call(self, *args, **kwargs):
        self.calls.append(args)
        if args[:4] == ("codex", "mcp", "list", "--json"):
            return subprocess.CompletedProcess(args, 0, json.dumps(self.servers))
        if args[:3] == ("codex", "mcp", "add"):
            idx = args.index("--")
            env = dict(item.split("=", 1) for item in args[5:idx:2])
            self.servers.append({"name": args[3], "enabled": True, "transport": {
                "type": "stdio", "command": args[idx + 1], "args": list(map(str, args[idx + 2:])), "env": env}})
        elif args[:3] == ("codex", "mcp", "remove"):
            self.servers = [r for r in self.servers if r["name"] != args[3]]
        return subprocess.CompletedProcess(args, 0, "")

    def test_registered_mcp_works_in_another_project_and_uninstall_preserves_data(self):
        self.servers = [{"name": "other", "transport": {"type": "http"}}]
        strauss.install()
        strauss.install()
        self.assertEqual(len([c for c in self.calls if c[:3] == ("codex", "mcp", "add")]), 1)
        self.assertTrue(all(strauss.same_link(k, v) for k, v in strauss.links().items()))
        self.assertTrue(os.access(strauss.launcher_path(), os.X_OK))
        self.assertTrue(strauss.compatible(self.servers[-1]))
        transport = self.servers[-1]["transport"]
        project = self.home / "other project"
        project.mkdir()
        self.real_run("git", "-C", project, "init", "-q")
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        result = subprocess.run([transport["command"], *transport["args"]], cwd=project, check=True,
                                env=os.environ | transport["env"], input=json.dumps(request) + "\n",
                                capture_output=True, text=True, timeout=10)
        names = {t["name"] for t in json.loads(result.stdout)["result"]["tools"]}
        self.assertIn("delegate_agent", names)
        retained = self.home / "data" / "agent-orchestrator" / "usage.sqlite3"
        retained.parent.mkdir(parents=True, exist_ok=True)
        retained.write_bytes(b"fixture ledger")
        strauss.uninstall()
        strauss.uninstall()
        self.assertEqual(retained.read_bytes(), b"fixture ledger")
        self.assertEqual([r["name"] for r in self.servers], ["other"])
        self.assertFalse(strauss.launcher_path().exists())
        self.assertTrue(all(not k.is_symlink() for k in strauss.links()))

    def test_conflicting_registration_or_launcher_prevents_writes(self):
        self.servers = [{"name": strauss.NAME, "enabled": True, "transport": {"type": "http"}}]
        with self.assertRaisesRegex(ValueError, "different"):
            strauss.install()
        self.assertFalse(strauss.launcher_path().exists())
        self.servers.clear()
        path = strauss.launcher_path()
        path.parent.mkdir(parents=True)
        path.write_text("# existing command")
        with self.assertRaisesRegex(ValueError, "existing launcher"):
            strauss.install()
        self.assertEqual(path.read_text(), "# existing command")
        self.assertFalse(self.servers)

    def test_manual_registration_and_replaced_unit_survive_uninstall(self):
        self.servers = [{"name": strauss.NAME, "enabled": True, "transport": {"type": "stdio",
            "command": "python3", "args": [str(strauss.BRIDGE)], "env": {"AGENT_ORCHESTRATOR_HOST": "codex"}}}]
        strauss.install()
        unit = next(k for k in strauss.links() if k.name in strauss.UNITS)
        unit.unlink()
        unit.write_text("custom configuration")
        strauss.uninstall()
        self.assertEqual(unit.read_text(), "custom configuration")
        self.assertEqual(len(self.servers), 1)

    def test_start_reuses_matching_monitor_with_and_without_user_manager(self):
        strauss.install()
        with mock.patch.object(strauss, "dashboard_identity", return_value="matching"):
            strauss.start("start")
            self.assertIn((sys.executable, strauss.SERVICE, "start"), self.calls)
            with mock.patch.object(strauss, "manager", return_value=True):
                strauss.start("start")
            self.assertIn(("systemctl", "--user", "start", strauss.UNITS[0]), self.calls)
            self.assertNotIn(("systemctl", "--user", "start", *strauss.UNITS), self.calls)
        with mock.patch.object(strauss, "dashboard_identity", return_value="other"):
            with self.assertRaisesRegex(ValueError, "different or older"):
                strauss.start("start")
