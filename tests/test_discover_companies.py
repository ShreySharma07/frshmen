import pytest
import yaml

import discover_companies as dc
from verify_companies import Board


def post(pid, text):
    return {"id": pid, "text": text, "created_at": "2026-10-01T16:00:00.000Z"}


def test_board_links_reads_escaped_hn_html():
    text = ('Acme AI | ML Engineer | Remote<p>Apply: <a href="https:&#x2F;&#x2F;jobs.ashbyhq.com&#x2F;acme-ai">'
            'https:&#x2F;&#x2F;jobs.ashbyhq.com&#x2F;acme-ai</a> or jobs.lever.co/acme')
    assert dc.board_links(text) == [("ashby", "acme-ai"), ("lever", "acme")]


def test_board_links_formats_workday_and_skips_ui_paths():
    text = ("https://foo.wd5.myworkdayjobs.com/en-US/External_Careers/job/x "
            "https://boards.greenhouse.io/embed/job_board?for=bar https://apply.workable.com/j/ABC123 "
            "https://jobs.eu.lever.co/eurco")
    assert dc.board_links(text) == [("workday", "foo/wd5/External_Careers"), ("greenhouse", "bar")]


def test_hn_candidates_take_the_header_name_and_first_board():
    thread = {"children": [
        post(1, "Acme AI (https://acme.ai) | ML Engineer | Bangalore<p>https://jobs.lever.co/acme"),
        post(2, "No board here | Engineer | Remote<p>email me"),
        post(3, "a reply with jobs.lever.co/x but no header"),
    ]}
    assert dc.hn_candidates([thread]) == [
        {"name": "Acme AI", "category": "hn", "hq": "global", "ats": "lever", "slug": "acme"}]


def test_dedupe_drops_known_names_boards_and_repeats():
    existing = [{"name": "Acme AI", "ats": "lever", "slug": "acme"}, {"name": "Other", "ats": "ashby", "slug": "Taken"}]
    cands = [
        {"name": "ACME ai", "ats": "ashby", "slug": "x"},
        {"name": "Renamed", "ats": "ashby", "slug": "taken"},
        {"name": "New Co", "ats": "lever", "slug": "newco"},
        {"name": "New Co", "ats": "greenhouse", "slug": "newco"},
    ]
    assert [c["name"] for c in dc.dedupe(cands, existing)] == ["New Co"]


def test_qualify_keeps_boards_with_an_open_role_title(monkeypatch):
    # Decision 2026-12-15 (Shrey): a board needs one SDE, AI/ML, backend or mobile title; the whole
    # board is still fetched. (2026-12-07 to 12-15 any open job counted.)
    boards = {"good": Board("lever", "good", ["Sales Lead", "ML Engineer"]),
              "sde": Board("lever", "sde", ["SDE 1", "Account Executive"]),
              "sales": Board("lever", "sales", ["Account Executive"]),
              "empty": Board("lever", "empty", []),
              "none": None}
    monkeypatch.setattr(dc, "find_board", lambda get, c, http: boards[c["slug"]])
    http = type("Http", (), {"get_json": None})()

    def cand(slug):
        return {"name": slug, "category": "hn", "hq": "global", "ats": "ashby", "slug": slug}

    good = dc.qualify(http, cand("good"), "2026-10-07")
    assert good == {"name": "good", "category": "hn", "hq": "global", "ats": "lever", "slug": "good",
                    "verified": True, "jobs": 2, "ai_jobs": 1, "role_jobs": 1, "checked": "2026-10-07"}
    assert dc.qualify(http, cand("sde"), "2026-10-07")["role_jobs"] == 1
    assert dc.qualify(http, cand("sales"), "2026-10-07") is None
    assert dc.qualify(http, cand("empty"), "2026-10-07") is None
    assert dc.qualify(http, cand("none"), "2026-10-07") is None


def test_ashby_index_candidates_probe_only_ashby(monkeypatch):
    seen = []
    monkeypatch.setattr(dc, "find_board", lambda *a: pytest.fail("index slugs are exact"))
    monkeypatch.setattr(dc, "probe_ashby", lambda get, slug: seen.append(slug) or Board("ashby", slug, ["Android Developer"]))
    http = type("Http", (), {"get_json": None})()
    c = dc.ashby_index_candidates(["flagright.com"])[0]
    assert c == {"name": "Flagright", "category": "ashby_index", "hq": "global", "ats": "ashby", "slug": "flagright.com"}
    assert dc.qualify(http, c, "2026-12-15")["role_jobs"] == 1 and seen == ["flagright.com"]


def test_ashby_slug_from_crawled_urls():
    assert dc.ashby_slug("https://jobs.ashbyhq.com/Acme%20AI/1b2c-3d?utm=x") == "Acme AI"
    assert dc.ashby_slug("http://jobs.ashbyhq.com/acme") == "acme"
    assert dc.ashby_slug("https://jobs.ashbyhq.com/") is None
    assert dc.ashby_slug("https://jobs.ashbyhq.com/api/x") is None
    assert dc.ashby_slug("https://notjobs.ashbyhq.com/acme") is None
    assert dc.ashby_slug("https://jobs.ashbyhq.com/<script>") is None


class FakeCdx:
    def __init__(self):
        self.calls = []

    def get_json(self, url):
        self.calls.append(url)
        if url == dc.CC_COLLECTIONS:
            return [{"id": "CC-MAIN-2026-49", "cdx-api": "https://index.commoncrawl.org/CC-MAIN-2026-49-index"}]
        assert url.endswith("showNumPages=true")
        return {"pages": 2, "pageSize": 5, "blocks": 9}

    def get_text(self, url, accept=""):
        self.calls.append(url)
        if url.endswith("page=0"):
            return '{"url": "https://jobs.ashbyhq.com/Beta/1"}\n{"url": "https://jobs.ashbyhq.com/beta/2"}\nnot json\n'
        return '{"url": "https://jobs.ashbyhq.com/alpha"}\n'


def test_ashby_index_slugs_reads_every_page_once_per_slug():
    http = FakeCdx()
    assert dc.ashby_index_slugs(http) == ["alpha", "Beta"]
    assert "url=jobs.ashbyhq.com/*&output=json&fl=url&page=1" in http.calls[-1]


class FlakyCdx(FakeCdx):
    """Newest crawl times out; the next answers but its second page fails."""

    def get_json(self, url):
        if url == dc.CC_COLLECTIONS:
            return [{"id": n, "cdx-api": f"https://index.commoncrawl.org/{n}-index"} for n in ("new", "mid", "old")]
        self.calls.append(url)
        if "/new-index" in url:
            raise dc.FetchError("index.commoncrawl.org: HTTP 504")
        return {"pages": 3}

    def get_text(self, url, accept=""):
        self.calls.append(url)
        if url.endswith("page=1"):
            raise dc.FetchError("index.commoncrawl.org: HTTP 504")
        crawl = url.split("/")[3].split("-index")[0]
        return '{"url": "https://jobs.ashbyhq.com/board-%s"}\n' % crawl


def test_ashby_index_slugs_skips_an_overloaded_crawl_and_keeps_partial_pages():
    http = FlakyCdx()
    # "mid" stops at its failed page 1, "old" too: each keeps its page 0.
    assert dc.ashby_index_slugs(http) == ["board-mid", "board-old"]
    assert not any("/new-index" in c and "page=" in c for c in http.calls)


def test_window_covers_a_long_list_over_successive_weeks():
    items = list(range(10))
    assert dc.window(items, 20, 3) == items
    weeks = [dc.window(items, 4, w) for w in range(1, 4)]
    assert weeks[0] == [4, 5, 6, 7] and weeks[1] == [8, 9, 0, 1]
    assert {i for w in weeks for i in w} == set(items)


def test_one_qualifying_company_is_enough_for_a_batch():
    assert dc.MIN_BATCH == 1


def test_pick_and_append_section_round_trip():
    found = [{"name": n, "category": "yc", "hq": "us", "ats": "ashby", "slug": n.lower(), "verified": True,
              "jobs": j, "ai_jobs": a, "role_jobs": r, "checked": "2026-10-07"}
             for n, j, a, r in [("B", 5, 1, 2), ("A", 9, 3, 2), ("C", 2, 1, 1), ("D", 1, 0, 3)]]
    batch = dc.pick(found, 3)
    assert [c["name"] for c in batch] == ["D", "A", "B"] and "role_jobs" not in batch[0]
    text = "companies:\n  - {name: Old, category: lab, hq: us, ats: lever, slug: old}\n"
    out = yaml.safe_load(dc.append_section(text, batch, "2026-10-07"))["companies"]
    assert [c["name"] for c in out] == ["Old", "D", "A", "B"]
    assert out[2]["verified"] is True and out[2]["jobs"] == 9
    assert "| A | yc | ashby | `a` | 9 | 3 |" in dc.pr_body(batch)


def test_yc_candidates_leave_verification_to_the_probe():
    data = [{"name": "Neo", "slug": "neo", "tags": ["AI"], "batch": "Fall 2026", "team_size": 12,
             "regions": ["India"], "status": "Active", "isHiring": True}]
    assert dc.yc_candidates(data, []) == [{"name": "Neo", "category": "yc", "hq": "in", "ats": "ashby", "slug": "neo"}]


def test_yc_candidates_take_any_sector_and_size_from_2021():
    # 2026-12-15 (Shrey): every startup; the role screen in qualify() decides.
    data = [{"name": "Tiny Fintech", "slug": "tiny", "tags": ["Fintech"], "batch": "Winter 2024", "team_size": 2,
             "regions": ["United States of America"], "status": "Active"},
            {"name": "Old Co", "slug": "old", "tags": ["AI"], "batch": "Summer 2015", "team_size": 50, "status": "Active"},
            {"name": "Gone", "slug": "gone", "tags": ["AI"], "batch": "Winter 2024", "status": "Inactive"}]
    assert [c["name"] for c in dc.yc_candidates(data, [])] == ["Tiny Fintech"]


def test_hn_header_name_falls_back_to_the_board_slug():
    thread = {"children": [post(1, "NYC | Founding Engineer | Onsite<p>https://jobs.ashbyhq.com/norm-ai")]}
    assert dc.hn_candidates([thread])[0]["name"] == "Norm Ai"
