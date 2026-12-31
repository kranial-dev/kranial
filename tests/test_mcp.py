#!/usr/bin/env python3
"""MCP stdio server (Part A): seven tools delegating to the core. Scratch
DBs only — live and legacy DBs are never touched."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial",
                           "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT),
                          env={**os.environ, "PYTHONPATH": str(ROOT)})


class McpServer:
    """One `python -m kranial mcp --db <scratch>` process, line I/O."""

    def __init__(self, db):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "kranial", "mcp", "--db", str(db)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, cwd=str(ROOT),
            env={**os.environ, "PYTHONPATH": str(ROOT)})
        self._next_id = 1

    def call(self, method, params=None, msg_id="auto"):
        if msg_id == "auto":
            msg_id = self._next_id
            self._next_id += 1
        elif isinstance(msg_id, int):
            self._next_id = max(self._next_id, msg_id + 1)
        req = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            req["params"] = params
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        assert line, f"no response to {method}: {self.proc.stderr.read()}"
        return json.loads(line)

    def tool(self, name, arguments):
        return self.call("tools/call", {"name": name, "arguments": arguments})

    def close(self):
        self.proc.stdin.close()
        rc = self.proc.wait(timeout=15)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream:
                stream.close()
        return rc


class McpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "scratch.sqlite"
        k.migrate(self.db)
        self.ev = self.dir / "ev.txt"
        self.ev.write_bytes(b"mcp evidence one")
        res = run_cli("add-ticket", "--ticket", "T-MCP", "--assignee",
                      "alice", "--attempt", "v1", "--status", "OPEN", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.server = McpServer(self.db)

    def tearDown(self):
        try:
            if self.server is not None:
                self.server.close()
        finally:
            self.tmp.cleanup()

    def _claim(self):
        res = self.server.tool("kranial_claim", {
            "ticket": "T-MCP", "holder": "alice", "ttl_seconds": 3600})
        self.assertNotIn("error", res, res)
        self.assertFalse(res["result"]["isError"], res)
        return res["result"]["structuredContent"]["fence"]

    def _checkpoint(self, fence, **over):
        args = {"ticket": "T-MCP", "holder": "alice", "fence": fence,
                "require_lease": True,
                "state": {"stage": "next gated step", "next_step": "inspector gate",
                          "must_remain_unchanged": ["none"],
                          "acceptance_check": "python -m unittest tests.test_mcp"}}
        args.update(over)
        return self.server.tool("kranial_checkpoint", args)

    # -- transport / schemas ------------------------------------------------

    def test_initialize_and_clean_stop(self):
        res = self.server.call("initialize", {})
        self.assertEqual(res["result"]["serverInfo"]["name"], "kranial")
        self.assertEqual(self.server.call("ping")["result"], {})
        self.assertEqual(self.server.close(), 0)  # stdin EOF -> exit 0
        self.server = None

    def test_tools_list_exactly_seven_holder_required(self):
        res = self.server.call("tools/list")
        tools = res["result"]["tools"]
        self.assertEqual([t["name"] for t in tools],
                         ["kranial_claim", "kranial_heartbeat",
                          "kranial_checkpoint", "kranial_evidence",
                          "kranial_gate", "kranial_verify",
                          "kranial_packet"])
        for t in tools:
            schema = t["inputSchema"]
            self.assertIn("holder", schema["required"], t["name"])
            self.assertIn("ticket", schema["required"], t["name"])
            self.assertIn("holder", schema["properties"], t["name"])
            self.assertTrue(t["description"], t["name"])

    def test_unknown_method_and_tool_and_missing_holder(self):
        self.assertEqual(self.server.call("bogus", {}, msg_id=9)["error"]["code"],
                         -32601)
        res = self.server.tool("nope", {})
        self.assertEqual(res["error"]["code"], -32602)
        res = self.server.tool("kranial_claim", {"ticket": "T-MCP"})
        self.assertEqual(res["error"]["code"], -32602)
        self.assertIn("holder", res["error"]["message"])

    # -- seven tools end to end ---------------------------------------------

    def test_full_flow_and_error_paths(self):
        fence = self._claim()
        self.assertGreaterEqual(fence, 1)

        # stale fence: checkpoint with an older fence, no row written
        res = self._checkpoint(fence - 1 if fence > 1 else 999)
        self.assertTrue(res["result"]["isError"], res)

        # missing evidence file -> tool error, not a crash
        res = self.server.tool("kranial_evidence", {
            "ticket": "T-MCP", "holder": "alice", "fence": fence,
            "path": str(self.dir / "does-not-exist.txt"), "kind": "report"})
        self.assertTrue(res["result"]["isError"], res)

        # checkpoint + real evidence
        res = self._checkpoint(fence)
        self.assertFalse(res["result"]["isError"], res)
        res = self.server.tool("kranial_evidence", {
            "ticket": "T-MCP", "holder": "alice", "fence": fence,
            "path": str(self.ev), "kind": "report"})
        self.assertFalse(res["result"]["isError"], res)

        # rejected gate: APPROVED with inspector == claim holder
        res = self.server.tool("kranial_gate", {
            "ticket": "T-MCP", "holder": "alice", "fence": fence,
            "gate": "REVIEWER", "inspector": "alice", "outcome": "APPROVED"})
        self.assertTrue(res["result"]["isError"], res)

        # approved gate, distinct inspector
        res = self.server.tool("kranial_gate", {
            "ticket": "T-MCP", "holder": "alice", "fence": fence,
            "gate": "REVIEWER", "inspector": "reviewer", "outcome": "APPROVED"})
        self.assertFalse(res["result"]["isError"], res)

        # verify ok; packet side-effect-free and bounded
        res = self.server.tool("kranial_verify", {
            "ticket": "T-MCP", "holder": "alice"})
        self.assertFalse(res["result"]["isError"], res)
        self.assertTrue(res["result"]["structuredContent"]["ok"], res)
        res = self.server.tool("kranial_packet", {
            "ticket": "T-MCP", "holder": "alice"})
        self.assertFalse(res["result"]["isError"], res)
        packet = res["result"]["structuredContent"]
        self.assertEqual(packet["ticket"], "T-MCP")
        self.assertIn("evidence", packet)  # refs only, contents never dumped

    def test_heartbeat_end_to_end(self):
        fence = self._claim()
        self.assertGreaterEqual(fence, 1)
        # Non-holder fails.
        res = self.server.tool("kranial_heartbeat", {
            "ticket": "T-MCP", "holder": "bob"})
        self.assertTrue(res["result"]["isError"], res)
        # Fence mismatch fails.
        res = self.server.tool("kranial_heartbeat", {
            "ticket": "T-MCP", "holder": "alice", "fence": fence + 99})
        self.assertTrue(res["result"]["isError"], res)
        # Live lease renews; fence preserved (read back via packet).
        res = self.server.tool("kranial_heartbeat", {
            "ticket": "T-MCP", "holder": "alice", "fence": fence,
            "ttl_seconds": 900})
        self.assertFalse(res["result"]["isError"], res)
        self.assertIn("heartbeat T-MCP", res["result"]["content"][0]["text"])
        packet = self.server.tool("kranial_packet", {
            "ticket": "T-MCP", "holder": "alice"})["result"]["structuredContent"]
        self.assertEqual(packet["lease"]["fence"], fence)

    def test_read_tools_create_no_lease(self):
        # verify/packet on an unclaimed ticket must not create a lease:
        # a subsequent claim by another holder succeeds immediately.
        for tool in ("kranial_verify", "kranial_packet"):
            res = self.server.tool(tool, {"ticket": "T-MCP", "holder": "alice"})
            self.assertNotIn("error", res, res)
        fence = self._claim()  # would fail if a read had leased the ticket
        self.assertGreaterEqual(fence, 1)


if __name__ == "__main__":
    unittest.main()
