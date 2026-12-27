# Copyright 2026 PE-Guard Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Hybrid MCP tool manager using ``taskbridge.MCPClient``.

Enforces dual caps on eager MCP tool registration:
- Count cap: ``<= PE_MCP_EAGER_LIMIT`` (and total tools ``<= 128``).
- Schema size cap: ``<= DIRECT_MCP_CHARS`` (40,000 serialized chars).

When all discovered MCP tools fit inside both caps, they are registered
natively as ``mcp__<srv>__<tool>`` so small servers (e.g. a 1-tool server) work
in a single turn without extra search overhead. When a server catalog exceeds
either cap, only two compact meta-tools (``mcp_search_tools`` and
``mcp_call_tool``) are registered to avoid prompt bloat.
"""

from __future__ import annotations

import json
import re
from typing import Any

import taskbridge

DEFAULT_EAGER_LIMIT = 16
MAX_TOTAL_TOOLS = 128
DIRECT_MCP_CHARS = 40_000
MAX_RESULT_CHARS = 24_000

_NAME_BAD_RE = re.compile(r"[^A-Za-z0-9_-]+")
# Provider-hosted tool names that proxies reject on certain routes.
_BLOCKED_TOOL_NAMES = frozenset({
    "web_search",
    "web_fetch",
    "code_execution",
    "code_interpreter",
    "file_search",
    "computer_use",
    "google_search",
    "url_context",
    "enterprise_web_search",
    "mcp",
})


def _sanitize_segment(raw: str) -> str:
  cleaned = _NAME_BAD_RE.sub("_", str(raw or "")).strip("_")
  return cleaned or "item"


def _unique_tool_name(candidate: str, taken: set[str]) -> str:
  base = candidate[:64]
  if base.lower() in _BLOCKED_TOOL_NAMES:
    base = f"task_{base}"[:64]
  name = base
  n = 1
  while name in taken:
    n += 1
    suffix = f"_{n}"
    name = f"{base[: 64 - len(suffix)]}{suffix}"
  taken.add(name)
  return name


def _format_mcp_result(result: dict[str, Any], max_chars: int = MAX_RESULT_CHARS) -> str:
  """Converts an MCP ``tools/call`` result dict to compact text."""
  parts: list[str] = []
  content = result.get("content")
  if isinstance(content, list):
    for item in content:
      if not isinstance(item, dict):
        continue
      kind = item.get("type")
      if kind == "text":
        parts.append(str(item.get("text", "")))
      elif kind == "resource":
        parts.append(json.dumps(item.get("resource"), ensure_ascii=False)[:max_chars])
      elif kind == "resource_link":
        parts.append(json.dumps(item, ensure_ascii=False)[:max_chars])
      else:
        parts.append(f"[{kind or 'unknown'} content omitted]")
  if not parts and result.get("structuredContent") is not None:
    parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
  text = "\n".join(parts) or "(no content)"
  if len(text) > max_chars:
    half = (max_chars * 2) // 3
    tail = max_chars - half
    text = f"{text[:half]}\n[... {len(text) - max_chars} characters cut ...]\n{text[-tail:]}"
  return f"error: {text}" if result.get("isError") else text


class _RegisteredTool:
  """Metadata for one discovered MCP tool."""

  __slots__ = ("exposed_name", "server_name", "raw_name", "description", "schema", "client")

  def __init__(
      self,
      exposed_name: str,
      server_name: str,
      raw_name: str,
      description: str,
      schema: dict[str, Any],
      client: taskbridge.MCPClient,
  ):
    self.exposed_name = exposed_name
    self.server_name = server_name
    self.raw_name = raw_name
    self.description = description
    self.schema = schema
    self.client = client

  def openai_spec(self) -> dict[str, Any]:
    params = self.schema if isinstance(self.schema, dict) else {}
    if params.get("type") != "object":
      params = {"type": "object", "properties": {}, "required": []}
    return {
        "type": "function",
        "function": {
            "name": self.exposed_name,
            "description": f"[MCP:{self.server_name}] {self.description}".strip()[:1024],
            "parameters": params,
        },
    }


META_SEARCH_NAME = "mcp_search_tools"
META_CALL_NAME = "mcp_call_tool"

_META_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": META_SEARCH_NAME,
            "description": (
                "Search the task's MCP tool catalog by keywords or tool name. "
                "Returns matching tool names, descriptions, and input schemas."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Keywords or tool name fragment to search.",
                    },
                    "server": {
                        "type": "string",
                        "description": "Optional MCP server name filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum matches to return (default 10).",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": META_CALL_NAME,
            "description": (
                "Invoke a discovered MCP tool by its name (as returned by "
                "mcp_search_tools) with a JSON arguments object."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_name": {
                        "type": "string",
                        "description": "Exposed MCP tool name (e.g. mcp__server__tool).",
                    },
                    "arguments": {
                        "type": "object",
                        "description": "Tool arguments matching its inputSchema.",
                    },
                },
                "required": ["tool_name", "arguments"],
            },
        },
    },
]


class MCPBridge:
  """Discovers and dispatches task MCP tools using ``taskbridge.MCPClient``."""

  def __init__(
      self,
      session: Any,
      *,
      eager_limit: int = DEFAULT_EAGER_LIMIT,
      schema_char_limit: int = DIRECT_MCP_CHARS,
      reserved_tool_slots: int = 10,
      result_char_limit: int = MAX_RESULT_CHARS,
  ):
    self.session = session
    self.eager_limit = max(0, int(eager_limit))
    self.schema_char_limit = max(0, int(schema_char_limit))
    self.reserved_tool_slots = max(0, int(reserved_tool_slots))
    self.result_char_limit = max(1000, int(result_char_limit))

    self._clients: dict[str, taskbridge.MCPClient] = {}
    self._tools: list[_RegisteredTool] = []
    self._by_exposed: dict[str, _RegisteredTool] = {}
    self._by_alias: dict[str, _RegisteredTool] = {}
    self._eager_mode: bool = True
    self._errors: list[str] = []
    self.calls_made: int = 0

  @property
  def total_tools(self) -> int:
    return len(self._tools)

  @property
  def server_count(self) -> int:
    return len(self._clients)

  @property
  def is_eager(self) -> bool:
    return self._eager_mode

  @property
  def discovery_errors(self) -> list[str]:
    return list(self._errors)

  async def discover(self) -> None:
    """Connects to each server in ``session.mcp_servers`` and lists tools."""
    servers = getattr(self.session, "mcp_servers", None) or []
    taken: set[str] = set()
    for spec in servers:
      if not isinstance(spec, dict):
        continue
      srv_name = str(spec.get("name") or "mcp")
      url = str(spec.get("url") or "").strip()
      if not url:
        continue
      client = taskbridge.MCPClient(self.session, url, client="pe-guard")
      try:
        await client.initialize()
        listed = await client.list_tools()
      except (taskbridge.MCPError, taskbridge.TaskError, OSError, ValueError) as exc:
        self._errors.append(f"{srv_name}: {type(exc).__name__}: {exc}")
        continue
      self._clients[srv_name] = client
      safe_srv = _sanitize_segment(srv_name)
      for raw in listed:
        raw_name = str(raw.get("name") or "").strip()
        if not raw_name:
          continue
        safe_tool = _sanitize_segment(raw_name)
        exposed = _unique_tool_name(f"mcp__{safe_srv}__{safe_tool}", taken)
        entry = _RegisteredTool(
            exposed_name=exposed,
            server_name=srv_name,
            raw_name=raw_name,
            description=str(raw.get("description") or ""),
            schema=raw.get("inputSchema") if isinstance(raw.get("inputSchema"), dict) else {},
            client=client,
        )
        self._tools.append(entry)
        self._by_exposed[exposed] = entry
        # Convenient aliases for mcp_call_tool lookups.
        self._by_alias.setdefault(f"{srv_name}__{raw_name}", entry)
        self._by_alias.setdefault(f"{srv_name}.{raw_name}", entry)
        self._by_alias.setdefault(f"{safe_srv}__{safe_tool}", entry)
        self._by_alias.setdefault(raw_name, entry)

    if not self._tools:
      self._eager_mode = True
      return

    max_count = min(self.eager_limit, max(0, MAX_TOTAL_TOOLS - self.reserved_tool_slots))
    if len(self._tools) > max_count:
      self._eager_mode = False
      return
    schemas_json = json.dumps([t.openai_spec() for t in self._tools], ensure_ascii=False)
    self._eager_mode = len(schemas_json) <= self.schema_char_limit

  def get_tool_schemas(self, existing_count: int = 0) -> list[dict[str, Any]]:
    """Returns OpenAI tool specs (native eager tools or compact meta-tools)."""
    if not self._tools:
      return []
    room = max(0, MAX_TOTAL_TOOLS - existing_count)
    if self._eager_mode and len(self._tools) <= room:
      return [t.openai_spec() for t in self._tools]
    if room >= len(_META_TOOL_SCHEMAS):
      return [dict(s) for s in _META_TOOL_SCHEMAS]
    return []

  def handles(self, tool_name: str) -> bool:
    """Returns ``True`` if ``tool_name`` belongs to this MCP bridge."""
    return (
        tool_name in (META_SEARCH_NAME, META_CALL_NAME)
        or tool_name in self._by_exposed
    )

  def system_note(self) -> str:
    """Returns a compact prompt note summarizing available MCP servers/tools."""
    if not self._tools:
      return ""
    by_srv: dict[str, list[str]] = {}
    for t in self._tools:
      by_srv.setdefault(t.server_name, []).append(t.exposed_name)
    if self._eager_mode:
      parts = [f"{srv} ({len(names)} tools: {', '.join(names[:8])})" for srv, names in by_srv.items()]
      return "\n\nTask MCP tools are exposed directly as functions: " + "; ".join(parts) + "."
    parts = [f"{srv} ({len(names)} tools)" for srv, names in by_srv.items()]
    return (
        "\n\nTask MCP catalog is indexed ("
        + "; ".join(parts)
        + "). Call `mcp_search_tools` to inspect matching schemas, then `mcp_call_tool` to execute."
    )

  def recon_summary(self) -> str:
    """Returns a brief single-block summary for Phase 0 recon."""
    if not self._tools and not self._errors:
      return "MCP servers: none"
    lines = [
        f"MCP servers: {self.server_count}, tools: {self.total_tools}, mode: "
        + ("eager" if self._eager_mode else "indexed-meta")
    ]
    if self._tools:
      by_srv: dict[str, list[str]] = {}
      for t in self._tools:
        by_srv.setdefault(t.server_name, []).append(t.raw_name)
      for srv, names in by_srv.items():
        sample = ", ".join(names[:8])
        more = f" (+{len(names) - 8} more)" if len(names) > 8 else ""
        lines.append(f"  - {srv}: {len(names)} tools [{sample}{more}]")
    for err in self._errors[:3]:
      lines.append(f"  - error: {err[:200]}")
    return "\n".join(lines)

  def _search(self, args: dict[str, Any]) -> str:
    query = str(args.get("query") or "").strip().lower()
    server_filter = str(args.get("server") or "").strip().lower()
    try:
      limit = max(1, min(25, int(args.get("limit") or 10)))
    except (TypeError, ValueError):
      limit = 10
    tokens = [tok for tok in re.split(r"[^a-z0-9_]+", query) if tok]
    scored: list[tuple[int, _RegisteredTool]] = []
    for t in self._tools:
      if server_filter and server_filter not in t.server_name.lower():
        continue
      hay_name = f"{t.server_name} {t.raw_name} {t.exposed_name}".lower()
      hay_desc = t.description.lower()
      props = t.schema.get("properties") if isinstance(t.schema, dict) else {}
      hay_params = " ".join(props.keys()).lower() if isinstance(props, dict) else ""
      if not tokens:
        score = 1
      else:
        score = 0
        for tok in tokens:
          if tok in hay_name:
            score += 5
          elif tok in hay_desc:
            score += 2
          elif tok in hay_params:
            score += 1
      if score > 0:
        scored.append((score, t))
    scored.sort(key=lambda pair: (-pair[0], pair[1].exposed_name))
    matches = [
        {
            "tool_name": t.exposed_name,
            "server": t.server_name,
            "raw_name": t.raw_name,
            "description": t.description[:400],
            "parameters": t.schema,
        }
        for _, t in scored[:limit]
    ]
    out = json.dumps(
        {
            "ok": True,
            "total_catalog": len(self._tools),
            "matches": matches,
        },
        ensure_ascii=False,
    )
    return out[: self.result_char_limit]

  def _resolve_tool(self, name: str) -> _RegisteredTool | None:
    if name in self._by_exposed:
      return self._by_exposed[name]
    if name in self._by_alias:
      return self._by_alias[name]
    return None

  async def dispatch(self, tool_name: str, args: dict[str, Any]) -> str:
    """Executes either a meta-tool or an eagerly exposed MCP tool."""
    if tool_name == META_SEARCH_NAME:
      return self._search(args)
    if tool_name == META_CALL_NAME:
      target_name = str(args.get("tool_name") or args.get("tool") or "").strip()
      target_args = args.get("arguments")
      if not isinstance(target_args, dict):
        return "error: mcp_call_tool requires 'arguments' as a JSON object"
      entry = self._resolve_tool(target_name)
      if entry is None:
        return (
            f"error: MCP tool '{target_name}' not found; "
            "call mcp_search_tools to list valid tool names"
        )
      return await self._invoke(entry, target_args)

    entry = self._by_exposed.get(tool_name)
    if entry is None:
      return f"error: unknown MCP tool '{tool_name}'"
    return await self._invoke(entry, args)

  async def _invoke(self, entry: _RegisteredTool, arguments: dict[str, Any]) -> str:
    self.calls_made += 1
    try:
      result = await entry.client.call_tool(entry.raw_name, arguments)
    except (taskbridge.MCPError, taskbridge.TaskError, ValueError) as exc:
      return f"error: MCP {entry.server_name}.{entry.raw_name} failed: {exc}"
    return _format_mcp_result(result, max_chars=self.result_char_limit)
