"""Dimensional analysis, unit conversions, and wire/property helpers powered by Pint.

All expressions are evaluated through Pint's unit parser without Python eval/exec.
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pint

# Standard ASTM B258 / IEC 60228 / NEC Ch.9 Table 8 bare conductor reference data.
# Values are standard textbook physical constants (not task-specific).
_CONDUCTOR_TABLE: dict[str, dict[str, float]] = {
    "14": {"area_mm2": 2.08, "area_kcmil": 4.11, "area_in2": 0.00323, "diam_mm": 1.63, "r_cu_ohm_km": 10.1, "r_al_ohm_km": 16.6},
    "12": {"area_mm2": 3.31, "area_kcmil": 6.53, "area_in2": 0.00513, "diam_mm": 2.05, "r_cu_ohm_km": 6.34, "r_al_ohm_km": 10.4},
    "10": {"area_mm2": 5.26, "area_kcmil": 10.38, "area_in2": 0.00815, "diam_mm": 2.59, "r_cu_ohm_km": 3.99, "r_al_ohm_km": 6.55},
    "8": {"area_mm2": 8.37, "area_kcmil": 16.51, "area_in2": 0.01297, "diam_mm": 3.26, "r_cu_ohm_km": 2.51, "r_al_ohm_km": 4.12},
    "6": {"area_mm2": 13.3, "area_kcmil": 26.24, "area_in2": 0.0206, "diam_mm": 4.12, "r_cu_ohm_km": 1.58, "r_al_ohm_km": 2.59},
    "4": {"area_mm2": 21.2, "area_kcmil": 41.74, "area_in2": 0.0328, "diam_mm": 5.19, "r_cu_ohm_km": 0.992, "r_al_ohm_km": 1.63},
    "3": {"area_mm2": 26.7, "area_kcmil": 52.62, "area_in2": 0.0413, "diam_mm": 5.83, "r_cu_ohm_km": 0.786, "r_al_ohm_km": 1.29},
    "2": {"area_mm2": 33.6, "area_kcmil": 66.36, "area_in2": 0.0521, "diam_mm": 6.54, "r_cu_ohm_km": 0.624, "r_al_ohm_km": 1.02},
    "1": {"area_mm2": 42.4, "area_kcmil": 83.69, "area_in2": 0.0657, "diam_mm": 7.35, "r_cu_ohm_km": 0.495, "r_al_ohm_km": 0.812},
    "1/0": {"area_mm2": 53.5, "area_kcmil": 105.6, "area_in2": 0.0829, "diam_mm": 8.25, "r_cu_ohm_km": 0.392, "r_al_ohm_km": 0.644},
    "2/0": {"area_mm2": 67.4, "area_kcmil": 133.1, "area_in2": 0.1045, "diam_mm": 9.27, "r_cu_ohm_km": 0.311, "r_al_ohm_km": 0.511},
    "3/0": {"area_mm2": 85.0, "area_kcmil": 167.8, "area_in2": 0.1318, "diam_mm": 10.40, "r_cu_ohm_km": 0.247, "r_al_ohm_km": 0.405},
    "4/0": {"area_mm2": 107.2, "area_kcmil": 211.6, "area_in2": 0.1662, "diam_mm": 11.68, "r_cu_ohm_km": 0.196, "r_al_ohm_km": 0.321},
    "250kcmil": {"area_mm2": 126.7, "area_kcmil": 250.0, "area_in2": 0.1963, "diam_mm": 14.61, "r_cu_ohm_km": 0.166, "r_al_ohm_km": 0.272},
    "300kcmil": {"area_mm2": 152.0, "area_kcmil": 300.0, "area_in2": 0.2356, "diam_mm": 16.00, "r_cu_ohm_km": 0.138, "r_al_ohm_km": 0.227},
    "350kcmil": {"area_mm2": 177.3, "area_kcmil": 350.0, "area_in2": 0.2749, "diam_mm": 17.30, "r_cu_ohm_km": 0.118, "r_al_ohm_km": 0.194},
    "400kcmil": {"area_mm2": 202.7, "area_kcmil": 400.0, "area_in2": 0.3142, "diam_mm": 18.49, "r_cu_ohm_km": 0.103, "r_al_ohm_km": 0.170},
    "500kcmil": {"area_mm2": 253.4, "area_kcmil": 500.0, "area_in2": 0.3927, "diam_mm": 20.65, "r_cu_ohm_km": 0.0828, "r_al_ohm_km": 0.136},
    "600kcmil": {"area_mm2": 304.0, "area_kcmil": 600.0, "area_in2": 0.4712, "diam_mm": 22.63, "r_cu_ohm_km": 0.0690, "r_al_ohm_km": 0.113},
    "750kcmil": {"area_mm2": 380.0, "area_kcmil": 750.0, "area_in2": 0.5890, "diam_mm": 25.35, "r_cu_ohm_km": 0.0552, "r_al_ohm_km": 0.0907},
    "1000kcmil": {"area_mm2": 506.7, "area_kcmil": 1000.0, "area_in2": 0.7854, "diam_mm": 29.26, "r_cu_ohm_km": 0.0414, "r_al_ohm_km": 0.0680},
}

# Approximate sanity ranges (SI base magnitudes) for optional bounds verification.
_QUANTITY_SANITY_RANGES: dict[str, tuple[float, float, str]] = {
    "yield_stress_pa": (1.0e7, 3.0e9, "Pa (typical structural metal yield 10 MPa - 3 GPa)"),
    "concrete_fc_pa": (1.0e7, 1.5e8, "Pa (typical concrete f'c 10 - 150 MPa)"),
    "voltage_drop_pct": (0.0, 10.0, "% (typical branch/feeder drop 0 - 10%)"),
    "pipe_velocity_mps": (0.0, 15.0, "m/s (typical liquid pipe velocity 0 - 15 m/s)"),
    "air_velocity_mps": (0.0, 30.0, "m/s (typical HVAC duct velocity 0 - 30 m/s)"),
    "dcr": (0.0, 1.0, "ratio (demand/capacity <= 1.0)"),
    "efficiency": (0.0, 1.0, "fraction (0 - 1.0)"),
    "cop": (0.5, 12.0, "dimensionless (typical chiller/HP COP 0.5 - 12)"),
}

_UNIT_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bkip[-–]ft\b", re.IGNORECASE), "kip*ft"),
    (re.compile(r"\bft[-–]kip\b", re.IGNORECASE), "ft*kip"),
    (re.compile(r"\bkip[-–]in\b", re.IGNORECASE), "kip*in"),
    (re.compile(r"\bin[-–]kip\b", re.IGNORECASE), "in*kip"),
    (re.compile(r"\bft[-–]lb(?:f)?\b", re.IGNORECASE), "ft*lbf"),
    (re.compile(r"\blb(?:f)?[-–]ft\b", re.IGNORECASE), "lbf*ft"),
    (re.compile(r"\bN[-–]m\b"), "N*m"),
    (re.compile(r"\bkN[-–]m\b"), "kN*m"),
    (re.compile(r"\bBtu/hr\b", re.IGNORECASE), "Btu/hour"),
    (re.compile(r"\bBTU/h\b", re.IGNORECASE), "Btu/hour"),
    (re.compile(r"\bBTUh\b", re.IGNORECASE), "Btu/hour"),
    (re.compile(r"\bft/min\b", re.IGNORECASE), "ft/minute"),
    (re.compile(r"\bft2\b", re.IGNORECASE), "ft**2"),
    (re.compile(r"\bft3\b", re.IGNORECASE), "ft**3"),
    (re.compile(r"\bin2\b", re.IGNORECASE), "in**2"),
    (re.compile(r"\bin3\b", re.IGNORECASE), "in**3"),
    (re.compile(r"\bmm2\b"), "mm**2"),
    (re.compile(r"\bmm3\b"), "mm**3"),
    (re.compile(r"\bcm2\b"), "cm**2"),
    (re.compile(r"\bcm3\b"), "cm**3"),
    (re.compile(r"\bm2\b"), "m**2"),
    (re.compile(r"\bm3\b"), "m**3"),
    (re.compile(r"\blb/ft\b", re.IGNORECASE), "lbf/ft"),
    (re.compile(r"\blb/in\b", re.IGNORECASE), "lbf/in"),
    (re.compile(r"\btons?_of_refrigeration\b", re.IGNORECASE), "ton_of_refrigeration"),
    (re.compile(r"\bTR\b"), "ton_of_refrigeration"),
    (re.compile(r"\bdegC\b"), "degC"),
    (re.compile(r"\bdegF\b"), "degF"),
    (re.compile(r"\b°C\b"), "degC"),
    (re.compile(r"\b°F\b"), "degF"),
    (re.compile(r"\b°K\b"), "kelvin"),
    (re.compile(r"\bµ"), "micro"),
]

_UREG: Any = None


def get_ureg() -> Any:
    """Return a lazily initialized Pint UnitRegistry with common PE aliases."""
    global _UREG
    if _UREG is not None:
        return _UREG
    import pint

    ureg = pint.UnitRegistry(autoconvert_offset_to_baseunit=True)
    # Define missing engineering aliases defensively.
    custom_defs = [
        ("kip", "kip = 1000 * lbf = kips"),
        ("ksi", "ksi = kip / inch**2"),
        ("psf", "psf = lbf / foot**2"),
        ("plf", "plf = lbf / foot"),
        ("pcf", "pcf = lbf / foot**3"),
        ("kcf", "kcf = kip / foot**3"),
        ("klf", "klf = kip / foot"),
        ("ksf", "ksf = kip / foot**2"),
        ("gpm", "gpm = gallon / minute"),
        ("cfm", "cfm = foot**3 / minute"),
        ("ton_of_refrigeration", "ton_of_refrigeration = 12000 * Btu / hour = refrigeration_ton"),
        ("VA", "VA = volt * ampere"),
        ("kVA", "kVA = 1000 * volt * ampere"),
        ("MVA", "MVA = 1e6 * volt * ampere"),
        ("kVAR", "kVAR = 1000 * volt * ampere"),
        ("kcmil", "kcmil = 0.506707479 * millimeter**2"),
    ]
    for name, definition in custom_defs:
        if name not in ureg._units:
            try:
                ureg.define(definition)
            except Exception:
                pass
    _UREG = ureg
    return ureg


_UNSAFE_UNIT_RE = re.compile(
    r"(__|\bimport\b|\beval\b|\bexec\b|\bopen\b|\blambda\b|\bos\b|\bsys\b|\bclass\b|\bdef\b)"
)


def normalize_unit_text(text: str) -> str:
    """Normalize common civil/structural/MEP unit shorthands for Pint."""
    out = str(text).strip()
    out = out.replace("^", "**")
    for pattern, repl in _UNIT_REPLACEMENTS:
        out = pattern.sub(repl, out)
    # Guard against unsafe tokens/delimiters before handing to Pint parser.
    if _UNSAFE_UNIT_RE.search(out) or any(ch in out for ch in (";", "{", "}", "[", "]", "`", "\\", "@", "$")):
        raise ValueError("Unsafe token in unit expression.")
    return out


def parse_quantity(expr: str, ureg: pint.UnitRegistry | None = None) -> pint.Quantity:
    """Parse a quantity string safely via Pint."""
    reg = ureg or get_ureg()
    cleaned = normalize_unit_text(expr)
    if not cleaned:
        raise ValueError("Empty quantity expression.")
    val = reg.parse_expression(cleaned)
    if isinstance(val, (int, float)):
        return reg.Quantity(val, "dimensionless")
    return val


def _format_num(val: float) -> float | str:
    if not math.isfinite(val):
        return str(val)
    return float(f"{val:.10g}")


def _lookup_wire(raw: str) -> dict[str, Any]:
    key = str(raw).strip().lower().replace("awg", "").replace("#", "").replace(" ", "")
    if key.endswith("mcm"):
        key = key[:-3] + "kcmil"
    if key.isdigit() and int(key) >= 250 and not key.endswith("kcmil"):
        key = f"{key}kcmil"
    row = _CONDUCTOR_TABLE.get(key)
    if row is None:
        return {
            "ok": False,
            "error": f"Unknown conductor size {raw!r}.",
            "available_sizes": list(_CONDUCTOR_TABLE.keys()),
        }
    return {
        "ok": True,
        "mode": "wire_lookup",
        "size": key,
        "area_mm2": row["area_mm2"],
        "area_kcmil": row["area_kcmil"],
        "area_in2": row["area_in2"],
        "bare_diameter_mm": row["diam_mm"],
        "dc_resistance_20c_cu_ohm_per_km": row["r_cu_ohm_km"],
        "dc_resistance_20c_cu_ohm_per_1000ft": round(row["r_cu_ohm_km"] * 0.3048, 5),
        "dc_resistance_20c_al_ohm_per_km": row["r_al_ohm_km"],
        "dc_resistance_20c_al_ohm_per_1000ft": round(row["r_al_ohm_km"] * 0.3048, 5),
        "note": "Reference bare conductor geometry & 20C DC resistance; verify NEC Table 310.16 ampacity, temperature, and conduit fill derating.",
    }


def _check_magnitude_warnings(qty: pint.Quantity, quantity_kind: str | None = None) -> list[str]:
    warnings: list[str] = []
    mag = float(qty.magnitude) if isinstance(qty.magnitude, (int, float)) else None
    if mag is None:
        return warnings
    if not math.isfinite(mag):
        warnings.append(f"Non-finite magnitude: {mag}")
        return warnings
    try:
        base = qty.to_base_units()
        bmag = float(base.magnitude)
        bunit = str(base.units)
        if bunit == "kelvin" and bmag < 0:
            warnings.append(f"Unphysical negative absolute temperature: {bmag:.4g} K")
        if bunit in ("meter", "meter ** 2", "meter ** 3", "kilogram") and bmag < 0:
            warnings.append(f"Negative geometric/mass magnitude: {bmag:.4g} {bunit}")
        if quantity_kind and quantity_kind in _QUANTITY_SANITY_RANGES:
            lo, hi, desc = _QUANTITY_SANITY_RANGES[quantity_kind]
            if not (lo <= bmag <= hi):
                warnings.append(f"{quantity_kind}={bmag:.4g} outside typical range [{lo:.4g}, {hi:.4g}] {desc}")
    except Exception:
        pass
    return warnings


def run_unit_calc(args: dict[str, Any]) -> dict[str, Any]:
    """Execute a `unit_calc` tool call."""
    import pint

    ureg = get_ureg()
    mode = str(args.get("mode") or "").strip().lower()

    if not mode:
        if args.get("awg") or args.get("wire_size"):
            mode = "wire_lookup"
        elif args.get("lhs") is not None and args.get("rhs") is not None:
            mode = "check_dim"
        elif args.get("expression"):
            mode = "eval"
        elif args.get("from_unit") and args.get("to_unit"):
            mode = "convert"
        else:
            return {
                "ok": False,
                "error": "Provide mode ('convert', 'eval', 'check_dim', 'bounds', 'wire_lookup') or matching fields.",
            }

    try:
        if mode == "wire_lookup":
            return _lookup_wire(str(args.get("awg") or args.get("wire_size") or ""))

        if mode == "convert":
            value = args.get("value")
            from_unit = str(args.get("from_unit") or "").strip()
            to_unit = str(args.get("to_unit") or "").strip()
            if value is None or not from_unit or not to_unit:
                return {"ok": False, "error": "convert requires value, from_unit, and to_unit."}
            q_in = ureg.Quantity(float(value), normalize_unit_text(from_unit))
            q_out = q_in.to(normalize_unit_text(to_unit))
            q_base = q_out.to_base_units()
            warnings = _check_magnitude_warnings(q_out, args.get("quantity_kind"))
            return {
                "ok": True,
                "mode": "convert",
                "input": f"{_format_num(float(value))} {from_unit}",
                "value": _format_num(float(q_out.magnitude)),
                "unit": str(q_out.units),
                "dimensionality": str(q_out.dimensionality),
                "si_base": {"value": _format_num(float(q_base.magnitude)), "unit": str(q_base.units)},
                "warnings": warnings,
            }

        if mode == "eval":
            expr = str(args.get("expression") or "").strip()
            if not expr:
                return {"ok": False, "error": "eval requires expression."}
            cleaned = normalize_unit_text(expr)
            variables = args.get("variables") or {}
            if not isinstance(variables, dict):
                return {"ok": False, "error": "variables must be a dict mapping names to quantity strings or numbers."}
            parsed_vars: dict[str, Any] = {}
            for k, v in variables.items():
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k)):
                    return {"ok": False, "error": f"Invalid variable name: {k!r}"}
                parsed_vars[str(k)] = parse_quantity(str(v), ureg) if isinstance(v, str) else v
            # Substitute variable quantities via Pint's parse_expression with restricted globals.
            # Pint's parser resolves units from registry; evaluate safe local namespace via Quantity.
            result = ureg.parse_expression(cleaned, **parsed_vars)
            if not isinstance(result, pint.Quantity):
                result = ureg.Quantity(float(result), "dimensionless")
            target_unit = str(args.get("to_unit") or args.get("target_unit") or "").strip()
            if target_unit:
                result = result.to(normalize_unit_text(target_unit))
            q_base = result.to_base_units()
            warnings = _check_magnitude_warnings(result, args.get("quantity_kind"))
            return {
                "ok": True,
                "mode": "eval",
                "expression": expr,
                "value": _format_num(float(result.magnitude)),
                "unit": str(result.units),
                "dimensionality": str(result.dimensionality),
                "si_base": {"value": _format_num(float(q_base.magnitude)), "unit": str(q_base.units)},
                "warnings": warnings,
            }

        if mode == "check_dim":
            lhs_raw = str(args.get("lhs") or "").strip()
            rhs_raw = str(args.get("rhs") or "").strip()
            if not lhs_raw or not rhs_raw:
                return {"ok": False, "error": "check_dim requires lhs and rhs."}
            q_lhs = parse_quantity(lhs_raw, ureg)
            q_rhs = parse_quantity(rhs_raw, ureg)
            compatible = q_lhs.dimensionality == q_rhs.dimensionality
            out: dict[str, Any] = {
                "ok": True,
                "mode": "check_dim",
                "compatible": compatible,
                "lhs_dimensionality": str(q_lhs.dimensionality),
                "rhs_dimensionality": str(q_rhs.dimensionality),
                "lhs_si": {"value": _format_num(float(q_lhs.to_base_units().magnitude)), "unit": str(q_lhs.to_base_units().units)},
                "rhs_si": {"value": _format_num(float(q_rhs.to_base_units().magnitude)), "unit": str(q_rhs.to_base_units().units)},
            }
            if compatible:
                rhs_in_lhs = q_rhs.to(q_lhs.units)
                lhs_mag = float(q_lhs.magnitude)
                rhs_mag = float(rhs_in_lhs.magnitude)
                out["ratio_lhs_over_rhs"] = _format_num(lhs_mag / rhs_mag) if rhs_mag != 0 else None
                out["diff_in_lhs_units"] = _format_num(lhs_mag - rhs_mag)
                rel_diff = abs(lhs_mag - rhs_mag) / max(abs(rhs_mag), 1e-12)
                out["rel_diff"] = _format_num(rel_diff)
                if args.get("tol_rel") is not None:
                    out["within_tol"] = rel_diff <= float(args["tol_rel"])
            else:
                out["warning"] = f"Dimensional mismatch: {q_lhs.dimensionality} vs {q_rhs.dimensionality}"
            return out

        if mode == "bounds":
            raw_val = args.get("value")
            unit = str(args.get("unit") or "dimensionless").strip()
            if raw_val is None:
                return {"ok": False, "error": "bounds requires value."}
            qty = ureg.Quantity(float(raw_val), normalize_unit_text(unit)) if not isinstance(raw_val, str) else parse_quantity(raw_val, ureg)
            warnings = _check_magnitude_warnings(qty, args.get("quantity_kind"))
            within = True
            checks: list[dict[str, Any]] = []
            if args.get("min_val") is not None:
                lo = parse_quantity(str(args["min_val"]), ureg) if isinstance(args["min_val"], str) else ureg.Quantity(float(args["min_val"]), qty.units)
                ok_lo = bool(qty >= lo)
                within = within and ok_lo
                checks.append({"check": f">= {lo}", "passed": ok_lo})
            if args.get("max_val") is not None:
                hi = parse_quantity(str(args["max_val"]), ureg) if isinstance(args["max_val"], str) else ureg.Quantity(float(args["max_val"]), qty.units)
                ok_hi = bool(qty <= hi)
                within = within and ok_hi
                checks.append({"check": f"<= {hi}", "passed": ok_hi})
            return {
                "ok": True,
                "mode": "bounds",
                "value": _format_num(float(qty.magnitude)),
                "unit": str(qty.units),
                "within_bounds": within,
                "checks": checks,
                "warnings": warnings,
            }

        return {"ok": False, "error": f"Unknown unit_calc mode: {mode!r}"}
    except pint.DimensionalityError as exc:
        return {"ok": False, "error": f"Dimensionality error: {exc}"}
    except pint.UndefinedUnitError as exc:
        return {"ok": False, "error": f"Undefined unit: {exc}"}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
