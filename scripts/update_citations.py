#!/usr/bin/env python3
"""Refresh _data/citations.yml from the SciX (NASA ADS) API.

Run weekly by .github/workflows/update-citations.yml. It can also be run by
hand from the repository root:

    pip install requests pyyaml
    SCIX_API_TOKEN=... python scripts/update_citations.py

The token is a personal SciX API token (scixplorer.org -> Account Settings ->
API Token). In GitHub it is read from the repository secret SCIX_API_TOKEN.

The papers counted are those matching `scix_query` in citations.yml (by default
the ORCID iD). The script writes the citation totals, h-index and i10-index for
all papers and for refereed papers only, and citations received per year.

On any failure, or an implausible drop in total citations, it exits with an
error and leaves citations.yml untouched. It never edits _data/publications.yml
(the hand-curated list), but it lists refereed SciX papers missing from it, so
new papers are easy to spot.
"""

from __future__ import annotations

import datetime as dt
import math
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
CITATIONS = ROOT / "_data" / "citations.yml"
PUBLICATIONS = ROOT / "_data" / "publications.yml"

API = "https://api.scixplorer.org/v1"
SOURCE = "SciX / NASA ADS"

# A drop in total citations larger than this is treated as a bad read.
MAX_DROP = 0.10


class FetchError(RuntimeError):
    pass


def api(session: requests.Session, method: str, path: str, **kw) -> dict:
    r = session.request(method, f"{API}/{path}", timeout=60, **kw)
    if r.status_code == 401:
        raise FetchError("SciX rejected the API token (HTTP 401); check the SCIX_API_TOKEN secret")
    if r.status_code != 200:
        raise FetchError(f"SciX {path} answered HTTP {r.status_code}: {r.text[:200]}")
    return r.json()


def search_papers(session: requests.Session, query: str) -> list[dict]:
    data = api(session, "GET", "search/query", params={
        "q": query,
        "fl": "bibcode,title,year,property,citation_count",
        "rows": 2000,
        "sort": "date desc",
    })
    docs = data.get("response", {}).get("docs", [])
    if not docs:
        raise FetchError(f"SciX found no papers for {query!r}")
    return docs


def fetch_metrics(session: requests.Session, bibcodes: list[str]) -> dict:
    return api(session, "POST", "metrics", json={"bibcodes": bibcodes})


def citations_per_year(metrics: dict) -> dict[int, int]:
    """Citations received each year, summed over refereed and non-refereed
    citing and cited papers, from the first year with any citations."""
    hist = metrics.get("histograms", {}).get("citations", {})
    parts = [v for k, v in hist.items() if not k.endswith("normalized")]
    if not parts:
        raise FetchError("metrics response has no citation histogram")
    totals: dict[int, int] = {}
    for part in parts:
        for year, n in part.items():
            totals[int(year)] = totals.get(int(year), 0) + int(n)
    this_year = dt.date.today().year
    nonzero = [y for y, n in totals.items() if n]
    if not nonzero:
        return {}
    return {y: totals.get(y, 0) for y in range(min(nonzero), this_year + 1)}


def parse(metrics: dict) -> dict:
    try:
        cs, csr = metrics["citation stats"], metrics["citation stats refereed"]
        ind, indr = metrics["indicators"], metrics["indicators refereed"]
        return {
            "total": int(cs["total number of citations"]),
            "h_index": int(ind["h"]),
            "i10_index": int(ind["i10"]),
            "total_second": int(csr["total number of citations"]),
            "h_index_second": int(indr["h"]),
            "i10_index_second": int(indr["i10"]),
            "per_year": citations_per_year(metrics),
        }
    except (KeyError, TypeError, ValueError) as err:
        raise FetchError(f"unexpected metrics response ({err!r})") from err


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
    query = old["scix_query"]
    view_url = ("https://ui.adsabs.harvard.edu/search/q=" + quote(query, safe="")
                + "&sort=date%20desc%2C%20bibcode%20desc")
    per_year = "\n".join(
        f"  - {{ year: {y}, count: {n} }}" for y, n in sorted(new["per_year"].items()))
    text = f"""# Citation summary for the Publications page, from the SciX (NASA ADS) API.
# Updated automatically every week by .github/workflows/update-citations.yml
# (scripts/update_citations.py). Hand edits are overwritten on the next run,
# except scix_query, which chooses the papers that are counted.
source: "{SOURCE}"
as_of: "{dt.date.today():%b %Y}"
scix_query: '{query}'
view_url: "{view_url}"
total: {new['total']}
h_index: {new['h_index']}
i10_index: {new['i10_index']}
label_second: "Refereed"   # same metrics, refereed papers only
total_second: {new['total_second']}
h_index_second: {new['h_index_second']}
i10_index_second: {new['i10_index_second']}
axis_max: {axis_max(list(new['per_year'].values()))}            # top of the bar-chart axis
per_year:
{per_year}
"""
    CITATIONS.write_text(text)


def unlisted_refereed(docs: list[dict]) -> list[str]:
    known = {norm(p["title"]) for p in yaml.safe_load(PUBLICATIONS.read_text())}
    out = []
    for d in docs:
        title = (d.get("title") or [""])[0]
        if "REFEREED" in d.get("property", []) and norm(title) not in known:
            out.append(f"{title} ({d.get('year', '')}, {d['bibcode']})")
    return out


def summary(lines: list[str]) -> None:
    print("\n".join(lines))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as fh:
            fh.write("\n".join(lines) + "\n")


def main() -> int:
    token = os.environ.get("SCIX_API_TOKEN") or os.environ.get("ADS_API_TOKEN")
    if not token:
        print("::error::No SCIX_API_TOKEN set. citations.yml left unchanged.", file=sys.stderr)
        return 1
    old = yaml.safe_load(CITATIONS.read_text())

    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {token}"
    try:
        docs = search_papers(session, old["scix_query"])
        new = parse(fetch_metrics(session, [d["bibcode"] for d in docs]))
    except (FetchError, requests.RequestException) as err:
        print(f"::error::{err}. citations.yml left unchanged.", file=sys.stderr)
        return 1

    # Only compare like with like: the first SciX run replaces Scholar numbers.
    if old.get("source") == SOURCE and new["total"] < (1 - MAX_DROP) * old["total"]:
        print(f"::error::Total citations fell from {old['total']} to {new['total']}; "
              "treating this as a bad read. citations.yml left unchanged.", file=sys.stderr)
        return 1

    write_citations(old, new)
    refereed = sum("REFEREED" in d.get("property", []) for d in docs)
    lines = [
        f"## Citations from {SOURCE}",
        f"- Papers matching `{old['scix_query']}`: {len(docs)} ({refereed} refereed)",
        f"- Citations: {old['total']} -> {new['total']} (refereed papers: {new['total_second']})",
        f"- h-index: {new['h_index']}, i10-index: {new['i10_index']}",
    ]
    missing = unlisted_refereed(docs)
    if missing:
        lines += ["", "### Refereed on SciX but not in _data/publications.yml", ""]
        lines += [f"- {t}" for t in missing]
    summary(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
