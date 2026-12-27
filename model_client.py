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

"""OpenAI-compatible streaming model client with provider-safe quirks handling.

Key guarantees:
- Streams by default (``stream=True, stream_options={"include_usage": True}``)
  to keep connections alive under the egress proxy's 1800s idle limit.
- Preserves provider extra fields verbatim on streamed deltas and tool calls
  (Gemini ``extra_content`` / ``thought_signature`` and Claude signed
  ``thinking_blocks``).
- Enforces strict per-model reasoning-effort and parameter rules:
  - Never sends ``thinkingBudget``, ``thinking: {"type": "disabled"}``,
    ``temperature``, ``top_p``, ``top_k``, or forced ``tool_choice``.
  - Never sends ``xhigh`` to Claude or Gemini models capped at ``high``.
  - Omits ``reasoning_effort`` for Llama/Gemma (and drops it on 400 fallback).
  - Applies Claude ``cache_control: {"type": "ephemeral"}`` on system prompt
    and newest message only (2 of Claude's 4 cache breakpoints).
- Detects ``finish_reason is None`` as ``StreamCut`` (discards partial turn
  before retry), classifies context-overflow errors as ``ContextOverflowError``,
  and retries transient 408/409/429/5xx/connection errors with backoff.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import time
from typing import Any

import openai

RETRY_WAITS = (5, 15, 30, 60, 120)
DEFAULT_MAX_OUTPUT_TOKENS = 32_000
DEFAULT_TIMEOUT_SEC = 1800

# Context overflow error patterns across Anthropic, OpenAI, Gemini, vLLM, xAI.
CONTEXT_FULL_RE = re.compile(
    r"context.?(length|window|size|limit)|maximum context|too many tokens"
    r"|prompt is too long|maximum prompt length"
    r"|(input|prompt|request|messages?)\b[^.]{0,40}(too long|exceed)"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)

# Error patterns indicating an endpoint rejects a specific parameter outright.
UNSUPPORTED_RE = re.compile(
    r"unsupported|unrecogni[sz]ed|unknown|not supported|does not support"
    r"|not (allowed|permitted)|extra (inputs|fields)|unexpected",
    re.I,
)

# Standard fields of streamed OpenAI objects; anything else in model_extra is
# preserved verbatim so Gemini thought signatures and Claude thinking blocks
# survive round-trips.
CALL_FIELDS = frozenset({"index", "id", "type", "function"})
FUNCTION_FIELDS = frozenset({"name", "arguments"})
DELTA_FIELDS = frozenset({
    "role",
    "content",
    "tool_calls",
    "function_call",
    "refusal",
    "audio",
    "annotations",
    "reasoning_content",
    "reasoning",
})

# Provider-hosted tool types rejected by the competition proxy.
BLOCKED_TOOL_TYPES = (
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
)

BAD_STREAM_REQUEST_CODES = frozenset({
    "invalid_request_error",
    "context_length_exceeded",
    "invalid_value",
    "invalid_prompt",
})


class ContextOverflowError(Exception):
  """Raised when the provider reports the prompt exceeds context window."""


class StreamCutError(openai.OpenAIError):
  """Raised when an SSE stream ends without a ``finish_reason``."""


class StreamBadRequestError(openai.OpenAIError):
  """Raised when an SSE stream emits a non-retryable bad-request error."""


@dataclasses.dataclass
class ModelUsage:
  """Normalized token usage reported for one completion call."""

  input_tokens: int = 0
  output_tokens: int = 0
  cache_read_tokens: int = 0


@dataclasses.dataclass
class ModelResponse:
  """Normalized completion response from streaming or non-streaming call."""

  message: dict[str, Any]
  text: str
  tool_calls: list[dict[str, Any]]
  finish_reason: str | None
  usage: ModelUsage | None


def _model_family_caps(model_name: str) -> tuple[str, tuple[str, ...], str | None]:
  """Returns ``(family, valid_efforts, highest_effort)`` for ``model_name``."""
  m = (model_name or "").lower()
  if "claude" in m:
    return "claude", ("low", "medium", "high", "max"), "max"
  if "gemini-helium" in m:
    return "gemini-helium", ("minimal", "low", "medium", "high", "xhigh"), "xhigh"
  if "gemini-4-neon" in m or "gemini-4-hydrogen" in m:
    return "gemini-xhigh", ("low", "medium", "high", "xhigh"), "xhigh"
  if "gemini" in m:
    return "gemini-std", ("low", "medium", "high"), "high"
  if "glm" in m:
    return "glm", ("low", "medium", "high", "max"), "max"
  if "gpt-oss" in m:
    return "gpt-oss", ("low", "medium", "high"), "high"
  if "llama" in m or "gemma" in m:
    return "no-effort", (), None
  return "other", ("low", "medium", "high"), "high"


def resolve_effort(model_name: str, phase: str, mode: str = "adaptive") -> str | None:
  """Resolves a safe ``reasoning_effort`` value for ``(model_name, phase, mode)``.

  Keeps ``worker`` and ``fix`` identical so provider prefix caches remain warm
  across repair rounds. Returns ``None`` for models that reject effort levels.
  """
  family, valid, highest = _model_family_caps(model_name)
  if not valid or highest is None:
    return None

  norm_mode = (mode or "adaptive").strip().lower()
  norm_phase = (phase or "worker").strip().lower()

  if norm_mode == "none":
    return None
  if norm_mode == "uniform":
    return highest
  if norm_mode in valid:
    return norm_mode
  if norm_mode in ("max", "xhigh"):
    return highest
  if norm_mode == "minimal":
    return "minimal" if "minimal" in valid else "low"

  # Adaptive phase routing (default Pareto-optimal mode).
  if norm_phase in ("worker", "fix"):
    return highest
  if norm_phase == "verifier_clean":
    if family == "gemini-helium":
      return "low"
    if family != "claude" and "low" in valid:
      return "low"
    if family != "claude" and "medium" in valid:
      return "medium"
    return "high" if "high" in valid else highest
  if norm_phase == "verifier":
    return "high" if "high" in valid else highest
  if norm_phase == "planner":
    if family == "claude":
      return "high"
    if family == "gemini-helium":
      return "low"
    return "medium" if "medium" in valid else highest
  if norm_phase == "smoke":
    if "minimal" in valid:
      return "minimal"
    return "low" if "low" in valid else highest
  return highest


def _needs_claude_cache_marks(model_name: str) -> bool:
  return "claude" in (model_name or "").lower()


def mark_cache_breakpoints(
    messages: list[dict[str, Any]], model_name: str
) -> list[dict[str, Any]]:
  """Returns messages marked with Claude ``cache_control`` when needed.

  Marks index 0 (system prompt) and index ``len-1`` (latest message), using
  2 of Claude's 4 cache breakpoints without mutating the stored conversation.
  """
  if not _needs_claude_cache_marks(model_name) or not messages:
    return messages
  out = list(messages)
  for idx in {0, len(out) - 1}:
    msg = out[idx]
    content = msg.get("content")
    if isinstance(content, str) and content:
      out[idx] = {
          **msg,
          "content": [{
              "type": "text",
              "text": content,
              "cache_control": {"type": "ephemeral"},
          }],
      }
    else:
      out[idx] = {**msg, "cache_control": {"type": "ephemeral"}}
  return out


def _sanitize_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
  """Filters out any tool definition that could trigger server-tool rejection."""
  if not tools:
    return None
  safe: list[dict[str, Any]] = []
  for tool in tools:
    if not isinstance(tool, dict):
      continue
    if tool.get("type") != "function":
      continue
    fn = tool.get("function")
    if not isinstance(fn, dict):
      continue
    name = str(fn.get("name") or "")
    if not name or name.lower() == "web_search":
      continue
    safe.append(tool)
  return safe or None


def _extra_fields(part: Any, known: frozenset[str]) -> dict[str, Any]:
  """Extracts non-null undeclared provider fields from an OpenAI SDK model."""
  extra = getattr(part, "model_extra", None) or {}
  if not isinstance(extra, dict):
    return {}
  return {k: v for k, v in extra.items() if k not in known and v is not None}


def _merge_thinking_blocks(
    blocks: list[dict[str, Any]], incoming: list[Any]
) -> list[dict[str, Any]]:
  """Accumulates streamed Claude ``thinking_blocks`` deltas until signed."""
  out = [dict(b) for b in blocks]
  for item in incoming:
    if not isinstance(item, dict):
      continue
    last = out[-1] if out else None
    if (
        last is None
        or last.get("signature")
        or last.get("data")
        or item.get("data")
        or last.get("type") != item.get("type")
    ):
      out.append(dict(item))
      continue
    last["thinking"] = (last.get("thinking") or "") + (item.get("thinking") or "")
    if item.get("signature"):
      last["signature"] = item["signature"]
  return out


def _merge_extra(old: Any, new: Any, key: str = "") -> Any:
  """Merges a single delta's extra field value into the accumulated value."""
  if key == "thinking_blocks" and isinstance(new, list):
    return _merge_thinking_blocks(old if isinstance(old, list) else [], new)
  if isinstance(old, dict) and isinstance(new, dict):
    merged_dict = dict(old)
    for k, v in new.items():
      merged_dict[k] = _merge_extra(old.get(k), v, k)
    return merged_dict
  if isinstance(old, list) and isinstance(new, list):
    return old + new
  return new


def _is_signed_thinking(block: Any) -> bool:
  return isinstance(block, dict) and bool(block.get("signature") or block.get("data"))


def _drop_unsigned_thinking(message: dict[str, Any]) -> dict[str, Any]:
  """Keeps only signed/redacted Claude thinking blocks."""
  if isinstance(message.get("thinking_blocks"), list):
    message["thinking_blocks"] = [
        b for b in message["thinking_blocks"] if _is_signed_thinking(b)
    ]
  psf = message.get("provider_specific_fields")
  if isinstance(psf, dict) and isinstance(psf.get("thinking_blocks"), list):
    message["provider_specific_fields"] = {
        **psf,
        "thinking_blocks": [
            b for b in psf["thinking_blocks"] if _is_signed_thinking(b)
        ],
    }
  return message


def _parse_usage(raw_usage: Any) -> ModelUsage | None:
  """Extracts normalized token counts from OpenAI/LiteLLM usage objects."""
  if raw_usage is None:
    return None
  prompt_tokens = int(getattr(raw_usage, "prompt_tokens", 0) or 0)
  completion_tokens = int(getattr(raw_usage, "completion_tokens", 0) or 0)
  cached = 0
  details = getattr(raw_usage, "prompt_tokens_details", None)
  if details is not None:
    cached = int(getattr(details, "cached_tokens", 0) or 0)
  if not cached:
    cached = int(getattr(raw_usage, "cache_read_input_tokens", 0) or 0)
  return ModelUsage(
      input_tokens=max(0, prompt_tokens),
      output_tokens=max(0, completion_tokens),
      cache_read_tokens=max(0, cached),
  )


def _classify_stream_error(error: Any) -> openai.OpenAIError:
  """Maps an in-stream error object to bad-request or retryable StreamCut."""
  def _field(name: str) -> Any:
    return error.get(name) if isinstance(error, dict) else getattr(error, name, None)

  msg = str(_field("message") or "")
  codes = {_field("type"), _field("code")}
  if (codes & BAD_STREAM_REQUEST_CODES) or CONTEXT_FULL_RE.search(msg):
    return StreamBadRequestError(msg)
  return StreamCutError(f"stream error: {msg}")


class _StreamReply:
  """Accumulates streamed chat completion deltas and preserves extra fields."""

  def __init__(self) -> None:
    self.text = ""
    self.reasoning = ""
    self.calls: dict[int, dict[str, Any]] = {}
    self.usage: ModelUsage | None = None
    self.finish_reason: str | None = None
    self.extra: dict[str, Any] = {}
    self._by_index: dict[int, int] = {}
    self._by_id: dict[str, int] = {}
    self._last: int | None = None

  def add_delta(self, delta: Any) -> None:
    content = getattr(delta, "content", None)
    if isinstance(content, str):
      self.text += content
    reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
    if isinstance(reasoning, str):
      self.reasoning += reasoning
    for k, v in _extra_fields(delta, DELTA_FIELDS).items():
      self.extra[k] = _merge_extra(self.extra.get(k), v, k)
    tool_calls = getattr(delta, "tool_calls", None)
    if tool_calls:
      for part in tool_calls:
        self._add_call(part)

  @staticmethod
  def _is_new_call(call: dict[str, Any], name: str) -> bool:
    if not call["name"]:
      return False
    if name != call["name"]:
      return True
    try:
      return isinstance(json.loads(call["arguments"]), dict)
    except ValueError:
      return False

  def _add_call(self, part: Any) -> None:
    index = getattr(part, "index", None)
    call_id = getattr(part, "id", None) or ""
    fn = getattr(part, "function", None)
    name = (getattr(fn, "name", None) or "") if fn else ""

    key = self._by_index.get(index) if index is not None else None
    if key is not None and call_id and self.calls[key]["id"] not in ("", call_id):
      key = None
    if key is not None and not call_id and name and self._is_new_call(self.calls[key], name):
      key = None
    if key is None and call_id:
      key = self._by_id.get(call_id)
    if (
        key is None
        and index is None
        and not call_id
        and self._last is not None
        and not (name and self._is_new_call(self.calls[self._last], name))
    ):
      key = self._last
    if key is None:
      key = len(self.calls)
      self.calls[key] = {
          "id": "",
          "name": "",
          "arguments": "",
          "extra": {},
          "function_extra": {},
      }
    if index is not None:
      self._by_index[index] = key
    if call_id:
      self._by_id[call_id] = key

    call = self.calls[key]
    call["id"] = call["id"] or call_id
    call["name"] = call["name"] or name
    if fn:
      args_piece = getattr(fn, "arguments", None) or ""
      call["arguments"] += args_piece
      call["function_extra"] = _merge_extra(
          call["function_extra"], _extra_fields(fn, FUNCTION_FIELDS)
      )
    call["extra"] = _merge_extra(call["extra"], _extra_fields(part, CALL_FIELDS))
    self._last = key

  def build_response(self) -> ModelResponse:
    tool_calls = [
        {
            **c["extra"],
            "id": c["id"] or f"call_{idx}",
            "type": "function",
            "function": {
                **c["function_extra"],
                "name": str(c["name"]).split("<|", 1)[0].strip(),
                "arguments": c["arguments"],
            },
        }
        for idx, c in enumerate(self.calls.values())
    ]
    message: dict[str, Any] = {
        **self.extra,
        "role": "assistant",
        "content": self.text or None,
    }
    if tool_calls:
      message["tool_calls"] = tool_calls
    if self.reasoning:
      message["reasoning_content"] = self.reasoning
    _drop_unsigned_thinking(message)
    return ModelResponse(
        message=message,
        text=self.text,
        tool_calls=tool_calls,
        finish_reason=self.finish_reason,
        usage=self.usage,
    )


def _retry_after_seconds(exc: Exception) -> float | None:
  """Reads a numeric ``Retry-After`` header from an API error if present."""
  response = getattr(exc, "response", None)
  headers = getattr(response, "headers", None)
  if not headers:
    return None
  raw = headers.get("retry-after") or headers.get("Retry-After")
  if raw is None:
    return None
  try:
    val = float(raw)
  except (TypeError, ValueError):
    return None
  if val > 0:
    return min(val, 120.0)
  return None


class ModelClient:
  """Async OpenAI-compatible client tailored to PLE proxy constraints."""

  def __init__(
      self,
      *,
      model: str | None = None,
      base_url: str | None = None,
      api_key: str | None = None,
      max_output_tokens: int | None = None,
      timeout_sec: float = DEFAULT_TIMEOUT_SEC,
      streaming: bool | None = None,
  ):
    self.model = model or os.environ.get("MODEL_NAME", "")
    self.base_url = (
        base_url
        or os.environ.get("MODEL_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or None
    )
    self.api_key = (
        api_key
        or os.environ.get("MODEL_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or "none"
    )
    self.max_output_tokens = int(
        max_output_tokens
        if max_output_tokens is not None
        else os.environ.get("PE_MAX_OUTPUT_TOKENS", str(DEFAULT_MAX_OUTPUT_TOKENS))
    )
    self.timeout_sec = float(timeout_sec)
    if streaming is None:
      self.streaming = os.environ.get("PE_STREAMING", "1").strip() not in ("0", "false", "no")
    else:
      self.streaming = bool(streaming)

    self._client: openai.AsyncOpenAI | None = None
    self._drop_effort = False
    self._drop_stream_options = False
    self._use_max_tokens = False

  def _get_client(self) -> openai.AsyncOpenAI:
    if self._client is None:
      kwargs: dict[str, Any] = {
          "api_key": self.api_key,
          "max_retries": 0,
          "timeout": self.timeout_sec,
      }
      if self.base_url:
        kwargs["base_url"] = self.base_url
      self._client = openai.AsyncOpenAI(**kwargs)
    return self._client

  async def close(self) -> None:
    if self._client is not None:
      try:
        await self._client.close()
      finally:
        self._client = None

  def _build_kwargs(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]] | None,
      *,
      phase: str,
      effort_mode: str,
      allow_tools: bool,
      streaming: bool,
  ) -> dict[str, Any]:
    token_param = "max_tokens" if self._use_max_tokens else "max_completion_tokens"
    kwargs: dict[str, Any] = {
        "model": self.model,
        "messages": mark_cache_breakpoints(messages, self.model),
        token_param: self.max_output_tokens,
    }
    safe_tools = _sanitize_tools(tools)
    if safe_tools:
      kwargs["tools"] = safe_tools
      # Strictly "auto" or "none" — never forced tool_choice ("required"/named).
      kwargs["tool_choice"] = "auto" if allow_tools else "none"
    elif not allow_tools:
      # Omit tool_choice when no tools are provided (strict providers reject it).
      pass

    if not self._drop_effort:
      effort = resolve_effort(self.model, phase, effort_mode)
      if effort is not None:
        kwargs["reasoning_effort"] = effort

    if streaming:
      kwargs["stream"] = True
      if not self._drop_stream_options:
        kwargs["stream_options"] = {"include_usage": True}

    return kwargs

  async def _consume_stream(self, stream: Any) -> ModelResponse:
    reply = _StreamReply()
    async for chunk in stream:
      err = getattr(chunk, "error", None)
      if err is None:
        extra = getattr(chunk, "model_extra", None) or {}
        if isinstance(extra, dict):
          err = extra.get("error")
      if err is not None:
        raise _classify_stream_error(err)

      usage = getattr(chunk, "usage", None)
      if usage is not None:
        reply.usage = _parse_usage(usage)

      choices = getattr(chunk, "choices", None) or []
      if not choices:
        continue
      choice = choices[0]
      delta = getattr(choice, "delta", None)
      if delta is not None:
        reply.add_delta(delta)
      finish = getattr(choice, "finish_reason", None)
      if finish is not None:
        reply.finish_reason = finish

    if reply.finish_reason is None:
      raise StreamCutError("stream ended before receiving finish_reason")
    return reply.build_response()

  def _parse_non_stream(self, completion: Any) -> ModelResponse:
    choice = completion.choices[0]
    msg_obj = choice.message
    turn = msg_obj.model_dump(exclude_none=True)
    _drop_unsigned_thinking(turn)
    tool_calls = turn.get("tool_calls") or []
    text = msg_obj.content or ""
    usage = _parse_usage(getattr(completion, "usage", None))
    return ModelResponse(
        message=turn,
        text=text,
        tool_calls=tool_calls,
        finish_reason=getattr(choice, "finish_reason", None),
        usage=usage,
    )

  async def complete(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]] | None = None,
      *,
      session: Any = None,
      phase: str = "worker",
      effort_mode: str = "adaptive",
      allow_tools: bool = True,
      deadline_remaining: float | None = None,
  ) -> ModelResponse:
    """Executes one model call with streaming, retries, and usage reporting.

    Raises:
      ContextOverflowError: If the provider reports context window exhaustion.
      asyncio.TimeoutError: If ``deadline_remaining`` expires.
      openai.APIError: On unrecoverable non-retryable API errors.
    """
    client = self._get_client()
    waits = iter(RETRY_WAITS)
    deadline = (
        time.monotonic() + float(deadline_remaining)
        if deadline_remaining is not None
        else None
    )

    def _remaining() -> float | None:
      return None if deadline is None else (deadline - time.monotonic())

    while True:
      kwargs = self._build_kwargs(
          messages,
          tools,
          phase=phase,
          effort_mode=effort_mode,
          allow_tools=allow_tools,
          streaming=self.streaming,
      )
      rem = _remaining()
      if rem is not None and rem <= 0.1:
        raise asyncio.TimeoutError("no time left for model call")
      try:
        coro = client.chat.completions.create(**kwargs)
        result = (
            await asyncio.wait_for(coro, timeout=rem)
            if rem is not None
            else await coro
        )
        if hasattr(result, "__aiter__"):
          rem = _remaining()
          if rem is not None:
            if rem <= 0.1:
              raise asyncio.TimeoutError("no time left to read stream")
            response = await asyncio.wait_for(
                self._consume_stream(result), timeout=rem
            )
          else:
            response = await self._consume_stream(result)
        else:
          response = self._parse_non_stream(result)
      except ContextOverflowError:
        raise
      except asyncio.TimeoutError:
        raise
      except openai.OpenAIError as exc:
        status = getattr(exc, "status_code", None)
        msg = str(exc)

        # Context window overflow (HTTP 400 or in-stream bad request).
        if (
            status == 400 or isinstance(exc, StreamBadRequestError)
        ) and CONTEXT_FULL_RE.search(msg):
          raise ContextOverflowError(msg) from exc

        # Graceful parameter fallbacks on HTTP 400.
        if status == 400 and UNSUPPORTED_RE.search(msg):
          low = msg.lower()
          if "max_completion_tokens" in low and not self._use_max_tokens:
            self._use_max_tokens = True
            if session is not None:
              await session.log("endpoint rejected max_completion_tokens; retrying with max_tokens")
            continue
          if "stream_options" in low and not self._drop_stream_options:
            self._drop_stream_options = True
            if session is not None:
              await session.log("endpoint rejected stream_options; retrying without it")
            continue
          if "reasoning_effort" in low and not self._drop_effort:
            self._drop_effort = True
            if session is not None:
              await session.log("endpoint rejected reasoning_effort; retrying without it")
            continue

        # Retryable errors: StreamCut, no HTTP status, 408/409/429, 5xx.
        retryable = isinstance(exc, StreamCutError) or (
            status is None
            or status in (408, 409, 429)
            or (isinstance(status, int) and status >= 500)
        )
        if not retryable:
          raise

        wait = next(waits, None)
        if wait is None:
          raise
        retry_after = _retry_after_seconds(exc)
        if retry_after is not None:
          wait = max(1.0, min(retry_after, wait * 2))
        rem = _remaining()
        if rem is not None:
          if rem <= 1.0:
            raise asyncio.TimeoutError("no time left to retry model call") from exc
          wait = min(wait, max(0.5, rem - 0.5))
        if session is not None:
          await session.log(
              f"model call transient failure ({type(exc).__name__} {status}: "
              f"{msg[:160]}); retrying in {wait:.1f}s"
          )
        await asyncio.sleep(wait)
        continue

      # Report usage immediately to evaluator protocol.
      if session is not None and response.usage is not None:
        await session.usage(
            self.model,
            response.usage.input_tokens,
            response.usage.output_tokens,
            response.usage.cache_read_tokens,
        )
      return response
