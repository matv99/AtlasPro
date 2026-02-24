import concurrent.futures
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


NGD_BASE_URL = "https://api.os.uk/features/ngd/ofa/v1/collections"
DEFAULT_PAGE_LIMIT = 100
DEFAULT_MAX_PAGES = 180


class NGDHttpError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)


def _norm_key(value: Any) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _get_prop(props: dict[str, Any], *keys: str) -> Any:
    wanted = {_norm_key(k) for k in keys}
    for k, v in (props or {}).items():
        if _norm_key(k) in wanted:
            return v
    return None


def _quantize_value(node: Any, decimals: int) -> Any:
    if isinstance(node, (list, tuple)):
        return [_quantize_value(v, decimals) for v in node]
    if isinstance(node, (int, float)):
        return round(float(node), decimals)
    return node


def _quantized_geometry_key(geom: dict[str, Any], decimals: int = 7) -> str:
    g = {
        "type": (geom or {}).get("type"),
        "coordinates": _quantize_value((geom or {}).get("coordinates"), decimals),
    }
    return json.dumps(g, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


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


def _build_bbox(bounds: dict[str, Any]) -> tuple[float, float, float, float]:
    min_lng = float(bounds["minLng"])
    max_lng = float(bounds["maxLng"])
    min_lat = float(bounds["minLat"])
    max_lat = float(bounds["maxLat"])
    if min_lng > max_lng:
        min_lng, max_lng = max_lng, min_lng
    if min_lat > max_lat:
        min_lat, max_lat = max_lat, min_lat
    return min_lng, min_lat, max_lng, max_lat


def _http_get_json(url: str, timeout_s: float, retries: int = 2, should_cancel=None) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "AtlasPro/1.0",
            "Accept": "application/geo+json,application/json;q=0.9,*/*;q=0.8",
        },
    )
    backoff = 0.7
    last_error: Exception | None = None
    for attempt in range(max(1, int(retries) + 1)):
        if callable(should_cancel) and should_cancel():
            raise RuntimeError("cancelled")
        try:
            with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
                raw = resp.read()
            txt = raw.decode("utf-8", errors="replace")
            payload = json.loads(txt)
            if isinstance(payload, dict):
                return payload
            raise RuntimeError("invalid_json_payload")
        except urllib.error.HTTPError as e:
            status = int(getattr(e, "code", 0) or 0)
            body = ""
            try:
                body = (e.read() or b"").decode("utf-8", errors="replace")
            except Exception:
                body = ""
            msg = body.strip()[:240] if body else str(e)
            if status in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(backoff)
                backoff = min(backoff * 2.0, 4.0)
                last_error = e
                continue
            raise NGDHttpError(status, f"http_{status}: {msg}") from e
        except Exception as e:
            if attempt < retries:
                time.sleep(backoff)
                backoff = min(backoff * 2.0, 4.0)
                last_error = e
                continue
            last_error = e
            break
    raise RuntimeError(str(last_error or "request_failed"))


class _ProgressTracker:
    def __init__(self, initial_total: int, progress_cb=None):
        self._lock = threading.Lock()
        self._start = time.monotonic()
        self._done = 0
        self._total = max(1, int(initial_total))
        self._cb = progress_cb

    def step(self, label: str, expects_more_pages: bool = False) -> None:
        if not callable(self._cb):
            return
        with self._lock:
            self._done += 1
            if expects_more_pages:
                self._total = max(self._total, self._done + 1)
            done = self._done
            total = max(self._done, self._total)
            elapsed = max(1e-6, time.monotonic() - self._start)
            eta = None
            if done > 0:
                rate = done / elapsed
                if rate > 1e-6:
                    eta = max(0.0, (total - done) / rate)
        try:
            self._cb(str(label), int(done), int(total), eta)
        except TypeError:
            self._cb(str(label), int(done), int(total))
        except Exception:
            pass


def _normalize_road_props(raw_props: dict[str, Any], source_collection: str) -> dict[str, Any]:
    props = dict(raw_props or {})
    props["atlas_source_collection"] = str(source_collection)

    alias_pairs = (
        ("name1_text", "name1"),
        ("name2_text", "name2"),
        ("roadclassification", "road_classification"),
        ("roadclassification", "class"),
        ("roadclassificationnumber", "number"),
        ("averagewidth", "width"),
        ("averagewidth_m", "width"),
        ("formofway", "highway"),
    )
    for src, dst in alias_pairs:
        if _get_prop(props, dst) not in (None, ""):
            continue
        v = _get_prop(props, src)
        if v not in (None, ""):
            props[dst] = v
    return props


def _normalize_rail_props(raw_props: dict[str, Any], source_collection: str) -> dict[str, Any]:
    props = dict(raw_props or {})
    props["atlas_source_collection"] = str(source_collection)
    if _get_prop(props, "name1") in (None, ""):
        v = _get_prop(props, "name1_text", "line_name", "name")
        if v not in (None, ""):
            props["name1"] = v
    if _get_prop(props, "class") in (None, ""):
        v = _get_prop(props, "formofway", "railwayclass")
        if v not in (None, ""):
            props["class"] = v
    return props


def _normalize_building_props(raw_props: dict[str, Any], source_collection: str) -> dict[str, Any]:
    props = dict(raw_props or {})
    props["atlas_source_collection"] = str(source_collection)
    if _get_prop(props, "name") in (None, ""):
        v = _get_prop(props, "name1_text", "buildingname")
        if v not in (None, ""):
            props["name"] = v

    for k, v in list(props.items()):
        nk = _norm_key(k)
        if nk in {"heightrelativemaxm", "relativeheightmaximum", "relhmax"} and _get_prop(props, "height_relativemax_m") in (None, ""):
            props["height_relativemax_m"] = v
        elif nk in {"heightabsolutemaxm", "absoluteheightmaximum", "abshmax"} and _get_prop(props, "height_absolutemax_m") in (None, ""):
            props["height_absolutemax_m"] = v
        elif nk in {"heightrelativeroofbasem", "relativeheightroofbase", "relh2"} and _get_prop(props, "height_relativeroofbase_m") in (None, ""):
            props["height_relativeroofbase_m"] = v
        elif nk in {"numberofstoreys", "numberofstories", "buildinglevels"} and _get_prop(props, "building:levels") in (None, ""):
            props["building:levels"] = v
    return props


def _feature_has_valid_geom(kind: str, geom: dict[str, Any]) -> bool:
    gtype = str((geom or {}).get("type") or "")
    coords = (geom or {}).get("coordinates")
    if not gtype or coords is None:
        return False
    if kind in {"road", "railway", "property_boundary"}:
        if gtype == "LineString":
            return isinstance(coords, list) and len(coords) >= 2
        if gtype == "MultiLineString":
            return isinstance(coords, list) and any(isinstance(line, list) and len(line) >= 2 for line in coords)
        return False
    if kind == "building":
        if gtype == "Polygon":
            return isinstance(coords, list) and len(coords) >= 1
        if gtype == "MultiPolygon":
            return isinstance(coords, list) and len(coords) >= 1
        return False
    return False


def _serialise_feature(kind: str, feature: dict[str, Any], source_collection: str, area_bbox: tuple[float, float, float, float]) -> dict[str, Any] | None:
    geom = (feature or {}).get("geometry") or {}
    if not _feature_has_valid_geom(kind, geom):
        return None
    bb = _geom_bbox(geom)
    if bb is not None and not _bbox_intersects(bb, area_bbox):
        return None
    raw_props = dict((feature or {}).get("properties") or {})
    if kind == "road":
        props = _normalize_road_props(raw_props, source_collection)
    elif kind == "railway":
        props = _normalize_rail_props(raw_props, source_collection)
    elif kind == "building":
        props = _normalize_building_props(raw_props, source_collection)
    else:
        props = dict(raw_props)
        props["atlas_source_collection"] = str(source_collection)
    return {
        "geometry": geom,
        "properties": props,
        "sourceLayer": str(source_collection),
        "layerId": str(source_collection),
    }


def _feature_key(item: dict[str, Any]) -> str:
    props = dict(item.get("properties") or {})
    osid = _get_prop(props, "id", "osid", "toid", "gml_id", "featureid", "identifier")
    geom_key = _quantized_geometry_key(item.get("geometry") or {}, decimals=7)
    if osid not in (None, ""):
        return f"{str(osid)}|{geom_key}"
    return geom_key


def _dedupe_features(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        k = _feature_key(item)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(item)
    return out


def _fetch_collection_items(
    collection_id: str,
    bounds: tuple[float, float, float, float],
    api_key: str,
    page_limit: int,
    max_pages: int,
    request_timeout_s: float,
    progress: _ProgressTracker | None = None,
    progress_label: str = "",
    should_cancel=None,
) -> tuple[list[dict[str, Any]], int]:
    min_lng, min_lat, max_lng, max_lat = bounds
    base = f"{NGD_BASE_URL}/{urllib.parse.quote(collection_id, safe='')}/items"
    offset = 0
    pages = 0
    out: list[dict[str, Any]] = []

    while pages < max(1, int(max_pages)):
        if callable(should_cancel) and should_cancel():
            raise RuntimeError("cancelled")
        params = {
            "bbox": f"{min_lng:.10f},{min_lat:.10f},{max_lng:.10f},{max_lat:.10f}",
            "key": str(api_key),
            "limit": str(max(1, min(100, int(page_limit)))),
            "offset": str(max(0, int(offset))),
        }
        url = f"{base}?{urllib.parse.urlencode(params)}"
        payload = _http_get_json(url, timeout_s=float(request_timeout_s), retries=2, should_cancel=should_cancel)
        feats = payload.get("features")
        if not isinstance(feats, list):
            feats = payload.get("items")
        if not isinstance(feats, list):
            feats = []
        out.extend(feats)
        pages += 1
        count = len(feats)
        if progress is not None:
            progress.step(
                f"{progress_label} p{pages}",
                expects_more_pages=(count >= page_limit and pages < max_pages),
            )
        if count < page_limit:
            break
        offset += count
    return out, pages


def _fetch_collection_candidates(
    candidates: list[str],
    bounds: tuple[float, float, float, float],
    api_key: str,
    page_limit: int,
    max_pages: int,
    request_timeout_s: float,
    progress: _ProgressTracker | None = None,
    progress_label: str = "",
    should_cancel=None,
    allow_missing: bool = False,
) -> tuple[str, list[dict[str, Any]], int]:
    if not candidates:
        raise RuntimeError("no_collection_candidates")
    not_found_count = 0
    last_error: Exception | None = None
    for coll in candidates:
        try:
            items, pages = _fetch_collection_items(
                collection_id=str(coll),
                bounds=bounds,
                api_key=api_key,
                page_limit=page_limit,
                max_pages=max_pages,
                request_timeout_s=request_timeout_s,
                progress=progress,
                progress_label=f"{progress_label} {coll}",
                should_cancel=should_cancel,
            )
            return str(coll), items, pages
        except NGDHttpError as e:
            last_error = e
            if int(getattr(e, "status", 0)) in (404, 410):
                not_found_count += 1
                continue
            raise
    if not_found_count >= len(candidates):
        if allow_missing:
            return "", [], 0
        raise RuntimeError(f"No supported collection id found for {progress_label}. Tried: {', '.join(candidates)}")
    raise RuntimeError(str(last_error or "collection_fetch_failed"))


def _capture_profile_jobs(meta: dict[str, Any]) -> list[tuple[str, list[str], str, bool]]:
    fmt = str(meta.get("format") or "dae").strip().lower()
    profile = str(meta.get("captureProfile") or "").strip().lower()
    include_boundaries = bool(meta.get("includePropertyBoundaries")) and (fmt == "dae")

    building_candidates = ["bld-fts-building-4", "bld-fts-building-3", "bld-fts-building-2", "bld-fts-building-1"]
    road_link_candidates = [
        "trn-ntwk-roadlink-5",
        "trn-ntwk-roadlink-4",
        "trn-ntwk-roadlink-3",
        "trn-ntwk-roadlink-2",
        "trn-ntwk-roadlink-1",
    ]
    road_path_candidates = [
        "trn-fts-roadtrackorpath-3",
        "trn-fts-roadtrackorpath-2",
        "trn-fts-roadtrackorpath-1",
        "trn-ntwk-pathlink-3",
        "trn-ntwk-pathlink-2",
        "trn-ntwk-pathlink-1",
    ]
    rail_candidates = [
        "trn-ntwk-railwaylink-3",
        "trn-ntwk-railwaylink-2",
        "trn-ntwk-railwaylink-1",
        "trn-fts-rail-3",
        "trn-fts-rail-2",
        "trn-fts-rail-1",
    ]
    boundary_candidates = ["str-fts-fieldboundary-1"]

    jobs: list[tuple[str, list[str], str, bool]] = []
    jobs.append(("building", building_candidates, "Buildings", False))

    if fmt == "soundplan" or profile in {"soundplan", "soundplan_centerline", "roads_only"}:
        jobs.append(("road", road_link_candidates, "Roads", False))
        return jobs

    jobs.append(("road", road_link_candidates, "Roads", False))
    jobs.append(("road", road_path_candidates, "RoadPaths", True))
    jobs.append(("railway", rail_candidates, "Railways", True))
    if include_boundaries:
        jobs.append(("property_boundary", boundary_candidates, "Boundaries", True))
    return jobs


def capture_ngd_features_for_export(meta: dict[str, Any], progress_cb=None, should_cancel=None) -> dict[str, Any]:
    bounds_obj = dict(meta.get("bounds") or {})
    for k in ("minLng", "maxLng", "minLat", "maxLat"):
        if k not in bounds_obj:
            raise ValueError(f"Missing bounds key: {k}")
    bbox = _build_bbox(bounds_obj)
    api_key = str(meta.get("osApiKey") or "").strip()
    if not api_key:
        raise ValueError("Missing OS API key for NGD features capture.")

    page_limit = max(1, min(100, int(meta.get("ngdPageLimit") or DEFAULT_PAGE_LIMIT)))
    max_pages = max(1, int(meta.get("ngdMaxPages") or DEFAULT_MAX_PAGES))
    timeout_s = max(8.0, float(meta.get("ngdRequestTimeoutS") or 26.0))

    jobs = _capture_profile_jobs(meta)
    tracker = _ProgressTracker(initial_total=len(jobs), progress_cb=progress_cb)

    roads_raw: list[dict[str, Any]] = []
    rails_raw: list[dict[str, Any]] = []
    buildings_raw: list[dict[str, Any]] = []
    boundaries_raw: list[dict[str, Any]] = []
    collections_used: dict[str, str] = {}
    pages_per_collection: dict[str, int] = {}
    lock = threading.Lock()

    def _run_job(kind: str, candidates: list[str], label: str, optional: bool):
        if callable(should_cancel) and should_cancel():
            raise RuntimeError("cancelled")
        coll, items, pages = _fetch_collection_candidates(
            candidates=candidates,
            bounds=bbox,
            api_key=api_key,
            page_limit=page_limit,
            max_pages=max_pages,
            request_timeout_s=timeout_s,
            progress=tracker,
            progress_label=label,
            should_cancel=should_cancel,
            allow_missing=bool(optional),
        )
        if not coll:
            if bool(optional):
                print(f"[3D export] NGD optional collection group unavailable: {label}")
                return
            raise RuntimeError(f"Required NGD collection group unavailable: {label}")
        packed: list[dict[str, Any]] = []
        for feat in items:
            if callable(should_cancel) and should_cancel():
                raise RuntimeError("cancelled")
            s = _serialise_feature(kind, feat, coll, bbox)
            if s is not None:
                packed.append(s)
        with lock:
            collections_used[label] = coll
            pages_per_collection[coll] = pages
            if kind == "road":
                roads_raw.extend(packed)
            elif kind == "railway":
                rails_raw.extend(packed)
            elif kind == "building":
                buildings_raw.extend(packed)
            elif kind == "property_boundary":
                boundaries_raw.extend(packed)

    workers = min(len(jobs), max(2, min(6, os.cpu_count() or 4)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="atlas-ngd") as pool:
        futures = [pool.submit(_run_job, kind, candidates, label, optional) for kind, candidates, label, optional in jobs]
        for fut in concurrent.futures.as_completed(futures):
            if callable(should_cancel) and should_cancel():
                raise RuntimeError("cancelled")
            fut.result()

    roads = _dedupe_features(roads_raw)
    railways = _dedupe_features(rails_raw)
    buildings = _dedupe_features(buildings_raw)
    property_boundaries = _dedupe_features(boundaries_raw)

    return {
        "roads": roads,
        "railways": railways,
        "buildings": buildings,
        "propertyBoundaries": property_boundaries,
        "stats": {
            "source": "ngd_features",
            "profile": str(meta.get("captureProfile") or ""),
            "collections": collections_used,
            "pages_per_collection": pages_per_collection,
            "roads": len(roads),
            "railways": len(railways),
            "buildings": len(buildings),
            "property_boundaries": len(property_boundaries),
        },
    }
