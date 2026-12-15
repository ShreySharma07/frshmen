"""API against Postgres (the schema in db/postgres/), filled by the real Supabase publish path
from fixture postings. Needs PG_TEST_URL (CI starts a Postgres service); skipped without it."""

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

import publish_pg as pub
from extract.classify import classify
from extract.profile import load_profile
from extract.stored_text import compact
from extract.role import match_role
from jobs_api import create_app
from usage import who as usage_who
from sources import ashby, greenhouse, lever
from sources.models import Company
import supabase_stub

FIX = "tests/fixtures/sources/"
PG = os.environ.get("PG_TEST_URL")
pytestmark = pytest.mark.skipif(not PG, reason="set PG_TEST_URL to a throwaway Postgres database")


def records():
    profile = load_profile()
    jobs = (greenhouse.parse(json.load(open(FIX + "greenhouse_humeai.json")), Company("Hume AI", "greenhouse", "humeai"))
            + lever.parse(json.load(open(FIX + "lever_cred.json")), Company("CRED", "lever", "cred"))
            + ashby.parse(json.load(open(FIX + "ashby_pinecone.json")), Company("Pinecone", "ashby", "pinecone")))
    # Fixture postings are months old; age has its own test, so these carry no posting date.
    out = []
    for j in jobs:
        label = classify(j.title, j.description_text)
        # Stored as the pipeline stores it (scripts/fetch_jobs.py): the compact text.
        out.append({**j.to_dict(), **label.to_dict(), **match_role(j.title, j.description_text, profile).to_dict(),
                    "posted_at": None, "description_text": compact(j.description_text, label.evidence)})
    return out


def iso(dt):
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def reset(migrate=True):
    """Empty database with the current schema, like Supabase after the migrations workflow."""
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute(supabase_stub.DROP)
        supabase_stub.install(conn)
        if migrate:
            for f in sorted(Path("db/postgres").glob("*.sql")):
                conn.execute(f.read_text())


def publish(jobs, now):
    with psycopg.connect(PG, autocommit=True) as conn:
        pub.publish(conn, {"jobs": jobs, "boards_ok": [], "errors": {}}, now=now)


def app_client():
    app = create_app()
    app.state.dsn = PG
    return TestClient(app)


@pytest.fixture
def client():
    reset()
    recs = records()
    # A synthetic target fresher, first seen now, plus one seen 3 days ago.
    fresh = dict(recs[0], posted_at=None, id="ashby:acme:new", title="ML Engineer - New Grad", company="Acme", company_slug="acme",
                 source="ashby", level="fresher", role_match=True, role_family="ai_ml", content_hash="x1",
                 countries=["India"], cities=["Bengaluru", "Pune"])
    old = dict(fresh, id="ashby:acme:old", title="ML Engineer, Fresher", content_hash="x2",
               countries=["United States", "Canada"], cities=[])
    publish([old], datetime.now(timezone.utc) - timedelta(days=3))
    publish([*recs, fresh, old], datetime.now(timezone.utc))
    return app_client()


def test_default_lists_every_open_job_newest_first(client):
    body = client.get("/api/jobs?per_page=50").json()
    assert len(body["jobs"]) == 20 and not body["has_more"]  # 18 fixture postings + 2 synthetic, all roles and levels
    assert {j["level"] for j in body["jobs"]} >= {"fresher", "experienced"}
    assert body["jobs"][-1]["title"] == "ML Engineer, Fresher"  # first seen 3 days ago, no posting date
    assert "description_text" not in body["jobs"][0]  # list stays light; detail endpoint has it


def test_pages_and_total_counted_on_request(client):
    assert client.get("/api/jobs").json()["per_page"] == 20
    first = client.get("/api/jobs?per_page=15&with_total=true").json()
    second = client.get("/api/jobs?per_page=15&page=2").json()
    assert (len(first["jobs"]), first["total"], first["pages"]) == (15, 20, 2)
    assert first["has_more"] and len(second["jobs"]) == 5 and "total" not in second
    assert not {j["id"] for j in first["jobs"]} & {j["id"] for j in second["jobs"]}


def test_new_in_24h_uses_first_seen(client):
    titles = {j["title"] for j in client.get("/api/jobs?posted=24h&experience=fresher").json()["jobs"]}
    assert "ML Engineer - New Grad" in titles and "ML Engineer, Fresher" not in titles  # first seen 3 days ago


def test_role_scope(client):
    everything = client.get("/api/jobs?per_page=50").json()["jobs"]
    target = client.get("/api/jobs?role=target&per_page=50").json()["jobs"]
    assert 0 < len(target) < len(everything) and all(j["role_family"] for j in target)


def test_search_and_company_filter(client):
    assert {j["company"] for j in client.get("/api/jobs?q=pinecone").json()["jobs"]} == {"Pinecone"}
    assert {j["company"] for j in client.get("/api/jobs?company=CRED").json()["jobs"]} == {"CRED"}


def test_docs_are_off_and_meta_hides_pipeline_errors(client):
    # Security review L5: no route map in production, and no board error text in /api/meta.
    assert client.get("/api/docs").status_code == 404 and client.get("/api/openapi.json").status_code == 404
    assert set(client.get("/api/meta").json()["last_run"]) == {"finished_at", "companies_ok", "jobs_new"}


def test_api_answers_carry_security_headers(client):
    # Security review L2.
    for path in ("/api/meta", "/api/jobs/no-such-job"):
        h = client.get(path).headers
        assert h["x-content-type-options"] == "nosniff" and h["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in h["content-security-policy"]


def test_source_filter_splits_company_boards_hn_and_job_boards():
    # Shrey, 2026-12-08: a Source filter, so job-board volume can't bury HN and company jobs.
    reset()
    base = dict(records()[0], posted_at=None, level="fresher", role_match=True, countries=["India"], cities=[])
    rows = [dict(base, id="ashby:acme:1", source="ashby", company="Acme", content_hash="s1"),
            dict(base, id="hn:whoishiring:1", source="hn", company="Beta", content_hash="s2"),
            dict(base, id="hn_careers:whoishiring:x.io/job/1", source="hn_careers", company="Gamma", content_hash="s3"),
            dict(base, id="himalayas:remote:delta/jobs/1", source="himalayas", company="Delta", content_hash="s4"),
            dict(base, id="jobicy:remote:9", source="jobicy", company="Epsilon", content_hash="s5")]
    publish(rows, datetime.now(timezone.utc))
    c = app_client()

    def companies(source):
        return {j["company"] for j in c.get(f"/api/jobs?source={source}").json()["jobs"]}

    assert companies("company") == {"Acme"}
    assert companies("hn") == {"Beta", "Gamma"}
    assert companies("boards") == {"Delta", "Epsilon"}
    assert companies("all") == {"Acme", "Beta", "Gamma", "Delta", "Epsilon"}
    assert c.get("/api/jobs?source=nope").status_code == 422


def test_search_wildcards_are_literal(client):
    # Security review L9: "%" or "_" typed in the search box are characters, not wildcards.
    assert client.get("/api/jobs?q=%25").json()["jobs"] == []
    assert client.get("/api/jobs?q=_").json()["jobs"] == []
    assert client.get("/api/jobs?q=pine_one").json()["jobs"] == []


def test_detail_has_description_and_parsed_evidence(client):
    job = client.get("/api/jobs/greenhouse:humeai:4775962008").json()
    assert job["level"] == "experienced" and "2+ years" in job["description_text"]
    assert isinstance(job["evidence"]["level"], list) and job["evidence"]["level"]
    assert job["role_match"] is True


def test_detail_404(client):
    assert client.get("/api/jobs/nope").status_code == 404


def test_meta_comes_from_the_snapshot_publish_writes(client):
    meta = client.get("/api/meta").json()
    assert meta["total"] == 20 and meta["levels"]["fresher"] == 3 and meta["snapshot_at"]
    assert {"company": "Acme", "n": 2} in meta["companies"]
    assert meta["last_run"]["jobs_new"] >= 1 and meta["fit_check"] is False
    assert isinstance(meta["visa_or_relocation"], int)
    within = meta["within_years"]
    assert [within[str(n)] for n in range(6)] == sorted(within[str(n)] for n in range(6))  # more years, more jobs
    assert within["0"] >= meta["levels"]["fresher"]


def test_evidence_is_a_sample_of_real_deciding_lines(client):
    lines = client.get("/api/evidence?limit=50").json()["lines"]
    assert lines and all(l["text"] and l["level"] in ("fresher", "maybe", "experienced") for l in lines)
    assert any("years" in l["text"] for l in lines)
    assert all(l["url"].startswith("http") for l in lines)  # every quote links to its posting
    assert client.get("/api/evidence?limit=1000").status_code == 422


def test_meta_is_computed_live_before_the_first_snapshot(client):
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM meta")
    meta = client.get("/api/meta").json()
    assert meta["total"] == 20 and meta["snapshot_at"] is None


def test_rejects_bad_params(client):
    assert client.get("/api/jobs?experience=bogus").status_code == 422
    assert client.get("/api/jobs?per_page=1000").status_code == 422
    assert client.get("/api/jobs?page=0").status_code == 422


def test_list_carries_one_highlight_not_full_evidence(client):
    jobs = client.get("/api/jobs?per_page=50").json()["jobs"]
    hume = next(j for j in jobs if j["id"] == "greenhouse:humeai:4775962008")
    assert "evidence" not in hume
    assert hume["highlight"]["kind"] == "yoe_required" and "2+ years" in hume["highlight"]["text"]
    pinecone = next(j for j in jobs if j["title"] == "Associate Field Engineer")
    assert pinecone["highlight"] == {"kind": "fresher_text",
                                     "text": "This is intended to be an entry level role for new grads/early career professionals."}


def assert_generic_500(res, capsys, *leaks):
    """The client sees only a generic message and an id; the logs carry the cause under that id."""
    body = res.json()
    assert res.status_code == 500 and set(body) == {"error", "id"}
    assert body["error"] == "Something went wrong" and re.fullmatch(r"[0-9a-f]{8}", body["id"])
    for leak in leaks:
        assert leak not in res.text
    logs = capsys.readouterr()
    logged = logs.out + logs.err
    assert f"error {body['id']}" in logged and all(leak in logged for leak in leaks)


def test_unexpected_errors_hide_the_cause_from_the_client(capsys):
    app = create_app()

    @app.get("/api/boom")
    async def boom():
        raise ValueError("row ('alice@example.com', 'resume.pdf')")

    http = TestClient(app, raise_server_exceptions=False)
    res = http.get("/api/boom")
    assert_generic_500(res, capsys, "ValueError", "alice@example.com")
    # Random per failure, not a counter: the id says nothing about traffic and can't be guessed.
    assert http.get("/api/boom").json()["id"] != res.json()["id"]


def test_database_errors_hide_table_names_from_the_client(capsys):
    reset(migrate=False)  # no tables: every query fails
    app = create_app()
    app.state.dsn = PG
    res = TestClient(app, raise_server_exceptions=False).get("/api/meta")
    assert_generic_500(res, capsys, "UndefinedTableError")


def test_reposted_listing_link_opens_the_original_job(client):
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO job_aliases VALUES ('ashby:acme:relisted', 'ashby:acme:new')")
    assert client.get("/api/jobs/ashby:acme:relisted").json()["id"] == "ashby:acme:new"


def test_country_filter_matches_whole_names(client):
    india = [j["title"] for j in client.get("/api/jobs?country=India&experience=fresher").json()["jobs"]]
    canada = [j["title"] for j in client.get("/api/jobs?country=Canada&experience=fresher").json()["jobs"]]
    assert india == ["ML Engineer - New Grad"] and canada == ["ML Engineer, Fresher"]
    assert client.get("/api/jobs?country=Ind").json()["jobs"] == []


def test_meta_lists_countries_with_counts(client):
    countries = {c["country"]: c["n"] for c in client.get("/api/meta").json()["countries"]}
    assert countries["India"] >= 1 and countries["Canada"] >= 1


def test_city_filter_and_meta_cities(client):
    pune = [j["title"] for j in client.get("/api/jobs?country=India&city=Pune&experience=fresher").json()["jobs"]]
    assert pune == ["ML Engineer - New Grad"]
    assert client.get("/api/jobs?city=Mumbai").json()["jobs"] == []
    cities = {c["city"]: c["n"] for c in client.get("/api/meta").json()["cities"]}
    assert cities["Bengaluru"] >= 1 and cities["Pune"] == 1


@pytest.fixture
def mixed():
    reset()
    base = dict(records()[0], posted_at=None, source="ashby", company="Acme", company_slug="acme", level="fresher", role_match=True,
                countries=["India"], cities=["Pune"])
    rows = [
        dict(base, id="ashby:acme:ml", title="ML Engineer", role_family="ai_ml", content_hash="m1"),
        dict(base, id="ashby:acme:swe", title="Software Engineer", role_family="generic_swe", content_hash="m2"),
        dict(base, id="ashby:acme:and", title="Android Developer", role_family="mobile", content_hash="m3"),
        dict(base, id="ashby:acme:us", title="ML Engineer (US)", role_family="ai_ml", content_hash="m4",
             countries=["United States"], cities=[], eligible=False,
             eligibility_reason="United States without visa sponsorship"),
    ]
    publish(rows, datetime.now(timezone.utc))
    return app_client()


def test_location_rules_are_an_opt_in_filter(mixed):
    assert "ML Engineer (US)" in {j["title"] for j in mixed.get("/api/jobs").json()["jobs"]}
    mine = {j["title"] for j in mixed.get("/api/jobs?eligible_only=true").json()["jobs"]}
    assert "ML Engineer (US)" not in mine and len(mine) == 3
    assert mixed.get("/api/meta").json()["levels"]["fresher"] == 4


def test_family_filter_groups_generic_swe_with_ai_ml(mixed):
    ai = {j["title"] for j in mixed.get("/api/jobs?role=ai_ml&eligible_only=true").json()["jobs"]}
    mobile = [j["title"] for j in mixed.get("/api/jobs?role=mobile").json()["jobs"]]
    swe = [j["title"] for j in mixed.get("/api/jobs?role=swe").json()["jobs"]]
    assert ai == {"ML Engineer", "Software Engineer"} and mobile == ["Android Developer"]
    assert swe == ["Software Engineer"]  # a Python SWE with AI/ML work is in both filters
    assert mixed.get("/api/meta").json()["roles"] == {"target": 4, "ai_ml": 3, "backend": 0, "mobile": 1, "swe": 1}


@pytest.fixture
def by_yoe():
    reset()
    base = dict(records()[0], posted_at=None, source="ashby", company="Acme", company_slug="acme", role_match=True, role_family="ai_ml",
                countries=["India"], cities=["Pune"])
    rows = [
        dict(base, id="ashby:acme:f", title="Fresher", level="fresher", yoe_min=None, yoe_max=None, content_hash="y1"),
        dict(base, id="ashby:acme:1", title="One year", level="maybe", yoe_min=1, yoe_max=2, content_hash="y2"),
        dict(base, id="ashby:acme:2", title="Two years", level="experienced", yoe_min=2, yoe_max=5, content_hash="y3"),
        dict(base, id="ashby:acme:5", title="Five years", level="experienced", yoe_min=5, yoe_max=None, content_hash="y4"),
        dict(base, id="ashby:acme:u", title="Unstated", level="maybe", yoe_min=None, yoe_max=None, content_hash="y5"),
        dict(base, id="ashby:acme:i", title="ML Intern", level="maybe", yoe_min=3, yoe_max=None, content_hash="y6"),
        dict(base, id="ashby:acme:t", title="Internal Tools Engineer", level="experienced", yoe_min=3, yoe_max=None,
             content_hash="y7"),
        dict(base, id="ashby:acme:d", title="Data Science Trainee", level="maybe", yoe_min=4, yoe_max=None,
             content_hash="y8"),
        # Experienced from a senior title, no number: "Not stated" in years, but never shown to juniors.
        dict(base, id="ashby:acme:s", title="Senior ML Engineer", level="experienced", yoe_min=None, yoe_max=None,
             content_hash="y9"),
    ]
    publish(rows, datetime.now(timezone.utc))
    return app_client()


@pytest.mark.parametrize("bucket,titles", [
    ("fresher", {"Fresher"}),
    ("0-0", {"Fresher"}),
    ("0-1", {"Fresher", "One year"}),
    ("0-2", {"Fresher", "One year", "Two years"}),
    ("0-5", {"Fresher", "One year", "Two years", "Five years", "ML Intern", "Internal Tools Engineer",
             "Data Science Trainee"}),
    ("0-4", {"Fresher", "One year", "Two years", "ML Intern", "Internal Tools Engineer", "Data Science Trainee"}),
    ("unstated", {"Unstated", "Senior ML Engineer"}),
    ("experienced", {"Two years", "Five years", "Internal Tools Engineer", "Senior ML Engineer"}),
    ("internship", {"ML Intern", "Data Science Trainee"}),
    ("all", {"Fresher", "One year", "Two years", "Five years", "Unstated", "ML Intern", "Internal Tools Engineer",
             "Data Science Trainee", "Senior ML Engineer"}),
])
def test_experience_buckets(by_yoe, bucket, titles):
    got = {j["title"] for j in by_yoe.get(f"/api/jobs?experience={bucket}").json()["jobs"]}
    assert got == titles


def test_include_unstated_adds_maybe_jobs_without_years_but_never_senior_ones(by_yoe):
    got = {j["title"] for j in by_yoe.get("/api/jobs?experience=0-1&include_unstated=true").json()["jobs"]}
    assert got == {"Fresher", "One year", "Unstated"}


@pytest.mark.parametrize("band,titles", [
    # Bands sort jobs by the minimum years they ask (docs/decisions.md, 2026-11-13).
    ("0-1", {"Fresher"}),
    ("1-3", {"One year", "Two years"}),
    ("3-5", {"ML Intern", "Internal Tools Engineer", "Data Science Trainee"}),
    ("5-8", {"Five years"}),
    ("8+", set()),
])
def test_experience_bands(by_yoe, band, titles):
    got = {j["title"] for j in by_yoe.get("/api/jobs", params={"band": band}).json()["jobs"]}
    assert got == titles


@pytest.mark.parametrize("band,extra", [
    # Juniors get unstated "maybe" jobs only; from 3 years, senior titles without a number join.
    ("0-1", {"Unstated"}),
    ("1-3", {"Unstated"}),
    ("3-5", {"Unstated", "Senior ML Engineer"}),
    ("8+", {"Unstated", "Senior ML Engineer"}),
])
def test_bands_with_unstated(by_yoe, band, extra):
    plain = {j["title"] for j in by_yoe.get("/api/jobs", params={"band": band}).json()["jobs"]}
    got = {j["title"] for j in by_yoe.get("/api/jobs", params={"band": band, "include_unstated": "true"}).json()["jobs"]}
    assert got - plain == extra


def test_band_rejects_unknown_values(by_yoe):
    assert by_yoe.get("/api/jobs?band=2-4").status_code == 422


def test_category_filter_and_counts():
    reset()
    base = dict(records()[0], company="Acme", company_slug="acme", source="ashby", level="maybe",
                yoe_min=None, yoe_max=None, role_match=False, role_family=None)
    rows = [
        dict(base, id="ashby:acme:a", title="Frontend Engineer", content_hash="c1"),
        dict(base, id="ashby:acme:b", title="Java Developer", content_hash="c2"),
        dict(base, id="ashby:acme:c", title="Site Reliability Engineer", content_hash="c3"),
        # A target plain SWE whose description showed Python + AI/ML counts as AI/ML.
        dict(base, id="ashby:acme:d", title="Software Engineer", role_match=True, role_family="generic_swe",
             content_hash="c4"),
    ]
    publish(rows, datetime.now(timezone.utc))
    client = app_client()
    titles = lambda c: {j["title"] for j in client.get("/api/jobs", params={"category": c}).json()["jobs"]}
    assert titles("frontend") == {"Frontend Engineer"}
    assert titles("backend") == {"Java Developer"}
    assert titles("devops") == {"Site Reliability Engineer"}
    assert titles("ai_ml") == {"Software Engineer"}
    job = client.get("/api/jobs", params={"category": "frontend"}).json()["jobs"][0]
    assert job["category"] == "frontend"
    meta = client.get("/api/meta").json()
    assert meta["categories"] == {"ai_ml": 1, "backend": 1, "devops": 1, "frontend": 1}
    assert client.get("/api/jobs?category=Robert'); DROP").status_code == 422
    # A profile's several kinds of work come comma-separated (docs/decisions.md, 2026-11-15).
    assert titles("frontend,backend") == {"Frontend Engineer", "Java Developer"}
    assert client.get("/api/jobs?category=frontend,").status_code == 422


def test_meta_counts_bands(by_yoe):
    bands = by_yoe.get("/api/meta").json()["bands"]
    assert bands == {"0-1": 1, "1-3": 2, "3-5": 3, "5-8": 1, "8+": 0}


def test_old_postings_stay_listed_unless_filtered_and_newest_posting_sorts_first():
    reset()
    now = datetime.now(timezone.utc)
    base = dict(records()[0], source="ashby", company="Acme", company_slug="acme", level="fresher", role_match=True,
                role_family="ai_ml", countries=["India"], cities=[])
    rows = [
        dict(base, id="ashby:acme:old", title="Old", posted_at=iso(now - timedelta(days=45)), content_hash="a1"),
        dict(base, id="ashby:acme:recent", title="Recent", posted_at=iso(now - timedelta(days=3)), content_hash="a2"),
        dict(base, id="ashby:acme:newest", title="Newest", posted_at=iso(now - timedelta(hours=2)), content_hash="a3"),
        dict(base, id="ashby:acme:undated", title="Undated", posted_at=None, content_hash="a4"),
    ]
    publish(rows, now - timedelta(days=5))
    c = app_client()
    titles = [j["title"] for j in c.get("/api/jobs").json()["jobs"]]
    assert titles == ["Newest", "Recent", "Undated", "Old"]  # undated jobs sort by first-seen time (5 days ago)
    assert [j["title"] for j in c.get("/api/jobs?posted=30d").json()["jobs"]] == ["Newest", "Recent", "Undated"]
    assert [j["title"] for j in c.get("/api/jobs?posted=7d").json()["jobs"]] == ["Newest", "Recent", "Undated"]


RESUME = "B.Tech CS (AI), 2026. Python, PyTorch, FastAPI. Built a multi-agent LLM system and a RAG pipeline."
HUME = "greenhouse:humeai:4775962008"
ASHA = "00000000-0000-4000-8000-00000000a5a0"
TOKEN = {"Authorization": "Bearer asha-token"}


def gemini_reply(payload):
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}


WEAK = {"fit": "weak", "score": 140, "matched": ["Python"], "missing": ["2+ years"],
        "experience": "Asks for 2+ years; resume shows none.", "advice": "Apply to new-grad roles."}


def signed_in(client, resume=RESUME, post=None):
    """Asha is signed in (her token is accepted) and has saved a resume; the fit check is on."""
    async def verify(token):
        return ASHA if token == "asha-token" else None

    calls = []

    async def gemini(url, headers, body):
        calls.append((url, headers, json.loads(body)))
        if "3.5" in url:
            return 404, {"error": {"message": "not found"}}
        return 200, gemini_reply(WEAK)

    client.app.state.auth = verify
    client.app.state.fit = ("secret-key", post or gemini)
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO auth.users (id) VALUES (%s) ON CONFLICT DO NOTHING", (ASHA,))
        conn.execute("INSERT INTO students (id, name, resume_text) VALUES (%s, 'Asha', %s) "
                     "ON CONFLICT (id) DO UPDATE SET resume_text = EXCLUDED.resume_text", (ASHA, resume))
    return calls


def test_fit_check_is_off_by_default(client):
    assert client.post(f"/api/jobs/{HUME}/fit", headers=TOKEN).status_code == 503  # no sign-in on the server
    assert client.get("/api/meta").json()["fit_check"] is False


def test_fit_check_reads_the_saved_resume_and_keeps_the_verdict(client):
    calls = signed_in(client)
    res = client.post(f"/api/jobs/{HUME}/fit", headers=TOKEN)
    assert res.status_code == 200
    body = res.json()
    assert body["fit"] == "weak" and body["score"] == 100 and body["model"] == "gemini-3.1-flash-lite"
    assert body["remaining"] == 4
    url, headers, sent = calls[-1]
    assert "key=" not in url and headers["x-goog-api-key"] == "secret-key"
    prompt = sent["contents"][0]["parts"][0]["text"]
    assert RESUME in prompt and "2+ years" in prompt  # the saved resume and the job's own description
    with psycopg.connect(PG) as conn:
        result, model = conn.execute("SELECT result, model FROM fit_checks WHERE student_id = %s", (ASHA,)).fetchone()
    assert result["fit"] == "weak" and model == "gemini-3.1-flash-lite"
    assert client.get("/api/meta").json()["fit_check"] is True


def test_fit_check_needs_a_valid_sign_in(client):
    signed_in(client)
    assert client.post(f"/api/jobs/{HUME}/fit").status_code == 401
    assert client.post(f"/api/jobs/{HUME}/fit", headers={"Authorization": "Bearer forged"}).status_code == 401
    assert client.get("/api/fit/quota").status_code == 401


def test_fit_check_needs_a_saved_resume(client):
    signed_in(client, resume="")
    res = client.post(f"/api/jobs/{HUME}/fit", headers=TOKEN)
    assert res.status_code == 409 and "resume" in res.json()["detail"]


def test_five_checks_a_day_then_429(client):
    signed_in(client)
    for left in (4, 3, 2, 1, 0):
        assert client.post(f"/api/jobs/{HUME}/fit", headers=TOKEN).json()["remaining"] == left
    res = client.post(f"/api/jobs/{HUME}/fit", headers=TOKEN)
    assert res.status_code == 429 and res.json()["detail"]["frees_at"]
    quota = client.get("/api/fit/quota", headers=TOKEN).json()
    assert (quota["used"], quota["remaining"], quota["limit"]) == (5, 0, 5) and quota["frees_at"]
    # Checks older than 24 hours stop counting.
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("UPDATE usage_events SET created_at = now() - interval '25 hours' WHERE kind = 'fit_check'")
    assert client.get("/api/fit/quota", headers=TOKEN).json()["remaining"] == 5


def test_a_failed_check_does_not_count(client):
    async def quota_hit(url, headers, body):
        return 429, {}

    signed_in(client, post=quota_hit)
    assert client.post(f"/api/jobs/{HUME}/fit", headers=TOKEN).status_code == 503
    assert client.post("/api/jobs/nope/fit", headers=TOKEN).status_code == 404
    assert client.get("/api/fit/quota", headers=TOKEN).json()["used"] == 0


TAILORED = {"name": "Asha", "note": "Led with the RAG pipeline.", "sections": [{"heading": "Projects", "lines": [
    {"text": "Built a RAG pipeline and a multi-agent LLM system", "sources": [1]},
    {"text": "Deployed on Kubernetes", "sources": [1]},
]}]}


def test_tailor_rewrites_within_the_resume_and_keeps_the_result(client):
    async def gemini(url, headers, body):
        return 200, gemini_reply(TAILORED)

    signed_in(client, post=gemini)
    res = client.post(f"/api/jobs/{HUME}/tailor", headers=TOKEN)
    assert res.status_code == 200
    body = res.json()
    lines = body["sections"][0]["lines"]
    assert not lines[0]["kept_original"]
    assert lines[1]["kept_original"] and "Kubernetes" in lines[1]["reason"]  # the guard caught the invented skill
    assert body["remaining"] == 1 and body["id"]
    with psycopg.connect(PG) as conn:
        stored = conn.execute("SELECT result FROM tailored_resumes WHERE student_id = %s", (ASHA,)).fetchone()[0]
    assert stored["kept_original"] == 1 and "model" not in stored


def test_two_tailored_resumes_a_day_counted_apart_from_fit_checks(client):
    async def gemini(url, headers, body):
        return 200, gemini_reply(TAILORED)

    signed_in(client, post=gemini)
    assert [client.post(f"/api/jobs/{HUME}/tailor", headers=TOKEN).json()["remaining"] for _ in range(2)] == [1, 0]
    assert client.post(f"/api/jobs/{HUME}/tailor", headers=TOKEN).status_code == 429
    quota = client.get("/api/fit/quota", headers=TOKEN).json()
    assert quota["tailor"]["remaining"] == 0 and quota["remaining"] == 5  # fit checks untouched


def test_tailor_needs_sign_in(client):
    signed_in(client)
    assert client.post(f"/api/jobs/{HUME}/tailor").status_code == 401


def test_job_summaries_carry_their_skills(mixed_skills):
    jobs = {j["title"]: j["skills"] for j in mixed_skills.get("/api/jobs?role=all").json()["jobs"]}
    assert jobs["ML Engineer"] == ["Python", "PyTorch"] and jobs["Android Developer"] == ["Kotlin"]


def test_skill_demand_counts_skills_in_matching_jobs(mixed_skills):
    body = mixed_skills.get("/api/skill-demand?role=ai_ml").json()
    assert body["total"] == 2 and body["skills"] == [{"skill": "Python", "n": 2}, {"skill": "PyTorch", "n": 1}]
    assert mixed_skills.get("/api/skill-demand?role=mobile").json() == {"total": 1, "skills": [{"skill": "Kotlin", "n": 1}]}


@pytest.fixture
def mixed_skills():
    reset()
    base = dict(records()[0], posted_at=None, source="ashby", company="Acme", company_slug="acme", level="fresher",
                role_match=True, countries=["India"], cities=["Pune"])
    publish([
        dict(base, id="ashby:acme:ml", title="ML Engineer", role_family="ai_ml", content_hash="s1", skills=["Python", "PyTorch"]),
        dict(base, id="ashby:acme:ds", title="Data Scientist", role_family="ai_ml", content_hash="s2", skills=["Python"]),
        dict(base, id="ashby:acme:and", title="Android Developer", role_family="mobile", content_hash="s3", skills=["Kotlin"]),
    ], datetime.now(timezone.utc))
    return app_client()


def test_salary_shows_on_the_list_and_the_job(client):
    """Hume AI's postings state a pay band; the list reads it from the stored text's first line."""
    jobs = client.get("/api/jobs?per_page=50").json()["jobs"]
    paid = [j for j in jobs if j["salary"]]
    assert any(j["company"] == "Hume AI" for j in paid)  # (the synthetic "Acme" rows copy Hume postings)
    assert all(j["salary"] is None for j in jobs if j["company"] == "CRED")
    detail = client.get(f"/api/jobs/{paid[0]['id']}").json()
    assert detail["salary"] == paid[0]["salary"]
    assert detail["description_text"].startswith(f"Salary\n{paid[0]['salary']}\n")


def test_job_detail_reads_text_from_storage_and_falls_back_to_the_column(client):
    """During the switch-over both hold the text (job_text.py): Storage wins when it has the job."""
    from test_text_store import reads

    in_db = client.get(f"/api/jobs/{HUME}").json()["description_text"]
    client.app.state.job_text = reads({HUME: "the text from Storage"})
    assert client.get(f"/api/jobs/{HUME}").json()["description_text"] == "the text from Storage"
    # A reposted listing's old link reads the text stored under the job it resolved to.
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO job_aliases VALUES ('ashby:acme:relisted', 'ashby:acme:new')")
    client.app.state.job_text = reads({"ashby:acme:new": "the text from Storage"})
    assert client.get("/api/jobs/ashby:acme:relisted").json()["description_text"] == "the text from Storage"
    assert client.get(f"/api/jobs/{HUME}").json()["description_text"] == in_db  # not copied yet
    client.app.state.job_text = reads({}, broken=True)
    assert client.get(f"/api/jobs/{HUME}").json()["description_text"] == in_db  # Storage down: the page still works
