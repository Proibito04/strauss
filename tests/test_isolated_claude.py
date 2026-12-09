import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest import mock

from src.isolated_claude import controller_command


class ControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = self.root / "state"
        self.ipc = self.root / "ipc"
        self.ipc.mkdir()
        self.credential = self.root / "credential"
        self.credential.write_text("test-only-value")
        self.client = self.root / "fake-claude"
        self.client.write_text("#!/bin/sh\nexit 0\n")
        self.client.chmod(0o700)

    def command(self, task="check", **kwargs):
        return controller_command(self.client, self.state, self.ipc, task,
                                  credential_file=self.credential, **kwargs)

    @mock.patch.object(Path, "is_socket", return_value=True)
    def test_only_executor_tool_and_per_task_state(self, _socket):
        command = self.command("--settings", model="sonnet")
        args = command[command.index("--") + 1:]
        self.assertEqual(args[0], "/usr/bin/claude")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--allowedTools") + 1], "mcp__worktree__run")
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", args)
        self.assertEqual(args[args.index("--setting-sources") + 1], "")
        relay = json.loads(args[args.index("--mcp-config") + 1])
        self.assertEqual(relay["mcpServers"]["worktree"]["args"],
                         ["STDIO", "UNIX-CONNECT:/ipc/tools.sock"])
        self.assertEqual(args[-2:], ["--", "--settings"])
        binds = [command[i + 1] for i, flag in enumerate(command) if flag == "--bind"]
        self.assertEqual(binds, [str(self.state)])
        self.assertNotIn(str(Path.home()), command)
        self.assertNotIn("test-only-value", " ".join(command))

    @mock.patch.object(Path, "is_socket", return_value=True)
    def test_existing_task_preserves_session_identity_when_moving_to_private_home(self, _socket):
        session = "b9c17633-fa12-4931-b187-a32136551e1a"
        def correction():
            return self.command("run tests", resume_session_id=session, original_assignment="edit fixture")
        command = correction()
        self.assertEqual(command[-4:-1], ["--session-id", session, "--"])
        self.assertIn("edit fixture", command[-1])
        transcript = self.state / ".claude" / "projects" / "-controller" / (session + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.touch()
        self.assertEqual(correction()[-4:], ["--resume", session, "--", "run tests"])

    def test_rejects_untrusted_paths_and_cli_switches(self):
        self.state.mkdir(mode=0o755)
        with self.assertRaisesRegex(ValueError, "private directory"):
            self.command()
        self.state.chmod(0o700)
        with mock.patch.object(Path, "is_socket", return_value=True):
            with self.assertRaisesRegex(ValueError, "model"):
                self.command(model="--settings")
            with self.assertRaisesRegex(ValueError, "UUID"):
                self.command(resume_session_id="--mcp-config")
        with self.assertRaisesRegex(ValueError, "executor socket"):
            self.command()

    @unittest.skipUnless(os.environ.get("STRAUSS_TEST_CONTROLLER_NAMESPACE") == "1",
                         "requires a host that allows bubblewrap mount namespaces")
    def test_real_namespace_hides_host_files_and_keeps_state(self):
        canary = self.root / "host-only-canary"
        canary.touch()
        self.client.write_text(
            "#!/bin/sh\nset -eu\n"
            f"test ! -e '{canary}'\n"
            "test ! -e /var/run/docker.sock\n"
            "test -z \"${STRAUSS_TEST_HOST_ONLY:-}\"\n"
            "test -f \"$HOME/.claude/.credentials.json\"\n"
            "test ! -w \"$HOME/.claude/.credentials.json\"\n"
            "test -S /ipc/tools.sock\n"
            "echo passed > \"$HOME/session-check\"\n"
        )
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.ipc / "tools.sock"))
            result = subprocess.run(self.command(), capture_output=True, timeout=15,
                                    env={**os.environ, "STRAUSS_TEST_HOST_ONLY": "canary"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.state / "session-check").read_text(), "passed\n")
        self.assertEqual(self.credential.read_text(), "test-only-value")
