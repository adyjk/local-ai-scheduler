"""Small authenticated MCP client for probe scripts (streamable HTTP)."""
import json
import urllib.request

from mcp_auth import auth_header

MCP_URL = "http://127.0.0.1:8000/mcp"


class MCPClient:
    def __init__(self, url=MCP_URL, timeout=30):
        self.url = url
        self.timeout = timeout
        self.sid = None
        self._id = 0

    def post(self, payload, timeout=None):
        self._id += 1
        payload = dict(payload)
        payload.setdefault("id", self._id)
        h = {"Content-Type": "application/json",
             "Accept": "application/json, text/event-stream"}
        h.update(auth_header())
        if self.sid:
            h["mcp-session-id"] = self.sid
        req = urllib.request.Request(
            self.url, json.dumps(payload).encode("utf-8"), h, method="POST")
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
            sid = r.headers.get("mcp-session-id")
            raw = r.read().decode("utf-8", "replace")
        if sid:
            self.sid = sid
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
        if not raw.strip():
            return {}
        buf = [l[5:].strip() for blk in raw.split("\n\n")
               for l in blk.splitlines() if l.startswith("data:") and l[5:].strip()]
        for s in reversed(buf or [raw.strip()]):
            try:
                return json.loads(s)
            except Exception:
                pass
        raise RuntimeError("MCP response is not JSON: %r" % raw[:300])

    def initialize(self, name="probe_runner"):
        self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                              "clientInfo": {"name": name, "version": "1.0"}}})
        self.post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    def call(self, tool, arguments=None, timeout=None):
        r = self.post({"jsonrpc": "2.0", "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments or {}}},
                      timeout=timeout)
        if r.get("error"):
            raise RuntimeError("MCP tool %s error: %s" % (tool, r["error"]))
        result = r.get("result") or {}
        if result.get("isError"):
            raise RuntimeError("MCP tool %s isError: %s" % (
                tool, "".join(c.get("text", "") for c in result.get("content", []))[:300]))
        return "".join(c.get("text", "") for c in result.get("content", []))

    def snapshot_text(self, timeout=None):
        out = self.call("Snapshot", {"use_vision": False, "use_ui_tree": True,
                                     "use_annotation": False}, timeout=timeout)
        try:
            parsed = json.loads(out)
            if isinstance(parsed, list):
                return "\n".join(str(x) for x in parsed)
            if isinstance(parsed, dict):
                return str(parsed.get("text") or out)
        except Exception:
            pass
        return out