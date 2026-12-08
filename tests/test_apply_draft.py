"""POST /api/jobs/{id}/apply-draft (api/src/apply_draft.py; decision 2026-12-08), against Postgres
and a fake Gemini. Needs PG_TEST_URL; skipped without it, like the other API tests."""

import json
from datetime import datetime, timezone

import psycopg
import pytest

import apply_draft
from test_api import PG, TOKEN, ASHA, app_client, gemini_reply, publish, records, reset, signed_in

pytestmark = pytest.mark.skipif(not PG, reason="set PG_TEST_URL to a throwaway Postgres database")

HN = "hn:whoishiring:4242"
RESUME = ("Asha Verma | asha@example.com | +91 98765 43210\n"
          "Built a RAG search service in Python and FastAPI serving 10k queries a day.\n"
          "Trained a PyTorch speculative decoding model.")
DRAFT = {"subject": "ML Engineer application (HN)",
         "body": "Hi,\n\nI'm Asha, a 2026 CS graduate applying for the ML Engineer role.\n\n"
                 "I built a RAG search service in Python and FastAPI serving 10k queries a day.\n\n"
                 "My resume is attached.\n\nThanks,\nAsha"}


@pytest.fixture
def client():
    reset()
    hn = dict(records()[0], id=HN, source="hn", company="Acme AI", company_slug="whoishiring", title="ML Engineer",
              url="https://news.ycombinator.com/item?id=4242", content_hash="hn1",
              description_text="Acme AI | ML Engineer | Remote\nEmail jobs@acme.ai with HN in the subject.",
              apply_email="jobs@acme.ai", apply_email_evidence="Email jobs@acme.ai with HN in the subject.")
    publish([*records(), hn], datetime.now(timezone.utc))
    return app_client()


def gemini(replies):
    """A fake Gemini that answers with each reply in turn and records the prompts it was sent."""
    prompts = []

    async def post(url, headers, body):
        prompts.append(json.loads(body)["contents"][0]["parts"][0]["text"])
        return 200, gemini_reply(replies[min(len(prompts), len(replies)) - 1])

    return post, prompts


def test_draft_goes_to_the_posts_address_and_follows_the_rules(client):
    post, prompts = gemini([DRAFT])
    signed_in(client, resume=RESUME, post=post)
    res = client.post(f"/api/jobs/{HN}/apply-draft", headers=TOKEN)
    assert res.status_code == 200
    body = res.json()
    assert body["to"] == "jobs@acme.ai" and body["subject"] == DRAFT["subject"]
    assert body["mailto"].startswith("mailto:jobs%40acme.ai?subject=") and "mail.google.com" in body["gmail_url"]
    assert body["problem"] is None and body["remaining"] == 19  # one agent message used
    # The post's own instructions reach Gemini; the person's email and phone don't.
    assert "HN in the subject" in prompts[0]
    assert "asha@example.com" not in prompts[0] and "98765" not in prompts[0]


def test_a_draft_that_breaks_the_rules_is_written_again(client):
    generic = dict(DRAFT, body="Hi,\n\nI hope this finds you well. I am passionate about AI.\n\nThanks,\nAsha")
    post, prompts = gemini([generic, DRAFT])
    signed_in(client, resume=RESUME, post=post)
    body = client.post(f"/api/jobs/{HN}/apply-draft", headers=TOKEN).json()
    assert len(prompts) == 2 and "not usable" in prompts[1] and body["body"] == DRAFT["body"]


def test_jobs_without_an_apply_email_have_no_draft(client):
    post, prompts = gemini([DRAFT])
    signed_in(client, resume=RESUME, post=post)
    assert client.post("/api/jobs/greenhouse:humeai:4775962008/apply-draft", headers=TOKEN).status_code == 404
    assert prompts == []


def test_needs_sign_in_and_premium_when_premium_is_on(client):
    post, prompts = gemini([DRAFT])
    signed_in(client, resume=RESUME, post=post)
    assert client.post(f"/api/jobs/{HN}/apply-draft").status_code == 401
    client.app.state.premium = True  # Asha has no subscription
    assert client.post(f"/api/jobs/{HN}/apply-draft", headers=TOKEN).status_code == 402
    assert prompts == []
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO premium_grants (user_id, until, reason) VALUES (%s, now() + interval '1 day', 'beta')", (ASHA,))
    assert client.post(f"/api/jobs/{HN}/apply-draft", headers=TOKEN).status_code == 200


def test_the_job_detail_carries_the_apply_email(client):
    detail = client.get(f"/api/jobs/{HN}").json()
    assert detail["apply_email"] == "jobs@acme.ai"


def test_mailto_is_encoded():
    assert apply_draft.mailto("a+b@x.io", "Hi & bye", "line 1\nline 2") == \
        "mailto:a%2Bb%40x.io?subject=Hi%20%26%20bye&body=line%201%0Aline%202"
