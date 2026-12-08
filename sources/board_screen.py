"""Titles skipped on every job board (config/boards.yaml `skip_titles`; Shrey, 2026-12-08).

AI-training, annotation, rating and transcription gigs are posted on Himalayas and Jobicy by the
dozen ("AI Trainers Network - Vietnamese", "- Uzbek", ...) and buried real jobs. A structured screen
like jobicy's skip_levels: it drops whole listings by title, it doesn't label them.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import yaml

CONFIG = Path(__file__).resolve().parent.parent / "config" / "boards.yaml"


@lru_cache(maxsize=2)
def _patterns(path: Path = CONFIG) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, re.I) for p in yaml.safe_load(path.read_text()).get("skip_titles") or [])


def is_gig(title: str, path: Path = CONFIG) -> bool:
    return any(p.search(title or "") for p in _patterns(path))
