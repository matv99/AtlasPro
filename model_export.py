from __future__ import annotations

import math
import pathlib
import csv
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any
from statistics import pstdev


DEFAULT_FLOOR_HEIGHT_M = 3.0


@dataclass
class ModelFeature:
    kind: str
    coords_xy: list[tuple[float, float]]
    props: dict[str, Any]
    height_m: float = 0.0
    height_source: str = "fallback"
    width_m: float = 0.0


@dataclass
class ModelData:
    utm_epsg: int
    center_xy: tuple[float, float]
    bounds_xy: tuple[float, float, float, float]
    roads: list[ModelFeature]
    railways: list[ModelFeature]
    buildings: list[ModelFeature]
    property_boundaries: list[ModelFeature] = field(default_factory=list)


def _parse_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().lower()
    if not s:
        return None
    for token in ("metres", "meters", "metre", "meter", "m"):
        s = s.replace(token, "")
    s = s.replace(",", ".").strip()
    if not s:
        return None
    # Keep first numeric token for values such as "12.3 (est)".
    if not any(ch.isdigit() for ch in s):
        return None
    keep = "".join(ch for ch in s if ch.isdigit() or ch in ".-+")
    if not keep:
        return None
    try:
        return float(keep)
    except Exception:
        return None


def _norm_key(key: Any) -> str:
    return "".join(ch for ch in str(key or "").lower() if ch.isalnum())


def _get_prop(props: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in props:
            return props.get(k)
    wanted = {_norm_key(k) for k in keys}
    for pk, pv in props.items():
        if _norm_key(pk) in wanted:
            return pv
    return None


def _text_or_empty(value: Any) -> str:
    t = str(value or "").strip()
    return t


def _first_text(props: dict[str, Any], *keys: str) -> str:
    for k in keys:
        v = _text_or_empty(_get_prop(props, k))
        if v:
            return v
    return ""


def _extract_height_m(props: dict[str, Any], floor_height_m: float) -> tuple[float, str]:
    height_keys = (
        "_atlas_height_m",
        "height_relativemax_m",
        "height_relativeroofbase_m",
        "height_absolutemax_m",
        "relativeheightmaximum",
        "relativeheightroofbase",
        "absoluteheightmaximum",
        "RelHMax",
        "RelH2",
        "AbsHMax",
        "AbsH2",
        "rel_h_max",
        "relhmax",
        "relh2",
        "AbsHMax",
        "abs_h_max",
        "abshmax",
        "hmax",
        "zmax",
        "height",
        "height_m",
        "building_height",
        "buildingheight",
        "max_height",
        "heightmax",
    )
    for k in height_keys:
        v = _parse_number(_get_prop(props, k))
        if v is not None and v > 0.2:
            return (max(1.5, float(v)), f"attr:{k}")

    # Broader fallback for provider-specific keys where "height" appears but naming varies.
    fallback_candidates: list[tuple[int, str, float]] = []
    for pk, pv in (props or {}).items():
        nk = _norm_key(pk)
        if "height" not in nk and "relh" not in nk and nk not in {"hmax", "zmax"}:
            continue
        if "min" in nk:
            continue
        v = _parse_number(pv)
        if v is None or v <= 0.2:
            continue
        score = 0
        if "max" in nk or nk in {"hmax", "zmax"}:
            score += 2
        if "relh" in nk:
            score += 2
        if "height" in nk:
            score += 1
        fallback_candidates.append((score, str(pk), float(v)))
    if fallback_candidates:
        fallback_candidates.sort(key=lambda t: (-t[0], -t[2], t[1]))
        _, key_name, h = fallback_candidates[0]
        return (max(1.5, h), f"attr:{key_name}")

    levels_keys = ("building:levels", "building_levels", "buildinglevels", "levels", "storeys", "stories", "floors")
    for k in levels_keys:
        lv = _parse_number(_get_prop(props, k))
        if lv is not None and lv > 0:
            return (max(1.5, float(lv) * float(floor_height_m)), f"levels:{k}")
    # Unknown height: default to a single-storey proxy (3 m).
    return (3.0, "fallback:single_storey_default")


def _extract_road_width_m(props: dict[str, Any]) -> float:
    for k in ("width", "road_width", "carriageway_width", "lane_width"):
        v = _parse_number(_get_prop(props, k))
        if v is not None and v > 0.4:
            return min(40.0, max(2.0, float(v)))

    cls = str(_get_prop(props, "highway", "class", "road_classification", "roadClassification") or "").lower()
    if any(x in cls for x in ("motorway", "trunk")):
        return 24.0
    if "primary" in cls:
        return 14.0
    if "secondary" in cls:
        return 11.0
    if "tertiary" in cls:
        return 9.0
    if any(x in cls for x in ("residential", "unclassified")):
        return 7.0
    if any(x in cls for x in ("service", "living_street")):
        return 5.5
    if any(x in cls for x in ("track", "path", "footway", "cycleway", "bridleway", "pedestrian")):
        return 3.0
    return 7.5


def _extract_road_name(props: dict[str, Any]) -> str:
    return _first_text(
        props,
        "name",
        "name1",
        "road_name",
        "roadname",
        "street_name",
        "street",
        "route_name",
        "ref",
        "number",
    )


def _extract_rail_name(props: dict[str, Any]) -> str:
    return _first_text(
        props,
        "name",
        "name1",
        "line_name",
        "railway_name",
        "route_name",
        "ref",
    )


def _extract_building_road_name(props: dict[str, Any]) -> str:
    return _first_text(
        props,
        "road",
        "street",
        "street_name",
        "thoroughfare",
        "addr:street",
    )


def _extract_building_number(props: dict[str, Any]) -> str:
    return _first_text(
        props,
        "house_number",
        "housenumber",
        "number",
        "no",
        "addr:housenumber",
        "pao",
        "paon",
    )


def _extract_building_name(props: dict[str, Any]) -> str:
    return _first_text(
        props,
        "building",
        "building_name",
        "house_name",
        "name",
        "saon",
    )


def _height_quality_rank(props: dict[str, Any], floor_height_m: float) -> int:
    _, src = _extract_height_m(props, floor_height_m)
    if src.startswith("attr:"):
        return 2
    if src.startswith("levels:"):
        return 1
    return 0


def _height_source_rank(src: str) -> int:
    s = str(src or "")
    if s.startswith("attr:"):
        return 2
    if s.startswith("levels:"):
        return 1
    return 0


def _merge_props_prefer_informative(a: dict[str, Any], b: dict[str, Any], floor_height_m: float) -> dict[str, Any]:
    qa = _height_quality_rank(a, floor_height_m)
    qb = _height_quality_rank(b, floor_height_m)
    if qb > qa:
        base, other = dict(b), dict(a)
    elif qa > qb:
        base, other = dict(a), dict(b)
    else:
        # Keep richer prop dictionary when quality is tied.
        if len(b) > len(a):
            base, other = dict(b), dict(a)
        else:
            base, other = dict(a), dict(b)
    # Fill missing keys from the other feature copy.
    for k, v in other.items():
        if k not in base or base.get(k) in (None, "", "null"):
            base[k] = v
    return base


def _merge_touching_buildings_same_height(
    buildings: list[ModelFeature],
    floor_height_m: float,
    height_quant_m: float = 0.05,
    should_cancel=None,
) -> list[ModelFeature]:
    if len(buildings) < 2:
        return buildings
    try:
        from shapely.geometry import Polygon, MultiPolygon  # type: ignore
        from shapely.ops import unary_union  # type: ignore
    except Exception:
        return buildings

    buckets: dict[int, list[ModelFeature]] = defaultdict(list)
    q = max(0.01, float(height_quant_m))
    for b in buildings:
        buckets[int(round(float(b.height_m) / q))].append(b)

    merged_out: list[ModelFeature] = []
    for bi, bucket in enumerate(buckets.values()):
        if callable(should_cancel) and (bi % 2 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        if len(bucket) == 1:
            merged_out.append(bucket[0])
            continue

        items: list[tuple[ModelFeature, Any, tuple[float, float, float, float]]] = []
        for fi, feat in enumerate(bucket):
            if callable(should_cancel) and (fi % 64 == 0) and should_cancel():
                raise RuntimeError("cancelled")
            if len(feat.coords_xy) < 3:
                continue
            try:
                poly = Polygon(feat.coords_xy)
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if poly.is_empty or poly.area <= 1e-9:
                    continue
                items.append((feat, poly, tuple(poly.bounds)))
            except Exception:
                continue

        if len(items) <= 1:
            merged_out.extend([f for f, _, _ in items] if items else bucket)
            continue

        unioned = unary_union([p for _, p, _ in items])
        geom_parts: list[Any] = []
        if isinstance(unioned, Polygon):
            geom_parts = [unioned]
        elif isinstance(unioned, MultiPolygon):
            geom_parts = list(unioned.geoms)
        else:
            merged_out.extend([f for f, _, _ in items])
            continue

        for gi, geom in enumerate(geom_parts):
            if callable(should_cancel) and (gi % 8 == 0) and should_cancel():
                raise RuntimeError("cancelled")
            if geom.is_empty or geom.area <= 1e-9:
                continue
            ring = [(float(x), float(y)) for x, y in list(geom.exterior.coords)[:-1]]
            ring = _simplify_ring_for_extrusion(ring)
            if len(ring) < 3:
                continue
            area_m2 = abs(_area2(ring)) * 0.5
            if area_m2 < 12.0:
                continue

            contributors: list[ModelFeature] = []
            gx0, gy0, gx1, gy1 = tuple(geom.bounds)
            for feat, poly, (px0, py0, px1, py1) in items:
                if px1 < gx0 or px0 > gx1 or py1 < gy0 or py0 > gy1:
                    continue
                try:
                    if poly.intersects(geom) or poly.touches(geom):
                        contributors.append(feat)
                except Exception:
                    continue
            if not contributors:
                contributors = [items[0][0]]

            best = max(contributors, key=lambda f: (_height_source_rank(f.height_source), len(f.props)))
            merged_props = dict(best.props)
            for feat in contributors:
                if feat is best:
                    continue
                merged_props = _merge_props_prefer_informative(merged_props, dict(feat.props), floor_height_m)

            merged_out.append(
                ModelFeature(
                    "building",
                    ring,
                    merged_props,
                    height_m=float(best.height_m),
                    height_source=str(best.height_source or "fallback"),
                )
            )
    return merged_out


def _utm_epsg_from_lon_lat(lon: float, lat: float) -> int:
    zone = int((lon + 180.0) // 6.0) + 1
    zone = max(1, min(60, zone))
    return 32600 + zone if lat >= 0 else 32700 + zone


def _make_transformer(epsg: int):
    try:
        from pyproj import Transformer  # type: ignore

        return Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    except Exception:
        return None


def _lonlat_to_utm(lon: float, lat: float, transformer) -> tuple[float, float]:
    if transformer is not None:
        x, y = transformer.transform(lon, lat)
        return float(x), float(y)

    # Fallback approximation if pyproj is unavailable.
    r = 6378137.0
    x = math.radians(lon) * r
    y = math.log(math.tan(math.pi / 4.0 + math.radians(lat) / 2.0)) * r
    return x, y


def _clean_line(coords: list[list[float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for pt in coords:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            continue
        x = float(pt[0])
        y = float(pt[1])
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        out.append((x, y))
    clean: list[tuple[float, float]] = []
    for p in out:
        if not clean or p != clean[-1]:
            clean.append(p)
    return clean


def _clean_ring(coords: list[list[float]]) -> list[tuple[float, float]]:
    out = _clean_line(coords)
    if len(out) >= 2 and out[0] == out[-1]:
        out.pop()
    return out


def _simplify_ring_for_extrusion(
    ring: list[tuple[float, float]],
    min_seg_m: float = 0.35,
    collinear_eps_m: float = 0.15,
) -> list[tuple[float, float]]:
    if len(ring) < 3:
        return ring

    # 1) Drop very short segments / jitter vertices.
    de_jittered: list[tuple[float, float]] = []
    for p in ring:
        if not de_jittered:
            de_jittered.append(p)
            continue
        x0, y0 = de_jittered[-1]
        x1, y1 = p
        if math.hypot(x1 - x0, y1 - y0) >= float(min_seg_m):
            de_jittered.append(p)
    if len(de_jittered) >= 2:
        x0, y0 = de_jittered[0]
        x1, y1 = de_jittered[-1]
        if math.hypot(x1 - x0, y1 - y0) < float(min_seg_m):
            de_jittered.pop()

    ring2 = de_jittered if len(de_jittered) >= 3 else ring

    # 2) Remove near-collinear vertices to avoid heavy roof triangulation.
    changed = True
    while changed and len(ring2) >= 4:
        changed = False
        out: list[tuple[float, float]] = []
        n = len(ring2)
        for i in range(n):
            a = ring2[(i - 1) % n]
            b = ring2[i]
            c = ring2[(i + 1) % n]
            ax, ay = a
            bx, by = b
            cx, cy = c
            abx, aby = bx - ax, by - ay
            acx, acy = cx - ax, cy - ay
            ab_len = math.hypot(abx, aby)
            ac_len = math.hypot(acx, acy)
            if ab_len < 1e-9 or ac_len < 1e-9:
                changed = True
                continue
            # Perpendicular distance of B to line AC.
            cross = abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax))
            dist = cross / max(1e-9, ac_len)
            if dist <= float(collinear_eps_m):
                changed = True
                continue
            out.append(b)
        if len(out) >= 3:
            ring2 = out
        else:
            break

    return ring2 if len(ring2) >= 3 else ring


def _clip_segment_to_rect(
    p0: tuple[float, float],
    p1: tuple[float, float],
    rect: tuple[float, float, float, float],
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    x_min, y_min, x_max, y_max = rect
    x0, y0 = p0
    x1, y1 = p1
    dx = x1 - x0
    dy = y1 - y0
    t0, t1 = 0.0, 1.0

    checks = (
        (-dx, x0 - x_min),
        (dx, x_max - x0),
        (-dy, y0 - y_min),
        (dy, y_max - y0),
    )
    for p, q in checks:
        if abs(p) < 1e-12:
            if q < 0:
                return None
            continue
        r = q / p
        if p < 0:
            if r > t1:
                return None
            if r > t0:
                t0 = r
        else:
            if r < t0:
                return None
            if r < t1:
                t1 = r
    a = (x0 + t0 * dx, y0 + t0 * dy)
    b = (x0 + t1 * dx, y0 + t1 * dy)
    return (a, b)


def _clip_polyline_to_rect(
    points: list[tuple[float, float]],
    rect: tuple[float, float, float, float],
) -> list[list[tuple[float, float]]]:
    if len(points) < 2:
        return []
    out: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    for i in range(len(points) - 1):
        seg = _clip_segment_to_rect(points[i], points[i + 1], rect)
        if seg is None:
            if len(cur) >= 2:
                out.append(cur)
            cur = []
            continue
        a, b = seg
        if not cur:
            cur = [a, b]
            continue
        if abs(cur[-1][0] - a[0]) < 1e-7 and abs(cur[-1][1] - a[1]) < 1e-7:
            cur.append(b)
        else:
            if len(cur) >= 2:
                out.append(cur)
            cur = [a, b]
    if len(cur) >= 2:
        out.append(cur)
    return out


def _clip_polygon_to_rect(
    ring: list[tuple[float, float]],
    rect: tuple[float, float, float, float],
) -> list[tuple[float, float]]:
    if len(ring) < 3:
        return []
    x_min, y_min, x_max, y_max = rect

    def clip_edge(
        poly: list[tuple[float, float]],
        inside,
        intersect,
    ) -> list[tuple[float, float]]:
        if not poly:
            return []
        out: list[tuple[float, float]] = []
        s = poly[-1]
        for e in poly:
            ein = inside(e)
            sin = inside(s)
            if ein:
                if not sin:
                    out.append(intersect(s, e))
                out.append(e)
            elif sin:
                out.append(intersect(s, e))
            s = e
        return out

    def inter_x(xc: float):
        def _f(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
            ax, ay = a
            bx, by = b
            if abs(bx - ax) < 1e-12:
                return (xc, ay)
            t = (xc - ax) / (bx - ax)
            return (xc, ay + t * (by - ay))
        return _f

    def inter_y(yc: float):
        def _f(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
            ax, ay = a
            bx, by = b
            if abs(by - ay) < 1e-12:
                return (ax, yc)
            t = (yc - ay) / (by - ay)
            return (ax + t * (bx - ax), yc)
        return _f

    poly = list(ring)
    poly = clip_edge(poly, lambda p: p[0] >= x_min, inter_x(x_min))
    poly = clip_edge(poly, lambda p: p[0] <= x_max, inter_x(x_max))
    poly = clip_edge(poly, lambda p: p[1] >= y_min, inter_y(y_min))
    poly = clip_edge(poly, lambda p: p[1] <= y_max, inter_y(y_max))
    if len(poly) < 3:
        return []

    clean: list[tuple[float, float]] = []
    for p in poly:
        if not clean or (abs(clean[-1][0] - p[0]) > 1e-7 or abs(clean[-1][1] - p[1]) > 1e-7):
            clean.append(p)
    if len(clean) >= 2 and abs(clean[0][0] - clean[-1][0]) < 1e-7 and abs(clean[0][1] - clean[-1][1]) < 1e-7:
        clean.pop()
    return clean if len(clean) >= 3 else []


def _area2(poly: list[tuple[float, float]]) -> float:
    a = 0.0
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        a += (x1 * y2) - (x2 * y1)
    return a


def _is_point_in_tri(px: float, py: float, ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> bool:
    v0x, v0y = cx - ax, cy - ay
    v1x, v1y = bx - ax, by - ay
    v2x, v2y = px - ax, py - ay
    dot00 = v0x * v0x + v0y * v0y
    dot01 = v0x * v1x + v0y * v1y
    dot02 = v0x * v2x + v0y * v2y
    dot11 = v1x * v1x + v1y * v1y
    dot12 = v1x * v2x + v1y * v2y
    den = dot00 * dot11 - dot01 * dot01
    if abs(den) < 1e-12:
        return False
    inv = 1.0 / den
    u = (dot11 * dot02 - dot01 * dot12) * inv
    v = (dot00 * dot12 - dot01 * dot02) * inv
    return (u >= 0.0) and (v >= 0.0) and (u + v <= 1.0)


def _triangulate_earclip(ring: list[tuple[float, float]]) -> list[tuple[int, int, int]]:
    n = len(ring)
    if n < 3:
        return []
    idx = list(range(n))
    ccw = _area2(ring) > 0
    out: list[tuple[int, int, int]] = []
    guard = 0
    while len(idx) > 3 and guard < n * n:
        guard += 1
        ear_found = False
        m = len(idx)
        for i in range(m):
            i0 = idx[(i - 1) % m]
            i1 = idx[i]
            i2 = idx[(i + 1) % m]
            ax, ay = ring[i0]
            bx, by = ring[i1]
            cx, cy = ring[i2]
            cross = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
            if ccw:
                if cross <= 1e-12:
                    continue
            elif cross >= -1e-12:
                continue
            hit = False
            for j in idx:
                if j in (i0, i1, i2):
                    continue
                px, py = ring[j]
                if _is_point_in_tri(px, py, ax, ay, bx, by, cx, cy):
                    hit = True
                    break
            if hit:
                continue
            out.append((i0, i1, i2) if ccw else (i2, i1, i0))
            idx.pop(i)
            ear_found = True
            break
        if not ear_found:
            break
    if len(idx) == 3:
        out.append((idx[0], idx[1], idx[2]) if ccw else (idx[2], idx[1], idx[0]))
    return out


def _offset_polyline(points: list[tuple[float, float]], half_width: float) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    if len(points) < 2:
        return ([], [])
    seg_normals: list[tuple[float, float]] = []
    for i in range(len(points) - 1):
        x1, y1 = points[i]
        x2, y2 = points[i + 1]
        dx = x2 - x1
        dy = y2 - y1
        ln = math.hypot(dx, dy)
        if ln < 1e-8:
            seg_normals.append((0.0, 0.0))
            continue
        seg_normals.append((-dy / ln, dx / ln))
    left: list[tuple[float, float]] = []
    right: list[tuple[float, float]] = []
    for i, (x, y) in enumerate(points):
        if i == 0:
            nx, ny = seg_normals[0]
        elif i == len(points) - 1:
            nx, ny = seg_normals[-1]
        else:
            n1x, n1y = seg_normals[i - 1]
            n2x, n2y = seg_normals[i]
            nx, ny = (n1x + n2x), (n1y + n2y)
            ln = math.hypot(nx, ny)
            if ln < 1e-8:
                nx, ny = n2x, n2y
            else:
                nx, ny = nx / ln, ny / ln
        left.append((x + nx * half_width, y + ny * half_width))
        right.append((x - nx * half_width, y - ny * half_width))
    return left, right


def _polyline_length(points: list[tuple[float, float]]) -> float:
    if len(points) < 2:
        return 0.0
    out = 0.0
    for i in range(len(points) - 1):
        x1, y1 = points[i]
        x2, y2 = points[i + 1]
        out += math.hypot(x2 - x1, y2 - y1)
    return out


def _mean_pair_distance(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> tuple[float, float]:
    n = min(len(a), len(b))
    if n < 2:
        return (0.0, 0.0)
    ds: list[float] = []
    for i in range(n):
        ax, ay = a[i]
        bx, by = b[i]
        ds.append(math.hypot(ax - bx, ay - by))
    if not ds:
        return (0.0, 0.0)
    return (sum(ds) / len(ds), pstdev(ds) if len(ds) > 1 else 0.0)


def _road_class_token(props: dict[str, Any]) -> str:
    return str(_get_prop(props, "highway", "class", "road_classification", "roadClassification") or "").strip().lower()


def _road_name_token(props: dict[str, Any]) -> str:
    return str(props.get("atlas_name") or "").strip().lower()


def _is_low_confidence_road(props: dict[str, Any]) -> bool:
    name = _road_name_token(props)
    cls = _road_class_token(props)
    if name:
        return False
    if cls in {"", "service", "track", "path", "footway", "cycleway", "bridleway", "pedestrian"}:
        return True
    return False


def _merge_road_edge_pairs_to_centerlines(roads: list[ModelFeature]) -> list[ModelFeature]:
    # SoundPLAN ingest may pick road-edge polylines as separate roads; collapse likely edge pairs into one centerline.
    if len(roads) < 2:
        return roads

    used: set[int] = set()
    out: list[ModelFeature] = []

    for i, a in enumerate(roads):
        if i in used:
            continue
        pts_a = a.coords_xy
        if len(pts_a) < 2:
            out.append(a)
            continue

        best_j = None
        best = None  # (mean_dist, std_dist, reverse, mode)
        len_a = _polyline_length(pts_a)
        if len_a < 3.0:
            out.append(a)
            continue
        cls_a = _road_class_token(a.props)
        name_a = _road_name_token(a.props)

        for j in range(i + 1, len(roads)):
            if j in used:
                continue
            b = roads[j]
            pts_b = b.coords_xy
            if len(pts_b) < 2:
                continue

            len_b = _polyline_length(pts_b)
            if len_b < 3.0:
                continue
            ratio = len_a / max(len_b, 1e-6)
            if ratio < 0.75 or ratio > 1.33:
                continue

            cls_b = _road_class_token(b.props)
            if cls_a and cls_b and cls_a != cls_b:
                continue
            name_b = _road_name_token(b.props)
            if name_a and name_b and name_a != name_b:
                continue

            n = min(len(pts_a), len(pts_b))
            if n < 2:
                continue
            aa = pts_a[:n]
            bb = pts_b[:n]
            d_fwd, sd_fwd = _mean_pair_distance(aa, bb)
            d_rev, sd_rev = _mean_pair_distance(aa, list(reversed(bb)))
            reverse = d_rev < d_fwd
            d = d_rev if reverse else d_fwd
            sd = sd_rev if reverse else sd_fwd

            mode = "pair"
            if d < 2.0:
                # Near-coincident lines are likely duplicates from overlapping style layers.
                if sd > 0.7:
                    continue
                mode = "coincident"
            elif d > 18.0:
                continue
            elif sd > max(2.0, d * 0.45):
                continue

            if best is None or d < best[0]:
                best = (d, sd, reverse, mode)
                best_j = j

        if best_j is None or best is None:
            out.append(a)
            continue

        b = roads[best_j]
        used.add(i)
        used.add(best_j)
        _, _, reverse, mode = best
        n = min(len(a.coords_xy), len(b.coords_xy))
        aa = a.coords_xy[:n]
        bb = b.coords_xy[:n]
        if reverse:
            bb = list(reversed(bb))
        props = dict(b.props if _road_name_token(b.props) and not _road_name_token(a.props) else a.props)
        if mode == "coincident":
            # Keep the cleaner/stronger representation and discard the duplicate.
            keep = a if a.width_m >= b.width_m else b
            props.pop("_atlas_edge_line", None)
            out.append(ModelFeature("road", list(keep.coords_xy), props, width_m=max(a.width_m, b.width_m)))
        else:
            center = [((ax + bx) * 0.5, (ay + by) * 0.5) for (ax, ay), (bx, by) in zip(aa, bb)]
            sep_mean, _ = _mean_pair_distance(aa, bb)
            width = max(a.width_m, b.width_m, sep_mean)
            props["atlas_centerline_derived"] = "1"
            props["atlas_width_source"] = "edge_pair_spacing"
            props.pop("_atlas_edge_line", None)
            out.append(ModelFeature("road", center, props, width_m=width))

    for i, r in enumerate(roads):
        if i not in used and r not in out:
            out.append(r)
    return out


def _prepare_roads_for_soundplan_export(roads: list[ModelFeature], railways: list[ModelFeature]) -> list[ModelFeature]:
    # Prefer deriving centerlines from edge traces when present; otherwise retain source centerlines.
    edge_lines = [r for r in roads if _is_truthy((r.props or {}).get("_atlas_edge_line"))]
    source = _merge_road_edge_pairs_to_centerlines(edge_lines if edge_lines else roads)

    # Exact dedupe first.
    dedup: list[ModelFeature] = []
    seen: set[tuple[str, int]] = set()
    for r in source:
        k = _quantized_line_key(r.coords_xy, decimals=2)
        wk = int(round(max(0.5, float(r.width_m)) * 10.0))
        key = (k, wk)
        if not k or key in seen:
            continue
        seen.add(key)
        dedup.append(r)
    if not dedup:
        return dedup

    try:
        from shapely.geometry import LineString, MultiLineString  # type: ignore
        from shapely.ops import unary_union  # type: ignore
    except Exception:
        return dedup

    lines: list[Any] = []
    lengths: list[float] = []
    for r in dedup:
        if len(r.coords_xy) < 2:
            lines.append(None)
            lengths.append(0.0)
            continue
        try:
            ls = LineString(r.coords_xy)
            if ls.is_empty:
                lines.append(None)
                lengths.append(0.0)
                continue
            lines.append(ls)
            lengths.append(float(ls.length))
        except Exception:
            lines.append(None)
            lengths.append(0.0)

    cleaned = dedup
    # Remove near-coincident duplicate roads that survive exact quantized key dedupe.
    if len(dedup) >= 2:
        dropped: set[int] = set()
        n = len(dedup)
        for i in range(n):
            if i in dropped:
                continue
            li = lines[i]
            if li is None or lengths[i] < 3.0:
                continue
            for j in range(i + 1, n):
                if j in dropped:
                    continue
                lj = lines[j]
                if lj is None or lengths[j] < 3.0:
                    continue
                try:
                    if not li.bounds or not lj.bounds:
                        continue
                    ib = li.bounds
                    jb = lj.bounds
                    if ib[2] < jb[0] - 1.5 or jb[2] < ib[0] - 1.5 or ib[3] < jb[1] - 1.5 or jb[3] < ib[1] - 1.5:
                        continue
                    d = float(li.hausdorff_distance(lj))
                    if d > 1.25:
                        continue
                    shorter = min(lengths[i], lengths[j])
                    if shorter < 3.0:
                        continue
                    overlap = float(li.buffer(1.0).intersection(lj).length)
                    if overlap / shorter < 0.78:
                        continue
                except Exception:
                    continue

                ri = dedup[i]
                rj = dedup[j]
                si = (1 if _road_name_token(ri.props) else 0, 1 if _road_class_token(ri.props) else 0, float(ri.width_m), lengths[i])
                sj = (1 if _road_name_token(rj.props) else 0, 1 if _road_class_token(rj.props) else 0, float(rj.width_m), lengths[j])
                if sj > si:
                    dropped.add(i)
                    break
                dropped.add(j)

        cleaned = [r for idx, r in enumerate(dedup) if idx not in dropped]
    if not cleaned:
        return dedup

    # Remove likely rail-clone roads (same corridor as rail, low-confidence classification).
    rail_lines: list[Any] = []
    for rail in railways:
        if len(rail.coords_xy) < 2:
            continue
        try:
            ls = LineString(rail.coords_xy)
            if not ls.is_empty and ls.length >= 3.0:
                rail_lines.append(ls)
        except Exception:
            continue
    if not rail_lines:
        return cleaned

    try:
        rail_union = unary_union(rail_lines)
        rail_buffer = rail_union.buffer(2.0)
    except Exception:
        return cleaned

    out: list[ModelFeature] = []
    for r in cleaned:
        if len(r.coords_xy) < 2:
            continue
        try:
            ls = LineString(r.coords_xy)
            llen = float(ls.length)
            if llen < 3.0:
                continue
            overlap_ratio = float(ls.intersection(rail_buffer).length) / max(1e-9, llen)
            if overlap_ratio >= 0.85 and _is_low_confidence_road(r.props):
                continue
        except Exception:
            pass
        out.append(r)
    return out


def _quantized_geometry_key(geom: dict[str, Any], decimals: int = 6) -> str:
    def q(v: Any):
        if isinstance(v, (list, tuple)):
            return [q(x) for x in v]
        if isinstance(v, (int, float)):
            return round(float(v), decimals)
        return v

    g = {"type": geom.get("type"), "coordinates": q(geom.get("coordinates"))}
    return repr(g)


def _quantized_line_key(coords_xy: list[tuple[float, float]], decimals: int = 3) -> str:
    if not coords_xy:
        return ""
    pts = [(round(x, decimals), round(y, decimals)) for x, y in coords_xy]
    rev = list(reversed(pts))
    canon = pts if pts <= rev else rev
    return "|".join(f"{x},{y}" for x, y in canon)


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    s = str(value or "").strip().lower()
    return s in {"1", "true", "yes", "y", "on"}


def build_model_data(meta: dict[str, Any], progress_cb=None, should_cancel=None) -> ModelData:
    def _emit(phase: str, frac: float) -> None:
        if not callable(progress_cb):
            return
        try:
            progress_cb(str(phase), float(max(0.0, min(1.0, frac))))
        except Exception:
            pass

    def _check_cancel(idx: int = 0, stride: int = 128) -> None:
        if callable(should_cancel) and (idx % max(1, int(stride)) == 0) and should_cancel():
            raise RuntimeError("cancelled")

    _emit("Preparing bounds...", 0.02)
    bounds = meta.get("bounds") or {}
    min_lng = float(bounds.get("minLng"))
    max_lng = float(bounds.get("maxLng"))
    min_lat = float(bounds.get("minLat"))
    max_lat = float(bounds.get("maxLat"))
    center_lng = float(meta.get("centerLng") or (min_lng + max_lng) * 0.5)
    center_lat = float(meta.get("centerLat") or (min_lat + max_lat) * 0.5)
    floor_h = float(meta.get("defaultFloorHeight") or DEFAULT_FLOOR_HEIGHT_M)
    clip_pad_m = max(0.0, float(meta.get("clipPadM") or 1.25))

    epsg = _utm_epsg_from_lon_lat(center_lng, center_lat)
    transformer = _make_transformer(epsg)

    cx, cy = _lonlat_to_utm(center_lng, center_lat, transformer)
    x0, y0 = _lonlat_to_utm(min_lng, min_lat, transformer)
    x1, y1 = _lonlat_to_utm(max_lng, max_lat, transformer)
    bounds_xy = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

    roads_raw = meta.get("roads") or []
    rail_raw = meta.get("railways") or []
    buildings_raw = meta.get("buildings") or []
    boundaries_raw = meta.get("propertyBoundaries") or []

    _emit("Deduplicating roads...", 0.08)
    road_seen: set[str] = set()
    roads_unique: list[dict[str, Any]] = []
    for i, feat in enumerate(roads_raw):
        _check_cancel(i, 256)
        geom = (feat or {}).get("geometry") or {}
        key = _quantized_geometry_key(geom)
        if key in road_seen:
            continue
        road_seen.add(key)
        roads_unique.append(feat or {})

    _emit("Deduplicating railways...", 0.14)
    rail_seen: set[str] = set()
    rails_unique: list[dict[str, Any]] = []
    for i, feat in enumerate(rail_raw):
        _check_cancel(i, 256)
        geom = (feat or {}).get("geometry") or {}
        key = _quantized_geometry_key(geom)
        if key in rail_seen:
            continue
        rail_seen.add(key)
        rails_unique.append(feat or {})

    _emit("Deduplicating buildings...", 0.24)
    b_map: dict[str, dict[str, Any]] = {}
    for i, feat in enumerate(buildings_raw):
        _check_cancel(i, 128)
        geom = (feat or {}).get("geometry") or {}
        key = _quantized_geometry_key(geom)
        if key not in b_map:
            b_map[key] = feat or {}
            continue
        prev = b_map[key] or {}
        prev_props = (prev.get("properties") or {}) if isinstance(prev, dict) else {}
        new_props = ((feat or {}).get("properties") or {}) if isinstance(feat, dict) else {}
        merged_props = _merge_props_prefer_informative(dict(prev_props), dict(new_props), floor_h)
        merged = dict(prev)
        merged["properties"] = merged_props
        b_map[key] = merged
    b_unique: list[dict[str, Any]] = list(b_map.values())

    clip_rect = (
        bounds_xy[0] - clip_pad_m,
        bounds_xy[1] - clip_pad_m,
        bounds_xy[2] + clip_pad_m,
        bounds_xy[3] + clip_pad_m,
    )
    _emit("Building road geometry...", 0.36)
    roads: list[ModelFeature] = []
    for i, feat in enumerate(roads_unique):
        _check_cancel(i, 128)
        geom = (feat or {}).get("geometry") or {}
        props = (feat or {}).get("properties") or {}
        props_out = dict(props)
        props_out["atlas_name"] = _extract_road_name(props)
        gtype = str(geom.get("type") or "")
        coords = geom.get("coordinates") or []
        lines = [coords] if gtype == "LineString" else (coords if gtype == "MultiLineString" else [])
        width = _extract_road_width_m(props)
        for line in lines:
            ring_geo = _clean_line(line)
            if len(ring_geo) < 2:
                continue
            xy = [_lonlat_to_utm(lon, lat, transformer) for lon, lat in ring_geo]
            for seg in _clip_polyline_to_rect(xy, clip_rect):
                roads.append(ModelFeature("road", seg, props_out, width_m=width))
    if roads:
        seen_roads: set[tuple[str, int]] = set()
        dedup_roads: list[ModelFeature] = []
        for road in roads:
            k = _quantized_line_key(road.coords_xy)
            if _is_truthy((road.props or {}).get("_atlas_edge_line")):
                key = (k, -1)
            else:
                wk = int(round(max(0.5, float(road.width_m)) * 10.0))
                key = (k, wk)
            if not k or key in seen_roads:
                continue
            seen_roads.add(key)
            dedup_roads.append(road)
        roads = dedup_roads

    _emit("Building railway geometry...", 0.52)
    rails: list[ModelFeature] = []
    for i, feat in enumerate(rails_unique):
        _check_cancel(i, 128)
        geom = (feat or {}).get("geometry") or {}
        props = (feat or {}).get("properties") or {}
        props_out = dict(props)
        props_out["atlas_name"] = _extract_rail_name(props)
        gtype = str(geom.get("type") or "")
        coords = geom.get("coordinates") or []
        lines = [coords] if gtype == "LineString" else (coords if gtype == "MultiLineString" else [])
        for line in lines:
            ring_geo = _clean_line(line)
            if len(ring_geo) < 2:
                continue
            xy = [_lonlat_to_utm(lon, lat, transformer) for lon, lat in ring_geo]
            for seg in _clip_polyline_to_rect(xy, clip_rect):
                rails.append(ModelFeature("railway", seg, props_out, width_m=0.0))
    if rails:
        seen_rails: set[str] = set()
        dedup_rails: list[ModelFeature] = []
        for rail in rails:
            k = _quantized_line_key(rail.coords_xy)
            if not k or k in seen_rails:
                continue
            seen_rails.add(k)
            dedup_rails.append(rail)
        rails = dedup_rails

    _emit("Building footprints and heights...", 0.64)
    buildings: list[ModelFeature] = []
    for i, feat in enumerate(b_unique):
        _check_cancel(i, 64)
        geom = (feat or {}).get("geometry") or {}
        props = (feat or {}).get("properties") or {}
        props_out = dict(props)
        props_out["atlas_road_name"] = _extract_building_road_name(props)
        props_out["atlas_no"] = _extract_building_number(props)
        props_out["atlas_building_name"] = _extract_building_name(props)
        gtype = str(geom.get("type") or "")
        coords = geom.get("coordinates") or []
        polys = [coords] if gtype == "Polygon" else (coords if gtype == "MultiPolygon" else [])
        h, h_src = _extract_height_m(props, floor_h)
        props_out["atlas_height_source"] = h_src
        for poly in polys:
            if not poly:
                continue
            ring_geo = _clean_ring(poly[0])
            if len(ring_geo) < 3:
                continue
            xy = [_lonlat_to_utm(lon, lat, transformer) for lon, lat in ring_geo]
            xy = _clip_polygon_to_rect(xy, clip_rect)
            if len(xy) < 3:
                continue
            xy = _simplify_ring_for_extrusion(xy)
            if len(xy) < 3:
                continue
            area_m2 = abs(_area2(xy)) * 0.5
            if area_m2 < 12.0:
                # Drop tiny clutter polygons that read as noisy cubes in SketchUp.
                continue
            buildings.append(ModelFeature("building", xy, props_out, height_m=h, height_source=h_src))
    _emit("Merging attached buildings...", 0.82)
    buildings = _merge_touching_buildings_same_height(buildings, floor_h, should_cancel=should_cancel)

    _emit("Building property boundaries...", 0.92)
    boundaries: list[ModelFeature] = []
    if boundaries_raw:
        b_seen: set[str] = set()
        for i, feat in enumerate(boundaries_raw):
            _check_cancel(i, 128)
            geom = (feat or {}).get("geometry") or {}
            props = (feat or {}).get("properties") or {}
            gtype = str(geom.get("type") or "")
            coords = geom.get("coordinates") or []
            lines = [coords] if gtype == "LineString" else (coords if gtype == "MultiLineString" else [])
            for line in lines:
                ring_geo = _clean_line(line)
                if len(ring_geo) < 2:
                    continue
                xy = [_lonlat_to_utm(lon, lat, transformer) for lon, lat in ring_geo]
                for seg in _clip_polyline_to_rect(xy, clip_rect):
                    k = _quantized_line_key(seg)
                    if not k or k in b_seen:
                        continue
                    b_seen.add(k)
                    boundaries.append(ModelFeature("property_boundary", seg, dict(props), width_m=0.0))

    _emit("Geometry prepared", 1.0)
    return ModelData(
        utm_epsg=epsg,
        center_xy=(cx, cy),
        bounds_xy=bounds_xy,
        roads=roads,
        railways=rails,
        buildings=buildings,
        property_boundaries=boundaries,
    )


class _Mesh:
    def __init__(self) -> None:
        self.positions: list[tuple[float, float, float]] = []
        self.tris: list[tuple[int, int, int]] = []

    def add_tri(self, a: tuple[float, float, float], b: tuple[float, float, float], c: tuple[float, float, float]) -> None:
        ia = len(self.positions)
        self.positions.append(a)
        ib = len(self.positions)
        self.positions.append(b)
        ic = len(self.positions)
        self.positions.append(c)
        self.tris.append((ia, ib, ic))


class _Lines:
    def __init__(self) -> None:
        self.positions: list[tuple[float, float, float]] = []
        self.segments: list[tuple[int, int]] = []

    def add_polyline(self, pts: list[tuple[float, float, float]]) -> None:
        if len(pts) < 2:
            return
        base = len(self.positions)
        self.positions.extend(pts)
        for i in range(len(pts) - 1):
            self.segments.append((base + i, base + i + 1))


def _build_meshes(data: ModelData, include_ground: bool = True, should_cancel=None):
    mesh_ground = _Mesh()
    mesh_buildings = _Mesh()
    lines_center = _Lines()
    lines_edges = _Lines()
    lines_rails = _Lines()
    lines_boundaries = _Lines()
    ox, oy = data.center_xy

    def local_xy(x: float, y: float) -> tuple[float, float]:
        # Keep model coordinates close to origin for DCC import stability (SketchUp/Blender).
        return (x - ox, y - oy)

    if include_ground:
        x0, y0, x1, y1 = data.bounds_xy
        x0, y0 = local_xy(x0, y0)
        x1, y1 = local_xy(x1, y1)
        a = (x0, y0, 0.0)
        b = (x1, y0, 0.0)
        c = (x1, y1, 0.0)
        d = (x0, y1, 0.0)
        mesh_ground.add_tri(a, b, c)
        mesh_ground.add_tri(a, c, d)

    for bi, f in enumerate(data.buildings):
        if callable(should_cancel) and (bi % 32 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        ring = f.coords_xy
        if len(ring) < 3:
            continue
        ring_local = [local_xy(x, y) for x, y in ring]
        tris = _triangulate_earclip(ring)
        if not tris:
            continue
        ccw = _area2(ring_local) > 0.0
        h = max(1.5, float(f.height_m))
        for i0, i1, i2 in tris:
            p0 = ring_local[i0]
            p1 = ring_local[i1]
            p2 = ring_local[i2]
            # Ensure top-face winding points upward (+Z) for consistent front-face rendering in SketchUp.
            nz = ((p1[0] - p0[0]) * (p2[1] - p0[1])) - ((p1[1] - p0[1]) * (p2[0] - p0[0]))
            if nz < 0.0:
                p1, p2 = p2, p1
            mesh_buildings.add_tri((p0[0], p0[1], h), (p1[0], p1[1], h), (p2[0], p2[1], h))
        n = len(ring_local)
        for i in range(n):
            p0 = ring_local[i]
            p1 = ring_local[(i + 1) % n]
            b0 = (p0[0], p0[1], 0.0)
            b1 = (p1[0], p1[1], 0.0)
            t1 = (p1[0], p1[1], h)
            t0 = (p0[0], p0[1], h)
            if ccw:
                # CCW footprint => outward normal is right of each edge.
                mesh_buildings.add_tri(b0, b1, t1)
                mesh_buildings.add_tri(b0, t1, t0)
            else:
                mesh_buildings.add_tri(b0, t1, b1)
                mesh_buildings.add_tri(b0, t0, t1)

    for ri, f in enumerate(data.roads):
        if callable(should_cancel) and (ri % 64 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        pts = f.coords_xy
        if len(pts) < 2:
            continue
        pts_local = [local_xy(x, y) for x, y in pts]
        edge_line = _is_truthy((f.props or {}).get("_atlas_edge_line"))
        if edge_line:
            lines_edges.add_polyline([(x, y, 0.04) for x, y in pts_local])
            continue
        lines_center.add_polyline([(x, y, 0.03) for x, y in pts_local])
        half = max(0.5, float(f.width_m) * 0.5)
        left, right = _offset_polyline(pts_local, half)
        if len(left) >= 2:
            lines_edges.add_polyline([(x, y, 0.04) for x, y in left])
        if len(right) >= 2:
            lines_edges.add_polyline([(x, y, 0.04) for x, y in right])

    for rli, f in enumerate(data.railways):
        if callable(should_cancel) and (rli % 64 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        pts = f.coords_xy
        if len(pts) < 2:
            continue
        pts_local = [local_xy(x, y) for x, y in pts]
        lines_rails.add_polyline([(x, y, 0.05) for x, y in pts_local])

    for pbi, f in enumerate(data.property_boundaries):
        if callable(should_cancel) and (pbi % 64 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        pts = f.coords_xy
        if len(pts) < 2:
            continue
        pts_local = [local_xy(x, y) for x, y in pts]
        lines_boundaries.add_polyline([(x, y, 0.045) for x, y in pts_local])

    return mesh_ground, mesh_buildings, lines_center, lines_edges, lines_rails, lines_boundaries


def _prepare_roads_for_visual_export(roads: list[ModelFeature]) -> list[ModelFeature]:
    edge_lines = [r for r in roads if _is_truthy((r.props or {}).get("_atlas_edge_line"))]
    non_edge_lines = [r for r in roads if not _is_truthy((r.props or {}).get("_atlas_edge_line"))]

    # If edge traces exist, convert those to centerlines where possible, then keep
    # non-edge roads so coverage is complete across mixed source layers.
    if edge_lines:
        merged_edges = _merge_road_edge_pairs_to_centerlines(edge_lines)
        combined = merged_edges + non_edge_lines
    else:
        combined = _merge_road_edge_pairs_to_centerlines(roads)

    seen: set[tuple[str, int]] = set()
    out: list[ModelFeature] = []
    for r in combined:
        k = _quantized_line_key(r.coords_xy, decimals=2)
        if not k:
            continue
        wk = int(round(max(0.5, float(r.width_m)) * 10.0))
        key = (k, wk)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _preview_decimate_polyline(points: list[tuple[float, float]], max_pts: int) -> list[tuple[float, float]]:
    if len(points) <= max_pts:
        return points
    keep = max(2, int(max_pts))
    n = len(points)
    out: list[tuple[float, float]] = [points[0]]
    for i in range(1, keep - 1):
        idx = int(round((i * (n - 1)) / (keep - 1)))
        idx = max(1, min(n - 2, idx))
        out.append(points[idx])
    out.append(points[-1])
    # De-dup accidental repeats introduced by quantized index picks.
    clean: list[tuple[float, float]] = []
    for p in out:
        if not clean or p != clean[-1]:
            clean.append(p)
    return clean if len(clean) >= 2 else points[:2]


def _preview_decimate_ring(points: list[tuple[float, float]], max_pts: int) -> list[tuple[float, float]]:
    if len(points) <= max_pts:
        return points
    keep = max(3, int(max_pts))
    n = len(points)
    out: list[tuple[float, float]] = []
    for i in range(keep):
        idx = int(round((i * n) / keep)) % n
        out.append(points[idx])
    clean: list[tuple[float, float]] = []
    for p in out:
        if not clean or p != clean[-1]:
            clean.append(p)
    return clean if len(clean) >= 3 else points[:3]


def build_preview_scene(data: ModelData, fmt: str = "dae", should_cancel=None) -> dict[str, Any]:
    fmt_l = str(fmt or "dae").strip().lower()
    if fmt_l == "soundplan":
        roads_src = _prepare_roads_for_soundplan_export(data.roads, data.railways)
    else:
        roads_src = _prepare_roads_for_visual_export(data.roads)

    rails_src = data.railways
    blds_src = data.buildings

    ox, oy = data.center_xy

    roads_ranked = [
        (i, _polyline_length(r.coords_xy), r)
        for i, r in enumerate(roads_src)
        if len(r.coords_xy) >= 2
    ]
    roads_ranked = [t for t in roads_ranked if t[1] >= 2.0]
    roads_ranked.sort(key=lambda t: t[1], reverse=True)
    roads_pick = [r for _, _, r in roads_ranked[:360]]

    rails_ranked = [
        (i, _polyline_length(r.coords_xy), r)
        for i, r in enumerate(rails_src)
        if len(r.coords_xy) >= 2
    ]
    rails_ranked = [t for t in rails_ranked if t[1] >= 2.0]
    rails_ranked.sort(key=lambda t: t[1], reverse=True)
    rails_pick = [r for _, _, r in rails_ranked[:180]]

    blds_ranked = [
        (i, abs(_area2(b.coords_xy)) * 0.5, b)
        for i, b in enumerate(blds_src)
        if len(b.coords_xy) >= 3
    ]
    blds_ranked = [t for t in blds_ranked if t[1] >= 10.0]
    blds_ranked.sort(key=lambda t: t[1], reverse=True)
    blds_pick = [b for _, _, b in blds_ranked[:260]]

    bb_min_x = float("inf")
    bb_min_y = float("inf")
    bb_max_x = float("-inf")
    bb_max_y = float("-inf")

    def upd(x: float, y: float) -> None:
        nonlocal bb_min_x, bb_min_y, bb_max_x, bb_max_y
        if x < bb_min_x:
            bb_min_x = x
        if y < bb_min_y:
            bb_min_y = y
        if x > bb_max_x:
            bb_max_x = x
        if y > bb_max_y:
            bb_max_y = y

    roads_out: list[dict[str, Any]] = []
    for i, r in enumerate(roads_pick):
        if callable(should_cancel) and (i % 64 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        local = [(x - ox, y - oy) for x, y in r.coords_xy]
        local = _preview_decimate_polyline(local, 22)
        if len(local) < 2:
            continue
        for x, y in local:
            upd(x, y)
        is_edge = _is_truthy((r.props or {}).get("_atlas_edge_line"))
        roads_out.append(
            {
                "points": [{"x": float(x), "y": float(y), "z": 0.0} for x, y in local],
                "width": float(max(1.0, r.width_m if not is_edge else 1.2)),
                "edge": bool(is_edge),
            }
        )

    rails_out: list[dict[str, Any]] = []
    for i, r in enumerate(rails_pick):
        if callable(should_cancel) and (i % 64 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        local = [(x - ox, y - oy) for x, y in r.coords_xy]
        local = _preview_decimate_polyline(local, 24)
        if len(local) < 2:
            continue
        for x, y in local:
            upd(x, y)
        rails_out.append(
            {
                "points": [{"x": float(x), "y": float(y), "z": 0.5} for x, y in local],
            }
        )

    bpolys_out: list[dict[str, Any]] = []
    for i, b in enumerate(blds_pick):
        if callable(should_cancel) and (i % 64 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        local = [(x - ox, y - oy) for x, y in b.coords_xy]
        local = _preview_decimate_ring(local, 18)
        if len(local) < 3:
            continue
        area = abs(_area2(local)) * 0.5
        if area < 10.0:
            continue
        for x, y in local:
            upd(x, y)
        bpolys_out.append(
            {
                "base": [{"x": float(x), "y": float(y), "z": 0.0} for x, y in local],
                "h": float(max(2.5, min(140.0, b.height_m))),
            }
        )

    if not (math.isfinite(bb_min_x) and math.isfinite(bb_min_y) and math.isfinite(bb_max_x) and math.isfinite(bb_max_y)):
        x0, y0, x1, y1 = data.bounds_xy
        bb_min_x = float(x0 - ox)
        bb_min_y = float(y0 - oy)
        bb_max_x = float(x1 - ox)
        bb_max_y = float(y1 - oy)

    span_x = max(8.0, bb_max_x - bb_min_x)
    span_y = max(8.0, bb_max_y - bb_min_y)
    pad = max(14.0, max(span_x, span_y) * 0.08)
    ground = [
        {"x": float(bb_min_x - pad), "y": float(bb_min_y - pad), "z": -1.2},
        {"x": float(bb_max_x + pad), "y": float(bb_min_y - pad), "z": -1.2},
        {"x": float(bb_max_x + pad), "y": float(bb_max_y + pad), "z": -1.2},
        {"x": float(bb_min_x - pad), "y": float(bb_max_y + pad), "z": -1.2},
    ]

    return {
        "mode": fmt_l,
        "stats": {
            "roads_source": len(roads_src),
            "roads_used": len(roads_out),
            "rails_source": len(rails_src),
            "rails_used": len(rails_out),
            "buildings_source": len(blds_src),
            "buildings_used": len(bpolys_out),
        },
        "scene": {
            "ground": ground,
            "roads": roads_out,
            "rails": rails_out,
            "buildingPolys": bpolys_out,
            "buildings": [],
        },
    }


def export_dae(data: ModelData, should_cancel=None) -> str:
    roads_clean = _prepare_roads_for_visual_export(data.roads)
    export_data = ModelData(
        utm_epsg=data.utm_epsg,
        center_xy=data.center_xy,
        bounds_xy=data.bounds_xy,
        roads=roads_clean,
        railways=data.railways,
        buildings=data.buildings,
        property_boundaries=data.property_boundaries,
    )
    mesh_ground, mesh_buildings, lines_center, lines_edges, lines_rails, lines_boundaries = _build_meshes(
        export_data,
        include_ground=False,
        should_cancel=should_cancel,
    )

    def floats3(values: list[tuple[float, float, float]]) -> str:
        out: list[str] = []
        for i, (x, y, z) in enumerate(values):
            if callable(should_cancel) and (i % 4000 == 0) and should_cancel():
                raise RuntimeError("cancelled")
            out.append(f"{x:.6f} {y:.6f} {z:.6f}")
        return " ".join(out)

    def tri_idx(values: list[tuple[int, int, int]]) -> str:
        out: list[str] = []
        for i, (a, b, c) in enumerate(values):
            if callable(should_cancel) and (i % 6000 == 0) and should_cancel():
                raise RuntimeError("cancelled")
            out.append(f"{a} {b} {c}")
        return " ".join(out)

    def line_idx(values: list[tuple[int, int]]) -> str:
        out: list[str] = []
        for i, (a, b) in enumerate(values):
            if callable(should_cancel) and (i % 8000 == 0) and should_cancel():
                raise RuntimeError("cancelled")
            out.append(f"{a} {b}")
        return " ".join(out)

    def mesh_geometry(gid: str, mesh: _Mesh, mat_symbol: str) -> str:
        if not mesh.positions or not mesh.tris:
            return ""
        src = f"{gid}-positions"
        verts = f"{gid}-vertices"
        return (
            f'<geometry id="{gid}" name="{gid}"><mesh>'
            f'<source id="{src}"><float_array id="{src}-array" count="{len(mesh.positions) * 3}">{floats3(mesh.positions)}</float_array>'
            f'<technique_common><accessor source="#{src}-array" count="{len(mesh.positions)}" stride="3">'
            f'<param name="X" type="float"/><param name="Y" type="float"/><param name="Z" type="float"/>'
            f"</accessor></technique_common></source>"
            f'<vertices id="{verts}"><input semantic="POSITION" source="#{src}"/></vertices>'
            f'<triangles material="{mat_symbol}" count="{len(mesh.tris)}"><input semantic="VERTEX" source="#{verts}" offset="0"/>'
            f"<p>{tri_idx(mesh.tris)}</p></triangles>"
            f"</mesh></geometry>"
        )

    def line_geometry(gid: str, lines: _Lines, mat_symbol: str) -> str:
        if not lines.positions or not lines.segments:
            return ""
        src = f"{gid}-positions"
        verts = f"{gid}-vertices"
        return (
            f'<geometry id="{gid}" name="{gid}"><mesh>'
            f'<source id="{src}"><float_array id="{src}-array" count="{len(lines.positions) * 3}">{floats3(lines.positions)}</float_array>'
            f'<technique_common><accessor source="#{src}-array" count="{len(lines.positions)}" stride="3">'
            f'<param name="X" type="float"/><param name="Y" type="float"/><param name="Z" type="float"/>'
            f"</accessor></technique_common></source>"
            f'<vertices id="{verts}"><input semantic="POSITION" source="#{src}"/></vertices>'
            f'<lines material="{mat_symbol}" count="{len(lines.segments)}"><input semantic="VERTEX" source="#{verts}" offset="0"/>'
            f"<p>{line_idx(lines.segments)}</p></lines>"
            f"</mesh></geometry>"
        )

    geoms = "".join(
        [
            mesh_geometry("ground-geo", mesh_ground, "ground-mat-sym"),
            mesh_geometry("buildings-geo", mesh_buildings, "building-mat-sym"),
            line_geometry("roads-edge-geo", lines_edges, "road-edge-mat-sym"),
            line_geometry("railways-geo", lines_rails, "rail-mat-sym"),
            line_geometry("property-boundaries-geo", lines_boundaries, "boundary-mat-sym"),
        ]
    )

    scene_nodes = []
    if mesh_ground.tris:
        scene_nodes.append(
            '<node id="ground-node"><instance_geometry url="#ground-geo"><bind_material><technique_common>'
            '<instance_material symbol="ground-mat-sym" target="#ground-mat"/></technique_common></bind_material></instance_geometry></node>'
        )
    if mesh_buildings.tris:
        scene_nodes.append(
            '<node id="buildings-node"><instance_geometry url="#buildings-geo"><bind_material><technique_common>'
            '<instance_material symbol="building-mat-sym" target="#building-mat"/></technique_common></bind_material></instance_geometry></node>'
        )
    if lines_edges.segments:
        scene_nodes.append(
            '<node id="roads-edge-node"><instance_geometry url="#roads-edge-geo"><bind_material><technique_common>'
            '<instance_material symbol="road-edge-mat-sym" target="#road-edge-mat"/></technique_common></bind_material></instance_geometry></node>'
        )
    if lines_rails.segments:
        scene_nodes.append(
            '<node id="railways-node"><instance_geometry url="#railways-geo"><bind_material><technique_common>'
            '<instance_material symbol="rail-mat-sym" target="#rail-mat"/></technique_common></bind_material></instance_geometry></node>'
        )
    if lines_boundaries.segments:
        scene_nodes.append(
            '<node id="property-boundaries-node"><instance_geometry url="#property-boundaries-geo"><bind_material><technique_common>'
            '<instance_material symbol="boundary-mat-sym" target="#boundary-mat"/></technique_common></bind_material></instance_geometry></node>'
        )

    mats = (
        "<library_effects>"
        '<effect id="ground-fx"><profile_COMMON><technique sid="common"><lambert><diffuse><color>0.82 0.86 0.92 1</color></diffuse></lambert></technique></profile_COMMON></effect>'
        '<effect id="building-fx"><profile_COMMON><technique sid="common"><lambert><diffuse><color>0.92 0.92 0.92 1</color></diffuse></lambert></technique></profile_COMMON></effect>'
        '<effect id="road-center-fx"><profile_COMMON><technique sid="common"><lambert><diffuse><color>0.10 0.10 0.10 1</color></diffuse></lambert></technique></profile_COMMON></effect>'
        '<effect id="road-edge-fx"><profile_COMMON><technique sid="common"><lambert><diffuse><color>0.36 0.36 0.36 1</color></diffuse></lambert></technique></profile_COMMON></effect>'
        '<effect id="rail-fx"><profile_COMMON><technique sid="common"><lambert><diffuse><color>0.25 0.25 0.25 1</color></diffuse></lambert></technique></profile_COMMON></effect>'
        '<effect id="boundary-fx"><profile_COMMON><technique sid="common"><lambert><diffuse><color>0.22 0.35 0.18 1</color></diffuse></lambert></technique></profile_COMMON></effect>'
        "</library_effects>"
        "<library_materials>"
        '<material id="ground-mat"><instance_effect url="#ground-fx"/></material>'
        '<material id="building-mat"><instance_effect url="#building-fx"/></material>'
        '<material id="road-center-mat"><instance_effect url="#road-center-fx"/></material>'
        '<material id="road-edge-mat"><instance_effect url="#road-edge-fx"/></material>'
        '<material id="rail-mat"><instance_effect url="#rail-fx"/></material>'
        '<material id="boundary-mat"><instance_effect url="#boundary-fx"/></material>'
        "</library_materials>"
    )

    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<COLLADA xmlns="http://www.collada.org/2005/11/COLLADASchema" version="1.4.1">'
        "<asset><contributor><authoring_tool>Atlas Pro</authoring_tool></contributor>"
        '<unit name="meter" meter="1"/><up_axis>Z_UP</up_axis></asset>'
        f"<library_geometries>{geoms}</library_geometries>{mats}"
        f'<library_visual_scenes><visual_scene id="Scene" name="Scene">{"".join(scene_nodes)}</visual_scene></library_visual_scenes>'
        '<scene><instance_visual_scene url="#Scene"/></scene>'
        "</COLLADA>"
    )


def export_obj(data: ModelData, should_cancel=None) -> str:
    roads_clean = _prepare_roads_for_visual_export(data.roads)
    export_data = ModelData(
        utm_epsg=data.utm_epsg,
        center_xy=data.center_xy,
        bounds_xy=data.bounds_xy,
        roads=roads_clean,
        railways=data.railways,
        buildings=data.buildings,
        property_boundaries=data.property_boundaries,
    )
    mesh_ground, mesh_buildings, lines_center, lines_edges, lines_rails, lines_boundaries = _build_meshes(
        export_data,
        include_ground=False,
        should_cancel=should_cancel,
    )
    out: list[str] = []
    out.append("# Atlas Pro OBJ")
    out.append(f"# CRS EPSG:{data.utm_epsg}")
    out.append(f"# Local origin offset (UTM meters): E={data.center_xy[0]:.3f}, N={data.center_xy[1]:.3f}")

    verts: list[tuple[float, float, float]] = []

    def push_v(vs: list[tuple[float, float, float]]) -> int:
        start = len(verts) + 1
        verts.extend(vs)
        return start

    def emit_mesh(name: str, mesh: _Mesh):
        if not mesh.positions or not mesh.tris:
            return
        start = push_v(mesh.positions)
        out.append(f"o {name}")
        for i, (x, y, z) in enumerate(mesh.positions):
            if callable(should_cancel) and (i % 6000 == 0) and should_cancel():
                raise RuntimeError("cancelled")
            out.append(f"v {x:.6f} {y:.6f} {z:.6f}")
        for i, (a, b, c) in enumerate(mesh.tris):
            if callable(should_cancel) and (i % 8000 == 0) and should_cancel():
                raise RuntimeError("cancelled")
            out.append(f"f {start+a} {start+b} {start+c}")

    def emit_lines(name: str, lines: _Lines):
        if not lines.positions or not lines.segments:
            return
        start = push_v(lines.positions)
        out.append(f"o {name}")
        for i, (x, y, z) in enumerate(lines.positions):
            if callable(should_cancel) and (i % 10000 == 0) and should_cancel():
                raise RuntimeError("cancelled")
            out.append(f"v {x:.6f} {y:.6f} {z:.6f}")
        for i, (a, b) in enumerate(lines.segments):
            if callable(should_cancel) and (i % 12000 == 0) and should_cancel():
                raise RuntimeError("cancelled")
            out.append(f"l {start+a} {start+b}")

    emit_mesh("GROUND", mesh_ground)
    emit_mesh("BUILDINGS", mesh_buildings)
    emit_lines("ROADS_EDGE", lines_edges)
    emit_lines("RAILWAYS", lines_rails)
    return "\n".join(out) + "\n"


def _dxf_header(app_id: str = "ATLASPRO") -> list[str]:
    return [
        "0",
        "SECTION",
        "2",
        "HEADER",
        "9",
        "$ACADVER",
        "1",
        "AC1015",
        "0",
        "ENDSEC",
        "0",
        "SECTION",
        "2",
        "TABLES",
        "0",
        "TABLE",
        "2",
        "APPID",
        "70",
        "1",
        "0",
        "APPID",
        "2",
        app_id,
        "70",
        "0",
        "0",
        "ENDTAB",
        "0",
        "ENDSEC",
        "0",
        "SECTION",
        "2",
        "ENTITIES",
    ]


def _dxf_footer() -> list[str]:
    return ["0", "ENDSEC", "0", "EOF"]


def _dxf_xdata(attrs: dict[str, Any], app_id: str = "ATLASPRO") -> list[str]:
    if not attrs:
        return []
    out = ["1001", app_id]
    for k, v in attrs.items():
        out.extend(["1000", f"{k}={v}"])
    return out


def _dxf_lwpolyline(
    points: list[tuple[float, float]],
    layer: str,
    closed: bool,
    attrs: dict[str, Any] | None = None,
    elevation: float | None = None,
    thickness: float | None = None,
) -> list[str]:
    out = ["0", "LWPOLYLINE", "8", layer, "90", str(len(points)), "70", "1" if closed else "0"]
    if elevation is not None:
        out.extend(["38", f"{float(elevation):.6f}"])
    if thickness is not None and abs(float(thickness)) > 1e-9:
        out.extend(["39", f"{float(thickness):.6f}"])
    for x, y in points:
        out.extend(["10", f"{x:.6f}", "20", f"{y:.6f}"])
    if attrs:
        out.extend(_dxf_xdata(attrs))
    return out


def _dxf_3dface(a: tuple[float, float, float], b: tuple[float, float, float], c: tuple[float, float, float], d: tuple[float, float, float], layer: str) -> list[str]:
    return [
        "0",
        "3DFACE",
        "8",
        layer,
        "10",
        f"{a[0]:.6f}",
        "20",
        f"{a[1]:.6f}",
        "30",
        f"{a[2]:.6f}",
        "11",
        f"{b[0]:.6f}",
        "21",
        f"{b[1]:.6f}",
        "31",
        f"{b[2]:.6f}",
        "12",
        f"{c[0]:.6f}",
        "22",
        f"{c[1]:.6f}",
        "32",
        f"{c[2]:.6f}",
        "13",
        f"{d[0]:.6f}",
        "23",
        f"{d[1]:.6f}",
        "33",
        f"{d[2]:.6f}",
    ]


def _dxf_polyline3d(
    points: list[tuple[float, float, float]],
    layer: str,
    closed: bool,
    attrs: dict[str, Any] | None = None,
) -> list[str]:
    if len(points) < 2:
        return []
    flags = 8 | (1 if closed else 0)  # 3D polyline + optional closed flag
    out = [
        "0",
        "POLYLINE",
        "8",
        layer,
        "66",
        "1",
        "70",
        str(flags),
    ]
    if attrs:
        out.extend(_dxf_xdata(attrs))
    for x, y, z in points:
        out.extend(
            [
                "0",
                "VERTEX",
                "8",
                layer,
                "70",
                "32",
                "10",
                f"{x:.6f}",
                "20",
                f"{y:.6f}",
                "30",
                f"{z:.6f}",
            ]
        )
    out.extend(["0", "SEQEND"])
    return out


def export_dxf_3d(data: ModelData, should_cancel=None) -> str:
    entities = _dxf_header()
    # Ground boundary as polyline.
    x0, y0, x1, y1 = data.bounds_xy
    entities.extend(
        _dxf_lwpolyline(
            [(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
            layer="GROUND",
            closed=True,
            attrs={"epsg": data.utm_epsg},
        )
    )

    for i, road in enumerate(data.roads):
        if callable(should_cancel) and (i % 80 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        if len(road.coords_xy) < 2:
            continue
        attrs = {
            "type": "road_center",
            "width_m": f"{road.width_m:.2f}",
            "class": _get_prop(road.props, "highway", "class", "road_classification", "roadClassification") or "",
            "name": road.props.get("atlas_name") or "",
        }
        entities.extend(_dxf_lwpolyline(road.coords_xy, layer="ROADS_CENTER", closed=False, attrs=attrs))
        half = max(0.5, road.width_m * 0.5)
        left, right = _offset_polyline(road.coords_xy, half)
        if len(left) >= 2:
            entities.extend(_dxf_lwpolyline(left, layer="ROADS_EDGE", closed=False, attrs={"side": "left", "width_m": f"{road.width_m:.2f}"}))
        if len(right) >= 2:
            entities.extend(_dxf_lwpolyline(right, layer="ROADS_EDGE", closed=False, attrs={"side": "right", "width_m": f"{road.width_m:.2f}"}))

    for i, rail in enumerate(data.railways):
        if callable(should_cancel) and (i % 120 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        if len(rail.coords_xy) < 2:
            continue
        entities.extend(
            _dxf_lwpolyline(
                rail.coords_xy,
                layer="RAILWAYS",
                closed=False,
                attrs={"type": "railway", "name": rail.props.get("atlas_name") or ""},
            )
        )

    for i, bld in enumerate(data.buildings):
        if callable(should_cancel) and (i % 50 == 0) and should_cancel():
            raise RuntimeError("cancelled")
        ring = bld.coords_xy
        if len(ring) < 3:
            continue
        entities.extend(
            _dxf_lwpolyline(
                ring,
                layer="BUILDINGS_FOOTPRINT",
                closed=True,
                attrs={
                    "height": f"{bld.height_m:.2f}",
                    "height_m": f"{bld.height_m:.2f}",
                    "heightm": f"{bld.height_m:.2f}",
                    "building_height": f"{bld.height_m:.2f}",
                    "RelHMax": f"{bld.height_m:.2f}",
                    "height_src": bld.height_source,
                    "type": "building",
                    "road_name": bld.props.get("atlas_road_name") or "",
                    "no": bld.props.get("atlas_no") or "",
                    "name": bld.props.get("atlas_building_name") or "",
                },
                elevation=0.0,
                thickness=max(0.0, float(bld.height_m)),
            )
        )
        tris = _triangulate_earclip(ring)
        h = max(1.5, bld.height_m)
        for i0, i1, i2 in tris:
            p0 = ring[i0]
            p1 = ring[i1]
            p2 = ring[i2]
            a = (p0[0], p0[1], h)
            b = (p1[0], p1[1], h)
            c = (p2[0], p2[1], h)
            entities.extend(_dxf_3dface(a, b, c, c, layer="BUILDINGS_3D"))
        n = len(ring)
        for i in range(n):
            p0 = ring[i]
            p1 = ring[(i + 1) % n]
            b0 = (p0[0], p0[1], 0.0)
            b1 = (p1[0], p1[1], 0.0)
            t1 = (p1[0], p1[1], h)
            t0 = (p0[0], p0[1], h)
            entities.extend(_dxf_3dface(b0, b1, t1, t0, layer="BUILDINGS_3D"))

    entities.extend(_dxf_footer())
    return "\n".join(entities) + "\n"


def export_dxf_2d_layer(data: ModelData, layer_kind: str, include_road_edges: bool = True) -> str:
    entities = _dxf_header()
    if layer_kind == "roads":
        for road in data.roads:
            if len(road.coords_xy) < 2:
                continue
            attrs = {
                "type": "road_center",
                "width_m": f"{road.width_m:.2f}",
                "class": _get_prop(road.props, "highway", "class", "road_classification", "roadClassification") or "",
                "name": road.props.get("atlas_name") or "",
            }
            entities.extend(_dxf_lwpolyline(road.coords_xy, layer="ROADS_CENTER", closed=False, attrs=attrs))
            if include_road_edges:
                half = max(0.5, road.width_m * 0.5)
                left, right = _offset_polyline(road.coords_xy, half)
                if len(left) >= 2:
                    entities.extend(_dxf_lwpolyline(left, layer="ROADS_EDGE", closed=False, attrs={"side": "left", "width_m": f"{road.width_m:.2f}"}))
                if len(right) >= 2:
                    entities.extend(_dxf_lwpolyline(right, layer="ROADS_EDGE", closed=False, attrs={"side": "right", "width_m": f"{road.width_m:.2f}"}))
    elif layer_kind == "railways":
        for rail in data.railways:
            if len(rail.coords_xy) < 2:
                continue
            entities.extend(
                _dxf_lwpolyline(
                    rail.coords_xy,
                    layer="RAILWAYS",
                    closed=False,
                    attrs={"type": "railway", "name": rail.props.get("atlas_name") or ""},
                )
            )
    elif layer_kind == "buildings":
        for bld in data.buildings:
            if len(bld.coords_xy) < 3:
                continue
            entities.extend(
                _dxf_lwpolyline(
                    bld.coords_xy,
                    layer="BUILDINGS",
                    closed=True,
                    attrs={
                        "height": f"{bld.height_m:.2f}",
                        "height_m": f"{bld.height_m:.2f}",
                        "heightm": f"{bld.height_m:.2f}",
                        "building_height": f"{bld.height_m:.2f}",
                        "RelHMax": f"{bld.height_m:.2f}",
                        "height_src": bld.height_source,
                        "type": "building",
                        "road_name": bld.props.get("atlas_road_name") or "",
                        "no": bld.props.get("atlas_no") or "",
                        "name": bld.props.get("atlas_building_name") or "",
                    },
                    elevation=0.0,
                    thickness=max(0.0, float(bld.height_m)),
                )
            )
    entities.extend(_dxf_footer())
    return "\n".join(entities) + "\n"


def export_dxf_buildings_for_soundplan(data: ModelData) -> str:
    entities = _dxf_header()
    for bld in data.buildings:
        ring = bld.coords_xy
        if len(ring) < 3:
            continue
        h = max(1.5, float(bld.height_m))
        attrs = {
            "height": f"{h:.2f}",
            "height_m": f"{h:.2f}",
            "heightm": f"{h:.2f}",
            "building_height": f"{h:.2f}",
            "RelHMax": f"{h:.2f}",
            "height_src": bld.height_source,
            "type": "building",
            "road_name": bld.props.get("atlas_road_name") or "",
            "no": bld.props.get("atlas_no") or "",
            "name": bld.props.get("atlas_building_name") or "",
        }
        # Keep a 2D footprint + thickness as a compatibility fallback.
        entities.extend(
            _dxf_lwpolyline(
                ring,
                layer="BUILDINGS_FOOTPRINT",
                closed=True,
                attrs=attrs,
                elevation=0.0,
                thickness=h,
            )
        )
        base3d = [(x, y, 0.0) for x, y in ring]
        roof3d = [(x, y, h) for x, y in ring]
        entities.extend(_dxf_polyline3d(base3d, layer="BUILDINGS_3D_BASE", closed=True, attrs=attrs))
        entities.extend(_dxf_polyline3d(roof3d, layer="BUILDINGS_3D_ROOF", closed=True, attrs=attrs))
        for i in range(len(ring)):
            x0, y0 = ring[i]
            entities.extend(
                _dxf_polyline3d(
                    [(x0, y0, 0.0), (x0, y0, h)],
                    layer="BUILDINGS_3D_VERT",
                    closed=False,
                )
            )

        # SoundPLAN and similar tools often honor explicit 3D faces more reliably than polyline thickness.
        tris = _triangulate_earclip(ring)
        for i0, i1, i2 in tris:
            p0 = ring[i0]
            p1 = ring[i1]
            p2 = ring[i2]
            a = (p0[0], p0[1], h)
            b = (p1[0], p1[1], h)
            c = (p2[0], p2[1], h)
            entities.extend(_dxf_3dface(a, b, c, c, layer="BUILDINGS_ROOF"))

        n = len(ring)
        for i in range(n):
            p0 = ring[i]
            p1 = ring[(i + 1) % n]
            b0 = (p0[0], p0[1], 0.0)
            b1 = (p1[0], p1[1], 0.0)
            t1 = (p1[0], p1[1], h)
            t0 = (p0[0], p0[1], h)
            entities.extend(_dxf_3dface(b0, b1, t1, t0, layer="BUILDINGS_WALLS"))

    entities.extend(_dxf_footer())
    return "\n".join(entities) + "\n"


def write_soundplan_package(base_dir: pathlib.Path, data: ModelData) -> dict[str, Any]:
    base_dir.mkdir(parents=True, exist_ok=True)
    roads_center = _prepare_roads_for_soundplan_export(data.roads, data.railways)
    soundplan_data = ModelData(
        utm_epsg=data.utm_epsg,
        center_xy=data.center_xy,
        bounds_xy=data.bounds_xy,
        roads=roads_center,
        railways=[],
        buildings=data.buildings,
    )
    (base_dir / "roads.dxf").write_text(export_dxf_2d_layer(soundplan_data, "roads", include_road_edges=False), encoding="utf-8")
    (base_dir / "buildings.dxf").write_text(export_dxf_buildings_for_soundplan(soundplan_data), encoding="utf-8")

    with (base_dir / "roads_attributes.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "name", "width_m", "class"])
        for i, road in enumerate(soundplan_data.roads, start=1):
            w.writerow(
                [
                    i,
                    road.props.get("atlas_name") or "",
                    f"{road.width_m:.2f}",
                    _get_prop(road.props, "highway", "class", "road_classification", "roadClassification") or "",
                ]
            )

    with (base_dir / "buildings_attributes.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "height", "height_m", "height_source", "road_name", "no", "building_name", "levels_hint"])
        for i, bld in enumerate(data.buildings, start=1):
            w.writerow(
                [
                    i,
                    f"{bld.height_m:.2f}",
                    f"{bld.height_m:.2f}",
                    bld.height_source,
                    bld.props.get("atlas_road_name") or "",
                    bld.props.get("atlas_no") or "",
                    bld.props.get("atlas_building_name") or "",
                    _get_prop(bld.props, "building:levels", "levels") or "",
                ]
            )

    summary = {
        "crs": f"EPSG:{soundplan_data.utm_epsg}",
        "note": "WGS84 / UTM zone derived from export centre. No terrain surface included.",
        "roads": len(soundplan_data.roads),
        "buildings": len(soundplan_data.buildings),
        "railways": len(soundplan_data.railways),
    }
    lines = [
        "Atlas Pro SoundPLAN package",
        f"CRS: {summary['crs']}",
        summary["note"],
        f"Road features: {summary['roads']}",
        f"Building features: {summary['buildings']}",
        "Rail features: 0 (excluded for SoundPLAN road-only transport export)",
        "buildings.dxf contains explicit 3D building geometry (3DFACE roof/walls) and footprint thickness metadata.",
        "DXF entity attributes are stored in XDATA under APPID 'ATLASPRO'.",
        "CSV attribute tables are included for direct ingestion workflows.",
    ]
    (base_dir / "README.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary
