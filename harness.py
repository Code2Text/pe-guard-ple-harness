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

"""PE-Guard 5-phase engineering agent harness orchestrator.

Phases:
  0. Zero-Token Recon: single bounded read-only exec + MCP discovery.
  1. PE Intake & Constraint Register (PLANNER, read-only).
  2. Feasibility-First Solve & Optimize (WORKER, full tools, G=1 -> O').
  3. Zero-Token Preflight Audit (``eng_tools.run_preflight_audit``) +
     Fresh-Context Adversarial Verifier (VERIFIER, read-only).
  4. Targeted Fix Loop (<= ``PE_MAX_FIX_ROUNDS``, warm prefix cache & constant
     worker effort).

All ``PE_*`` ablation flags are read dynamically per session so ablations and
tests can toggle features cleanly without module reloads.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import os
import pathlib
import posixpath
import re
import shlex
import shutil
import tempfile
import time
from typing import Any

import context_mgr
import mcp_bridge
import model_client
import prompts
import taskbridge

try:
  import eng_tools as _eng_tools  # type: ignore[import-not-found]
except ImportError:
  _eng_tools = None

# Concurrency cap strictly below the evaluator's 8-slot MAX_IN_FLIGHT limit.
MAX_CONCURRENT_REQUESTS = 6
MAX_NUDGES = 3
MAX_TOTAL_TOOLS = 128
PLAN_SHARE = 0.10
CHECK_SHARE = 0.25
MIN_STEP_SEC = 120

_ENG_FILE_EXTS = (
    ".dxf",
    ".dwg",
    ".pdf",
    ".xlsx",
    ".xls",
    ".csv",
    ".ifc",
    ".zip",
    ".docx",
    ".pptx",
    ".py",
    ".json",
    ".yaml",
    ".yml",
)

# Generic path extractor for preflight audit candidates (no task-specific names).
_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+)"
)


def _env_bool(name: str, default: bool) -> bool:
  raw = os.environ.get(name)
  if raw is None or raw == "":
    return default
  return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_int(name: str, default: int, *, low: int = 0) -> int:
  raw = os.environ.get(name)
  if raw is None or raw == "":
    return default
  try:
    return max(low, int(raw))
  except ValueError:
    return default


@dataclasses.dataclass(frozen=True)
class HarnessConfig:
  """Per-session ablation configuration resolved from ``PE_*`` env vars."""

  phase_effort: str = "adaptive"
  mcp_eager_limit: int = 16
  enable_eng_tools: bool = True
  enable_preflight: bool = True
  enable_verifier: bool = True
  enable_planner: bool = True
  enable_recon: bool = True
  max_fix_rounds: int = 2
  compact_trigger_chars: int = 450_000
  result_chars: int = 24_000
  wrap_up_sec: int = 240
  max_output_tokens: int = 32_000
  preflight_shortcircuit: bool = True
  planner_max_turns: int = 8
  verifier_max_turns: int = 10
  dedup_reads: bool = True
  repeat_error_limit: int = 3

  @classmethod
  def from_env(cls) -> HarnessConfig:
    return cls(
        phase_effort=os.environ.get("PE_PHASE_EFFORT", "adaptive").strip() or "adaptive",
        mcp_eager_limit=_env_int("PE_MCP_EAGER_LIMIT", 16, low=0),
        enable_eng_tools=_env_bool("PE_ENABLE_ENG_TOOLS", True),
        enable_preflight=_env_bool("PE_ENABLE_PREFLIGHT", True),
        enable_verifier=_env_bool("PE_ENABLE_VERIFIER", True),
        enable_planner=_env_bool("PE_ENABLE_PLANNER", True),
        enable_recon=_env_bool("PE_ENABLE_RECON", True),
        max_fix_rounds=_env_int("PE_MAX_FIX_ROUNDS", 2, low=0),
        compact_trigger_chars=_env_int("PE_COMPACT_TRIGGER_CHARS", 450_000, low=4_000),
        result_chars=_env_int("PE_RESULT_CHARS", 24_000, low=1_000),
        wrap_up_sec=_env_int("PE_WRAP_UP_SEC", 240, low=10),
        max_output_tokens=_env_int("PE_MAX_OUTPUT_TOKENS", 32_000, low=256),
        preflight_shortcircuit=_env_bool("PE_PREFLIGHT_SHORTCIRCUIT", True),
        planner_max_turns=_env_int("PE_PLANNER_MAX_TURNS", 8, low=1),
        verifier_max_turns=_env_int("PE_VERIFIER_MAX_TURNS", 10, low=1),
        dedup_reads=_env_bool("PE_DEDUP_READS", True),
        repeat_error_limit=_env_int("PE_REPEAT_ERROR_LIMIT", 3, low=0),
    )


class GuardedSession:
  """Concurrency-bounded proxy around ``taskbridge.Session``.

  Caps concurrent in-flight evaluator requests at ``MAX_CONCURRENT_REQUESTS``
  (6 < evaluator's 8-slot limit) and tracks container paths written during the
  session for deterministic preflight auditing.
  """

  def __init__(self, raw: Any, cache_dir: pathlib.Path):
    self._raw = raw
    self._sem = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
    self.cache_dir = cache_dir
    self.written_paths: list[str] = []
    self._written_set: set[str] = set()
    self._invalidate_hooks: list[Any] = []
    self.usage_calls: int = 0
    self.usage_in: int = 0
    self.usage_out: int = 0
    self.usage_cache: int = 0

  def add_invalidate_hook(self, fn: Any) -> None:
    self._invalidate_hooks.append(fn)

  @property
  def final_message(self) -> str:
    return self._raw.final_message

  @final_message.setter
  def final_message(self, value: str) -> None:
    self._raw.final_message = value

  def _normalize_container_path(self, path: str) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
      return raw
    if not posixpath.isabs(raw):
      wd = str(getattr(self._raw, "workdir", "/") or "/").replace("\\", "/")
      raw = posixpath.join(wd, raw)
    return posixpath.normpath(raw)

  def record_written(self, path: str) -> None:
    norm = self._normalize_container_path(path)
    if norm and norm not in self._written_set:
      self._written_set.add(norm)
      self.written_paths.append(norm)

  def invalidate_cache(self) -> None:
    """Clears cached task files so subsequent reads/audits fetch fresh bytes."""
    for hook in self._invalidate_hooks:
      try:
        hook()
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if not self.cache_dir.exists():
      return
    for entry in list(self.cache_dir.iterdir()):
      try:
        if entry.is_dir():
          shutil.rmtree(entry, ignore_errors=True)
        else:
          entry.unlink(missing_ok=True)
      except OSError:
        pass

  async def exec(self, command: str, timeout_sec: int = 120) -> dict[str, Any]:
    async with self._sem:
      return await self._raw.exec(command, timeout_sec=timeout_sec)

  async def read_file(self, path: str) -> bytes:
    async with self._sem:
      return await self._raw.read_file(path)

  async def read_result(self, path: str) -> dict[str, Any]:
    async with self._sem:
      return await self._raw.read_result(path)

  async def write_file(
      self, path: str, data: bytes | str, append: bool = False
  ) -> int:
    async with self._sem:
      size = await self._raw.write_file(path, data, append=append)
    self.record_written(path)
    self.invalidate_cache()
    return size

  async def http(
      self,
      url: str,
      method: str = "POST",
      headers: dict[str, str] | None = None,
      body: bytes = b"",
      timeout_sec: int = 120,
  ) -> dict[str, Any]:
    async with self._sem:
      return await self._raw.http(
          url, method=method, headers=headers, body=body, timeout_sec=timeout_sec
      )

  async def usage(
      self,
      model: str,
      input_tokens: int = 0,
      output_tokens: int = 0,
      cache_read_tokens: int = 0,
  ) -> None:
    self.usage_calls += 1
    self.usage_in += max(0, int(input_tokens or 0))
    self.usage_out += max(0, int(output_tokens or 0))
    self.usage_cache += max(0, int(cache_read_tokens or 0))
    await self._raw.usage(model, input_tokens, output_tokens, cache_read_tokens)

  async def request(self, kind: str, **fields: Any) -> dict[str, Any]:
    async with self._sem:
      return await self._raw.request(kind, **fields)

  def __getattr__(self, name: str) -> Any:
    return getattr(self._raw, name)


def _builtin_tool_spec(
    name: str, description: str, required: list[str], **properties: Any
) -> dict[str, Any]:
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": properties,
              "required": required,
          },
      },
  }


BUILTIN_WRITE_TOOLS = (
    _builtin_tool_spec(
        "bash",
        "Run a bash command inside the task container (default 120s timeout).",
        ["command"],
        command={"type": "string"},
        timeout_sec={"type": "integer", "description": "Optional timeout in seconds (1-600)."},
    ),
    _builtin_tool_spec(
        "read_file",
        "Read a text file from the task container (handles >10 MB via bounded preview).",
        ["path"],
        path={"type": "string"},
    ),
    _builtin_tool_spec(
        "write_file",
        "Create, overwrite, or append to a file inside the task container.",
        ["path", "content"],
        path={"type": "string"},
        content={"type": "string"},
        append={"type": "boolean", "description": "Append instead of overwrite."},
    ),
    _builtin_tool_spec(
        "edit_file",
        "Replace exact text in a file. old_text must match uniquely unless replace_all is true.",
        ["path", "old_text", "new_text"],
        path={"type": "string"},
        old_text={"type": "string"},
        new_text={"type": "string"},
        replace_all={"type": "boolean"},
    ),
)
BUILTIN_READ_ONLY_TOOLS = BUILTIN_WRITE_TOOLS[:2]


def _eng_tools_available(cfg: HarnessConfig) -> bool:
  return bool(
      cfg.enable_eng_tools
      and _eng_tools is not None
      and hasattr(_eng_tools, "TOOL_NAMES")
      and hasattr(_eng_tools, "get_tool_schemas")
      and hasattr(_eng_tools, "dispatch_tool")
  )


def _assemble_tools(
    cfg: HarnessConfig,
    mcp: mcp_bridge.MCPBridge,
    *,
    read_only: bool,
) -> list[dict[str, Any]]:
  tools: list[dict[str, Any]] = list(
      BUILTIN_READ_ONLY_TOOLS if read_only else BUILTIN_WRITE_TOOLS
  )
  if _eng_tools_available(cfg):
    try:
      eng_schemas = _eng_tools.get_tool_schemas(read_only=read_only)
    except TypeError:
      eng_schemas = _eng_tools.get_tool_schemas()
    if isinstance(eng_schemas, list):
      allowed_ro = getattr(_eng_tools, "READ_ONLY_TOOL_NAMES", frozenset())
      for schema in eng_schemas:
        fn_name = (
            schema.get("function", {}).get("name")
            if isinstance(schema, dict)
            else None
        )
        if read_only and allowed_ro and fn_name not in allowed_ro:
          continue
        if len(tools) < MAX_TOTAL_TOOLS:
          tools.append(schema)
  tools.extend(mcp.get_tool_schemas(existing_count=len(tools)))
  return tools[:MAX_TOTAL_TOOLS]


def _canonicalize_args(call_fn: dict[str, Any]) -> dict[str, Any] | str:
  """Parses tool arguments and rewrites ``call_fn["arguments"]`` canonically."""
  def _reject_const(token: str) -> None:
    raise ValueError(f"invalid JSON constant {token}")

  raw = call_fn.get("arguments")
  if isinstance(raw, dict):
    call_fn["arguments"] = json.dumps(raw, ensure_ascii=False)
    return raw
  try:
    parsed = json.loads(raw or "{}", parse_constant=_reject_const)
    if not isinstance(parsed, dict):
      raise ValueError("arguments must be a JSON object")
    call_fn["arguments"] = (
        json.dumps(parsed, ensure_ascii=False)
        .encode("utf-8", "replace")
        .decode("utf-8")
    )
    return parsed
  except (TypeError, ValueError) as exc:
    call_fn["arguments"] = "{}"
    return f"error: invalid JSON arguments ({exc}); retry with a valid JSON object"


async def _read_file_with_large_fallback(
    gsession: GuardedSession, path: str, max_chars: int
) -> str:
  """Reads a text file, falling back to read-only ``exec`` when >10 MB."""
  norm = gsession._normalize_container_path(path)
  try:
    result = await gsession.read_result(norm)
    if not result.get("ok"):
      return f"error: read_file failed for {norm}: {result.get('error')}"
    if not result.get("truncated"):
      import base64
      raw_bytes = base64.b64decode(result.get("content_b64") or "")
      return context_mgr.clip_text(raw_bytes.decode("utf-8", "replace"), max_chars)
    size = result.get("size")
  except taskbridge.TaskError as exc:
    msg = str(exc)
    if "10 MB" not in msg and "truncated" not in msg.lower():
      return f"error: TaskError: {msg}"
    size = "unknown"

  # Bounded head/tail preview via read-only python snippet in task container.
  head_bytes = max(1000, (max_chars * 2) // 3)
  tail_bytes = max(500, max_chars - head_bytes)
  qpath = shlex.quote(norm)
  cmd = (
      "python3 -c "
      + shlex.quote(
          "import os, sys\n"
          f"p = {norm!r}\n"
          "sz = os.path.getsize(p)\n"
          "with open(p, 'rb') as f:\n"
          f"  head = f.read({head_bytes})\n"
          f"  tail = b''\n"
          f"  if sz > {head_bytes}:\n"
          f"    f.seek(max({head_bytes}, sz - {tail_bytes}))\n"
          f"    tail = f.read({tail_bytes})\n"
          "print(f'[FILE >10 MB: {sz} bytes, showing bounded head/tail]')\n"
          "print(head.decode('utf-8', 'replace'))\n"
          "if tail:\n"
          "  print('\\n[... middle omitted ...]\\n')\n"
          "  print(tail.decode('utf-8', 'replace'))\n"
      )
      + f" || head -c {head_bytes} -- {qpath}"
  )
  res = await gsession.exec(cmd, timeout_sec=30)
  return context_mgr.clip_text(
      f"[oversized file {norm} ({size} bytes)]\n{res.get('output', '')}",
      max_chars,
  )


async def _dispatch_tool(
    name: str,
    args: dict[str, Any],
    gsession: GuardedSession,
    cfg: HarnessConfig,
    mcp: mcp_bridge.MCPBridge,
) -> str:
  """Executes one tool call across built-in, ``eng_tools``, and MCP tools."""
  try:
    if name == "bash":
      cmd = str(args.get("command") or "")
      if not cmd:
        return "error: bash requires non-empty 'command'"
      timeout = int(args.get("timeout_sec") or 120)
      timeout = max(1, min(600, timeout))
      res = await gsession.exec(cmd, timeout_sec=timeout)
      # Shell commands can mutate any task file: invalidate Serve-side cache.
      gsession.invalidate_cache()
      prefix = f"exit code {res.get('exit_code', -1)}"
      if res.get("timed_out"):
        prefix += " (TIMED OUT)"
      if res.get("truncated"):
        prefix += " (output truncated)"
      return context_mgr.clip_text(f"{prefix}\n{res.get('output', '')}", cfg.result_chars)

    if name == "read_file":
      path = str(args.get("path") or "")
      if not path:
        return "error: read_file requires 'path'"
      return await _read_file_with_large_fallback(gsession, path, cfg.result_chars)

    if name == "write_file":
      path = str(args.get("path") or "")
      if not path:
        return "error: write_file requires 'path'"
      content = args.get("content")
      if not isinstance(content, str):
        return "error: write_file requires string 'content'"
      norm = gsession._normalize_container_path(path)
      written = await gsession.write_file(norm, content, append=bool(args.get("append")))
      return f"wrote {written} bytes to {norm}"

    if name == "edit_file":
      path = str(args.get("path") or "")
      old_text = args.get("old_text")
      new_text = args.get("new_text")
      if not path or not isinstance(old_text, str) or not isinstance(new_text, str):
        return "error: edit_file requires string 'path', 'old_text', and 'new_text'"
      if not old_text:
        return "error: edit_file requires non-empty 'old_text'"
      norm = gsession._normalize_container_path(path)
      raw = (await gsession.read_file(norm)).decode("utf-8", "replace")
      count = raw.count(old_text)
      if count == 0:
        return f"error: old_text not found in {norm}"
      if count > 1 and not bool(args.get("replace_all")):
        return f"error: old_text occurs {count} times in {norm}; provide more context or set replace_all=true"
      updated = raw.replace(old_text, new_text) if args.get("replace_all") else raw.replace(old_text, new_text, 1)
      written = await gsession.write_file(norm, updated)
      return f"edited {norm} ({count if args.get('replace_all') else 1} replacement(s), {written} bytes)"

    if _eng_tools_available(cfg) and name in _eng_tools.TOOL_NAMES:
      tool_cache = gsession.cache_dir
      if name == "audit_deliverables":
        # Always audit against fresh bytes from the task container.
        gsession.invalidate_cache()
        tool_cache = gsession.cache_dir / "audit_fresh"
        tool_cache.mkdir(parents=True, exist_ok=True)
      out = await _eng_tools.dispatch_tool(name, args, gsession, tool_cache)
      return context_mgr.clip_text(str(out), min(cfg.result_chars, 16_000))

    if mcp.handles(name):
      out = await mcp.dispatch(name, args)
      return context_mgr.clip_text(str(out), cfg.result_chars)

    return f"error: unknown tool '{name}'"
  except (taskbridge.TaskError, KeyError, ValueError, TypeError, OSError) as exc:
    return f"error: {type(exc).__name__}: {exc}"


async def _phase0_recon(
    gsession: GuardedSession,
    cfg: HarnessConfig,
    mcp: mcp_bridge.MCPBridge,
) -> tuple[str, dict[str, Any]]:
  """Zero-token container & MCP recon (read-only, safe on minimal images)."""
  await mcp.discover()
  info: dict[str, Any] = {
      "file_count": 99,
      "has_eng_files": True,
      "sample_files": [],
  }
  if not cfg.enable_recon:
    return mcp.recon_summary(), info

  # Safe POSIX shell snippet that works even on bare python:3.12-slim without extra tools.
  cmd = (
      "pwd; ls -la 2>/dev/null | head -n 60; "
      "echo '---FILES---'; "
      "find . -maxdepth 3 -not -path '*/.*' 2>/dev/null | head -n 80; "
      "echo '---PY---'; "
      "if command -v python3 >/dev/null 2>&1; then "
      "python3 -c \"import sys,importlib.util as u; "
      "pkgs=['numpy','scipy','sympy','pint','ezdxf','pypdf','openpyxl','ifcopenshell']; "
      "print(sys.version.split()[0], ','.join(p for p in pkgs if u.find_spec(p)))\" 2>/dev/null || echo 'python3-basic'; "
      "else echo 'no-python3'; fi"
  )
  recon_out = ""
  try:
    res = await gsession.exec(cmd, timeout_sec=15)
    recon_out = str(res.get("output") or "")
  except (taskbridge.TaskError, asyncio.TimeoutError) as exc:
    recon_out = f"(recon unavailable: {type(exc).__name__}: {exc})"

  if "---FILES---" in recon_out:
    after_files = recon_out.split("---FILES---", 1)[1]
    file_block = after_files.split("---PY---", 1)[0]
    entries = [
        line.strip()
        for line in file_block.splitlines()
        if line.strip() and line.strip() != "."
    ]
    info["file_count"] = len(entries)
    info["sample_files"] = entries[:20]
    info["has_eng_files"] = any(
        e.lower().endswith(_ENG_FILE_EXTS) for e in entries
    )
  else:
    # Conservative default if recon listing format was unexpected.
    info["file_count"] = 99
    info["has_eng_files"] = True

  block = (
      f"## Environment Recon (Phase 0, zero LLM tokens)\n"
      f"{mcp.recon_summary()}\n"
      f"{context_mgr.clip_text(recon_out.strip(), 3500)}"
  )
  return block, info


def _is_structurally_trivial(
    instruction: str, recon_info: dict[str, Any], mcp_total: int
) -> bool:
  """Structural (100% task-agnostic) fast-path check for tiny sanity tasks."""
  return (
      len(instruction or "") < 600
      and int(recon_info.get("file_count", 99)) <= 5
      and not bool(recon_info.get("has_eng_files", True))
      and mcp_total <= 2
  )


def _extract_candidate_paths(
    gsession: GuardedSession, summary: str, instruction: str
) -> list[str]:
  """Collects unique task-container deliverable paths for preflight audit."""
  candidates: list[str] = list(gsession.written_paths)
  seen = set(candidates)
  sources: tuple[str, ...] = (summary or "",) if (candidates or summary) else (instruction or "",)
  for text in sources:
    for match in _ABS_PATH_RE.findall(text):
      # Strip trailing prose punctuation (prevents Windows ext='.' skip and Linux FileNotFoundError).
      cleaned = match.rstrip(".,;:!?)\"'`")
      if cleaned.count("/") < 2:
        continue
      # Ignore system/temp paths.
      if cleaned.startswith(("/tmp/", "/usr/", "/bin/", "/etc/", "/opt/", "/proc/", "/sys/", "/dev/")):
        continue
      norm = posixpath.normpath(cleaned)
      if norm not in seen:
        seen.add(norm)
        candidates.append(norm)
  return candidates[:40]


def _format_preflight_report(report: dict[str, Any]) -> str:
  """Formats ``eng_tools.run_preflight_audit`` output concisely."""
  passed = bool(report.get("passed"))
  hard = report.get("hard_failures") or []
  warns = report.get("warnings") or []
  checked = report.get("checked_files") or []
  lines = [
      f"Preflight Audit: {'PASSED' if passed else 'FAILED'} "
      f"(checked={len(checked)}, hard_failures={len(hard)}, warnings={len(warns)})"
  ]
  for item in hard[:20]:
    lines.append(f"- [HARD/G=0] {item}")
  for item in warns[:10]:
    lines.append(f"- [WARN] {item}")
  return "\n".join(lines)


def _is_verifier_pass(verdict: str) -> bool:
  cleaned = (verdict or "").strip("*_`.\r\n\t ").upper()
  return cleaned in ("", "PASS")


_FENCED_JSON_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.S | re.I)
_DISALLOWED_DELIV_PREFIXES = ("/tmp/", "/usr/", "/bin/", "/etc/", "/opt/", "/proc/", "/sys/", "/dev/")


def _is_real_number(val: Any) -> bool:
  return isinstance(val, (int, float)) and not isinstance(val, bool)


def parse_constraint_register(plan_text: str) -> dict[str, Any]:
  """Defensively extracts the structured JSON Constraint Register from Phase 1.

  Enforces ``#47`` Guardrail #1:
  - ``deliverables`` are strictly POSIX-normalized absolute paths excluding
    system/temp directories and ``..`` traversal.
  - ``expected_zip_members`` maps safe zip paths to safe relative member names.
  - ``constraints`` ONLY keeps entries carrying concrete numeric ``lhs``+``rhs``
    or ``demand``+``capacity`` (never abstract limit specs without observed
    values, which would trigger false ``G=0`` failures).
  """
  result: dict[str, Any] = {
      "deliverables": [],
      "expected_zip_members": {},
      "constraints": [],
      "unit_system": "",
  }
  if not plan_text:
    return result
  matches = _FENCED_JSON_RE.findall(plan_text)
  if not matches:
    stripped = plan_text.strip()
    if stripped.startswith("{"):
      matches = [stripped]
    else:
      return result
  parsed: Any = None
  for raw_block in reversed(matches):
    try:
      obj = json.loads(raw_block)
    except ValueError:
      continue
    if isinstance(obj, dict):
      parsed = obj
      break
  if not isinstance(parsed, dict):
    return result

  # Deliverables
  raw_delivs = parsed.get("deliverables")
  if isinstance(raw_delivs, list):
    seen: set[str] = set()
    for item in raw_delivs:
      if not isinstance(item, str):
        continue
      cleaned = item.strip().replace("\\", "/")
      if not cleaned.startswith("/") or ".." in cleaned.split("/"):
        continue
      norm = posixpath.normpath(cleaned)
      if any(norm.startswith(p) for p in _DISALLOWED_DELIV_PREFIXES):
        continue
      if norm not in seen:
        seen.add(norm)
        result["deliverables"].append(norm)

  # Expected zip members
  raw_zips = parsed.get("expected_zip_members")
  if isinstance(raw_zips, dict):
    for zpath, members in raw_zips.items():
      if not isinstance(zpath, str) or not isinstance(members, list):
        continue
      zclean = posixpath.normpath(zpath.strip().replace("\\", "/"))
      if not zclean.startswith("/") or ".." in zclean.split("/"):
        continue
      if any(zclean.startswith(p) for p in _DISALLOWED_DELIV_PREFIXES):
        continue
      safe_members: list[str] = []
      for m in members:
        if not isinstance(m, str):
          continue
        mc = m.strip().replace("\\", "/").lstrip("/")
        if not mc or ".." in mc.split("/"):
          continue
        safe_members.append(mc)
      if safe_members:
        result["expected_zip_members"][zclean] = safe_members

  # Concrete numeric constraints only (Guardrail #1).
  raw_constraints = parsed.get("constraints") or parsed.get("hard_constraints")
  if isinstance(raw_constraints, list):
    for c in raw_constraints:
      if not isinstance(c, dict):
        continue
      has_lhs_rhs = _is_real_number(c.get("lhs")) and _is_real_number(c.get("rhs"))
      has_dcr = _is_real_number(c.get("demand")) and _is_real_number(c.get("capacity"))
      if has_lhs_rhs or has_dcr:
        result["constraints"].append(c)

  unit_sys = parsed.get("unit_system")
  if isinstance(unit_sys, str):
    result["unit_system"] = unit_sys.strip()[:40]
  return result


@dataclasses.dataclass
class SessionLedger:
  """Compact session state used for non-trivial final summary salvage."""

  preflight_passed: bool | None = None
  hard_failures: list[str] = dataclasses.field(default_factory=list)
  warnings: list[str] = dataclasses.field(default_factory=list)
  verifier_verdict: str = ""
  fix_rounds_run: int = 0
  short_circuits: int = 0
  dedup_hits: int = 0
  loop_breaks: int = 0
  best_hard_failure_count: int | None = None
  regressions_detected: int = 0


_NONZERO_EXIT_RE = re.compile(r"^exit code\s+(-?[1-9]\d*|\d+\s*\(TIMED OUT\))", re.I)


def _tool_error_signature(fn_name: str, norm_args_str: str, content: str) -> str | None:
  """Returns a bounded error signature for failing tool calls, else ``None``."""
  if not isinstance(content, str):
    return None
  stripped = content.lstrip()
  is_err = False
  if fn_name == "bash" and _NONZERO_EXIT_RE.match(stripped):
    is_err = True
  elif stripped.startswith("error:"):
    is_err = True
  elif stripped.startswith("{") and '"ok": false' in stripped[:120].lower():
    is_err = True
  elif stripped.startswith("{") and '"ok":false' in stripped[:120].lower():
    is_err = True
  if not is_err:
    return None
  err_head = " ".join(stripped.splitlines()[:3])[:160]
  return f"{fn_name}|{norm_args_str[:160]}|{err_head}"


async def _emit_heartbeat(
    gsession: GuardedSession,
    ledger: SessionLedger,
    phase: str,
    started_at: float,
) -> None:
  """Emits a concise phase/cost telemetry line without raising."""
  elapsed = max(0.0, time.monotonic() - started_at)
  line = (
      f"[heartbeat phase={phase} calls={gsession.usage_calls} "
      f"in={gsession.usage_in} out={gsession.usage_out} cache={gsession.usage_cache} "
      f"dedup={ledger.dedup_hits} loop_breaks={ledger.loop_breaks} "
      f"short_circuits={ledger.short_circuits} elapsed={elapsed:.1f}s]"
  )
  try:
    await gsession.log(line)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def _format_ledger_footer(ledger: SessionLedger, written_paths: list[str]) -> str:
  """Builds a concise PE Deliverables Ledger footer for rubric/cancel salvage."""
  lines = ["", "## Deliverables & QA Ledger"]
  if written_paths:
    lines.append("- **Deliverables written**: " + ", ".join(written_paths[:15]))
  else:
    lines.append("- **Deliverables written**: (none recorded via write_file)")
  if ledger.preflight_passed is not None:
    status = "PASS" if ledger.preflight_passed else f"FAIL ({len(ledger.hard_failures)} hard)"
    lines.append(f"- **Preflight audit**: {status}")
  if ledger.hard_failures:
    for hf in ledger.hard_failures[:5]:
      lines.append(f"  - [HARD/G=0] {hf[:200]}")
  if ledger.fix_rounds_run:
    lines.append(f"- **Fix rounds run**: {ledger.fix_rounds_run}")
  return "\n".join(lines)


async def _invoke_preflight_audit(
    gsession: GuardedSession,
    candidates: list[str],
    register: dict[str, Any],
) -> dict[str, Any]:
  """Calls ``eng_tools.run_preflight_audit`` safely with filtered register args."""
  fn = _eng_tools.run_preflight_audit
  kwargs: dict[str, Any] = {}
  try:
    sig = inspect.signature(fn)
    params = sig.parameters
    if "constraints" in params and register.get("constraints"):
      kwargs["constraints"] = register["constraints"]
    if "expected_zip_members" in params and register.get("expected_zip_members"):
      kwargs["expected_zip_members"] = register["expected_zip_members"]
  except (TypeError, ValueError):
    pass
  return await fn(gsession, candidates, **kwargs)


async def _run_agent_loop(
    gsession: GuardedSession,
    client: model_client.ModelClient,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    cfg: HarnessConfig,
    mcp: mcp_bridge.MCPBridge,
    *,
    phase: str,
    stop_at_remaining_sec: float,
    is_final: bool = False,
    max_turns: int | None = None,
    read_dedup: context_mgr.ReadDedupTracker | None = None,
    ledger: SessionLedger | None = None,
) -> str:
  """Runs one tool-calling loop until final text answer, turn cap, or wrap-up."""
  nudges = 0
  turns = 0
  last_err_sig: str | None = None
  err_streak = 0
  accumulated = ""
  wrap_up_msg = {"role": "user", "content": prompts.WRAP_UP_PROMPT}

  while True:
    left = gsession.time_left()
    hit_turn_cap = max_turns is not None and turns >= max_turns
    wrap_up = hit_turn_cap or (left is not None and left < stop_at_remaining_sec)
    if wrap_up and messages[-1:] != [wrap_up_msg]:
      messages.append(dict(wrap_up_msg))

    if left is None:
      step_timeout = None
    elif wrap_up:
      step_timeout = max(0.5, min(float(cfg.wrap_up_sec), max(0.5, left)))
    else:
      step_timeout = max(0.5, left - stop_at_remaining_sec)

    # Proactive prefix-cache-safe compaction before hitting window limit.
    compacted = context_mgr.compact_messages(
        messages,
        force=False,
        trigger_chars=cfg.compact_trigger_chars,
    )
    if compacted:
      await gsession.log(f"[{phase}] proactively compacted {compacted} tool results")

    try:
      response = await client.complete(
          messages,
          tools,
          session=gsession,
          phase=phase,
          effort_mode=cfg.phase_effort,
          allow_tools=not wrap_up,
          deadline_remaining=step_timeout,
      )
    except model_client.ContextOverflowError:
      cut = context_mgr.compact_messages(messages, force=True)
      await gsession.log(f"[{phase}] context overflow; force-compacted {cut} tool results")
      if cut == 0:
        raise
      continue
    except asyncio.TimeoutError:
      if wrap_up:
        return accumulated or gsession.final_message
      continue

    turns += 1
    text = accumulated + (response.text or "")
    if is_final and text:
      # Continuously snapshot for 10s cancel grace.
      gsession.final_message = text

    turn = dict(response.message)
    cut_off = response.finish_reason == "length"

    if wrap_up or not response.tool_calls:
      turn.pop("tool_calls", None)
      if response.text:
        messages.append(turn)
      if wrap_up or (response.text and not cut_off) or nudges >= MAX_NUDGES:
        return text
      nudges += 1
      accumulated = text
      messages.append({
          "role": "user",
          "content": (
              "Your reply was cut off; continue from where you stopped."
              if cut_off
              else "Continue the task and conclude with your complete summary."
          ),
      })
      continue

    nudges = 0
    accumulated = ""
    messages.append(turn)

    tool_calls = turn.get("tool_calls") or []
    for call in tool_calls:
      fn = call.get("function") or {}
      fn_name = str(fn.get("name") or "")
      parsed_or_err = _canonicalize_args(fn)
      await gsession.log(f"[{phase}] {fn_name} {str(fn.get('arguments') or '')[:200]}")
      dedup_hit = False
      norm_read_path = ""
      if isinstance(parsed_or_err, str):
        content = parsed_or_err
      else:
        if read_dedup is not None and cfg.dedup_reads and fn_name in ("read_file", "cad_inspect"):
          raw_p = str(parsed_or_err.get("path") or "")
          norm_read_path = gsession._normalize_container_path(raw_p) if raw_p else ""
          pointer = read_dedup.check(
              fn_name, parsed_or_err, messages, norm_path=norm_read_path
          )
          if pointer is not None:
            content = pointer
            dedup_hit = True
        if not dedup_hit:
          content = await _dispatch_tool(fn_name, parsed_or_err, gsession, cfg, mcp)
      msg_index = len(messages)
      messages.append({
          "role": "tool",
          "tool_call_id": call.get("id") or "",
          "content": content,
      })
      if (
          not dedup_hit
          and isinstance(parsed_or_err, dict)
          and read_dedup is not None
          and cfg.dedup_reads
          and fn_name in ("read_file", "cad_inspect")
      ):
        read_dedup.record(fn_name, parsed_or_err, content, msg_index, norm_path=norm_read_path)

      # Consecutive repeat-error loop breaker (Guardrail #3; never mutates messages[:-1]).
      if cfg.repeat_error_limit > 0:
        norm_args_str = str(fn.get("arguments") or "")
        sig = _tool_error_signature(fn_name, norm_args_str, content)
        if sig is None:
          last_err_sig = None
          err_streak = 0
        else:
          if sig == last_err_sig:
            err_streak += 1
          else:
            last_err_sig = sig
            err_streak = 1
          if err_streak >= cfg.repeat_error_limit:
            if ledger is not None:
              ledger.loop_breaks += 1
            await gsession.log(
                f"[{phase}] loop-breaker triggered after {err_streak} repeated errors: {fn_name}"
            )
            messages[-1]["content"] += (
                f"\n[LOOP BREAKER] Tool '{fn_name}' failed {err_streak} times consecutively "
                "with the same error signature. Stop retrying the identical call — pivot strategy "
                "(inspect inputs/units, switch to `eng_solve`/`cad_inspect`, or write a minimal script in `/tmp`)."
            )
            last_err_sig = None
            err_streak = 0

    if left is not None:
      rem_min = max(0, int((gsession.time_left() - stop_at_remaining_sec) // 60))
      messages[-1]["content"] += f"\n[{rem_min} minutes left for this step]"


async def solve(session: taskbridge.Session) -> str:
  """Main task entrypoint invoked by ``taskbridge.serve_forever``."""
  cfg = HarnessConfig.from_env()
  started_at = time.monotonic()
  cache_dir = pathlib.Path(tempfile.mkdtemp(prefix="pe_guard_"))
  gsession = GuardedSession(session, cache_dir)
  ledger = SessionLedger()
  worker_dedup = context_mgr.ReadDedupTracker()
  gsession.add_invalidate_hook(worker_dedup.clear)
  trivial = False
  client = model_client.ModelClient(max_output_tokens=cfg.max_output_tokens)
  mcp = mcp_bridge.MCPBridge(
      gsession,
      eager_limit=cfg.mcp_eager_limit,
      result_char_limit=cfg.result_chars,
  )

  def _total_budget() -> float | None:
    return gsession.time_left()

  total = _total_budget()
  effective_wrap_up = (
      float(cfg.wrap_up_sec)
      if total is None
      else min(float(cfg.wrap_up_sec), max(5.0, total * 0.25))
  )
  effective_min_step = (
      float(MIN_STEP_SEC)
      if total is None
      else min(float(MIN_STEP_SEC), max(5.0, total * 0.15))
  )

  def _until(share: float) -> float:
    return 0.0 if total is None else total * share

  def _has_time_for(stop_at: float) -> bool:
    left = gsession.time_left()
    return left is None or (left - stop_at) >= effective_min_step

  try:
    # Phase 0: Zero-token recon + MCP discovery.
    recon_block, recon_info = await _phase0_recon(gsession, cfg, mcp)
    trivial = _is_structurally_trivial(gsession.instruction, recon_info, mcp.total_tools)
    await gsession.log(
        f"PE-Guard start: effort={cfg.phase_effort} eng_tools={_eng_tools_available(cfg)} "
        f"preflight={cfg.enable_preflight} shortcircuit={cfg.preflight_shortcircuit} "
        f"verifier={cfg.enable_verifier} planner={cfg.enable_planner} "
        f"dedup={cfg.dedup_reads} trivial={trivial} mcp={mcp.total_tools}"
    )

    mcp_note = mcp.system_note()
    minutes_note = (
        f"\nYou have about {int(total // 60)} minutes total."
        if total is not None
        else ""
    )

    write_tools = _assemble_tools(cfg, mcp, read_only=False)
    ro_tools = _assemble_tools(cfg, mcp, read_only=True)
    # Role-scope Phase 1 Planner: exclude solver/audit schemas not needed for intake.
    planner_tools = [
        t for t in ro_tools
        if (t.get("function") or {}).get("name") not in ("eng_solve", "audit_deliverables")
    ]

    # Phase 1: PE Intake & Constraint Register (skipped on trivial or disabled).
    plan_text = ""
    register: dict[str, Any] = {
        "deliverables": [],
        "expected_zip_members": {},
        "constraints": [],
        "unit_system": "",
    }
    if cfg.enable_planner and not trivial and _has_time_for(_until(1.0 - PLAN_SHARE)):
      planner_dedup = context_mgr.ReadDedupTracker()
      planner_messages = [
          {
              "role": "system",
              "content": prompts.PHASE1_PLANNER_SYSTEM.format(
                  workdir=gsession.workdir, mcp_note=mcp_note
              ),
          },
          {
              "role": "user",
              "content": f"{gsession.instruction}\n\n{recon_block}",
          },
      ]
      plan_text = await _run_agent_loop(
          gsession,
          client,
          planner_messages,
          planner_tools,
          cfg,
          mcp,
          phase="planner",
          stop_at_remaining_sec=_until(1.0 - PLAN_SHARE),
          is_final=False,
          max_turns=cfg.planner_max_turns,
          read_dedup=planner_dedup,
          ledger=ledger,
      )
      register = parse_constraint_register(plan_text)
      ledger.dedup_hits += planner_dedup.hits
      await gsession.log(
          f"[planner] delivs={len(register['deliverables'])} "
          f"zips={len(register['expected_zip_members'])} "
          f"concrete_constraints={len(register['constraints'])} {plan_text[:800]}"
      )
      await _emit_heartbeat(gsession, ledger, "planner", started_at)

    # Phase 2: Feasibility-First Solve & Optimize (WORKER).
    use_pe_worker = bool(plan_text or cfg.enable_eng_tools or cfg.enable_verifier)
    worker_template = (
        prompts.PHASE2_WORKER_SYSTEM
        if use_pe_worker and not trivial
        else prompts.COMPACT_WORKER_SYSTEM
    )
    worker_user = gsession.instruction
    if recon_block:
      worker_user += f"\n\n{recon_block}"
    if plan_text:
      worker_user += f"\n\n## Phase 1 PE Constraint Register & Plan\n{plan_text}"

    work_messages = [
        {
            "role": "system",
            "content": worker_template.format(
                workdir=gsession.workdir,
                mcp_note=mcp_note,
                minutes_note=minutes_note,
            ),
        },
        {"role": "user", "content": worker_user},
    ]

    worker_stop = (
        _until(CHECK_SHARE)
        if (cfg.enable_verifier and not trivial)
        else effective_wrap_up
    )
    summary = await _run_agent_loop(
        gsession,
        client,
        work_messages,
        write_tools,
        cfg,
        mcp,
        phase="smoke" if trivial else "worker",
        stop_at_remaining_sec=worker_stop,
        is_final=True,
        read_dedup=worker_dedup,
        ledger=ledger,
    )
    ledger.dedup_hits += worker_dedup.hits
    await _emit_heartbeat(gsession, ledger, "smoke" if trivial else "worker", started_at)

    # Phase 3 & Phase 4: Zero-token Preflight-First Short-Circuit + Verifier + Fix loop.
    # Loops max_fix_rounds + 1 so post-fix zero-token preflight always updates ledger
    # while LLM verifier stays gated to round_idx < max_fix_rounds (Guardrail #3).
    if (cfg.enable_preflight or cfg.enable_verifier) and not trivial:
      for round_idx in range(cfg.max_fix_rounds + 1):
        preflight_report: dict[str, Any] | None = None
        preflight_text = ""
        can_fix = round_idx < cfg.max_fix_rounds

        if cfg.enable_preflight and _eng_tools is not None and hasattr(_eng_tools, "run_preflight_audit"):
          gsession.invalidate_cache()
          candidates = list(register.get("deliverables") or [])
          seen_cand = set(candidates)
          for p in _extract_candidate_paths(gsession, summary, gsession.instruction):
            if p not in seen_cand:
              seen_cand.add(p)
              candidates.append(p)
          candidates = candidates[:40]
          if candidates:
            try:
              preflight_report = await _invoke_preflight_audit(gsession, candidates, register)
              preflight_text = _format_preflight_report(preflight_report)
              ledger.preflight_passed = bool(preflight_report.get("passed", True))
              ledger.hard_failures = list(preflight_report.get("hard_failures") or [])
              ledger.warnings = list(preflight_report.get("warnings") or [])
              await gsession.log(f"[preflight r{round_idx + 1}] {preflight_text[:1000]}")
            except Exception as exc:  # pylint: disable=broad-exception-caught
              await gsession.log(f"[preflight] skipped due to error: {type(exc).__name__}: {exc}")

        preflight_failed = bool(preflight_report and not preflight_report.get("passed", True))
        findings_parts: list[str] = []
        # Fix-round regression guard (None-safe per #81 Guardrail #3).
        if preflight_report is not None:
          cur_hard = len(ledger.hard_failures)
          if ledger.best_hard_failure_count is None:
            ledger.best_hard_failure_count = cur_hard
          elif cur_hard > ledger.best_hard_failure_count:
            ledger.regressions_detected += 1
            prev_best = ledger.best_hard_failure_count
            await gsession.log(
                f"[preflight r{round_idx + 1}] REGRESSION DETECTED: hard_failures {prev_best} -> {cur_hard}"
            )
            findings_parts.append(
                f"[REGRESSION WARNING] Hard failures increased from {prev_best} to {cur_hard}; "
                "revert regressive changes and fix the original defects first."
            )
          else:
            ledger.best_hard_failure_count = min(ledger.best_hard_failure_count, cur_hard)
        if preflight_failed and preflight_text:
          findings_parts.append(preflight_text)

        short_circuit = bool(preflight_failed and cfg.preflight_shortcircuit and can_fix)
        if short_circuit:
          ledger.short_circuits += 1
          await gsession.log(
              f"[preflight r{round_idx + 1}] short-circuiting LLM verifier -> direct Phase 4 fix"
          )

        verifier_failed = False
        if (
            cfg.enable_verifier
            and can_fix
            and not short_circuit
            and _has_time_for(_until(CHECK_SHARE / 2.0))
        ):
          verifier_dedup = context_mgr.ReadDedupTracker()
          review_body = (
              f"## Task\n{gsession.instruction}\n\n"
              + (f"## Constraint Plan\n{plan_text}\n\n" if plan_text else "")
              + (f"## Deterministic Preflight Audit\n{preflight_text}\n\n" if preflight_text else "")
              + f"## Engineer's Summary\n{summary}"
          )
          verifier_messages = [
              {
                  "role": "system",
                  "content": prompts.PHASE3_VERIFIER_SYSTEM.format(
                      workdir=gsession.workdir, mcp_note=mcp_note
                  ),
              },
              {"role": "user", "content": review_body},
          ]
          verifier_phase = (
              "verifier_clean"
              if (preflight_report is not None and not preflight_failed and not ledger.warnings)
              else "verifier"
          )
          verdict = await _run_agent_loop(
              gsession,
              client,
              verifier_messages,
              ro_tools,
              cfg,
              mcp,
              phase=verifier_phase,
              stop_at_remaining_sec=_until(CHECK_SHARE / 2.0),
              is_final=False,
              max_turns=cfg.verifier_max_turns,
              read_dedup=verifier_dedup,
              ledger=ledger,
          )
          ledger.verifier_verdict = verdict[:400]
          ledger.dedup_hits += verifier_dedup.hits
          await gsession.log(f"[verifier r{round_idx + 1} {verifier_phase}] {verdict[:1000]}")
          await _emit_heartbeat(gsession, ledger, verifier_phase, started_at)
          if not _is_verifier_pass(verdict):
            verifier_failed = True
            findings_parts.append(verdict)

        if not (preflight_failed or verifier_failed):
          break
        if not can_fix or not _has_time_for(effective_wrap_up):
          break

        combined_findings = "\n\n".join(findings_parts).strip()
        work_messages.append({
            "role": "user",
            "content": prompts.PHASE4_FIX_TEMPLATE.format(findings=combined_findings),
        })
        # Note: phase="fix" maps to the EXACT same effort as phase="worker" so
        # provider prefix caches stay warm!
        updated = await _run_agent_loop(
            gsession,
            client,
            work_messages,
            write_tools,
            cfg,
            mcp,
            phase="fix",
            stop_at_remaining_sec=effective_wrap_up,
            is_final=True,
            read_dedup=worker_dedup,
            ledger=ledger,
        )
        ledger.fix_rounds_run += 1
        if updated:
          summary = updated
        await _emit_heartbeat(gsession, ledger, f"fix_r{ledger.fix_rounds_run}", started_at)

    # Sync final dedup hits cleanly (avoid double-counting worker_dedup).
    await _emit_heartbeat(gsession, ledger, "done", started_at)
    final_out = (summary or gsession.final_message).strip()
    # Guardrail #4: NEVER append PE ledger footer on trivial smoke/MCP tasks.
    if not trivial and len(final_out) < 120:
      final_out = (final_out + _format_ledger_footer(ledger, gsession.written_paths)).strip()
      gsession.final_message = final_out
    return final_out
  except (asyncio.CancelledError, taskbridge.Cancelled):
    salvage = (gsession.final_message or "(stopped: task cancelled)").strip()
    if not trivial:
      salvage = (salvage + _format_ledger_footer(ledger, gsession.written_paths)).strip()
      gsession.final_message = salvage
    return salvage
  finally:
    await client.close()
    shutil.rmtree(cache_dir, ignore_errors=True)
