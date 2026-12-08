"""An application email for a job that asks for one (decision 2026-12-08): Hacker News posts that say
"Email jobs@acme.ai with your GitHub". Premium, like the agent; counts as one agent message.

Gemini writes it from the job post and the person's resume, under the agent's email rules
(agent.SYSTEM, agent.draft_problem: short, no stock phrases, names the resume's own skills) and the
post's own instructions ("put HN in the subject", "include your GitHub"). What leaves for Gemini
has the resume's email and phone removed (privacy.py). The person sends it themselves, from their
mail app or Gmail; nothing is sent for them.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from agent import DRAFT_MAX_WORDS, draft_problem, gmail_url
from fit import FitUnavailable, Post, generate
from privacy import redact
from tailor import skills_in

SCHEMA = {"type": "OBJECT", "properties": {"subject": {"type": "STRING"}, "body": {"type": "STRING"}},
          "required": ["subject", "body"]}

PROMPT = """Write a short email in which {name} applies for this job. They will read it, edit it and send it themselves.

The job post (follow any instructions it gives for applying: what the subject must say, what to include, such as a GitHub link or a code to quote):
---
{title} at {company}
{post}
---

{name}'s resume (the only source of facts about them; never add a skill, project, number or claim it doesn't have):
---
{resume}
---

The email:
- Subject: what the post asks for if it says; otherwise under 8 words, naming the role.
- Body, short paragraphs separated by a blank line:
  1. "Hi," or "Hi <first name>," when the post signs with a name.
  2. One line: who they are (degree or current role; graduation year if a fresher) and why this role.
  3. The one or two projects from the resume closest to what the post asks for. One line each: what they built, the main tools, and the result with the resume's own number if it has one.
  4. What the post asked them to include (a link the resume has, a code), or one line saying their resume is attached.
  5. "Thanks," and their name.
- Under 120 words. No filler: no "I hope this finds you well", "passionate", "I am writing to", "esteemed", "kindly".
- Plain text, no Markdown. If something the post asks for isn't in the resume (a GitHub link), write [add your GitHub] for them to fill in."""


def build_prompt(job: dict[str, Any], profile: dict[str, Any]) -> str:
    return PROMPT.format(name=profile.get("name") or "the applicant", title=job["title"], company=job["company"],
                         post=(job.get("description_text") or "")[:6000],
                         resume=redact(profile.get("resume_text") or "")[:6000])


def parse(answer: Any) -> dict[str, str] | None:
    try:
        data = json.loads(answer) if isinstance(answer, str) else answer
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not str(data.get("subject") or "").strip() or not str(data.get("body") or "").strip():
        return None
    return {"subject": str(data["subject"]).strip()[:200], "body": str(data["body"]).strip()[:4000]}


def mailto(to: str, subject: str, body: str) -> str:
    return f"mailto:{quote(to)}?subject={quote(subject)}&body={quote(body)}"


async def draft(job: dict[str, Any], profile: dict[str, Any], api_key: str, post: Post) -> dict[str, Any]:
    """{subject, body, to, mailto, gmail_url, model}. One more try when the first breaks the email rules."""
    to = job["apply_email"]
    resume_skills = sorted(skills_in(profile.get("resume_text") or ""))
    prompt = build_prompt(job, profile)
    for attempt in range(2):
        answer, model = await generate(prompt, SCHEMA, api_key, post)
        result = parse(answer)
        if result is None:
            raise FitUnavailable("Gemini gave no usable answer")
        problem = draft_problem(result["body"], resume_skills)
        if problem is None or attempt == 1:
            break
        prompt += f"\n\nYour last draft was not usable: {problem}. Write it again under {DRAFT_MAX_WORDS - 30} words."
    return {**result, "to": to, "mailto": mailto(to, result["subject"], result["body"]),
            "gmail_url": gmail_url(to, result["subject"], result["body"]), "model": model, "problem": problem}
