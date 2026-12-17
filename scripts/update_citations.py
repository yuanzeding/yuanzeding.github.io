#!/usr/bin/env python3
"""Refresh _data/citations.yml from the public Google Scholar profile.

Run weekly by .github/workflows/update-citations.yml. It can also be run by
hand from the repository root:

    pip install requests beautifulsoup4 pyyaml
    python scripts/update_citations.py

Google Scholar has no official API, so this reads the public profile page.
Scholar sometimes answers automated requests with a CAPTCHA. If that happens,
or the page cannot be parsed, the script exits with an error and leaves
citations.yml untouched. If the SERPAPI_KEY environment variable is set, the
script falls back to SerpApi's Google Scholar Author API instead.

It never edits _data/publications.yml (the hand-curated refereed list), but it
lists Scholar entries that are not in that file, so new papers are easy to spot.
"""

from __future__ import annotations

import datetime as dt
import math
import os
import re
import sys
from pathlib import Path

import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
CITATIONS = ROOT / "_data" / "citations.yml"
PUBLICATIONS = ROOT / "_data" / "publications.yml"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# A drop in total citations larger than this is treated as a bad read.
MAX_DROP = 0.10


class FetchError(RuntimeError):
    pass


def scholar_user_id(url: str) -> str:
    m = re.search(r"[?&]user=([\w-]+)", url)
    if not m:
        raise SystemExit(f"No user= id in scholar_url: {url}")
    return m.group(1)


def _int(text: str) -> int:
    return int(text.replace(",", "").strip())


def parse_profile(html: str) -> dict:
    """Parse the Scholar profile page into the citations.yml fields."""
    if "gs_captcha" in html or "unusual traffic" in html.lower():
        raise FetchError("Google Scholar returned a CAPTCHA page")
    soup = BeautifulSoup(html, "html.parser")

    table = soup.find("table", id="gsc_rsb_st")
    if table is None:
        raise FetchError("citation table (gsc_rsb_st) not found on the page")
    heads = [th.get_text(strip=True) for th in table.find_all("th", class_="gsc_rsb_sth")]
    values = [_int(td.get_text()) for td in table.find_all("td", class_="gsc_rsb_std")]
    if len(values) != 6:
        raise FetchError(f"expected 6 numbers in the citation table, got {len(values)}")
    since_label = next((h for h in heads if h.lower().startswith("since")), "Since")

    # Bar chart: years are listed in order; a bar's z-index counts back from
    # the last year, so years with zero citations (no bar) are handled.
    years = [_int(s.get_text()) for s in soup.find_all("span", class_="gsc_g_t")]
    per_year = {y: 0 for y in years}
    for a in soup.find_all("a", class_="gsc_g_a"):
        label = a.find("span", class_="gsc_g_al")
        if label is None:
            continue
        m = re.search(r"z-index:\s*(\d+)", a.get("style", ""))
        if m and years:
            idx = len(years) - int(m.group(1))
            if 0 <= idx < len(years):
                per_year[years[idx]] = _int(label.get_text())

    articles = []
    for tr in soup.find_all("tr", class_="gsc_a_tr"):
        title = tr.find("a", class_="gsc_a_at")
        year = tr.find("span", class_="gsc_a_h")
        if title:
            articles.append({
                "title": title.get_text(strip=True),
                "year": year.get_text(strip=True) if year else "",
            })

    return {
        "total": values[0], "total_since": values[1],
        "h_index": values[2], "h_index_since": values[3],
        "i10_index": values[4], "i10_index_since": values[5],
        "since_label": since_label,
        "per_year": per_year,
        "articles": articles,
    }


def fetch_scholar(user: str) -> dict:
    url = "https://scholar.google.com/citations"
    params = {"user": user, "hl": "en", "cstart": 0, "pagesize": 100}
    r = requests.get(url, params=params, headers=HEADERS, timeout=30)
    if r.status_code != 200:
        raise FetchError(f"Google Scholar answered HTTP {r.status_code}")
    return parse_profile(r.text)


def fetch_serpapi(user: str, key: str) -> dict:
    r = requests.get(
        "https://serpapi.com/search.json",
        params={"engine": "google_scholar_author", "author_id": user,
                "hl": "en", "num": 100, "api_key": key},
        timeout=60,
    )
    if r.status_code != 200:
        raise FetchError(f"SerpApi answered HTTP {r.status_code}")
    data = r.json()
    cited = data.get("cited_by") or {}
    rows = {}
    since_key = None
    for row in cited.get("table", []):
        for name, cols in row.items():
            rows[name] = cols
            since_key = since_key or next((k for k in cols if k.startswith("since_")), None)
    if not {"citations", "h_index", "i10_index"} <= rows.keys() or not since_key:
        raise FetchError("SerpApi response has no citation table")
    per_year = {int(g["year"]): int(g.get("citations", 0)) for g in cited.get("graph", [])}
    return {
        "total": rows["citations"]["all"], "total_since": rows["citations"][since_key],
        "h_index": rows["h_index"]["all"], "h_index_since": rows["h_index"][since_key],
        "i10_index": rows["i10_index"]["all"], "i10_index_since": rows["i10_index"][since_key],
        "since_label": "Since " + since_key.split("_", 1)[1],
        "per_year": per_year,
        "articles": [{"title": a.get("title", ""), "year": a.get("year", "")}
                     for a in data.get("articles", [])],
    }


def axis_max(counts: list[int]) -> int:
    """Top of the bar-chart axis: a round number that quarters evenly."""
    peak = max(counts, default=0)
    step = 20 if peak <= 200 else 100
    return max(step, step * math.ceil(peak / step))


def norm(title: str) -> str:
    title = re.sub(r"&\w+;", " ", title)          # HTML entities in publications.yml
    title = re.sub(r"<[^>]+>", " ", title)
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def write_citations(old: dict, new: dict) -> None:
    years = sorted(new["per_year"])
    per_year = "\n".join(
        f"  - {{ year: {y}, count: {new['per_year'][y]} }}" for y in years)
    text = f"""# Google Scholar citation summary for the Publications page.
# Updated automatically every week by .github/workflows/update-citations.yml
# (scripts/update_citations.py). Hand edits are overwritten on the next run.
as_of: "{dt.date.today():%b %Y}"
scholar_url: "{old['scholar_url']}"
total: {new['total']}
since_label: "{new['since_label']}"
total_since: {new['total_since']}
h_index: {new['h_index']}
h_index_since: {new['h_index_since']}
i10_index: {new['i10_index']}
i10_index_since: {new['i10_index_since']}
axis_max: {axis_max(list(new['per_year'].values()))}            # top of the bar-chart axis
per_year:
{per_year}
"""
    CITATIONS.write_text(text)


def report_new_articles(articles: list[dict]) -> list[str]:
    known = {norm(p["title"]) for p in yaml.safe_load(PUBLICATIONS.read_text())}
    return [f"{a['title']} ({a['year']})" for a in articles if norm(a["title"]) not in known]


def summary(lines: list[str]) -> None:
    print("\n".join(lines))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as fh:
            fh.write("\n".join(lines) + "\n")


def main() -> int:
    old = yaml.safe_load(CITATIONS.read_text())
    user = scholar_user_id(old["scholar_url"])

    try:
        new = fetch_scholar(user)
        source = "Google Scholar"
    except (FetchError, requests.RequestException) as err:
        key = os.environ.get("SERPAPI_KEY")
        if not key:
            print(f"::error::{err}. citations.yml left unchanged.", file=sys.stderr)
            return 1
        print(f"::warning::{err}; falling back to SerpApi", file=sys.stderr)
        new = fetch_serpapi(user, key)
        source = "SerpApi"

    if new["total"] < (1 - MAX_DROP) * old["total"]:
        print(f"::error::Total citations fell from {old['total']} to {new['total']}; "
              "treating this as a bad read. citations.yml left unchanged.", file=sys.stderr)
        return 1

    write_citations(old, new)
    lines = [
        f"## Citations from {source}",
        f"- Citations: {old['total']} -> {new['total']} ({new['since_label']}: {new['total_since']})",
        f"- h-index: {new['h_index']}, i10-index: {new['i10_index']}",
    ]
    unlisted = report_new_articles(new["articles"])
    if unlisted:
        lines += ["", "### On Scholar but not in _data/publications.yml",
                  "(Preprints, abstracts and in-prep entries show up here too.)", ""]
        lines += [f"- {t}" for t in unlisted]
    summary(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
