-- The email a posting asks applications to go to (extract/apply_email.py; docs/decisions.md,
-- 2026-12-08). Read from Hacker News "Who is hiring?" posts that say "Email jobs@acme.ai with your
-- GitHub" instead of linking a careers page; the job page then offers "Email to apply". An
-- extracted value like the level, so it lives on the label, with its sentence in evidence->'apply'.
ALTER TABLE job_labels ADD COLUMN apply_email text
  CHECK (apply_email ~* '^[^@\s]+@[^@\s]+\.[a-z]{2,}$' AND char_length(apply_email) <= 254);

-- Rebuilt with the new column at the end (CREATE OR REPLACE VIEW may only append columns).
CREATE OR REPLACE VIEW job_cards WITH (security_invoker = true) AS
SELECT
  j.id, j.source, c.name AS company, j.title, j.url, j.location_raw, j.department, j.employment_type,
  j.posted_at, j.first_seen_at, j.status, j.description_text,
  l.rules_version, l.level, l.level_confidence, l.level_reason, l.yoe_min, l.yoe_max, l.yoe_evidence,
  l.batch_years, l.role_match, l.role_family, l.role_reason, l.location_type, l.countries, l.cities,
  l.eligible, l.visa_sponsorship, l.skills, l.evidence, l.category, l.apply_email
FROM jobs j
JOIN companies c ON c.id = j.company_id
LEFT JOIN job_labels l ON l.job_id = j.id AND l.is_current;
