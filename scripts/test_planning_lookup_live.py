#!/usr/bin/env python3
import json
import re
import ssl
import sys
import urllib.parse
import urllib.request

from planning_lookup import resolve_planning_lookup


TEST_POSTCODES = [
    "SW1A 2AA",
    "EC1A 1BB",
    "W1A 0AX",
    "M1 1AE",
    "B1 1BB",
    "LS1 4AP",
    "L1 8JQ",
    "BS1 5AH",
    "NE1 1AD",
    "S1 2HE",
    "NG1 1AA",
    "CV1 2GT",
    "LE1 5YA",
    "G1 1XQ",
    "EH1 2NG",
    "CF10 1EP",
    "BT1 5GS",
    "AB10 1XG",
    "PL1 2AA",
    "BN1 1EE",
]


def open_with_ssl_fallback(req: urllib.request.Request, timeout: int = 14):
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


def fetch_url(url: str, timeout: int = 14):
    req = urllib.request.Request(url, headers={"User-Agent": "AtlasPro/1.0"})
    with open_with_ssl_fallback(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="ignore")
        final_url = resp.geturl() if hasattr(resp, "geturl") else url
        status = getattr(resp, "status", 200)
    return status, final_url, body


def looks_like_search_page(html: str, postcode: str) -> bool:
    text = (html or "").lower()
    pc = postcode.replace(" ", "").lower()
    if "advanced search" in text:
        return True
    if "planning application" in text and "search" in text:
        return True
    if "pagedsearchresults.do" in text or "showing 1-" in text:
        return True
    if "searchcriteria.postcode" in text:
        return True
    if pc and pc in re.sub(r"[^a-z0-9]", "", text):
        return True
    return False


def row_str(cols):
    return " | ".join(cols)


def main():
    results = []
    for pc in TEST_POSTCODES:
        entry = {
            "postcode": pc,
            "ok": False,
            "strategy": "",
            "local_authority": "",
            "search_url": "",
            "final_url": "",
            "http_status": 0,
            "looks_like_search": False,
            "error": "",
        }
        try:
            resolved = resolve_planning_lookup(pc)
            entry["ok"] = bool(resolved.get("ok"))
            entry["strategy"] = str(resolved.get("strategy") or "")
            entry["local_authority"] = str(resolved.get("local_authority") or "")
            entry["search_url"] = str(resolved.get("search_url") or "")
            if not entry["ok"] or not entry["search_url"]:
                entry["error"] = str(resolved.get("error") or "no_search_url")
                results.append(entry)
                continue

            status, final_url, html = fetch_url(entry["search_url"])
            entry["http_status"] = int(status)
            entry["final_url"] = final_url
            entry["looks_like_search"] = looks_like_search_page(html, pc)
            if not entry["looks_like_search"]:
                entry["error"] = "page_not_search_like"
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        results.append(entry)

    passed = sum(1 for r in results if r["ok"] and r["http_status"] < 400 and r["looks_like_search"])
    partial = sum(1 for r in results if r["ok"] and r["http_status"] < 400 and not r["looks_like_search"])
    failed = len(results) - passed - partial

    print("postcode | pass | status | strategy | local_authority | final_host | note")
    print("-" * 120)
    for r in results:
        host = ""
        if r["final_url"]:
            host = urllib.parse.urlsplit(r["final_url"]).netloc
        is_pass = r["ok"] and r["http_status"] < 400 and r["looks_like_search"]
        note = "ok" if is_pass else (r["error"] or "review")
        print(
            row_str(
                [
                    r["postcode"],
                    "yes" if is_pass else "no",
                    str(r["http_status"] or "-"),
                    r["strategy"] or "-",
                    (r["local_authority"] or "-")[:34],
                    (host or "-")[:34],
                    note[:44],
                ]
            )
        )

    print("")
    print(f"SUMMARY: total={len(results)} pass={passed} partial={partial} fail={failed}")
    print("")
    print(json.dumps({"summary": {"total": len(results), "pass": passed, "partial": partial, "fail": failed}, "results": results}, indent=2))

    if failed:
        return 2
    if partial:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
