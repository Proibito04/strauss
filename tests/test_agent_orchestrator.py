import contextlib
import concurrent.futures
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

from src import agent_orchestrator as bridge


class CommandTests(unittest.TestCase):
    def test_codex_uses_separate_models_and_restricted_modes(self):
        agents = dict(bridge.AGENTS)
        agents["codex"] = dict(agents["codex"], preferred_models={"research": "gpt-6.1-terra", "implement": "gpt-6-luna"})
        with mock.patch.object(bridge, "AGENTS", agents):
            with mock.patch.object(bridge, "PROFILES", {"native": {"models": {}}}):
                with mock.patch.object(bridge, "agent_binary", return_value="/bin/codex"):
                    research = bridge.cli_command("codex", "inspect this", "research")
                    implementation = bridge.cli_command("codex", "edit this", "implement")
        self.assertEqual(research, ["/bin/codex", "exec", "--ephemeral", "--sandbox", "read-only", "--skip-git-repo-check", "--json", "--model", "gpt-6.1-terra", "--", "inspect this"])
        self.assertEqual(implementation, ["/bin/codex", "exec", "--ephemeral", "--sandbox", "workspace-write", "--skip-git-repo-check", "--json", "--model", "gpt-6-luna", "--", "edit this"])

    def test_agy_receives_prompt_as_print_value(self):
        agents = dict(bridge.AGENTS)
        agents["agy"] = {key: value for key, value in agents["agy"].items() if key != "preferred_models"}
        with mock.patch.object(bridge, "AGENTS", agents):
            with mock.patch.object(bridge, "agent_binary", return_value="/bin/agy"):
                command = bridge.cli_command("agy", "--review this", "research")
        self.assertEqual(command, ["/bin/agy", "--mode", "plan", "--output-format", "json", "--print=--review this"])

    def test_claude_prompt_is_after_option_separator(self):
        with (mock.patch.dict(bridge.AGENTS, {"claude": bridge.DEFAULT_AGENTS["claude"]}),
              mock.patch.object(bridge, "agent_binary", return_value="/bin/claude")):
            command = bridge.cli_command("claude", "--review this", "implement")
        self.assertEqual(command[-2:], ["--", "--review this"])
        self.assertNotIn("--permission-mode", command)

    def test_opencode_implementation_respects_native_permissions(self):
        with mock.patch.object(bridge, "agent_binary", return_value="/bin/opencode"):
            command = bridge.cli_command("opencode", "implement task", "implement")
        self.assertIn("--standalone", command)
        self.assertNotIn("--auto", command)
        self.assertEqual(command[-2:], ["--", "implement task"])

    def test_agent_binary_uses_named_override(self):
        with mock.patch.dict(bridge.os.environ, {"CLAUDE_BIN": "/bin/claude"}):
            with mock.patch("os.path.isfile", return_value=True):
                self.assertEqual(bridge.agent_binary("claude"), "/bin/claude")

    def test_profile_model_is_added_to_native_command(self):
        agents = dict(bridge.AGENTS)
        agents["claude"] = dict(agents["claude"], preferred_models={"research": "haiku", "implement": "sonnet"})
        with mock.patch.object(bridge, "AGENTS", agents):
            with mock.patch.object(bridge, "PROFILES", {"native": {"models": {}}, "strong": {"models": {"claude": "opus"}}}):
                with mock.patch.object(bridge, "agent_binary", return_value="/bin/claude"):
                    command = bridge.cli_command("claude", "review this", "research", "strong")
                    default_command = bridge.cli_command("claude", "review this", "research")
        self.assertIn("opus", command)
        self.assertNotIn("haiku", command)
        self.assertIn("haiku", default_command)

    def test_agent_can_choose_a_different_model_for_implementation(self):
        agents = dict(bridge.AGENTS)
        agents["claude"] = dict(agents["claude"], preferred_models={"research": "opus", "implement": "sonnet"})
        with mock.patch.object(bridge, "AGENTS", agents):
            with mock.patch.object(bridge, "PROFILES", {"native": {"models": {}}}):
                with mock.patch.object(bridge, "agent_binary", return_value="/bin/claude"):
                    research = bridge.cli_command("claude", "task", "research")
                    implementation = bridge.cli_command("claude", "task", "implement")
        self.assertIn("opus", research)
        self.assertIn("sonnet", implementation)

    def test_config_can_register_a_generic_agent(self):
        config = {
            "default_profile": "native",
            "profiles": {"native": {"description": "CLI default", "models": {}}},
            "agents": {
                "my-agent": {
                    "command": "my-agent", "label": "My agent",
                    "args": {"research": ["--plan"], "implement": ["--edit"]},
                    "task_args": {"research": ["--prompt", "{task}"], "implement": ["--prompt", "{task}"]},
                    "model_args": ["--model", "{model}"], "preferred_models": {"research": "model-x"},
                }
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            with open(path, "w", encoding="utf-8") as output:
                json.dump(config, output)
            agents, profiles, default = bridge.load_settings(path)
        self.assertEqual(default, "native")
        self.assertEqual(agents["my-agent"]["preferred_models"]["research"], "model-x")
        self.assertIn("native", profiles)

    def test_custom_agent_command_template_uses_separate_arguments(self):
        spec = {
            "command": "my-agent", "label": "My agent", "preferred_model": "model-x",
            "model_args": ["--model", "{model}"],
            "args": {"research": ["--plan"], "implement": ["--edit"]},
            "task_args": {"research": ["--prompt", "{task}"], "implement": ["--prompt", "{task}"]},
        }
        with mock.patch.dict(bridge.AGENTS, {"my-agent": spec}):
            with mock.patch.object(bridge, "agent_binary", return_value="/bin/my-agent"):
                command = bridge.cli_command("my-agent", "task with spaces", "implement")
        self.assertEqual(command, ["/bin/my-agent", "--edit", "--model", "model-x", "--prompt", "task with spaces"])


class UsageTests(unittest.TestCase):
    def test_structured_cli_failure_overrides_zero_exit(self):
        self.assertEqual(bridge.agent_exit_status("agy", 0, '{"status":"ERROR","error":"permission denied"}'), 1)
        self.assertEqual(bridge.agent_exit_status("agy", 0, '{"status":"SUCCESS","response":"ok"}'), 0)
        self.assertEqual(bridge.agent_exit_status("codex", 0, '{"type":"turn.failed"}'), 1)

    def test_codex_json_stream_reports_usage_and_final_answer(self):
        raw = '\n'.join([
            '{"type":"item.completed","item":{"type":"agent_message","text":"READY"}}',
            '{"type":"turn.completed","usage":{"input_tokens":120,"cached_input_tokens":80,"output_tokens":15}}',
        ])
        answer, usage = bridge.extract_usage("codex", raw)
        self.assertEqual(answer, "READY")
        self.assertEqual(usage, {"input_tokens": 120, "output_tokens": 15, "cached_input_tokens": 80})

    def test_claude_and_agy_json_usage(self):
        claude, claude_usage = bridge.extract_usage("claude", '{"result":"Done","usage":{"input_tokens":10,"output_tokens":4,"cache_read_input_tokens":7}}')
        agy, agy_usage = bridge.extract_usage("agy", '{"response":"Done","usage":{"input_tokens":10,"output_tokens":4,"thinking_tokens":2,"total_tokens":14}}')
        self.assertEqual((claude, claude_usage["cached_input_tokens"]), ("Done", 7))
        self.assertEqual((agy, agy_usage["reasoning_tokens"], agy_usage["total_tokens"]), ("Done", 2, 14))

    def test_opencode_step_usage_and_missing_usage_label(self):
        raw = '{"type":"step_finish","part":{"tokens":{"input":30,"output":8,"reasoning":3,"cache":{"read":20,"write":1}}}}'
        _, usage = bridge.extract_usage("opencode", raw)
        self.assertEqual(usage["input_tokens"], 30)
        self.assertEqual(usage["cached_input_tokens"], 20)
        self.assertEqual(usage["reasoning_tokens"], 3)
        self.assertIn("not reported", bridge.usage_summary(None))

    def test_extract_usage_preserves_truncation_marker(self):
        raw = "...[earlier output truncated]\n" + '{"result":"Done","usage":{"input_tokens":4,"output_tokens":2}}'
        answer, usage = bridge.extract_usage("claude", raw)
        self.assertEqual(answer, "...[earlier output truncated]\nDone")
        self.assertEqual(usage, {"input_tokens": 4, "output_tokens": 2})

    def test_usage_ledger_groups_calls_without_storing_prompts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "usage.sqlite3")
            with mock.patch.object(bridge, "USAGE_DB", path):
                bridge.store_usage("task-demo", "codex", "gpt-6-luna", "implement", 0, False, 2.5,
                                   {"input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 60})
                bridge.store_usage("task-demo", "claude", "sonnet", "research", 0, False, 1.0,
                                   {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60})
                detail = bridge.usage_report({"task_id": "task-demo"})
                recent = bridge.usage_report({"limit": 5})
            self.assertIn("2 calls", detail)
            self.assertIn("codex / gpt-6-luna: 1 calls, 1 with usage reported", detail)
            self.assertIn("input 100 (1/1)", detail)
            self.assertIn("claude / sonnet: 1 calls, 1 with usage reported", detail)
            self.assertIn("total 60 (1/1)", detail)
            self.assertNotIn("150", detail)
            self.assertIn("each provider reports them", detail)
            self.assertNotIn("subset", detail)
            self.assertIn("task-demo", recent)
            self.assertIn("  - codex / gpt-6-luna", recent)
            with contextlib.closing(sqlite3.connect(path)) as database:
                columns = {row[1] for row in database.execute("PRAGMA table_info(agent_calls)")}
            self.assertNotIn("prompt", columns)
            self.assertNotIn("response", columns)

    def test_custom_agent_parser_reuses_structured_extraction(self):
        config = {
            "agents": {
                "my-claude": {
                    "command": "my-claude", "label": "My Claude", "parser": "claude",
                    "args": {"research": ["--plan"], "implement": ["--edit"]},
                    "task_args": {"research": ["{task}"], "implement": ["{task}"]},
                }
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            with open(path, "w", encoding="utf-8") as output:
                json.dump(config, output)
            agents, _, _ = bridge.load_settings(path)
        with mock.patch.object(bridge, "AGENTS", agents):
            answer, usage = bridge.extract_usage("my-claude", '{"result":"OK","usage":{"input_tokens":5,"output_tokens":2}}')
        self.assertEqual(answer, "OK")
        self.assertEqual(usage, {"input_tokens": 5, "output_tokens": 2})


class UsageGroupingTests(unittest.TestCase):
    def store(self, path, task_id, agent, model, usage):
        with mock.patch.object(bridge, "USAGE_DB", path):
            bridge.store_usage(task_id, agent, model, "implement", 0, False, 1.0, usage)

    def test_mixed_agents_are_never_summed_together(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "usage.sqlite3")
            self.store(path, "task-mix", "codex", "gpt-a", {"input_tokens": 100, "cached_input_tokens": 80})
            self.store(path, "task-mix", "claude", "sonnet", {"input_tokens": 50, "cache_write_tokens": 7})
            with mock.patch.object(bridge, "USAGE_DB", path):
                detail = bridge.usage_report({"task_id": "task-mix"})
                recent = bridge.usage_report({"limit": 5})
        for text in (detail, recent):
            self.assertIn("codex / gpt-a: 1 calls, 1 with usage reported | input 100 (1/1), output unavailable (0/1), cached input 80 (1/1)", text)
            self.assertIn("claude / sonnet: 1 calls, 1 with usage reported | input 50 (1/1), output unavailable (0/1), cached input unavailable (0/1), cache write 7 (1/1)", text)
            self.assertNotIn("150", text)

    def test_same_agent_with_different_models_is_split(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "usage.sqlite3")
            self.store(path, "task-models", "codex", "gpt-research", {"input_tokens": 10})
            self.store(path, "task-models", "codex", "gpt-implement", {"input_tokens": 20})
            with mock.patch.object(bridge, "USAGE_DB", path):
                detail = bridge.usage_report({"task_id": "task-models"})
        self.assertIn("codex / gpt-research: 1 calls, 1 with usage reported | input 10 (1/1)", detail)
        self.assertIn("codex / gpt-implement: 1 calls, 1 with usage reported | input 20 (1/1)", detail)
        self.assertNotIn("input 30", detail)

    def test_missing_fields_stay_unavailable_while_zero_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "usage.sqlite3")
            self.store(path, "task-zero", "agy", "model-x", {"input_tokens": 0, "output_tokens": 5})
            self.store(path, "task-zero", "agy", "model-x", {"output_tokens": 3})
            with mock.patch.object(bridge, "USAGE_DB", path):
                detail = bridge.usage_report({"task_id": "task-zero"})
                recent = bridge.usage_report({"limit": 5})
        line = "agy / model-x: 2 calls, 2 with usage reported | input 0 (1/2), output 8 (2/2), cached input unavailable (0/2)"
        self.assertIn(line, detail)
        self.assertIn("  - " + line, recent)
        self.assertIn("reasoning unavailable (0/2)", detail)

    def test_recent_summary_lists_each_task_and_respects_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "usage.sqlite3")
            self.store(path, "task-old", "codex", "gpt-a", {"input_tokens": 1})
            self.store(path, "task-new", "codex", "gpt-a", {"input_tokens": 2})
            self.store(path, "task-new", "claude", "sonnet", {"input_tokens": 3})
            with mock.patch.object(bridge, "USAGE_DB", path):
                recent = bridge.usage_report({"limit": 5})
                latest_only = bridge.usage_report({"limit": 1})
        self.assertLess(recent.index("task_id=task-new"), recent.index("task_id=task-old"))
        self.assertIn("  - codex / gpt-a: 1 calls, 1 with usage reported | input 2 (1/1)", recent)
        self.assertIn("  - claude / sonnet: 1 calls, 1 with usage reported | input 3 (1/1)", recent)
        self.assertIn("task_id=task-new", latest_only)
        self.assertNotIn("task-old", latest_only)


class BudgetTests(unittest.TestCase):
    def test_budget_counts_parallel_calls_and_rejects_the_fifth(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "usage.sqlite3")
            bridge.reserve_agent_calls("task-budget", ["agy", "claude"], path)
            bridge.reserve_agent_calls("task-budget", ["opencode"], path)
            bridge.reserve_agent_calls("task-budget", ["agy"], path)
            with self.assertRaisesRegex(ValueError, "used 4/4"):
                bridge.reserve_agent_calls("task-budget", ["claude"], path)
            with contextlib.closing(sqlite3.connect(path)) as database:
                row = database.execute("SELECT calls_reserved FROM task_agent_budgets WHERE task_id = ?",
                                       ("task-budget",)).fetchone()
        self.assertEqual(row[0], 4)

    def test_budget_limits_distinct_peer_agents(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "usage.sqlite3")
            bridge.reserve_agent_calls("task-peers", ["agy", "claude", "opencode"], path)
            with self.assertRaisesRegex(ValueError, "limit is 3"):
                bridge.reserve_agent_calls("task-peers", ["codex"], path)

    def test_task_budgets_isolated_within_same_chat(self):
        with tempfile.TemporaryDirectory() as directory:
            usage_path = os.path.join(directory, "usage.sqlite3")
            args_a = {"task": "research", "cwd": directory, "agent": "agy", "mode": "research",
                      "task_id": "task-a", "session_id": "same-chat"}
            args_b = {"task": "research", "cwd": directory, "agent": "agy", "mode": "research",
                      "task_id": "task-b", "session_id": "same-chat"}
            with mock.patch.object(bridge, "HOME", os.path.realpath(directory)), \
                    mock.patch.object(bridge, "USAGE_DB", usage_path), \
                    mock.patch.object(bridge, "execute", return_value=(0, "ok", False, {}, True)):
                for _ in range(4):
                    bridge.call_tool("delegate_agent", args_a)
                with self.assertRaisesRegex(ValueError, "used 4/4"):
                    bridge.call_tool("delegate_agent", args_a)
                bridge.call_tool("delegate_agent", args_b)
            self.assertIn("4/4 calls used", bridge.session_budget_line("task-a", usage_path))
            self.assertIn("1/4 calls used", bridge.session_budget_line("task-b", usage_path))

    def test_tool_call_is_rejected_before_fifth_agent_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            usage_path = os.path.join(directory, "usage.sqlite3")
            args = {"task": "research", "cwd": directory, "agent": "agy", "mode": "research",
                    "task_id": "task-one", "session_id": "chat-one"}
            with mock.patch.object(bridge, "HOME", os.path.realpath(directory)), \
                    mock.patch.object(bridge, "USAGE_DB", usage_path), \
                    mock.patch.object(bridge, "execute", return_value=(0, "ok", False, {}, True)) as execute:
                for _ in range(4):
                    bridge.call_tool("delegate_agent", args)
                with self.assertRaisesRegex(ValueError, "used 4/4"):
                    bridge.call_tool("delegate_agent", args)
        self.assertEqual(execute.call_count, 4)

    def test_agent_calls_require_a_stable_task_id(self):
        with self.assertRaisesRegex(ValueError, "task_id is required"):
            bridge.required_task_id({})
        self.assertEqual(bridge.required_task_id({"task_id": "task-ok"}), "task-ok")
        with self.assertRaisesRegex(ValueError, "session_id is required"):
            bridge.required_session_id({})
        self.assertEqual(bridge.required_session_id({"session_id": "chat-ok"}), "chat-ok")

    def test_session_limits_can_be_configured_and_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            with open(path, "w", encoding="utf-8") as output:
                json.dump({"max_session_calls": 8, "max_session_peers": 4}, output)
            _, _, _, max_calls, max_peers = bridge.load_config(path)
            self.assertEqual((max_calls, max_peers), (8, 4))

            with open(path, "w", encoding="utf-8") as output:
                json.dump({"max_session_calls": 0}, output)
            with self.assertRaisesRegex(ValueError, "positive integer"):
                bridge.load_config(path)


class ProtocolTests(unittest.TestCase):
    def call(self, request):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            bridge.handle(request)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_initialize_advertises_server(self):
        response = self.call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})[0]
        self.assertEqual(response["result"]["serverInfo"]["name"], "agent-orchestrator")
        self.assertEqual(response["result"]["serverInfo"]["version"], "0.4.5")
        self.assertIn("session_id", response["result"]["instructions"])

    def test_invalid_tool_name_returns_json_rpc_error(self):
        response = self.call({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": []}})[0]
        self.assertEqual(response["error"]["code"], -32602)

    def test_notification_has_no_response(self):
        response = self.call({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(response, [])

    def test_tool_validation_error_uses_mcp_error_result(self):
        args = {"task": "", "cwd": os.getcwd(), "agent": "agy", "mode": "research",
                "task_id": "task-error", "session_id": "chat-error"}
        output = io.StringIO()
        with contextlib.redirect_stdout(output), mock.patch.object(bridge, "available_agents", return_value={"agy": {}}):
            bridge.handle({"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                           "params": {"name": "delegate_agent", "arguments": args}})
        response = json.loads(output.getvalue())
        self.assertNotIn("error", response)
        self.assertTrue(response["result"]["isError"])

    def test_cancel_notification_sets_event_and_suppresses_tool_response(self):
        started, release = threading.Event(), threading.Event()
        output = io.StringIO()
        def slow_call(name, args, request_id=None, cancel_event=None):
            started.set()
            release.wait(2)
            return bridge.text_result("finished")
        with contextlib.redirect_stdout(output), concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool, \
                mock.patch.object(bridge, "call_tool", side_effect=slow_call):
            bridge.handle({"jsonrpc": "2.0", "id": 11, "method": "tools/call",
                           "params": {"name": "usage_report", "arguments": {}}}, pool)
            self.assertTrue(started.wait(1))
            bridge.handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                           "params": {"requestId": 11, "reason": "client cancelled"}}, pool)
            release.set()
            deadline = time.monotonic() + 1
            while 11 in bridge.MCP_REQUESTS and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(output.getvalue(), "")
        self.assertNotIn(11, bridge.MCP_REQUESTS)


    def test_host_orchestrator_is_excluded_from_tools(self):
        with mock.patch.object(bridge, "ORCHESTRATOR", "claude"):
            tools = bridge.tools_for_host()
        delegate = next(item for item in tools if item["name"] == "delegate_agent")
        self.assertNotIn("claude", delegate["inputSchema"]["properties"]["agent"]["enum"])
        self.assertIn("agy", delegate["inputSchema"]["properties"]["agent"]["enum"])
        self.assertIn("profile", delegate["inputSchema"]["properties"])
        self.assertIn("native", delegate["inputSchema"]["properties"]["profile"]["enum"])

    def test_codex_is_peer_but_excluded_when_it_is_the_host(self):
        with mock.patch.object(bridge, "ORCHESTRATOR", "claude"):
            claude_tools = bridge.tools_for_host()
        delegate = next(item for item in claude_tools if item["name"] == "delegate_agent")
        self.assertIn("codex", delegate["inputSchema"]["properties"]["agent"]["enum"])
        with mock.patch.object(bridge, "ORCHESTRATOR", "codex"):
            codex_tools = bridge.tools_for_host()
        delegate = next(item for item in codex_tools if item["name"] == "delegate_agent")
        self.assertNotIn("codex", delegate["inputSchema"]["properties"]["agent"]["enum"])

    def test_agent_tool_descriptions_include_cost_aware_default(self):
        tools = {item["name"]: item for item in bridge.tools_for_host()}
        self.assertIn("четыре запуска агента", tools["consult_agents"]["description"])
        self.assertIn("только если независимые мнения могут изменить", tools["consult_agents"]["description"])
        self.assertIn("повторяй вызов лишь после сбоя", tools["delegate_agent"]["description"])
        self.assertIn("task_id", tools["consult_agents"]["inputSchema"]["required"])
        self.assertIn("session_id", tools["consult_agents"]["inputSchema"]["required"])
        self.assertIn("task_id", tools["delegate_agent"]["inputSchema"]["required"])
        self.assertIn("session_id", tools["delegate_agent"]["inputSchema"]["required"])


class ProcessCancellationTests(unittest.TestCase):
    def test_cancellation_stops_local_child_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            request_id = "local-cancel-test"
            cancel_event = threading.Event()
            result_box = []
            with bridge.MCP_STATE_LOCK:
                bridge.MCP_REQUESTS[request_id] = cancel_event
            command = [os.sys.executable, "-c", "import time; time.sleep(30)"]
            with mock.patch.object(bridge, "cli_command", return_value=command), \
                    mock.patch.object(bridge, "USAGE_DB", os.path.join(directory, "usage.sqlite3")):
                worker = threading.Thread(target=lambda: result_box.append(
                    bridge.execute("agy", "sleep", "research", directory, 10, "native",
                                   "task-cancel-test", request_id, cancel_event)))
                worker.start()
                deadline = time.monotonic() + 2
                while not bridge.ACTIVE_CHILDREN_BY_REQUEST.get(request_id) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(bridge.ACTIVE_CHILDREN_BY_REQUEST.get(request_id))
                self.assertTrue(bridge.cancel_request(request_id))
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(result_box[0][0], 130)
            with bridge.MCP_STATE_LOCK:
                bridge.MCP_REQUESTS.pop(request_id, None)


    def test_bounded_stream_keeps_tail_within_limit(self):
        stream = io.BytesIO(b"A" * 200 + b"TAIL")
        collect, read_text = bridge.read_bounded_stream(stream, max_bytes=32)
        collect()
        text = read_text()
        self.assertTrue(text.startswith("...[earlier output truncated]\n"))
        self.assertTrue(text.endswith("TAIL"))
        body = text.split("\n", 1)[1]
        self.assertEqual(len(body.encode("utf-8")), 32)

    def test_bounded_stream_marks_truncation_across_multiple_and_exact_chunks(self):
        class ChunkStream:
            def __init__(self, chunks):
                self._chunks = iter(chunks)
            def read(self, _size):
                return next(self._chunks, b"")

        collect, read_text = bridge.read_bounded_stream(ChunkStream([b"HEAD", b"X" * 8]), max_bytes=8)
        collect()
        self.assertEqual(read_text(), "...[earlier output truncated]\n" + "X" * 8)

        collect2, read_text2 = bridge.read_bounded_stream(ChunkStream([b"12345", b"67890", b"AB"]), max_bytes=8)
        collect2()
        self.assertEqual(read_text2(), "...[earlier output truncated]\n567890AB")

    def test_stop_active_children_escalates_to_sigkill(self):
        request_id = "shutdown-escalation-test"
        cancel_event = threading.Event()
        with bridge.MCP_STATE_LOCK:
            bridge.MCP_REQUESTS[request_id] = cancel_event
            bridge.ACTIVE_CHILD_GROUPS.add(999999)
        try:
            with mock.patch.object(bridge, "signal_child_group") as kill_mock:
                bridge.stop_active_children(grace_seconds=0.05)
            signals = [call.args[1] for call in kill_mock.call_args_list]
            self.assertEqual(signals, [bridge.signal.SIGTERM, bridge.signal.SIGKILL])
            self.assertTrue(cancel_event.is_set())
        finally:
            with bridge.MCP_STATE_LOCK:
                bridge.ACTIVE_CHILD_GROUPS.discard(999999)
                bridge.MCP_REQUESTS.pop(request_id, None)

    def test_drain_reader_signals_stuck_grandchild_group(self):
        fake_reader = mock.Mock()
        fake_reader.is_alive.side_effect = [True, True]
        with mock.patch.object(bridge, "signal_child_group") as kill_mock:
            bridge.drain_reader(fake_reader, 12345)
        self.assertEqual(
            [call.args for call in kill_mock.call_args_list],
            [(12345, bridge.signal.SIGTERM), (12345, bridge.signal.SIGKILL)],
        )


if __name__ == "__main__":
    unittest.main()
