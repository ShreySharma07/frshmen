"""The application email in an HN "Who is hiring?" post (extract/apply_email.py; decision 2026-12-08).
Every case is a real phrasing from the December 2026 thread (names kept: the posts are public)."""

import pytest

from extract.apply_email import find_apply_email


@pytest.mark.parametrize("text,email", [
    ("Email: alex@pensatechnologies.com with the subject line", "alex@pensatechnologies.com"),
    ('Email jobs@breakfaststudio.com with "HN: Senior SWE"', "jobs@breakfaststudio.com"),
    ("Apply: https://affitor.com/careers/engineer-intern?utm_source=hn (or careers@affitor.com).", "careers@affitor.com"),
    ("To apply, email careers@perpetualautomata.com with a short note, ", "careers@perpetualautomata.com"),
    ("Apply: send your CV (and GitHub/portfolio) to careers@microcom.ca, quoting A01-IN.", "careers@microcom.ca"),
    ("Apply: email [rcarpenter@Intrinio.com] with \"HN\" in the subject", "rcarpenter@intrinio.com"),
    ("email brent+hn@silkline.ai with \"PO #HN-2611\"", "brent+hn@silkline.ai"),
    # Written to dodge scrapers: brackets, or the word "dot".
    ("Send your resume to jobs [at] acme [dot] io", "jobs@acme.io"),
    ("To apply: hiring (at) widgets.co.uk", "hiring@widgets.co.uk"),
    ("Reach us at jobs at acme dot com", "jobs@acme.com"),
])
def test_finds_the_application_email(text, email):
    assert find_apply_email(text)[0] == email


def test_prefers_the_apply_address_over_the_questions_one():
    text = ("Apply: hiring@ariacoustics.com\nQuestions: jason.e.summers@ariacoustics.com about the role")
    assert find_apply_email(text)[0] == "hiring@ariacoustics.com"


def test_the_evidence_is_the_text_around_it():
    email, snippet = find_apply_email("Great team. To apply, email careers@desana.io with a few lines on you.")
    assert email == "careers@desana.io" and "To apply, email careers@desana.io" in snippet


@pytest.mark.parametrize("text", [
    # Plain prose with "at" in it is not an email.
    "you'll love working at Springshare.Send your resume through our site",
    "This role is in person at our London office.",
    "Try the product at sumble.com.",
    "No email here, only https://acme.ai/careers",
    # Addresses nobody should apply to.
    "Questions about data? privacy@acme.com or noreply@acme.com",
])
def test_no_email_is_made_up(text):
    assert find_apply_email(text) == (None, None)


def test_paragraph_breaks_in_the_post_end_the_address():
    # HN posts are HTML; the pipeline reads them through html_to_text, which keeps the break
    # (the copy used for the counts above had its tags stripped, gluing "coWebsite" together).
    from sources.text import html_to_text
    assert find_apply_email(html_to_text("Email: tanmayi@lyraspace.co<p>Website: https://lyraspace.co"))[0] == \
        "tanmayi@lyraspace.co"


def test_only_sources_that_ask_for_email_applications_are_read():
    import fetch_jobs as fj
    assert fj.apply_by_email("hn") and not fj.apply_by_email("greenhouse") and not fj.apply_by_email("hn_careers")
