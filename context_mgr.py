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

"""Prefix-cache-safe context management and truncation for PE-Guard.

Never drops assistant messages, Claude signed ``thinking_blocks``, or Gemini
``extra_content`` / ``thought_signature`` tool calls. Only compacts the text of
older ``role == "tool"`` result messages so tool-call pairing and prompt
prefix caches remain valid.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

DEFAULT_RESULT_CHARS = 24_000
DEFAULT_TRIGGER_CHARS = 450_000
DEFAULT_KEEP_RECENT = 8
DEFAULT_CUT_KEEP = 1_000
COMPACT_MARKER = "[... compacted to save context; re-run tool if full output needed]"


def clip_text(text: str, limit: int = DEFAULT_RESULT_CHARS) -> str:
  """Truncates ``text`` in the middle if it exceeds ``limit`` characters.

  Preserves 2/3 of the head and 1/3 of the tail so error summaries and trailing
  metrics stay visible.

  Args:
    text: Input text to clip.
    limit: Maximum length in characters.

  Returns:
    The original or middle-truncated string.
  """
  if not isinstance(text, str):
    text = str(text)
  if limit <= 0 or len(text) <= limit:
    return text
  head = (limit * 2) // 3
  tail = max(0, limit - head)
  omitted = len(text) - head - tail
  tail_part = text[-tail:] if tail > 0 else ""
  return f"{text[:head]}\n[... {omitted} characters cut ...]\n{tail_part}"


def _content_chars(content: Any) -> int:
  """Estimates character count for a message's ``content`` field."""
  if isinstance(content, str):
    return len(content)
  if isinstance(content, list):
    total = 0
    for block in content:
      if isinstance(block, dict):
        if isinstance(block.get("text"), str):
          total += len(block["text"])
        else:
          total += len(json.dumps(block, ensure_ascii=False))
      elif isinstance(block, str):
        total += len(block)
    return total
  if content is None:
    return 0
  return len(str(content))


def total_chars(messages: list[dict[str, Any]]) -> int:
  """Returns approximate total character footprint of ``messages``."""
  total = 0
  for msg in messages:
    total += _content_chars(msg.get("content"))
    reasoning = msg.get("reasoning_content")
    if isinstance(reasoning, str):
      total += len(reasoning)
    calls = msg.get("tool_calls")
    if isinstance(calls, list):
      for call in calls:
        if isinstance(call, dict):
          fn = call.get("function")
          if isinstance(fn, dict):
            total += len(str(fn.get("name") or ""))
            total += len(str(fn.get("arguments") or ""))
  return total


def is_already_compacted(text: str) -> bool:
  """Returns ``True`` if ``text`` has already been compacted."""
  return COMPACT_MARKER in text


def _is_already_compacted(text: str) -> bool:
  return is_already_compacted(text)


# Full selector args defining cache identity for cad_inspect (per #47 Guardrail #4).
CAD_INSPECT_SELECTOR_KEYS = (
    "path",
    "mode",
    "query",
    "page_range",
    "start_page",
    "end_page",
    "sheet",
    "member",
    "max_rows",
    "min_clearance_m",
    "context_chars",
)


class ReadDedupTracker:
  """Prefix-cache-safe duplicate-read suppressor for unchanged files.

  Stores ``(sha256, msg_index, char_len)`` keyed by ``(tool_name, canonical_key)``
  and never mutates prior messages. Automatically bypassed when ``refresh=True``
  or when the earlier tool message has already been compacted.
  """

  def __init__(self) -> None:
    self._entries: dict[tuple[str, str], tuple[str, int, int]] = {}
    self.hits: int = 0

  def clear(self) -> None:
    """Clears all recorded read entries (called on any write/edit/bash)."""
    self._entries.clear()

  @staticmethod
  def make_key(tool_name: str, args: dict[str, Any], norm_path: str = "") -> str | None:
    """Builds a canonical cache key for ``read_file`` or ``cad_inspect``."""
    if args.get("refresh"):
      return None
    if tool_name == "read_file":
      path = norm_path or str(args.get("path") or "").strip().replace("\\", "/")
      if not path:
        return None
      return json.dumps({"path": path}, sort_keys=True, ensure_ascii=False)
    if tool_name == "cad_inspect":
      payload: dict[str, Any] = {}
      for key in CAD_INSPECT_SELECTOR_KEYS:
        if key == "path" and norm_path:
          payload[key] = norm_path
        elif key in args and args[key] is not None:
          payload[key] = args[key]
      if "path" not in payload:
        return None
      return json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return None

  def check(
      self,
      tool_name: str,
      args: dict[str, Any],
      messages: list[dict[str, Any]],
      *,
      norm_path: str = "",
  ) -> str | None:
    """Returns a compact pointer if the same unchanged read is still uncompacted."""
    key_str = self.make_key(tool_name, args, norm_path=norm_path)
    if key_str is None:
      return None
    entry = self._entries.get((tool_name, key_str))
    if entry is None:
      return None
    digest, msg_idx, char_len = entry
    if not (0 <= msg_idx < len(messages)):
      return None
    msg = messages[msg_idx]
    if msg.get("role") != "tool":
      return None
    if is_already_compacted(str(msg.get("content") or "")):
      return None
    self.hits += 1
    return (
        f"[unchanged since earlier turn (msg {msg_idx}, sha256={digest[:12]}, "
        f"{char_len} chars already in context above); pass refresh=true if needed]"
    )

  def record(
      self,
      tool_name: str,
      args: dict[str, Any],
      content: str,
      msg_index: int,
      *,
      norm_path: str = "",
  ) -> None:
    """Records a completed read result for future duplicate suppression."""
    if not isinstance(content, str) or content.startswith("error:"):
      return
    key_str = self.make_key(tool_name, args, norm_path=norm_path)
    if key_str is None:
      return
    digest = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()
    self._entries[(tool_name, key_str)] = (digest, msg_index, len(content))


def compact_messages(
    messages: list[dict[str, Any]],
    *,
    force: bool = False,
    trigger_chars: int = DEFAULT_TRIGGER_CHARS,
    keep_recent: int = DEFAULT_KEEP_RECENT,
    cut_keep: int = DEFAULT_CUT_KEEP,
) -> int:
  """Compacts older large ``tool`` result messages in place.

  Safe invariants:
  - Never removes or modifies system/user messages (indices 0, 1 stay intact).
  - Never removes or alters assistant turns, preserving Claude signed
    ``thinking_blocks`` and Gemini ``extra_content`` / ``thought_signature``.
  - Never breaks ``tool_call_id`` pairing.
  - Idempotent: skips tool results that already contain ``COMPACT_MARKER``
    unless ``force`` falls back to trimming them harder.

  Args:
    messages: Mutable list of OpenAI chat messages.
    force: If ``True``, compact even when below ``trigger_chars`` (used on
      HTTP 400 context-overflow recovery).
    trigger_chars: Proactive character threshold when ``force`` is ``False``.
    keep_recent: Number of most-recent tool messages to preserve untouched on
      proactive compaction.
    cut_keep: Characters to retain from the head of each compacted tool result.

  Returns:
    Number of tool result messages compacted.
  """
  if not force and total_chars(messages) <= trigger_chars:
    return 0

  # Find all eligible tool messages (never touch indices 0 or 1).
  tool_indices = [
      i
      for i, m in enumerate(messages)
      if i >= 2 and m.get("role") == "tool" and isinstance(m.get("content"), str)
  ]
  if not tool_indices:
    return 0

  # Prefer compacting long, uncompacted results outside the recent window.
  min_len = max(cut_keep * 2, 200)
  older_pool = tool_indices[:-keep_recent] if keep_recent > 0 else tool_indices
  candidates = [
      i
      for i in older_pool
      if len(messages[i]["content"]) > min_len
      and not _is_already_compacted(messages[i]["content"])
  ]

  # On reactive overflow (force=True), expand to all uncompacted long tool
  # results, then to any long tool result (even previously compacted ones).
  if not candidates and force:
    candidates = [
        i
        for i in tool_indices
        if len(messages[i]["content"]) > min_len
        and not _is_already_compacted(messages[i]["content"])
    ]
  if not candidates and force:
    smaller_min = max(300, cut_keep // 2)
    candidates = [
        i for i in tool_indices if len(messages[i]["content"]) > smaller_min
    ]
    if candidates:
      cut_keep = min(cut_keep, max(200, smaller_min // 2))

  if not candidates:
    return 0

  # Halve the oldest eligible results (at least 1).
  cut = candidates[: max(1, (len(candidates) + 1) // 2)]
  compacted = 0
  for idx in cut:
    raw = messages[idx]["content"]
    if len(raw) <= cut_keep + len(COMPACT_MARKER) + 2:
      continue
    messages[idx] = {
        **messages[idx],
        "content": f"{raw[:cut_keep]}\n{COMPACT_MARKER}",
    }
    compacted += 1
  return compacted
