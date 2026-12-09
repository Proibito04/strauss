import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "linux", "The worker image runs Linux")
class WorkerProtocolTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.workspace = Path(self.dir.name)
        socket_path = self.workspace / "mcp.sock"
        self.server = subprocess.Popen(
            [sys.executable, "-c",
             "from src.worktree_mcp import serve; import sys; serve(*sys.argv[1:])",
             str(socket_path), str(self.workspace)],
            cwd=ROOT, start_new_session=True,
        )
        self.addCleanup(self.stop_server)
        for _ in range(300):
            if socket_path.exists():
                break
            self.assertIsNone(self.server.poll())
            time.sleep(0.01)
        self.assertEqual(socket_path.stat().st_mode & 0o777, 0o600)
        self.socket_path = socket_path

    def stop_server(self):
        if self.server.poll() is None:
            os.killpg(self.server.pid, signal.SIGKILL)
        self.server.wait()

    def connect(self):
        client = socket.socket(socket.AF_UNIX)
        client.settimeout(10)
        client.connect(str(self.socket_path))
        self.addCleanup(client.close)
        stream = client.makefile("rwb")
        self.addCleanup(stream.close)
        client.close()  # The buffered stream now owns the connected descriptor.
        return stream

    def request(self, stream, method, params=None):
        data = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            data["params"] = params
        stream.write(json.dumps(data).encode() + b"\n")
        stream.flush()
        return json.loads(stream.readline())

    def run_tool(self, stream, command, **options):
        return self.request(stream, "tools/call", {
            "name": "run", "arguments": {"command": command, **options},
        })

    def test_negotiates_protocol_validates_requests_and_reconnects(self):
        stream = self.connect()
        response = self.request(stream, "initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(response["result"]["protocolVersion"], "2025-03-26")
        stream.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        listed = self.request(stream, "tools/list")["result"]["tools"]
        self.assertEqual([tool["name"] for tool in listed], ["run"])
        stream.write(b"{broken\n")
        stream.flush()
        self.assertEqual(json.loads(stream.readline())["error"]["code"], -32700)
        for method, params, code in [("unknown", {}, -32601), ("tools/call", {"name":"bogus"}, -32602)]:
            self.assertEqual(self.request(stream, method, params)["error"]["code"], code)
        self.assertEqual(self.run_tool(stream, "true", timeout=False)["error"]["code"], -32602)
        stream.close()
        self.assertIn("result", self.request(self.connect(), "ping"))

    def test_work_is_persistent_and_output_and_exit_status_are_reported(self):
        stream = self.connect()
        result = self.run_tool(stream, "printf 'built successfully' > build.log")["result"]
        self.assertFalse(result["isError"])
        result = self.run_tool(stream, "cat build.log; exit 23")["result"]
        self.assertTrue(result["isError"])
        self.assertIn("Exit code 23\nbuilt successfully", result["content"][0]["text"])
        result = self.run_tool(stream, "head -c 1000000 /dev/zero | tr '\\000' '.'")["result"]
        self.assertFalse(result["isError"])
        self.assertIn("earlier output bytes omitted", result["content"][0]["text"])
        self.assertLess(len(result["content"][0]["text"]), 66000)

    def test_timeout_and_detached_children_are_reaped(self):
        stream = self.connect()
        result = self.run_tool(stream, "sleep 10", timeout=1)["result"]
        self.assertTrue(result["isError"])
        self.assertIn("Timed out", result["content"][0]["text"])
        result = self.run_tool(stream, "setsid sleep 30 & echo $! > child.pid")["result"]
        self.assertFalse(result["isError"])
        child = int((self.workspace / "child.pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
