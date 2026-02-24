from __future__ import annotations

import csv
import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


Point2 = Tuple[float, float]
Point3 = Tuple[float, float, float]


@dataclass
class ExportResult:
    output_path: Path
    is_dir: bool
    readme_path: Path
    message: str
    logs: List[str]


@dataclass
class ExportContext:
    format: str
    zone: int
    northern: bool
    epsg: int
    axis_convention: str
    units: str
    shift_origin: bool
    origin_offset: Point3


class ExportLogger:
    def __init__(self) -> None:
        self.lines: List[str] = []
        self.height_fallback_count: int = 0
        self.repaired_geometries: int = 0
        self.skipped_geometries: int = 0
        self.road_pairs_collapsed: int = 0

    def info(self, msg: str) -> None:
        self.lines.append(msg)

    def warn(self, msg: str) -> None:
        self.lines.append(f"WARN: {msg}")


def _is_excluded_height_key(key: Any) -> bool:
    k = _normalize_key(key)
    if any(tok in k for tok in ("terrain", "elev", "altitude", "surface", "datum", "ceiling", "depth")):
        return True
    if "ground" in k and "aboveground" not in k and "heightaboveground" not in k and "building" not in k:
        return True
    return False


def export_model_package(meta: Dict[str, Any], output_dir: Path) -> ExportResult:
    logger = ExportLogger()
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    fmt = str(meta.get("format") or "").strip().lower()
    if fmt not in {"dae", "obj", "dxf", "soundplan"}:
        raise ValueError(f"Unsupported export format: {fmt!r}")

    center = meta.get("export_center") or [0.0, 0.0]
    try:
        center_lon = float(center[0])
        center_lat = float(center[1])
    except Exception as exc:
        raise ValueError("Invalid export_center") from exc

    zone = _utm_zone_from_lon(center_lon)
    northern = center_lat >= 0.0
    epsg = (32600 if northern else 32700) + zone

    shift_origin = fmt in {"dae", "obj"}
    axis_convention = str(
        ((meta.get("options") or {}).get("axis_convention") or "X=East, Y=North, Z=Up")
    )

    logger.info(
        f"Export context: format={fmt}, UTM zone={zone}, hemisphere={'north' if northern else 'south'}, EPSG={epsg}"
    )
    logger.info(f"Axis convention: {axis_convention}")

    feature_list = _extract_features(meta)
    logger.info(f"Input features: {len(feature_list)}")

    options = _normalized_options(meta)

    entities = _build_entities(feature_list, zone, northern, options, logger)
    buildings = entities["buildings"]
    roads = entities["roads"]
    railways = entities["railways"]

    logger.info(
        "Entity counts after hygiene: "
        f"buildings={len(buildings)}, roads={len(roads)}, railways={len(railways)}"
    )

    all_xy = _collect_all_xy(buildings, roads, railways)
    if shift_origin and all_xy:
        min_x = min(pt[0] for pt in all_xy)
        max_x = max(pt[0] for pt in all_xy)
        min_y = min(pt[1] for pt in all_xy)
        max_y = max(pt[1] for pt in all_xy)
        origin_offset = ((min_x + max_x) * 0.5, (min_y + max_y) * 0.5, 0.0)
        logger.info(
            "Origin strategy: local shift enabled for numeric stability "
            f"(offset E={origin_offset[0]:.3f}, N={origin_offset[1]:.3f})"
        )
    else:
        origin_offset = (0.0, 0.0, 0.0)
        logger.info("Origin strategy: absolute UTM coordinates")

    ctx = ExportContext(
        format=fmt,
        zone=zone,
        northern=northern,
        epsg=epsg,
        axis_convention=axis_convention,
        units="metres",
        shift_origin=shift_origin,
        origin_offset=origin_offset,
    )

    selection_log = meta.get("selection_log") if isinstance(meta.get("selection_log"), list) else []

    if fmt == "obj":
        output_path = output_dir / "atlas_export.obj"
        _write_obj(output_path, buildings, roads, railways, ctx, logger)
        readme_path = _write_readme(output_dir, ctx, logger, selection_log, road_norm_note=None)
        _write_metadata_json(output_dir, ctx, meta)
        return ExportResult(
            output_path=output_path,
            is_dir=False,
            readme_path=readme_path,
            message="OBJ export complete",
            logs=logger.lines,
        )

    if fmt == "dae":
        output_path = output_dir / "atlas_export.dae"
        _write_dae(output_path, buildings, roads, railways, ctx, logger)
        readme_path = _write_readme(output_dir, ctx, logger, selection_log, road_norm_note=None)
        _write_metadata_json(output_dir, ctx, meta)
        return ExportResult(
            output_path=output_path,
            is_dir=False,
            readme_path=readme_path,
            message="DAE export complete",
            logs=logger.lines,
        )

    if fmt == "dxf":
        output_path = output_dir / "atlas_export.dxf"
        _write_generic_dxf(output_path, buildings, roads, railways, ctx, logger, meta)
        readme_path = _write_readme(output_dir, ctx, logger, selection_log, road_norm_note=None)
        _write_metadata_json(output_dir, ctx, meta)
        return ExportResult(
            output_path=output_path,
            is_dir=False,
            readme_path=readme_path,
            message="DXF export complete",
            logs=logger.lines,
        )

    # SoundPLAN package
    road_norm_note = "SoundPLAN road normalization: no candidate edge pairs were collapsed."
    if roads:
        roads = _collapse_soundplan_road_edges(roads, logger)
        if logger.road_pairs_collapsed > 0:
            road_norm_note = (
                "SoundPLAN road normalization: "
                f"collapsed {logger.road_pairs_collapsed} likely carriageway edge pair(s) into centerlines."
            )

    _write_soundplan_package(output_dir, buildings, roads, railways, ctx, logger)
    readme_path = _write_readme(output_dir, ctx, logger, selection_log, road_norm_note=road_norm_note)
    _write_metadata_json(output_dir, ctx, meta)

    return ExportResult(
        output_path=output_dir,
        is_dir=True,
        readme_path=readme_path,
        message="SoundPLAN package export complete",
        logs=logger.lines,
    )


def _normalized_options(meta: Dict[str, Any]) -> Dict[str, Any]:
    opts = meta.get("options") if isinstance(meta.get("options"), dict) else {}
    return {
        "include_buildings": bool(opts.get("include_buildings", True)),
        "include_roads": bool(opts.get("include_roads", True)),
        "include_railways": bool(opts.get("include_railways", True)),
        "triangulate_polygons": bool(opts.get("triangulate_polygons", True)),
        "repair_invalid_geometries": bool(opts.get("repair_invalid_geometries", True)),
        "merge_vertices_epsilon_m": float(opts.get("merge_vertices_epsilon_m", 0.01) or 0.01),
    }


def _extract_features(meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    features = meta.get("features")
    if isinstance(features, dict):
        if features.get("type") == "FeatureCollection" and isinstance(features.get("features"), list):
            return [f for f in features.get("features", []) if isinstance(f, dict)]
        if isinstance(features.get("features"), list):
            return [f for f in features.get("features", []) if isinstance(f, dict)]
    if isinstance(features, list):
        return [f for f in features if isinstance(f, dict)]
    return []


def _build_entities(
    features: List[Dict[str, Any]],
    zone: int,
    northern: bool,
    options: Dict[str, Any],
    logger: ExportLogger,
) -> Dict[str, List[Dict[str, Any]]]:
    buildings: List[Dict[str, Any]] = []
    roads: List[Dict[str, Any]] = []
    railways: List[Dict[str, Any]] = []

    for feat in features:
        geom = feat.get("geometry") if isinstance(feat.get("geometry"), dict) else None
        if not geom:
            logger.skipped_geometries += 1
            logger.warn("Skipped feature with missing geometry")
            continue

        props = feat.get("properties") if isinstance(feat.get("properties"), dict) else {}
        kind = _classify_feature_kind(feat, props)

        if kind == "building" and not options["include_buildings"]:
            continue
        if kind == "road" and not options["include_roads"]:
            continue
        if kind == "railway" and not options["include_railways"]:
            continue
        if kind not in {"building", "road", "railway"}:
            continue

        geom_type = str(geom.get("type") or "")

        if kind == "building":
            if geom_type not in {"Polygon", "MultiPolygon"}:
                continue
            height_payload = _extract_building_height(props, logger)
            if not height_payload:
                # Building without usable height evidence is intentionally skipped for hygiene.
                continue
            polygons = _geom_to_polygons_utm(geom, zone, northern, options, logger)
            if not polygons:
                continue

            building_name = _first_non_empty(
                props,
                ["building_name", "name", "Name", "BUILDING_NAME", "organisation_name", "ORGANISATION_NAME"],
            )
            house_no = _first_non_empty(props, ["no", "house_number", "number", "NO", "HOUSE_NUMBER"])
            road_name = _first_non_empty(
                props,
                ["road_name", "street", "road", "thoroughfare", "ROAD_NAME", "STREET"],
            )
            atlas_id = _stable_id("BLD", kind, geom, props)

            buildings.append(
                {
                    "atlas_id": atlas_id,
                    "polygons": polygons,
                    "height_m": height_payload["height_m"],
                    "height_source": height_payload["height_source"],
                    "floors_est": height_payload["floors_est"],
                    "building_name": building_name,
                    "no": house_no,
                    "road_name": road_name,
                    "props": props,
                    "source_layer": str(props.get("__source_layer") or ""),
                }
            )
            logger.info(
                f"Building height source: atlas_id={atlas_id}, "
                f"height_m={height_payload['height_m']:.3f}, "
                f"source={height_payload['height_source']}, "
                f"floors_est={height_payload['floors_est']}"
            )
            continue

        if kind in {"road", "railway"}:
            if geom_type not in {"LineString", "MultiLineString"}:
                continue
            lines = _geom_to_lines_utm(geom, zone, northern, options, logger)
            if not lines:
                continue
            name = _first_non_empty(props, ["name", "Name", "road_name", "ROAD_NAME", "street"])
            road_class = _first_non_empty(
                props,
                ["class", "CLASS", "road_class", "ROAD_CLASS", "type", "TYPE", "classification"],
            )
            line_type = _first_non_empty(props, ["type", "TYPE", "railway", "RAILWAY"]) if kind == "railway" else ""
            width_m = _extract_line_width(props)

            for i, line in enumerate(lines):
                atlas_id = _stable_id(f"{'RDL' if kind == 'road' else 'RLY'}{i}", kind, {"type": "LineString", "coordinates": line}, props)
                payload = {
                    "atlas_id": atlas_id,
                    "points": line,
                    "name": name,
                    "class": road_class,
                    "type": line_type,
                    "width_m": width_m,
                    "props": props,
                }
                if kind == "road":
                    roads.append(payload)
                else:
                    railways.append(payload)

    # Final building hygiene pass
    cleaned_buildings: List[Dict[str, Any]] = []
    for b in buildings:
        if not _is_building_exportable(b):
            continue
        cleaned_buildings.append(b)

    if cleaned_buildings:
        src_counts: Dict[str, int] = {}
        min_h = float("inf")
        max_h = 0.0
        for b in cleaned_buildings:
            src = str(b.get("height_source") or "none")
            src_counts[src] = src_counts.get(src, 0) + 1
            h = float(b.get("height_m") or 0.0)
            if h > 0:
                min_h = min(min_h, h)
                max_h = max(max_h, h)
        src_blob = ", ".join(f"{k}:{v}" for k, v in sorted(src_counts.items(), key=lambda kv: (-kv[1], kv[0])))
        if min_h != float("inf"):
            logger.info(
                "Building height summary: "
                f"count={len(cleaned_buildings)}, min_m={min_h:.3f}, max_m={max_h:.3f}, "
                f"fallback_count={logger.height_fallback_count}, sources={src_blob}"
            )
        else:
            logger.info(
                "Building height summary: "
                f"count={len(cleaned_buildings)}, fallback_count={logger.height_fallback_count}, sources={src_blob}"
            )

    return {"buildings": cleaned_buildings, "roads": roads, "railways": railways}


def _classify_feature_kind(feature: Dict[str, Any], props: Dict[str, Any]) -> str:
    explicit = str(props.get("__atlas_kind") or "").strip().lower()
    if explicit in {"building", "road", "railway"}:
        return explicit

    layer_id = str(props.get("__layer_id") or "").lower()
    src_layer = str(props.get("__source_layer") or "").lower()
    geom_type = str((feature.get("geometry") or {}).get("type") or "")

    def _blob() -> str:
        parts = [layer_id, src_layer]
        for key in ("feature_type", "FEATURE_TYPE", "descriptivegroup", "descriptiveterm", "theme", "class", "type"):
            val = props.get(key)
            if val is None:
                continue
            parts.append(str(val).lower())
        return " | ".join(parts)

    blob = _blob()

    is_line = geom_type in {"LineString", "MultiLineString"}
    is_poly = geom_type in {"Polygon", "MultiPolygon"}

    if is_line and ("rail" in blob or "railway" in blob):
        return "railway"

    if is_line and (
        "road" in blob
        or "motorway" in blob
        or "carriageway" in blob
        or "street" in blob
        or "trunk" in blob
        or "primary" in blob
        or "secondary" in blob
    ):
        return "road"

    if is_poly:
        if any(x in blob for x in ("parcel", "hardstanding", "platform")):
            return ""
        if "building" in blob:
            return "building"
        if "topographicarea" in blob and "building" in blob:
            return "building"
        # Last-resort: polygon with likely height evidence
        if _has_height_evidence(props):
            return "building"

    return ""


def _is_building_exportable(building: Dict[str, Any]) -> bool:
    src_layer = str(building.get("source_layer") or "").lower()
    blob = src_layer
    if any(x in blob for x in ("parcel", "hardstanding", "platform")):
        return False
    h = float(building.get("height_m") or 0.0)
    if h <= 0.0:
        return False
    return True


def _has_height_evidence(props: Dict[str, Any]) -> bool:
    norm_keys = {_normalize_key(k) for k in props.keys()}
    direct_candidates = {
        "atlasheightm",
        "relhmax",
        "height",
        "heightm",
        "buildingheight",
        "buildinglevels",
        "storeys",
        "floors",
    }
    if any(c in norm_keys for c in direct_candidates):
        return True
    for key in norm_keys:
        if _is_excluded_height_key(key):
            continue
        if "relhmax" in key and "min" not in key:
            return True
        if key.startswith("relh"):
            if "min" in key:
                continue
            return True
        if "height" in key:
            if "minheight" in key or "heightmin" in key:
                continue
            return True
    return False


def _extract_building_height(props: Dict[str, Any], logger: ExportLogger) -> Optional[Dict[str, Any]]:
    norm_map: Dict[str, Any] = {}
    for key, value in props.items():
        norm_map[_normalize_key(key)] = value

    level_fields = [
        "buildinglevels",
        "numberoflevels",
        "storeys",
        "floors",
        "numstoreys",
        "numfloors",
        "buildingstoreys",
        "numberofstoreys",
        "atlasfloorsest",
    ]
    levels_value = None
    chosen_level_field = None
    for field in level_fields:
        if field in norm_map:
            lv = _parse_numeric(norm_map.get(field))
            if lv and lv > 0 and lv <= 200:
                levels_value = lv
                chosen_level_field = field
                break

    # 1) Explicit Atlas injection
    atlas_h = _parse_numeric(norm_map.get("atlasheightm"))
    if atlas_h and atlas_h > 0:
        h = atlas_h
        floors = _estimate_floors(h, explicit_levels=levels_value)
        return {"height_m": h, "height_source": "atlas_height_m", "floors_est": floors}

    # 2) RelHMax variants
    relh_keys = {
        "relhmax",
        "relhmaxm",
        "relhmaximum",
        "relativeheightmax",
        "reliefheightmax",
    }
    for k in relh_keys:
        if k in norm_map:
            h = _parse_numeric(norm_map.get(k))
            if h and h > 0:
                floors = _estimate_floors(h, explicit_levels=levels_value)
                return {"height_m": h, "height_source": "os_relhmax", "floors_est": floors}
    # additional defensive variants (e.g. prefixed keys such as os_relhmax_value)
    for field in sorted(norm_map.keys()):
        if "relhmax" not in field:
            continue
        if "min" in field:
            continue
        if _is_excluded_height_key(field):
            continue
        h = _parse_numeric(norm_map.get(field))
        if h and h > 0:
            floors = _estimate_floors(h, explicit_levels=levels_value)
            return {"height_m": h, "height_source": "os_relhmax", "floors_est": floors}

    # 3) Other explicit height fields
    explicit_height_fields = [
        "height",
        "heightm",
        "buildingheight",
        "buildingheightm",
        "measuredheight",
        "eavesheight",
        "roofheight",
        "zmax",
        "maxheight",
    ]
    for field in explicit_height_fields:
        if field in norm_map:
            raw = norm_map.get(field)
            h = _parse_numeric(raw)
            if h and h > 0:
                source = f"height_field:{field}"
                floors = _estimate_floors(h, explicit_levels=levels_value)
                return {"height_m": h, "height_source": source, "floors_est": floors}

    # 3b) Generic height-like fields (defensive for inconsistent OS schemas)
    scanned_fields = set(relh_keys).union(explicit_height_fields).union({"atlasheightm"})
    for field in sorted(norm_map.keys()):
        if field in scanned_fields:
            continue
        if not (field.startswith("relh") or "height" in field):
            continue
        if "minrelh" in field or "minheight" in field or "heightmin" in field:
            continue
        if _is_excluded_height_key(field):
            continue
        h = _parse_numeric(norm_map.get(field))
        if h and h > 0:
            if h > 120 and not any(tok in field for tok in ("building", "roof", "eaves", "relhmax")):
                continue
            source = f"height_field:{field}"
            floors = _estimate_floors(h, explicit_levels=levels_value)
            return {"height_m": h, "height_source": source, "floors_est": floors}

    # 4) levels x floor-height
    if levels_value and levels_value > 0:
        h28 = levels_value * 2.8
        h30 = levels_value * 3.0
        int28 = round(h28 / 2.8)
        int30 = round(h30 / 3.0)
        err28 = abs((h28 / 2.8) - int28)
        err30 = abs((h30 / 3.0) - int30)
        h = h30 if err30 <= err28 else h28
        if h > 500:
            h = 500.0
        floors = max(1, int(round(levels_value)))
        return {
            "height_m": h,
            "height_source": f"levels_x_floor_height:{chosen_level_field}",
            "floors_est": floors,
        }

    # 5) Last fallback only (ancillary/shed-like massing default)
    fallback_h = 3.0
    logger.height_fallback_count += 1
    logger.warn("Fallback building height used (3.0m) due to missing explicit height/levels")
    return {"height_m": fallback_h, "height_source": "fallback_default", "floors_est": _estimate_floors(fallback_h)}


def _estimate_floors(height_m: float, explicit_levels: Optional[float] = None) -> int:
    if explicit_levels and explicit_levels > 0:
        return max(1, int(round(explicit_levels)))
    cand28 = max(1, int(round(height_m / 2.8)))
    cand30 = max(1, int(round(height_m / 3.0)))
    err28 = abs((height_m / 2.8) - cand28)
    err30 = abs((height_m / 3.0) - cand30)
    return cand28 if err28 <= err30 else cand30


def _geom_to_lines_utm(
    geom: Dict[str, Any],
    zone: int,
    northern: bool,
    options: Dict[str, Any],
    logger: ExportLogger,
) -> List[List[Point2]]:
    gtype = str(geom.get("type") or "")
    coords = geom.get("coordinates")
    out: List[List[Point2]] = []

    if gtype == "LineString" and isinstance(coords, list):
        line = _to_utm_line(coords, zone, northern, options)
        if line:
            out.append(line)
        return out

    if gtype == "MultiLineString" and isinstance(coords, list):
        for seg in coords:
            if not isinstance(seg, list):
                continue
            line = _to_utm_line(seg, zone, northern, options)
            if line:
                out.append(line)
        return out

    logger.skipped_geometries += 1
    logger.warn(f"Unsupported line geometry type: {gtype}")
    return out


def _to_utm_line(coords: List[Any], zone: int, northern: bool, options: Dict[str, Any]) -> List[Point2]:
    out: List[Point2] = []
    eps = float(options.get("merge_vertices_epsilon_m", 0.01) or 0.01)
    for pt in coords:
        lon, lat = _lonlat_from_coord(pt)
        if lon is None or lat is None:
            continue
        x, y = _lonlat_to_utm(lon, lat, zone, northern)
        if out and _distance2(out[-1], (x, y)) <= eps * eps:
            continue
        out.append((x, y))
    if len(out) < 2:
        return []
    return out


def _geom_to_polygons_utm(
    geom: Dict[str, Any],
    zone: int,
    northern: bool,
    options: Dict[str, Any],
    logger: ExportLogger,
) -> List[Dict[str, Any]]:
    gtype = str(geom.get("type") or "")
    coords = geom.get("coordinates")
    result: List[Dict[str, Any]] = []

    if gtype == "Polygon" and isinstance(coords, list):
        poly = _to_utm_polygon(coords, zone, northern, options, logger)
        if poly:
            result.append(poly)
        return result

    if gtype == "MultiPolygon" and isinstance(coords, list):
        for poly_coords in coords:
            if not isinstance(poly_coords, list):
                continue
            poly = _to_utm_polygon(poly_coords, zone, northern, options, logger)
            if poly:
                result.append(poly)
        return result

    logger.skipped_geometries += 1
    logger.warn(f"Unsupported polygon geometry type: {gtype}")
    return result


def _to_utm_polygon(
    polygon_coords: List[Any],
    zone: int,
    northern: bool,
    options: Dict[str, Any],
    logger: ExportLogger,
) -> Optional[Dict[str, Any]]:
    if not polygon_coords:
        return None

    rings: List[List[Point2]] = []
    for raw_ring in polygon_coords:
        if not isinstance(raw_ring, list):
            continue
        ring = _to_utm_ring(raw_ring, zone, northern, options)
        if ring:
            rings.append(ring)

    if not rings:
        return None

    outer = rings[0]
    holes = rings[1:]

    if len(outer) < 3:
        logger.skipped_geometries += 1
        logger.warn("Skipped polygon with insufficient outer-ring vertices")
        return None

    # Defensive ring repairs
    repaired = False
    if _signed_area(outer) < 0:
        outer = list(reversed(outer))
        repaired = True

    cleaned_holes: List[List[Point2]] = []
    for hole in holes:
        if len(hole) < 3:
            repaired = True
            continue
        if _signed_area(hole) > 0:
            hole = list(reversed(hole))
            repaired = True
        # only keep holes whose first point is inside the outer ring
        if not _point_in_polygon(hole[0], outer):
            repaired = True
            continue
        cleaned_holes.append(hole)

    if repaired:
        logger.repaired_geometries += 1

    if abs(_signed_area(outer)) < 0.001:
        logger.skipped_geometries += 1
        logger.warn("Skipped polygon with near-zero area")
        return None

    return {"outer": outer, "holes": cleaned_holes}


def _to_utm_ring(raw_ring: List[Any], zone: int, northern: bool, options: Dict[str, Any]) -> List[Point2]:
    pts: List[Point2] = []
    eps = float(options.get("merge_vertices_epsilon_m", 0.01) or 0.01)
    for raw in raw_ring:
        lon, lat = _lonlat_from_coord(raw)
        if lon is None or lat is None:
            continue
        x, y = _lonlat_to_utm(lon, lat, zone, northern)
        p = (x, y)
        if pts and _distance2(pts[-1], p) <= eps * eps:
            continue
        pts.append(p)

    if len(pts) >= 2 and _distance2(pts[0], pts[-1]) <= eps * eps:
        pts.pop()

    # remove repeated vertices in non-consecutive positions (light cleanup)
    unique: List[Point2] = []
    seen = set()
    for p in pts:
        key = (round(p[0], 3), round(p[1], 3))
        if key in seen:
            continue
        seen.add(key)
        unique.append(p)

    return unique if len(unique) >= 3 else []


def _write_obj(
    path: Path,
    buildings: List[Dict[str, Any]],
    roads: List[Dict[str, Any]],
    railways: List[Dict[str, Any]],
    ctx: ExportContext,
    logger: ExportLogger,
) -> None:
    verts: List[Point3] = []
    faces: List[Tuple[int, int, int]] = []
    lines: List[Tuple[str, List[int]]] = []

    def add_vertex(p: Point3) -> int:
        verts.append(p)
        return len(verts)

    def shift_xy(x: float, y: float) -> Tuple[float, float]:
        return (x - ctx.origin_offset[0], y - ctx.origin_offset[1]) if ctx.shift_origin else (x, y)

    # Buildings as closed solids (walls + roof + floor)
    for b in buildings:
        h = float(b.get("height_m") or 0.0)
        if h <= 0.0:
            continue
        for poly in b.get("polygons", []):
            outer = poly.get("outer") or []
            holes = poly.get("holes") or []
            if len(outer) < 3:
                continue

            roof_tris = _triangulate_polygon_with_holes(outer, holes)
            if not roof_tris:
                logger.warn(f"Roof triangulation fallback failed for building {b.get('atlas_id')}")

            for tri in roof_tris:
                i1 = add_vertex((*shift_xy(tri[0][0], tri[0][1]), h))
                i2 = add_vertex((*shift_xy(tri[1][0], tri[1][1]), h))
                i3 = add_vertex((*shift_xy(tri[2][0], tri[2][1]), h))
                faces.append((i1, i2, i3))

                # floor (reverse winding)
                j1 = add_vertex((*shift_xy(tri[0][0], tri[0][1]), 0.0))
                j2 = add_vertex((*shift_xy(tri[2][0], tri[2][1]), 0.0))
                j3 = add_vertex((*shift_xy(tri[1][0], tri[1][1]), 0.0))
                faces.append((j1, j2, j3))

            for ring in [outer] + list(holes):
                n = len(ring)
                if n < 3:
                    continue
                for i in range(n):
                    a = ring[i]
                    c = ring[(i + 1) % n]
                    if _distance2(a, c) < 1e-8:
                        continue
                    a0 = add_vertex((*shift_xy(a[0], a[1]), 0.0))
                    c0 = add_vertex((*shift_xy(c[0], c[1]), 0.0))
                    ch = add_vertex((*shift_xy(c[0], c[1]), h))
                    ah = add_vertex((*shift_xy(a[0], a[1]), h))
                    faces.append((a0, c0, ch))
                    faces.append((a0, ch, ah))

    # Roads/Railways as linework at Z=0
    for name, collection in (("ROADS", roads), ("RAILWAYS", railways)):
        for line in collection:
            points = line.get("points") or []
            if len(points) < 2:
                continue
            idxs: List[int] = []
            for pt in points:
                idxs.append(add_vertex((*shift_xy(pt[0], pt[1]), 0.0)))
            lines.append((name, idxs))

    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("# Atlas Pro OBJ export\n")
        fh.write(f"# EPSG:{ctx.epsg}\n")
        fh.write(f"# Units: {ctx.units}\n")
        fh.write(f"# Axis: {ctx.axis_convention}\n")
        if ctx.shift_origin:
            fh.write(
                "# Origin offset (absolute UTM): "
                f"E={ctx.origin_offset[0]:.3f}, N={ctx.origin_offset[1]:.3f}, Z={ctx.origin_offset[2]:.3f}\n"
            )
        for v in verts:
            fh.write(f"v {v[0]:.6f} {v[1]:.6f} {v[2]:.6f}\n")

        fh.write("g BUILDINGS\n")
        for tri in faces:
            fh.write(f"f {tri[0]} {tri[1]} {tri[2]}\n")

        for layer_name, idxs in lines:
            fh.write(f"g {layer_name}\n")
            fh.write("l " + " ".join(str(i) for i in idxs) + "\n")


def _write_dae(
    path: Path,
    buildings: List[Dict[str, Any]],
    roads: List[Dict[str, Any]],
    railways: List[Dict[str, Any]],
    ctx: ExportContext,
    logger: ExportLogger,
) -> None:
    # Build triangle mesh and segmented line arrays.
    tri_positions: List[Point3] = []
    tri_indices: List[int] = []

    road_positions: List[Point3] = []
    road_pairs: List[Tuple[int, int]] = []

    rail_positions: List[Point3] = []
    rail_pairs: List[Tuple[int, int]] = []

    def shift_xy(x: float, y: float) -> Tuple[float, float]:
        return (x - ctx.origin_offset[0], y - ctx.origin_offset[1]) if ctx.shift_origin else (x, y)

    def add_tri_vertex(p: Point3) -> int:
        tri_positions.append(p)
        return len(tri_positions) - 1

    for b in buildings:
        h = float(b.get("height_m") or 0.0)
        if h <= 0.0:
            continue
        for poly in b.get("polygons", []):
            outer = poly.get("outer") or []
            holes = poly.get("holes") or []
            roof_tris = _triangulate_polygon_with_holes(outer, holes)
            for tri in roof_tris:
                i1 = add_tri_vertex((*shift_xy(tri[0][0], tri[0][1]), h))
                i2 = add_tri_vertex((*shift_xy(tri[1][0], tri[1][1]), h))
                i3 = add_tri_vertex((*shift_xy(tri[2][0], tri[2][1]), h))
                tri_indices.extend([i1, i2, i3])

                j1 = add_tri_vertex((*shift_xy(tri[0][0], tri[0][1]), 0.0))
                j2 = add_tri_vertex((*shift_xy(tri[2][0], tri[2][1]), 0.0))
                j3 = add_tri_vertex((*shift_xy(tri[1][0], tri[1][1]), 0.0))
                tri_indices.extend([j1, j2, j3])

            for ring in [outer] + list(holes):
                n = len(ring)
                if n < 3:
                    continue
                for i in range(n):
                    a = ring[i]
                    c = ring[(i + 1) % n]
                    a0 = add_tri_vertex((*shift_xy(a[0], a[1]), 0.0))
                    c0 = add_tri_vertex((*shift_xy(c[0], c[1]), 0.0))
                    ch = add_tri_vertex((*shift_xy(c[0], c[1]), h))
                    ah = add_tri_vertex((*shift_xy(a[0], a[1]), h))
                    tri_indices.extend([a0, c0, ch, a0, ch, ah])

    def _append_line_segments(collection: List[Dict[str, Any]], points_list: List[Point3], pairs_list: List[Tuple[int, int]]) -> None:
        for line in collection:
            pts = line.get("points") or []
            if len(pts) < 2:
                continue
            local_ids: List[int] = []
            for p in pts:
                x, y = shift_xy(p[0], p[1])
                points_list.append((x, y, 0.0))
                local_ids.append(len(points_list) - 1)
            for i in range(len(local_ids) - 1):
                pairs_list.append((local_ids[i], local_ids[i + 1]))

    _append_line_segments(roads, road_positions, road_pairs)
    _append_line_segments(railways, rail_positions, rail_pairs)

    def _fmt_positions(values: List[Point3]) -> str:
        return " ".join(f"{p[0]:.6f} {p[1]:.6f} {p[2]:.6f}" for p in values)

    def _fmt_indices(values: Iterable[int]) -> str:
        return " ".join(str(v) for v in values)

    tri_count = len(tri_indices) // 3
    road_count = len(road_pairs)
    rail_count = len(rail_pairs)

    tri_pos_str = _fmt_positions(tri_positions)
    road_pos_str = _fmt_positions(road_positions)
    rail_pos_str = _fmt_positions(rail_positions)

    road_index_str = _fmt_indices(v for pair in road_pairs for v in pair)
    rail_index_str = _fmt_indices(v for pair in rail_pairs for v in pair)

    xml = f"""<?xml version=\"1.0\" encoding=\"utf-8\"?>
<COLLADA xmlns=\"http://www.collada.org/2005/11/COLLADASchema\" version=\"1.4.1\">
  <asset>
    <contributor><authoring_tool>Atlas Pro</authoring_tool></contributor>
    <unit name=\"meter\" meter=\"1\"/>
    <up_axis>Z_UP</up_axis>
  </asset>
  <library_geometries>
    <geometry id=\"buildings_geom\" name=\"BUILDINGS\">
      <mesh>
        <source id=\"buildings_positions\">
          <float_array id=\"buildings_positions_array\" count=\"{len(tri_positions) * 3}\">{tri_pos_str}</float_array>
          <technique_common>
            <accessor source=\"#buildings_positions_array\" count=\"{len(tri_positions)}\" stride=\"3\">
              <param name=\"X\" type=\"float\"/>
              <param name=\"Y\" type=\"float\"/>
              <param name=\"Z\" type=\"float\"/>
            </accessor>
          </technique_common>
        </source>
        <vertices id=\"buildings_vertices\">
          <input semantic=\"POSITION\" source=\"#buildings_positions\"/>
        </vertices>
        <triangles count=\"{tri_count}\">
          <input semantic=\"VERTEX\" source=\"#buildings_vertices\" offset=\"0\"/>
          <p>{_fmt_indices(tri_indices)}</p>
        </triangles>
      </mesh>
    </geometry>
    <geometry id=\"roads_geom\" name=\"ROADS\">
      <mesh>
        <source id=\"roads_positions\">
          <float_array id=\"roads_positions_array\" count=\"{len(road_positions) * 3}\">{road_pos_str}</float_array>
          <technique_common>
            <accessor source=\"#roads_positions_array\" count=\"{len(road_positions)}\" stride=\"3\">
              <param name=\"X\" type=\"float\"/>
              <param name=\"Y\" type=\"float\"/>
              <param name=\"Z\" type=\"float\"/>
            </accessor>
          </technique_common>
        </source>
        <vertices id=\"roads_vertices\"><input semantic=\"POSITION\" source=\"#roads_positions\"/></vertices>
        <lines count=\"{road_count}\">
          <input semantic=\"VERTEX\" source=\"#roads_vertices\" offset=\"0\"/>
          <p>{road_index_str}</p>
        </lines>
      </mesh>
    </geometry>
    <geometry id=\"rails_geom\" name=\"RAILWAYS\">
      <mesh>
        <source id=\"rails_positions\">
          <float_array id=\"rails_positions_array\" count=\"{len(rail_positions) * 3}\">{rail_pos_str}</float_array>
          <technique_common>
            <accessor source=\"#rails_positions_array\" count=\"{len(rail_positions)}\" stride=\"3\">
              <param name=\"X\" type=\"float\"/>
              <param name=\"Y\" type=\"float\"/>
              <param name=\"Z\" type=\"float\"/>
            </accessor>
          </technique_common>
        </source>
        <vertices id=\"rails_vertices\"><input semantic=\"POSITION\" source=\"#rails_positions\"/></vertices>
        <lines count=\"{rail_count}\">
          <input semantic=\"VERTEX\" source=\"#rails_vertices\" offset=\"0\"/>
          <p>{rail_index_str}</p>
        </lines>
      </mesh>
    </geometry>
  </library_geometries>
  <library_visual_scenes>
    <visual_scene id=\"Scene\" name=\"Scene\">
      <node id=\"buildings_node\"><instance_geometry url=\"#buildings_geom\"/></node>
      <node id=\"roads_node\"><instance_geometry url=\"#roads_geom\"/></node>
      <node id=\"rails_node\"><instance_geometry url=\"#rails_geom\"/></node>
    </visual_scene>
  </library_visual_scenes>
  <scene><instance_visual_scene url=\"#Scene\"/></scene>
</COLLADA>
"""

    path.write_text(xml, encoding="utf-8")


def _write_generic_dxf(
    path: Path,
    buildings: List[Dict[str, Any]],
    roads: List[Dict[str, Any]],
    railways: List[Dict[str, Any]],
    ctx: ExportContext,
    logger: ExportLogger,
    meta: Dict[str, Any],
) -> None:
    entities: List[Dict[str, Any]] = []

    for b in buildings:
        xdata = {
            "atlas_id": b.get("atlas_id", ""),
            "height_m": _fmt_float(b.get("height_m")),
            "height_source": b.get("height_source", ""),
            "floors_est": int(b.get("floors_est") or 0),
            "building_name": b.get("building_name", ""),
            "no": b.get("no", ""),
            "road_name": b.get("road_name", ""),
        }
        for poly in b.get("polygons", []):
            outer = poly.get("outer") or []
            if len(outer) < 3:
                continue
            entities.append({"layer": "BUILDINGS", "points": outer, "closed": True, "xdata": xdata})

    for r in roads:
        points = r.get("points") or []
        if len(points) < 2:
            continue
        xdata = {
            "atlas_id": r.get("atlas_id", ""),
            "name": r.get("name", ""),
            "class": r.get("class", ""),
            "width_m": _fmt_float(r.get("width_m")),
        }
        entities.append({"layer": "ROADS", "points": points, "closed": False, "xdata": xdata})

    for rl in railways:
        points = rl.get("points") or []
        if len(points) < 2:
            continue
        xdata = {
            "atlas_id": rl.get("atlas_id", ""),
            "name": rl.get("name", ""),
            "type": rl.get("type", ""),
        }
        entities.append({"layer": "RAILWAYS", "points": points, "closed": False, "xdata": xdata})

    bounds = _export_bounds_utm(meta, ctx)
    if bounds:
        entities.append({"layer": "EXPORT_BOUNDS", "points": bounds, "closed": True, "xdata": {"atlas_id": "EXPORT_BOUNDS"}})

    _write_ascii_dxf(path, entities, layer_names=["BUILDINGS", "ROADS", "RAILWAYS", "EXPORT_BOUNDS"])


def _write_soundplan_package(
    output_dir: Path,
    buildings: List[Dict[str, Any]],
    roads: List[Dict[str, Any]],
    railways: List[Dict[str, Any]],
    ctx: ExportContext,
    logger: ExportLogger,
) -> None:
    roads_dxf = output_dir / "roads.dxf"
    buildings_dxf = output_dir / "buildings.dxf"
    rails_dxf = output_dir / "railways.dxf"

    road_entities: List[Dict[str, Any]] = []
    for r in roads:
        points = r.get("points") or []
        if len(points) < 2:
            continue
        width = r.get("width_m")
        if not isinstance(width, (int, float)) or width <= 0:
            width = 7.0
        xdata = {
            "atlas_id": r.get("atlas_id", ""),
            "name": r.get("name", ""),
            "class": r.get("class", ""),
            "inferred_width_m": _fmt_float(width),
        }
        road_entities.append({"layer": "ROADS", "points": points, "closed": False, "xdata": xdata})

    building_entities: List[Dict[str, Any]] = []
    for b in buildings:
        xdata = {
            "atlas_id": b.get("atlas_id", ""),
            "height_m": _fmt_float(b.get("height_m")),
            "height_source": b.get("height_source", ""),
            "floors_est": int(b.get("floors_est") or 0),
            "building_name": b.get("building_name", ""),
            "no": b.get("no", ""),
            "road_name": b.get("road_name", ""),
        }
        for poly in b.get("polygons", []):
            outer = poly.get("outer") or []
            if len(outer) < 3:
                continue
            building_entities.append({"layer": "BUILDINGS", "points": outer, "closed": True, "xdata": xdata})

    rail_entities: List[Dict[str, Any]] = []
    for rl in railways:
        points = rl.get("points") or []
        if len(points) < 2:
            continue
        xdata = {
            "atlas_id": rl.get("atlas_id", ""),
            "name": rl.get("name", ""),
            "type": rl.get("type", ""),
        }
        rail_entities.append({"layer": "RAILWAYS", "points": points, "closed": False, "xdata": xdata})

    _write_ascii_dxf(roads_dxf, road_entities, layer_names=["ROADS"])
    _write_ascii_dxf(buildings_dxf, building_entities, layer_names=["BUILDINGS"])
    _write_ascii_dxf(rails_dxf, rail_entities, layer_names=["RAILWAYS"])

    _write_soundplan_csv_roads(output_dir / "roads_attributes.csv", roads)
    _write_soundplan_csv_buildings(output_dir / "buildings_attributes.csv", buildings)
    _write_soundplan_csv_railways(output_dir / "railways_attributes.csv", railways)


def _write_soundplan_csv_roads(path: Path, roads: List[Dict[str, Any]]) -> None:
    columns = ["atlas_id", "name", "class", "inferred_width_m", "centroid_e", "centroid_n"]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        for r in roads:
            pts = r.get("points") or []
            cx, cy = _line_centroid(pts)
            width = r.get("width_m")
            if not isinstance(width, (int, float)) or width <= 0:
                width = 7.0
            writer.writerow(
                {
                    "atlas_id": r.get("atlas_id", ""),
                    "name": r.get("name", ""),
                    "class": r.get("class", ""),
                    "inferred_width_m": _fmt_float(width),
                    "centroid_e": _fmt_float(cx),
                    "centroid_n": _fmt_float(cy),
                }
            )


def _write_soundplan_csv_buildings(path: Path, buildings: List[Dict[str, Any]]) -> None:
    columns = [
        "atlas_id",
        "height_m",
        "height_source",
        "floors_est",
        "building_name",
        "no",
        "road_name",
        "centroid_e",
        "centroid_n",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        for b in buildings:
            centroid = (0.0, 0.0)
            polys = b.get("polygons") or []
            if polys:
                centroid = _polygon_centroid(polys[0].get("outer") or [])
            writer.writerow(
                {
                    "atlas_id": b.get("atlas_id", ""),
                    "height_m": _fmt_float(b.get("height_m")),
                    "height_source": b.get("height_source", ""),
                    "floors_est": int(b.get("floors_est") or 0),
                    "building_name": b.get("building_name", ""),
                    "no": b.get("no", ""),
                    "road_name": b.get("road_name", ""),
                    "centroid_e": _fmt_float(centroid[0]),
                    "centroid_n": _fmt_float(centroid[1]),
                }
            )


def _write_soundplan_csv_railways(path: Path, railways: List[Dict[str, Any]]) -> None:
    columns = ["atlas_id", "name", "type", "centroid_e", "centroid_n"]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        for rl in railways:
            pts = rl.get("points") or []
            cx, cy = _line_centroid(pts)
            writer.writerow(
                {
                    "atlas_id": rl.get("atlas_id", ""),
                    "name": rl.get("name", ""),
                    "type": rl.get("type", ""),
                    "centroid_e": _fmt_float(cx),
                    "centroid_n": _fmt_float(cy),
                }
            )


def _write_ascii_dxf(path: Path, entities: List[Dict[str, Any]], layer_names: Sequence[str]) -> None:
    lines: List[str] = []

    def add(code: int, value: Any) -> None:
        lines.append(str(code))
        lines.append(str(value))

    # HEADER
    add(0, "SECTION")
    add(2, "HEADER")
    add(9, "$ACADVER")
    add(1, "AC1024")
    add(0, "ENDSEC")

    # TABLES (APPID + LAYER)
    add(0, "SECTION")
    add(2, "TABLES")

    add(0, "TABLE")
    add(2, "APPID")
    add(70, 1)
    add(0, "APPID")
    add(2, "ATLASPRO")
    add(70, 0)
    add(0, "ENDTAB")

    add(0, "TABLE")
    add(2, "LAYER")
    add(70, len(layer_names))
    for lname in layer_names:
        add(0, "LAYER")
        add(2, lname)
        add(70, 0)
        add(62, 7)
        add(6, "CONTINUOUS")
    add(0, "ENDTAB")

    add(0, "ENDSEC")

    # ENTITIES
    add(0, "SECTION")
    add(2, "ENTITIES")

    for ent in entities:
        pts = ent.get("points") or []
        if len(pts) < 2:
            continue
        closed = bool(ent.get("closed"))
        layer = str(ent.get("layer") or "0")
        xdata = ent.get("xdata") if isinstance(ent.get("xdata"), dict) else {}

        add(0, "LWPOLYLINE")
        add(100, "AcDbEntity")
        add(8, layer)
        add(100, "AcDbPolyline")
        add(90, len(pts))
        add(70, 1 if closed else 0)
        for p in pts:
            add(10, _fmt_float(p[0]))
            add(20, _fmt_float(p[1]))

        if xdata:
            add(1001, "ATLASPRO")
            for k, v in xdata.items():
                if v is None:
                    continue
                text = f"{k}={v}"
                for chunk in _chunk_text(text, 240):
                    add(1000, chunk)

    add(0, "ENDSEC")
    add(0, "EOF")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_readme(
    output_dir: Path,
    ctx: ExportContext,
    logger: ExportLogger,
    selection_log: Sequence[Any],
    road_norm_note: Optional[str],
) -> Path:
    readme = output_dir / "README.txt"

    hemi = "Northern" if ctx.northern else "Southern"
    origin_strategy = "Local origin shift" if ctx.shift_origin else "Absolute UTM"
    origin_line = (
        f"Origin offset (absolute UTM): E={ctx.origin_offset[0]:.3f}, N={ctx.origin_offset[1]:.3f}, Z={ctx.origin_offset[2]:.3f}"
        if ctx.shift_origin
        else "Origin offset: none"
    )

    lines: List[str] = [
        "Atlas Pro Export Package",
        "",
        f"EPSG: {ctx.epsg}",
        f"UTM zone: {ctx.zone} ({hemi} hemisphere)",
        f"Units: {ctx.units}",
        f"Axis orientation: {ctx.axis_convention}",
        f"Origin strategy: {origin_strategy}",
        origin_line,
        "",
        "Export notes:",
        "- Buildings are extruded using height_m.",
        "- Roads and railways are exported as centerline linework with Z=0.",
    ]

    if road_norm_note:
        lines.append(f"- {road_norm_note}")

    lines.extend(
        [
            "",
            "Selection log:",
        ]
    )

    if selection_log:
        for row in selection_log:
            lines.append(f"- {row}")
    else:
        lines.append("- No selection log supplied by client.")

    lines.extend(
        [
            "",
            "Validation log:",
        ]
    )
    if logger.lines:
        for msg in logger.lines:
            lines.append(f"- {msg}")
    else:
        lines.append("- No exporter log messages.")

    readme.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return readme


def _write_metadata_json(output_dir: Path, ctx: ExportContext, meta: Dict[str, Any]) -> None:
    payload = {
        "format": ctx.format,
        "epsg": ctx.epsg,
        "utm_zone": ctx.zone,
        "northern_hemisphere": ctx.northern,
        "units": ctx.units,
        "axis_convention": ctx.axis_convention,
        "origin_shifted": ctx.shift_origin,
        "origin_offset": {
            "easting": ctx.origin_offset[0],
            "northing": ctx.origin_offset[1],
            "z": ctx.origin_offset[2],
        },
        "export_center": meta.get("export_center"),
        "export_rect": meta.get("export_rect"),
        "layers_used": meta.get("layers_used", []),
    }
    (output_dir / "export_metadata.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _collect_all_xy(
    buildings: List[Dict[str, Any]], roads: List[Dict[str, Any]], railways: List[Dict[str, Any]]
) -> List[Point2]:
    out: List[Point2] = []
    for b in buildings:
        for poly in b.get("polygons", []):
            out.extend(poly.get("outer") or [])
            for h in poly.get("holes") or []:
                out.extend(h)
    for r in roads:
        out.extend(r.get("points") or [])
    for rl in railways:
        out.extend(rl.get("points") or [])
    return out


def _export_bounds_utm(meta: Dict[str, Any], ctx: ExportContext) -> Optional[List[Point2]]:
    rect = meta.get("export_rect")
    if not isinstance(rect, list) or len(rect) != 4:
        return None
    try:
        min_lon = float(rect[0])
        min_lat = float(rect[1])
        max_lon = float(rect[2])
        max_lat = float(rect[3])
    except Exception:
        return None

    bl = _lonlat_to_utm(min_lon, min_lat, ctx.zone, ctx.northern)
    br = _lonlat_to_utm(max_lon, min_lat, ctx.zone, ctx.northern)
    tr = _lonlat_to_utm(max_lon, max_lat, ctx.zone, ctx.northern)
    tl = _lonlat_to_utm(min_lon, max_lat, ctx.zone, ctx.northern)
    return [bl, br, tr, tl]


def _collapse_soundplan_road_edges(roads: List[Dict[str, Any]], logger: ExportLogger) -> List[Dict[str, Any]]:
    if len(roads) < 2:
        return roads

    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in roads:
        key = (
            str(r.get("name") or "").strip().lower(),
            str(r.get("class") or "").strip().lower(),
        )
        groups.setdefault(key, []).append(r)

    merged_result: List[Dict[str, Any]] = []

    for key, group in groups.items():
        used: set[int] = set()
        for i, a in enumerate(group):
            if i in used:
                continue
            best_j = None
            best_spacing = 1e18
            for j in range(i + 1, len(group)):
                if j in used:
                    continue
                b = group[j]
                if not _roads_may_merge(a, b):
                    continue
                spacing = _mean_line_spacing(a["points"], b["points"])
                if spacing < best_spacing:
                    best_spacing = spacing
                    best_j = j

            if best_j is None:
                if not a.get("width_m"):
                    a["width_m"] = _default_road_width(a)
                merged_result.append(a)
                continue

            b = group[best_j]
            centerline = _collapse_two_lines_to_centerline(a["points"], b["points"])
            if len(centerline) < 2:
                if not a.get("width_m"):
                    a["width_m"] = _default_road_width(a)
                merged_result.append(a)
                continue

            inferred_width = max(2.0, min(40.0, _mean_line_spacing(a["points"], b["points"])))
            merged = {
                "atlas_id": _stable_id(
                    "RDLM",
                    "road",
                    {"type": "LineString", "coordinates": centerline},
                    {"a": a.get("atlas_id", ""), "b": b.get("atlas_id", "")},
                ),
                "points": centerline,
                "name": a.get("name", "") or b.get("name", ""),
                "class": a.get("class", "") or b.get("class", ""),
                "type": a.get("type", "") or b.get("type", ""),
                "width_m": inferred_width,
                "props": a.get("props", {}),
            }
            merged_result.append(merged)
            used.add(i)
            used.add(best_j)
            logger.road_pairs_collapsed += 1
            logger.info(
                "SoundPLAN road edge collapse: "
                f"merged {a.get('atlas_id')} + {b.get('atlas_id')} => {merged['atlas_id']} (width {inferred_width:.2f}m)"
            )

        # add any unused (safety)
        for idx, road in enumerate(group):
            if idx in used:
                continue
            if not road.get("width_m"):
                road["width_m"] = _default_road_width(road)
            if road not in merged_result:
                merged_result.append(road)

    return merged_result


def _roads_may_merge(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    pa = a.get("points") or []
    pb = b.get("points") or []
    if len(pa) < 2 or len(pb) < 2:
        return False

    # name/class conflict guard is handled by grouping; still reject if one missing and one present with very short lines.
    la = _polyline_length(pa)
    lb = _polyline_length(pb)
    if la < 2.0 or lb < 2.0:
        return False

    ratio = la / lb if lb else 0.0
    if ratio < 0.25 or ratio > 4.0:
        return False

    ang = _abs_angle_diff_deg(_line_angle_deg(pa), _line_angle_deg(pb))
    if ang > 12.0:
        return False

    spacing = _mean_line_spacing(pa, pb)
    if spacing < 1.5 or spacing > 30.0:
        return False

    overlap = _projection_overlap_ratio(pa, pb)
    if overlap < 0.45:
        return False

    return True


def _line_angle_deg(points: List[Point2]) -> float:
    if len(points) < 2:
        return 0.0
    a = points[0]
    b = points[-1]
    return math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))


def _abs_angle_diff_deg(a: float, b: float) -> float:
    diff = abs((a - b) % 360.0)
    if diff > 180.0:
        diff = 360.0 - diff
    if diff > 90.0:
        diff = 180.0 - diff
    return abs(diff)


def _mean_line_spacing(a: List[Point2], b: List[Point2]) -> float:
    samples = max(8, min(40, int((_polyline_length(a) + _polyline_length(b)) / 4.0)))
    s1 = _resample_polyline(a, samples)
    s2 = _resample_polyline(b, samples)
    dists = []
    for p in s1:
        dists.append(_point_to_polyline_distance(p, b))
    for p in s2:
        dists.append(_point_to_polyline_distance(p, a))
    if not dists:
        return 0.0
    return sum(dists) / len(dists)


def _projection_overlap_ratio(a: List[Point2], b: List[Point2]) -> float:
    angle = math.radians(_line_angle_deg(a))
    ux = math.cos(angle)
    uy = math.sin(angle)

    def interval(points: List[Point2]) -> Tuple[float, float]:
        vals = [p[0] * ux + p[1] * uy for p in points]
        return (min(vals), max(vals)) if vals else (0.0, 0.0)

    a0, a1 = interval(a)
    b0, b1 = interval(b)

    left = max(a0, b0)
    right = min(a1, b1)
    overlap = max(0.0, right - left)
    min_len = min(max(1e-6, a1 - a0), max(1e-6, b1 - b0))
    return overlap / min_len


def _collapse_two_lines_to_centerline(a: List[Point2], b: List[Point2]) -> List[Point2]:
    if len(a) < 2 or len(b) < 2:
        return []

    b_aligned = list(b)
    if _distance2(a[0], b[0]) + _distance2(a[-1], b[-1]) > _distance2(a[0], b[-1]) + _distance2(a[-1], b[0]):
        b_aligned.reverse()

    n = max(12, min(80, max(len(a), len(b)) * 4))
    sa = _resample_polyline(a, n)
    sb = _resample_polyline(b_aligned, n)
    out: List[Point2] = []
    for i in range(min(len(sa), len(sb))):
        out.append(((sa[i][0] + sb[i][0]) * 0.5, (sa[i][1] + sb[i][1]) * 0.5))

    # simplify near-duplicates
    clean: List[Point2] = []
    for p in out:
        if not clean or _distance2(clean[-1], p) > 0.0001:
            clean.append(p)
    return clean if len(clean) >= 2 else out


def _default_road_width(road: Dict[str, Any]) -> float:
    cls = str(road.get("class") or "").lower()
    name = str(road.get("name") or "").lower()
    if "motorway" in cls or "motorway" in name:
        return 11.0
    if "trunk" in cls or "primary" in cls:
        return 9.0
    if "secondary" in cls:
        return 8.0
    return 7.0


def _extract_line_width(props: Dict[str, Any]) -> Optional[float]:
    keys = [
        "width",
        "width_m",
        "road_width",
        "carriageway_width",
        "inferred_width_m",
        "Width",
        "WIDTH",
    ]
    for key in keys:
        if key in props:
            v = _parse_numeric(props.get(key))
            if v and v > 0:
                return float(v)
    return None


def _triangulate_polygon_with_holes(outer: List[Point2], holes: List[List[Point2]]) -> List[Tuple[Point2, Point2, Point2]]:
    if len(outer) < 3:
        return []

    work_outer = outer[:]
    work_holes = [h[:] for h in holes if len(h) >= 3]

    if _signed_area(work_outer) < 0:
        work_outer.reverse()
    for h in work_holes:
        if _signed_area(h) > 0:
            h.reverse()

    merged = _merge_holes_simple(work_outer, work_holes)
    if len(merged) < 3:
        return []

    tris_idx = _ear_clip(merged)
    tris: List[Tuple[Point2, Point2, Point2]] = []

    for a, b, c in tris_idx:
        tri = (merged[a], merged[b], merged[c])
        centroid = ((tri[0][0] + tri[1][0] + tri[2][0]) / 3.0, (tri[0][1] + tri[1][1] + tri[2][1]) / 3.0)
        if any(_point_in_polygon(centroid, h) for h in work_holes):
            continue
        tris.append(tri)

    # Fallback fan when ear clipping failed
    if not tris and len(work_outer) >= 3:
        c = _polygon_centroid(work_outer)
        for i in range(len(work_outer)):
            p1 = work_outer[i]
            p2 = work_outer[(i + 1) % len(work_outer)]
            if _distance2(p1, p2) < 1e-10:
                continue
            tri = (c, p1, p2)
            centroid = ((tri[0][0] + tri[1][0] + tri[2][0]) / 3.0, (tri[0][1] + tri[1][1] + tri[2][1]) / 3.0)
            if any(_point_in_polygon(centroid, h) for h in work_holes):
                continue
            tris.append(tri)

    return tris


def _merge_holes_simple(outer: List[Point2], holes: List[List[Point2]]) -> List[Point2]:
    merged = outer[:]
    for hole in holes:
        if len(hole) < 3:
            continue

        h_idx = max(range(len(hole)), key=lambda i: (hole[i][0], -hole[i][1]))
        h_pt = hole[h_idx]

        # connect to nearest outer vertex
        o_idx = min(range(len(merged)), key=lambda i: _distance2(merged[i], h_pt))

        hole_rot = hole[h_idx:] + hole[:h_idx]
        bridge_path = [h_pt] + hole_rot[1:] + [h_pt]

        merged = merged[: o_idx + 1] + bridge_path + [merged[o_idx]] + merged[o_idx + 1 :]
        merged = _remove_adjacent_duplicates(merged)

    return merged


def _ear_clip(points: List[Point2]) -> List[Tuple[int, int, int]]:
    n = len(points)
    if n < 3:
        return []

    area = _signed_area(points)
    if abs(area) < 1e-12:
        return []
    orient = 1.0 if area > 0 else -1.0

    idxs = list(range(n))
    tris: List[Tuple[int, int, int]] = []
    guard = 0
    guard_limit = n * n * 8

    while len(idxs) > 2 and guard < guard_limit:
        guard += 1
        ear_found = False

        for pos in range(len(idxs)):
            i_prev = idxs[(pos - 1) % len(idxs)]
            i_curr = idxs[pos]
            i_next = idxs[(pos + 1) % len(idxs)]
            a = points[i_prev]
            b = points[i_curr]
            c = points[i_next]

            if not _is_convex(a, b, c, orient):
                continue

            is_ear = True
            for j in idxs:
                if j in {i_prev, i_curr, i_next}:
                    continue
                if _point_in_triangle(points[j], a, b, c):
                    is_ear = False
                    break

            if not is_ear:
                continue

            tris.append((i_prev, i_curr, i_next))
            del idxs[pos]
            ear_found = True
            break

        if not ear_found:
            break

    return tris


def _is_convex(a: Point2, b: Point2, c: Point2, orient: float) -> bool:
    cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
    return cross * orient > 1e-12


def _point_in_triangle(p: Point2, a: Point2, b: Point2, c: Point2) -> bool:
    # Barycentric method
    v0 = (c[0] - a[0], c[1] - a[1])
    v1 = (b[0] - a[0], b[1] - a[1])
    v2 = (p[0] - a[0], p[1] - a[1])

    dot00 = v0[0] * v0[0] + v0[1] * v0[1]
    dot01 = v0[0] * v1[0] + v0[1] * v1[1]
    dot02 = v0[0] * v2[0] + v0[1] * v2[1]
    dot11 = v1[0] * v1[0] + v1[1] * v1[1]
    dot12 = v1[0] * v2[0] + v1[1] * v2[1]

    denom = dot00 * dot11 - dot01 * dot01
    if abs(denom) < 1e-18:
        return False
    inv = 1.0 / denom
    u = (dot11 * dot02 - dot01 * dot12) * inv
    v = (dot00 * dot12 - dot01 * dot02) * inv
    return u >= -1e-12 and v >= -1e-12 and (u + v) <= 1.0 + 1e-12


def _signed_area(ring: List[Point2]) -> float:
    if len(ring) < 3:
        return 0.0
    s = 0.0
    for i in range(len(ring)):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % len(ring)]
        s += (x1 * y2) - (x2 * y1)
    return 0.5 * s


def _point_in_polygon(point: Point2, ring: List[Point2]) -> bool:
    if len(ring) < 3:
        return False
    x, y = point
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        intersects = ((yi > y) != (yj > y)) and (
            x < (xj - xi) * (y - yi) / max(1e-15, (yj - yi)) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def _line_centroid(points: List[Point2]) -> Point2:
    if not points:
        return (0.0, 0.0)
    if len(points) == 1:
        return points[0]

    total = 0.0
    sx = 0.0
    sy = 0.0
    for i in range(len(points) - 1):
        a = points[i]
        b = points[i + 1]
        seg = math.hypot(b[0] - a[0], b[1] - a[1])
        if seg <= 1e-12:
            continue
        mx = (a[0] + b[0]) * 0.5
        my = (a[1] + b[1]) * 0.5
        sx += mx * seg
        sy += my * seg
        total += seg
    if total <= 1e-12:
        return points[0]
    return (sx / total, sy / total)


def _polygon_centroid(ring: List[Point2]) -> Point2:
    if len(ring) < 3:
        return ring[0] if ring else (0.0, 0.0)

    area2 = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(len(ring)):
        x0, y0 = ring[i]
        x1, y1 = ring[(i + 1) % len(ring)]
        cross = x0 * y1 - x1 * y0
        area2 += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross

    if abs(area2) < 1e-12:
        sx = sum(p[0] for p in ring)
        sy = sum(p[1] for p in ring)
        return (sx / len(ring), sy / len(ring))

    f = 1.0 / (3.0 * area2)
    return (cx * f, cy * f)


def _polyline_length(points: List[Point2]) -> float:
    if len(points) < 2:
        return 0.0
    total = 0.0
    for i in range(len(points) - 1):
        total += math.hypot(points[i + 1][0] - points[i][0], points[i + 1][1] - points[i][1])
    return total


def _resample_polyline(points: List[Point2], count: int) -> List[Point2]:
    if not points:
        return []
    if len(points) == 1:
        return points[:] * count

    count = max(2, count)
    seg_lengths = [0.0]
    for i in range(len(points) - 1):
        d = math.hypot(points[i + 1][0] - points[i][0], points[i + 1][1] - points[i][1])
        seg_lengths.append(seg_lengths[-1] + d)

    total = seg_lengths[-1]
    if total <= 1e-12:
        return [points[0] for _ in range(count)]

    out: List[Point2] = []
    for i in range(count):
        t = (i / (count - 1)) * total
        idx = 0
        while idx < len(seg_lengths) - 1 and seg_lengths[idx + 1] < t:
            idx += 1
        if idx >= len(points) - 1:
            out.append(points[-1])
            continue
        p0 = points[idx]
        p1 = points[idx + 1]
        s0 = seg_lengths[idx]
        s1 = seg_lengths[idx + 1]
        if s1 <= s0 + 1e-15:
            out.append(p0)
            continue
        u = (t - s0) / (s1 - s0)
        out.append((p0[0] + (p1[0] - p0[0]) * u, p0[1] + (p1[1] - p0[1]) * u))
    return out


def _point_to_polyline_distance(point: Point2, line: List[Point2]) -> float:
    if not line:
        return 0.0
    if len(line) == 1:
        return math.hypot(point[0] - line[0][0], point[1] - line[0][1])

    best = 1e18
    for i in range(len(line) - 1):
        d = _point_to_segment_distance(point, line[i], line[i + 1])
        if d < best:
            best = d
    return best


def _point_to_segment_distance(p: Point2, a: Point2, b: Point2) -> float:
    ax, ay = a
    bx, by = b
    px, py = p
    dx = bx - ax
    dy = by - ay
    seg2 = dx * dx + dy * dy
    if seg2 <= 1e-20:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / seg2
    t = max(0.0, min(1.0, t))
    qx = ax + t * dx
    qy = ay + t * dy
    return math.hypot(px - qx, py - qy)


def _remove_adjacent_duplicates(points: List[Point2]) -> List[Point2]:
    if not points:
        return points
    out = [points[0]]
    for p in points[1:]:
        if _distance2(out[-1], p) > 1e-12:
            out.append(p)
    if len(out) >= 2 and _distance2(out[0], out[-1]) <= 1e-12:
        out.pop()
    return out


def _stable_id(prefix: str, kind: str, geometry: Dict[str, Any], props: Dict[str, Any]) -> str:
    try:
        payload = {
            "kind": kind,
            "geometry": geometry,
            "name": props.get("name"),
            "layer": props.get("__layer_id"),
            "source_layer": props.get("__source_layer"),
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    except Exception:
        blob = f"{kind}:{prefix}"
    digest = hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]
    return f"{prefix.upper()}_{digest}"


def _chunk_text(text: str, n: int) -> Iterable[str]:
    s = str(text)
    for i in range(0, len(s), n):
        yield s[i : i + n]


def _first_non_empty(props: Dict[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        val = props.get(key)
        if val is None:
            continue
        txt = str(val).strip()
        if txt:
            return txt
    return ""


def _normalize_key(key: Any) -> str:
    return "".join(ch.lower() for ch in str(key) if ch.isalnum())


def _parse_numeric(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        n = float(value)
        return n if math.isfinite(n) else None
    txt = str(value).strip()
    if not txt:
        return None
    txt = txt.replace(",", "")
    num_chars = []
    seen_digit = False
    for ch in txt:
        if ch.isdigit() or ch in {"-", "+", ".", "e", "E"}:
            num_chars.append(ch)
            if ch.isdigit():
                seen_digit = True
        elif seen_digit:
            break
    if not num_chars:
        return None
    try:
        n = float("".join(num_chars))
    except Exception:
        return None
    if not math.isfinite(n):
        return None
    return n


def _lonlat_from_coord(coord: Any) -> Tuple[Optional[float], Optional[float]]:
    if not isinstance(coord, (list, tuple)) or len(coord) < 2:
        return (None, None)
    try:
        lon = float(coord[0])
        lat = float(coord[1])
    except Exception:
        return (None, None)
    if not math.isfinite(lon) or not math.isfinite(lat):
        return (None, None)
    if lat < -90.0 or lat > 90.0:
        return (None, None)
    while lon < -180.0:
        lon += 360.0
    while lon > 180.0:
        lon -= 360.0
    return (lon, lat)


def _utm_zone_from_lon(lon: float) -> int:
    zone = int(math.floor((lon + 180.0) / 6.0) + 1)
    return max(1, min(60, zone))


def _lonlat_to_utm(lon: float, lat: float, zone: int, northern: bool) -> Point2:
    # WGS84 UTM forward projection (no external dependency)
    a = 6378137.0
    f = 1.0 / 298.257223563
    k0 = 0.9996
    e2 = f * (2 - f)
    ep2 = e2 / (1.0 - e2)

    lat_rad = math.radians(lat)
    lon_rad = math.radians(lon)
    lon0 = math.radians((zone - 1) * 6 - 180 + 3)

    sin_lat = math.sin(lat_rad)
    cos_lat = math.cos(lat_rad)
    tan_lat = math.tan(lat_rad)

    n = a / math.sqrt(1 - e2 * sin_lat * sin_lat)
    t = tan_lat * tan_lat
    c = ep2 * cos_lat * cos_lat
    a_term = cos_lat * (lon_rad - lon0)

    m = (
        a
        * (
            (1 - e2 / 4 - 3 * e2 * e2 / 64 - 5 * e2 * e2 * e2 / 256) * lat_rad
            - (3 * e2 / 8 + 3 * e2 * e2 / 32 + 45 * e2 * e2 * e2 / 1024) * math.sin(2 * lat_rad)
            + (15 * e2 * e2 / 256 + 45 * e2 * e2 * e2 / 1024) * math.sin(4 * lat_rad)
            - (35 * e2 * e2 * e2 / 3072) * math.sin(6 * lat_rad)
        )
    )

    easting = (
        k0
        * n
        * (
            a_term
            + (1 - t + c) * a_term**3 / 6
            + (5 - 18 * t + t * t + 72 * c - 58 * ep2) * a_term**5 / 120
        )
        + 500000.0
    )

    northing = k0 * (
        m
        + n
        * tan_lat
        * (
            a_term**2 / 2
            + (5 - t + 9 * c + 4 * c * c) * a_term**4 / 24
            + (61 - 58 * t + t * t + 600 * c - 330 * ep2) * a_term**6 / 720
        )
    )

    if not northern:
        northing += 10000000.0

    return (float(easting), float(northing))


def _distance2(a: Point2, b: Point2) -> float:
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    return dx * dx + dy * dy


def _fmt_float(value: Any) -> str:
    try:
        f = float(value)
    except Exception:
        return ""
    if not math.isfinite(f):
        return ""
    return f"{f:.6f}".rstrip("0").rstrip(".")
