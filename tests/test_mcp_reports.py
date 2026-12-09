"""Contract checks for the structured results of the upstream MCP tools."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from src import agent_orchestrator as bridge


class ReportToolsTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(bridge, "USAGE_DB", str(Path(directory) / "usage.sqlite3")))
        self.enterContext(mock.patch.object(bridge, "HOME", directory))
        self.directory = directory

    def usage(self, **args):
        return bridge.call_tool("usage_report", args)["structuredContent"]

    def test_usage_pages_have_independent_group_offsets_and_nullable_counters(self):
        for agent, model, input_tokens in [("claude", "first", 0), ("claude", "first", 5),
                                           ("codex", "second", 17)]:
            bridge.store_usage("feature", agent, model, "implement", 0, False, 1, {"input_tokens": input_tokens})
        first = self.usage(task_id="feature", limit=1)
        self.assertEqual((first["next_offset"], first["next_group_offset"], first["total_calls"]), (1, 1, 3))
        self.assertEqual(first["calls"][0]["usage"]["input_tokens"], 0)
        self.assertEqual(first["groups"][0]["sums"]["input_tokens"], 5)
        self.assertIsNone(first["groups"][0]["sums"]["output_tokens"])
        last = self.usage(task_id="feature", offset=2, group_offset=1, limit=1)
        self.assertIsNone(last["next_offset"])
        self.assertIsNone(last["next_group_offset"])
        self.assertEqual(last["calls"][0]["agent"], "codex")
        self.assertEqual(last["groups"][0]["sums"]["input_tokens"], 17)
        filtered = self.usage(task_id="feature", agent="claude", model="first")
        self.assertEqual(filtered["total_calls"], 2)

    def test_recent_pages_include_only_bounded_model_previews(self):
        bridge.store_usage("old", "codex", "one", "research", 0, False, 1, None)
        for i in range(6):
            bridge.store_usage("recent", "claude", str(i), "implement", 0, False, 1, {"total_tokens": i})
        recent = self.usage(limit=1)
        self.assertEqual(recent["next_offset"], 1)
        task = recent["tasks"][0]
        self.assertEqual(task["task_id"], "recent")
        self.assertEqual(len(task["groups"]), 4)
        self.assertEqual(task["next_group_offset"], 4)
        self.assertEqual(self.usage(limit=1, offset=1)["tasks"][0]["task_id"], "old")
        self.assertEqual(self.usage(repository="/absent")["tasks"], [])

    def test_catalog_distinguishes_configured_and_available_peers(self):
        with mock.patch.object(bridge, "ORCHESTRATOR", "codex"), \
                mock.patch.object(bridge, "agent_binary", side_effect=RuntimeError("missing")):
            result = bridge.call_tool("agent_catalog", {})
        data = result["structuredContent"]
        self.assertEqual(data["orchestrator"], "codex")
        self.assertNotIn("codex", [peer["agent"] for peer in data["agents"]])
        self.assertTrue(any(peer["agent"] == "claude" and not peer["installed"] for peer in data["agents"]))
        self.assertIn("claude", result["content"][0]["text"])

    def test_research_and_consult_results(self):
        common = dict(task_id="research", session_id="chat", task="Inspect", cwd=self.directory)

        def run(agent, *_args, **_kwargs):
            if agent == "agy":
                raise OSError("password=hidden")
            return 0, "Answer", False, {"input_tokens": 0}, True

        with mock.patch.object(bridge, "execute", side_effect=run):
            solo = bridge.call_tool("delegate_agent", dict(common, agent="claude", mode="research"))
            parallel = bridge.call_tool("consult_agents", dict(common, agents=["agy", "claude"]))
        self.assertEqual(solo["structuredContent"]["usage"], {"input_tokens": 0})
        self.assertEqual(solo["structuredContent"]["output"], "Answer")
        rows = parallel["structuredContent"]["results"]
        self.assertEqual([row["agent"] for row in rows], ["agy", "claude"])
        self.assertIsNone(rows[0]["exit_code"])
        self.assertNotIn("hidden", str(parallel))
        self.assertFalse(parallel["isError"])


if __name__ == "__main__":
    unittest.main()
