"""Careers-system detector: recognising boards in real-world page patterns, finding careers links,
obeying robots.txt, and updating a company entry. Offline: a fake client serves the pages."""

from urllib.parse import urlparse

import detect_careers as d

FIREWORKS = """<html><body><h1>Careers</h1>
<a href="https://jobs.ashbyhq.com/fireworks/aa3039fe-bd24-4b0f-8b7f-f146e0d14fb4">Research Engineer</a>
<a href="https://jobs.ashbyhq.com/fireworks/2d0a20e1-8b0a-40b0-9b5e-514bca715fba">Software Engineer</a>
</body></html>"""


def test_board_links_name_the_system_and_slug():
    found = d.fingerprint(FIREWORKS, "https://fireworks.ai/careers")
    assert {(f.system, f.slug) for f in found} == {("ashby", "fireworks")}


def test_embeds_and_redirects_are_recognised():
    cases = {
        '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>': ("greenhouse", "acme"),
        '<iframe src="https://job-boards.greenhouse.io/embed/job_board?for=acme&amp;b=x"></iframe>': ("greenhouse", "acme"),
        '<a href="https://jobs.lever.co/acme/1234-abcd">Apply</a>': ("lever", "acme"),
        '<a href="https://acme.wd5.myworkdayjobs.com/en-US/Acme_Careers/job/Pune/ML_R1">x</a>': ("workday", "acme/wd5/Acme_Careers"),
        '<a href="https://ejgk.fa.em2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1">x</a>': ("oracle", "ejgk.fa.em2.oraclecloud.com/CX_1"),
        '<a href="https://zepto.darwinbox.in/ms/candidate/careers">Jobs</a>': ("darwinbox", "zepto"),
        '<a href="https://acme.keka.com/careers/">Jobs</a>': ("keka", "acme"),
        '<a href="https://wadhwaniai.zohorecruit.in/jobs/Careers">Jobs</a>': ("zoho_recruit", "wadhwaniai.zohorecruit.in"),
    }
    for html, want in cases.items():
        assert (d.fingerprint(html, "https://acme.com/careers")[0].system,
                d.fingerprint(html, "https://acme.com/careers")[0].slug) == want, html
    # A /careers page that redirected straight to the hiring system: the final URL is enough.
    assert d.fingerprint("<html></html>", "https://acme.wd3.myworkdayjobs.com/External")[0].slug == "acme/wd3/External"


def test_infrastructure_paths_are_never_taken_for_a_board():
    html = ('<script src="https://boards.greenhouse.io/embed/job_app?token=1"></script>'
            '<link href="https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/x/jobs">')
    assert d.fingerprint(html, "https://acme.com/careers") == []


def test_schema_org_jobs_make_any_site_readable():
    html = '<script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting","title":"ML Engineer"}</script>'
    found = d.fingerprint(html, "https://careers.acme.com/job/1")
    assert [(f.system, f.slug, f.supported) for f in found] == [("careersite", "careers.acme.com", True)]


def test_systems_without_an_adapter_are_recorded_for_later():
    found = d.fingerprint('<a href="https://careers-acme.icims.com/jobs/search">Jobs</a>', "https://acme.com/careers")
    assert [(f.system, f.supported) for f in found] == [("icims", False)]


def test_careers_links_by_text_or_address_same_site_or_hiring_system():
    html = """
      <a href="/about">About</a>
      <a href="/company/careers">Work with us</a>
      <a href="https://careers.acme.com/">Join the team</a>
      <a href="https://jobs.myntra.com/home">Jobs</a>
      <a href="https://www.cloudflare.com/careers/">Careers</a>
      <a href="https://boards.greenhouse.io/acme">Open roles</a>
      <a href="mailto:jobs@acme.com">jobs@acme.com</a>"""
    links = d.career_links(html, "https://www.acme.com/")
    assert links == ["https://www.acme.com/company/careers", "https://careers.acme.com/", "https://boards.greenhouse.io/acme"]


def test_registrable_domain():
    assert d.registrable("careers.acme.co.in") == "acme.co.in"
    assert d.registrable("www.acme.com") == "acme.com"


class FakeHttp:
    """Serves pages by URL; robots.txt and redirects as configured. Records what was fetched."""

    def __init__(self, pages, robots=None, redirects=None, dead=()):
        self.pages, self.robots, self.redirects, self.fetched = pages, robots or {}, redirects or {}, []
        self.dead = set(dead)

    def get_text(self, url, accept=None, fresh_days=None):
        if url in self.robots:
            return self.robots[url]
        return self.pages.get(url) if url.endswith(".xml") else None

    def get_page(self, url):
        self.fetched.append(url)
        if urlparse(url).netloc in self.dead:
            raise d.FetchError(url)
        final = self.redirects.get(url, url)
        return (final, self.pages[final]) if final in self.pages else None


def test_detect_follows_the_careers_link_and_stops_at_a_readable_board():
    http = FakeHttp({
        "https://acme.com": '<a href="/join">We are hiring</a>',
        "https://acme.com/join": FIREWORKS,
    })
    result = d.detect(http, "acme.com")
    assert (result.best.system, result.best.slug) == ("ashby", "fireworks")
    assert result.careers_url == "https://acme.com/join"
    assert http.fetched == ["https://acme.com", "https://acme.com/join"]  # stopped once found


def test_detect_obeys_robots_txt():
    http = FakeHttp({"https://acme.com": "<html></html>", "https://acme.com/careers": FIREWORKS},
                    robots={"https://acme.com/robots.txt": "User-agent: *\nDisallow: /careers\n"})
    result = d.detect(http, "acme.com")
    assert result.best is None and "https://acme.com/careers" in result.blocked
    assert "https://acme.com/careers" not in http.fetched


def test_a_site_that_never_answers_is_tried_once_not_once_per_path():
    http = FakeHttp({}, dead={"acme.com"})
    result = d.detect(http, "acme.com")
    assert result.best is None and http.fetched == ["https://acme.com"]


def test_detect_reads_a_redirect_to_the_hiring_system():
    http = FakeHttp({"https://acme.com": "<html></html>", "https://acme.wd3.myworkdayjobs.com/External": "<html></html>"},
                    redirects={"https://acme.com/careers": "https://acme.wd3.myworkdayjobs.com/External"})
    assert d.detect(http, "https://acme.com").best.slug == "acme/wd3/External"


def test_apply_resets_verification_only_when_the_board_changes():
    company = {"name": "Fireworks AI", "category": "infra", "hq": "us", "ats": "greenhouse", "slug": "fireworksai",
               "verified": False, "checked": "2026-10-06"}
    det = d.Detection("https://fireworks.ai", "https://fireworks.ai/careers",
                      d.fingerprint(FIREWORKS, "https://fireworks.ai/careers"), pages=2)
    updated = d.apply(company, det)
    assert (updated["ats"], updated["slug"], updated["website"]) == ("ashby", "fireworks", "fireworks.ai")
    assert "verified" not in updated and "checked" not in updated  # re-probed by verify_companies
    assert updated["careers"].startswith("ashby: ")


def test_apply_records_unknown_and_missing_careers_systems():
    company = {"name": "Acme", "category": "mnc", "hq": "us", "ats": "greenhouse", "slug": "acme", "verified": False}
    icims = d.Detection("https://acme.com", found=[d.Found("icims", None, False, "https://acme.com/careers")])
    assert d.apply(company, icims)["careers"] == "icims (no adapter yet): https://acme.com/careers"
    assert d.apply(company, icims)["ats"] == "greenhouse"  # unchanged until an adapter exists
    assert d.apply(company, d.Detection("https://acme.com", pages=6))["careers"] == "not found (6 pages read)"


def test_a_board_another_company_owns_is_not_taken():
    """Acquired companies link to the buyer's board; taking it would list the buyer's jobs twice."""
    moveworks = {"name": "Moveworks", "category": "applied", "hq": "us", "ats": "workable", "slug": "moveworks"}
    det = d.Detection("https://www.moveworks.com", found=[
        d.Found("smartrecruiters", "ServiceNow", True, "https://www.moveworks.com/us/en/company/careers")])
    updated = d.apply(moveworks, det, owners={("smartrecruiters", "ServiceNow"): "ServiceNow"})
    assert (updated["ats"], updated["slug"]) == ("workable", "moveworks")
    assert updated["careers"].startswith("same board as ServiceNow")


def test_a_board_seen_on_another_companys_site_is_not_taken():
    tabnine = {"name": "Tabnine", "category": "devtools", "hq": "us", "ats": "greenhouse", "slug": "tabnine"}
    det = d.Detection("https://tabnine.com", found=[
        d.Found("workday", "tricentis/wd1/Tricentis_Careers", True, "https://www.tricentis.com/company/careers")])
    updated = d.apply(tabnine, det)
    assert (updated["ats"], updated["slug"]) == ("greenhouse", "tabnine")
    assert updated["careers"].startswith("on another company's site")
    # A board hosted on the hiring system's own domain is still the company's.
    hosted = d.Detection("https://acme.com", found=[d.Found("ashby", "acme", True, "https://jobs.ashbyhq.com/acme")])
    assert d.apply(dict(tabnine, name="Acme"), hosted)["ats"] == "ashby"


def test_report_covers_every_company_read_so_far():
    companies = [
        {"name": "A", "website": "a.com", "careers": "ashby: https://a.com/careers", "verified": True},
        {"name": "B", "website": "b.com", "careers": "not found (6 pages read)"},
        {"name": "C"},  # never read
    ]
    text = d.report(companies, ["D"])
    assert "2 companies read; 1 now have a readable board" in text
    assert "| A | a.com | ashby: https://a.com/careers | yes |" in text and "| C |" not in text
    assert "No website on file: D." in text


def test_newly_seen_systems_are_recorded():
    # Gem, Rippling and YC job pages moved to SUPPORTED on 2026-11-12; Dover is still only noted.
    cases = {
        '<a href="https://jobs.gem.com/promptql/am9icG9zdDqu29Ys">Apply</a>': ("gem", "promptql", True),
        '<a href="https://ats.rippling.com/acme/jobs">Jobs</a>': ("rippling", "acme", True),
        # A locale before the board (Saturn, 2026-11-30, was saved as slug "en-").
        '<a href="https://ats.rippling.com/en-GB/saturn/jobs">Jobs</a>': ("rippling", "saturn", True),
        '<a href="https://ats.rippling.com/en/acme/jobs">Jobs</a>': ("rippling", "acme", True),
        '<a href="https://app.dover.com/apply/acme/1234">Apply</a>': ("dover", None, False),
        '<a href="https://www.ycombinator.com/companies/acme/jobs">Jobs</a>': ("yc_jobs", "acme", True),
    }
    for html, want in cases.items():
        assert [(f.system, f.slug, f.supported) for f in d.fingerprint(html, "https://acme.com/careers")] == [want]


def test_linkedin_is_noted_but_never_fetched():
    page = '<a href="https://www.linkedin.com/company/acme/jobs/">See our jobs</a>'
    assert d.career_links(page, "https://acme.com/careers") == []
    http = FakeHttp({"https://acme.com": page})
    result = d.detect(http, "acme.com")
    assert not any("linkedin" in u for u in http.fetched)
    assert result.best.system == "linkedin_only"
    both = d.Detection("https://acme.com", found=[d.Found("linkedin_only", None, False, "https://acme.com"),
                                                  d.Found("icims", None, False, "https://acme.com/careers")])
    assert both.best.system == "icims"


def test_job_data_on_someone_elses_site_is_not_a_careers_site():
    """YC company pages carry schema.org jobs; taking ycombinator.com would read every YC job."""
    company = {"name": "Contrario", "category": "yc", "hq": "us", "ats": "ashby", "slug": "contrario"}
    det = d.Detection("https://contrario.ai", found=[
        d.Found("careersite", "www.ycombinator.com", True, "https://www.ycombinator.com/companies/contrario/jobs/x")])
    updated = d.apply(company, det)
    assert (updated["ats"], updated["slug"]) == ("ashby", "contrario")
    assert updated["careers"].startswith("job listing on ycombinator.com")


def test_a_homepage_redirect_names_the_companys_current_domain():
    http = FakeHttp({"https://www.corgi.insure/": "<html></html>",
                     "https://www.corgi.insure/careers": '<a href="https://jobs.ashbyhq.com/corgi">Jobs</a>'},
                    redirects={"https://corgi.com": "https://www.corgi.insure/",
                               "https://corgi.com/careers": "https://www.corgi.insure/careers"})
    det = d.detect(http, "corgi.com")
    assert det.moved_to == "www.corgi.insure"
    hosted_page = d.Detection("https://corgi.com", moved_to="www.corgi.insure", found=[
        d.Found("careersite", "www.corgi.insure", True, "https://www.corgi.insure/careers")])
    assert d.apply({"name": "Corgi", "category": "yc", "hq": "us"}, hosted_page)["ats"] == "careersite"


def test_employee_only_workday_sites_are_skipped():
    html = ('<a href="https://novartis.wd3.myworkdayjobs.com/Internal_Careers_for_Acquired_Entities">x</a>'
            '<a href="https://novartis.wd3.myworkdayjobs.com/Novartis_Careers">y</a>')
    assert [f.slug for f in d.fingerprint(html, "https://novartis.com/careers")] == ["novartis/wd3/Novartis_Careers"]


SITEMAP = """<urlset><url><loc>https://careers.arm.com/job/bengaluru/senior-information-developer/33099/102055909440</loc>
<lastmod>2026-10-16</lastmod></url></urlset>"""


def test_a_sitemap_behind_an_unsupported_system_makes_the_site_readable():
    page = '<a href="https://careers-arm.icims.com/jobs/search">All jobs</a>'
    http = FakeHttp({"https://careers.arm.com": page, "https://careers.arm.com/sitemap.xml": SITEMAP})
    result = d.detect(http, "careers.arm.com")
    assert (result.best.system, result.best.slug) == ("careersite", "careers.arm.com")


def test_without_a_job_sitemap_the_unsupported_system_is_recorded():
    page = '<a href="https://careers-acme.icims.com/jobs/search">All jobs</a>'
    result = d.detect(FakeHttp({"https://acme.com": page}), "acme.com")
    assert (result.best.system, result.best.supported) == ("icims", False)


def test_companies_without_a_readable_board_are_retried():
    assert d.retryable("not found (6 pages read)")
    assert d.retryable("icims (no adapter yet): https://careers.arm.com/")
    assert not d.retryable("ashby: https://jobs.ashbyhq.com/acme")
    assert not d.retryable("same board as ServiceNow (acquired?): https://moveworks.com")


def test_website_field_holding_two_addresses_uses_the_first():
    # yc-oss gave "https://pragmaticleaders.io, https://..."; the leftover 'pragmaticleaders.io, https:'
    # was kept as the website and stopped the whole run with InvalidURL (2026-11-12).
    for website in ("pragmaticleaders.io, https:", "https://pragmaticleaders.io, https://other.example",
                    " pragmaticleaders.io "):
        http = FakeHttp({"https://pragmaticleaders.io": '<a href="/join">We are hiring</a>',
                         "https://pragmaticleaders.io/join": FIREWORKS})
        result = d.detect(http, website)
        assert result.best.slug == "fireworks", website
        assert all(" " not in u and "," not in u for u in http.fetched), http.fetched
        assert d.apply({"name": "Pragmatic Leaders", "category": "yc"}, result)["website"] == "pragmaticleaders.io"


def test_systems_read_since_2026_11_12_give_their_board():
    html = ('<a href="https://jobs.gem.com/groq">Jobs</a><a href="https://ats.rippling.com/saturn/jobs">Jobs</a>'
            '<a href="https://h2oai.applytojob.com/apply/x/AI-Engineer">Jobs</a>'
            '<a href="https://acme.teamtailor.com/jobs">Jobs</a><a href="https://app.teamtailor.com/companies/x">x</a>'
            '<a href="https://www.ycombinator.com/companies/brickanta/jobs">Jobs</a>')
    found = {(f.system, f.slug) for f in d.fingerprint(html, "https://acme.com/careers")}
    assert {("gem", "groq"), ("rippling", "saturn"), ("jazzhr", "h2oai"), ("teamtailor", "acme.teamtailor.com"),
            ("yc_jobs", "brickanta")} <= found
    assert all(f.supported for f in d.fingerprint(html, "https://acme.com/careers"))
    assert ("teamtailor", "app.teamtailor.com") not in found  # Teamtailor's own app, not a career site


def test_teamtailor_site_on_the_companys_own_domain_is_read_on_that_host():
    html = '<link rel="stylesheet" href="https://assets-aws.teamtailor-cdn.com/assets/packs/css/careersite.css">'
    assert [(f.system, f.slug) for f in d.fingerprint(html, "https://careers.cerrion.com/jobs")] == \
        [("teamtailor", "careers.cerrion.com")]


def test_a_yc_job_page_is_the_companys_yc_board_not_a_careers_site_for_all_of_yc():
    html = ('<script type="application/ld+json">{"@type":"JobPosting","title":"ML Engineer"}</script>'
            '<a href="/companies/brickanta/jobs">All jobs</a>')
    found = d.fingerprint(html, "https://www.ycombinator.com/companies/brickanta/jobs/dM8327V-ml-engineer")
    assert {(f.system, f.slug) for f in found} == {("yc_jobs", "brickanta")}


def test_yc_listings_noted_before_the_reader_existed_are_retried():
    assert d.retryable("job listing on ycombinator.com: https://www.ycombinator.com/companies/x/jobs/1-a")
    assert d.retryable("gem (no adapter yet): https://groq.com")
    assert not d.retryable("ashby: https://jobs.ashbyhq.com/acme")


def test_an_icims_portal_publishes_its_own_job_sitemap():
    page = '<a href="https://careers-apac-atlassian.icims.com/jobs/search">All jobs</a>'
    http = FakeHttp({"https://atlassian.com": page,
                     "https://careers-apac-atlassian.icims.com/sitemap.xml": SITEMAP})
    result = d.detect(http, "atlassian.com")
    assert (result.best.system, result.best.slug) == ("careersite", "careers-apac-atlassian.icims.com")
