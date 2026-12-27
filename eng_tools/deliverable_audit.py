"""Zero-LLM-token deterministic deliverable QA/QC gate aligned to PLE scoring.

Checks s = 0.4*p + 0.6*G*O' hard feasibility gates (G=0 conditions):
missing/empty deliverables, corrupt zips, Python syntax/banned imports,
JSON/CSV/YAML NaN/Inf/parse errors, Excel formula errors (#DIV/0!, #REF!, etc.),
IFC STEP markers, and structured numerical/unit/DCR constraints.

ALWAYS reads fresh bytes from `session` (bypass_cache=True) so stale cached
versions can never mask an unfixed defect.
"""

from __future__ import annotations

import ast
import csv
import io
import json
import math
import pathlib
import posixpath
import re
from typing import Any
import zipfile

from .cad_docs import (
    EXCEL_ERRORS,
    fetch_task_file,
    inspect_ifc_bytes,
    inspect_oversized_via_exec,
    resolve_task_path,
    session_workdir,
)

_DEFAULT_SUSPICIOUS_IMPORTS = frozenset({"subprocess", "ctypes"})


def _scan_non_finite(obj: Any, prefix: str = "$", hits: list[str] | None = None, limit: int = 20) -> list[str]:
    if hits is None:
        hits = []
    if len(hits) >= limit:
        return hits
    if isinstance(obj, float) and not math.isfinite(obj):
        hits.append(f"{prefix}={obj}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _scan_non_finite(v, f"{prefix}.{k}", hits, limit)
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            _scan_non_finite(v, f"{prefix}[{idx}]", hits, limit)
    return hits


_XLSX_QUOTED_STR_RE = re.compile(r'"(?:[^"]|"")*"')
_XLSX_REF_RE = re.compile(
    r"(?:(?P<ext>\[[^\]]+\]))?"
    r"(?:(?:'(?P<qsheet>(?:[^']|'')+)'|(?P<usheet>[A-Za-z0-9_]+))!)?"
    r"\$?(?P<c1>[A-Za-z]{1,3})\$?(?P<r1>\d+)"
    r"(?::\$?(?P<c2>[A-Za-z]{1,3})\$?(?P<r2>\d+))?"
)
_XLSX_SUM_RANGE_RE = re.compile(
    r"(?i)\bSUM\s*\(\s*"
    r"(?:(?:'(?P<qsheet>(?:[^']|'')+)'|(?P<usheet>[A-Za-z0-9_]+))!)?"
    r"\$?(?P<c1>[A-Za-z]{1,3})\$?(?P<r1>\d+)\s*:\s*\$?(?P<c2>[A-Za-z]{1,3})\$?(?P<r2>\d+)\s*\)"
)


def _col_to_index(col: str) -> int:
    idx = 0
    for ch in col.upper():
        idx = idx * 26 + (ord(ch) - 64)
    return idx


def _parse_formula_refs(formula: str, default_sheet_low: str) -> list[tuple[str, int, int, int, int]]:
    """Extract (sheet_low, c1, r1, c2, r2) boxes from an Excel formula with zero false positives."""
    cleaned = _XLSX_QUOTED_STR_RE.sub("", formula)
    refs: list[tuple[str, int, int, int, int]] = []
    for m in _XLSX_REF_RE.finditer(cleaned):
        if m.group("ext"):
            continue
        start, end = m.span()
        # Reject identifiers like CO2, obj.A1, LOG10(, or A1B.
        if start > 0 and (cleaned[start - 1].isalnum() or cleaned[start - 1] in ("_", ".")):
            continue
        if end < len(cleaned) and (cleaned[end].isalnum() or cleaned[end] == "_"):
            continue
        tail = cleaned[end:]
        if tail.lstrip().startswith("("):
            continue
        c1 = _col_to_index(m.group("c1"))
        r1 = int(m.group("r1"))
        c2 = _col_to_index(m.group("c2")) if m.group("c2") else c1
        r2 = int(m.group("r2")) if m.group("r2") else r1
        if not (1 <= c1 <= 16384 and 1 <= c2 <= 16384 and 1 <= r1 <= 1048576 and 1 <= r2 <= 1048576):
            continue
        if c1 > c2:
            c1, c2 = c2, c1
        if r1 > r2:
            r1, r2 = r2, r1
        raw_sheet = m.group("qsheet").replace("''", "'") if m.group("qsheet") else m.group("usheet")
        s_low = raw_sheet.lower() if raw_sheet else default_sheet_low
        refs.append((s_low, c1, r1, c2, r2))
    return refs


def _audit_xlsx_bytes(data: bytes, path: str, info: dict[str, Any], hard: list[str], warn: list[str]) -> None:
    """Single-pass read-only XLSX audit: errors, missing cached values, cycles, off-by-one SUM."""
    import openpyxl

    wb_v = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    wb_f = openpyxl.load_workbook(io.BytesIO(data), data_only=False, read_only=True)
    try:
        errs: list[str] = []
        missing_cached = 0
        missing_samples: list[str] = []
        formula_cells: dict[tuple[str, int, int], tuple[str, str]] = {}
        formulas_by_sheet: dict[str, list[tuple[int, int]]] = {}
        plain_numeric: dict[tuple[str, int, int], float] = {}
        sheet_names_low = {s.lower(): s for s in wb_v.sheetnames}

        for sname in wb_v.sheetnames:
            s_low = sname.lower()
            ws_v = wb_v[sname]
            ws_f = wb_f[sname]
            for r_idx, (rv, rf) in enumerate(zip(ws_v.iter_rows(values_only=True), ws_f.iter_rows(values_only=True)), start=1):
                if r_idx > 5000:
                    break
                for c_idx, (cv, cf) in enumerate(zip(rv, rf), start=1):
                    if c_idx > 200:
                        break
                    is_formula = isinstance(cf, str) and cf.startswith("=")
                    if isinstance(cv, str) and cv.strip() in EXCEL_ERRORS:
                        col = openpyxl.utils.get_column_letter(c_idx)
                        errs.append(f"{sname}!{col}{r_idx}={cv.strip()}")
                    elif is_formula and cv is None:
                        missing_cached += 1
                        if len(missing_samples) < 10:
                            col = openpyxl.utils.get_column_letter(c_idx)
                            missing_samples.append(f"{sname}!{col}{r_idx} ({cf[:40]})")
                    if isinstance(cv, float) and not math.isfinite(cv):
                        col = openpyxl.utils.get_column_letter(c_idx)
                        errs.append(f"{sname}!{col}{r_idx}={cv}")

                    if is_formula:
                        if len(formula_cells) < 2000:
                            col = openpyxl.utils.get_column_letter(c_idx)
                            formula_cells[(s_low, c_idx, r_idx)] = (f"{sname}!{col}{r_idx}", cf)
                            formulas_by_sheet.setdefault(s_low, []).append((c_idx, r_idx))
                    elif isinstance(cv, (int, float)) and not isinstance(cv, bool) and math.isfinite(float(cv)):
                        plain_numeric[(s_low, c_idx, r_idx)] = float(cv)

        info["sheet_count"] = len(wb_v.sheetnames)
        info["missing_cached_formulas"] = missing_cached
        if errs:
            hard.append(f"{path}: Excel formula/numeric error(s): {errs[:15]}")
        if missing_cached:
            sample_txt = f" e.g. {', '.join(missing_samples)}" if missing_samples else ""
            warn.append(
                f"{path}: {missing_cached} formula cell(s) lack cached values (recalculate with LibreOffice if grader reads data_only=True).{sample_txt}"
            )

        # Build O(num_formulas) dependency graph for direct + multi-hop cycle detection.
        deps: dict[tuple[str, int, int], list[tuple[str, int, int]]] = {}
        direct_cycles: list[str] = []
        for node, (disp, formula) in formula_cells.items():
            s_low, cur_c, cur_r = node
            node_deps: list[tuple[str, int, int]] = []
            seen_dep: set[tuple[str, int, int]] = set()
            for t_sheet, c1, r1, c2, r2 in _parse_formula_refs(formula, s_low):
                if t_sheet == s_low and c1 <= cur_c <= c2 and r1 <= cur_r <= r2:
                    direct_cycles.append(f"{disp} ({formula[:50]})")
                    continue
                for fc, fr in formulas_by_sheet.get(t_sheet, ()):
                    if c1 <= fc <= c2 and r1 <= fr <= r2:
                        tnode = (t_sheet, fc, fr)
                        if tnode not in seen_dep:
                            seen_dep.add(tnode)
                            node_deps.append(tnode)
            deps[node] = node_deps

        # Iterative DFS to catch 2-hop / multi-hop circular references cleanly.
        state: dict[tuple[str, int, int], int] = {}
        cycle_hits: list[str] = list(direct_cycles)
        cycle_seen: set[str] = set()
        for start in formula_cells:
            if len(cycle_hits) >= 10:
                break
            if state.get(start, 0) != 0:
                continue
            stack: list[tuple[tuple[str, int, int], int]] = [(start, 0)]
            path_nodes: list[tuple[str, int, int]] = [start]
            state[start] = 1
            while stack:
                cur, idx = stack[-1]
                cur_deps = deps.get(cur, [])
                if idx < len(cur_deps):
                    stack[-1] = (cur, idx + 1)
                    nxt = cur_deps[idx]
                    st = state.get(nxt, 0)
                    if st == 1:
                        pos = path_nodes.index(nxt)
                        cyc = " -> ".join(formula_cells[n][0] for n in path_nodes[pos:] + [nxt])
                        if cyc not in cycle_seen:
                            cycle_seen.add(cyc)
                            cycle_hits.append(cyc)
                    elif st == 0 and len(stack) < 200:
                        state[nxt] = 1
                        path_nodes.append(nxt)
                        stack.append((nxt, 0))
                else:
                    state[cur] = 2
                    stack.pop()
                    path_nodes.pop()

        if cycle_hits:
            hard.append(f"{path}: Excel circular reference(s) detected: {cycle_hits[:10]}")

        # Vertical contiguous SUM(ColR1:ColR2) off-by-one adjacent plain-numeric row warning.
        sum_warns: list[str] = []
        for (s_low, cur_c, cur_r), (disp, formula) in formula_cells.items():
            if len(sum_warns) >= 10:
                break
            cleaned_f = _XLSX_QUOTED_STR_RE.sub("", formula)
            for m in _XLSX_SUM_RANGE_RE.finditer(cleaned_f):
                c1 = _col_to_index(m.group("c1"))
                c2 = _col_to_index(m.group("c2"))
                r1 = int(m.group("r1"))
                r2 = int(m.group("r2"))
                if c1 != c2 or r2 <= r1:
                    continue
                raw_sh = m.group("qsheet").replace("''", "'") if m.group("qsheet") else m.group("usheet")
                t_sheet = raw_sh.lower() if raw_sh else s_low
                if t_sheet not in sheet_names_low:
                    continue
                adj = (t_sheet, c1, r2 + 1)
                if adj == (s_low, cur_c, cur_r) or adj in formula_cells:
                    continue
                if (t_sheet, c1, r2) in plain_numeric and adj in plain_numeric:
                    col_l = openpyxl.utils.get_column_letter(c1)
                    sum_warns.append(f"{disp} sums {col_l}{r1}:{col_l}{r2} but adjacent {col_l}{r2 + 1}={plain_numeric[adj]} is numeric")
        if sum_warns:
            warn.append(f"{path}: possible SUM() off-by-one range omission(s): {sum_warns[:10]}")
    finally:
        wb_v.close()
        wb_f.close()


def _audit_bytes(
    data: bytes,
    path: str,
    *,
    expected_zip_members: list[str] | None = None,
    banned_imports: list[str] | None = None,
    _zip_depth: int = 0,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Audit raw bytes of a single deliverable (recursively inspecting zip members).

    Returns (summary_dict, hard_failures, warnings).
    """
    ext = posixpath.splitext(path.replace("\\", "/"))[1].lower()
    hard: list[str] = []
    warn: list[str] = []
    info: dict[str, Any] = {"path": path, "size_bytes": len(data), "ext": ext, "ok": True}

    if len(data) == 0:
        hard.append(f"{path}: deliverable file is empty (0 bytes).")
        info["ok"] = False
        return info, hard, warn

    try:
        if ext == ".zip":
            with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                infos = zf.infolist()
                names = [i.filename for i in infos]
                info["member_count"] = len(names)
                if not names:
                    hard.append(f"{path}: zip archive contains no files.")
                traversal = [n for n in names if n.startswith("/") or ".." in n.replace("\\", "/").split("/")]
                if traversal:
                    hard.append(f"{path}: zip contains unsafe path traversal members: {traversal[:5]}")
                total_uncomp = sum(i.file_size for i in infos)
                if total_uncomp <= 50_000_000:
                    bad = zf.testzip()
                    if bad is not None:
                        hard.append(f"{path}: zip CRC failure on member '{bad}'.")
                if expected_zip_members:
                    norm_names = {n.replace("\\", "/").lstrip("./") for n in names}
                    missing = [m for m in expected_zip_members if m.replace("\\", "/").lstrip("./") not in norm_names]
                    if missing:
                        hard.append(f"{path}: missing expected zip member(s): {missing}")

                # Recursively audit nested engineering deliverables inside zip packages.
                if _zip_depth < 2 and not traversal:
                    audited_nested = 0
                    skipped_nested = 0
                    nested_results: list[dict[str, Any]] = []
                    _auditable_exts = {".py", ".json", ".yaml", ".yml", ".csv", ".tsv", ".xlsx", ".xlsm", ".pdf", ".dxf", ".ifc", ".zip"}
                    for zinfo in infos:
                        mname = zinfo.filename.replace("\\", "/")
                        if zinfo.is_dir() or mname.startswith("__MACOSX/"):
                            continue
                        if zinfo.file_size > 5_000_000:
                            skipped_nested += 1
                            warn.append(f"{path}!{mname}: skipped nested audit (>5 MB: {zinfo.file_size} bytes).")
                            continue
                        mext = posixpath.splitext(mname)[1].lower()
                        if mext not in _auditable_exts and zinfo.file_size > 0:
                            continue
                        if audited_nested >= 20:
                            skipped_nested += 1
                            continue
                        audited_nested += 1
                        mdata = zf.read(zinfo.filename)
                        m_info, m_hard, m_warn = _audit_bytes(
                            mdata,
                            f"{path}!{mname}",
                            banned_imports=banned_imports,
                            _zip_depth=_zip_depth + 1,
                        )
                        nested_results.append(m_info)
                        hard.extend(m_hard)
                        warn.extend(m_warn)
                    info["nested_audited"] = audited_nested
                    if skipped_nested:
                        warn.append(f"{path}: {skipped_nested} nested member(s) skipped due to count/size cap.")
                    if nested_results:
                        info["nested_failed"] = sum(1 for r in nested_results if not r.get("ok", True))

        elif ext == ".py":
            text = data.decode("utf-8", errors="replace")
            try:
                tree = ast.parse(text, filename=path)
            except SyntaxError as exc:
                hard.append(f"{path}: Python syntax error at line {exc.lineno}: {exc.msg}")
                info["ok"] = False
                return info, hard, warn
            banned = set(banned_imports or [])
            found_imports: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        found_imports.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom) and node.module:
                    found_imports.add(node.module.split(".")[0])
            hits_banned = sorted(found_imports & banned)
            if hits_banned:
                hard.append(f"{path}: banned import(s) detected: {hits_banned}")
            hits_sus = sorted(found_imports & _DEFAULT_SUSPICIOUS_IMPORTS - banned)
            if hits_sus:
                warn.append(f"{path}: imports {hits_sus} — verify safe use.")

        elif ext == ".json":
            bad_tokens: list[str] = []

            def _catch_const(tok: str) -> float:
                bad_tokens.append(tok)
                return float("nan")

            obj = json.loads(data.decode("utf-8", errors="replace"), parse_constant=_catch_const)
            if bad_tokens:
                hard.append(f"{path}: non-standard JSON non-finite constant(s): {bad_tokens[:10]}")
            non_finite = _scan_non_finite(obj)
            if non_finite:
                hard.append(f"{path}: non-finite numeric value(s): {non_finite[:10]}")

        elif ext in (".yaml", ".yml"):
            import yaml

            obj = yaml.safe_load(data.decode("utf-8", errors="replace"))
            non_finite = _scan_non_finite(obj)
            if non_finite:
                hard.append(f"{path}: non-finite numeric value(s) in YAML: {non_finite[:10]}")

        elif ext in (".csv", ".tsv"):
            delim = "\t" if ext == ".tsv" else ","
            rows = list(csv.reader(io.StringIO(data.decode("utf-8", errors="replace")), delimiter=delim))
            if not rows:
                hard.append(f"{path}: empty CSV/TSV file.")
            else:
                expected_cols = len(rows[0])
                info["row_count"] = max(0, len(rows) - 1)
                bad_cells: list[str] = []
                ragged_rows: list[int] = []
                for r_idx, row in enumerate(rows[1:], start=2):
                    if len(row) != expected_cols and len(ragged_rows) < 5:
                        ragged_rows.append(r_idx)
                    for c_idx, cell in enumerate(row, start=1):
                        val = cell.strip()
                        if val.lower() in ("nan", "inf", "-inf", "infinity", "-infinity") or val in EXCEL_ERRORS:
                            if len(bad_cells) < 10:
                                bad_cells.append(f"R{r_idx}C{c_idx}={val}")
                if bad_cells:
                    hard.append(f"{path}: CSV contains NaN/Inf/error cell(s): {bad_cells}")
                if ragged_rows:
                    warn.append(f"{path}: inconsistent column count at row(s): {ragged_rows}")

        elif ext in (".xlsx", ".xlsm"):
            _audit_xlsx_bytes(data, path, info, hard, warn)

        elif ext == ".pdf":
            import pypdf

            reader = pypdf.PdfReader(io.BytesIO(data))
            pages = len(reader.pages)
            info["page_count"] = pages
            if pages == 0:
                hard.append(f"{path}: PDF has 0 pages.")
            else:
                sample_text = (reader.pages[0].extract_text() or "").strip()
                if not sample_text:
                    warn.append(f"{path}: page 1 has no extractable text (may be image-only/scanned).")

        elif ext == ".dxf":
            import tempfile
            import ezdxf

            tmp_fp: pathlib.Path | None = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as tf:
                    tf.write(data)
                    tmp_fp = pathlib.Path(tf.name)
                try:
                    doc = ezdxf.readfile(str(tmp_fp))
                except Exception as exc:
                    from ezdxf import recover

                    doc, auditor = recover.readfile(str(tmp_fp))
                    warn.append(f"{path}: DXF required recover ({exc}); {len(auditor.errors)} errors.")
                ent_count = len(list(doc.modelspace()))
                info["entity_count"] = ent_count
                if ent_count == 0:
                    hard.append(f"{path}: DXF modelspace contains 0 entities.")
            finally:
                if tmp_fp is not None:
                    tmp_fp.unlink(missing_ok=True)

        elif ext == ".ifc":
            ifc_info = inspect_ifc_bytes(data)
            info["file_schema"] = ifc_info.get("file_schema")
            info["entity_total"] = ifc_info.get("entity_total")
            if not ifc_info.get("has_step_header"):
                hard.append(f"{path}: IFC missing STEP header 'ISO-10303-21;'.")
            if not ifc_info.get("has_step_end"):
                hard.append(f"{path}: IFC missing STEP trailer 'END-ISO-10303-21;'.")
            if int(ifc_info.get("entity_total") or 0) == 0:
                hard.append(f"{path}: IFC contains 0 STEP entities.")

    except Exception as exc:
        hard.append(f"{path}: parse/validation failed ({type(exc).__name__}: {exc}).")

    if hard:
        info["ok"] = False
    return info, hard, warn


def _verify_constraint(c: dict[str, Any]) -> tuple[bool, str]:
    """Verify one structured numerical/unit/DCR constraint dictionary."""
    name = str(c.get("name") or c.get("id") or "constraint")
    op = str(c.get("op") or "").strip().lower()
    tol = float(c.get("tol", 1e-6))

    # Shorthand DCR check.
    if not op and "demand" in c and "capacity" in c:
        op = "dcr"

    if op == "dcr":
        demand = float(c["demand"] if "demand" in c else c["lhs"])
        capacity = float(c["capacity"] if "capacity" in c else c["rhs"])
        max_dcr = float(c.get("max_dcr", 1.0))
        if capacity <= 0 or not math.isfinite(demand) or not math.isfinite(capacity):
            return False, f"Constraint '{name}' FAILED: invalid demand={demand}, capacity={capacity}"
        ratio = abs(demand) / capacity
        ok = ratio <= max_dcr + tol
        return ok, f"Constraint '{name}' {'OK' if ok else 'FAILED'}: DCR={ratio:.4g} <= {max_dcr:.4g}"

    if op == "unit_eq":
        from .units_dim import parse_quantity

        q_lhs = parse_quantity(str(c["lhs"]))
        q_rhs = parse_quantity(str(c["rhs"]))
        if q_lhs.dimensionality != q_rhs.dimensionality:
            return False, f"Constraint '{name}' FAILED: unit mismatch {q_lhs.dimensionality} vs {q_rhs.dimensionality}"
        rhs_conv = float(q_rhs.to(q_lhs.units).magnitude)
        lhs_val = float(q_lhs.magnitude)
        tol_rel = float(c.get("tol_rel", 0.01))
        rel = abs(lhs_val - rhs_conv) / max(abs(rhs_conv), 1e-12)
        ok = rel <= tol_rel
        return ok, f"Constraint '{name}' {'OK' if ok else 'FAILED'}: {lhs_val:.4g} vs {rhs_conv:.4g} {q_lhs.units} (rel_diff={rel:.4g})"

    if op in ("approx", "eq", "=="):
        a = float(c["a"] if "a" in c else c["lhs"])
        b = float(c["b"] if "b" in c else c["rhs"])
        ok = math.isfinite(a) and math.isfinite(b) and abs(a - b) <= tol
        return ok, f"Constraint '{name}' {'OK' if ok else 'FAILED'}: |{a:.4g} - {b:.4g}|={abs(a - b):.4g} <= {tol:.4g}"

    if op in ("<=", "le"):
        lhs = float(c["lhs"])
        rhs = float(c["rhs"])
        ok = math.isfinite(lhs) and math.isfinite(rhs) and lhs <= rhs + tol
        return ok, f"Constraint '{name}' {'OK' if ok else 'FAILED'}: {lhs:.4g} <= {rhs:.4g}"

    if op in ("<", "lt"):
        lhs = float(c["lhs"])
        rhs = float(c["rhs"])
        ok = math.isfinite(lhs) and math.isfinite(rhs) and lhs < rhs
        return ok, f"Constraint '{name}' {'OK' if ok else 'FAILED'}: {lhs:.4g} < {rhs:.4g}"

    if op in (">=", "ge"):
        lhs = float(c["lhs"])
        rhs = float(c["rhs"])
        ok = math.isfinite(lhs) and math.isfinite(rhs) and lhs + tol >= rhs
        return ok, f"Constraint '{name}' {'OK' if ok else 'FAILED'}: {lhs:.4g} >= {rhs:.4g}"

    if op in (">", "gt"):
        lhs = float(c["lhs"])
        rhs = float(c["rhs"])
        ok = math.isfinite(lhs) and math.isfinite(rhs) and lhs > rhs
        return ok, f"Constraint '{name}' {'OK' if ok else 'FAILED'}: {lhs:.4g} > {rhs:.4g}"

    return False, f"Constraint '{name}' FAILED: unsupported operator {op!r}"


async def run_preflight_audit(
    session: Any,
    paths: list[str],
    constraints: list[dict[str, Any]] | None = None,
    *,
    cache_dir: pathlib.Path | None = None,
    expected_zip_members: dict[str, list[str]] | None = None,
    banned_imports: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministic zero-token QA/QC preflight audit over deliverable paths.

    Always reads fresh bytes from `session` (`bypass_cache=True`).
    Returns the exact interface contract:
      {"passed": bool, "hard_failures": list[str], "warnings": list[str], "checked_files": list[dict]}
    """
    hard_failures: list[str] = []
    warnings: list[str] = []
    checked_files: list[dict[str, Any]] = []
    zip_expect = expected_zip_members or {}

    for raw_path in paths or []:
        path = str(raw_path).strip()
        if not path:
            continue
        # Always bypass cache so audit never inspects stale files.
        fetched = await fetch_task_file(path, session, cache_dir, bypass_cache=True)
        if not fetched.get("ok"):
            if fetched.get("oversized") and session is not None:
                fb = await inspect_oversized_via_exec(path, session)
                if fb.get("ok"):
                    f_info: dict[str, Any] = {
                        "path": fb["path"],
                        "size_bytes": fb.get("size"),
                        "oversized_fallback": True,
                        "ok": True,
                    }
                    if fb.get("size", 0) == 0:
                        hard_failures.append(f"{fb['path']}: file is empty (0 bytes).")
                        f_info["ok"] = False
                    if fb.get("ext") == ".ifc":
                        if not fb.get("has_step_header"):
                            hard_failures.append(f"{fb['path']}: oversized IFC missing STEP header.")
                            f_info["ok"] = False
                        if not fb.get("has_step_end"):
                            hard_failures.append(f"{fb['path']}: oversized IFC missing STEP trailer.")
                            f_info["ok"] = False
                    warnings.append(f"{fb['path']}: >10 MB; audited via read-only exec metadata fallback.")
                    checked_files.append(f_info)
                    continue
                hard_failures.append(f"{path}: oversized file could not be inspected ({fb.get('error')}).")
                checked_files.append({"path": path, "ok": False, "error": fb.get("error")})
                continue
            err = str(fetched.get("error") or "missing or unreadable")
            hard_failures.append(f"{path}: {err}")
            checked_files.append({"path": path, "ok": False, "error": err})
            continue

        norm_p = fetched["path"]
        exp_members = zip_expect.get(path) or zip_expect.get(norm_p)
        info, f_hard, f_warn = _audit_bytes(
            fetched["data"],
            norm_p,
            expected_zip_members=exp_members,
            banned_imports=banned_imports,
        )
        hard_failures.extend(f_hard)
        warnings.extend(f_warn)
        checked_files.append(info)

    for c in constraints or []:
        if not isinstance(c, dict):
            continue
        try:
            ok, msg = _verify_constraint(c)
            if not ok:
                hard_failures.append(msg)
        except Exception as exc:
            name = c.get("name", "constraint")
            hard_failures.append(f"Constraint '{name}' FAILED: {type(exc).__name__}: {exc}")

    return {
        "passed": len(hard_failures) == 0,
        "hard_failures": hard_failures,
        "warnings": warnings,
        "checked_files": checked_files,
    }


async def run_audit_deliverables(args: dict[str, Any], session: Any, cache_dir: pathlib.Path | None) -> dict[str, Any]:
    """Execute an `audit_deliverables` tool call."""
    paths = args.get("paths") or ([] if not args.get("path") else [args["path"]])
    if isinstance(paths, str):
        paths = [paths]
    constraints = args.get("constraints")
    if constraints is not None and not isinstance(constraints, list):
        return {"ok": False, "error": "constraints must be a list of constraint dicts."}
    expected_zip_members = args.get("expected_zip_members")
    if expected_zip_members is not None and isinstance(expected_zip_members, list) and len(paths) == 1:
        norm = resolve_task_path(str(paths[0]), workdir=session_workdir(session)) if session is not None else str(paths[0])
        expected_zip_members = {norm: expected_zip_members}
    res = await run_preflight_audit(
        session=session,
        paths=[str(p) for p in paths],
        constraints=constraints,
        cache_dir=cache_dir,
        expected_zip_members=expected_zip_members if isinstance(expected_zip_members, dict) else None,
        banned_imports=args.get("banned_imports"),
    )
    res["ok"] = True
    return res
