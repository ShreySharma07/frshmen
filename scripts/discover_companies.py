"""Find new companies to fetch, verify their boards, and add a batch to config/companies.yaml.

Three sources (see docs/decisions.md):
- yc-oss: hiring YC startups from batch 2021 on, any sector and any size (2026-12-15; before,
  AI-tagged ones with 10+ people).
- Hacker News "Who is hiring?": board links (Greenhouse, Lever, Ashby, Workable,
  SmartRecruiters, Workday) inside the last two monthly threads' posts.
- Common Crawl's public URL index (2026-12-15): every jobs.ashbyhq.com/<slug> the latest crawls
  saw, i.e. Ashby boards we can read through Ashby's official posting API.

Each candidate's board is probed live and kept when it has at least one open title that could be
an SDE, AI/ML, backend or mobile role (extract/role.py on the title; 2026-12-15, Shrey). The run
is stateless: each week probes the next window of each source's list (by ISO week), so a long
list is covered over a few weeks and rejects come round again later. Whatever qualifies goes
into that week's PR.

HN posts that link a company's own careers page are read every day by sources/hn_careers.py.

Run: python scripts/discover_companies.py [--min N] [--max N] [--dry-run] [--pr-body FILE]
Exit 0 always on success; prints "ready=true|false" (also to $GITHUB_OUTPUT).
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from datetime import date
from urllib.parse import unquote, urlparse
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # `sources`
sys.path.insert(0, str(ROOT / "scripts"))  # sibling scripts, imported the way the tests import them

import yaml  # noqa: E402

import import_yc  # noqa: E402
from verify_companies import AI_TITLE, Board, find_board, format_line, probe_ashby  # noqa: E402
from extract.profile import load_profile  # noqa: E402
from extract.role import match_role  # noqa: E402
from sources import hn  # noqa: E402
from sources.http import FetchError, HttpClient  # noqa: E402

COMPANIES = ROOT / "config" / "companies.yaml"
MIN_BATCH = 1  # whatever qualifies goes in that week's PR (Shrey, 2026-12-07); it was 10
MAX_BATCH = 100  # 20 until 2026-12-15, when the YC filter widened and the Ashby index came in
# Bound one run's probing per source, paced 2 s per host. A YC or HN candidate is a few requests
# across ATS hosts; an Ashby-index candidate is one request to Ashby (~20 min for 600).
MAX_CANDIDATES = 200
MAX_ASHBY_INDEX = 600
HN_THREADS = 2

# Common Crawl's URL index (https://index.commoncrawl.org): the latest crawls' captures under
# jobs.ashbyhq.com. Read through its public CDX API, a few pages per crawl.
CC_COLLECTIONS = "https://index.commoncrawl.org/collinfo.json"
CC_CRAWLS = 2  # crawls read, of
CC_TRY = 5  # the latest this many: an overloaded crawl's index is skipped for an older one
CC_MAX_PAGES = 40
ASHBY_HOST = "jobs.ashbyhq.com"

# Board links as they appear in HN posts. Lever's EU host and Greenhouse's EU host use
# other APIs, so they're left out rather than mis-probed.
_BOARD_LINKS: list[tuple[str, re.Pattern[str]]] = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([A-Za-z0-9_-]+)")),
    ("lever", re.compile(r"(?<!eu\.)jobs\.lever\.co/([A-Za-z0-9_.-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)")),
    ("workable", re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)")),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)")),
    ("workday", re.compile(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)")),
]
# Path segments that are part of the host's own UI, not a company's board.
_NOT_A_SLUG = {"embed", "j", "api", "jobs", "job", "v1", "en", "careers", "search", "login"}


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def pretty_slug(slug: str) -> str:
    return re.sub(r"[-_.]+", " ", slug.split("/")[0]).strip().title()


def board_links(text: str) -> list[tuple[str, str]]:
    """(ats, slug) for every supported board linked in a post, in order of appearance."""
    text = html.unescape(text or "")
    found: list[tuple[int, str, str]] = []
    for ats, pattern in _BOARD_LINKS:
        for m in pattern.finditer(text):
            slug = "/".join(m.groups()) if ats == "workday" else m.group(1).rstrip(".")
            if ats != "workday" and slug.lower() in _NOT_A_SLUG:
                continue
            found.append((m.start(), ats, slug))
    return list(dict.fromkeys((ats, slug) for _, ats, slug in sorted(found)))


def hn_candidates(threads: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for thread in threads:
        for post in thread.get("children") or []:
            parts = hn.header_parts(post.get("text"))
            links = board_links(post.get("text") or "")
            if not parts or not links:
                continue
            ats, slug = links[0]  # a post's first board link is its own; later ones are rare asides
            name = hn.company_name(parts)[:80]
            # Some headers lead with a place or "Remote"; trust the name only if the board agrees.
            if norm(name) not in norm(slug) and norm(slug) not in norm(name):
                name = pretty_slug(slug)
            out.append({"name": name, "category": "hn", "hq": "global",
                        "ats": ats, "slug": slug})
    return out


def yc_candidates(dataset: list[dict[str, Any]], existing: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in e.items() if k != "verified"}
            for e in import_yc.new_entries(dataset, existing, any_sector=True)]


def ashby_slug(url: str) -> str | None:
    """The board slug in a jobs.ashbyhq.com URL ("https://jobs.ashbyhq.com/Acme%20AI/123" -> "Acme AI")."""
    parts = urlparse(url if "//" in url else f"//{url}")
    if parts.netloc.lower().split(":")[0] != ASHBY_HOST:
        return None
    first = unquote(parts.path.strip("/").split("/")[0]).strip()
    if not first or first.lower() in _NOT_A_SLUG or not re.fullmatch(r"[A-Za-z0-9 _.&'%-]{1,80}", first):
        return None
    return first


def ashby_index_slugs(http: HttpClient) -> list[str]:
    """Ashby board slugs seen by recent Common Crawl crawls, each once (case ignored), sorted.

    The index server is often overloaded (HTTP 503/504, 2026-12-15 dry run): a crawl whose query
    fails is skipped for the next older one, and a page that fails ends that crawl with what it
    already gave. Up to CC_CRAWLS crawls that answer, out of the latest CC_TRY.
    """
    crawls = http.get_json(CC_COLLECTIONS) or []
    slugs: dict[str, str] = {}
    answered = 0
    for crawl in crawls[:CC_TRY]:
        api = crawl.get("cdx-api")
        if not api or answered >= CC_CRAWLS:
            continue
        query = f"{api}?url={ASHBY_HOST}/*&output=json&fl=url"
        try:
            info = http.get_json(f"{query}&showNumPages=true") or {}
        except FetchError as e:
            print(f"Common Crawl {crawl.get('id')}: skipped ({e})", file=sys.stderr, flush=True)
            continue
        answered += 1
        pages = min(int(info.get("pages") or 0), CC_MAX_PAGES)
        for page in range(pages):
            try:
                body = http.get_text(f"{query}&page={page}", accept="application/json") or ""
            except FetchError as e:
                print(f"Common Crawl {crawl.get('id')}: stopped at page {page} ({e})", file=sys.stderr, flush=True)
                break
            for line in body.splitlines():
                try:
                    url = json.loads(line).get("url", "")
                except (json.JSONDecodeError, AttributeError):
                    continue
                slug = ashby_slug(url)
                if slug:
                    slugs.setdefault(slug.lower(), slug)
        print(f"Common Crawl {crawl.get('id')}: {pages} pages, {len(slugs)} Ashby boards so far", flush=True)
    return sorted(slugs.values(), key=str.lower)


_DOMAIN_END = re.compile(r"\.(com|ai|io|co|app|dev|org|net|xyz|so|tech|inc|hq)$", re.I)


def ashby_index_candidates(slugs: Iterable[str]) -> list[dict[str, Any]]:
    # Ashby's API gives no company name: "flagright.com" reads as "Flagright", reviewed in the PR.
    return [{"name": pretty_slug(_DOMAIN_END.sub("", s)), "category": "ashby_index", "hq": "global",
             "ats": "ashby", "slug": s} for s in slugs]


def window(items: list[Any], size: int, week: int) -> list[Any]:
    """This week's slice of a long list, wrapping round, so successive weeks cover all of it."""
    if len(items) <= size:
        return items
    start = (week * size) % len(items)
    return (items[start:] + items[:start])[:size]


def dedupe(candidates: Iterable[dict[str, Any]], existing: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop candidates already on file, by name or by board, and repeats within the batch."""
    names = {norm(c["name"]) for c in existing}
    boards = {(c["ats"], str(c["slug"]).lower()) for c in existing if c.get("ats")}
    out = []
    for c in candidates:
        key = (c["ats"], str(c["slug"]).lower())
        if not norm(c["name"]) or norm(c["name"]) in names or key in boards:
            continue
        names.add(norm(c["name"]))
        boards.add(key)
        out.append(c)
    return out


def role_titles(titles: Iterable[str]) -> int:
    """Titles that could be an SDE, AI/ML, backend or mobile role. On the title alone, so a family
    the description must confirm (plain SWE needs Python) counts here; the pipeline decides."""
    profile = load_profile()
    count = 0
    for t in titles:
        m = match_role(t, "", profile)
        count += m.is_target or m.family is not None
    return count


def qualify(http: HttpClient, candidate: dict[str, Any], today: str) -> dict[str, Any] | None:
    """The candidate as a verified companies.yaml entry, or None if its board has no open title in
    Shrey's roles (2026-12-15; from 2026-12-07 any open job counted). The whole board is fetched."""
    try:
        if candidate["category"] == "ashby_index":
            # The slug came from Ashby's own URLs, so there's nothing to guess on other ATSs.
            board: Board | None = probe_ashby(http.get_json, candidate["slug"])
        else:
            board = find_board(http.get_json, candidate, http)
    except FetchError as e:
        print(f"  {candidate['name']}: no answer ({e})", file=sys.stderr, flush=True)
        return None
    if board is None or not board.titles:
        return None
    fits = role_titles(board.titles)
    if not fits:
        return None
    return dict(candidate, ats=board.ats, slug=board.slug, verified=True, jobs=len(board.titles),
                ai_jobs=sum(bool(AI_TITLE.search(t)) for t in board.titles), role_jobs=fits, checked=today)


def pick(found: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    # Most titles in Shrey's roles first, then AI/ML ones. role_jobs is a ranking aid, not stored.
    ranked = sorted(found, key=lambda c: (-c["role_jobs"], -c["ai_jobs"], -c["jobs"], c["name"].lower()))
    return [{k: v for k, v in c.items() if k != "role_jobs"} for c in ranked[:limit]]


def append_section(text: str, entries: list[dict[str, Any]], today: str) -> str:
    lines = [f"\n  # --- Auto-discovered on {today} (scripts/discover_companies.py) ---\n"]
    lines += [format_line("  ", e) for e in entries]
    return text.rstrip("\n") + "\n" + "".join(lines)


def pr_body(entries: list[dict[str, Any]]) -> str:
    rows = [f"| {e['name']} | {e['category']} | {e['ats']} | `{e['slug']}` | {e['jobs']} | {e['ai_jobs']} |"
            for e in entries]
    return "\n".join([
        f"Adds {len(entries)} companies found by `scripts/discover_companies.py`. Each board was probed "
        "live and has at least one open SDE, AI/ML, backend or mobile title.",
        "",
        "Check that each board belongs to the company named (a slug can hit a namesake), then merge. "
        "Delete any line you don't want.",
        "",
        "| Company | Source | ATS | Slug | Open jobs | AI/ML titles |",
        "|---|---|---|---|---:|---:|",
        *rows,
        "",
    ])


def set_output(ready: bool) -> None:
    print(f"ready={'true' if ready else 'false'}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"ready={'true' if ready else 'false'}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--min", type=int, default=MIN_BATCH, help="write nothing below this many")
    parser.add_argument("--max", type=int, default=MAX_BATCH, help="add at most this many")
    parser.add_argument("--dry-run", action="store_true", help="probe and report, write nothing")
    parser.add_argument("--pr-body", type=Path, help="also write a PR description here")
    args = parser.parse_args()

    today = date.today().isoformat()
    week = date.today().isocalendar().week
    text = COMPANIES.read_text()
    existing = yaml.safe_load(text)["companies"]
    http = HttpClient()

    candidates: list[dict[str, Any]] = []
    try:
        # A few dozen a month: all of them, every week.
        candidates += dedupe(hn_candidates(hn.recent_threads(http, HN_THREADS)), existing)
    except FetchError as e:
        print(f"HN unavailable: {e}", file=sys.stderr)
    try:
        yc = dedupe(yc_candidates(import_yc.load_source(import_yc.SOURCE), existing), existing + candidates)
        print(f"{len(yc)} YC startups not on file yet", flush=True)
        candidates += window(yc, MAX_CANDIDATES, week)
    except OSError as e:
        print(f"yc-oss unavailable: {e}", file=sys.stderr)
    try:
        index = dedupe(ashby_index_candidates(ashby_index_slugs(http)), existing + candidates)
        print(f"{len(index)} Ashby boards from Common Crawl not on file yet", flush=True)
        candidates += window(index, MAX_ASHBY_INDEX, week)
    except (FetchError, ValueError) as e:
        print(f"Common Crawl index unavailable: {e}", file=sys.stderr)
    print(f"{len(candidates)} new candidates to probe", flush=True)

    found = []
    for i, c in enumerate(candidates, 1):
        entry = qualify(http, c, today)
        print(f"[{i}/{len(candidates)}] {c['name']} ({c['ats']}/{c['slug']}): "
              f"{'%d jobs, %d in our roles' % (entry['jobs'], entry['role_jobs']) if entry else 'skipped'}", flush=True)
        if entry:
            found.append(entry)

    batch = pick(found, args.max)
    print(f"\n{len(found)} qualify; batch of {len(batch)} (needs {args.min})")
    ready = len(batch) >= args.min
    if ready and not args.dry_run:
        COMPANIES.write_text(append_section(text, batch, today))
        if args.pr_body:
            args.pr_body.write_text(pr_body(batch))
    set_output(ready and not args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
