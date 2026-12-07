#!/usr/bin/env python3
"""Refresh Google Scholar metrics used by the homepage badges."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import requests
except ImportError:  # Local fallback; GitHub Actions installs this package, but keep urllib usable.
    requests = None

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlencode, urlsplit

REQUEST_ERRORS = (OSError,) if requests is None else (OSError, requests.RequestException)
REFRESH_ERRORS = (RuntimeError, TimeoutError, ValueError) + REQUEST_ERRORS


SCHOLAR_ID = os.environ.get("GOOGLE_SCHOLAR_ID", "IU9omVgAAAAJ")
SCHOLAR_URL = f"https://scholar.google.com/citations?user={SCHOLAR_ID}&hl=en"
PRIMARY_OUTPUT = Path("google-scholar-stats/gs_data.json")
ARTICLES_OUTPUT = Path("google-scholar-stats/articles.json")
LEGACY_OUTPUT = Path("assets/data/scholar-metrics.json")
DEFAULT_NAME = "Jian Liu"


def fetch_profile() -> str:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
        )
    }
    if requests is None:
        request = urllib.request.Request(SCHOLAR_URL, headers=headers)
        with urllib.request.urlopen(request, timeout=25) as response:
            return response.read().decode("utf-8", errors="replace")

    response = requests.get(
        SCHOLAR_URL,
        headers=headers,
        timeout=30,
    )
    response.raise_for_status()
    return response.text


def parse_metrics(html: str) -> dict[str, int | str]:
    if "recaptcha" in html.lower() or "unusual traffic" in html.lower():
        raise RuntimeError("Google Scholar returned captcha / unusual traffic page.")

    metrics: dict[str, int | str] = {}
    if BeautifulSoup is not None:
        soup = BeautifulSoup(html, "html.parser")
        name_tag = soup.select_one("#gsc_prf_in")
        rows = soup.select("table#gsc_rsb_st tbody tr")
        for row in rows:
            cells = row.select("td")
            if len(cells) < 2:
                continue
            label = cells[0].get_text(strip=True).lower()
            value = cells[1].get_text(strip=True)
            digits = re.sub(r"[^\d]", "", value)
            if not digits:
                continue
            parsed = int(digits)
            if "citation" in label:
                metrics["citedby"] = parsed
            elif "h-index" in label:
                metrics["hindex"] = parsed
            elif "i10-index" in label:
                metrics["i10index"] = parsed
        name = name_tag.get_text(strip=True) if name_tag else DEFAULT_NAME
    else:
        name_match = re.search(r'<div id="gsc_prf_in">([^<]+)</div>', html)
        rows = re.findall(
            r'<td[^>]*class="gsc_rsb_sc1"[^>]*>.*?'
            r"(Citations|h-index|i10-index).*?</td>\s*"
            r'<td[^>]*class="gsc_rsb_std"[^>]*>([^<]+)</td>',
            html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        for label, value in rows:
            digits = re.sub(r"[^\d]", "", value)
            if not digits:
                continue
            parsed = int(digits)
            key = label.lower()
            if key == "citations":
                metrics["citedby"] = parsed
            elif key == "h-index":
                metrics["hindex"] = parsed
            elif key == "i10-index":
                metrics["i10index"] = parsed
        name = name_match.group(1).strip() if name_match else DEFAULT_NAME

    missing = {"citedby", "hindex", "i10index"} - metrics.keys()
    if missing:
        raise RuntimeError(f"Missing Google Scholar metrics: {', '.join(sorted(missing))}.")

    metrics["name"] = name
    return metrics


def parse_scholar_api(payload: dict) -> dict[str, int | str]:
    if "error" in payload:
        raise RuntimeError("Scholar API returned an error.")
    fields = {"citations": "citedby", "h_index": "hindex", "i10_index": "i10index"}
    metrics = {}
    table = payload.get("cited_by", {}).get("table", [])
    for row in table:
        for source, target in fields.items():
            value = row.get(source, {}).get("all")
            if type(value) is int and value >= 0:
                metrics[target] = value
    if set(metrics) != set(fields.values()):
        raise RuntimeError("Scholar API did not return all three metrics.")
    metrics["name"] = payload.get("author", {}).get("name") or DEFAULT_NAME
    return metrics


def fetch_scholar_page(start: int = 0) -> dict:
    key = os.environ.get("SERPAPI_API_KEY")
    if not key:
        raise RuntimeError("SERPAPI_API_KEY is required for the GitHub-hosted refresh.")
    query = urlencode({
        "engine": "google_scholar_author",
        "author_id": SCHOLAR_ID,
        "hl": "en",
        "api_key": key,
        "sort": "pubdate",
        "num": 100,
        "start": start,
    })
    try:
        with urllib.request.urlopen("https://serpapi.com/search.json?" + query, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Scholar API request failed (HTTP {exc.code}).") from None
    except (OSError, ValueError):
        raise RuntimeError("Scholar API response could not be read.") from None
    if payload.get("error") or payload.get("search_metadata", {}).get("status", "Success") != "Success":
        raise RuntimeError("Scholar API returned an unsuccessful response.")
    return payload


def collect_scholar_articles(first_page: dict) -> list[dict]:
    page, start = first_page, 0
    articles = {}
    while True:
        entries = page.get("articles")
        if not isinstance(entries, list) or not entries:
            raise RuntimeError("Scholar API returned an empty or incomplete publication list.")
        for entry in entries:
            citation_id = entry.get("citation_id")
            title = entry.get("title")
            if not isinstance(citation_id, str) or not citation_id.startswith(SCHOLAR_ID + ":") or not title:
                raise RuntimeError("Scholar API supplied a publication without a valid title or ID.")
            query = urlencode({"user": SCHOLAR_ID, "view_op": "view_citation", "citation_for_view": citation_id})
            articles[citation_id] = {
                "id": citation_id,
                "title": title,
                "authors": entry.get("authors") or "",
                "publication": entry.get("publication") or "",
                "year": str(entry.get("year") or ""),
                "cited_by": (entry.get("cited_by") or {}).get("value"),
                "url": "https://scholar.google.com/citations?" + query,
            }
        next_link = page.get("serpapi_pagination", {}).get("next")
        if not next_link:
            break
        params = parse_qs(urlsplit(next_link).query)
        offset = int((params.get("start") or params.get("cstart") or [start])[0])
        if offset <= start:
            raise RuntimeError("Scholar API supplied a non-advancing publication page.")
        start = offset
        page = fetch_scholar_page(start)
    return sorted(articles.values(), key=lambda entry: entry["year"], reverse=True)


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    articles = None
    try:
        if os.environ.get("SCHOLAR_BACKEND") == "serpapi":
            first_page = fetch_scholar_page()
            scraped = parse_scholar_api(first_page)
            articles = collect_scholar_articles(first_page)
        else:
            scraped = parse_metrics(fetch_profile())
    except REFRESH_ERRORS as exc:
        print(f"Could not refresh Google Scholar data: {exc}", file=sys.stderr)
        return 1

    primary = {
        "name": scraped["name"],
        "scholar_id": SCHOLAR_ID,
        "citedby": scraped["citedby"],
        "hindex": scraped["hindex"],
        "i10index": scraped["i10index"],
    }
    previous = json.loads(PRIMARY_OUTPUT.read_text(encoding="utf-8")) if PRIMARY_OUTPUT.exists() else {}
    if previous.get("updated") and all(previous.get(key) == value for key, value in primary.items()):
        primary = previous
    else:
        primary["updated"] = datetime.now(timezone.utc).date().isoformat()
    legacy = {
        "citations": primary["citedby"],
        "hIndex": primary["hindex"],
        "i10Index": primary["i10index"],
    }

    if articles is not None:
        previous_articles = json.loads(ARTICLES_OUTPUT.read_text(encoding="utf-8")) if ARTICLES_OUTPUT.exists() else {}
        if previous_articles.get("scholar_id") != SCHOLAR_ID or previous_articles.get("articles") != articles:
            write_json(ARTICLES_OUTPUT, {
                "scholar_id": SCHOLAR_ID,
                "updated": datetime.now(timezone.utc).date().isoformat(),
                "articles": articles,
            })
        print(f"Fetched {len(articles)} Google Scholar publications.")
    write_json(PRIMARY_OUTPUT, primary)
    write_json(LEGACY_OUTPUT, legacy)
    print(json.dumps(primary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
