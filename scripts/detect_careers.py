"""Find each company's careers page and recognise the hiring system behind it.

Phase A of docs/strategy/company-coverage.md. Many companies don't post on a shared job board
under their own name: their website's "Careers" link leads to Workday, SuccessFactors, an
embedded Greenhouse board under another slug, or their own pages. This reads the company's
website (homepage, then its careers page), and recognises the system from links, embeds and
redirects. A system we can read sets the company's `ats`/`slug`, so scripts/verify_companies.py
and the pipeline pick it up; one we can't read yet is recorded in `careers` for phase D.

Good citizen: robots.txt is checked for every host, requests are paced per host by HttpClient,
and at most a handful of pages are read per company.

Run: python scripts/detect_careers.py [--only NAME ...] [--all] [--limit N] [--report FILE]
By default it checks companies whose board isn't verified yet.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import yaml  # noqa: E402

from sources import careersite  # noqa: E402
from sources.http import USER_AGENT, FetchError, HttpClient  # noqa: E402
from verify_companies import rewrite_yaml  # noqa: E402
# The detection itself lives in sources/ so the daily HN careers reader can use it too.
from sources.careers_detect import (  # noqa: E402,F401
    ANCHOR, CAREER_PATHS, CAREER_WORDS, JOB_POSTING, MAX_PAGES, NEVER_FETCH, NOT_SLUGS, SITEMAP_FIRST, SUPPORTED,
    TEAMTAILOR_ASSETS, UNSUPPORTED, Detection, Found, Robots, career_links, detect, fingerprint, first_address,
    registrable)

COMPANIES = ROOT / "config" / "companies.yaml"
YC_SOURCE = "https://raw.githubusercontent.com/yc-oss/api/main/companies/all.json"
# --- companies.yaml ----------------------------------------------------------------------------

def yc_websites(source: str = YC_SOURCE) -> dict[str, str]:
    """Company name -> website from the yc-oss dataset (all YC companies, hiring or not)."""
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(source, headers={"User-Agent": USER_AGENT}), timeout=60) as r:
            data = json.load(r)
    except Exception as e:  # noqa: BLE001 - the dataset is a convenience; hand-written websites still work
        print(f"yc-oss dataset unavailable ({e}); using websites on file only", file=sys.stderr)
        return {}
    return {norm(c["name"]): c["website"] for c in data if c.get("name") and c.get("website")}


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def apply(company: dict[str, Any], d: Detection, owners: dict[tuple[str, str], str] | None = None) -> dict[str, Any]:
    """The company entry after detection. A readable board resets verification so it is re-probed.

    `owners` maps (ats, slug) to the company already listed with that board. Acquired companies
    often send their careers page to the buyer (Moveworks -> ServiceNow); taking that board would
    list the buyer's jobs twice, under the wrong name and without its India-only filter.
    """
    updated = dict(company, website=urlparse(d.website).netloc or d.website)
    best = d.best
    if best is None:
        updated["careers"] = f"not found ({d.pages} pages read" + (f", {len(d.blocked)} disallowed" if d.blocked else "") + ")"
        return updated
    seen_on = urlparse(best.url).netloc
    own = d.own_domains()
    owner = (owners or {}).get((best.system, str(best.slug)))
    if owner and owner != company["name"]:
        updated["careers"] = f"same board as {owner} (acquired?): {best.url}"
    elif best.system == "careersite" and registrable(seen_on) not in own:
        # Job data on someone else's site is their listing, not this company's careers site:
        # YC's company pages carry it, and taking ycombinator.com would read every YC job.
        updated["careers"] = f"job listing on {registrable(seen_on)}: {best.url}"
    elif registrable(seen_on) not in own and not fingerprint("", best.url):
        # Found on another company's own site, not on a hiring system: most likely the buyer's.
        updated["careers"] = f"on another company's site (acquired?): {best.url}"
    elif best.supported:
        if (best.system, best.slug) != (company.get("ats"), str(company.get("slug"))):
            updated.update(ats=best.system, slug=best.slug)
            for k in ("verified", "jobs", "ai_jobs", "checked"):
                updated.pop(k, None)  # not yet probed under the new board
        updated["careers"] = f"{best.system}: {best.url}"
    else:
        updated["careers"] = f"{best.system} (no adapter yet): {best.url}"
    return updated


def retryable(careers: str) -> bool:
    """Nothing found, or a system we couldn't read: worth another look once the detector learns more."""
    # "job listing on ycombinator.com": YC company pages are readable now (sources/yc_jobs.py).
    return careers.startswith("not found") or "(no adapter yet)" in careers \
        or careers.startswith("job listing on ycombinator.com")


def report(companies: list[dict[str, Any]], skipped: list[str]) -> str:
    """Every company detection has read so far (runs resume, so one run sees only part)."""
    read = [c for c in companies if c.get("careers")]
    summary = Counter(c["careers"].split(":")[0].split(" (")[0] for c in read)
    lines = ["# Careers-system detection", "",
             f"{len(read)} companies read; {sum(1 for c in read if c.get('verified'))} now have a readable board. "
             "Systems found: " + ", ".join(f"{k} {v}" for k, v in summary.most_common()) + ".", "",
             "| Company | Website | Careers system | Board readable |", "|---|---|---|---|",
             *(f"| {c['name']} | {c.get('website', '')} | {c['careers']} | {'yes' if c.get('verified') else ''} |"
               for c in read)]
    if skipped:
        lines += ["", "No website on file: " + ", ".join(skipped) + "."]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", nargs="*", help="check only these company names")
    parser.add_argument("--all", action="store_true", help="check every company, even verified ones and ones read before")
    parser.add_argument("--limit", type=int, default=0, help="stop after N companies")
    parser.add_argument("--report", type=Path, help="write a Markdown summary here")
    parser.add_argument("--minutes", type=float, default=0,
                        help="stop starting new companies after this long; the rest wait for the next run")
    parser.add_argument("--retry-not-found", action="store_true",
                        help="also re-read companies with no readable board yet (after the detector learns a system)")
    parser.add_argument("--report-only", action="store_true",
                        help="rewrite the report from companies.yaml (after verify_companies.py) and stop")
    args = parser.parse_args()

    text = COMPANIES.read_text()
    companies = yaml.safe_load(text)["companies"]
    if args.report_only:
        if args.report:
            args.report.write_text(report(companies, []))
        return 0
    if args.only:
        todo = [c for c in companies if c["name"] in set(args.only)]
    elif args.all:
        todo = companies
    else:
        # Unverified, and not read by an earlier run: a run cut short by --minutes resumes here.
        todo = [c for c in companies if not c.get("verified") and (
            not c.get("careers") or (args.retry_not_found and retryable(str(c["careers"]))))]
        # Never-read companies first: a run cut short by --minutes must not spend itself on retries.
        todo.sort(key=lambda c: bool(c.get("careers")))
    if args.limit:
        todo = todo[: args.limit]

    yc = yc_websites() if any(not c.get("website") and c["category"] == "yc" for c in todo) else {}
    http = HttpClient(retries=1, timeout=15)
    robots = Robots(http)
    owners = {(c.get("ats"), str(c.get("slug"))): c["name"] for c in companies if c.get("verified")}
    results: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []  # no website on file

    def save() -> None:
        # Saved every few companies, so a run cut off by the job's time limit keeps its work.
        COMPANIES.write_text(rewrite_yaml(text, results))
        if args.report:
            args.report.write_text(report(yaml.safe_load(COMPANIES.read_text())["companies"], skipped))

    deadline = time.monotonic() + args.minutes * 60 if args.minutes else None
    for i, company in enumerate(todo, 1):
        if deadline and time.monotonic() > deadline:
            print(f"Time budget reached after {i - 1}/{len(todo)} companies; the rest wait for the next run.")
            break
        website = company.get("website") or yc.get(norm(company["name"]))
        if not website:
            print(f"[{i}/{len(todo)}] {company['name']}: no website on file, skipped", flush=True)
            skipped.append(company["name"])
            continue
        d = detect(http, website, robots)
        updated = apply(company, d, owners)
        results[company["name"]] = updated
        changed = (updated.get("ats"), str(updated.get("slug"))) != (company.get("ats"), str(company.get("slug")))
        if changed:
            # Claimed for this run too: a second company landing on the same board is noted, not moved.
            owners.setdefault((updated["ats"], str(updated["slug"])), company["name"])
        print(f"[{i}/{len(todo)}] {company['name']}: {updated['careers']}{'  (board changed)' if changed else ''}", flush=True)
        if i % 10 == 0:
            save()
    save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
