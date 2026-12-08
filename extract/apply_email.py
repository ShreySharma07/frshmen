"""The email to apply to, from a post that asks for applications by email (decision 2026-12-08).

Hacker News "Who is hiring?" posts often end with "Email jobs@acme.ai with your GitHub" instead of
a link. The job page then offers "Email to apply" (and an agent draft for Premium).

Precision first, like every rule here: an address only counts if it is written as one, or hidden
in an unmistakable way (`jobs [at] acme [dot] io`, `jobs at acme dot com`). Plain prose with "at"
in it ("working at Springshare.Send") never becomes an address. When a post has several, the one
next to "apply", "send", "CV" or "resume" wins over a "Questions:" one.
"""

from __future__ import annotations

import re

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# Bracketed "at" ([at], (at), {at}), with "." or a bracketed/spelled "dot".
_DOT = r"(?:\s*(?:\[dot\]|\(dot\)|\{dot\})\s*|\s+dot\s+|\.)"
_BRACKETED = re.compile(r"([A-Za-z0-9._%+-]+)\s*(?:\[at\]|\(at\)|\{at\})\s*([A-Za-z0-9-]+(?:" + _DOT + r"[A-Za-z0-9-]+)+)", re.I)
# A bare " at " only together with a spelled-out " dot ": "jobs at acme dot com".
_SPELLED = re.compile(r"([A-Za-z0-9._%+-]+)\s+at\s+([A-Za-z0-9-]+(?:\s+dot\s+[A-Za-z0-9-]+)+)\b", re.I)
_APPLY = re.compile(r"\b(?:apply|applying|application|email|e-mail|send|resume|r[ée]sum[ée]|cv|reach out|contact|write)\b", re.I)
_QUESTIONS = re.compile(r"\bquestions?\b", re.I)
_HIRING_BOX = {"jobs", "careers", "career", "hiring", "recruiting", "recruitment", "talent", "apply", "hr", "work"}
_NEVER = {"noreply", "no-reply", "donotreply", "privacy", "legal", "abuse", "security", "unsubscribe", "billing",
          "press", "media", "dmca"}
_WINDOW = 60  # characters before the address that say what it is for


def _candidates(text: str) -> list[tuple[int, int, str]]:
    found = [(m.start(), m.end(), m.group(0)) for m in _EMAIL.finditer(text)]
    for pattern in (_BRACKETED, _SPELLED):
        for m in pattern.finditer(text):
            domain = re.sub(_DOT, ".", m.group(2), flags=re.I)
            email = f"{m.group(1)}@{domain}"
            if _EMAIL.fullmatch(email):
                found.append((m.start(), m.end(), email))
    return sorted(found)


def find_apply_email(text: str | None) -> tuple[str | None, str | None]:
    """(address, the text around it as evidence), or (None, None)."""
    text = text or ""
    best: tuple[int, int, str, int, int] | None = None  # (score, -start, email, start, end)
    for start, end, email in _candidates(text):
        local = email.split("@", 1)[0].lower().split("+", 1)[0]
        if local in _NEVER:
            continue
        before = text[max(0, start - _WINDOW):start]
        score = (2 if _APPLY.search(before) else 0) + (1 if local in _HIRING_BOX else 0) \
            - (2 if _QUESTIONS.search(before[-30:]) else 0)
        if best is None or (score, -start) > (best[0], best[1]):
            best = (score, -start, email.lower(), start, end)
    if best is None:
        return None, None
    _, _, email, start, end = best
    return email, text[max(0, start - _WINDOW):end + 20].strip()
