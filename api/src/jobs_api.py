"""FastAPI app serving the job board, plus signed-in features (resumes, contacts, agent chats) and
admin routes. Job data is read-only here: the pipeline is the only writer of jobs.

The page lists every open job, newest first, 20 per page; the reader narrows it with filters
(docs/decisions.md, 2026-10-08). Reads come from Supabase Postgres through Hyperdrive
(2026-10-16): lists walk jobs_recent_idx in sort order through the job_cards view, the total
is counted only when asked for, and the filter lists come from a snapshot the pipeline writes
once per run. Hyperdrive's free tier allows 100k queries/day; a page view costs one or two.
"""

from __future__ import annotations

import json
import secrets
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import admin
import agent
import apply_draft
import billing
import edge
import fit
import job_text
import tailor
import usage
from auth import auth_config, current_user, person

from pg_queries import BAND_UNSTATED, BANDS, BOARD_SOURCES, FAMILIES, HN_SOURCES, INTERN, META_SELECT, OPEN, ORDER_BY, ORDER_KEY
from storage import Database, connect

# The stored description starts with "Salary\n<range>" when the posting states pay
# (extract/stored_text.py); Postgres reads that line, so list pages never carry the full text.
SALARY = r"substring(description_text from '^Salary\n([^\n]+)') AS salary"
LIST_COLUMNS = (
    "id, company, title, url, location_raw, location_type, countries, cities, posted_at, first_seen_at, "
    "level, level_confidence, level_reason, yoe_min, yoe_max, yoe_evidence, batch_years, role_family, category, "
    f"visa_sponsorship, eligible, skills, evidence, {SALARY}"
)
# Which evidence decides a label, in order of preference. The page shows this one line per job.
HIGHLIGHT_KINDS = {
    "fresher": ("batch", "fresher_text", "yoe_required", "fresher_title"),  # batch says who can apply
    "maybe": ("yoe_required", "yoe_preferred", "batch"),
    "experienced": ("yoe_required", "senior_title"),
}
HIGHLIGHT_MAX = 280
JSON_COLUMNS = ("evidence", "errors")  # jsonb arrives as text; arrays arrive as lists
# The location rules (India except onsite-only Bengaluru/Hyderabad, abroad with sponsorship)
# are now a filter the reader turns on, not a hidden default.
ELIGIBLE = "eligible"
PER_PAGE = 20
MAX_QUERY_CHARS = 40
# A reposted listing's old link still opens its job (job_aliases, docs/decisions.md 2026-10-16).
RESOLVE = "COALESCE((SELECT job_id FROM job_aliases WHERE alias_id = $1), $1)"


async def get_db(request: Request) -> AsyncIterator[Database]:
    """One connection per request: Hyperdrive in the Worker, app.state.dsn locally and in tests."""
    env = request.scope.get("env")
    hyperdrive = getattr(env, "HYPERDRIVE", None) if env is not None else None
    async with connect(hyperdrive=hyperdrive, dsn=None if hyperdrive else request.app.state.dsn) as db:
        yield db


class Params(list):
    """Collects query parameters and hands back their $n placeholders."""

    def __call__(self, value: Any) -> str:
        self.append(value)
        return f"${len(self)}"


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    for col in JSON_COLUMNS:
        if isinstance(row.get(col), str):
            try:
                row[col] = json.loads(row[col])
            except json.JSONDecodeError:
                pass
    for col in ("role_match", "eligible"):
        if col in row:
            row[col] = bool(row[col])
    return row


def _highlight(row: dict[str, Any]) -> dict[str, str] | None:
    """The one snippet that best explains the label, so the list can show it without the full evidence."""
    items = (row.get("evidence") or {}).get("level", []) if isinstance(row.get("evidence"), dict) else []
    for kind in HIGHLIGHT_KINDS.get(row.get("level", ""), ()):
        for item in items:
            if item.get("kind") == kind and item.get("snippet"):
                text = item["snippet"]
                return {"kind": kind, "text": text if len(text) <= HIGHLIGHT_MAX else text[: HIGHLIGHT_MAX - 1] + "…"}
    return None


def _summary(row: dict[str, Any]) -> dict[str, Any]:
    row = _decode(row)
    row["highlight"] = _highlight(row)
    row.pop("evidence", None)
    return row


def fit_config(request: Request) -> tuple[str, fit.Post] | None:
    """(api_key, post) when the fit check is switched on, else None. Tests set app.state.fit."""
    override = getattr(request.app.state, "fit", None)
    if override:
        return override
    env = request.scope.get("env")
    if env is None or str(getattr(env, "FIT_CHECK", "") or "") != "on":
        return None
    key = getattr(env, "GEMINI_API_KEY", None)
    return (str(key), fit.worker_post) if key else None


def fit_check_enabled(request: Request) -> bool:
    # Checks read the signed-in person's saved resume, so sign-in has to work on the server too.
    return fit_config(request) is not None and auth_config(request) is not None


# Gemini fit checks and tailored resumes per person in any 24 hours (docs/decisions.md, 2026-11-04).
FIT_DAILY = 5
TAILOR_DAILY = 2
AGENT_DAILY = 20  # agent chat messages (docs/decisions.md, 2026-11-13, A1)
LIMITS = {"fit_check": FIT_DAILY, "tailor": TAILOR_DAILY, "agent_message": AGENT_DAILY}
# With Premium on, a free account gets this many fit checks a day; Premium keeps FIT_DAILY
# (docs/decisions.md, 2026-11-15).
FREE_FIT_DAILY = 3
# The table that keeps each Gemini job's result, by the kind of use it is counted as.
RESULTS = {"fit_check": "fit_checks", "tailor": "tailored_resumes"}
FIT_WINDOW = "interval '24 hours'"
# A check holds its place while Gemini answers; one that fails is removed and doesn't count.
MAX_OFFSET = 2000  # jobs reachable by paging (100 pages of 20); filters reach the rest
PENDING = '{"pending": true}'


Experience = Literal["all", "fresher", "internship", "0-0", "0-1", "0-2", "0-3", "0-4", "0-5", "unstated", "experienced"]
RoleName = Literal["all", "target", "ai_ml", "backend", "mobile", "swe"]
Band = Literal["0-1", "1-3", "3-5", "5-8", "8+"]


class ChatTurn(BaseModel):
    role: Literal["user", "model"]
    text: str = Field(max_length=8000)


class ChatRequest(BaseModel):
    # The browser keeps the conversation; it sends the recent turns, the last one the person's.
    messages: list[ChatTurn] = Field(min_length=1, max_length=40)


class ImproveRequest(BaseModel):
    # The text in the agent's resume editor, unsaved edits included (docs/decisions.md, 2026-11-16).
    text: str = Field(min_length=1, max_length=20_000)


def experience_role_filters(p: Params, experience: str, include_unstated: bool, role: str,
                            band: str | None = None, category: str | None = None) -> list[str]:
    """The Asks and Role filters, shared by the job list and the dashboard's skill counts."""
    where = []
    if band:
        unstated = f" OR ({BAND_UNSTATED[band]})" if include_unstated else ""
        where.append(f"(({BANDS[band]}){unstated})")
    if category:
        # One category, or several from a profile ("ai_ml,backend").
        where.append(f"category = ANY({p(category.split(','))}::text[])")
    if experience == "fresher":
        where.append("level = 'fresher'")
    elif experience == "experienced":
        where.append("level = 'experienced'")
    elif experience == "unstated":
        where.append("level <> 'fresher' AND yoe_min IS NULL")
    elif experience == "internship":
        where.append(INTERN)
    elif experience.startswith("0-"):
        unstated = " OR (level = 'maybe' AND yoe_min IS NULL)" if include_unstated else ""
        where.append(f"(level = 'fresher' OR (yoe_min IS NOT NULL AND yoe_min <= {p(int(experience[2:]))}){unstated})")
    if role == "target":
        where.append("role_match")
    elif role != "all":
        where.append(f"role_match AND role_family = ANY({p(list(FAMILIES[role]))})")
    return where


def _since(hours: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def create_app(docs: bool = False) -> FastAPI:
    """`docs`: serve /api/docs and the OpenAPI schema. Off in production (security review L5): the
    schema maps every route, admin ones too. scripts/dev_api.py turns it on locally."""
    app = FastAPI(title="Aventra", docs_url="/api/docs" if docs else None, redoc_url=None,
                  openapi_url="/api/openapi.json" if docs else None)
    app.include_router(admin.router(get_db))
    app.include_router(billing.router(get_db))
    edge.install(app)  # rate limits per visitor, then the cache for public data (edge.py)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):  # noqa: ANN001, ANN202
        # API answers are JSON: never sniffed as HTML, never framed, no referrer sent on
        # (security review L2). The pages get theirs from site/public/_headers.
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if not request.url.path.startswith("/api/docs"):  # the local docs page runs scripts
            response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        return response

    @app.exception_handler(Exception)
    async def report_errors(request: Request, exc: Exception) -> JSONResponse:
        # The API serves resumes, contacts and agent chats, and asyncpg errors can quote table,
        # column and row values, so the client gets only a generic message and an id. The full
        # traceback goes to Workers Logs under the same id: search the logs for it to debug.
        error_id = secrets.token_hex(4)
        print(f"error {error_id}: {request.method} {request.url.path}")
        traceback.print_exception(exc)
        return JSONResponse({"error": "Something went wrong", "id": error_id}, status_code=500)

    @app.api_route("/api/jobs", methods=["GET", "HEAD"])  # HEAD: uptime monitors
    async def list_jobs(
        # "0-N": fresher roles plus any whose stated minimum is within N years. "unstated": no number
        # in the posting. "internship": intern/trainee/apprentice titles, whatever their label.
        experience: Experience = "all",
        # With a "0-N" bucket: also list postings that state no years ("maybe", no number). Jobs
        # labelled experienced from other signals (e.g. a "Senior" title) stay out: precision first.
        include_unstated: bool = False,
        # "target": the roles in config/profile.yaml (AI/ML, Python backend, Android/React Native).
        role: RoleName = "all",
        # Minimum years asked, in bands; include_unstated applies here too. Combines with experience.
        band: Band | None = None,
        # A general category (config/role_families.yaml keys), for everyone's roles; a profile's
        # several come comma-separated (docs/decisions.md, 2026-11-15).
        category: str | None = Query(None, max_length=200, pattern=r"^[a-z_]+(,[a-z_]+){0,13}$"),
        # "24h" is new to us (first seen); 7d/30d use the posting date where the source gives one.
        posted: Literal["any", "24h", "7d", "30d"] = "any",
        eligible_only: bool = False,
        # Where the job came from: a company's own board, Hacker News, or a job board (Himalayas,
        # Jobicy), so job-board volume can't bury the rest (docs/decisions.md, 2026-12-08).
        source: Literal["all", "company", "hn", "boards"] = "all",
        q: str | None = Query(None, max_length=100),
        company: str | None = None,
        location_type: Literal["remote", "hybrid", "onsite"] | None = None,
        country: str | None = Query(None, max_length=60),
        city: str | None = Query(None, max_length=60),
        page: int = Query(1, ge=1, le=2000),
        per_page: int = Query(PER_PAGE, ge=1, le=50),
        # Counting reads every matching row, so the page asks only when the filters change.
        with_total: bool = False,
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        p = Params()
        where = [OPEN, *experience_role_filters(p, experience, include_unstated, role, band, category)]
        if eligible_only:
            where.append(ELIGIBLE)
        if posted == "24h":
            where.append(f"first_seen_at >= {p(_since(24))}")
        elif posted in ("7d", "30d"):
            where.append(f"{ORDER_KEY} >= {p(_since(24 * int(posted[:-1])))}")
        if source == "hn":
            where.append(f"source = ANY({p(list(HN_SOURCES))})")
        elif source == "boards":
            where.append(f"source = ANY({p(list(BOARD_SOURCES))})")
        elif source == "company":
            where.append(f"NOT (source = ANY({p(list(HN_SOURCES + BOARD_SOURCES))}))")
        if company:
            where.append(f"company = {p(company)}")
        if location_type:
            where.append(f"location_type = {p(location_type)}")
        if country:
            # Whole names in the array ("India", not "Indiana").
            where.append(f"{p(country)} = ANY(countries)")
        if city:
            where.append(f"{p(city)} = ANY(cities)")
        if q and q.strip():
            # Typed "%" and "_" are characters, not wildcards (security review L9).
            pattern = p(agent._like(q.strip()[:MAX_QUERY_CHARS]))
            where.append(f"(title ILIKE {pattern} OR company ILIKE {pattern})")
        cond = " AND ".join(where)
        filters = list(p)
        offset = (page - 1) * per_page
        # Deep pages make Postgres read and skip every row before them (security review M2).
        if offset >= MAX_OFFSET:
            raise HTTPException(status_code=422, detail=f"only the first {MAX_OFFSET} jobs page by page; narrow the filters")
        rows = await db.all(f"SELECT {LIST_COLUMNS} FROM job_cards WHERE {cond} {ORDER_BY} "
                            f"LIMIT {p(per_page + 1)} OFFSET {p(offset)}", p)
        body: dict[str, Any] = {
            "jobs": [_summary(r) for r in rows[:per_page]],
            "page": page,
            "per_page": per_page,
            "has_more": len(rows) > per_page,
        }
        if with_total:
            total = (await db.all(f"SELECT COUNT(*) AS n FROM job_cards WHERE {cond}", filters))[0]["n"]
            body.update(total=total, pages=max(1, -(-total // per_page)))
        return body

    @app.api_route("/api/skill-demand", methods=["GET", "HEAD"])  # HEAD: uptime monitors
    async def skill_demand(experience: Experience = "all", include_unstated: bool = False, role: RoleName = "all",
                           db: Database = Depends(get_db)) -> dict[str, Any]:
        """How many of the matching open jobs name each skill (job_labels.skills, extract/skills.py):
        the dashboard's "resume vs. the market"."""
        p = Params()
        cond = " AND ".join([OPEN, *experience_role_filters(p, experience, include_unstated, role)])
        total = (await db.all(f"SELECT COUNT(*) AS n FROM job_cards WHERE {cond}", p))[0]["n"]
        rows = await db.all(f"SELECT s AS skill, COUNT(*) AS n FROM job_cards, unnest(skills) s WHERE {cond} "
                            "GROUP BY s ORDER BY n DESC, s", p)
        return {"total": total, "skills": rows}

    async def hold_agent_message(request: Request, db: Database, uid: str) -> tuple[tuple[Any, ...], dict[str, Any], int, int]:
        """Count one agent message before Gemini is called: (Gemini config, profile, held use, used before).
        The caller forgets the held use when Gemini fails, so a failed message isn't counted."""
        config = fit_config(request)
        if config is None:
            raise HTTPException(status_code=404, detail="the agent is turned off")
        # Premium only, checked before anything is counted or sent to Gemini (plan, step 8).
        if billing.premium_on(request) and not await billing.is_premium(db, uid):
            raise HTTPException(status_code=402, detail="Premium only")
        rows = await db.all("SELECT name, yoe, grad_year, target_roles, resume_text FROM students WHERE id = $1", [uid])
        if not rows:
            raise HTTPException(status_code=409, detail="save your profile first")
        who = person(request, uid)
        async with db.transaction():
            await usage.lock(db, who)
            used, frees = await usage.used(db, who, "agent_message")
            if used >= AGENT_DAILY:
                raise HTTPException(status_code=429, detail={"message": f"all {AGENT_DAILY} messages used for now",
                                                             "frees_at": frees.isoformat() if frees else None})
            held = await usage.record(db, who, "agent_message")
        return config, rows[0], held, used

    @app.post("/api/agent/chat")
    async def agent_chat(body: ChatRequest, request: Request, uid: str = Depends(current_user),
                         db: Database = Depends(get_db)) -> dict[str, Any]:
        if fit_config(request) is not None and (body.messages[-1].role != "user" or not body.messages[-1].text.strip()):
            raise HTTPException(status_code=422, detail="the last message must be yours")
        config, profile, held, used = await hold_agent_message(request, db, uid)
        tools = agent.Tools(db, uid, float(profile["yoe"] or 0), profile, who=person(request, uid))
        try:
            answer = await agent.chat([t.model_dump() for t in body.messages], profile, tools, *config)
        except fit.FitUnavailable as e:
            # A failed message doesn't count against the allowance.
            await usage.forget(db, held)
            raise HTTPException(status_code=503, detail=str(e)) from None
        return {**answer, "remaining": AGENT_DAILY - used - 1}

    @app.post("/api/agent/resume/improve")
    async def improve_resume(body: ImproveRequest, request: Request, uid: str = Depends(current_user),
                             db: Database = Depends(get_db)) -> dict[str, Any]:
        """The resume editor's "Ask agent to improve" (docs/decisions.md, 2026-11-16): Gemini rewords the
        text in the editor, tailor.guard reverts any line that adds a skill or a number. Counts as one
        agent message. Nothing is saved here: the person accepts changes and saves in the browser."""
        if not body.text.strip():
            raise HTTPException(status_code=422, detail="the resume is empty")
        config, profile, held, used = await hold_agent_message(request, db, uid)
        try:
            result = await tailor.improve(body.text, profile["name"] or "", *config)
        except fit.FitUnavailable as e:
            await usage.forget(db, held)
            raise HTTPException(status_code=503, detail=str(e)) from None
        return {**result, "remaining": AGENT_DAILY - used - 1}

    async def limit_for(request: Request, db: Database, uid: str, kind: str) -> int:
        """A day's allowance for this person: fewer fit checks without Premium, once Premium is on."""
        if kind == "fit_check" and billing.premium_on(request) and not await billing.is_premium(db, uid):
            return FREE_FIT_DAILY
        return LIMITS[kind]

    async def allowance(db: Database, who: str, kind: str, limit: int | None = None) -> dict[str, Any]:
        used, frees = await usage.used(db, who, kind)
        limit = LIMITS[kind] if limit is None else limit
        return {"limit": limit, "used": used, "remaining": max(0, limit - used), "frees_at": frees if used >= limit else None}

    @app.post("/api/jobs/{job_id:path}/apply-draft")
    async def draft_application(job_id: str, request: Request, uid: str = Depends(current_user),
                                db: Database = Depends(get_db)) -> dict[str, Any]:
        """An application email for a job that asks for applications by email (apply_draft.py;
        decision 2026-12-08). Premium when Premium is on, and one agent message from the allowance."""
        jobs = await db.all(f"SELECT id, title, company, description_text, apply_email FROM job_cards WHERE id = {RESOLVE}",
                            [job_id])
        if not jobs or not jobs[0]["apply_email"]:
            raise HTTPException(status_code=404, detail="this job doesn't take applications by email")
        stored = await job_text.read(job_text.reader(request), jobs[0]["id"])
        if stored is not None:
            jobs[0]["description_text"] = stored
        config, profile, held, used = await hold_agent_message(request, db, uid)
        if len((profile["resume_text"] or "").strip()) < 50:
            await usage.forget(db, held)
            raise HTTPException(status_code=409, detail="add your resume to your profile first")
        try:
            result = await apply_draft.draft(jobs[0], profile, *config)
        except fit.FitUnavailable as e:
            await usage.forget(db, held)
            raise HTTPException(status_code=503, detail=str(e)) from None
        return {**result, "remaining": AGENT_DAILY - used - 1}

    @app.get("/api/fit/quota")
    async def quota(request: Request, uid: str = Depends(current_user), db: Database = Depends(get_db)) -> dict[str, Any]:
        who = person(request, uid)
        return {**await allowance(db, who, "fit_check", await limit_for(request, db, uid, "fit_check")),
                "enabled": fit_check_enabled(request),
                "tailor": await allowance(db, who, "tailor"), "agent": await allowance(db, who, "agent_message"),
                # The page's locks (Tailor, the agent, checks past the free 3) read this.
                "premium": {"enabled": billing.premium_on(request),
                            "active": billing.premium_on(request) and await billing.is_premium(db, uid)}}

    async def gemini_job(request: Request, db: Database, uid: str, job_id: str, kind: str):
        """The shared start of a Gemini run for one job: config, job, saved resume, and a held place
        within the person's daily limit. Returns (config, job, profile, (result row id, use id), remaining)."""
        config = fit_config(request)
        if config is None:
            raise HTTPException(status_code=404, detail="fit check is turned off")
        jobs = await db.all(f"SELECT id, title, company, description_text FROM job_cards WHERE id = {RESOLVE}", [job_id])
        if not jobs:
            raise HTTPException(status_code=404, detail="job not found")
        stored = await job_text.read(job_text.reader(request), jobs[0]["id"])
        if stored is not None:
            jobs[0]["description_text"] = stored
        profile = await db.all("SELECT name, resume_text FROM students WHERE id = $1", [uid])
        resume = (profile[0]["resume_text"] or "").strip() if profile else ""
        if len(resume) < 50:
            raise HTTPException(status_code=409, detail="add your resume to your profile first")
        if kind == "tailor" and billing.premium_on(request) and not await billing.is_premium(db, uid):
            raise HTTPException(status_code=402, detail="Premium only")
        limit, table, who = await limit_for(request, db, uid, kind), RESULTS[kind], person(request, uid)
        # The person's lock makes two requests sent at once count one after the other.
        async with db.transaction():
            await usage.lock(db, who)
            used, frees = await usage.used(db, who, kind)
            if used >= limit:
                raise HTTPException(status_code=429, detail={"message": f"all {limit} used for now",
                                                             "frees_at": frees.isoformat() if frees else None})
            row = (await db.all(f"INSERT INTO {table} (student_id, job_id, result) VALUES ($1, $2, $3::jsonb) "
                                "RETURNING id", [uid, jobs[0]["id"], PENDING]))[0]["id"]
            use = await usage.record(db, who, kind)
        return config, jobs[0], {"name": profile[0]["name"], "resume": resume}, (row, use), limit - used - 1

    @app.post("/api/jobs/{job_id:path}/fit")
    async def check_fit(job_id: str, request: Request, uid: str = Depends(current_user),
                        db: Database = Depends(get_db)) -> dict[str, Any]:
        """Gemini compares the job with the signed-in person's saved resume. At most FIT_DAILY a day;
        each verdict is kept in fit_checks for the dashboard."""
        config, job, profile, (held, use), remaining = await gemini_job(request, db, uid, job_id, "fit_check")
        try:
            result = await fit.check(job, profile["resume"], *config)
        except fit.FitUnavailable as e:
            await db.all("DELETE FROM fit_checks WHERE id = $1", [held])
            await usage.forget(db, use)
            raise HTTPException(status_code=503, detail=str(e)) from None
        verdict = {k: v for k, v in result.items() if k != "model"}
        await db.all("UPDATE fit_checks SET result = $2::jsonb, model = $3 WHERE id = $1",
                     [held, json.dumps(verdict), result.get("model")])
        return {**result, "remaining": max(0, remaining)}

    @app.post("/api/jobs/{job_id:path}/tailor")
    async def tailor_resume(job_id: str, request: Request, uid: str = Depends(current_user),
                            db: Database = Depends(get_db)) -> dict[str, Any]:
        """Gemini rewords and reorders the saved resume toward this job; tailor.guard reverts any
        line that adds a skill or a number. At most TAILOR_DAILY a day; each result is kept."""
        config, job, profile, (held, use), remaining = await gemini_job(request, db, uid, job_id, "tailor")
        try:
            result = await tailor.tailor(job, profile["resume"], profile["name"], *config)
        except fit.FitUnavailable as e:
            await db.all("DELETE FROM tailored_resumes WHERE id = $1", [held])
            await usage.forget(db, use)
            raise HTTPException(status_code=503, detail=str(e)) from None
        stored = {k: v for k, v in result.items() if k != "model"}
        await db.all("UPDATE tailored_resumes SET result = $2::jsonb, model = $3 WHERE id = $1",
                     [held, json.dumps(stored), result.get("model")])
        return {**result, "id": held, "remaining": max(0, remaining)}

    @app.api_route("/api/evidence", methods=["GET", "HEAD"])  # HEAD: uptime monitors
    async def evidence(limit: int = Query(120, ge=1, le=300), db: Database = Depends(get_db)) -> dict[str, Any]:
        """A random sample of open jobs with the line that decided each label: the landing page's
        wall of real requirements. Only jobs whose label rests on a stated line are drawn. Each line
        carries its posting's URL so the page can show where a quote came from."""
        rows = await db.all(
            "SELECT id, company, title, url, level, yoe_min, yoe_max, evidence FROM job_cards "
            f"WHERE {OPEN} AND (yoe_evidence IS NOT NULL OR level = 'fresher') ORDER BY random() LIMIT $1",
            [limit],
        )
        lines = []
        for r in rows:
            h = _highlight(_decode(r))
            if h:
                lines.append({"id": r["id"], "company": r["company"], "title": r["title"], "url": r["url"], "level": r["level"],
                              "yoe_min": r["yoe_min"], "yoe_max": r["yoe_max"], "text": h["text"]})
        return {"lines": lines}

    @app.get("/api/jobs/{job_id:path}")
    async def get_job(job_id: str, request: Request, db: Database = Depends(get_db)) -> dict[str, Any]:
        rows = await db.all(f"SELECT *, {SALARY} FROM job_cards WHERE id = {RESOLVE}", [job_id])
        if not rows:
            raise HTTPException(status_code=404, detail="job not found")
        # The description comes from Storage once it is there; the column is the fallback while
        # both hold it (job_text.py). The row's own id, because the path may be a reposted alias.
        stored = await job_text.read(job_text.reader(request), rows[0]["id"])
        if stored is not None:
            rows[0]["description_text"] = stored
        return _decode(rows[0])

    @app.api_route("/api/meta", methods=["GET", "HEAD"])  # HEAD: uptime monitors
    async def meta(request: Request, db: Database = Depends(get_db)) -> dict[str, Any]:
        snap = await db.all("SELECT value::text AS value, updated_at FROM meta WHERE key = 'filters'")
        # Before the pipeline's first Supabase run there may be no snapshot; compute it live.
        value = snap[0]["value"] if snap else (await db.all(META_SELECT))[0]["value"]
        filters = json.loads(value)
        # Only what the page shows: `runs` also holds each board's error text (security review L5).
        last_run = await db.all("SELECT finished_at, companies_ok, jobs_new FROM runs ORDER BY id DESC LIMIT 1")
        return {
            **filters,
            "levels": {lvl: (filters.get("levels") or {}).get(lvl, 0) for lvl in ("fresher", "maybe", "experienced")},
            "snapshot_at": snap[0]["updated_at"] if snap else None,
            "last_run": _decode(last_run[0]) if last_run else None,
            "fit_check": fit_check_enabled(request),
        }

    return app
