"""The careers pages linked from HN "Who is hiring?" posts (sources/hn_careers.py; decision
2026-12-07), on pages saved live on 2026-12-07 (OpenRent's careers page and one of its jobs,
Mary & Pip's job page, PlantingSpace's "Join us" page; trimmed)."""

import json
from pathlib import Path

import fetch_jobs as fj
from sources import ADAPTERS, hn_careers as hc
from sources.models import Company, Job

FIX = Path(__file__).parent / "fixtures" / "sources"
PAGES = FIX / "hn_careers"
BOARD = Company("HN careers pages", "hn_careers", "whoishiring")


def page(name):
    return (PAGES / name).read_text()


class FakeHttp:
    """Serves pages and JSON by URL; robots.txt allows all unless given. Records what was asked."""

    def __init__(self, pages=None, json_by_url=None, robots=""):
        self.pages, self.json_by_url, self.robots, self.asked = pages or {}, json_by_url or {}, robots, []

    def get_text(self, url, accept=None, fresh_days=None):
        self.asked.append(url)
        return self.robots if url.endswith("/robots.txt") else self.pages.get(url)

    def get_page(self, url):
        self.asked.append(url)
        html = self.pages.get(url)
        return None if html is None else (url, html)

    def get_json(self, url, fresh_days=None, headers=None):
        self.asked.append(url)
        return self.json_by_url.get(url)


def post(text, pid=1):
    return {"id": pid, "text": text, "created_at": "2026-12-01T00:00:00Z"}


def test_registered_as_a_daily_board_that_replaces_hn_posts():
    assert ADAPTERS["hn_careers"] is hc and hc.BOARD and hc.DAILY and hc.SUPERSEDES == "hn"


def test_post_link_prefers_the_careers_link_and_skips_elsewhere():
    text = ('Acme | ML Engineer | Remote<p><a href="https:&#x2F;&#x2F;github.com&#x2F;acme">code</a> '
            '<a href="https:&#x2F;&#x2F;acme.ai">site</a> <a href="https:&#x2F;&#x2F;acme.ai&#x2F;careers">jobs</a>')
    assert hc.post_link(text) == "https://acme.ai/careers"
    assert hc.post_link('X | Y<p><a href="https://www.linkedin.com/company/x/jobs">li</a>') is None


def test_posts_keep_companies_with_a_link_and_skip_job_seekers():
    thread = {"children": [
        post('OpenRent | Senior Full-Stack Engineer | London | Hybrid<p><a href="https://www.openrent.co.uk/jobs">x</a>'),
        post("NoLink Inc | Engineer | Remote<p>email us"),
        post('Jane Doe | ML Engineer | Remote<p>I am looking for a new role. <a href="https://jane.dev">me</a>'),
    ]}
    assert hc.posts(thread) == [("OpenRent", "London | Hybrid", "https://www.openrent.co.uk/jobs")]


def test_job_links_on_a_real_careers_page():
    links = hc.job_links(page("openrent_jobs.html"), "https://www.openrent.co.uk/jobs")
    assert links == ["https://www.openrent.co.uk/job/lead-product-analyst", "https://www.openrent.co.uk/job/growth-marketing-lead",
                     "https://www.openrent.co.uk/job/senior-product-designer", "https://www.openrent.co.uk/job/senior-full-stack-engineer"]
    # A "Join us" page with no job of its own: nothing, so the company's HN post stays.
    assert hc.job_links(page("plantingspace_joinus.html"), "https://planting.space/joinus/") == []


def test_job_page_with_schema_org_data():
    job = hc.parse_job_page(page("openrent_job.html"), "https://www.openrent.co.uk/job/senior-full-stack-engineer",
                            Company("OpenRent", "hn_careers", "whoishiring"), "London | Hybrid")
    assert job.id == "hn_careers:whoishiring:www.openrent.co.uk/job/senior-full-stack-engineer"
    assert job.title == "Senior Full-Stack Engineer" and job.location_raw == "London, London, UK"
    assert "Senior Full-stack Engineer" in job.description_text


def test_job_page_without_schema_uses_its_heading_and_text():
    job = hc.parse_job_page(page("maryandpip_job.html"), "https://maryandpip.com/careers/full-stack-engineer",
                            Company("Mary & Pip", "hn_careers", "whoishiring"), "London | Remote")
    assert job.title == "Full-Stack Engineer" and job.location_raw == "London | Remote"  # the HN post's place
    assert "pre-seed" in job.description_text


def test_a_page_too_short_to_be_a_posting_is_not_a_job():
    html = "<html><body><h1>Engineer</h1><main><p>Apply by email.</p></main></body></html>"
    assert hc.parse_job_page(html, "https://x.io/careers/engineer", BOARD, "") is None


def test_a_careers_page_with_job_links_becomes_its_jobs():
    http = FakeHttp({
        "https://www.openrent.co.uk/jobs": page("openrent_jobs.html"),
        "https://www.openrent.co.uk/job/senior-full-stack-engineer": page("openrent_job.html"),
        "https://www.openrent.co.uk/job/lead-product-analyst": page("maryandpip_job.html"),  # any posting-shaped page
    })
    jobs = hc.company_jobs(http, hc.Robots(http), BOARD, "OpenRent", "London", "https://www.openrent.co.uk/jobs")
    assert {j.title for j in jobs} == {"Senior Full-Stack Engineer", "Full-Stack Engineer"}
    assert all(j.source == "hn_careers" and j.company == "OpenRent" for j in jobs)


def test_robots_txt_is_respected():
    http = FakeHttp({"https://www.openrent.co.uk/jobs": page("openrent_jobs.html"),
                     "https://www.openrent.co.uk/job/senior-full-stack-engineer": page("openrent_job.html")},
                    robots="User-agent: *\nDisallow: /job/\n")
    assert hc.company_jobs(http, hc.Robots(http), BOARD, "OpenRent", "", "https://www.openrent.co.uk/jobs") == []
    assert not any("/job/" in u for u in http.asked)


def test_a_board_behind_the_link_is_read_through_its_own_api():
    # The careers page embeds an Ashby board: Ashby's official API is read, not the page.
    ashby = json.loads((FIX / "ashby_pinecone.json").read_text())
    http = FakeHttp({"https://acme.ai/careers": '<a href="https://jobs.ashbyhq.com/pinecone">Open roles</a>'},
                    {"https://api.ashbyhq.com/posting-api/job-board/pinecone?includeCompensation=true": ashby,
                     "https://api.ashbyhq.com/posting-api/job-board/pinecone": ashby})
    jobs = hc.company_jobs(http, hc.Robots(http), BOARD, "Acme", "", "https://acme.ai/careers")
    assert jobs and all(j.source == "hn_careers" and j.external_id.startswith("ashby/pinecone/") for j in jobs)
    assert all(j.company == "Acme" for j in jobs)


def test_one_failing_site_does_not_stop_the_others(monkeypatch):
    thread = {"children": [post('Good | Engineer | Remote<p><a href="https://good.io/jobs">j</a>', 1),
                           post('Bad | Engineer | Remote<p><a href="https://bad.io/jobs">j</a>', 2)]}
    monkeypatch.setattr(hc.hn, "latest_thread", lambda http: thread)

    def fake(http, robots, board, name, place, link):
        if name == "Bad":
            raise ValueError("changed shape")
        return [Job("hn_careers", "good.io/job/1", name, board.slug, "Engineer", "https://good.io/job/1", "", "text")]

    monkeypatch.setattr(hc, "company_jobs", fake)
    assert [j.company for j in hc.fetch(FakeHttp(), BOARD)] == ["Good"]


def test_a_company_found_here_replaces_its_hn_post():
    hn_post = Job("hn", "1", "OpenRent", "whoishiring", "Senior Full-Stack Engineer", "https://news.ycombinator.com/item?id=1", "", "t")
    other_post = Job("hn", "2", "Acme", "whoishiring", "Engineer", "https://news.ycombinator.com/item?id=2", "", "t")
    listing = Job("hn_careers", "www.openrent.co.uk/job/x", "OpenRent", "whoishiring", "Senior Full-Stack Engineer",
                  "https://www.openrent.co.uk/job/x", "", "t")
    kept, dropped = fj.drop_superseded([hn_post, other_post, listing])
    assert kept == [other_post, listing] and dropped == 1
