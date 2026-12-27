"""Safe, sandboxed symbolic and numerical engineering solvers.

Uses SymPy's parser with an explicit allow-list (never Python eval/exec), NumPy,
and SciPy optimization/linear algebra routines with explicit feasibility checks.
"""

from __future__ import annotations

import math
import re
from typing import Any

_SAFE_FUNC_NAMES: tuple[str, ...] = (
    "sin", "cos", "tan", "asin", "acos", "atan", "atan2",
    "sinh", "cosh", "tanh", "exp", "log", "ln", "sqrt",
    "abs", "Abs", "Min", "Max", "pi", "e", "E",
)
_SYMPY_CACHE: dict[str, Any] = {}


def _get_sympy() -> tuple[Any, Any, dict[str, Any], dict[str, Any], tuple[Any, ...]]:
    """Lazily import SymPy and parser objects on first symbolic/solver call."""
    if "sp" not in _SYMPY_CACHE:
        import sympy as sp
        from sympy.parsing.sympy_parser import (
            convert_xor,
            implicit_multiplication_application,
            parse_expr,
            standard_transformations,
        )

        _SYMPY_CACHE["sp"] = sp
        _SYMPY_CACHE["parse_expr"] = parse_expr
        _SYMPY_CACHE["safe_funcs"] = {
            "sin": sp.sin,
            "cos": sp.cos,
            "tan": sp.tan,
            "asin": sp.asin,
            "acos": sp.acos,
            "atan": sp.atan,
            "atan2": sp.atan2,
            "sinh": sp.sinh,
            "cosh": sp.cosh,
            "tanh": sp.tanh,
            "exp": sp.exp,
            "log": sp.log,
            "ln": sp.log,
            "sqrt": sp.sqrt,
            "abs": sp.Abs,
            "Abs": sp.Abs,
            "Min": sp.Min,
            "Max": sp.Max,
            "pi": sp.pi,
            "e": sp.E,
            "E": sp.E,
        }
        _SYMPY_CACHE["safe_globals"] = {
            "__builtins__": {},
            "Integer": sp.Integer,
            "Float": sp.Float,
            "Rational": sp.Rational,
            "Symbol": sp.Symbol,
            "Add": sp.Add,
            "Mul": sp.Mul,
            "Pow": sp.Pow,
            "I": sp.I,
        }
        _SYMPY_CACHE["transforms"] = standard_transformations + (
            convert_xor,
            implicit_multiplication_application,
        )
    return (
        _SYMPY_CACHE["sp"],
        _SYMPY_CACHE["parse_expr"],
        _SYMPY_CACHE["safe_funcs"],
        _SYMPY_CACHE["safe_globals"],
        _SYMPY_CACHE["transforms"],
    )


def _get_np() -> Any:
    import numpy as np

    return np


def _get_optimize() -> Any:
    from scipy import optimize

    return optimize


_FORBIDDEN_RE = re.compile(
    r"(__|\bimport\b|\bexec\b|\beval\b|\bopen\b|\bos\b|\bsys\b|\blambda\b|\bclass\b|\bdef\b|\.\s*[A-Za-z_])"
)
_SCI_NOTATION_RE = re.compile(r"\d+\.[eE][+-]?\d+")


def _safe_parse(expr_str: str, symbols: dict[str, Any]) -> Any:
    text = str(expr_str).strip()
    if not text:
        raise ValueError("Empty expression.")
    # Mask valid scientific notation like `1.e-5` before checking attribute-dot access.
    scrubbed = _SCI_NOTATION_RE.sub("1", text)
    if _FORBIDDEN_RE.search(scrubbed):
        raise ValueError(f"Unsafe token rejected in expression: {text!r}")
    if any(ch in text for ch in (";", "{", "}", "[", "]", "`", "\\", "@", "$")):
        raise ValueError(f"Disallowed character in expression: {text!r}")
    sp, parse_expr, safe_funcs, safe_globals, transforms = _get_sympy()
    local_dict = dict(safe_funcs)
    local_dict.update(symbols)
    expr = parse_expr(text, local_dict=local_dict, global_dict=safe_globals, transformations=transforms, evaluate=True)
    if not isinstance(expr, sp.Basic):
        raise ValueError(f"Expression did not parse to a SymPy object: {text!r}")
    return expr


def _parse_equation(eq_str: str, symbols: dict[str, Any]) -> Any:
    """Return lhs - rhs expression representing eq == 0."""
    text = str(eq_str).strip()
    if "==" in text:
        parts = text.split("==", 1)
    elif "=" in text and not any(op in text for op in ("<=", ">=", "!=")):
        parts = text.split("=", 1)
    else:
        return _safe_parse(text, symbols)
    return _safe_parse(parts[0], symbols) - _safe_parse(parts[1], symbols)


def _parse_constraint_le_zero(text: str, symbols: dict[str, Any]) -> tuple[Any, str]:
    """Parse an inequality constraint into g(x) such that feasible means g(x) <= 0."""
    s = str(text).strip()
    if "<=" in s:
        lhs, rhs = s.split("<=", 1)
        return _safe_parse(lhs, symbols) - _safe_parse(rhs, symbols), "le"
    if ">=" in s:
        lhs, rhs = s.split(">=", 1)
        return _safe_parse(rhs, symbols) - _safe_parse(lhs, symbols), "le"
    if "==" in s:
        lhs, rhs = s.split("==", 1)
        return _safe_parse(lhs, symbols) - _safe_parse(rhs, symbols), "eq"
    if "=" in s:
        lhs, rhs = s.split("=", 1)
        return _safe_parse(lhs, symbols) - _safe_parse(rhs, symbols), "eq"
    return _safe_parse(s, symbols), "le"


def _make_symbols(var_names: list[str]) -> tuple[list[Any], dict[str, Any]]:
    sp = _get_sympy()[0]
    syms: list[Any] = []
    mapping: dict[str, Any] = {}
    for name in var_names:
        clean = str(name).strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", clean):
            raise ValueError(f"Invalid variable name: {name!r}")
        s = sp.Symbol(clean, real=True)
        syms.append(s)
        mapping[clean] = s
    return syms, mapping


def _to_float_clean(val: Any) -> float | str:
    try:
        f = float(val)
        return float(f"{f:.10g}") if math.isfinite(f) else str(f)
    except Exception:
        return str(val)


def _solve_algebraic(args: dict[str, Any]) -> dict[str, Any]:
    eqs_raw = args.get("equations") or args.get("eqs") or []
    vars_raw = args.get("variables") or args.get("vars") or []
    if isinstance(eqs_raw, str):
        eqs_raw = [eqs_raw]
    if isinstance(vars_raw, str):
        vars_raw = [vars_raw]
    if not eqs_raw or not vars_raw:
        return {"ok": False, "error": "algebraic mode requires equations and variables."}
    syms, sym_map = _make_symbols(list(vars_raw))
    exprs = [_parse_equation(str(e), sym_map) for e in eqs_raw]
    sp = _get_sympy()[0]
    np = _get_np()
    optimize = _get_optimize()

    initial_guess = args.get("initial_guess")
    if initial_guess is not None:
        if isinstance(initial_guess, dict):
            x0 = [float(initial_guess[v]) for v in vars_raw]
        else:
            x0 = [float(v) for v in initial_guess]
        if len(x0) != len(syms):
            return {"ok": False, "error": "initial_guess length must match variables."}
        try:
            sol_num = sp.nsolve(exprs, syms, x0, tol=float(args.get("tol", 1e-12)))
            vals = [float(sol_num[i]) for i in range(len(syms))]
            residuals = [float(e.subs(dict(zip(syms, vals))).evalf()) for e in exprs]
            return {
                "ok": True,
                "mode": "algebraic",
                "method": "sympy.nsolve",
                "solution": {str(s): _to_float_clean(v) for s, v in zip(syms, vals)},
                "max_residual": _to_float_clean(max((abs(r) for r in residuals), default=0.0)),
                "converged": max((abs(r) for r in residuals), default=0.0) <= 1e-6,
            }
        except Exception:
            func = sp.lambdify(syms, exprs, "numpy")

            def _wrapped(x: np.ndarray) -> np.ndarray:
                out = func(*[float(v) for v in x])
                return np.asarray(out, dtype=float).ravel()

            root = optimize.root(_wrapped, np.asarray(x0, dtype=float), method="hybr")
            residuals = _wrapped(root.x)
            return {
                "ok": True,
                "mode": "algebraic",
                "method": "scipy.optimize.root",
                "solution": {str(s): _to_float_clean(v) for s, v in zip(syms, root.x)},
                "max_residual": _to_float_clean(float(np.max(np.abs(residuals))) if len(residuals) else 0.0),
                "converged": bool(root.success),
                "message": str(root.message),
            }

    sols = sp.solve(exprs, syms, dict=True)
    formatted: list[dict[str, Any]] = []
    for sol in sols[:10]:
        entry: dict[str, Any] = {}
        for k, v in sol.items():
            try:
                num = complex(v.evalf())
                if abs(num.imag) < 1e-10:
                    entry[str(k)] = _to_float_clean(num.real)
                else:
                    entry[str(k)] = str(v)
            except Exception:
                entry[str(k)] = str(v)
        formatted.append(entry)
    return {
        "ok": True,
        "mode": "algebraic",
        "method": "sympy.solve",
        "solutions": formatted,
        "solution_count": len(sols),
    }


def _solve_linear(args: dict[str, Any]) -> dict[str, Any]:
    np = _get_np()
    a_raw = args.get("A")
    b_raw = args.get("b")
    if a_raw is None or b_raw is None:
        return {"ok": False, "error": "linear mode requires matrix A and vector b."}
    A = np.asarray(a_raw, dtype=float)
    b = np.asarray(b_raw, dtype=float)
    if A.ndim != 2:
        return {"ok": False, "error": "A must be a 2D matrix."}
    if b.ndim == 1 and b.shape[0] != A.shape[0]:
        return {"ok": False, "error": f"Shape mismatch: A is {A.shape}, b is {b.shape}."}
    if not (np.all(np.isfinite(A)) and np.all(np.isfinite(b))):
        return {"ok": False, "error": "A and b must contain finite values."}

    rank = int(np.linalg.matrix_rank(A))
    cond = float(np.linalg.cond(A)) if min(A.shape) > 0 else float("inf")
    warnings: list[str] = []
    if cond > 1e10:
        warnings.append(f"Ill-conditioned matrix (cond={cond:.3e}).")

    if A.shape[0] == A.shape[1] and rank == A.shape[0]:
        x = np.linalg.solve(A, b)
        method = "numpy.linalg.solve"
    else:
        x, _, _, _ = np.linalg.lstsq(A, b, rcond=None)
        method = "numpy.linalg.lstsq"
        if rank < min(A.shape):
            warnings.append(f"Rank-deficient matrix (rank={rank} < {min(A.shape)}).")

    residual = A @ x - b
    max_res = float(np.max(np.abs(residual))) if residual.size else 0.0
    var_names = args.get("variables")
    if var_names and len(var_names) == x.shape[0] and x.ndim == 1:
        sol_out: Any = {str(k): _to_float_clean(v) for k, v in zip(var_names, x)}
    else:
        sol_out = [_to_float_clean(v) for v in x.ravel()] if x.ndim == 1 else x.tolist()

    return {
        "ok": True,
        "mode": "linear",
        "method": method,
        "shape": list(A.shape),
        "rank": rank,
        "condition_number": _to_float_clean(cond),
        "solution": sol_out,
        "max_residual": _to_float_clean(max_res),
        "warnings": warnings,
    }


def _solve_optimize(args: dict[str, Any]) -> dict[str, Any]:
    np = _get_np()
    optimize = _get_optimize()
    sense = str(args.get("sense") or "min").strip().lower()
    sign = -1.0 if sense.startswith("max") else 1.0
    tol = float(args.get("constraint_tol", 1e-6))

    # Numeric LP path (fast & globally optimal via HiGHS).
    if args.get("c") is not None:
        c = np.asarray(args["c"], dtype=float) * sign
        A_ub = np.asarray(args["A_ub"], dtype=float) if args.get("A_ub") is not None else None
        b_ub = np.asarray(args["b_ub"], dtype=float) if args.get("b_ub") is not None else None
        A_eq = np.asarray(args["A_eq"], dtype=float) if args.get("A_eq") is not None else None
        b_eq = np.asarray(args["b_eq"], dtype=float) if args.get("b_eq") is not None else None
        raw_bounds = args.get("bounds")
        bounds = [(None if lo is None else float(lo), None if hi is None else float(hi)) for lo, hi in raw_bounds] if raw_bounds is not None else (0.0, None)
        res = optimize.linprog(c=c, A_ub=A_ub, b_ub=b_ub, A_eq=A_eq, b_eq=b_eq, bounds=bounds, method="highs")
        violated: list[str] = []
        min_slack = float("inf")
        if res.x is not None:
            if A_ub is not None and b_ub is not None:
                slacks = b_ub - A_ub @ res.x
                for idx, s in enumerate(slacks):
                    min_slack = min(min_slack, float(s))
                    if float(s) < -tol:
                        violated.append(f"ineq[{idx}] slack={float(s):.4g}")
            if A_eq is not None and b_eq is not None:
                errs = A_eq @ res.x - b_eq
                for idx, e in enumerate(errs):
                    if abs(float(e)) > tol:
                        violated.append(f"eq[{idx}] residual={float(e):.4g}")
        var_names = args.get("variables")
        sol_dict = (
            {str(k): _to_float_clean(v) for k, v in zip(var_names, res.x)}
            if (res.x is not None and var_names and len(var_names) == len(res.x))
            else ([_to_float_clean(v) for v in res.x] if res.x is not None else None)
        )
        return {
            "ok": True,
            "mode": "optimize",
            "method": "scipy.optimize.linprog(highs)",
            "success": bool(res.success),
            "feasible": bool(res.success and not violated),
            "objective_value": _to_float_clean(sign * float(res.fun)) if res.fun is not None else None,
            "solution": sol_dict,
            "min_slack": _to_float_clean(min_slack) if math.isfinite(min_slack) else None,
            "violated_constraints": violated,
            "message": str(res.message),
        }

    # Symbolic/nonlinear constrained optimization via SLSQP.
    sp = _get_sympy()[0]
    obj_raw = args.get("objective")
    vars_raw = args.get("variables") or []
    if not obj_raw or not vars_raw:
        return {"ok": False, "error": "optimize mode requires objective & variables (or numeric LP vector c)."}
    syms, sym_map = _make_symbols(list(vars_raw))
    obj_expr = _safe_parse(str(obj_raw), sym_map) * sign
    obj_fn = sp.lambdify(syms, obj_expr, "numpy")

    ineq_list: list[tuple[str, Any]] = []
    eq_list: list[tuple[str, Any]] = []
    for raw_c in args.get("constraints") or []:
        g_expr, kind = _parse_constraint_le_zero(str(raw_c), sym_map)
        fn = sp.lambdify(syms, g_expr, "numpy")
        if kind == "eq":
            eq_list.append((str(raw_c), fn))
        else:
            ineq_list.append((str(raw_c), fn))
    for raw_c in args.get("ineq_constraints") or []:
        g_expr, _ = _parse_constraint_le_zero(str(raw_c), sym_map)
        ineq_list.append((str(raw_c), sp.lambdify(syms, g_expr, "numpy")))
    for raw_c in args.get("eq_constraints") or []:
        g_expr, _ = _parse_constraint_le_zero(str(raw_c), sym_map)
        eq_list.append((str(raw_c), sp.lambdify(syms, g_expr, "numpy")))

    scipy_cons: list[dict[str, Any]] = []
    for _, fn in ineq_list:
        scipy_cons.append({"type": "ineq", "fun": lambda x, f=fn: -float(f(*x))})
    for _, fn in eq_list:
        scipy_cons.append({"type": "eq", "fun": lambda x, f=fn: float(f(*x))})

    raw_bounds = args.get("bounds")
    if isinstance(raw_bounds, dict):
        bounds = [
            (
                None if (b := raw_bounds.get(v, (None, None)))[0] is None else float(b[0]),
                None if b[1] is None else float(b[1]),
            )
            for v in vars_raw
        ]
    elif isinstance(raw_bounds, list) and len(raw_bounds) == len(vars_raw):
        bounds = [(None if lo is None else float(lo), None if hi is None else float(hi)) for lo, hi in raw_bounds]
    else:
        bounds = [(None, None)] * len(vars_raw)

    ig = args.get("initial_guess")
    if isinstance(ig, dict):
        x0 = np.asarray([float(ig[v]) for v in vars_raw], dtype=float)
    elif isinstance(ig, list) and len(ig) == len(vars_raw):
        x0 = np.asarray([float(v) for v in ig], dtype=float)
    else:
        x0 = np.asarray([
            0.5 * (lo + hi) if (lo is not None and hi is not None) else (lo if lo is not None else (hi if hi is not None else 1.0))
            for lo, hi in bounds
        ], dtype=float)

    res = optimize.minimize(lambda x: float(obj_fn(*x)), x0, method="SLSQP", bounds=bounds, constraints=scipy_cons, options={"maxiter": 500, "ftol": 1e-10})
    violated = []
    slacks_report: list[dict[str, Any]] = []
    min_slack = float("inf")
    for label, fn in ineq_list:
        g_val = float(fn(*res.x))
        slack = -g_val
        min_slack = min(min_slack, slack)
        passed = math.isfinite(g_val) and g_val <= tol
        slacks_report.append({"constraint": label, "type": "ineq", "slack": _to_float_clean(slack), "passed": passed})
        if not passed:
            violated.append(f"{label} (g={g_val:.4g} > 0)")
    for label, fn in eq_list:
        h_val = float(fn(*res.x))
        passed = math.isfinite(h_val) and abs(h_val) <= tol
        slacks_report.append({"constraint": label, "type": "eq", "residual": _to_float_clean(h_val), "passed": passed})
        if not passed:
            violated.append(f"{label} (residual={h_val:.4g})")
    for name, val, (lo, hi) in zip(vars_raw, res.x, bounds):
        if lo is not None and float(val) < lo - tol:
            violated.append(f"{name}={float(val):.4g} < lb={lo}")
        if hi is not None and float(val) > hi + tol:
            violated.append(f"{name}={float(val):.4g} > ub={hi}")

    return {
        "ok": True,
        "mode": "optimize",
        "method": "scipy.optimize.minimize(SLSQP)",
        "success": bool(res.success),
        "feasible": bool(not violated and math.isfinite(float(res.fun))),
        "objective_value": _to_float_clean(sign * float(res.fun)),
        "solution": {str(v): _to_float_clean(x) for v, x in zip(vars_raw, res.x)},
        "min_slack": _to_float_clean(min_slack) if math.isfinite(min_slack) else None,
        "constraints": slacks_report,
        "violated_constraints": violated,
        "message": str(res.message),
    }


def _solve_balance(args: dict[str, Any]) -> dict[str, Any]:
    checks_in = args.get("checks")
    if checks_in is None:
        terms = args.get("terms")
        if terms is None:
            return {"ok": False, "error": "balance mode requires checks list or terms dict/list."}
        checks_in = [{"name": args.get("name", "balance"), "terms": terms, "target": args.get("target", 0.0), "tol": args.get("tol", 1e-6)}]

    results: list[dict[str, Any]] = []
    all_balanced = True
    for item in checks_in:
        name = str(item.get("name", "balance"))
        terms = item.get("terms", [])
        target = float(item.get("target", 0.0))
        tol = float(item.get("tol", 1e-6))
        if isinstance(terms, dict):
            vals = [float(v) for v in terms.values()]
        else:
            vals = [float(v) for v in terms]
        total = sum(vals)
        residual = total - target
        scale = max(sum(abs(v) for v in vals), abs(target), 1e-12)
        pct_imbalance = 100.0 * abs(residual) / scale
        balanced = math.isfinite(residual) and abs(residual) <= tol
        all_balanced = all_balanced and balanced
        results.append({
            "name": name,
            "sum": _to_float_clean(total),
            "target": _to_float_clean(target),
            "residual": _to_float_clean(residual),
            "pct_imbalance": _to_float_clean(pct_imbalance),
            "tol": _to_float_clean(tol),
            "balanced": balanced,
        })
    return {"ok": True, "mode": "balance", "all_balanced": all_balanced, "checks": results}


def _solve_dcr(args: dict[str, Any]) -> dict[str, Any]:
    checks_in = args.get("checks") or []
    if not isinstance(checks_in, list) or not checks_in:
        return {"ok": False, "error": "dcr mode requires a non-empty checks list of {name, demand, capacity}."}
    results: list[dict[str, Any]] = []
    all_passed = True
    max_dcr = -1.0
    governing = None
    for item in checks_in:
        name = str(item.get("name", "check"))
        demand = float(item["demand"])
        capacity = float(item["capacity"])
        max_allow = float(item.get("max_dcr", 1.0))
        min_sf = float(item["min_sf"]) if item.get("min_sf") is not None else None
        if capacity <= 0 or not math.isfinite(demand) or not math.isfinite(capacity):
            dcr = float("inf")
            sf = 0.0
            passed = False
        else:
            dcr = abs(demand) / capacity
            sf = capacity / abs(demand) if abs(demand) > 0 else float("inf")
            passed = dcr <= max_allow + 1e-12
            if min_sf is not None:
                passed = passed and (sf >= min_sf - 1e-12)
        all_passed = all_passed and passed
        if dcr > max_dcr:
            max_dcr = dcr
            governing = name
        results.append({
            "name": name,
            "demand": _to_float_clean(demand),
            "capacity": _to_float_clean(capacity),
            "dcr": _to_float_clean(dcr),
            "utilization_pct": _to_float_clean(100.0 * dcr) if math.isfinite(dcr) else "inf",
            "safety_factor": _to_float_clean(sf) if math.isfinite(sf) else "inf",
            "margin": _to_float_clean(capacity - abs(demand)),
            "passed": passed,
        })
    return {
        "ok": True,
        "mode": "dcr",
        "all_passed": all_passed,
        "max_dcr": _to_float_clean(max_dcr),
        "governing": governing,
        "checks": results,
    }


def _solve_eval_batch(args: dict[str, Any]) -> dict[str, Any]:
    expressions = args.get("expressions") or {}
    variables = args.get("variables") or {}
    if not isinstance(expressions, dict) or not expressions:
        return {"ok": False, "error": "eval_batch requires expressions dict."}
    var_names = list(variables.keys())
    _, sym_map = _make_symbols(var_names)
    subs = {sym_map[k]: float(v) for k, v in variables.items()}
    results: dict[str, Any] = {}
    for label, expr_str in expressions.items():
        expr = _safe_parse(str(expr_str), sym_map)
        val = expr.subs(subs).evalf()
        results[str(label)] = _to_float_clean(val)
    return {"ok": True, "mode": "eval_batch", "results": results}


def _interp_1d(xs: list[float], ys: list[float], x_val: float, scale: str) -> tuple[float, bool]:
    """Interpolate/extrapolate a single 1D point with optional log scaling."""
    if len(xs) < 2 or len(xs) != len(ys):
        raise ValueError("1D interpolation requires x_grid and y_grid of equal length >= 2.")
    pairs = sorted(zip(xs, ys), key=lambda p: p[0])
    tx: list[float] = []
    ty: list[float] = []
    use_logx = scale in ("logx", "loglog")
    use_logy = scale in ("logy", "loglog")
    for px, py in pairs:
        if use_logx and px <= 0:
            raise ValueError(f"Non-positive x={px} invalid for scale={scale!r}.")
        if use_logy and py <= 0:
            raise ValueError(f"Non-positive y={py} invalid for scale={scale!r}.")
        tx.append(math.log(px) if use_logx else px)
        ty.append(math.log(py) if use_logy else py)
    for i in range(len(tx) - 1):
        if tx[i + 1] <= tx[i]:
            raise ValueError("x_grid contains duplicate values.")
    if use_logx and x_val <= 0:
        raise ValueError(f"Non-positive query x={x_val} invalid for scale={scale!r}.")
    qx = math.log(x_val) if use_logx else x_val
    extrapolated = qx < tx[0] or qx > tx[-1]
    if qx <= tx[0]:
        i0, i1 = 0, 1
    elif qx >= tx[-1]:
        i0, i1 = len(tx) - 2, len(tx) - 1
    else:
        i0 = 0
        for i in range(len(tx) - 1):
            if tx[i] <= qx <= tx[i + 1]:
                i0 = i
                break
        i1 = i0 + 1
    t = (qx - tx[i0]) / (tx[i1] - tx[i0])
    qy = ty[i0] + t * (ty[i1] - ty[i0])
    out = math.exp(qy) if use_logy else qy
    return out, extrapolated


def _solve_interpolate(args: dict[str, Any]) -> dict[str, Any]:
    """1D linear/log or 2D bilinear engineering code-table interpolation."""
    x_grid_raw = args.get("x_grid") if args.get("x_grid") is not None else args.get("xs")
    y_grid_raw = args.get("y_grid") if args.get("y_grid") is not None else args.get("ys")
    z_grid_raw = args.get("z_grid") if args.get("z_grid") is not None else args.get("zs")
    if x_grid_raw is None or y_grid_raw is None:
        return {"ok": False, "error": "interpolate requires x_grid and y_grid (plus z_grid for 2D bilinear)."}
    xs = [float(v) for v in x_grid_raw]
    ys = [float(v) for v in y_grid_raw]

    # 2D bilinear interpolation path.
    if z_grid_raw is not None:
        if args.get("x") is None or args.get("y") is None:
            return {"ok": False, "error": "2D bilinear interpolate requires x and y query values."}
        layout = str(args.get("layout") or "xy").strip().lower()
        z_mat = [[float(c) for c in row] for row in z_grid_raw]
        if layout == "yx":
            if len(z_mat) != len(ys) or any(len(r) != len(xs) for r in z_mat):
                return {"ok": False, "error": f"Shape mismatch for layout='yx': expected ({len(ys)}, {len(xs)})."}
            # Transpose to z[ix][iy].
            z_xy = [[z_mat[iy][ix] for iy in range(len(ys))] for ix in range(len(xs))]
        else:
            if len(z_mat) != len(xs) or any(len(r) != len(ys) for r in z_mat):
                return {"ok": False, "error": f"Shape mismatch for layout='xy': expected ({len(xs)}, {len(ys)})."}
            z_xy = z_mat

        # Sort both axes ascending while reordering z accordingly.
        x_order = sorted(range(len(xs)), key=lambda i: xs[i])
        y_order = sorted(range(len(ys)), key=lambda j: ys[j])
        xs_s = [xs[i] for i in x_order]
        ys_s = [ys[j] for j in y_order]
        if len(xs_s) < 2 or len(ys_s) < 2:
            return {"ok": False, "error": "2D interpolation requires at least 2 points along each axis."}
        if any(xs_s[i + 1] <= xs_s[i] for i in range(len(xs_s) - 1)):
            return {"ok": False, "error": "x_grid contains duplicate values."}
        if any(ys_s[j + 1] <= ys_s[j] for j in range(len(ys_s) - 1)):
            return {"ok": False, "error": "y_grid contains duplicate values."}
        z_s = [[z_xy[i][j] for j in y_order] for i in x_order]

        qx = float(args["x"])
        qy = float(args["y"])
        extrap_x = qx < xs_s[0] or qx > xs_s[-1]
        extrap_y = qy < ys_s[0] or qy > ys_s[-1]

        if qx <= xs_s[0]:
            ix0, ix1 = 0, 1
        elif qx >= xs_s[-1]:
            ix0, ix1 = len(xs_s) - 2, len(xs_s) - 1
        else:
            ix0 = next(i for i in range(len(xs_s) - 1) if xs_s[i] <= qx <= xs_s[i + 1])
            ix1 = ix0 + 1

        if qy <= ys_s[0]:
            iy0, iy1 = 0, 1
        elif qy >= ys_s[-1]:
            iy0, iy1 = len(ys_s) - 2, len(ys_s) - 1
        else:
            iy0 = next(j for j in range(len(ys_s) - 1) if ys_s[j] <= qy <= ys_s[j + 1])
            iy1 = iy0 + 1

        tx = (qx - xs_s[ix0]) / (xs_s[ix1] - xs_s[ix0])
        ty = (qy - ys_s[iy0]) / (ys_s[iy1] - ys_s[iy0])
        z00, z10 = z_s[ix0][iy0], z_s[ix1][iy0]
        z01, z11 = z_s[ix0][iy1], z_s[ix1][iy1]
        z0 = z00 + tx * (z10 - z00)
        z1 = z01 + tx * (z11 - z01)
        val = z0 + ty * (z1 - z0)
        extrap = extrap_x or extrap_y
        warnings = []
        if extrap:
            warnings.append(
                f"Extrapolated outside grid bounds x=[{xs_s[0]}, {xs_s[-1]}], y=[{ys_s[0]}, {ys_s[-1]}]."
            )
        return {
            "ok": True,
            "mode": "interpolate",
            "dim": 2,
            "method": "bilinear",
            "x": _to_float_clean(qx),
            "y": _to_float_clean(qy),
            "value": _to_float_clean(val),
            "extrapolated": extrap,
            "cell": {
                "x0": _to_float_clean(xs_s[ix0]),
                "x1": _to_float_clean(xs_s[ix1]),
                "y0": _to_float_clean(ys_s[iy0]),
                "y1": _to_float_clean(ys_s[iy1]),
            },
            "warnings": warnings,
        }

    # 1D interpolation path.
    scale = str(args.get("scale") or "linear").strip().lower()
    if scale not in ("linear", "logx", "logy", "loglog"):
        return {"ok": False, "error": f"Unknown scale {scale!r}; use 'linear', 'logx', 'logy', or 'loglog'."}
    q_raw = args.get("x")
    if q_raw is None:
        return {"ok": False, "error": "1D interpolate requires x (number or list of numbers)."}
    if isinstance(q_raw, list):
        vals = []
        any_extrap = False
        for item in q_raw:
            v, ex = _interp_1d(xs, ys, float(item), scale)
            vals.append(_to_float_clean(v))
            any_extrap = any_extrap or ex
        return {
            "ok": True,
            "mode": "interpolate",
            "dim": 1,
            "scale": scale,
            "x": [_to_float_clean(float(i)) for i in q_raw],
            "values": vals,
            "extrapolated": any_extrap,
            "warnings": ["One or more x values extrapolated outside x_grid bounds."] if any_extrap else [],
        }
    val, extrap = _interp_1d(xs, ys, float(q_raw), scale)
    return {
        "ok": True,
        "mode": "interpolate",
        "dim": 1,
        "scale": scale,
        "x": _to_float_clean(float(q_raw)),
        "value": _to_float_clean(val),
        "extrapolated": extrap,
        "warnings": [f"Extrapolated outside x_grid bounds [{min(xs)}, {max(xs)}]."] if extrap else [],
    }


def _solve_lcc(args: dict[str, Any]) -> dict[str, Any]:
    """Multi-alternative Life-Cycle Cost (NPV, EAC, SIR, simple payback)."""
    alternatives = args.get("alternatives")
    if not isinstance(alternatives, list) or not alternatives:
        return {"ok": False, "error": "lcc requires a non-empty alternatives list."}
    r = float(args.get("discount_rate", 0.05))
    n = int(args.get("analysis_years", args.get("horizon_years", 20)))
    if n < 1:
        return {"ok": False, "error": "analysis_years must be >= 1."}
    if r <= -1.0:
        return {"ok": False, "error": "discount_rate must be > -1.0."}
    warnings: list[str] = []
    if r > 0.5:
        warnings.append(f"discount_rate={r} looks high; pass a decimal fraction (e.g. 0.05 for 5%).")
    def_e_esc = float(args.get("energy_escalation_rate", 0.0))
    def_om_esc = float(args.get("om_escalation_rate", 0.0))

    crf = (1.0 / n) if abs(r) < 1e-12 else (r * (1.0 + r) ** n) / ((1.0 + r) ** n - 1.0)
    results: list[dict[str, Any]] = []
    for idx, alt in enumerate(alternatives):
        name = str(alt.get("name") or f"alt_{idx + 1}")
        capex = float(alt.get("capex", alt.get("initial_cost", 0.0)))
        ann_energy = float(alt.get("annual_energy", alt.get("annual_energy_cost", 0.0)))
        ann_om = float(alt.get("annual_om", alt.get("annual_maintenance", 0.0)))
        ann_other = float(alt.get("annual_other_cost", 0.0))
        e_esc = float(alt.get("energy_escalation_rate", def_e_esc))
        om_esc = float(alt.get("om_escalation_rate", def_om_esc))
        salvage = float(alt.get("salvage_value", 0.0))

        pv_energy = 0.0
        pv_om = 0.0
        pv_other = 0.0
        for yr in range(1, n + 1):
            df = (1.0 + r) ** yr
            pv_energy += (ann_energy * ((1.0 + e_esc) ** (yr - 1))) / df
            pv_om += (ann_om * ((1.0 + om_esc) ** (yr - 1))) / df
            pv_other += ann_other / df

        pv_repl = 0.0
        repls = alt.get("replacements") or []
        if isinstance(repls, list):
            for rep in repls:
                ryr = int(rep["year"])
                rcost = float(rep["cost"])
                if 1 <= ryr <= n:
                    pv_repl += rcost / ((1.0 + r) ** ryr)
        rep_int = alt.get("replacement_interval_years")
        rep_cost = alt.get("replacement_cost")
        if rep_int is not None and rep_cost is not None and int(rep_int) > 0:
            yr = int(rep_int)
            while yr < n:
                pv_repl += float(rep_cost) / ((1.0 + r) ** yr)
                yr += int(rep_int)

        pv_salvage = salvage / ((1.0 + r) ** n)
        npv_cost = capex + pv_energy + pv_om + pv_other + pv_repl - pv_salvage
        eac = npv_cost * crf
        results.append({
            "name": name,
            "capex": _to_float_clean(capex),
            "pv_energy": _to_float_clean(pv_energy),
            "pv_om": _to_float_clean(pv_om),
            "pv_replacements": _to_float_clean(pv_repl),
            "pv_salvage_credit": _to_float_clean(pv_salvage),
            "npv_cost": _to_float_clean(npv_cost),
            "eac": _to_float_clean(eac),
            "_raw_npv": npv_cost,
            "_raw_capex": capex,
            "_raw_pv_op": pv_energy + pv_om + pv_other + pv_repl - pv_salvage,
            "_raw_ann_op": ann_energy + ann_om + ann_other,
        })

    base_name = str(args.get("baseline_name") or results[0]["name"])
    base = next((item for item in results if item["name"] == base_name), results[0])
    for item in results:
        item["npv_savings_vs_baseline"] = _to_float_clean(base["_raw_npv"] - item["_raw_npv"])
        d_capex = item["_raw_capex"] - base["_raw_capex"]
        pv_op_save = base["_raw_pv_op"] - item["_raw_pv_op"]
        ann_op_save = base["_raw_ann_op"] - item["_raw_ann_op"]
        item["delta_capex_vs_baseline"] = _to_float_clean(d_capex)
        if item["name"] == base["name"]:
            item["sir_vs_baseline"] = None
            item["simple_payback_years"] = None
        else:
            item["sir_vs_baseline"] = _to_float_clean(pv_op_save / d_capex) if d_capex > 0 else None
            item["simple_payback_years"] = _to_float_clean(d_capex / ann_op_save) if (d_capex > 0 and ann_op_save > 0) else None

    ranked = sorted(results, key=lambda x: x["_raw_npv"])
    clean_results = []
    for item in ranked:
        clean_results.append({k: v for k, v in item.items() if not k.startswith("_raw_")})

    return {
        "ok": True,
        "mode": "lcc",
        "discount_rate": _to_float_clean(r),
        "analysis_years": n,
        "capital_recovery_factor": _to_float_clean(crf),
        "baseline": base["name"],
        "best_alternative": clean_results[0]["name"],
        "lowest_npv_cost": clean_results[0]["npv_cost"],
        "ranked": clean_results,
        "warnings": warnings,
    }


def run_eng_solve(args: dict[str, Any]) -> dict[str, Any]:
    """Execute an `eng_solve` tool call."""
    mode = str(args.get("mode") or "").strip().lower()
    if not mode:
        if args.get("alternatives") is not None:
            mode = "lcc"
        elif args.get("x_grid") is not None and args.get("y_grid") is not None:
            mode = "interpolate"
        elif args.get("checks") and isinstance(args["checks"], list) and args["checks"] and "demand" in args["checks"][0]:
            mode = "dcr"
        elif args.get("A") is not None and args.get("b") is not None:
            mode = "linear"
        elif args.get("objective") is not None or args.get("c") is not None:
            mode = "optimize"
        elif args.get("equations") is not None or args.get("eqs") is not None:
            mode = "algebraic"
        elif args.get("terms") is not None:
            mode = "balance"
        else:
            return {
                "ok": False,
                "error": "Provide mode: 'algebraic', 'linear', 'optimize', 'balance', 'dcr', 'eval_batch', 'interpolate', or 'lcc'.",
            }
    try:
        if mode == "algebraic":
            return _solve_algebraic(args)
        if mode == "linear":
            return _solve_linear(args)
        if mode == "optimize":
            return _solve_optimize(args)
        if mode == "balance":
            return _solve_balance(args)
        if mode == "dcr":
            return _solve_dcr(args)
        if mode == "eval_batch":
            return _solve_eval_batch(args)
        if mode == "interpolate":
            return _solve_interpolate(args)
        if mode == "lcc":
            return _solve_lcc(args)
        return {"ok": False, "error": f"Unknown eng_solve mode: {mode!r}"}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
