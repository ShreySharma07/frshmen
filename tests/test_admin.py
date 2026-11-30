"""/api/admin: only accounts listed in the admins table (db/postgres/0011_admins.sql) get in.
Needs PG_TEST_URL, like tests/test_api.py."""

from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from test_api import PG, app_client, publish, records, reset

pytestmark = pytest.mark.skipif(not PG, reason="set PG_TEST_URL to a throwaway Postgres database")

ADMIN = "00000000-0000-4000-8000-0000000000ad"
STUDENT = "00000000-0000-4000-8000-00000000057d"
TOKENS = {"admin-token": ADMIN, "student-token": STUDENT}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def admin_client():
    reset()
    now = datetime.now(timezone.utc)
    publish(records(), now)
    with psycopg.connect(PG, autocommit=True) as conn:
        for uid, name in ((ADMIN, "Shrey"), (STUDENT, "Asha")):
            conn.execute("INSERT INTO auth.users (id) VALUES (%s)", (uid,))
            conn.execute("INSERT INTO students (id, name) VALUES (%s, %s)", (uid, name))
        conn.execute("INSERT INTO admins (user_id) VALUES (%s)", (ADMIN,))
        conn.execute("INSERT INTO runs (finished_at, companies_ok, companies_failed, jobs_seen, jobs_new, jobs_changed, "
                     "jobs_closed, errors) VALUES (%s, 10, 1, 50, 5, 2, 1, '{\"Acme\": \"HTTP 500\"}')", (now,))
    client = app_client()

    async def verify(token):
        return TOKENS.get(token)

    client.app.state.auth = verify
    return client


def test_admin_needs_a_sign_in(admin_client):
    assert admin_client.get("/api/admin/overview").status_code == 401
    assert admin_client.get("/api/admin/overview", headers=bearer("forged")).status_code == 401


def test_signed_in_non_admin_is_refused(admin_client):
    assert admin_client.get("/api/admin/overview", headers=bearer("student-token")).status_code == 403


def test_overview_counts_jobs_pipeline_and_users(admin_client):
    res = admin_client.get("/api/admin/overview", headers=bearer("admin-token"))
    assert res.status_code == 200
    data = res.json()
    open_jobs = data["jobs"]["open"]
    assert open_jobs == len(records()) and open_jobs > 0
    assert data["jobs"]["new_24h"] == open_jobs  # all published just now
    assert sum(r["n"] for r in data["jobs"]["by_source"]) == open_jobs
    assert set(data["jobs"]["bands"]) == {"0-1", "1-3", "3-5", "5-8", "8+"}
    assert isinstance(data["jobs"]["by_category"], dict)
    run = data["pipeline"]["runs"][0]
    assert (run["companies_failed"], run["jobs_new"], run["error_count"]) == (1, 5, 1)
    assert data["pipeline"]["latest_errors"] == {"Acme": "HTTP 500"}
    assert data["users"]["total"] == 2
    assert data["users"]["signups"][-1]["n"] == 2  # both today
    assert data["users"]["usage_24h"] == {"fit_checks": 0, "tailored_resumes": 0}


def test_overview_is_not_cached_by_browsers_or_the_edge(admin_client):
    res = admin_client.get("/api/admin/overview", headers=bearer("admin-token"))
    assert "no-store" in res.headers.get("cache-control", "")


def test_overview_works_before_the_first_pipeline_run(admin_client):
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM runs")
    data = admin_client.get("/api/admin/overview", headers=bearer("admin-token")).json()
    assert data["pipeline"] == {"runs": [], "latest_errors": {}}


JOB = {"company": "Acme AI", "title": "ML Engineer - New Grad", "url": "https://acme.ai/careers/ml",
       "location_raw": "Bengaluru, India", "description_text": "Freshers welcome. Python, PyTorch."}


def test_admin_adds_lists_and_closes_a_job(admin_client):
    admin = bearer("admin-token")
    res = admin_client.post("/api/admin/jobs", json=JOB, headers=admin)
    assert res.status_code == 201
    job = res.json()
    assert job["id"] > 0 and job["status"] == "open" and job["company"] == "Acme AI"
    listed = admin_client.get("/api/admin/jobs", headers=admin).json()["jobs"]
    assert [j["title"] for j in listed] == [JOB["title"]]
    assert admin_client.post(f"/api/admin/jobs/{job['id']}/close", headers=admin).json()["status"] == "closed"
    assert admin_client.get("/api/admin/jobs", headers=admin).json()["jobs"][0]["status"] == "closed"
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT added_by::text FROM manual_jobs").fetchone() == (ADMIN,)


def test_only_admins_add_jobs(admin_client):
    assert admin_client.post("/api/admin/jobs", json=JOB, headers=bearer("student-token")).status_code == 403
    assert admin_client.post("/api/admin/jobs", json=JOB).status_code == 401


@pytest.mark.parametrize("change", [{"url": "javascript:alert(1)"}, {"title": " "}, {"company": "x" * 121},
                                    {"description_text": ""}])
def test_bad_jobs_are_refused(admin_client, change):
    res = admin_client.post("/api/admin/jobs", json={**JOB, **change}, headers=bearer("admin-token"))
    assert res.status_code == 422


def test_closing_an_unknown_job_is_404(admin_client):
    assert admin_client.post("/api/admin/jobs/999/close", headers=bearer("admin-token")).status_code == 404


HR_CSV = "Full Name,Organisation,Designation,Email ID,Mobile\nPriya Sharma,Razorpay,TA Lead,priya@razorpay.com,+91 98765 43210\n" \
         "Rahul Verma,Zoho,Campus Recruiter,,\n,Nobody,HR,x@y.com,\n"


def test_contacts_preview_saves_nothing(admin_client):
    res = admin_client.post("/api/admin/contacts/import", headers=bearer("admin-token"),
                            json={"kind": "hr", "source": "Shrey's HR list, Nov 2026", "csv": HR_CSV, "dry_run": True})
    assert res.status_code == 200
    body = res.json()
    assert (body["valid"], body["added"], body["updated"]) == (2, 0, 0)
    assert body["errors"] == [{"row": 4, "reason": "name is missing"}]
    assert body["sample"][0]["name"] == "Priya Sharma"
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT COUNT(*) FROM contacts").fetchone() == (0,)


def test_contacts_import_adds_then_updates_by_email(admin_client):
    admin = bearer("admin-token")
    body = {"kind": "hr", "source": "Shrey's HR list, Nov 2026", "csv": HR_CSV}
    assert admin_client.post("/api/admin/contacts/import", headers=admin, json=body).json()["added"] == 2
    again = admin_client.post("/api/admin/contacts/import", headers=admin,
                              json={**body, "csv": "Name,Company,Email,Title\nPriya S.,Razorpay,PRIYA@razorpay.com,Head of TA\n"}).json()
    assert (again["added"], again["updated"]) == (0, 1)
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT name, title, phone FROM contacts WHERE email = 'priya@razorpay.com'").fetchone() == \
            ("Priya S.", "Head of TA", "+91 98765 43210")  # a later file without phones keeps the earlier one
    summary = admin_client.get("/api/admin/contacts", headers=admin).json()
    assert summary["total"] == 2
    assert (summary["reveals_24h"], summary["reveals_cap"]) == (0, 300)  # today's reveals against the site cap
    assert summary["lists"] == [{"kind": "hr", "source": "Shrey's HR list, Nov 2026", "n": 2, "with_email": 1, "with_phone": 1}]


def test_contacts_removal_by_email_or_whole_upload(admin_client):
    admin = bearer("admin-token")
    admin_client.post("/api/admin/contacts/import", headers=admin, json={"kind": "hr", "source": "list A", "csv": HR_CSV})
    admin_client.post("/api/admin/contacts/import", headers=admin, json={"kind": "founder", "source": "YC founders",
                      "csv": "name,company,email\nAna Diaz,Brickanta,ana@brickanta.com\n"})
    assert admin_client.post("/api/admin/contacts/delete", headers=admin, json={"email": "PRIYA@razorpay.com"}).json() == {"deleted": 1}
    assert admin_client.post("/api/admin/contacts/delete", headers=admin, json={"source": "list A"}).json() == {"deleted": 1}
    assert admin_client.get("/api/admin/contacts", headers=admin).json()["total"] == 1
    assert admin_client.post("/api/admin/contacts/delete", headers=admin, json={}).status_code == 422


def test_only_admins_touch_contacts(admin_client):
    student = bearer("student-token")
    assert admin_client.get("/api/admin/contacts", headers=student).status_code == 403
    assert admin_client.post("/api/admin/contacts/import", headers=student,
                             json={"kind": "hr", "source": "x", "csv": HR_CSV}).status_code == 403



# --- Premium (api/src/admin.py; docs/strategy/premium/plan.md, step 5) ----------------------

def _emails():
    # Supabase's auth.users has an email column; the test stub's doesn't, so add it here.
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("ALTER TABLE auth.users ADD COLUMN IF NOT EXISTS email text")
        conn.execute("UPDATE auth.users SET email = 'asha@example.com' WHERE id = %s", (STUDENT,))


def test_admin_grants_and_ends_premium(admin_client):
    _emails()
    res = admin_client.post("/api/admin/premium/grants", headers=bearer("admin-token"),
                            json={"email": "ASHA@example.com", "days": 30, "reason": "beta tester"})
    assert res.status_code == 201
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT is_premium(%s)", (STUDENT,)).fetchone() == (True,)
    overview = admin_client.get("/api/admin/premium", headers=bearer("admin-token")).json()
    assert overview["active"] == 0 and [g["email"] for g in overview["grants"]] == ["asha@example.com"]
    gid = res.json()["id"]
    assert admin_client.post(f"/api/admin/premium/grants/{gid}/end", headers=bearer("admin-token")).json() == {"ended": True}
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT is_premium(%s)", (STUDENT,)).fetchone() == (False,)


def test_premium_counts_paying_people_and_this_months_charges(admin_client):
    _emails()
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO subscriptions (user_id, razorpay_subscription_id, plan, status, current_end) "
                     "VALUES (%s, 'sub_1', 'monthly', 'active', now() + interval '20 days')", (STUDENT,))
        conn.execute("INSERT INTO billing_events (event_id, type, payload) VALUES ('evt_1', 'subscription.charged', %s)",
                     ('{"payload": {"payment": {"entity": {"amount": 9900}}}}',))
    body = admin_client.get("/api/admin/premium", headers=bearer("admin-token")).json()
    assert body["active"] == 1 and body["by_plan"] == {"monthly": 1} and body["this_month"] == {"charges": 1, "rupees": 99}


def test_only_admins_see_or_grant_premium(admin_client):
    _emails()
    assert admin_client.get("/api/admin/premium", headers=bearer("student-token")).status_code == 403
    res = admin_client.post("/api/admin/premium/grants", headers=bearer("student-token"),
                            json={"email": "asha@example.com", "days": 30, "reason": "me"})
    assert res.status_code == 403


def test_grant_for_an_unknown_email_is_404(admin_client):
    _emails()
    res = admin_client.post("/api/admin/premium/grants", headers=bearer("admin-token"),
                            json={"email": "nobody@example.com", "days": 30, "reason": "beta"})
    assert res.status_code == 404
