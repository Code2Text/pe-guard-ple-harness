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
            "description": (
                "Deterministic physical-engineering unit converter, dimensional expression "
                "evaluator, equation homogeneity checker, sanity-bounds verifier, and standard "
                "AWG/kcmil conductor lookup (Pint-powered). Supports SI and Imperial engineering "
                "units including kip, ksi, psf, plf, kip*ft, gpm, cfm, ton_of_refrigeration, "
                "Btu/hr, kW, kVA, Pa/MPa/GPa, N*m."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["convert", "eval", "check_dim", "bounds", "wire_lookup"],
                        "description": "Operation mode.",
                    },
                    "value": {"type": "number", "description": "Numeric value for convert or bounds."},
                    "from_unit": {"type": "string", "description": "Source unit (e.g. 'kip*ft', 'gpm', 'MPa')."},
                    "to_unit": {"type": "string", "description": "Target unit (e.g. 'kN*m', 'm**3/s', 'ksi')."},
                    "expression": {"type": "string", "description": "Dimensional expression for eval mode."},
                    "variables": {"type": "object", "description": "Variable map for eval mode (e.g. {'F': '12 kip', 'L': '20 ft'})."},
                    "lhs": {"type": "string", "description": "Left-hand side quantity for check_dim."},
                    "rhs": {"type": "string", "description": "Right-hand side quantity for check_dim."},
                    "tol_rel": {"type": "number", "description": "Optional relative tolerance for check_dim."},
                    "quantity_kind": {"type": "string", "description": "Optional sanity-check kind (e.g. 'yield_stress_pa', 'voltage_drop_pct')."},
                    "min_val": {"description": "Optional lower bound (number or quantity string)."},
                    "max_val": {"description": "Optional upper bound (number or quantity string)."},
                    "awg": {"type": "string", "description": "Conductor size for wire_lookup (e.g. '4/0', '12', '500kcmil')."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "eng_solve",
            "description": (
                "Safe sandboxed symbolic and numerical engineering solver (SymPy/SciPy/NumPy; "
                "no eval/exec). Modes: 'algebraic' (solve/nsolve), 'linear' (Ax=b with condition "
                "number), 'optimize' (LP via HiGHS or nonlinear SLSQP with explicit constraint "
                "feasibility slack G=1 check), 'balance' (equilibrium/mass/energy sum checks), "
                "'dcr' (demand/capacity ratio and safety factor batch checks), 'eval_batch', "
                "'interpolate' (1D linear/log & 2D bilinear code-table lookup with extrapolation flag), "
                "'lcc' (multi-alternative NPV, EAC, SIR, simple payback life-cycle cost)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["algebraic", "linear", "optimize", "balance", "dcr", "eval_batch", "interpolate", "lcc"],
                        "description": "Solver mode.",
                    },
                    "equations": {"type": "array", "items": {"type": "string"}, "description": "Equations for algebraic mode (e.g. '2*x + y = 10')."},
                    "variables": {"description": "List of variable names (or dict of values for eval_batch)."},
                    "initial_guess": {"description": "Optional numeric initial guess list or dict."},
                    "A": {"type": "array", "description": "2D coefficient matrix for linear mode."},
                    "b": {"type": "array", "description": "RHS vector for linear mode."},
                    "objective": {"type": "string", "description": "Symbolic objective expression for optimize mode."},
                    "sense": {"type": "string", "enum": ["min", "max"], "description": "Optimization sense."},
                    "c": {"type": "array", "items": {"type": "number"}, "description": "LP cost vector for linprog."},
                    "A_ub": {"type": "array", "description": "LP inequality matrix A_ub @ x <= b_ub."},
                    "b_ub": {"type": "array", "items": {"type": "number"}, "description": "LP inequality RHS."},
                    "A_eq": {"type": "array", "description": "LP equality matrix A_eq @ x == b_eq."},
                    "b_eq": {"type": "array", "items": {"type": "number"}, "description": "LP equality RHS."},
                    "constraints": {"type": "array", "items": {"type": "string"}, "description": "Constraints (e.g. 'x + y <= 10', '2*x == 4')."},
                    "bounds": {"description": "Variable bounds list [[lo, hi], ...] or dict."},
                    "checks": {"type": "array", "items": {"type": "object"}, "description": "Batch checks for dcr ({name, demand, capacity, min_sf?}) or balance ({name, terms, target, tol})."},
                    "terms": {"description": "Single balance term list or dict."},
                    "target": {"type": "number", "description": "Target balance sum (default 0)."},
                    "tol": {"type": "number", "description": "Numerical tolerance."},
                    "expressions": {"type": "object", "description": "Named expressions for eval_batch."},
                    "x_grid": {"type": "array", "items": {"type": "number"}, "description": "Grid x-coordinates for interpolate mode."},
                    "y_grid": {"type": "array", "items": {"type": "number"}, "description": "1D output values or 2D grid y-coordinates for interpolate mode."},
                    "z_grid": {"type": "array", "description": "2D table values z_grid[ix][iy] (or layout='yx') for bilinear interpolate."},
                    "x": {"description": "Query x value (number or list) for interpolate mode."},
                    "y": {"type": "number", "description": "Query y value for 2D interpolate mode."},
                    "scale": {"type": "string", "enum": ["linear", "logx", "logy", "loglog"], "description": "Axis scaling for 1D interpolate."},
                    "layout": {"type": "string", "enum": ["xy", "yx"], "description": "Matrix layout for 2D z_grid (default 'xy')."},
                    "discount_rate": {"type": "number", "description": "Annual discount rate as decimal fraction (e.g. 0.05) for lcc mode."},
                    "analysis_years": {"type": "integer", "description": "Study horizon in years for lcc mode."},
                    "energy_escalation_rate": {"type": "number", "description": "Optional annual energy cost escalation fraction."},
                    "om_escalation_rate": {"type": "number", "description": "Optional annual O&M cost escalation fraction."},
                    "alternatives": {"type": "array", "items": {"type": "object"}, "description": "LCC alternatives: [{name, capex, annual_energy?, annual_om?, replacements?, replacement_interval_years?, replacement_cost?, salvage_value?}]."},
                    "baseline_name": {"type": "string", "description": "Optional baseline alternative name for SIR/payback."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cad_inspect",
            "description": (
                "Bounded structured extractor for engineering files in the task container: "
                ".dxf (layers, entities, bbox, text/dimensions, blocks), .pdf (page range text, "
                "multi-hit keyword search across all pages, automatic Addendum/Section/Table index), "
                ".xlsx (sheets, bounded preview, formula error scan), .csv/.tsv/.json/.yaml "
                "(schema, stats, NaN/Inf scan), .ifc (STEP header, schema, entity counts, and "
                "mode='ifc_clash' pure-Python 3D placement/AABB clearance & clash check), and "
                ".zip (member listing, CRC, nested member inspection). Output capped <= 16,000 chars."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute or workdir-relative POSIX path in task container."},
                    "mode": {"type": "string", "enum": ["summary", "ifc_clash"], "description": "Inspection mode (use 'ifc_clash' for 3D IFC clearance/clash analysis)."},
                    "min_clearance_m": {"type": "number", "description": "Minimum required clearance in meters for mode='ifc_clash' (default 0.0)."},
                    "query": {"type": "string", "description": "Optional case-insensitive keyword filter."},
                    "page_range": {"type": "string", "description": "PDF page range like '1-5'."},
                    "start_page": {"type": "integer", "description": "PDF start page (1-indexed)."},
                    "end_page": {"type": "integer", "description": "PDF end page (1-indexed)."},
                    "context_chars": {"type": "integer", "description": "Snippet context window chars for PDF multi-hit search (default 140)."},
                    "max_hits": {"type": "integer", "description": "Max PDF query hits across all pages (default 40)."},
                    "sheet": {"type": "string", "description": "XLSX sheet name to preview."},
                    "member": {"type": "string", "description": "ZIP member path to inspect inside archive."},
                    "max_rows": {"type": "integer", "description": "Max preview rows for CSV/XLSX (default 25)."},
                    "refresh": {"type": "boolean", "description": "Bypass cache and re-read fresh bytes from task container."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "audit_deliverables",
            "description": (
                "Zero-token deterministic QA/QC deliverable audit aligned to PLE hard "
                "feasibility gates (G=1 vs G=0). Always reads fresh bytes from the task container. "
                "Verifies existence, non-zero size, ZIP CRC/expected members/nested files, "
                "Python AST syntax & banned imports, JSON/CSV/YAML NaN/Inf/parse errors, Excel "
                "formula errors (#REF!, #DIV/0!, #VALUE!, #NAME?, #N/A, #NUM!), IFC STEP markers, "
                "DXF entities, and structured numerical/DCR/unit constraints."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of task-container deliverable paths to audit.",
                    },
                    "constraints": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Optional constraints: [{name, op: '<='|'>='|'=='|'dcr'|'unit_eq', lhs, rhs, tol?}] or [{name, demand, capacity}].",
                    },
                    "expected_zip_members": {
                        "description": "Optional list (for single zip) or {zip_path: [members]} of required members inside zip archives.",
                    },
                    "banned_imports": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional Python module names disallowed in .py deliverables.",
                    },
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
