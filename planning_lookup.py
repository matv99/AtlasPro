import json
import re
import ssl
import urllib.parse
import urllib.request


PLANNING_PORTAL_FALLBACK = "https://www.planningportal.co.uk/find-your-local-planning-authority"
USER_AGENT = "AtlasPro/1.0"


def resolve_planning_lookup(postcode_raw: str) -> dict:
    postcode = _normalize_postcode(postcode_raw)
    if not postcode:
        return {"ok": False, "error": "missing postcode"}

    lpa_url = f"{PLANNING_PORTAL_FALLBACK}?postcode={urllib.parse.quote_plus(postcode)}"
    authority = _choose_local_authority(postcode)
    authority_name = (authority.get("name") or "").strip() if isinstance(authority, dict) else ""
    authority_homepage = _to_https(authority.get("homepage_url") if isinstance(authority, dict) else "")
    if not authority_name:
        authority_name = _fallback_admin_district(postcode)

    search_url, strategy, context_url = _resolve_best_search_url(postcode, authority_homepage)
    if not search_url:
        search_url = lpa_url
        strategy = "planning_portal_fallback"
        context_url = lpa_url

    return {
        "ok": True,
        "postcode": postcode,
        "local_authority": authority_name,
        "authority_homepage": authority_homepage,
        "lpa_url": lpa_url,
        "view_url": context_url or lpa_url,
        "search_url": search_url,
        "strategy": strategy,
    }


def _normalize_postcode(raw: str) -> str:
    return " ".join((raw or "").strip().upper().split())


def _urlopen_with_ssl_fallback(req: urllib.request.Request, timeout: int):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except ssl.SSLCertVerificationError:
        ctx = ssl._create_unverified_context()
        return urllib.request.urlopen(req, timeout=timeout, context=ctx)
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), ssl.SSLCertVerificationError):
            ctx = ssl._create_unverified_context()
            return urllib.request.urlopen(req, timeout=timeout, context=ctx)
        raise


def _http_get(url: str, timeout: int = 10):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        },
    )
    with _urlopen_with_ssl_fallback(req, timeout=timeout) as resp:
        raw = resp.read()
        final_url = resp.geturl() if hasattr(resp, "geturl") else url
    return raw.decode("utf-8", errors="ignore"), final_url


def _http_json(url: str, timeout: int = 10):
    txt, final_url = _http_get(url, timeout=timeout)
    return json.loads(txt), final_url


def _to_https(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    if u.startswith("http://"):
        return "https://" + u[len("http://") :]
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+\-.]*://", u):
        return u
    return "https://" + u.lstrip("/")


def _extract_links(html_text: str, base_url: str):
    links = []
    seen = set()
    for href, label_html in re.findall(
        r"<a\b[^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>",
        html_text or "",
        re.IGNORECASE | re.DOTALL,
    ):
        h = (href or "").strip()
        if not h:
            continue
        h_low = h.lower()
        if h_low.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        full = urllib.parse.urljoin(base_url, h)
        parts = urllib.parse.urlsplit(full)
        if parts.scheme.lower() not in {"http", "https"}:
            continue
        clean = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
        if clean in seen:
            continue
        label = re.sub(r"<[^>]+>", " ", label_html or "")
        label = re.sub(r"\s+", " ", label).strip()
        seen.add(clean)
        links.append((clean, label))
    return links


def _score_link(url: str, label: str) -> int:
    blob = f"{url} {label}".lower()
    score = 0
    if "online-applications" in blob:
        score += 80
    if "publicaccess" in blob:
        score += 70
    if "view and comment" in blob or "view-and-comment" in blob:
        score += 45
    if "planning application" in blob or "planning-applications" in blob:
        score += 35
    if "planning search" in blob or "search planning" in blob:
        score += 25
    if "advanced search" in blob or "advancedsearch" in blob or "advanced-search" in blob:
        score += 20
    if "search.do?action=simple" in blob:
        score += 30
    if "idoxpa-web" in blob:
        score += 40
    if "/planning" in url.lower():
        score += 10
    if "building-control" in blob or "labc" in blob:
        score -= 30
    return score


def _idox_base_prefix(url: str) -> str:
    lower = url.lower()
    for marker in ("/online-applications/", "/idoxpa-web/"):
        idx = lower.find(marker)
        if idx >= 0:
            return _to_https(url[: idx + len(marker)])
    return ""


def _idox_results_url(url: str, postcode: str) -> str:
    base = _idox_base_prefix(url)
    if not base:
        return ""
    params = urllib.parse.urlencode(
        {
            "action": "firstPage",
            "searchType": "Application",
            "searchCriteria.simpleSearchString": postcode,
            "searchCriteria.simpleSearch": "true",
        }
    )
    return f"{base}simpleSearchResults.do?{params}"


def _idox_search_entry_url(url: str, postcode: str) -> str:
    base = _idox_base_prefix(url)
    if not base:
        return ""
    params = urllib.parse.urlencode(
        {
            "action": "simple",
            "searchType": "Application",
            "searchCriteria.simpleSearchString": postcode,
        }
    )
    return f"{base}search.do?{params}"


def _stabilize_idox_target(url: str, postcode: str) -> str:
    if not url:
        return ""
    try:
        _http_get(url, timeout=6)
        return url
    except Exception:
        pass
    fallback = _idox_search_entry_url(url, postcode)
    if not fallback:
        return url
    try:
        _http_get(fallback, timeout=6)
        return fallback
    except Exception:
        return url


def _with_postcode_if_advanced(url: str, postcode: str) -> str:
    parts = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    if "searchCriteria.postcode" not in q:
        q["searchCriteria.postcode"] = [postcode]
    if "advancedSearchResults.do" in parts.path and "action" not in q:
        q["action"] = ["firstPage"]
    query = urllib.parse.urlencode(q, doseq=True)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _choose_local_authority(postcode: str):
    endpoint = f"https://www.gov.uk/api/local-authority?postcode={urllib.parse.quote_plus(postcode)}"
    try:
        payload, _ = _http_json(endpoint, timeout=10)
    except Exception:
        return {}

    if isinstance(payload, dict):
        la = payload.get("local_authority")
        if isinstance(la, dict):
            return la
        las = payload.get("local_authorities")
        if isinstance(las, list):
            for item in las:
                if isinstance(item, dict) and item.get("homepage_url"):
                    return item
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                la = item.get("local_authority")
                if isinstance(la, dict) and la.get("homepage_url"):
                    return la
        if payload and isinstance(payload[0], dict):
            return payload[0]
    return {}


def _fallback_admin_district(postcode: str) -> str:
    try:
        url = f"https://api.postcodes.io/postcodes/{urllib.parse.quote(postcode)}"
        payload, _ = _http_json(url, timeout=8)
        result = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(result, dict):
            return (result.get("admin_district") or "").strip()
    except Exception:
        return ""
    return ""


def _append_candidate(candidates: list, seen: set, url: str):
    u = _to_https(url)
    if not u:
        return
    if u in seen:
        return
    seen.add(u)
    candidates.append(u)


def _discover_idox_by_subdomain(postcode: str, authority_homepage: str):
    if not authority_homepage:
        return ""
    parts = urllib.parse.urlsplit(authority_homepage)
    host = parts.netloc.lower().strip()
    if not host:
        return ""
    bare = host[4:] if host.startswith("www.") else host
    bases = [bare]
    if "." in bare:
        bases.append(bare.split(":", 1)[0])
    roots = []
    for b in bases:
        if b and b not in roots:
            roots.append(b)

    prefixes = ("publicaccess", "pa", "idoxpa", "planningapps", "planning", "citydev-portal")
    path_templates = (
        "/online-applications/search.do?action=simple&searchType=Application",
        "/idoxpa-web/search.do?action=simple&searchType=Application",
    )

    for root in roots:
        for prefix in prefixes:
            host_guess = f"{prefix}.{root}"
            for path in path_templates:
                candidate = f"https://{host_guess}{path}"
                try:
                    html, final_url = _http_get(candidate, timeout=6)
                except Exception:
                    continue
                text = (html or "").lower()
                if not any(sig in text for sig in ("simple search", "online-applications-skin", "idox", "search.do?action=simple")):
                    continue
                url = _idox_results_url(final_url, postcode)
                if url:
                    return _stabilize_idox_target(url, postcode)
    return ""


def _resolve_best_search_url(postcode: str, authority_homepage: str):
    candidates = []
    seen = set()
    _append_candidate(candidates, seen, authority_homepage)

    if authority_homepage:
        parts = urllib.parse.urlsplit(authority_homepage)
        root = f"{parts.scheme}://{parts.netloc}"
        for path in (
            "/planning",
            "/planning-applications",
            "/planning/planning-applications",
            "/planning-and-building-control/planning-applications",
            "/planning/view-and-comment-on-planning-applications",
            "/search?query=planning+applications",
            "/search?q=planning+applications",
        ):
            _append_candidate(candidates, seen, root + path)

    ranked = []
    queued = []
    queued_seen = set()

    for url in candidates[:10]:
        try:
            html_text, final_url = _http_get(url, timeout=9)
        except Exception:
            continue

        links = _extract_links(html_text, final_url)
        idox = _idox_results_url(final_url, postcode)
        if idox:
            ranked.append((120, idox, "idox_from_page", final_url))

        for link, label in links:
            score = _score_link(link, label)
            if score < 35:
                continue
            if "advancedsearch" in link.lower() or "advanced-search" in link.lower():
                ranked.append((score + 15, _with_postcode_if_advanced(link, postcode), "advanced_link", final_url))
            else:
                idox_link = _idox_results_url(link, postcode)
                if idox_link:
                    ranked.append((score + 20, idox_link, "idox_from_link", final_url))
                else:
                    ranked.append((score, link, "planning_link", final_url))

            if link not in queued_seen and len(queued) < 14:
                queued.append(link)
                queued_seen.add(link)

    for url in queued:
        try:
            html_text, final_url = _http_get(url, timeout=8)
        except Exception:
            continue

        idox = _idox_results_url(final_url, postcode)
        if idox:
            ranked.append((130, idox, "idox_deep", final_url))

        for link, label in _extract_links(html_text, final_url):
            score = _score_link(link, label)
            if score < 45:
                continue
            if "advancedsearch" in link.lower() or "advanced-search" in link.lower():
                ranked.append((score + 20, _with_postcode_if_advanced(link, postcode), "advanced_deep", final_url))
                continue
            idox_link = _idox_results_url(link, postcode)
            if idox_link:
                ranked.append((score + 25, idox_link, "idox_deep_link", final_url))

    if not ranked:
        guessed = _discover_idox_by_subdomain(postcode, authority_homepage)
        if guessed:
            return guessed, "idox_subdomain_guess", authority_homepage
        return "", "", ""
    ranked.sort(key=lambda item: item[0], reverse=True)
    _score, search_url, strategy, context_url = ranked[0]
    if strategy.startswith("idox"):
        search_url = _stabilize_idox_target(search_url, postcode)
    return search_url, strategy, context_url
