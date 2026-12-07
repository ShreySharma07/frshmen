"""Recognising a company's hiring system from its website (moved from scripts/detect_careers.py).

Shared by scripts/detect_careers.py (which records what it finds in config/companies.yaml) and
sources/hn_careers.py (which reads the careers pages linked from Hacker News posts every day).
Reads the homepage, then the most careers-looking pages, and recognises the system behind them
from links, embeds and redirects.

Good citizen: robots.txt is checked for every host, requests are paced per host by HttpClient,
and at most a handful of pages are read per company.
"""

from __future__ import annotations

import re
import urllib.robotparser
from collections import Counter
from dataclasses import dataclass, field
from html import unescape
from typing import Callable
from urllib.parse import urljoin, urlparse

from sources import careersite
from sources.http import USER_AGENT, FetchError, HttpClient


def registrable(host: str) -> str:
    """'careers.acme.co.in' -> 'acme.co.in': enough to tell our site from someone else's."""
    parts = host.lower().split(":")[0].split(".")
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "ac", "gov"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def first_address(website: str) -> str:
    """The first address in a `website` value: yc-oss sometimes lists two ('acme.io, https://acme.app')."""
    parts = re.split(r"[\s,;]+", website.strip())
    return parts[0] if parts else ""


MAX_PAGES = 6  # homepage + careers candidates per company
# Careers sites in front of these systems usually also publish a sitemap of job pages with
# schema.org data (checked 2026-10-19 on Arm and Moody's), which sources/careersite.py reads.
SITEMAP_FIRST = {"successfactors", "phenom", "icims"}

# --- Recognising systems -----------------------------------------------------------------------

Slug = Callable[[re.Match[str]], str]

# Systems we can read (an adapter in sources/), most specific first. Each pattern finds the
# board identifier in a link, iframe, script or redirect target.
SUPPORTED: list[tuple[str, re.Pattern[str], Slug]] = [
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)"), lambda m: m[1]),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)"),
     lambda m: m[1]),
    ("lever", re.compile(r"jobs\.lever\.co/([A-Za-z0-9_.-]+)"), lambda m: m[1]),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)"), lambda m: m[1]),
    ("workable", re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)"), lambda m: m[1]),
    ("smartrecruiters", re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)"), lambda m: m[1]),
    ("workday", re.compile(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)"),
     lambda m: f"{m[1]}/{m[2]}/{m[3]}"),
    ("oracle", re.compile(r"([a-z0-9-]+\.fa\.[a-z0-9-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[a-z]{2}(?:-[A-Z]{2})?/sites/([A-Za-z0-9_-]+)"),
     lambda m: f"{m[1]}/{m[2]}"),
    ("darwinbox", re.compile(r"\b([a-z0-9-]+)\.darwinbox\.in\b"), lambda m: m[1]),
    ("keka", re.compile(r"\b([a-z0-9-]+)\.keka\.com/careers"), lambda m: m[1]),
    ("zoho_recruit", re.compile(r"\b([a-z0-9-]+\.zohorecruit\.(?:in|com))\b"), lambda m: m[1]),
    ("gem", re.compile(r"\bjobs\.gem\.com/([a-z0-9-]+)"), lambda m: m[1]),
    # An optional locale first: ats.rippling.com/en-GB/saturn/jobs (it was read as slug "en-").
    ("rippling", re.compile(r"\bats\.rippling\.com/(?:[a-z]{2}(?:-[A-Za-z]{2})?/)?([a-z0-9][a-z0-9-]*)(?=/|\b)"), lambda m: m[1]),
    ("jazzhr", re.compile(r"\b([a-z0-9-]+)\.applytojob\.com"), lambda m: m[1]),
    ("teamtailor", re.compile(r"\b((?!app\.|www\.)[a-z0-9-]+\.teamtailor\.com)\b"), lambda m: m[1]),
    ("yc_jobs", re.compile(r"\bycombinator\.com/companies/([a-z0-9-]+)/jobs"), lambda m: m[1]),
]

# Teamtailor career sites load their scripts and images from Teamtailor's CDN, whatever their domain.
# (careers.cerrion.com, seen 2026-11-12: "assets-aws.teamtailor-cdn.com/assets/...").
TEAMTAILOR_ASSETS = re.compile(r"\b[a-z0-9-]+\.teamtailor-cdn\.com/")

# Systems we recognise but can't read yet: counted for phase D (new adapters).
UNSUPPORTED: list[tuple[str, re.Pattern[str]]] = [
    ("successfactors", re.compile(r"successfactors\.(?:com|eu)|jobs\.sap\.com|rmkcdn\.successfactors")),
    ("phenom", re.compile(r"phenompeople\.com|phenom\.com/(?:cdn|widgets)")),
    ("icims", re.compile(r"\b[a-z0-9-]+\.icims\.com")),
    ("taleo", re.compile(r"\btaleo\.net")),
    ("eightfold", re.compile(r"\beightfold\.ai")),
    ("jobvite", re.compile(r"jobs\.jobvite\.com")),
    ("bamboohr", re.compile(r"\b[a-z0-9-]+\.bamboohr\.com/(?:careers|jobs)")),
    ("freshteam", re.compile(r"\b[a-z0-9-]+\.freshteam\.com")),
    ("recruitee", re.compile(r"\b[a-z0-9-]+\.recruitee\.com")),
    ("personio", re.compile(r"jobs\.personio\.(?:de|com)")),
    # Seen on the 2026-10-18 spot check of companies where nothing was recognised.
    ("dover", re.compile(r"\bapp\.dover\.(?:com|io)/(?:apply|jobs)/")),
    ("wellfound", re.compile(r"\bwellfound\.com/company/[a-z0-9-]+/jobs")),
    ("breezy", re.compile(r"\b[a-z0-9-]+\.breezy\.hr")),
    # Recorded so the report says why, never fetched: CLAUDE.md rules out scraping LinkedIn.
    ("linkedin_only", re.compile(r"\blinkedin\.com/company/[a-z0-9-]+/jobs")),
]

# Never fetched, whatever links to them (CLAUDE.md): a link there is only recorded.
NEVER_FETCH = re.compile(r"(?:^|\.)(?:linkedin\.com|indeed\.[a-z.]+|glassdoor\.[a-z.]+)$")

# Path segments that a board pattern can catch but that are never a company's board.
NOT_SLUGS = {"embed", "js", "v1", "api", "jobs", "job", "careers", "static", "assets", "en", "en-us", "search", "wday"}
# Google lists a job only if its page carries this, so most careers sites publish it.
JOB_POSTING = re.compile(r'"@type"\s*:\s*\[?\s*"JobPosting"')

CAREER_WORDS = re.compile(r"\b(careers?|jobs|join(?:\s+(?:us|our team|the team))?|we'?re hiring|hiring|"
                          r"work with us|open (?:roles|positions))\b", re.I)
CAREER_PATHS = ["/careers", "/jobs", "/careers/", "/company/careers", "/about/careers", "/join-us", "/join"]
ANCHOR = re.compile(r"<a\b[^>]*?href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", re.I | re.S)


@dataclass
class Found:
    system: str
    slug: str | None  # None for systems we can't read yet
    supported: bool
    url: str  # the page where it was seen


@dataclass
class Detection:
    website: str
    careers_url: str | None = None
    found: list[Found] = field(default_factory=list)
    pages: int = 0
    blocked: list[str] = field(default_factory=list)  # pages robots.txt told us not to read
    moved_to: str | None = None  # where the homepage redirected: the company's current domain

    def own_domains(self) -> set[str]:
        hosts = [urlparse(self.website).netloc or self.website] + ([self.moved_to] if self.moved_to else [])
        return {registrable(h) for h in hosts}

    @property
    def best(self) -> Found | None:
        """The board this company most likely posts on: supported first, then the most-seen slug."""
        supported = [f for f in self.found if f.supported]
        if supported:
            counts = Counter((f.system, f.slug) for f in supported)
            (system, slug), _ = counts.most_common(1)[0]
            return next(f for f in supported if (f.system, f.slug) == (system, slug))
        # A real hiring system beats a LinkedIn link, which we can only note.
        ranked = sorted(self.found, key=lambda f: f.system == "linkedin_only")
        return ranked[0] if ranked else None


def fingerprint(html: str, url: str) -> list[Found]:
    """Every hiring system named in a page's HTML or its own address, in the order found."""
    text = unescape(html) + "\n" + url
    out: list[Found] = []
    for system, pattern, slug_of in SUPPORTED:
        for m in pattern.finditer(text):
            slug = slug_of(m)
            if any(part.lower() in NOT_SLUGS for part in slug.split("/")):
                continue
            if system == "workday" and "internal" in slug.lower():
                continue  # employees' own site (Novartis "Internal_Careers_for_Acquired_Entities")
            out.append(Found(system, slug, True, url))
    if TEAMTAILOR_ASSETS.search(html) and not any(f.system == "teamtailor" for f in out):
        # A Teamtailor site on the company's own domain (careers.cerrion.com): its feed is on that host.
        out.append(Found("teamtailor", urlparse(url).netloc, True, url))
    if JOB_POSTING.search(html) and registrable(urlparse(url).netloc) != "ycombinator.com":
        # (YC's job pages carry this too; sources/yc_jobs.py reads those per company, never the whole site.)
        # A careers site publishing schema.org jobs: sources/careersite.py reads it by host.
        out.append(Found("careersite", urlparse(url).netloc, True, url))
    for system, pattern in UNSUPPORTED:
        m = pattern.search(text)
        if m:
            # iCIMS: keep the portal host that was linked (careers-apac-atlassian.icims.com); its job
            # sitemap is there, not on the company page that linked it.
            host = m.group(0) if system == "icims" else None
            out.append(Found(system, host, False, url))
    return out


def career_links(html: str, base_url: str) -> list[str]:
    """Links that look like the careers page: by their text or address, same site or a hiring system."""
    site = registrable(urlparse(base_url).netloc)
    links: list[str] = []
    for href, label in ANCHOR.findall(html):
        label = re.sub(r"<[^>]+>", " ", label)
        if not (CAREER_WORDS.search(label) or CAREER_WORDS.search(href)):
            continue
        absolute = urljoin(base_url, unescape(href.strip()))
        host = urlparse(absolute).netloc
        if not host or urlparse(absolute).scheme not in ("http", "https") or NEVER_FETCH.search(host.lower()):
            continue
        if registrable(host) == site or any(p.search(absolute) for _, p, _ in SUPPORTED) \
                or any(p.search(absolute) for _, p in UNSUPPORTED):
            links.append(absolute)
    return list(dict.fromkeys(links))


# --- Reading the web politely ------------------------------------------------------------------

class Robots:
    """robots.txt per host. A missing file allows everything; an unreadable one is treated as missing."""

    def __init__(self, http: HttpClient):
        self.http = http
        self.parsers: dict[str, urllib.robotparser.RobotFileParser] = {}

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        key = f"{p.scheme}://{p.netloc}"
        if key not in self.parsers:
            parser = urllib.robotparser.RobotFileParser()
            try:
                text = self.http.get_text(f"{key}/robots.txt", accept="text/plain,*/*;q=0.5")
            except FetchError:
                text = None
            parser.parse((text or "").splitlines())
            self.parsers[key] = parser
        return self.parsers[key].can_fetch(USER_AGENT, url)


def detect(http: HttpClient, website: str, robots: Robots | None = None) -> Detection:
    """Read the homepage, then the most careers-looking pages, until a readable board turns up."""
    robots = robots or Robots(http)
    website = first_address(website)
    home = website if website.startswith("http") else f"https://{website}"
    result = Detection(website=home)
    queue = [home] + [urljoin(home, p) for p in CAREER_PATHS]
    seen: set[str] = set()
    dead: set[str] = set()  # hosts that never answered: don't wait on them again for each path
    while queue and result.pages < MAX_PAGES:
        url = queue.pop(0)
        if url in seen or urlparse(url).netloc in dead:
            continue
        seen.add(url)
        if NEVER_FETCH.search(urlparse(url).netloc.lower()):
            continue
        if not robots.allowed(url):
            result.blocked.append(url)
            continue
        try:
            page = http.get_page(url)
        except FetchError:
            dead.add(urlparse(url).netloc)
            continue
        result.pages += 1
        if page is None:
            continue
        final_url, html = page
        if url == home and registrable(urlparse(final_url).netloc) != registrable(urlparse(home).netloc):
            result.moved_to = urlparse(final_url).netloc  # e.g. corgi.com -> corgi.insure
        found = fingerprint(html, final_url)
        if found and url != home:
            result.careers_url = result.careers_url or final_url
        result.found += found
        if any(f.supported for f in found):
            result.careers_url = result.careers_url or final_url
            break
        # Links from this page that look like careers pages jump the queue.
        queue = [u for u in career_links(html, final_url) if u not in seen] + queue
    best = result.best
    if best is not None and best.system in SITEMAP_FIRST:
        # The page's own host first (Arm's careers site has the sitemap), then the hiring system's
        # host when one was linked (an iCIMS portal publishes its own job sitemap).
        for host in dict.fromkeys(h for h in (urlparse(best.url).netloc, best.slug) if h):
            sitemap = careersite.sitemap_url(host)
            try:
                readable = robots.allowed(sitemap) and bool(careersite.list_titles(http, host))
            except FetchError:
                readable = False
            if readable:
                result.found.append(Found("careersite", host, True, best.url))
                break
    return result
