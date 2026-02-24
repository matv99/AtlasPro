from __future__ import annotations

import concurrent.futures
import gzip
import json
import math
import os
import time
import urllib.request
from typing import Any


MERCATOR_MAX_LAT = 85.05112878


def _clamp_lat(lat: float) -> float:
    return max(-MERCATOR_MAX_LAT, min(MERCATOR_MAX_LAT, float(lat)))


def _tile_xy_from_lon_lat(lon: float, lat: float, zoom: int) -> tuple[int, int]:
    z2 = 2 ** int(zoom)
    lat = _clamp_lat(lat)
    x = int((float(lon) + 180.0) / 360.0 * z2)
    lat_rad = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) * 0.5 * z2)
    x = max(0, min(z2 - 1, x))
    y = max(0, min(z2 - 1, y))
    return x, y


def _tile_range(bounds: dict[str, float], zoom: int) -> tuple[int, int, int, int]:
    min_lng = float(bounds["minLng"])
    max_lng = float(bounds["maxLng"])
    min_lat = float(bounds["minLat"])
    max_lat = float(bounds["maxLat"])
    if min_lng > max_lng:
        min_lng, max_lng = max_lng, min_lng
    if min_lat > max_lat:
        min_lat, max_lat = max_lat, min_lat
    x0, y1 = _tile_xy_from_lon_lat(min_lng, min_lat, zoom)
    x1, y0 = _tile_xy_from_lon_lat(max_lng, max_lat, zoom)
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def _tile_count(bounds: dict[str, float], zoom: int) -> int:
    x0, y0, x1, y1 = _tile_range(bounds, zoom)
    return max(1, (x1 - x0 + 1) * (y1 - y0 + 1))


def _fit_zoom_to_tile_budget(bounds: dict[str, float], start_zoom: int, max_tiles: int, min_zoom: int = 14) -> int:
    z = int(start_zoom)
    budget = max(1, int(max_tiles))
    lo = int(min_zoom)
    while z > lo and _tile_count(bounds, z) > budget:
        z -= 1
    return z


def _decode_pbf(data: bytes) -> dict[str, Any]:
    try:
        import mapbox_vector_tile  # type: ignore
    except Exception as e:
        raise RuntimeError(
            "Vector tile decode dependency missing. Install with: python -m pip install mapbox-vector-tile"
        ) from e
    raw = data
    if len(raw) >= 2 and raw[0] == 0x1F and raw[1] == 0x8B:
        try:
            raw = gzip.decompress(raw)
        except Exception:
            raw = data
    return mapbox_vector_tile.decode(raw, default_options={"y_coord_down": True})


def _tile_coord_to_lon_lat(tx: float, ty: float, z: int, x: int, y: int, extent: float) -> tuple[float, float]:
    n = 2.0 ** int(z)
    gx = float(x) + (float(tx) / float(extent))
    gy = float(y) + (float(ty) / float(extent))
    lon = (gx / n) * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - (2.0 * gy / n)))))
    return lon, lat


def _geom_to_lonlat(geom: dict[str, Any], z: int, x: int, y: int, extent: float) -> dict[str, Any] | None:
    gtype = str((geom or {}).get("type") or "")
    coords = (geom or {}).get("coordinates")
    if not gtype or coords is None:
        return None

    def conv_node(node: Any) -> Any:
        if isinstance(node, (list, tuple)) and len(node) >= 2 and isinstance(node[0], (int, float)) and isinstance(node[1], (int, float)):
            lon, lat = _tile_coord_to_lon_lat(float(node[0]), float(node[1]), z, x, y, extent)
            return [lon, lat]
        if isinstance(node, (list, tuple)):
            return [conv_node(ch) for ch in node]
        return node

    return {"type": gtype, "coordinates": conv_node(coords)}


def _flatten_coords(node: Any, out: list[tuple[float, float]]) -> None:
    if isinstance(node, (list, tuple)) and len(node) >= 2 and isinstance(node[0], (int, float)) and isinstance(node[1], (int, float)):
        out.append((float(node[0]), float(node[1])))
        return
    if isinstance(node, (list, tuple)):
        for ch in node:
            _flatten_coords(ch, out)


def _geom_bbox(geom: dict[str, Any]) -> tuple[float, float, float, float] | None:
    pts: list[tuple[float, float]] = []
    _flatten_coords((geom or {}).get("coordinates"), pts)
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _bbox_intersects(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    if ax1 < bx0 or ax0 > bx1:
        return False
    if ay1 < by0 or ay0 > by1:
        return False
    return True


def _norm_key(s: str) -> str:
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def _get_prop(props: dict[str, Any], *keys: str) -> Any:
    wanted = {_norm_key(k) for k in keys}
    for k, v in (props or {}).items():
        if _norm_key(k) in wanted:
            return v
    return None


def _parse_num(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    s = "".join(ch for ch in s if ch.isdigit() or ch in ".-+")
    if not s:
        return None
    try:
        return float(s)
    except Exception:
        return None


def _has_building_height(props: dict[str, Any]) -> bool:
    for k in (
        "height_relativemax_m",
        "height_relativeroofbase_m",
        "height_absolutemax_m",
        "relativeheightmaximum",
        "relativeheightroofbase",
        "absoluteheightmaximum",
        "relhmax",
        "rel_h_max",
        "relh2",
        "abshmax",
        "abs_h_max",
        "absh2",
        "height",
        "height_m",
        "buildingheight",
        "maxheight",
        "hmax",
        "zmax",
        "buildinglevels",
        "building:levels",
        "levels",
    ):
        v = _parse_num(_get_prop(props, k))
        if v is not None and v > 0.0:
            return True
    for pk, pv in (props or {}).items():
        nk = _norm_key(pk)
        if ("height" in nk or "relh" in nk) and "min" not in nk:
            v = _parse_num(pv)
            if v is not None and v > 0.0:
                return True
    return False


def _is_lane_like(layer_name: str, props: dict[str, Any]) -> bool:
    ln = layer_name.lower()
    if any(t in ln for t in ("lane", "marking", "divider", "separator", "hatch", "chevron")):
        return True
    ftype = str(_get_prop(props, "featuretype", "type", "class") or "").lower()
    return any(t in ftype for t in ("lane", "marking", "divider", "separator", "hatch", "chevron"))


def _is_rail_like_props(props: dict[str, Any]) -> bool:
    for key in ("railway", "class", "featuretype", "type", "network", "route"):
        v = str(_get_prop(props, key) or "").lower()
        if any(t in v for t in ("rail", "railway", "tram", "light_rail", "subway", "sidings")):
            return True
    return False


def _classify_feature(source_layer: str, geom_type: str, props: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    sl = str(source_layer or "").lower()
    gt = str(geom_type or "")
    out_props = dict(props or {})

    if gt in ("Polygon", "MultiPolygon"):
        if sl == "local_buildings":
            return "building", out_props
        if "building" in sl:
            return "building", out_props
        if sl == "topographicarea_2":
            sym = _parse_num(_get_prop(props, "symbol", "_symbol"))
            if sym is not None and int(sym) == 4:
                return "building", out_props
            return None
        if sl == "topographicarea_1":
            sym = _parse_num(_get_prop(props, "symbol", "_symbol"))
            if sym is not None and int(sym) == 33:
                return "building", out_props
            return None
        if "topographicarea" in sl:
            return None
        if _has_building_height(props):
            return "building", out_props
        return None

    if gt in ("LineString", "MultiLineString"):
        if sl == "topographicline":
            sym = _parse_num(_get_prop(props, "_symbol", "symbol"))
            # OS TopographicLine symbol 0 = Property Closing Line.
            if sym is not None and int(sym) == 0:
                return "property_boundary", out_props
            if sym is not None:
                sym_i = int(sym)
                # Rail-related topographic line symbols.
                if sym_i in (4, 11, 12, 13):
                    return "railway", out_props
                # Road/path detail symbols.
                if sym_i in (6, 18, 19):
                    if sym_i == 18:
                        out_props["_atlas_edge_line"] = "1"
                    return "road", out_props
        if _is_rail_like_props(props):
            return "railway", out_props
        if "rail" in sl or "railway" in sl:
            return "railway", out_props
        roadish = any(t in sl for t in ("road", "street", "carriageway", "motorway", "path", "track"))
        if not roadish:
            cls = str(_get_prop(props, "highway", "road_classification", "class") or "").lower()
            roadish = bool(cls)
        if roadish and not _is_lane_like(sl, props):
            if any(t in sl for t in ("edge", "outline", "casing")):
                out_props["_atlas_edge_line"] = "1"
            return "road", out_props
    return None


def _fetch_tile_bytes(api_key: str, z: int, x: int, y: int) -> bytes:
    # OS VTS tile path is z/y/x (not z/x/y).
    url = f"https://api.os.uk/maps/vector/v1/vts/tile/{z}/{y}/{x}.pbf?key={api_key}&srs=3857"
    req = urllib.request.Request(url, headers={"User-Agent": "AtlasPro/1.0", "Accept": "application/x-protobuf,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.read()
    except Exception as e:
        raise RuntimeError(f"tile_fetch_failed z={z} y={y} x={x}: {e}") from e


def _collect_from_zoom(
    bounds: dict[str, float],
    api_key: str,
    zoom: int,
    wanted_kinds: set[str],
    progress_cb=None,
    phase_label: str = "",
    should_cancel=None,
) -> dict[str, list[dict[str, Any]]]:
    min_x, min_y, max_x, max_y = _tile_range(bounds, zoom)
    out = {"road": [], "railway": [], "building": [], "property_boundary": []}
    b = (
        float(bounds["minLng"]),
        float(bounds["minLat"]),
        float(bounds["maxLng"]),
        float(bounds["maxLat"]),
    )
    if b[0] > b[2]:
        b = (b[2], b[1], b[0], b[3])
    if b[1] > b[3]:
        b = (b[0], b[3], b[2], b[1])

    tiles = [(x, y) for x in range(min_x, max_x + 1) for y in range(min_y, max_y + 1)]
    total_tiles = max(1, len(tiles))
    done_tiles = 0
    fail_tiles = 0
    first_err = ""

    def _process_tile(x: int, y: int) -> dict[str, list[dict[str, Any]]]:
        if callable(should_cancel) and should_cancel():
            raise RuntimeError("cancelled")
        pbf = _fetch_tile_bytes(api_key, zoom, x, y)
        layers = _decode_pbf(pbf)
        local = {"road": [], "railway": [], "building": [], "property_boundary": []}
        for source_layer, layer_obj in (layers or {}).items():
            extent = float((layer_obj or {}).get("extent") or 4096.0)
            for feat in (layer_obj or {}).get("features", []):
                geom = _geom_to_lonlat(feat.get("geometry") or {}, zoom, x, y, extent)
                if not geom:
                    continue
                bb = _geom_bbox(geom)
                if not bb or not _bbox_intersects(bb, b):
                    continue
                props = dict(feat.get("properties") or {})
                kind_pack = _classify_feature(str(source_layer), str(geom.get("type") or ""), props)
                if not kind_pack:
                    continue
                kind, out_props = kind_pack
                if kind not in wanted_kinds:
                    continue
                local[kind].append(
                    {
                        "geometry": geom,
                        "properties": out_props,
                        "sourceLayer": str(source_layer),
                        "layerId": str(source_layer),
                    }
                )
        return local

    workers = min(total_tiles, max(2, min(12, (os.cpu_count() or 6))))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="atlas-vts") as pool:
        futures = [pool.submit(_process_tile, x, y) for x, y in tiles]
        for fut in concurrent.futures.as_completed(futures):
            if callable(should_cancel) and should_cancel():
                raise RuntimeError("cancelled")
            try:
                part = fut.result()
                for kind in out.keys():
                    out[kind].extend(part.get(kind) or [])
            except Exception as e:
                fail_tiles += 1
                if not first_err:
                    first_err = str(e)
            done_tiles += 1
            if callable(progress_cb):
                try:
                    progress_cb(phase_label, done_tiles, total_tiles)
                except Exception:
                    pass

    if fail_tiles >= total_tiles:
        raise RuntimeError(
            f"All tiles failed for {phase_label} (z{zoom}) over {total_tiles} tiles. First error: {first_err or 'unknown'}"
        )
    return out


def capture_os_features_for_export(meta: dict[str, Any], progress_cb=None, should_cancel=None) -> dict[str, Any]:
    bounds = dict(meta.get("bounds") or {})
    for k in ("minLng", "maxLng", "minLat", "maxLat"):
        if k not in bounds:
            raise ValueError(f"Missing bounds key: {k}")
    api_key = str(meta.get("osApiKey") or "").strip()
    if not api_key:
        raise ValueError("Missing OS API key for vector-tile decode.")
    fmt = str(meta.get("format") or "dae").lower()
    include_property_boundaries = bool(meta.get("includePropertyBoundaries")) and (fmt == "dae")
    zoom_buildings = int(meta.get("zoomBuildings") or 19)
    zoom_transport = int(meta.get("zoomTransport") or (19 if fmt == "soundplan" else zoom_buildings))
    max_transport_tiles = int(meta.get("maxTransportTiles") or (260 if fmt == "soundplan" else 220))
    max_building_tiles = int(meta.get("maxBuildingTiles") or 260)
    allow_adaptive_zoom = bool(meta.get("allowAdaptiveZoom", True))

    if allow_adaptive_zoom:
        # Keep exports responsive for large areas by reducing zoom when tile counts explode.
        zoom_transport = _fit_zoom_to_tile_budget(bounds, zoom_transport, max_transport_tiles, min_zoom=14)
        zoom_buildings = _fit_zoom_to_tile_budget(bounds, zoom_buildings, max_building_tiles, min_zoom=15)
    tx0, ty0, tx1, ty1 = _tile_range(bounds, zoom_transport)
    bx0, by0, bx1, by1 = _tile_range(bounds, zoom_buildings)
    tiles_transport = max(1, (tx1 - tx0 + 1) * (ty1 - ty0 + 1))
    tiles_buildings = max(1, (bx1 - bx0 + 1) * (by1 - by0 + 1))
    total_tiles = max(1, tiles_transport + tiles_buildings)
    t0 = time.monotonic()

    def _emit_progress(label: str, done_all: int):
        if not callable(progress_cb):
            return
        done = max(0, min(total_tiles, int(done_all)))
        elapsed = max(1e-6, time.monotonic() - t0)
        eta = None
        if done > 0:
            rate = done / elapsed
            if rate > 1e-6:
                eta = max(0.0, (total_tiles - done) / rate)
        try:
            progress_cb(label, done, total_tiles, eta)
        except TypeError:
            progress_cb(label, done, total_tiles)

    transport_kinds = {"road"} if fmt == "soundplan" else {"road", "railway"}
    if include_property_boundaries:
        transport_kinds.add("property_boundary")
    trans = _collect_from_zoom(
        bounds,
        api_key,
        zoom_transport,
        transport_kinds,
        progress_cb=lambda phase, done, _total: _emit_progress(phase, done),
        phase_label=f"Transport z{zoom_transport}",
        should_cancel=should_cancel,
    )
    blds = _collect_from_zoom(
        bounds,
        api_key,
        zoom_buildings,
        {"building"},
        progress_cb=lambda phase, done, _total: _emit_progress(phase, tiles_transport + done),
        phase_label=f"Buildings z{zoom_buildings}",
        should_cancel=should_cancel,
    )
    return {
        "roads": trans.get("road", []),
        "railways": trans.get("railway", []),
        "buildings": blds.get("building", []),
        "propertyBoundaries": trans.get("property_boundary", []),
        "stats": {
            "zoom_buildings": zoom_buildings,
            "zoom_transport": zoom_transport,
            "tiles_transport": tiles_transport,
            "tiles_buildings": tiles_buildings,
            "roads": len(trans.get("road", [])),
            "railways": len(trans.get("railway", [])),
            "buildings": len(blds.get("building", [])),
            "property_boundaries": len(trans.get("property_boundary", [])),
        },
    }
