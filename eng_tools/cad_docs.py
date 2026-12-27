"""Bounded structured inspection for CAD/BIM/engineering documents and archives.

Fetches task files via `session.read_result`/`read_file` with cache under
`cache_dir` (Serve container RO rootfs compatible), uses strictly `posixpath`
for task-container paths, handles >10 MB files via read-only `session.exec`,
and caps all JSON output at <= 16,000 chars.
"""

from __future__ import annotations

import base64
from collections import Counter
import csv
import hashlib
import io
import json
import math
import pathlib
import posixpath
import re
import shlex
import tempfile
from typing import Any
import zipfile

MAX_OUTPUT_CHARS = 16000
MAX_READ_BYTES = 10_000_000
EXCEL_ERRORS = frozenset({"#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!"})
_IFC_KEY_TYPES = frozenset({
    "IFCBUILDING",
    "IFCBUILDINGSTOREY",
    "IFCSPACE",
    "IFCBEAM",
    "IFCCOLUMN",
    "IFCSLAB",
    "IFCWALL",
    "IFCWALLSTANDARDCASE",
    "IFCFOOTING",
    "IFCROOF",
    "IFCDOOR",
    "IFCWINDOW",
    "IFCPIPESEGMENT",
    "IFCPIPEFITTING",
    "IFCDUCTSEGMENT",
    "IFCDUCTFITTING",
    "IFCCABLESEGMENT",
    "IFCCABLECARRIERSEGMENT",
    "IFCFLOWTERMINAL",
    "IFCFLOWCONTROL",
    "IFCELECTRICDISTRIBUTIONBOARD",
    "IFCPUMP",
    "IFCFAN",
    "IFCCHILLER",
    "IFCBOILER",
})


def session_workdir(session: Any) -> str:
    """Return normalized POSIX workdir from session, defaulting to /app."""
    if session is None:
        return "/app"
    raw = str(getattr(session, "workdir", None) or "/app").replace("\\", "/").strip()
    return posixpath.normpath(raw) if raw else "/app"


def resolve_task_path(path: str, workdir: str = "/app") -> str:
    """Normalize a task-container path using strictly POSIX semantics."""
    raw = str(path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Invalid empty or null-containing task path.")
    if not raw.startswith("/"):
        raw = posixpath.join(workdir, raw)
    return posixpath.normpath(raw)


def _cache_key(norm_path: str) -> str:
    return hashlib.sha256(norm_path.encode("utf-8")).hexdigest()[:24]


def invalidate_cache(cache_dir: pathlib.Path | None, path: str | None = None, workdir: str = "/app") -> None:
    """Remove one cached task file or clear all cached task files."""
    if cache_dir is None:
        return
    try:
        if not cache_dir.exists():
            return
        if path is not None:
            key = _cache_key(resolve_task_path(path, workdir=workdir))
            for fp in cache_dir.glob(f"{key}*"):
                if fp.is_file():
                    fp.unlink(missing_ok=True)
        else:
            for fp in cache_dir.iterdir():
                if fp.is_file():
                    fp.unlink(missing_ok=True)
    except Exception:
        pass


def compact_json(payload: dict[str, Any], max_chars: int = MAX_OUTPUT_CHARS) -> str:
    """Serialize payload as compact UTF-8 JSON strictly <= max_chars."""
    if "ok" not in payload:
        payload["ok"] = True
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return text

    # Iteratively shrink largest fields while preserving top-level metadata.
    trimmed = dict(payload)
    trimmed["truncated"] = True
    protected = {"ok", "mode", "path", "format", "truncated", "passed", "error"}
    for _ in range(12):
        text = json.dumps(trimmed, separators=(",", ":"), ensure_ascii=False, default=str)
        if len(text) <= max_chars:
            return text
        candidates = [
            (len(json.dumps(v, separators=(",", ":"), ensure_ascii=False, default=str)), k)
            for k, v in trimmed.items()
            if k not in protected
        ]
        if not candidates:
            break
        candidates.sort(reverse=True)
        _, target_k = candidates[0]
        val = trimmed[target_k]
        if isinstance(val, list) and len(val) > 1:
            trimmed[target_k] = val[: max(1, len(val) // 2)]
        elif isinstance(val, str) and len(val) > 200:
            trimmed[target_k] = val[: max(100, len(val) // 2)] + "..."
        elif isinstance(val, dict) and len(val) > 4:
            keys = list(val.keys())[: max(2, len(val) // 2)]
            trimmed[target_k] = {k: val[k] for k in keys}
        else:
            trimmed[target_k] = "[truncated]"
    # Hard safety net.
    fallback = {
        "ok": bool(payload.get("ok", False)),
        "truncated": True,
        "summary": json.dumps(trimmed, separators=(",", ":"), ensure_ascii=False, default=str)[: max_chars - 120],
    }
    return json.dumps(fallback, separators=(",", ":"), ensure_ascii=False)


async def fetch_task_file(
    path: str,
    session: Any,
    cache_dir: pathlib.Path | None,
    *,
    bypass_cache: bool = False,
) -> dict[str, Any]:
    """Fetch raw bytes of a task file via session (or local fallback when session is None)."""
    if session is None:
        lp = pathlib.Path(path)
        if not lp.exists() or not lp.is_file():
            return {"ok": False, "oversized": False, "size": None, "path": str(path), "error": f"Local file not found: {path}"}
        size = lp.stat().st_size
        if size > MAX_READ_BYTES:
            return {"ok": False, "oversized": True, "size": size, "path": str(path), "error": f"File exceeds {MAX_READ_BYTES} bytes ({size} bytes)."}
        data = lp.read_bytes()
        return {"ok": True, "data": data, "size": len(data), "source": "local", "path": str(path)}

    norm_path = resolve_task_path(path, workdir=session_workdir(session))
    key = _cache_key(norm_path)
    cached_fp = (cache_dir / f"{key}.bin") if cache_dir is not None else None

    if not bypass_cache and cached_fp is not None and cached_fp.exists():
        try:
            data = cached_fp.read_bytes()
            return {"ok": True, "data": data, "size": len(data), "source": "cache", "path": norm_path}
        except Exception:
            pass

    try:
        if hasattr(session, "read_result"):
            res = await session.read_result(norm_path)
            if not res.get("ok"):
                return {
                    "ok": False,
                    "oversized": False,
                    "size": res.get("size"),
                    "path": norm_path,
                    "error": str(res.get("error") or f"Failed to read {norm_path}"),
                }
            if res.get("truncated") or int(res.get("size") or 0) > MAX_READ_BYTES:
                return {
                    "ok": False,
                    "oversized": True,
                    "size": res.get("size"),
                    "path": norm_path,
                    "error": f"File exceeds single-read 10 MB limit ({res.get('size')} bytes).",
                }
            data = base64.b64decode(res["content_b64"])
        else:
            data = await session.read_file(norm_path)
    except Exception as exc:
        msg = str(exc)
        oversized = "10 MB" in msg or "over the" in msg or "truncated" in msg
        return {"ok": False, "oversized": oversized, "size": None, "path": norm_path, "error": msg}

    if cached_fp is not None and not bypass_cache:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached_fp.write_bytes(data)
        except Exception:
            pass
    return {"ok": True, "data": data, "size": len(data), "source": "session", "path": norm_path}


async def inspect_oversized_via_exec(path: str, session: Any) -> dict[str, Any]:
    """Read-only `session.exec` fallback for task files larger than 10 MB."""
    if session is None or not hasattr(session, "exec"):
        return {"ok": False, "oversized": True, "path": path, "error": "File >10 MB and no exec fallback available."}
    norm_path = resolve_task_path(path, workdir=session_workdir(session))
    py_code = "\n".join([
        "import json, os, hashlib, zipfile",
        f"p = {norm_path!r}",
        "st = os.stat(p)",
        "h = hashlib.sha256()",
        "with open(p, 'rb') as f:",
        "    first = f.read(65536)",
        "    h.update(first)",
        "    while True:",
        "        b = f.read(1048576)",
        "        if not b: break",
        "        h.update(b)",
        "ext = os.path.splitext(p)[1].lower()",
        "out = {'exists': True, 'size': st.st_size, 'sha256': h.hexdigest(), 'ext': ext}",
        "if ext == '.zip':",
        "    with zipfile.ZipFile(p) as z:",
        "        info = z.infolist()",
        "        out['member_count'] = len(info)",
        "        out['members'] = [{'name': i.filename, 'size': i.file_size} for i in info[:50]]",
        "elif ext == '.ifc':",
        "    txt = first.decode('utf-8', 'ignore')",
        "    out['has_step_header'] = 'ISO-10303-21;' in txt",
        "    with open(p, 'rb') as f2:",
        "        f2.seek(max(0, st.st_size - 4096))",
        "        tail = f2.read().decode('utf-8', 'ignore')",
        "    out['has_step_end'] = 'END-ISO-10303-21;' in tail",
        "elif ext == '.csv':",
        "    out['header_preview'] = first.decode('utf-8', 'ignore').splitlines()[:3]",
        "elif ext == '.json':",
        "    out['head_preview'] = first.decode('utf-8', 'ignore')[:500]",
        "print(json.dumps(out))",
    ])
    cmd = f"python3 -c {shlex.quote(py_code)}"
    try:
        res = await session.exec(cmd, timeout_sec=60)
        if res.get("exit_code") != 0:
            return {"ok": False, "oversized": True, "path": norm_path, "error": f"exec fallback failed: {str(res.get('output', ''))[:400]}"}
        parsed = json.loads(str(res.get("output", "")).strip())
        parsed["ok"] = True
        parsed["path"] = norm_path
        parsed["oversized_fallback"] = True
        return parsed
    except Exception as exc:
        return {"ok": False, "oversized": True, "path": norm_path, "error": f"exec fallback error: {exc}"}


def _find_non_finite_json(obj: Any, prefix: str = "$", hits: list[str] | None = None, limit: int = 30) -> list[str]:
    if hits is None:
        hits = []
    if len(hits) >= limit:
        return hits
    if isinstance(obj, float) and not math.isfinite(obj):
        hits.append(f"{prefix}={obj}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _find_non_finite_json(v, f"{prefix}.{k}", hits, limit)
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            _find_non_finite_json(v, f"{prefix}[{idx}]", hits, limit)
    return hits


def _parse_page_range(page_range: str | None, total_pages: int, start_page: int | None, end_page: int | None) -> tuple[int, int]:
    if start_page is not None or end_page is not None:
        s = max(1, int(start_page or 1))
        e = min(total_pages, int(end_page or min(total_pages, s + 4)))
        return s, max(s, e)
    if page_range:
        m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", str(page_range))
        if m:
            s = max(1, int(m.group(1)))
            e = min(total_pages, int(m.group(2) or s))
            return s, max(s, e)
    return 1, min(total_pages, 5)


_DXF_INSUNITS_SCALE: dict[int, tuple[float, str]] = {
    0: (1.0, "unitless"),
    1: (0.0254, "in"),
    2: (0.3048, "ft"),
    4: (0.001, "mm"),
    5: (0.01, "cm"),
    6: (1.0, "m"),
}


def _dxf_seg_length_2d(p0: tuple[float, float], p1: tuple[float, float], bulge: float) -> float:
    """Exact 2D segment length including DXF bulge arc length when |bulge| > 1e-9."""
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    d = math.hypot(dx, dy)
    if d == 0.0 or not math.isfinite(d):
        return 0.0
    b = abs(bulge) if math.isfinite(bulge) else 0.0
    if b <= 1e-9:
        return d
    return d * math.atan(b) * (1.0 + b * b) / b


def _shoelace_area_2d(pts: list[tuple[float, float]]) -> float:
    """2D polygon area using the Shoelace formula."""
    n = len(pts)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        acc += x0 * y1 - x1 * y0
    return 0.5 * abs(acc)


def inspect_dxf_takeoff_bytes(
    data: bytes,
    query: str | None = None,
    max_entities: int = 50_000,
) -> dict[str, Any]:
    """Layer-grouped DXF QTO takeoff: lengths, closed areas, block counts, $INSUNITS scaling."""
    import ezdxf

    tmp_path: pathlib.Path | None = None
    warnings: list[str] = []
    try:
        with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as tf:
            tf.write(data)
            tmp_path = pathlib.Path(tf.name)
        try:
            doc = ezdxf.readfile(str(tmp_path))
        except Exception as exc:
            from ezdxf import recover

            doc, auditor = recover.readfile(str(tmp_path))
            warnings.append(f"Loaded via ezdxf.recover ({exc}); {len(auditor.errors)} errors, {len(auditor.fixes)} fixes.")

        raw_units = doc.header.get("$INSUNITS", 0)
        try:
            insunits = int(raw_units)
        except Exception:
            insunits = 0
        if insunits in _DXF_INSUNITS_SCALE:
            scale, unit_label = _DXF_INSUNITS_SCALE[insunits]
            if insunits == 0:
                warnings.append("$INSUNITS=0 (unitless); raw drawing units assumed 1:1 with meters.")
        else:
            scale, unit_label = 1.0, f"code_{insunits}"
            warnings.append(f"Unsupported $INSUNITS={insunits}; raw drawing units assumed 1:1 with meters.")

        q_low = query.lower() if query else None
        per_layer_len: dict[str, float] = {}
        per_layer_area: dict[str, float] = {}
        per_layer_ent_counts: Counter[str] = Counter()
        per_layer_blocks: dict[str, Counter[str]] = {}
        global_blocks: Counter[str] = Counter()
        entity_total = 0
        truncated_entities = False
        scale2 = scale * scale

        for ent in doc.modelspace():
            if entity_total >= max_entities:
                truncated_entities = True
                break
            entity_total += 1
            etype = ent.dxftype()
            layer = str(getattr(ent.dxf, "layer", "0"))
            layer_match = (q_low is None) or (q_low in layer.lower())

            if etype == "INSERT":
                bname = str(getattr(ent.dxf, "name", ""))
                if layer_match or (q_low is not None and q_low in bname.lower()):
                    global_blocks[bname] += 1
                    per_layer_blocks.setdefault(layer, Counter())[bname] += 1
                    per_layer_ent_counts[layer] += 1
                continue

            if not layer_match:
                continue

            length_raw = 0.0
            area_raw = 0.0
            try:
                if etype == "LINE":
                    s = ent.dxf.start
                    e = ent.dxf.end
                    length_raw = math.sqrt((float(e.x) - float(s.x)) ** 2 + (float(e.y) - float(s.y)) ** 2 + (float(e.z) - float(s.z)) ** 2)
                elif etype == "LWPOLYLINE":
                    pts_xyb = [(float(p[0]), float(p[1]), float(p[2])) for p in ent.get_points("xyb")]
                    n = len(pts_xyb)
                    is_closed = bool(ent.closed)
                    for i in range(n - 1):
                        length_raw += _dxf_seg_length_2d((pts_xyb[i][0], pts_xyb[i][1]), (pts_xyb[i + 1][0], pts_xyb[i + 1][1]), pts_xyb[i][2])
                    if is_closed and n >= 2:
                        length_raw += _dxf_seg_length_2d((pts_xyb[-1][0], pts_xyb[-1][1]), (pts_xyb[0][0], pts_xyb[0][1]), pts_xyb[-1][2])
                    if is_closed and n >= 3:
                        area_raw = _shoelace_area_2d([(p[0], p[1]) for p in pts_xyb])
                elif etype == "POLYLINE":
                    if getattr(ent, "is_poly_face_mesh", False) or getattr(ent, "is_polygon_mesh", False):
                        continue
                    verts = list(ent.vertices)
                    pts3 = [
                        (
                            float(v.dxf.location.x),
                            float(v.dxf.location.y),
                            float(v.dxf.location.z),
                            float(getattr(v.dxf, "bulge", 0.0) or 0.0),
                        )
                        for v in verts
                    ]
                    n = len(pts3)
                    is_closed = bool(getattr(ent, "is_closed", False))
                    seg_count = n if (is_closed and n >= 2) else max(0, n - 1)
                    for i in range(seg_count):
                        a = pts3[i]
                        b = pts3[(i + 1) % n]
                        dz = b[2] - a[2]
                        if abs(a[3]) > 1e-9:
                            length_raw += math.hypot(_dxf_seg_length_2d((a[0], a[1]), (b[0], b[1]), a[3]), dz)
                        else:
                            length_raw += math.sqrt((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2 + dz * dz)
                    if is_closed and n >= 3:
                        area_raw = _shoelace_area_2d([(p[0], p[1]) for p in pts3])
                elif etype == "ARC":
                    r = float(ent.dxf.radius)
                    if math.isfinite(r) and r > 0.0:
                        dtheta = (float(ent.dxf.end_angle) - float(ent.dxf.start_angle)) % 360.0
                        length_raw = r * math.radians(dtheta)
                elif etype == "CIRCLE":
                    r = float(ent.dxf.radius)
                    if math.isfinite(r) and r > 0.0:
                        length_raw = 2.0 * math.pi * r
                        area_raw = math.pi * r * r
            except Exception:
                continue

            if length_raw > 0.0 or area_raw > 0.0 or etype in ("LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE"):
                per_layer_ent_counts[layer] += 1
                if math.isfinite(length_raw) and length_raw > 0.0:
                    per_layer_len[layer] = per_layer_len.get(layer, 0.0) + length_raw
                if math.isfinite(area_raw) and area_raw > 0.0:
                    per_layer_area[layer] = per_layer_area.get(layer, 0.0) + area_raw

        all_layers = sorted(
            set(per_layer_ent_counts.keys()) | set(per_layer_len.keys()) | set(per_layer_area.keys()) | set(per_layer_blocks.keys()),
            key=lambda l: (-(per_layer_len.get(l, 0.0)), -(sum(per_layer_blocks.get(l, {}).values())), l),
        )
        layers_out: dict[str, dict[str, Any]] = {}
        for lyr in all_layers[:40]:
            lr = per_layer_len.get(lyr, 0.0)
            ar = per_layer_area.get(lyr, 0.0)
            entry: dict[str, Any] = {
                "entities": per_layer_ent_counts[lyr],
                "length_raw": round(lr, 4),
                "length_m": round(lr * scale, 4),
                "area_raw": round(ar, 4),
                "area_m2": round(ar * scale2, 4),
            }
            if lyr in per_layer_blocks:
                entry["blocks"] = dict(per_layer_blocks[lyr].most_common(20))
            layers_out[lyr] = entry

        tot_len_raw = sum(per_layer_len.values())
        tot_area_raw = sum(per_layer_area.values())
        return {
            "ok": True,
            "format": "dxf",
            "mode": "dxf_takeoff",
            "dxf_version": doc.dxfversion,
            "insunits_code": insunits,
            "unit_label": unit_label,
            "length_scale_to_m": scale,
            "entity_total": entity_total,
            "truncated_entities": truncated_entities,
            "total_length_raw": round(tot_len_raw, 4),
            "total_length_m": round(tot_len_raw * scale, 4),
            "total_area_raw": round(tot_area_raw, 4),
            "total_area_m2": round(tot_area_raw * scale2, 4),
            "total_block_inserts": sum(global_blocks.values()),
            "blocks": dict(global_blocks.most_common(40)),
            "layers": layers_out,
            "warnings": warnings,
        }
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def inspect_dxf_bytes(data: bytes, query: str | None = None, max_texts: int = 40) -> dict[str, Any]:
    """Extract structured summary from DXF bytes using ezdxf."""
    import ezdxf

    tmp_path: pathlib.Path | None = None
    warnings: list[str] = []
    try:
        with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as tf:
            tf.write(data)
            tmp_path = pathlib.Path(tf.name)
        try:
            doc = ezdxf.readfile(str(tmp_path))
        except Exception as exc:
            from ezdxf import recover
            doc, auditor = recover.readfile(str(tmp_path))
            warnings.append(f"Loaded via ezdxf.recover ({exc}); {len(auditor.errors)} errors, {len(auditor.fixes)} fixes.")
        msp = doc.modelspace()
        entity_counts: Counter[str] = Counter()
        layer_counts: Counter[str] = Counter()
        block_counts: Counter[str] = Counter()
        texts: list[dict[str, Any]] = []
        dims: list[dict[str, Any]] = []
        q_low = query.lower() if query else None
        xs: list[float] = []
        ys: list[float] = []

        for ent in msp:
            etype = ent.dxftype()
            entity_counts[etype] += 1
            layer = getattr(ent.dxf, "layer", "0")
            layer_counts[layer] += 1
            try:
                if etype == "LINE":
                    xs.extend([float(ent.dxf.start.x), float(ent.dxf.end.x)])
                    ys.extend([float(ent.dxf.start.y), float(ent.dxf.end.y)])
                elif etype in ("POINT", "TEXT", "MTEXT", "INSERT", "CIRCLE", "ARC"):
                    ins = getattr(ent.dxf, "insert", None) or getattr(ent.dxf, "center", None) or getattr(ent.dxf, "location", None)
                    if ins is not None:
                        xs.append(float(ins.x))
                        ys.append(float(ins.y))
                elif etype == "LWPOLYLINE":
                    for pt in ent.get_points("xy"):
                        xs.append(float(pt[0]))
                        ys.append(float(pt[1]))
            except Exception:
                pass

            if etype == "INSERT":
                block_counts[str(getattr(ent.dxf, "name", ""))] += 1
            elif etype in ("TEXT", "MTEXT"):
                txt = ent.plain_text() if etype == "MTEXT" else str(getattr(ent.dxf, "text", ""))
                if txt and (q_low is None or q_low in txt.lower() or q_low in layer.lower()):
                    if len(texts) < max_texts:
                        texts.append({"layer": layer, "type": etype, "text": txt[:200]})
            elif etype == "DIMENSION" and len(dims) < 40:
                d_txt = str(getattr(ent.dxf, "text", "") or "")
                meas = getattr(ent.dxf, "actual_measurement", None)
                if q_low is None or q_low in d_txt.lower() or q_low in layer.lower():
                    dims.append({
                        "layer": layer,
                        "text": d_txt[:100],
                        "measurement": round(float(meas), 4) if isinstance(meas, (int, float)) else None,
                    })

        insunits = doc.header.get("$INSUNITS", None)
        extmin = doc.header.get("$EXTMIN", None)
        extmax = doc.header.get("$EXTMAX", None)
        bbox: dict[str, Any] | None = None
        if xs and ys:
            bbox = {
                "min_x": round(min(xs), 4),
                "min_y": round(min(ys), 4),
                "max_x": round(max(xs), 4),
                "max_y": round(max(ys), 4),
                "width": round(max(xs) - min(xs), 4),
                "height": round(max(ys) - min(ys), 4),
            }
        elif extmin and extmax:
            bbox = {"extmin": [round(float(v), 4) for v in extmin], "extmax": [round(float(v), 4) for v in extmax]}

        return {
            "ok": True,
            "format": "dxf",
            "dxf_version": doc.dxfversion,
            "insunits_code": insunits,
            "layer_count": len(doc.layers),
            "layers": [l.dxf.name for l in doc.layers][:50],
            "entity_total": sum(entity_counts.values()),
            "entity_counts": dict(entity_counts.most_common(30)),
            "layer_entity_counts": dict(layer_counts.most_common(30)),
            "bbox": bbox,
            "block_inserts": dict(block_counts.most_common(25)),
            "texts": texts,
            "dimensions": dims,
            "warnings": warnings,
        }
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


_PDF_SECTION_RE = re.compile(
    r"(?i)^\s*((?:addendum|revision|rev\.?\s*\d|section|table|appendix|article|part|clause)\s*(?:no\.?\s*)?[A-Z0-9][A-Z0-9.\-]{0,12}\b[^\n]{0,110}|[^\n]{0,80}\bsupersedes?\b[^\n]{0,100})"
)


def inspect_pdf_bytes(
    data: bytes,
    query: str | None = None,
    page_range: str | None = None,
    start_page: int | None = None,
    end_page: int | None = None,
    context_chars: int = 140,
    max_hits: int = 40,
) -> dict[str, Any]:
    """Extract metadata, page range text, multi-hit keyword search, and Addendum/Section index."""
    import pypdf

    reader = pypdf.PdfReader(io.BytesIO(data))
    total = len(reader.pages)
    s, e = _parse_page_range(page_range, total, start_page, end_page)
    ctx = max(40, min(400, int(context_chars)))
    hit_cap = max(1, min(80, int(max_hits)))
    pages_out: list[dict[str, Any]] = []
    hits: list[dict[str, Any]] = []
    section_index: list[dict[str, Any]] = []
    has_addendum = False
    supersede_notes: list[dict[str, Any]] = []
    q_low = query.lower() if query else None

    for idx in range(total):
        pnum = idx + 1
        txt = reader.pages[idx].extract_text() or ""
        if s <= pnum <= e:
            pages_out.append({"page": pnum, "chars": len(txt), "text": txt[:2500]})

        # Build lightweight section/addendum/table index across all pages.
        for line in txt.splitlines():
            ls = line.strip()
            if not ls or len(ls) > 160:
                continue
            m = _PDF_SECTION_RE.match(ls)
            if m:
                heading = ls[:140]
                h_low = heading.lower()
                if "supersede" in h_low:
                    if len(supersede_notes) < 20:
                        supersede_notes.append({"page": pnum, "note": heading})
                if "addendum" in h_low:
                    kind = "addendum"
                    has_addendum = True
                elif "supersede" in h_low:
                    kind = "supersede"
                elif "revision" in h_low or re.match(r"rev\.?\s*\d", h_low):
                    kind = "revision"
                elif "table" in h_low:
                    kind = "table"
                else:
                    kind = "section"
                if len(section_index) < 40:
                    section_index.append({"page": pnum, "kind": kind, "heading": heading})

        # Multi-hit keyword search across all pages.
        if q_low and len(hits) < hit_cap:
            txt_low = txt.lower()
            pos = 0
            last_end = -1
            while len(hits) < hit_cap:
                found = txt_low.find(q_low, pos)
                if found < 0:
                    break
                snip_start = max(0, found - ctx)
                snip_end = min(len(txt), found + len(query) + ctx)
                if found >= last_end:
                    snippet = txt[snip_start:snip_end].replace("\n", " ")
                    hits.append({"page": pnum, "offset": found, "snippet": snippet})
                    last_end = found + max(len(query), ctx // 2)
                pos = found + max(1, len(query))

    meta = {}
    if reader.metadata:
        for k in ("/Title", "/Author", "/Subject", "/Creator"):
            val = reader.metadata.get(k)
            if val:
                meta[k.lstrip("/").lower()] = str(val)[:150]
    return {
        "ok": True,
        "format": "pdf",
        "page_count": total,
        "metadata": meta,
        "extracted_range": f"{s}-{e}",
        "pages": pages_out,
        "has_addendum": has_addendum,
        "supersede_notes": supersede_notes,
        "section_index": section_index,
        "hit_count": len(hits),
        "query_hits": hits if q_low else [],
    }


def inspect_xlsx_bytes(
    data: bytes,
    sheet: str | None = None,
    max_rows: int = 30,
    query: str | None = None,
) -> dict[str, Any]:
    """Inspect workbook sheets, dimensions, bounded cells, and formula error scan."""
    import openpyxl

    wb_val = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    wb_frm = openpyxl.load_workbook(io.BytesIO(data), data_only=False, read_only=True)
    try:
        sheet_names = list(wb_val.sheetnames)
        formula_errors: list[dict[str, str]] = []
        missing_cached: int = 0
        query_hits: list[dict[str, Any]] = []
        q_low = query.lower() if query else None
        sheets_summary: list[dict[str, Any]] = []

        for sname in sheet_names:
            ws_v = wb_val[sname]
            ws_f = wb_frm[sname]
            sheets_summary.append({
                "name": sname,
                "max_row": ws_v.max_row,
                "max_col": ws_v.max_column,
            })
            # Scan both cached values and formulas for errors and query hits (bounded).
            for r_idx, (row_v, row_f) in enumerate(zip(ws_v.iter_rows(values_only=True), ws_f.iter_rows(values_only=True)), start=1):
                if r_idx > 2000:
                    break
                for c_idx, (cv, cf) in enumerate(zip(row_v, row_f), start=1):
                    if c_idx > 100:
                        break
                    if isinstance(cv, str) and cv.strip() in EXCEL_ERRORS and len(formula_errors) < 50:
                        col_letter = openpyxl.utils.get_column_letter(c_idx)
                        formula_errors.append({
                            "cell": f"{sname}!{col_letter}{r_idx}",
                            "error": cv.strip(),
                            "formula": str(cf)[:120] if isinstance(cf, str) and cf.startswith("=") else "",
                        })
                    elif isinstance(cf, str) and cf.startswith("=") and cv is None:
                        missing_cached += 1
                    if q_low and len(query_hits) < 30:
                        s_cv = "" if cv is None else str(cv)
                        s_cf = "" if cf is None else str(cf)
                        if q_low in s_cv.lower() or q_low in s_cf.lower():
                            col_letter = openpyxl.utils.get_column_letter(c_idx)
                            query_hits.append({"cell": f"{sname}!{col_letter}{r_idx}", "value": s_cv[:120], "formula": s_cf[:120] if s_cf.startswith("=") else ""})

        target_sheet = sheet if (sheet and sheet in sheet_names) else sheet_names[0]
        ws_preview = wb_val[target_sheet]
        preview_rows: list[list[Any]] = []
        for r_idx, row in enumerate(ws_preview.iter_rows(values_only=True), start=1):
            if r_idx > max_rows:
                break
            preview_rows.append([("" if v is None else (round(v, 6) if isinstance(v, float) else str(v)[:80])) for v in row[:20]])

        return {
            "ok": True,
            "format": "xlsx",
            "sheet_count": len(sheet_names),
            "sheets": sheets_summary,
            "preview_sheet": target_sheet,
            "preview_rows": preview_rows,
            "formula_error_count": len(formula_errors),
            "formula_errors": formula_errors,
            "formulas_missing_cached_value": missing_cached,
            "query_hits": query_hits if q_low else [],
        }
    finally:
        wb_val.close()
        wb_frm.close()


def inspect_csv_bytes(data: bytes, delimiter: str = ",", max_rows: int = 15, query: str | None = None) -> dict[str, Any]:
    """Inspect CSV/TSV schema, stats, NaN/Inf/Excel-error cells, and sample rows."""
    text = data.decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = list(reader)
    if not rows:
        return {"ok": True, "format": "csv", "row_count": 0, "columns": [], "warnings": ["Empty CSV."]}
    header = rows[0]
    body = rows[1:]
    col_stats: list[dict[str, Any]] = []
    bad_cells: list[str] = []
    for c_idx, cname in enumerate(header[:40]):
        nums: list[float] = []
        missing = 0
        for r_idx, row in enumerate(body, start=2):
            if c_idx >= len(row):
                missing += 1
                continue
            cell = row[c_idx].strip()
            if not cell:
                missing += 1
                continue
            if cell.lower() in ("nan", "inf", "-inf", "infinity", "-infinity") or cell in EXCEL_ERRORS:
                if len(bad_cells) < 30:
                    bad_cells.append(f"R{r_idx}C{c_idx+1}({cname})={cell}")
                continue
            try:
                f = float(cell)
                if math.isfinite(f):
                    nums.append(f)
            except ValueError:
                pass
        stat: dict[str, Any] = {"name": cname[:60], "missing": missing}
        if nums:
            stat["numeric_count"] = len(nums)
            stat["min"] = round(min(nums), 6)
            stat["max"] = round(max(nums), 6)
        col_stats.append(stat)

    q_hits: list[dict[str, Any]] = []
    if query:
        ql = query.lower()
        for r_idx, row in enumerate(body, start=2):
            joined = " ".join(row)
            if ql in joined.lower() and len(q_hits) < 25:
                q_hits.append({"row": r_idx, "values": [c[:60] for c in row[:15]]})

    return {
        "ok": True,
        "format": "csv",
        "row_count": len(body),
        "column_count": len(header),
        "columns": col_stats,
        "sample_rows": [[c[:60] for c in r[:15]] for r in body[:max_rows]],
        "bad_cells": bad_cells,
        "query_hits": q_hits if query else [],
    }


def inspect_json_bytes(data: bytes, query: str | None = None) -> dict[str, Any]:
    """Inspect JSON schema, top-level keys, and NaN/Inf anomalies."""
    bad_constants: list[str] = []

    def _catch_const(val: str) -> float:
        bad_constants.append(val)
        return float("nan")

    obj = json.loads(data.decode("utf-8", errors="replace"), parse_constant=_catch_const)
    non_finite = _find_non_finite_json(obj)
    summary: dict[str, Any] = {
        "ok": True,
        "format": "json",
        "root_type": type(obj).__name__,
        "non_finite_paths": non_finite,
        "bad_json_constants": bad_constants[:20],
    }
    if isinstance(obj, dict):
        summary["top_keys"] = list(obj.keys())[:60]
        summary["key_count"] = len(obj)
    elif isinstance(obj, list):
        summary["length"] = len(obj)
    raw_preview = json.dumps(obj, ensure_ascii=False, indent=None, default=str)
    if query:
        ql = query.lower()
        pos = raw_preview.lower().find(ql)
        summary["query_match"] = raw_preview[max(0, pos - 80) : pos + 200] if pos >= 0 else None
    summary["preview"] = raw_preview[:3000]
    return summary


def inspect_yaml_bytes(data: bytes, query: str | None = None) -> dict[str, Any]:
    import yaml

    obj = yaml.safe_load(data.decode("utf-8", errors="replace"))
    non_finite = _find_non_finite_json(obj)
    out: dict[str, Any] = {
        "ok": True,
        "format": "yaml",
        "root_type": type(obj).__name__,
        "non_finite_paths": non_finite,
    }
    if isinstance(obj, dict):
        out["top_keys"] = list(obj.keys())[:60]
    preview = json.dumps(obj, ensure_ascii=False, default=str)
    if query:
        pos = preview.lower().find(query.lower())
        out["query_match"] = preview[max(0, pos - 80) : pos + 200] if pos >= 0 else None
    out["preview"] = preview[:3000]
    return out


# Pure-Python IFC4 STEP placement & AABB clearance/clash helpers (zero ifcopenshell).
_IFC_STRUCT_TYPES = frozenset({
    "IFCBEAM", "IFCCOLUMN", "IFCWALL", "IFCWALLSTANDARDCASE",
    "IFCSLAB", "IFCFOOTING", "IFCROOF",
})
_IFC_MEP_TYPES = frozenset({
    "IFCPIPESEGMENT", "IFCPIPEFITTING", "IFCDUCTSEGMENT", "IFCDUCTFITTING",
    "IFCCABLESEGMENT", "IFCCABLECARRIERSEGMENT", "IFCFLOWTERMINAL",
    "IFCPUMP", "IFCFAN", "IFCCHILLER", "IFCBOILER",
})
_IFC_CLASH_TYPES = _IFC_STRUCT_TYPES | _IFC_MEP_TYPES | frozenset({"IFCBUILDINGELEMENTPROXY"})
_IFC_ENTITY_LINE_RE = re.compile(r"#(\d+)\s*=\s*([A-Z0-9_]+)\s*\((.*)\)\s*;", re.DOTALL)


def _split_step_args(arg_str: str) -> list[str]:
    """Split top-level STEP argument list respecting nested parens and quotes."""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_str = False
    i = 0
    n = len(arg_str)
    while i < n:
        ch = arg_str[i]
        if in_str:
            cur.append(ch)
            if ch == "'":
                if i + 1 < n and arg_str[i + 1] == "'":
                    cur.append("'")
                    i += 1
                else:
                    in_str = False
        else:
            if ch == "'":
                in_str = True
                cur.append(ch)
            elif ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                depth = max(0, depth - 1)
                cur.append(ch)
            elif ch == "," and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail or parts:
        parts.append(tail)
    return parts


def _parse_step_ref(token: str) -> int | None:
    m = re.fullmatch(r"#(\d+)", token.strip())
    return int(m.group(1)) if m else None


def _parse_step_refs(token: str) -> list[int]:
    return [int(x) for x in re.findall(r"#(\d+)", token)]


def _parse_step_float(token: str, default: float = 0.0) -> float:
    t = token.strip()
    if not t or t in ("$", "*"):
        return default
    try:
        v = float(t)
        return v if math.isfinite(v) else default
    except ValueError:
        return default


def _parse_step_str(token: str) -> str:
    t = token.strip()
    if len(t) >= 2 and t[0] == "'" and t[-1] == "'":
        return t[1:-1].replace("''", "'")
    return ""


def _parse_step_tuple_floats(token: str) -> list[float]:
    t = token.strip()
    if t.startswith("(") and t.endswith(")"):
        t = t[1:-1]
    out: list[float] = []
    for p in _split_step_args(t):
        out.append(_parse_step_float(p, 0.0))
    return out


def _vec_norm(v: tuple[float, float, float]) -> tuple[float, float, float]:
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if n < 1e-12:
        return (0.0, 0.0, 0.0)
    return (v[0] / n, v[1] / n, v[2] / n)


def _vec_cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _mat_mul_3(a: tuple[tuple[float, ...], ...], b: tuple[tuple[float, ...], ...]) -> tuple[tuple[float, ...], ...]:
    return tuple(
        tuple(sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3))
        for i in range(3)
    )


def _mat_vec_3(m: tuple[tuple[float, ...], ...], v: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


def _compose_tf(
    parent_o: tuple[float, float, float],
    parent_r: tuple[tuple[float, ...], ...],
    local_o: tuple[float, float, float],
    local_r: tuple[tuple[float, ...], ...],
) -> tuple[tuple[float, float, float], tuple[tuple[float, ...], ...]]:
    ro = _mat_vec_3(parent_r, local_o)
    return (parent_o[0] + ro[0], parent_o[1] + ro[1], parent_o[2] + ro[2]), _mat_mul_3(parent_r, local_r)


_IDENTITY_R: tuple[tuple[float, ...], ...] = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))


def _basis_from_axis_ref(
    axis: tuple[float, float, float] | None,
    ref_dir: tuple[float, float, float] | None,
) -> tuple[tuple[float, ...], ...]:
    if axis is None and ref_dir is None:
        return _IDENTITY_R
    z = _vec_norm(axis) if axis is not None else (0.0, 0.0, 1.0)
    if z == (0.0, 0.0, 0.0):
        z = (0.0, 0.0, 1.0)
    if ref_dir is not None:
        d = _vec_norm(ref_dir)
        dot = d[0] * z[0] + d[1] * z[1] + d[2] * z[2]
        x = _vec_norm((d[0] - dot * z[0], d[1] - dot * z[1], d[2] - dot * z[2]))
    else:
        x = (0.0, 0.0, 0.0)
    if x == (0.0, 0.0, 0.0):
        up = (1.0, 0.0, 0.0) if abs(z[0]) < 0.9 else (0.0, 1.0, 0.0)
        x = _vec_norm(_vec_cross(up, z))
    y = _vec_norm(_vec_cross(z, x))
    return (
        (x[0], y[0], z[0]),
        (x[1], y[1], z[1]),
        (x[2], y[2], z[2]),
    )


def _detect_ifc_length_scale(entities: dict[int, tuple[str, list[str]]]) -> tuple[float, str]:
    """Return (scale_to_meters, unit_label) from IFCSIUNIT / IFCCONVERSIONBASEDUNIT."""
    si_prefix_map = {
        ".EXA.": 1e18, ".PETA.": 1e15, ".TERA.": 1e12, ".GIGA.": 1e9, ".MEGA.": 1e6,
        ".KILO.": 1e3, ".HECTO.": 1e2, ".DECA.": 10.0, ".DECI.": 0.1, ".CENTI.": 0.01,
        ".MILLI.": 0.001, ".MICRO.": 1e-6, ".NANO.": 1e-9,
    }
    conv_name_map = {
        "FOOT": (0.3048, "foot"),
        "FEET": (0.3048, "foot"),
        "INCH": (0.0254, "inch"),
        "INCHES": (0.0254, "inch"),
        "YARD": (0.9144, "yard"),
        "MILLIMETRE": (0.001, "mm"),
        "MILLIMETER": (0.001, "mm"),
        "CENTIMETRE": (0.01, "cm"),
        "CENTIMETER": (0.01, "cm"),
    }
    # Check IFCCONVERSIONBASEDUNIT for length first (overrides SI base when present in assignment).
    assigned_refs: set[int] = set()
    for etype, args in entities.values():
        if etype == "IFCUNITASSIGNMENT" and args:
            assigned_refs.update(_parse_step_refs(args[0]))
    search_ids = assigned_refs if assigned_refs else set(entities.keys())
    for eid in search_ids:
        ent = entities.get(eid)
        if not ent:
            continue
        etype, args = ent
        if etype == "IFCCONVERSIONBASEDUNIT" and len(args) >= 4 and "LENGTHUNIT" in args[1].upper():
            uname = _parse_step_str(args[2]).upper()
            if uname in conv_name_map:
                return conv_name_map[uname]
            cf_ref = _parse_step_ref(args[3])
            if cf_ref and cf_ref in entities and entities[cf_ref][0] == "IFCMEASUREWITHUNIT":
                m_args = entities[cf_ref][1]
                num_m = re.search(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", m_args[0]) if m_args else None
                u_ref = _parse_step_ref(m_args[1]) if len(m_args) >= 2 else None
                base_scale = 1.0
                if u_ref and u_ref in entities and entities[u_ref][0] == "IFCSIUNIT":
                    ua = entities[u_ref][1]
                    if len(ua) >= 3:
                        base_scale = si_prefix_map.get(ua[2].upper(), 1.0)
                if num_m:
                    return float(num_m.group(0)) * base_scale, uname or "converted_length"
    for eid in search_ids:
        ent = entities.get(eid)
        if not ent:
            continue
        etype, args = ent
        if etype == "IFCSIUNIT" and len(args) >= 4 and "LENGTHUNIT" in args[1].upper() and "METRE" in args[3].upper():
            pref = args[2].upper().strip()
            scale = si_prefix_map.get(pref, 1.0)
            label = f"{pref.strip('.').lower()}metre" if pref in si_prefix_map else "metre"
            return scale, label
    return 1.0, "metre (assumed default)"


def _aabb_clearance_m(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """Signed 3D AABB clearance: negative = overlap/penetration depth, >=0 = separation distance."""
    gx = max(a[0] - b[3], b[0] - a[3])
    gy = max(a[1] - b[4], b[1] - a[4])
    gz = max(a[2] - b[5], b[2] - a[5])
    if gx < 0.0 and gy < 0.0 and gz < 0.0:
        return max(gx, gy, gz)
    dx = max(0.0, gx)
    dy = max(0.0, gy)
    dz = max(0.0, gz)
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def inspect_ifc_clash_bytes(
    data: bytes,
    *,
    min_clearance_m: float = 0.0,
    query: str | None = None,
    max_elements: int = 500,
    max_pairs: int = 50_000,
) -> dict[str, Any]:
    """Pure-Python IFC4 spatial placement, AABB, and pairwise 3D clearance/clash checker."""
    text = data.decode("utf-8", errors="replace")
    has_start = "ISO-10303-21;" in text[:2048]
    has_end = "END-ISO-10303-21;" in text[-4096:]
    schema_m = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", text)

    # Parse STEP entities line/statement-wise cleanly.
    entities: dict[int, tuple[str, list[str]]] = {}
    data_start = text.find("DATA;")
    body = text[data_start + 5 :] if data_start >= 0 else text
    data_end = body.find("ENDSEC;")
    if data_end >= 0:
        body = body[:data_end]
    for stmt in body.split(";"):
        stmt = stmt.strip()
        if not stmt.startswith("#"):
            continue
        m = _IFC_ENTITY_LINE_RE.match(stmt + ";")
        if not m:
            continue
        eid = int(m.group(1))
        entities[eid] = (m.group(2).upper(), _split_step_args(m.group(3)))

    length_scale, length_unit = _detect_ifc_length_scale(entities)
    cycle_warnings: list[str] = []

    def _get_point(ref_id: int | None) -> tuple[float, float, float] | None:
        if ref_id is None or ref_id not in entities:
            return None
        et, ea = entities[ref_id]
        if et != "IFCCARTESIANPOINT" or not ea:
            return None
        coords = _parse_step_tuple_floats(ea[0])
        if not coords:
            return None
        return (
            coords[0] if len(coords) > 0 else 0.0,
            coords[1] if len(coords) > 1 else 0.0,
            coords[2] if len(coords) > 2 else 0.0,
        )

    def _get_dir(ref_id: int | None) -> tuple[float, float, float] | None:
        if ref_id is None or ref_id not in entities:
            return None
        et, ea = entities[ref_id]
        if et != "IFCDIRECTION" or not ea:
            return None
        coords = _parse_step_tuple_floats(ea[0])
        if len(coords) < 2:
            return None
        return (coords[0], coords[1], coords[2] if len(coords) > 2 else 0.0)

    def _get_axis2(ref_id: int | None) -> tuple[tuple[float, float, float], tuple[tuple[float, ...], ...]]:
        if ref_id is None or ref_id not in entities:
            return (0.0, 0.0, 0.0), _IDENTITY_R
        et, ea = entities[ref_id]
        if et == "IFCAXIS2PLACEMENT3D":
            loc = _get_point(_parse_step_ref(ea[0])) if len(ea) >= 1 else None
            axis = _get_dir(_parse_step_ref(ea[1])) if len(ea) >= 2 else None
            refd = _get_dir(_parse_step_ref(ea[2])) if len(ea) >= 3 else None
            return (loc or (0.0, 0.0, 0.0)), _basis_from_axis_ref(axis, refd)
        if et == "IFCAXIS2PLACEMENT2D":
            loc = _get_point(_parse_step_ref(ea[0])) if len(ea) >= 1 else None
            refd = _get_dir(_parse_step_ref(ea[1])) if len(ea) >= 2 else None
            return (loc or (0.0, 0.0, 0.0)), _basis_from_axis_ref((0.0, 0.0, 1.0), refd)
        return (0.0, 0.0, 0.0), _IDENTITY_R

    def _resolve_placement(pid: int | None) -> tuple[tuple[float, float, float], tuple[tuple[float, ...], ...]]:
        chain: list[int] = []
        visited: set[int] = set()
        cur = pid
        while cur is not None and cur in entities:
            if cur in visited:
                cycle_warnings.append(f"Cycle detected in IFCLOCALPLACEMENT at #{cur}.")
                break
            if len(chain) >= 32:
                cycle_warnings.append(f"IFCLOCALPLACEMENT chain exceeded max depth 32 at #{cur}.")
                break
            visited.add(cur)
            et, ea = entities[cur]
            if et != "IFCLOCALPLACEMENT":
                break
            chain.append(cur)
            cur = _parse_step_ref(ea[0]) if len(ea) >= 1 else None
        origin = (0.0, 0.0, 0.0)
        rot = _IDENTITY_R
        for node_id in reversed(chain):
            _, ea = entities[node_id]
            rel_ref = _parse_step_ref(ea[1]) if len(ea) >= 2 else None
            lo, lr = _get_axis2(rel_ref)
            origin, rot = _compose_tf(origin, rot, lo, lr)
        return origin, rot

    def _extract_profile_xy_bounds(prof_ref: int | None) -> tuple[float, float, float, float] | None:
        if prof_ref is None or prof_ref not in entities:
            return None
        et, ea = entities[prof_ref]
        if et in ("IFCRECTANGLEPROFILEDEF", "IFCRECTANGLEHOLLOWPROFILEDEF") and len(ea) >= 5:
            pos_o, _ = _get_axis2(_parse_step_ref(ea[2]))
            hx = 0.5 * abs(_parse_step_float(ea[3]))
            hy = 0.5 * abs(_parse_step_float(ea[4]))
            return (pos_o[0] - hx, pos_o[1] - hy, pos_o[0] + hx, pos_o[1] + hy)
        if et in ("IFCCIRCLEPROFILEDEF", "IFCCIRCLEHOLLOWPROFILEDEF") and len(ea) >= 4:
            pos_o, _ = _get_axis2(_parse_step_ref(ea[2]))
            rad = abs(_parse_step_float(ea[3]))
            return (pos_o[0] - rad, pos_o[1] - rad, pos_o[0] + rad, pos_o[1] + rad)
        if et == "IFCISHAPEPROFILEDEF" and len(ea) >= 5:
            pos_o, _ = _get_axis2(_parse_step_ref(ea[2]))
            hx = 0.5 * abs(_parse_step_float(ea[3]))
            hy = 0.5 * abs(_parse_step_float(ea[4]))
            return (pos_o[0] - hx, pos_o[1] - hy, pos_o[0] + hx, pos_o[1] + hy)
        if et == "IFCARBITRARYCLOSEDPROFILEDEF" and len(ea) >= 3:
            curve_ref = _parse_step_ref(ea[2])
            if curve_ref and curve_ref in entities:
                cet, cea = entities[curve_ref]
                pts: list[tuple[float, float, float]] = []
                if cet == "IFCPOLYLINE" and cea:
                    for pref in _parse_step_refs(cea[0]):
                        pt = _get_point(pref)
                        if pt:
                            pts.append(pt)
                if pts:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    return (min(xs), min(ys), max(xs), max(ys))
        return None

    def _item_world_aabb(
        item_id: int,
        wo: tuple[float, float, float],
        wr: tuple[tuple[float, ...], ...],
    ) -> tuple[float, float, float, float, float, float] | None:
        ent = entities.get(item_id)
        if not ent:
            return None
        et, ea = ent
        corners: list[tuple[float, float, float]] = []
        if et == "IFCEXTRUDEDAREASOLID" and len(ea) >= 4:
            prof = _extract_profile_xy_bounds(_parse_step_ref(ea[0]))
            if prof is None:
                return None
            so, sr = _get_axis2(_parse_step_ref(ea[1]))
            ext_d = _get_dir(_parse_step_ref(ea[2])) or (0.0, 0.0, 1.0)
            depth = _parse_step_float(ea[3], 0.0)
            dx, dy, dz = ext_d[0] * depth, ext_d[1] * depth, ext_d[2] * depth
            to, tr = _compose_tf(wo, wr, so, sr)
            x0, y0, x1, y1 = prof
            for lx in (x0, x1):
                for ly in (y0, y1):
                    for mult in (0.0, 1.0):
                        lp = (lx + mult * dx, ly + mult * dy, mult * dz)
                        wp = _mat_vec_3(tr, lp)
                        corners.append(((to[0] + wp[0]) * length_scale, (to[1] + wp[1]) * length_scale, (to[2] + wp[2]) * length_scale))
        elif et == "IFCBOUNDINGBOX" and len(ea) >= 4:
            c0 = _get_point(_parse_step_ref(ea[0])) or (0.0, 0.0, 0.0)
            bx = _parse_step_float(ea[1])
            by = _parse_step_float(ea[2])
            bz = _parse_step_float(ea[3])
            for lx in (c0[0], c0[0] + bx):
                for ly in (c0[1], c0[1] + by):
                    for lz in (c0[2], c0[2] + bz):
                        wp = _mat_vec_3(wr, (lx, ly, lz))
                        corners.append(((wo[0] + wp[0]) * length_scale, (wo[1] + wp[1]) * length_scale, (wo[2] + wp[2]) * length_scale))
        elif et == "IFCSWEPTDISKSOLID" and len(ea) >= 2:
            c_ref = _parse_step_ref(ea[0])
            rad = abs(_parse_step_float(ea[1]))
            if c_ref and c_ref in entities and entities[c_ref][0] == "IFCPOLYLINE":
                for pref in _parse_step_refs(entities[c_ref][1][0]):
                    pt = _get_point(pref)
                    if pt:
                        wp = _mat_vec_3(wr, pt)
                        wx, wy, wz = wo[0] + wp[0], wo[1] + wp[1], wo[2] + wp[2]
                        corners.append(((wx - rad) * length_scale, (wy - rad) * length_scale, (wz - rad) * length_scale))
                        corners.append(((wx + rad) * length_scale, (wy + rad) * length_scale, (wz + rad) * length_scale))
        if not corners:
            return None
        xs = [c[0] for c in corners]
        ys = [c[1] for c in corners]
        zs = [c[2] for c in corners]
        return (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs))

    elements: list[dict[str, Any]] = []
    q_low = query.lower() if query else None
    elem_total = 0
    for eid, (etype, ea) in entities.items():
        if etype not in _IFC_CLASH_TYPES:
            continue
        elem_total += 1
        if len(elements) >= max_elements:
            continue
        name = _parse_step_str(ea[2]) if len(ea) >= 3 else ""
        if not name:
            name = f"{etype}_{eid}"
        if q_low and (q_low not in etype.lower() and q_low not in name.lower()):
            continue
        # Standard IFC4 IfcProduct layout: (GlobalId, OwnerHistory, Name, Description, ObjectType, ObjectPlacement, Representation, Tag)
        pl_ref = _parse_step_ref(ea[5]) if len(ea) >= 6 else None
        rep_ref = _parse_step_ref(ea[6]) if len(ea) >= 7 else None
        wo, wr = _resolve_placement(pl_ref)
        aabb: tuple[float, float, float, float, float, float] | None = None
        if rep_ref and rep_ref in entities and entities[rep_ref][0] == "IFCPRODUCTDEFINITIONSHAPE":
            pds_args = entities[rep_ref][1]
            if len(pds_args) >= 3:
                for sr_id in _parse_step_refs(pds_args[2]):
                    sr_ent = entities.get(sr_id)
                    if not sr_ent or sr_ent[0] != "IFCSHAPEREPRESENTATION" or len(sr_ent[1]) < 4:
                        continue
                    for item_id in _parse_step_refs(sr_ent[1][3]):
                        ib = _item_world_aabb(item_id, wo, wr)
                        if ib is not None:
                            if aabb is None:
                                aabb = ib
                            else:
                                aabb = (
                                    min(aabb[0], ib[0]), min(aabb[1], ib[1]), min(aabb[2], ib[2]),
                                    max(aabb[3], ib[3]), max(aabb[4], ib[4]), max(aabb[5], ib[5]),
                                )
        if aabb is None:
            continue
        discipline = "struct" if etype in _IFC_STRUCT_TYPES else ("mep" if etype in _IFC_MEP_TYPES else "other")
        elements.append({
            "id": f"#{eid}",
            "type": etype,
            "name": name[:80],
            "discipline": discipline,
            "bbox_m": [round(v, 4) for v in aabb],
            "_bbox": aabb,
        })

    # Prioritize cross-discipline pairs first, then same-discipline, up to max_pairs.
    pair_indices: list[tuple[int, int]] = []
    same_indices: list[tuple[int, int]] = []
    ne = len(elements)
    for i in range(ne):
        for j in range(i + 1, ne):
            if elements[i]["discipline"] != elements[j]["discipline"]:
                pair_indices.append((i, j))
            else:
                same_indices.append((i, j))
    ordered_pairs = (pair_indices + same_indices)[:max_pairs]

    clashes: list[dict[str, Any]] = []
    clearance_violations: list[dict[str, Any]] = []
    min_found: float | None = None
    for i, j in ordered_pairs:
        a = elements[i]
        b = elements[j]
        clr = _aabb_clearance_m(a["_bbox"], b["_bbox"])
        if min_found is None or clr < min_found:
            min_found = clr
        if clr < -1e-6:
            clashes.append({
                "a": f"{a['id']} {a['name']} ({a['type']})",
                "b": f"{b['id']} {b['name']} ({b['type']})",
                "clearance_m": round(clr, 4),
                "penetration_m": round(-clr, 4),
                "severity": "clash",
            })
        elif clr < float(min_clearance_m) - 1e-6:
            clearance_violations.append({
                "a": f"{a['id']} {a['name']} ({a['type']})",
                "b": f"{b['id']} {b['name']} ({b['type']})",
                "clearance_m": round(clr, 4),
                "required_m": round(float(min_clearance_m), 4),
                "deficit_m": round(float(min_clearance_m) - clr, 4),
                "severity": "clearance_violation",
            })

    clashes.sort(key=lambda c: c["clearance_m"])
    clearance_violations.sort(key=lambda c: c["clearance_m"])
    clean_elements = [{k: v for k, v in el.items() if k != "_bbox"} for el in elements[:40]]

    return {
        "ok": True,
        "format": "ifc",
        "mode": "ifc_clash",
        "has_step_header": has_start,
        "has_step_end": has_end,
        "file_schema": schema_m.group(1) if schema_m else None,
        "length_unit": length_unit,
        "length_scale_to_m": length_scale,
        "element_total": elem_total,
        "elements_with_bbox": len(elements),
        "pairs_checked": len(ordered_pairs),
        "min_clearance_required_m": float(min_clearance_m),
        "min_clearance_found_m": round(min_found, 4) if min_found is not None else None,
        "clash_count": len(clashes),
        "clearance_violation_count": len(clearance_violations),
        "all_clear": (len(clashes) == 0 and len(clearance_violations) == 0),
        "clashes": clashes[:30],
        "clearance_violations": clearance_violations[:30],
        "elements_sample": clean_elements,
        "cycle_warnings": cycle_warnings[:10],
    }


def inspect_ifc_bytes(data: bytes, query: str | None = None) -> dict[str, Any]:
    """Pure-Python STEP/IFC summary extractor (no ifcopenshell required)."""
    text = data.decode("utf-8", errors="replace")
    has_start = "ISO-10303-21;" in text[:2048]
    has_end = "END-ISO-10303-21;" in text[-4096:]
    schema_m = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", text)
    name_m = re.search(r"FILE_NAME\s*\(\s*'([^']*)'", text)
    entity_re = re.compile(r"^#\d+\s*=\s*([A-Z0-9_]+)\s*\(", re.MULTILINE)
    counts = Counter(entity_re.findall(text))
    key_counts = {k: v for k, v in counts.items() if k in _IFC_KEY_TYPES}
    q_hits: list[str] = []
    if query:
        ql = query.lower()
        for line in text.splitlines():
            if ql in line.lower():
                q_hits.append(line.strip()[:200])
                if len(q_hits) >= 25:
                    break
    return {
        "ok": True,
        "format": "ifc",
        "has_step_header": has_start,
        "has_step_end": has_end,
        "file_schema": schema_m.group(1) if schema_m else None,
        "file_name": name_m.group(1) if name_m else None,
        "entity_total": sum(counts.values()),
        "key_engineering_entities": key_counts,
        "top_entities": dict(counts.most_common(30)),
        "query_hits": q_hits if query else [],
    }


def inspect_zip_bytes(
    data: bytes,
    member: str | None = None,
    query: str | None = None,
    *,
    mode: str = "summary",
    min_clearance_m: float = 0.0,
) -> dict[str, Any]:
    """Inspect ZIP archive listing, CRC integrity, and optionally one nested member."""
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        infos = zf.infolist()
        members = [
            {
                "name": i.filename,
                "size": i.file_size,
                "compressed_size": i.compress_size,
            }
            for i in infos[:100]
        ]
        bad_member = zf.testzip() if sum(i.file_size for i in infos) <= 50_000_000 else None
        out: dict[str, Any] = {
            "ok": True,
            "format": "zip",
            "member_count": len(infos),
            "total_uncompressed_bytes": sum(i.file_size for i in infos),
            "corrupt_member": bad_member,
            "members": members,
        }
        if member:
            if member not in zf.namelist():
                out["member_inspection"] = {"ok": False, "error": f"Member {member!r} not in zip."}
            else:
                m_info = zf.getinfo(member)
                if m_info.file_size > MAX_READ_BYTES:
                    out["member_inspection"] = {"ok": False, "error": f"Member exceeds 10 MB ({m_info.file_size} bytes)."}
                else:
                    m_data = zf.read(member)
                    out["member_inspection"] = inspect_bytes_by_ext(
                        m_data,
                        member,
                        mode=mode,
                        min_clearance_m=min_clearance_m,
                        query=query,
                    )
        return out


def inspect_text_bytes(data: bytes, query: str | None = None, max_lines: int = 80) -> dict[str, Any]:
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    hits: list[dict[str, Any]] = []
    if query:
        ql = query.lower()
        for idx, line in enumerate(lines, start=1):
            if ql in line.lower():
                hits.append({"line": idx, "text": line[:200]})
                if len(hits) >= 30:
                    break
    return {
        "ok": True,
        "format": "text",
        "line_count": len(lines),
        "char_count": len(text),
        "preview": "\n".join(lines[:max_lines])[:4000],
        "query_hits": hits if query else [],
    }


def inspect_bytes_by_ext(
    data: bytes,
    filename: str,
    *,
    mode: str = "summary",
    min_clearance_m: float = 0.0,
    query: str | None = None,
    page_range: str | None = None,
    start_page: int | None = None,
    end_page: int | None = None,
    context_chars: int = 140,
    max_hits: int = 40,
    sheet: str | None = None,
    member: str | None = None,
    max_rows: int = 25,
) -> dict[str, Any]:
    """Dispatch raw bytes to the format-specific bounded extractor."""
    ext = posixpath.splitext(filename.replace("\\", "/"))[1].lower()
    if ext == ".dxf":
        if str(mode).strip().lower() == "dxf_takeoff":
            return inspect_dxf_takeoff_bytes(data, query=query)
        return inspect_dxf_bytes(data, query=query)
    if ext == ".pdf":
        return inspect_pdf_bytes(
            data,
            query=query,
            page_range=page_range,
            start_page=start_page,
            end_page=end_page,
            context_chars=context_chars,
            max_hits=max_hits,
        )
    if ext in (".xlsx", ".xlsm"):
        return inspect_xlsx_bytes(data, sheet=sheet, max_rows=max_rows, query=query)
    if ext == ".csv":
        return inspect_csv_bytes(data, delimiter=",", max_rows=max_rows, query=query)
    if ext == ".tsv":
        return inspect_csv_bytes(data, delimiter="\t", max_rows=max_rows, query=query)
    if ext == ".json":
        return inspect_json_bytes(data, query=query)
    if ext in (".yaml", ".yml"):
        return inspect_yaml_bytes(data, query=query)
    if ext == ".ifc":
        if str(mode).strip().lower() == "ifc_clash":
            return inspect_ifc_clash_bytes(data, min_clearance_m=min_clearance_m, query=query)
        return inspect_ifc_bytes(data, query=query)
    if ext == ".zip":
        return inspect_zip_bytes(data, member=member, query=query, mode=mode, min_clearance_m=min_clearance_m)
    return inspect_text_bytes(data, query=query)


async def run_cad_inspect(args: dict[str, Any], session: Any, cache_dir: pathlib.Path | None) -> dict[str, Any]:
    """Execute a `cad_inspect` tool call."""
    path = str(args.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "cad_inspect requires path."}
    refresh = bool(args.get("refresh", False))
    fetched = await fetch_task_file(path, session, cache_dir, bypass_cache=refresh)
    if not fetched.get("ok"):
        if fetched.get("oversized") and session is not None:
            return await inspect_oversized_via_exec(path, session)
        return {"ok": False, "path": path, "error": fetched.get("error", "Failed to fetch file.")}
    try:
        res = inspect_bytes_by_ext(
            fetched["data"],
            fetched["path"],
            mode=str(args.get("mode") or "summary"),
            min_clearance_m=float(args.get("min_clearance_m", 0.0)),
            query=args.get("query"),
            page_range=args.get("page_range"),
            start_page=args.get("start_page"),
            end_page=args.get("end_page"),
            context_chars=int(args.get("context_chars", 140)),
            max_hits=int(args.get("max_hits", 40)),
            sheet=args.get("sheet"),
            member=args.get("member"),
            max_rows=int(args.get("max_rows", 25)),
        )
        res["path"] = fetched["path"]
        res["size_bytes"] = fetched["size"]
        res["source"] = fetched["source"]
        return res
    except Exception as exc:
        return {"ok": False, "path": fetched["path"], "error": f"{type(exc).__name__}: {exc}"}
