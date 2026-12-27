"""PE-Guard Serve-side deterministic physical-engineering tool suite.

Exported interface contract with `core-server`:
- `TOOL_NAMES`: frozenset of tool names
- `READ_ONLY_TOOL_NAMES`: frozenset of read-only tool names (all 4 are read-only)
- `get_tool_schemas(read_only: bool = False) -> list[dict]`
- `async def dispatch_tool(name: str, args: dict, session: Any, cache_dir: pathlib.Path) -> str`
- `async def run_preflight_audit(session: Any, paths: list[str], constraints: list[dict] | None = None, ...) -> dict`
- `invalidate_cache(cache_dir: pathlib.Path | None, path: str | None = None, workdir: str = "/app") -> None`

This module is strictly pure-stdlib at import time: all scientific/CAD/document
dependencies (`pint`, `numpy`, `scipy`, `sympy`, `ezdxf`, `pypdf`, `openpyxl`,
`yaml`) are imported lazily inside the tool handlers on first use.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

MAX_OUTPUT_CHARS = 16000

TOOL_NAMES: frozenset[str] = frozenset({
    "unit_calc",
    "eng_solve",
    "cad_inspect",
    "audit_deliverables",
})
READ_ONLY_TOOL_NAMES: frozenset[str] = TOOL_NAMES

_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "unit_calc",
            "description": "Pint SI/Imperial convert, eval, check_dim, bounds, wire_lookup (kip, ksi, psf, gpm, cfm, TR, kVA, MPa).",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["convert", "eval", "check_dim", "bounds", "wire_lookup"]},
                    "value": {"type": "number"},
                    "from_unit": {"type": "string"},
                    "to_unit": {"type": "string"},
                    "expression": {"type": "string"},
                    "variables": {"type": "object"},
                    "lhs": {"type": "string"},
                    "rhs": {"type": "string"},
                    "tol_rel": {"type": "number"},
                    "quantity_kind": {"type": "string"},
                    "min_val": {},
                    "max_val": {},
                    "awg": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "eng_solve",
            "description": "SymPy/SciPy solver: algebraic, linear, optimize (LP/SLSQP), balance, dcr, eval_batch, interpolate, lcc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["algebraic", "linear", "optimize", "balance", "dcr", "eval_batch", "interpolate", "lcc"],
                    },
                    "equations": {"type": "array", "items": {"type": "string"}},
                    "variables": {},
                    "initial_guess": {},
                    "A": {"type": "array"},
                    "b": {"type": "array"},
                    "objective": {"type": "string"},
                    "sense": {"type": "string", "enum": ["min", "max"]},
                    "c": {"type": "array", "items": {"type": "number"}},
                    "A_ub": {"type": "array"},
                    "b_ub": {"type": "array", "items": {"type": "number"}},
                    "A_eq": {"type": "array"},
                    "b_eq": {"type": "array", "items": {"type": "number"}},
                    "constraints": {"type": "array", "items": {"type": "string"}},
                    "bounds": {},
                    "checks": {"type": "array", "items": {"type": "object"}},
                    "terms": {},
                    "target": {"type": "number"},
                    "tol": {"type": "number"},
                    "expressions": {"type": "object"},
                    "x_grid": {"type": "array", "items": {"type": "number"}},
                    "y_grid": {"type": "array", "items": {"type": "number"}},
                    "z_grid": {"type": "array"},
                    "x": {},
                    "y": {"type": "number"},
                    "scale": {"type": "string", "enum": ["linear", "logx", "logy", "loglog"]},
                    "layout": {"type": "string", "enum": ["xy", "yx"]},
                    "discount_rate": {"type": "number"},
                    "analysis_years": {"type": "integer"},
                    "energy_escalation_rate": {"type": "number"},
                    "om_escalation_rate": {"type": "number"},
                    "alternatives": {"type": "array", "items": {"type": "object"}},
                    "baseline_name": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cad_inspect",
            "description": "Bounded extractor: dxf (dxf_takeoff), pdf (hits/index), xlsx, csv/json/yaml, ifc (ifc_clash), zip.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "mode": {"type": "string", "enum": ["summary", "ifc_clash", "dxf_takeoff"]},
                    "min_clearance_m": {"type": "number"},
                    "query": {"type": "string"},
                    "page_range": {"type": "string"},
                    "start_page": {"type": "integer"},
                    "end_page": {"type": "integer"},
                    "context_chars": {"type": "integer"},
                    "max_hits": {"type": "integer"},
                    "sheet": {"type": "string"},
                    "member": {"type": "string"},
                    "max_rows": {"type": "integer"},
                    "refresh": {"type": "boolean"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "audit_deliverables",
            "description": "Fresh-read QA/QC gate (G=1/0): zip, py AST, json/csv/yaml NaN, xlsx errors, ifc, dxf, constraints.",
            "parameters": {
                "type": "object",
                "properties": {
                    "paths": {"type": "array", "items": {"type": "string"}},
                    "constraints": {"type": "array", "items": {"type": "object"}},
                    "expected_zip_members": {},
                    "banned_imports": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["paths"],
            },
        },
    },
]


def get_tool_schemas(read_only: bool = False) -> list[dict[str, Any]]:
    """Return OpenAI function-calling schemas for eng_tools."""
    if read_only:
        return [s for s in _TOOL_SCHEMAS if s["function"]["name"] in READ_ONLY_TOOL_NAMES]
    return list(_TOOL_SCHEMAS)


def invalidate_cache(
    cache_dir: pathlib.Path | None,
    path: str | None = None,
    workdir: str = "/app",
) -> None:
    """Remove one cached task file or clear all cached task files (lazy import)."""
    if cache_dir is None:
        return
    from .cad_docs import invalidate_cache as _invalidate_cache

    _invalidate_cache(cache_dir, path=path, workdir=workdir)


async def run_preflight_audit(
    session: Any,
    paths: list[str],
    constraints: list[dict[str, Any]] | None = None,
    *,
    cache_dir: pathlib.Path | None = None,
    expected_zip_members: dict[str, list[str]] | None = None,
    banned_imports: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministic zero-token QA/QC preflight audit (lazy import)."""
    from .deliverable_audit import run_preflight_audit as _run_preflight_audit

    return await _run_preflight_audit(
        session=session,
        paths=paths,
        constraints=constraints,
        cache_dir=cache_dir,
        expected_zip_members=expected_zip_members,
        banned_imports=banned_imports,
    )


async def dispatch_tool(
    name: str,
    args: dict[str, Any],
    session: Any,
    cache_dir: pathlib.Path,
) -> str:
    """Dispatch an eng_tools call lazily; never raises; returns compact JSON <= 16000 chars."""
    try:
        safe_args = args if isinstance(args, dict) else {}
        if name == "unit_calc":
            from .units_dim import run_unit_calc

            result = run_unit_calc(safe_args)
        elif name == "eng_solve":
            from .solvers import run_eng_solve

            result = run_eng_solve(safe_args)
        elif name == "cad_inspect":
            from .cad_docs import run_cad_inspect

            result = await run_cad_inspect(safe_args, session=session, cache_dir=cache_dir)
        elif name == "audit_deliverables":
            from .deliverable_audit import run_audit_deliverables

            result = await run_audit_deliverables(safe_args, session=session, cache_dir=cache_dir)
        else:
            result = {"ok": False, "error": f"Unknown eng_tools tool: {name!r}"}
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        from .cad_docs import compact_json

        return compact_json(result, max_chars=MAX_OUTPUT_CHARS)
    except Exception as exc:
        fallback = {"ok": False, "error": f"Serialization error: {type(exc).__name__}: {exc}"}
        return json.dumps(fallback, separators=(",", ":"), ensure_ascii=False)[:MAX_OUTPUT_CHARS]


__all__ = [
    "TOOL_NAMES",
    "READ_ONLY_TOOL_NAMES",
    "get_tool_schemas",
    "dispatch_tool",
    "run_preflight_audit",
    "invalidate_cache",
]
