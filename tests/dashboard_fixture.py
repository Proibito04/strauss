"""Serve the built dashboard against a disposable ledger for browser tests."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    with tempfile.TemporaryDirectory(prefix="strauss-browser-test-") as directory:
        home = Path(directory)
        os.environ.update(HOME=directory, XDG_DATA_HOME=str(home / "data"), XDG_CONFIG_HOME=str(home / "config"),
                          AGENT_ORCHESTRATOR_HOST="codex", CLAUDE_BIN=sys.executable,
                          GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        repo = home / "parser"
        repo.mkdir()
        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], check=True)

        git("init", "-q")
        (repo / "parser.py").write_text("def parse(value):\n    return value.split()\n")
        git("add", "parser.py")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "base")
        worker = home / "worker.py"
        worker.write_text(
            "from pathlib import Path\nimport json\n"
            "Path('regression.txt').write_text('empty input handled\\n')\n"
            "print(json.dumps({'type':'result','result':'Verified the empty input case.',"
            "'session_id':'35526aba-eb40-4758-8ee8-dbec581ac9d3','usage':{'input_tokens':42,'output_tokens':0}}))\n"
        )
        config = home / "config" / "agent-orchestrator" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"agents": {"claude": {"args": {"implement": [str(worker)]}}}}))
        from src import agent_orchestrator as bridge
        from src.dashboard_api import app

        def call(name, **args):
            result = bridge.call_tool(name, args)
            if result["isError"]:
                raise RuntimeError(result["structuredContent"])
            return result["structuredContent"]

        def submit(task_id, title, prompt, **options):
            return call("delegate_agent", task_id=task_id, session_id="fixture-chat", agent="claude",
                        mode="implement", cwd=str(repo), title=title, task=prompt, **options)

        def wait_for_review(task_id):
            deadline = time.monotonic() + 15
            while True:
                task = call("task_status", task_id=task_id)
                if task["status"] == "awaiting_review":
                    return task
                if task["status"] not in ("queued", "running") or time.monotonic() >= deadline:
                    raise RuntimeError(f"Unable to prepare browser fixture: {task}")
                time.sleep(0.05)

        try:
            submit("parser-101", "Handle empty parser input", "Cover the empty input regression in the parser.")
            wait_for_review("parser-101")
            submit("follow-up", "Update release notes", "Document the fix.", dependencies=["parser-101"])
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.test")
            git("branch", "reviewed-fix")
            submit("archived-task", "Integrated parser fix", "Cover the empty input regression.")
            archived = wait_for_review("archived-task")
            key = {"task_id": "archived-task", "review_id": call("get_diff", task_id="archived-task")["review_id"]}
            call("approve_task", **key)
            call("integrate_task", **key, target_branch="reviewed-fix", expected_head=archived["base_commit"])
            call("cleanup_task", **key)
        finally:
            subprocess.run([sys.executable, str(ROOT / "src" / "task_service.py"), "stop"],
                           check=True, timeout=10)
        uvicorn.run(app, host="127.0.0.1", port=18765, access_log=False)


if __name__ == "__main__":
    main()
