"""Bearer-token loading for the local Windows-MCP server.

Token source order:
1. WINDOWS_MCP_AUTH_KEY environment variable (highest priority);
2. WINDOWS_MCP_TOKEN_FILE path;
3. <repo>/.secrets/mcp_token (generated locally, gitignored, ACL-restricted).

Fail closed: missing or empty token raises RuntimeError instead of sending an
unauthenticated request.
"""
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent
DEFAULT_TOKEN_FILE = BASE / ".secrets" / "mcp_token"


def token_path():
    env_path = os.environ.get("WINDOWS_MCP_TOKEN_FILE", "").strip()
    return Path(env_path) if env_path else DEFAULT_TOKEN_FILE


def load_mcp_token():
    env = os.environ.get("WINDOWS_MCP_AUTH_KEY", "").strip()
    if env:
        return env
    path = token_path()
    if not path.is_file():
        raise RuntimeError("MCP auth token missing: %s" % path)
    token = path.read_text(encoding="ascii", errors="strict").strip()
    if not token:
        raise RuntimeError("MCP auth token empty: %s" % path)
    return token


def auth_header():
    return {"Authorization": "Bearer " + load_mcp_token()}