#!/usr/bin/env python3
"""Minimal stdio MCP client for the pinned playwright-mcp checkout in tools/."""
import json
import subprocess
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DEFAULT_CLI = BASE / "tools" / "playwright-mcp" / "cli.js"


class StdioMCP:
    def __init__(self, cli=None, cdp_endpoint="http://127.0.0.1:9223", extra_args=None):
        self.cli = Path(cli) if cli else DEFAULT_CLI
        if not self.cli.exists():
            raise RuntimeError("playwright-mcp cli.js not found: %s" % self.cli)
        args = ["node", str(self.cli), "--cdp-endpoint", cdp_endpoint,
                "--isolated", "--image-responses", "omit"]
        if extra_args:
            args += list(extra_args)
        self.proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", bufsize=1, cwd=str(BASE))
        self._id = 0
        self.stderr_lines = []
        self._stderr_lock = threading.Lock()
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _drain_stderr(self):
        for line in self.proc.stderr:
            with self._stderr_lock:
                self.stderr_lines.append(line.rstrip())
                if len(self.stderr_lines) > 300:
                    del self.stderr_lines[:100]

    def stderr_tail(self, n=12):
        with self._stderr_lock:
            return "\n".join(self.stderr_lines[-n:])

    def _send(self, obj):
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params=None, timeout=60.0):
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                    "params": params or {}})
        t0 = time.time()
        while time.time() - t0 < timeout:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("mcp stdout closed; stderr=%s" % self.stderr_tail())
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("id") == rid:
                if msg.get("error"):
                    raise RuntimeError("mcp error: %s" % (msg["error"],))
                return msg.get("result") or {}
        raise TimeoutError("mcp timeout after %.1fs: %s" % (timeout, method))

    def notify(self, method, params=None):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def initialize(self):
        r = self.request("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "scheduler-pw-mcp", "version": "1.0"}})
        self.notify("notifications/initialized")
        return r

    def list_tools(self):
        return [t.get("name") for t in self.request("tools/list").get("tools", [])]

    def call(self, name, arguments=None, timeout=60.0):
        r = self.request("tools/call", {"name": name, "arguments": arguments or {}},
                         timeout=timeout)
        text = "".join(c.get("text", "") for c in (r.get("content") or [])
                       if c.get("type") == "text")
        if r.get("isError"):
            raise RuntimeError("mcp tool %s isError: %s" % (name, text[:300]))
        return r, text

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass