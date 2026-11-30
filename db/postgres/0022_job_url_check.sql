-- Job links must be http(s) (security review L8). The job pane opens `url` in a new tab; a
-- "javascript:" or "data:" link from a third-party feed must never reach it. publish_pg.py drops
-- such jobs before writing; this CHECK is the backstop, the same rule manual_jobs has (0012).
-- NOT VALID: checked on every new write, without scanning or failing on rows already stored.
ALTER TABLE jobs ADD CONSTRAINT jobs_url_http CHECK (url ~* '^https?://') NOT VALID;
