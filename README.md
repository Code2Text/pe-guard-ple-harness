# PE-Guard Agent Harness

PE-Guard is a generalizable, compliance-ready agent harness for **Physical-Engineering's Last Exam (PLE)** built on the Google Research PLE Serve Protocol v1 (`taskbridge.py`).

## Architecture

PE-Guard separates reasoning, deterministic engineering verification, and container execution across five phases aligned with PLE's constrained optimization metric ($s = 0.4p + 0.6 \cdot G \cdot O'$):

- **Phase 0 — Zero-Token Recon**: Single bounded read-only container inventory and MCP server discovery via `session.http()`.
- **Phase 1 — PE Intake & Constraint Register (`planner`, read-only)**: Extracts exact deliverable paths/formats, hard feasibility constraints (`G=1` gates), SI/Imperial unit traps, and the optimization objective (`O'`).
- **Phase 2 — Feasibility-First Solve & Optimize (`worker`, full tools)**: Proves `G=1` with code and deterministic tools first, writes valid deliverables early, then optimizes `O'` while preserving `G=1`.
- **Phase 3 — Zero-Token Preflight + Fresh Adversarial Verifier**: Runs deterministic checks (`eng_tools.run_preflight_audit`) followed by a fresh read-only reviewer inspecting deliverables on disk.
- **Phase 4 — Targeted Fix Loop**: Feeds hard `[HARD/G=0]` and soft `[SOFT/OPT]` findings back into the warm worker context with constant reasoning effort to preserve prompt prefix caches.

## Modules

- `serve.py`: WebSocket v1 server entrypoint (`0.0.0.0:$PORT`, `ping_interval=None`, `max_size=16 MiB`).
- `taskbridge.py`: Verbatim copy of `google-research/ple` Serve Protocol v1 plumbing.
- `harness.py`: 5-phase orchestrator, `asyncio.Semaphore(6)` request guard, `/tmp` cache lifecycle, and ablation flag loader.
- `model_client.py`: Streaming OpenAI-compatible client preserving Gemini `thought_signature` / `extra_content` and Claude signed `thinking_blocks`, with strict per-model parameter and reasoning-effort rules.
- `mcp_bridge.py`: Hybrid MCP tool manager using `taskbridge.MCPClient` (eager registration up to `PE_MCP_EAGER_LIMIT` and 40k schema chars; indexed `mcp_search_tools` + `mcp_call_tool` meta-tools above limit).
- `context_mgr.py`: Prefix-cache-safe context compaction that never drops assistant turns, signed thinking blocks, or tool-call signatures.
- `prompts.py`: Generalizable Physical Engineering PE QA/QC prompts (zero task-specific hardcoding).
- `eng_tools/`: Dual-container deterministic engineering tools (`unit_calc`, `eng_solve`, `cad_inspect`, `audit_deliverables`).

## Ablation Environment Flags

| Flag | Default | Description |
| --- | --- | --- |
| `PE_PHASE_EFFORT` | `adaptive` | Reasoning effort routing (`adaptive`, `uniform`, `low`/`medium`/`high`/`xhigh`/`max`) |
| `PE_MCP_EAGER_LIMIT` | `16` | Max MCP tools registered natively before switching to meta-tools |
| `PE_ENABLE_ENG_TOOLS` | `1` | Enable serve-side deterministic engineering tools |
| `PE_ENABLE_PREFLIGHT` | `1` | Enable zero-token preflight deliverable audit |
| `PE_ENABLE_VERIFIER` | `1` | Enable fresh-context adversarial verifier |
| `PE_ENABLE_PLANNER` | `1` | Enable Phase 1 PE Constraint Register planner |
| `PE_ENABLE_RECON` | `1` | Enable zero-token Phase 0 recon |
| `PE_MAX_FIX_ROUNDS` | `2` | Maximum targeted repair rounds |
| `PE_COMPACT_TRIGGER_CHARS` | `450000` | Proactive tool-result compaction threshold |
| `PE_RESULT_CHARS` | `24000` | Per-tool output clipping threshold |
| `PE_WRAP_UP_SEC` | `240` | Seconds reserved before deadline for graceful wrap-up |
| `PE_MAX_OUTPUT_TOKENS` | `32000` | Completion token cap per model turn |
| `PE_STREAMING` | `1` | Stream SSE responses to survive long-turn idle limits |

## License

Apache-2.0 (see `LICENSE`).
