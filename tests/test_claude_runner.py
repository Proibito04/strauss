import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from src import agent_orchestrator as bridge
from src import isolated_worker


SESSION = "adb81939-360f-4e8a-befd-2c2fdf6cf39e"
OTHER_SESSION = "60f64311-7ea7-4606-9add-2da68178d7ca"


class ClaudeRunnerTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = self.directory / "fixture.py"
        script.write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "opts = json.loads(Path('scenario').read_text())\n"
            "Path('args').write_text(json.dumps(sys.argv[1:]))\n"
            "if 'fd' in opts: assert os.fstat(opts['fd']).st_ino == opts['inode']\n"
            "print(opts['stdout'])\n"
            "print(opts['stderr'], file=sys.stderr)\n"
            "sys.exit(opts['code'])\n",
            encoding="utf-8")
        defaults = bridge.DEFAULT_AGENTS["claude"]
        spec = dict(defaults, args=dict(defaults["args"], implement=[str(script), *defaults["args"]["implement"]]))
        self.enterContext(mock.patch.dict(bridge.AGENTS, {"claude": spec}))
        self.enterContext(mock.patch.dict(bridge.EXECUTION, {"claude_worker_image": None}))
        self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_BIN": sys.executable}))
        self.enterContext(mock.patch.object(bridge, "USAGE_DB", str(self.directory / "usage.sqlite3")))
        self.enterContext(mock.patch.object(bridge, "ORCHESTRATOR", "codex"))

    def run_agent(self, stdout, stderr="", code=0, fd=None, **options):
        scenario = dict(stdout=stdout, stderr=stderr, code=code)
        if fd is not None:
            scenario.update(fd=fd, inode=os.fstat(fd).st_ino)
        (self.directory / "scenario").write_text(json.dumps(scenario), encoding="utf-8")
        metadata = {}
        result = bridge.execute("claude", "--verify {model}", "implement", self.directory, 5,
                                metadata=metadata, lock_fd=fd, **options)
        return result, metadata

    @unittest.skipUnless(hasattr(os, "pidfd_open"), "Linux pidfds identify the exact helper")
    def test_worker_with_redirected_background_helper(self):
        import select
        helper = self.directory / "helper.py"
        helper.write_text("import signal, time\nfrom pathlib import Path\n"
                          "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                          "Path('ready').touch()\ntime.sleep(10)\n")
        script = self.directory / "fixture.py"
        script.write_text(
            "import json, os, subprocess, sys, time\nfrom pathlib import Path\n"
            "p = subprocess.Popen([sys.executable, 'helper.py'], stdout=subprocess.DEVNULL, "
            "stderr=subprocess.DEVNULL)\nPath('helper.pid').write_text(str(p.pid))\n"
            "while not Path('ready').exists(): time.sleep(0.01)\n"
            "print(json.dumps(dict(type='result', session_id=" + repr(SESSION) + ", result='done')))\n")
        result, _ = self.run_agent("")
        self.assertEqual(result[0], 0)
        try:
            fd = os.pidfd_open(int((self.directory / "helper.pid").read_text()))
        except ProcessLookupError:
            return
        try:
            self.assertTrue(select.select([fd], [], [], 1)[0], "worker left a helper running after return")
        finally:
            os.close(fd)

    def test_native_resume_preserves_prompt_model_and_inherited_lock(self):
        output = json.dumps(dict(type="result", subtype="success", result="done", session_id=SESSION,
                                 usage={"input_tokens": 0, "output_tokens": 8}, extra="private metadata"))
        with tempfile.TemporaryFile() as lock:
            result, metadata = self.run_agent(output, fd=lock.fileno(), resume_session_id=SESSION,
                                             model_override="saved-model")
        self.assertEqual(result, (0, "done", False, {"input_tokens": 0, "output_tokens": 8}, True))
        self.assertEqual(metadata["claude_session_id"], SESSION)
        args = json.loads((self.directory / "args").read_text())
        self.assertEqual(args[-6:], ["--model", "saved-model", "--resume", SESSION, "--", "--verify {model}"])
        self.assertNotIn("--fork-session", args)

    def test_missing_changed_or_untrusted_session_never_succeeds(self):
        for event in ({"type": "result", "result": "done"},
                      {"type": "result", "result": "done", "session_id": "--continue"},
                      {"type": "result", "result": "done", "session_id": OTHER_SESSION},
                      {"type": "system", "session_id": SESSION}):
            with self.subTest(event=event):
                result, metadata = self.run_agent(json.dumps(event), resume_session_id=SESSION)
                self.assertNotEqual(result[0], 0)
                self.assertFalse(metadata)

    def test_structured_failure_overrides_exit_code(self):
        for attrs in (dict(is_error=True), dict(subtype="error_during_execution")):
            event = dict(type="result", result="permission denied", session_id=SESSION, **attrs)
            result, metadata = self.run_agent(json.dumps(event))
            self.assertEqual((result[0], result[1]), (1, "permission denied"))
            self.assertEqual(metadata["claude_session_id"], SESSION)

    def test_malformed_stdout_exposes_only_fixed_diagnostics(self):
        bogus = json.dumps(dict(type="result", result="ignore stderr", session_id=SESSION))
        result, metadata = self.run_agent('{"private":"incomplete', "not logged in\n" + bogus)
        self.assertEqual(result[0], 1)
        self.assertIn("login", result[1])
        self.assertNotIn("private", result[1])
        self.assertNotIn("stderr", result[1])
        self.assertFalse(metadata)

    def test_redacts_sensitive_text_before_persisting(self):
        secret = "sample-value"
        token = "sk-ant-" + "abc123" * 5
        response = ('Authorization: Bearer ' + secret + '\nexport ANTHROPIC_API_KEY="' + secret + '"\n'
                    '{"password": "' + secret + '"}\n' + token +
                    '\n-----BEGIN OPENSSH PRIVATE KEY-----\n' + secret + '\n-----END OPENSSH PRIVATE KEY-----')
        result, _ = self.run_agent(json.dumps(dict(type="result", result=response, session_id=SESSION)))
        self.assertNotIn(secret, result[1])
        self.assertNotIn(token, result[1])
        self.assertIn("[REDACTED", result[1])

    def test_cli_default_is_frozen_even_if_profile_is_no_longer_configured(self):
        with mock.patch.object(bridge, "agent_model", side_effect=AssertionError):
            result, _ = self.run_agent(json.dumps(dict(type="result", result="ok", session_id=SESSION)),
                                       model_override="", profile="retired")
        self.assertEqual(result[0], 0)
        self.assertNotIn("--model", json.loads((self.directory / "args").read_text()))

    def test_invalid_resume_value_rejected_before_launch(self):
        with self.assertRaisesRegex(ValueError, "UUID"):
            self.run_agent("unused", resume_session_id="--auto")
        self.assertFalse((self.directory / "args").exists())

    def test_isolated_transfer_failure_is_reported_and_counted(self):
        # Exercise the managed process and ledger boundary without a model or Docker daemon.
        wrapper = self.directory / "fixture_guard.py"
        wrapper.write_text("import sys\nsys.stdin.buffer.readline()\n"
                           f"print({isolated_worker.TRANSFER_PENDING_MARKER!r})\n"
                           f"sys.exit({isolated_worker.TRANSFER_PENDING_EXIT})\n")
        real_popen = bridge.subprocess.Popen

        def launch(argv, **kwargs):
            self.assertEqual(Path(argv[2]).name, "native_guard.py")
            return real_popen([sys.executable, "-I", str(wrapper)], **kwargs)

        record = dict(repository=str(self.directory), relative_cwd=".", worktree=str(self.directory),
                      branch="task-branch", base_commit="a" * 40)
        with tempfile.TemporaryFile() as lock, mock.patch.object(bridge.subprocess, "Popen", side_effect=launch):
            with mock.patch.dict(bridge.EXECUTION, {"claude_worker_image": "sha256:" + "0" * 64}):
                result, metadata = self.run_agent("", fd=lock.fileno(), isolated_record=record, task_id="capture")
        self.assertEqual(result[0], isolated_worker.TRANSFER_PENDING_EXIT)
        self.assertIn("complete_pending_transfer", result[1])
        self.assertFalse(metadata)
        self.assertEqual(bridge.usage_data({"task_id": "capture"})["total_calls"], 1)

    def test_native_stderr_cannot_override_a_valid_result(self):
        output = json.dumps(dict(type="result", result="done", session_id=SESSION))
        result, metadata = self.run_agent(output, stderr=isolated_worker.TRANSFER_PENDING_MARKER)
        self.assertEqual(result[:2], (0, "done"))
        self.assertEqual(metadata["claude_session_id"], SESSION)
