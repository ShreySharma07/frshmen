"""Row-level security for profiles and resumes (db/postgres/0004_profiles.sql).

The browser talks to Supabase directly (docs/decisions.md, 2026-10-30), so these policies are
the only guard on a person's resume. Every test runs as one of Supabase's request roles, anon or
authenticated, with the JWT claims PostgREST would set, on top of Supabase's default grants
(tests/supabase_stub.py). Shrey's condition for that design: these tests are non-negotiable.
A failure here is a security bug, never a test to loosen.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from psycopg import errors

import supabase_stub

PG = os.environ.get("PG_TEST_URL")
pytestmark = pytest.mark.skipif(not PG, reason="set PG_TEST_URL to a throwaway Postgres database")

ALICE = uuid.UUID("00000000-0000-4000-8000-00000000a11c")
BOB = uuid.UUID("00000000-0000-4000-8000-000000000b0b")
JOB = "greenhouse:acme:1"
# Tables the pipeline owns. Nobody on the Data API may change them.
# Each with a plain column to try an UPDATE on.
PIPELINE_TABLES = {"universities": "name", "companies": "name", "jobs": "title", "job_labels": "level",
                   "runs": "finished_at", "meta": "value", "job_aliases": "job_id"}
DENIED = (errors.InsufficientPrivilege,)  # RLS refusals and missing grants both raise this


@pytest.fixture(scope="module", autouse=True)
def database():
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute(supabase_stub.DROP)
        supabase_stub.install(conn)
        for f in sorted(Path("db/postgres").glob("*.sql")):
            conn.execute(f.read_text())
        conn.execute("INSERT INTO auth.users (id) VALUES (%s), (%s)", (ALICE, BOB))
        cid = conn.execute("INSERT INTO companies (name) VALUES ('Acme') RETURNING id").fetchone()[0]
        conn.execute("INSERT INTO jobs (id, company_id, source, title, url, first_seen_at, content_hash) "
                     "VALUES (%s, %s, 'greenhouse', 'ML Engineer', 'https://x', now(), 'h')", (JOB, cid))
    yield


@pytest.fixture(autouse=True)
def clean():
    """Each test starts with Bob's profile, resume, tracked job, fit check and tailored resume, and nothing of Alice's."""
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM students; DELETE FROM storage.objects")  # cascades to applications, fit_checks
        conn.execute("INSERT INTO students (id, name, resume_path, resume_text) VALUES (%s, 'Bob', %s, 'Bob secret resume')",
                     (BOB, f"{BOB}/resume.pdf"))
        conn.execute("INSERT INTO applications (student_id, job_id, status) VALUES (%s, %s, 'interview')", (BOB, JOB))
        conn.execute("INSERT INTO fit_checks (student_id, job_id, result) VALUES (%s, %s, '{\"fit\": \"strong\"}')", (BOB, JOB))
        conn.execute("INSERT INTO tailored_resumes (student_id, job_id, result) VALUES (%s, %s, '{\"sections\": []}')", (BOB, JOB))
        conn.execute("INSERT INTO storage.objects (bucket_id, name, owner) VALUES ('resumes', %s, %s)",
                     (f"{BOB}/resume.pdf", BOB))
    yield


@contextmanager
def as_role(role: str, uid: uuid.UUID | None = None):
    """A connection that behaves like one PostgREST request: SET ROLE plus the JWT claims."""
    with psycopg.connect(PG) as conn:
        claims = {"role": role, **({"sub": str(uid)} if uid else {})}
        conn.execute("SELECT set_config('request.jwt.claims', %s, true)", (json.dumps(claims),))
        conn.execute(f"SET LOCAL ROLE {role}")
        yield conn
        conn.rollback()


def as_alice():
    return as_role("authenticated", ALICE)


def denied(role_ctx, sql: str, params=()):
    """True when the statement is refused outright (no grant, or an RLS check failed)."""
    with role_ctx as conn:
        try:
            conn.execute(sql, params)
        except DENIED:
            return True
    return False


def rowcount(role_ctx, sql: str, params=()) -> int:
    with role_ctx as conn:
        return conn.execute(sql, params).rowcount


def rows(role_ctx, sql: str, params=()) -> list:
    with role_ctx as conn:
        return conn.execute(sql, params).fetchall()


# --- Whole-database guarantees ---------------------------------------------------------------

def test_every_public_table_has_rls_on():
    # A new table without RLS would be fully readable and writable through Supabase's Data API.
    with psycopg.connect(PG) as conn:
        off = conn.execute("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                           "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relrowsecurity").fetchall()
    assert off == []


def test_every_public_view_runs_as_the_caller():
    # A view runs as its owner unless security_invoker is set, which would skip RLS entirely.
    with psycopg.connect(PG) as conn:
        views = conn.execute("SELECT c.relname, c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                             "WHERE n.nspname = 'public' AND c.relkind IN ('v', 'm')").fetchall()
    assert views, "expected job_cards and current_labels"
    assert all("security_invoker=true" in (opts or []) for _, opts in views), views


# Reviewed exceptions, each acting on the caller's own id only (auth.uid()), with no arguments:
# delete_my_account (0021) deletes the caller's login, and their profile cascades with it.
DEFINER_ALLOWED = {"delete_my_account"}


def test_no_public_function_bypasses_rls():
    # SECURITY DEFINER functions run as their owner, and public functions are callable over RPC.
    # Only the reviewed exceptions above may exist, without arguments and with a fixed search_path.
    with psycopg.connect(PG) as conn:
        definers = conn.execute("SELECT p.proname, p.pronargs, p.proconfig FROM pg_proc p "
                                "JOIN pg_namespace n ON n.oid = p.pronamespace "
                                "WHERE n.nspname = 'public' AND p.prosecdef").fetchall()
    assert {name for name, _, _ in definers} <= DEFINER_ALLOWED
    for name, nargs, config in definers:
        assert nargs == 0 and any(c.startswith("search_path=") for c in config or []), name


# --- Profiles ---------------------------------------------------------------------------------

def test_anon_cannot_see_or_create_profiles():
    assert denied(as_role("anon"), "SELECT * FROM students")
    assert denied(as_role("anon"), "INSERT INTO students (id, name) VALUES (%s, 'x')", (ALICE,))
    assert denied(as_role("anon"), "UPDATE students SET name = 'x'")
    assert denied(as_role("anon"), "DELETE FROM students")


def test_signed_in_user_sees_only_their_own_profile():
    assert rows(as_alice(), "SELECT id FROM students") == []  # Bob's row is invisible
    with as_alice() as conn:
        conn.execute("INSERT INTO students (id, name, yoe, grad_year, target_roles) VALUES (%s, 'Alice', 0, 2026, '{ai_ml}')", (ALICE,))
        assert [r[0] for r in conn.execute("SELECT id FROM students").fetchall()] == [ALICE]
        conn.commit()
    assert rows(as_alice(), "SELECT name, grad_year, target_roles FROM students") == [("Alice", 2026, ["ai_ml"])]


def test_cannot_create_a_profile_for_someone_else():
    assert denied(as_alice(), "INSERT INTO students (id, name) VALUES (%s, 'Mallory')", (BOB,))
    assert denied(as_alice(), "INSERT INTO students (id, name) VALUES (%s, 'Ghost')", (uuid.uuid4(),))


def test_cannot_read_change_or_delete_someone_elses_profile():
    assert rows(as_alice(), "SELECT resume_text FROM students WHERE id = %s", (BOB,)) == []
    assert rowcount(as_alice(), "UPDATE students SET name = 'pwned' WHERE id = %s", (BOB,)) == 0
    assert rowcount(as_alice(), "DELETE FROM students WHERE id = %s", (BOB,)) == 0
    assert denied(as_alice(), "TRUNCATE students")
    with psycopg.connect(PG) as conn:  # as the owner: Bob's row is untouched
        assert conn.execute("SELECT name, resume_text FROM students WHERE id = %s", (BOB,)).fetchone() == ("Bob", "Bob secret resume")


def test_cannot_take_over_a_profile_by_changing_ids_or_server_columns():
    with as_alice() as conn:
        conn.execute("INSERT INTO students (id, name) VALUES (%s, 'Alice')", (ALICE,))
        conn.commit()
    assert denied(as_alice(), "UPDATE students SET id = %s WHERE id = %s", (BOB, ALICE))
    assert denied(as_alice(), "UPDATE students SET created_at = now() - interval '9 years'")
    assert denied(as_alice(), "UPDATE students SET updated_at = now()")


def test_cannot_point_a_profile_at_someone_elses_resume():
    bob_file = f"{BOB}/resume.pdf"
    assert denied(as_alice(), "INSERT INTO students (id, name, resume_path) VALUES (%s, 'Alice', %s)", (ALICE, bob_file))
    with as_alice() as conn:
        conn.execute("INSERT INTO students (id, name, resume_path) VALUES (%s, 'Alice', %s)", (ALICE, f"{ALICE}/resume.pdf"))
        conn.commit()
    assert denied(as_alice(), "UPDATE students SET resume_path = %s", (bob_file,))
    assert denied(as_alice(), "UPDATE students SET resume_path = %s", (f"{ALICE}/../{BOB}/resume.pdf",))


def test_profile_values_are_checked():
    for sql, params in [
        ("INSERT INTO students (id, name, target_roles) VALUES (%s, 'A', '{admin}')", (ALICE,)),
        ("INSERT INTO students (id, name) VALUES (%s, '   ')", (ALICE,)),
        ("INSERT INTO students (id, name, yoe) VALUES (%s, 'A', -1)", (ALICE,)),
        ("INSERT INTO students (id, name, resume_text) VALUES (%s, 'A', repeat('x', 60001))", (ALICE,)),
    ]:
        with as_alice() as conn, pytest.raises(errors.CheckViolation):
            conn.execute(sql, params)


def test_updated_at_moves_on_every_save():
    with as_alice() as conn:
        conn.execute("INSERT INTO students (id, name) VALUES (%s, 'Alice')", (ALICE,))
        conn.commit()
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("UPDATE students SET updated_at = now() - interval '1 day' WHERE id = %s", (ALICE,))
    with as_alice() as conn:
        conn.execute("UPDATE students SET yoe = 1")
        assert conn.execute("SELECT updated_at > now() - interval '1 minute' FROM students").fetchone() == (True,)


# --- Resume files -----------------------------------------------------------------------------

def upload(role_ctx, name: str, bucket: str = "resumes"):
    return denied(role_ctx, "INSERT INTO storage.objects (bucket_id, name, owner) VALUES (%s, %s, %s)", (bucket, name, ALICE))


def test_resume_bucket_is_private_pdf_only_and_small():
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT public, file_size_limit, allowed_mime_types FROM storage.buckets WHERE id = 'resumes'"
                            ).fetchone() == (False, 5 * 1024 * 1024, ["application/pdf"])


def test_anon_cannot_list_read_or_upload_resumes():
    assert rows(as_role("anon"), "SELECT name FROM storage.objects") == []
    assert upload(as_role("anon"), f"{ALICE}/resume.pdf")


def test_user_can_upload_and_replace_only_their_own_resume():
    with as_alice() as conn:
        conn.execute("INSERT INTO storage.objects (bucket_id, name, owner) VALUES ('resumes', %s, %s)", (f"{ALICE}/resume.pdf", ALICE))
        assert conn.execute("UPDATE storage.objects SET metadata = '{}' WHERE name = %s", (f"{ALICE}/resume.pdf",)).rowcount == 1
        conn.commit()
    assert rows(as_alice(), "SELECT name FROM storage.objects") == [(f"{ALICE}/resume.pdf",)]


def test_cannot_upload_outside_your_one_resume_path():
    assert upload(as_alice(), f"{BOB}/resume.pdf")
    assert upload(as_alice(), f"{ALICE}/other.pdf")
    assert upload(as_alice(), f"{ALICE}/resume.pdf/../../{BOB}/resume.pdf")
    assert upload(as_alice(), "resume.pdf")
    assert upload(as_alice(), f"{ALICE}/resume.pdf", bucket="avatars")


def test_cannot_read_replace_move_or_delete_someone_elses_resume():
    bob_file = f"{BOB}/resume.pdf"
    assert rows(as_alice(), "SELECT name FROM storage.objects") == []
    assert rowcount(as_alice(), "UPDATE storage.objects SET owner = %s WHERE name = %s", (ALICE, bob_file)) == 0
    assert rowcount(as_alice(), "DELETE FROM storage.objects WHERE name = %s", (bob_file,)) == 0
    with as_alice() as conn:
        conn.execute("INSERT INTO storage.objects (bucket_id, name, owner) VALUES ('resumes', %s, %s)", (f"{ALICE}/resume.pdf", ALICE))
        conn.commit()
    # Moving your own file to any other path fails the update's check.
    for target in (bob_file, f"{ALICE}/copy.pdf", f"{uuid.uuid4()}/resume.pdf"):
        assert denied(as_alice(), "UPDATE storage.objects SET name = %s WHERE name = %s", (target, f"{ALICE}/resume.pdf"))
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT owner FROM storage.objects WHERE name = %s", (bob_file,)).fetchone() == (BOB,)


# --- The pipeline's tables --------------------------------------------------------------------

@pytest.mark.parametrize("role", ["anon", "authenticated"])
@pytest.mark.parametrize("table", PIPELINE_TABLES)
def test_data_api_cannot_change_pipeline_tables(role, table):
    uid = ALICE if role == "authenticated" else None
    col = PIPELINE_TABLES[table]
    assert denied(as_role(role, uid), f"DELETE FROM {table}")
    assert denied(as_role(role, uid), f"UPDATE {table} SET {col} = {col}")
    assert denied(as_role(role, uid), f"TRUNCATE {table}")


@pytest.mark.parametrize("table", ["runs", "meta", "job_aliases"])
def test_pipeline_bookkeeping_is_not_readable(table):
    assert denied(as_role("anon"), f"SELECT * FROM {table}")


def test_public_job_data_stays_readable():
    assert rows(as_role("anon"), "SELECT count(*) FROM job_cards") == [(1,)]


# --- Tracker (applications) -------------------------------------------------------------------

def alice_with_profile():
    with as_alice() as conn:
        conn.execute("INSERT INTO students (id, name) VALUES (%s, 'Alice')", (ALICE,))
        conn.commit()


def test_user_tracks_their_own_jobs():
    alice_with_profile()
    with as_alice() as conn:
        conn.execute("INSERT INTO applications (student_id, job_id) VALUES (%s, %s)", (ALICE, JOB))
        assert conn.execute("SELECT status, applied_at FROM applications").fetchone() == ("saved", None)
        conn.execute("UPDATE applications SET status = 'applied'")
        status, applied_at = conn.execute("SELECT status, applied_at FROM applications").fetchone()
        assert status == "applied" and applied_at is not None  # stamped when it first leaves "saved"
        conn.execute("DELETE FROM applications")
        assert conn.execute("SELECT count(*) FROM applications").fetchone() == (0,)


def test_cannot_see_add_move_or_remove_someone_elses_tracked_jobs():
    alice_with_profile()
    assert rows(as_alice(), "SELECT * FROM applications") == []  # Bob's row is invisible
    assert denied(as_alice(), "INSERT INTO applications (student_id, job_id) VALUES (%s, %s)", (BOB, JOB))
    assert rowcount(as_alice(), "UPDATE applications SET status = 'rejected' WHERE student_id = %s", (BOB,)) == 0
    assert rowcount(as_alice(), "DELETE FROM applications WHERE student_id = %s", (BOB,)) == 0
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT status FROM applications WHERE student_id = %s", (BOB,)).fetchone() == ("interview",)


def test_cannot_hand_a_tracked_job_to_someone_else_or_forge_its_dates():
    alice_with_profile()
    with as_alice() as conn:
        conn.execute("INSERT INTO applications (student_id, job_id) VALUES (%s, %s)", (ALICE, JOB))
        conn.commit()
    assert denied(as_alice(), "UPDATE applications SET student_id = %s", (BOB,))
    assert denied(as_alice(), "UPDATE applications SET applied_at = now() - interval '1 year'")
    assert denied(as_alice(), "INSERT INTO applications (student_id, job_id, created_at) VALUES (%s, %s, now())", (ALICE, JOB))
    with as_alice() as conn, pytest.raises(errors.CheckViolation):
        conn.execute("UPDATE applications SET status = 'hired'")


def test_anon_cannot_touch_the_tracker():
    assert denied(as_role("anon"), "SELECT * FROM applications")
    assert denied(as_role("anon"), "INSERT INTO applications (student_id, job_id) VALUES (%s, %s)", (BOB, JOB))


# --- Fit checks -------------------------------------------------------------------------------

def test_user_reads_only_their_own_fit_checks():
    alice_with_profile()
    assert rows(as_alice(), "SELECT * FROM fit_checks") == []  # Bob's verdict is invisible
    with psycopg.connect(PG, autocommit=True) as conn:  # as the API writes it
        conn.execute("INSERT INTO fit_checks (student_id, job_id, result) VALUES (%s, %s, '{}')", (ALICE, JOB))
    assert len(rows(as_alice(), "SELECT * FROM fit_checks")) == 1


def test_nobody_on_the_data_api_can_write_fit_checks():
    # The 5-a-day cap lives in the API; a direct insert or delete would let anyone get around it.
    alice_with_profile()
    for role, uid in (("authenticated", ALICE), ("anon", None)):
        assert denied(as_role(role, uid), "INSERT INTO fit_checks (student_id, job_id, result) VALUES (%s, %s, '{}')", (ALICE, JOB))
        assert denied(as_role(role, uid), "DELETE FROM fit_checks")
        assert denied(as_role(role, uid), "UPDATE fit_checks SET result = '{}'")
    assert denied(as_role("anon"), "SELECT * FROM fit_checks")


def test_deleting_a_profile_removes_its_tracker_and_fit_checks():
    alice_with_profile()
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO applications (student_id, job_id) VALUES (%s, %s)", (ALICE, JOB))
        conn.execute("INSERT INTO fit_checks (student_id, job_id, result) VALUES (%s, %s, '{}')", (ALICE, JOB))
        conn.execute("INSERT INTO tailored_resumes (student_id, job_id, result) VALUES (%s, %s, '{}')", (ALICE, JOB))
    with as_alice() as conn:
        conn.execute("DELETE FROM students WHERE id = %s", (ALICE,))
        conn.commit()
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT count(*) FROM applications WHERE student_id = %s", (ALICE,)).fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM fit_checks WHERE student_id = %s", (ALICE,)).fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM tailored_resumes WHERE student_id = %s", (ALICE,)).fetchone() == (0,)


# --- Tailored resumes -------------------------------------------------------------------------

def test_user_reads_only_their_own_tailored_resumes():
    alice_with_profile()
    assert rows(as_alice(), "SELECT * FROM tailored_resumes") == []  # Bob's is invisible
    with psycopg.connect(PG, autocommit=True) as conn:  # as the API writes it
        conn.execute("INSERT INTO tailored_resumes (student_id, job_id, result) VALUES (%s, %s, '{}')", (ALICE, JOB))
    assert len(rows(as_alice(), "SELECT * FROM tailored_resumes")) == 1


def test_nobody_on_the_data_api_can_write_tailored_resumes():
    # The 2-a-day cap and the no-new-claims check live in the API; a direct write would skip both.
    alice_with_profile()
    for role, uid in (("authenticated", ALICE), ("anon", None)):
        assert denied(as_role(role, uid), "INSERT INTO tailored_resumes (student_id, job_id, result) VALUES (%s, %s, '{}')", (ALICE, JOB))
        assert denied(as_role(role, uid), "UPDATE tailored_resumes SET result = '{}'")
        assert denied(as_role(role, uid), "DELETE FROM tailored_resumes")
    assert denied(as_role("anon"), "SELECT * FROM tailored_resumes")


def test_weekly_goal_is_the_users_own_and_checked():
    alice_with_profile()
    with as_alice() as conn:
        conn.execute("UPDATE students SET weekly_goal = 8")
        assert conn.execute("SELECT weekly_goal FROM students").fetchone() == (8,)
        conn.commit()
    assert rowcount(as_alice(), "UPDATE students SET weekly_goal = 9 WHERE id = %s", (BOB,)) == 0
    with as_alice() as conn, pytest.raises(errors.CheckViolation):
        conn.execute("UPDATE students SET weekly_goal = 0")


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_admins_table_is_invisible_to_the_data_api(role):
    # Being an admin opens /api/admin; nobody may read the list or add themselves to it.
    ctx = (lambda: as_alice()) if role == "authenticated" else (lambda: as_role("anon"))
    assert denied(ctx(), "SELECT * FROM admins")
    assert denied(ctx(), "INSERT INTO admins (user_id) VALUES (%s)", (ALICE,))


@pytest.mark.parametrize("table", ["contacts", "contact_reveals", "usage_events"])
@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_contact_lists_are_invisible_to_the_data_api(role, table):
    # Personal data: only the API reads it, one email at a time, never the browser directly.
    ctx = (lambda: as_alice()) if role == "authenticated" else (lambda: as_role("anon"))
    assert denied(ctx(), f"SELECT * FROM {table}")


# --- LinkedIn connections (0015): the person's own export, written from the browser -----------

def bob_connection():
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO connections (student_id, name, company) VALUES (%s, 'Bob friend', 'Acme')", (BOB,))


def alice_profile():
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO students (id, name) VALUES (%s, 'Alice')", (ALICE,))


def test_anon_cannot_touch_connections():
    bob_connection()
    assert denied(as_role("anon"), "SELECT * FROM connections")
    assert denied(as_role("anon"), "INSERT INTO connections (name) VALUES ('x')")
    assert denied(as_role("anon"), "DELETE FROM connections")


def test_user_reads_adds_and_deletes_only_their_own_connections():
    bob_connection()
    alice_profile()
    assert rows(as_alice(), "SELECT * FROM connections") == []  # Bob's are invisible
    with as_alice() as conn:
        # student_id isn't granted: it comes from the signed-in user.
        conn.execute("INSERT INTO connections (name, company, linkedin) VALUES ('Kiran', 'Razorpay', 'https://www.linkedin.com/in/kiran')")
        assert conn.execute("SELECT student_id FROM connections").fetchall() == [(ALICE,)]
    assert rowcount(as_alice(), "DELETE FROM connections") == 0  # nothing of hers was committed, Bob's untouched
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT COUNT(*) FROM connections WHERE student_id = %s", (BOB,)).fetchone()[0] == 1


def test_user_cannot_file_connections_under_someone_else_or_edit_them():
    bob_connection()
    alice_profile()
    assert denied(as_alice(), "INSERT INTO connections (student_id, name) VALUES (%s, 'x')", (BOB,))
    assert denied(as_alice(), "INSERT INTO connections (student_id, name) VALUES (%s, 'x')", (ALICE,))
    assert denied(as_alice(), "UPDATE connections SET name = 'x'")


def test_connections_need_a_linkedin_link_and_stop_at_5000():
    alice_profile()
    with as_alice() as conn, pytest.raises(errors.CheckViolation):
        conn.execute("INSERT INTO connections (name, linkedin) VALUES ('x', 'https://evil.example/in/x')")
    with as_alice() as conn, pytest.raises(errors.CheckViolation):
        conn.execute("INSERT INTO connections (name) SELECT 'p' || n FROM generate_series(1, 5001) n")
    with as_alice() as conn:
        conn.execute("INSERT INTO connections (name) SELECT 'p' || n FROM generate_series(1, 5000) n")


def test_deleting_a_profile_removes_its_connections():
    bob_connection()
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM students WHERE id = %s", (BOB,))
        assert conn.execute("SELECT COUNT(*) FROM connections").fetchone()[0] == 0


# --- Profile categories (0016): any of the 14 job categories -------------------------------------

def test_profile_takes_any_job_category_and_nothing_else():
    import yaml
    keys = [c["key"] for c in yaml.safe_load(Path("config/role_families.yaml").read_text())["categories"]]
    sql = Path("db/postgres/0016_profile_categories.sql").read_text()
    assert all(f"'{k}'" in sql for k in keys), "the migration's list must match config/role_families.yaml"
    with as_alice() as conn:
        conn.execute("INSERT INTO students (id, name, target_roles) VALUES (%s, 'Alice', %s)", (ALICE, keys))
        assert conn.execute("SELECT cardinality(target_roles) FROM students WHERE id = %s", (ALICE,)).fetchone() == (14,)
    with as_alice() as conn, pytest.raises(errors.CheckViolation):
        conn.execute("INSERT INTO students (id, name, target_roles) VALUES (%s, 'Alice', '{frontend,astronaut}')", (ALICE,))


# --- Saved agent chats (0017) -----------------------------------------------------------------

def chat_rows(uid, n=1, days_old=0):
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO agent_chats (student_id, title, turns, updated_at) "
                     "SELECT %s, 'chat ' || g, '[]', now() - make_interval(days => %s) - make_interval(mins => g) "
                     "FROM generate_series(1, %s) g", (uid, days_old, n))


def test_anon_cannot_touch_chats():
    chat_rows(BOB)
    assert denied(as_role("anon"), "SELECT * FROM agent_chats")
    assert denied(as_role("anon"), "INSERT INTO agent_chats (title, turns) VALUES ('x', '[]')")


def test_user_sees_and_changes_only_their_own_chats():
    chat_rows(BOB)
    alice_profile()
    assert rows(as_alice(), "SELECT * FROM agent_chats") == []
    assert rowcount(as_alice(), "UPDATE agent_chats SET title = 'mine now'") == 0
    assert rowcount(as_alice(), "DELETE FROM agent_chats") == 0
    with as_alice() as conn:
        conn.execute("INSERT INTO agent_chats (title, turns) VALUES ('Hi', '[{\"role\": \"user\", \"text\": \"hi\"}]')")
        assert conn.execute("SELECT student_id FROM agent_chats").fetchall() == [(ALICE,)]
    assert denied(as_alice(), "INSERT INTO agent_chats (student_id, title, turns) VALUES (%s, 'x', '[]')", (BOB,))
    assert denied(as_alice(), "UPDATE agent_chats SET student_id = %s", (BOB,))


def test_a_chat_cannot_keep_a_revealed_email():
    alice_profile()
    with as_alice() as conn, pytest.raises(errors.CheckViolation):
        conn.execute("""INSERT INTO agent_chats (title, turns) VALUES ('x', '[{"role": "model", "text": "",
                        "cards": [{"type": "draft", "to": "ana@pinecone.io"}]}]')""")
    with as_alice() as conn:
        conn.execute("""INSERT INTO agent_chats (title, turns) VALUES ('x', '[{"role": "model", "text": "",
                        "cards": [{"type": "draft", "to": null}]}]')""")


def test_chats_keep_the_last_30_and_15_days():
    alice_profile()
    chat_rows(ALICE, n=3, days_old=16)  # past 15 days
    chat_rows(ALICE, n=30)
    with as_alice() as conn:
        conn.execute("INSERT INTO agent_chats (title, turns) VALUES ('newest', '[]')")
        conn.commit()
    with psycopg.connect(PG) as conn:
        titles = [r[0] for r in conn.execute("SELECT title FROM agent_chats WHERE student_id = %s ORDER BY updated_at DESC", (ALICE,))]
    assert len(titles) == 30 and titles[0] == "newest" and "chat 30" not in titles


def test_resume_doc_is_the_users_own_and_bounded():
    alice_with_profile()
    with as_alice() as conn:
        conn.execute("""UPDATE students SET resume_doc = '{"name": "Alice", "sections": []}'""")
        assert conn.execute("SELECT resume_doc->>'name' FROM students").fetchone() == ("Alice",)
        conn.commit()
    assert rowcount(as_alice(), """UPDATE students SET resume_doc = '{}' WHERE id = %s""", (BOB,)) == 0
    with as_alice() as conn, pytest.raises(errors.CheckViolation):
        conn.execute("""UPDATE students SET resume_doc = '[]'""")
    with as_alice() as conn, pytest.raises(errors.CheckViolation):
        conn.execute("UPDATE students SET resume_doc = jsonb_build_object('x', repeat(md5(random()::text), 8000))")


def test_delete_my_account_removes_only_the_callers_login_and_profile():
    alice_with_profile()
    with as_alice() as conn:
        conn.execute("SELECT delete_my_account()")
        conn.commit()
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT count(*) FROM auth.users WHERE id = %s", (ALICE,)).fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM students WHERE id = %s", (ALICE,)).fetchone() == (0,)
        # Bob, and everything of his, is untouched.
        assert conn.execute("SELECT count(*) FROM auth.users WHERE id = %s", (BOB,)).fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM tailored_resumes WHERE student_id = %s", (BOB,)).fetchone() == (1,)


def test_delete_my_account_needs_a_signed_in_caller():
    assert denied(as_role("anon"), "SELECT delete_my_account()")
    with as_role("authenticated") as conn, pytest.raises(errors.InsufficientPrivilege):
        conn.execute("SELECT delete_my_account()")  # no user id in the token


# --- Premium (db/postgres/0023_billing.sql; docs/strategy/premium/plan.md) ------------------

def subscription(uid, status, ends_in_days=10, sub_id="sub_1"):
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO subscriptions (user_id, razorpay_subscription_id, plan, status, current_end) "
                     "VALUES (%s, %s, 'monthly', %s, now() + make_interval(days => %s))", (uid, sub_id, status, ends_in_days))


@pytest.fixture
def no_billing():
    with psycopg.connect(PG, autocommit=True) as conn:
        # test_delete_my_account... removes Alice's login for good; these tests need both people.
        conn.execute("INSERT INTO auth.users (id) VALUES (%s), (%s) ON CONFLICT DO NOTHING", (ALICE, BOB))
        conn.execute("DELETE FROM subscriptions; DELETE FROM premium_grants; DELETE FROM billing_events")
    yield
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("DELETE FROM subscriptions; DELETE FROM premium_grants; DELETE FROM billing_events")


def test_user_reads_only_their_own_subscription(no_billing):
    subscription(BOB, "active")
    assert rows(as_alice(), "SELECT id FROM subscriptions") == []
    assert len(rows(as_role("authenticated", BOB), "SELECT id FROM subscriptions")) == 1
    assert denied(as_role("anon"), "SELECT id FROM subscriptions")


@pytest.mark.parametrize("sql", [
    "INSERT INTO subscriptions (user_id, razorpay_subscription_id, plan, status) VALUES ('{me}', 'sub_x', 'monthly', 'active')",
    "UPDATE subscriptions SET status = 'active', current_end = now() + interval '10 years'",
    "DELETE FROM subscriptions",
])
def test_nobody_on_the_data_api_can_write_subscriptions(no_billing, sql):
    # Premium is decided on the server; a person granting themselves a subscription row must fail.
    subscription(ALICE, "halted")
    assert denied(as_alice(), sql.format(me=ALICE))


@pytest.mark.parametrize("role", ["anon", "authenticated"])
@pytest.mark.parametrize("table", ["billing_events", "premium_grants"])
def test_billing_events_and_grants_are_invisible_to_the_data_api(no_billing, role, table):
    ctx = (lambda: as_role(role, ALICE if role == "authenticated" else None))
    assert denied(ctx(), f"SELECT * FROM {table}")
    assert denied(ctx(), f"DELETE FROM {table}")


@pytest.mark.parametrize("status,ends_in_days,premium", [
    ("created", 10, False),        # checkout never finished
    ("authenticated", 10, True),
    ("active", 10, True),
    ("pending", 10, True),         # renewal failing: until the end of the paid period, no grace days
    ("pending", -1, False),
    ("cancelled", 10, True),       # cancelled: keeps the period paid for
    ("cancelled", -1, False),
    ("halted", 10, False),
    ("completed", 10, False),
    ("expired", 10, False),
])
def test_is_premium_follows_the_plan_table(no_billing, status, ends_in_days, premium):
    subscription(ALICE, status, ends_in_days)
    with psycopg.connect(PG) as conn:
        assert conn.execute("SELECT is_premium(%s)", (ALICE,)).fetchone()[0] is premium


def test_an_unexpired_grant_makes_premium(no_billing):
    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("INSERT INTO premium_grants (user_id, until, reason) VALUES (%s, now() + interval '1 day', 'beta')", (ALICE,))
        conn.execute("INSERT INTO premium_grants (user_id, until, reason) VALUES (%s, now() - interval '1 day', 'old')", (BOB,))
        assert conn.execute("SELECT is_premium(%s), is_premium(%s)", (ALICE, BOB)).fetchone() == (True, False)


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_is_premium_is_not_callable_from_the_data_api(role):
    assert denied(as_role(role, ALICE if role == "authenticated" else None), "SELECT is_premium(%s)", (ALICE,))


@pytest.mark.parametrize("status,refused", [("active", True), ("pending", True), ("authenticated", True),
                                            ("cancelled", False), ("halted", False)])
def test_account_with_a_live_subscription_cannot_be_deleted(no_billing, status, refused):
    # Edge case 17: cancel on Razorpay first, or they keep being charged for an account that's gone.
    subscription(ALICE, status)
    with as_alice() as conn:
        if refused:
            with pytest.raises(errors.RaiseException, match="cancel Premium"):
                conn.execute("SELECT delete_my_account()")
        else:
            conn.execute("SELECT delete_my_account()")
            conn.commit()
    if not refused:
        with psycopg.connect(PG) as conn:  # the fixture puts Alice back for the next test
            assert conn.execute("SELECT count(*) FROM auth.users WHERE id = %s", (ALICE,)).fetchone() == (0,)
