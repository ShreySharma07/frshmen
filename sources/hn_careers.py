"""Careers pages linked from Hacker News "Who is hiring?" posts (decision 2026-12-07).

Most posts (109 of 169 in December 2026) link the company's own site or careers page, not a job
board we read. sources/hn.py shows each post as one job; this reader follows the post's link and
lists the company's real openings. For each post, in order:

1. Recognise a hiring system behind the link (sources/careers_detect.py: redirects such as grnh.se,
   embedded boards, Rippling, Teamtailor...). Then that system's own adapter reads it: its official
   API, not the page.
2. Otherwise read the page's job links on the same site (/job/<slug>, /careers/<role>...), and the
   linked page itself when it is one job. Each job page counts only if it carries schema.org job
   data, or a heading and enough text to be a posting.

Good citizen (CLAUDE.md): robots.txt is checked for every page; HttpClient identifies the bot and
paces each host; job pages are cached for a week, so a known job costs nothing; at most
MAX_JOBS pages a company. Never LinkedIn, Indeed or Glassdoor (careers_detect.NEVER_FETCH).

A board, like the job boards: its jobs give way to companies read directly (scripts/fetch_jobs.py,
drop_covered), and a company found here replaces its own HN post (SUPERSEDES).
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from html import unescape
from typing import Any
from urllib.parse import urljoin, urlparse

from sources import careersite, hn
from sources.careers_detect import NEVER_FETCH, Robots, detect, registrable
from sources.http import FetchError, HttpClient
from sources.models import Company, Job
from sources.text import html_to_text

NAME = "hn_careers"
LABEL = "Hacker News"
BOARD = True  # many companies: shown only for companies not read directly
DAILY = True  # one page visit per company and day is plenty; the thread changes monthly
SUPERSEDES = "hn"  # a company's own listings replace its single HN post
MAX_JOBS = 15  # job pages read per company: a cap on what one site can cost a run
JOB_PAGE_DAYS = 7  # a job page's text is reused this long; only new jobs are fetched
WORKERS = 8  # companies read at once; HttpClient still paces each host
MIN_TEXT = 400  # characters: less than this isn't a posting (a teaser, a form, an error)

_URL = re.compile(r'href="([^"]+)"', re.I)
_ANCHOR = re.compile(r"<a\b[^>]*?href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
# A job's own page: one more segment under a jobs-like folder. "/job/lead-product-analyst",
# "/careers/full-stack-engineer", "/careers/jobs/123".
_JOB_PATH = re.compile(r"/(?:jobs?|careers?|positions?|openings?|roles?|vacanc(?:y|ies)|join-?us|hiring)/(?:[^/]+/)*([^/?#]+)/?$", re.I)
# Last segments that are sections of a careers site, not one job.
_NOT_A_JOB = {"apply", "faq", "faqs", "benefits", "culture", "life", "teams", "team", "locations", "values", "perks",
              "students", "internships", "graduates", "search", "all", "open-positions", "openings", "jobs", "careers",
              "privacy", "process", "hiring-process", "en", "us", "index", "home"}
# Hosts a post can link that are never a company's careers site.
_SKIP_HOSTS = re.compile(r"(?:^|\.)(?:news\.ycombinator\.com|youtube\.com|youtu\.be|github\.com|twitter\.com|x\.com|"
                         r"docs\.google\.com|forms\.gle|pastebin\.com|notion\.site|medium\.com)$", re.I)
_H1 = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.I | re.S)
_MAIN = re.compile(r"<(main|article)\b[^>]*>(.*?)</\1>", re.I | re.S)
_CHROME = re.compile(r"<(nav|header|footer|script|style|noscript|form|svg)\b.*?</\1>", re.I | re.S)


def post_link(text: str) -> str | None:
    """The company's own link in a post: a careers-looking one first, else the first that isn't elsewhere."""
    urls = [unescape(u) for u in _URL.findall(text or "")]
    urls = [u for u in urls if urlparse(u).scheme in ("http", "https")
            and not _SKIP_HOSTS.search(urlparse(u).netloc) and not NEVER_FETCH.search(urlparse(u).netloc.lower())]
    careers = [u for u in urls if re.search(r"career|jobs?\b|join|hiring|positions|openings|grnh\.se", u, re.I)]
    return (careers or urls or [None])[0]


def posts(thread: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(company, place line, link) for each company post with a link of its own."""
    out = []
    for post in thread.get("children") or []:
        text = post.get("text") or ""
        parts = hn.header_parts(text)
        if not parts or hn.is_candidate_post(html_to_text(text)):
            continue
        link = post_link(text)
        if link:
            rest = [p for p in parts[1:] if not hn._URL.fullmatch(p)]
            out.append((hn.company_name(parts)[:80], " | ".join(rest[1:]) if len(rest) > 1 else "", link))
    return out


def job_links(html: str, base_url: str) -> list[str]:
    """Same-site links that look like one job's own page, in page order."""
    site = registrable(urlparse(base_url).netloc)
    links = []
    for href, _label in _ANCHOR.findall(html or ""):
        url = urljoin(base_url, unescape(href.strip())).split("#")[0]
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or registrable(parsed.netloc) != site:
            continue
        m = _JOB_PATH.search(parsed.path)
        if m and m.group(1).lower() not in _NOT_A_JOB and url.rstrip("/") != base_url.rstrip("/"):
            links.append(url.split("?")[0])
    return list(dict.fromkeys(links))


def looks_like_job_page(url: str) -> bool:
    m = _JOB_PATH.search(urlparse(url).path)
    return bool(m) and m.group(1).lower() not in _NOT_A_JOB


def parse_job_page(html: str, url: str, company: Company, place: str) -> Job | None:
    """schema.org job data when the page has it; else its heading and main text."""
    job = careersite.parse_page(html, url, company)
    if job is None:
        heading = _H1.search(html or "")
        title = html_to_text(heading.group(1)).strip() if heading else ""
        main = _MAIN.search(html or "")
        body = html_to_text(_CHROME.sub(" ", main.group(2) if main else html or "")).strip()
        if not title or len(body) < MIN_TEXT:
            return None
        job = Job(source=NAME, external_id="", company=company.name, company_slug=company.slug, title=title[:200],
                  url=url, location_raw="", description_text=body)
    return replace(job, source=NAME, company_slug=company.slug, url=url,
                   external_id=f"{urlparse(url).netloc}{urlparse(url).path}".rstrip("/"),
                   location_raw=job.location_raw or place)


def company_jobs(http: HttpClient, robots: Robots, board: Company, name: str, place: str, link: str) -> list[Job]:
    """One HN company's openings, or [] when nothing readable was found (its HN post then stays)."""
    from sources import ADAPTERS  # here, not at the top: sources/__init__ imports this module

    found = detect(http, link, robots)
    best = found.best
    if best is not None and best.supported and best.slug and best.system in ADAPTERS and best.system != NAME:
        jobs = ADAPTERS[best.system].fetch(http, Company(name, best.system, best.slug))
        return [replace(j, source=NAME, company=name, company_slug=board.slug,
                        external_id=f"{best.system}/{best.slug}/{j.external_id}") for j in jobs]

    # No system we know: the linked page's own job links, else the careers page detect found.
    pages = list(dict.fromkeys(u for u in (link, found.careers_url, urljoin(link, "/careers"), urljoin(link, "/jobs")) if u))
    urls: list[str] = [link] if looks_like_job_page(link) else []
    for page in pages:
        if not robots.allowed(page):
            continue
        html = http.get_text(page)
        urls += job_links(html or "", page)
        if len(urls) > (1 if urls and urls[0] == link else 0):
            break
    company = Company(name, NAME, board.slug)
    jobs = []
    for url in list(dict.fromkeys(urls))[:MAX_JOBS]:
        if not robots.allowed(url):
            continue
        try:
            html = http.get_text(url, fresh_days=JOB_PAGE_DAYS)
        except FetchError:
            continue
        job = parse_job_page(html or "", url, company, place)
        if job:
            jobs.append(job)
    return jobs


def fetch(http: HttpClient, company: Company) -> list[Job]:
    thread = hn.latest_thread(http) or {}
    robots = Robots(http)

    def one(entry: tuple[str, str, str]) -> list[Job]:
        name, place, link = entry
        try:
            return company_jobs(http, robots, company, name, place, link)
        except (FetchError, KeyError, TypeError, ValueError):
            return []  # one site that fails or changed shape doesn't stop the others

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(one, posts(thread)))
    seen: set[str] = set()
    out = []
    for job in (j for jobs in results for j in jobs):
        if job.id not in seen:
            seen.add(job.id)
            out.append(job)
    return out


def list_titles(http: HttpClient, slug: str) -> list[str] | None:
    """For scripts/verify_companies.py: the companies in the latest thread whose own site we'd read
    (visiting every site here would cost the verifier a full run)."""
    thread = hn.latest_thread(http)
    return None if thread is None else [name for name, _, _ in posts(thread)]
