# Incidents: what broke and how it was fixed

Newest first. Each entry: what broke, why, the fix, and what now stops it happening again.
Add an entry whenever a run, check or page fails for a reason worth remembering; the reasoning
behind choices stays in `docs/decisions.md`.

## Summary

| Date | What broke | Fix |
|---|---|---|
| 2026-12-08 | 47 of 55 Workday boards failed with HTTP 429 | Pace per Workday cluster; a back-off holds every thread |
| 2026-12-08 | Fetch smoke test ran into its 10-minute limit | One retry; a 429 is reported as throttled |
| 2026-12-08 | AI-trainer gigs from job boards buried HN jobs | Screen gig titles on boards; Source filter |
| 2026-12-08 | "Verify company boards" fails when its only company errors | None yet (see entry) |
| 2026-12-07 | Rippling boards with a locale (`/en-GB/`) not read | Skip the locale part of the link |
| 2026-12-07 | Merge to main showed `startup_failure` | GitHub-side; cancelled and re-ran |
| 2026-12-01 | Publish failed on one dropped Storage upload | Retries in `TextStore` |
| 2026-11-22 | Philips and BCG boards failed on non-ASCII job links | Percent-encode URLs before fetching |
| 2026-11-19 to 21 | Daily run published nothing for three days, silently | Fixed the query; failure alert issue |
| 2026-11-19 | Board report crashed on `KeyError: ai_jobs` | Added `ai_jobs` to the board entry |
| 2026-11-13 | Careers detection stopped at company 179 of 461 | Dropped connections are retried fetch errors |
| 2026-11-13 | IBM's careers site blocks bots | Avature reader removed; IBM left unread |
| 2026-11-13 | Landing hero painted marigold, text off the page | Renamed a clashing CSS class |
| 2026-11-13 | Cisco "8-12 yrs" job labelled fresher | Titles are read for years |
| 2026-11-12 | Bot results overwrote a hand-set board (Intuit) | Results rebase with `-X ours` |
| 2026-11-12 | Clear and Apollo matched other companies' boards | Board accepted only with proof it's theirs |
| 2026-11-12 | People's own profiles in HN threads listed as jobs | Skip job-seeker posts |
| 2026-11-04 | Website backfill matched lookalike domains | Reverted; fixed Microchip by hand |
| 2026-11-03 | Two deploys shipped with sign-in silently off | Deploy fails when the Supabase keys are missing |
| 2026-10-19 | Detection picked wrong boards (Moveworks, YC) | Weekly detection lands as a PR for review |
| 2026-10-07 | Every Gemini call 404'd; the eval reported 100% | Model fallback list; unanswered calls count as failures |
| 2026-10-06 | Workable 429s made runs several times slower | Probe Workable only when guessed |

---

## 2026-12-08: Workday throttled 47 of 55 boards
- **What broke:** since 2026-12-02 Workday answered "slow down" (HTTP 429) about 290 times a run;
  on 2026-12-08, 47 of the 55 Workday boards (NVIDIA, Adobe, Intel, Cisco, HP, ...) failed.
- **Why:** Workday throttles per cluster (`wd1`, `wd5`, `wd3`), across companies. We paced each
  company's host on its own, so up to 8 workers hit one cluster at once, and while one thread
  waited out a 429 the others kept asking.
- **Fix:** every company on a cluster shares one pace (3 s, `pace_key` in `sources/http.py`), and a
  back-off pushes the host's next slot past the wait for every thread. PR #104.
- **Guard:** `tests/test_http.py` (tenants share a cluster pace; a back-off holds other threads).

## 2026-12-08: Fetch smoke test timed out
- **What broke:** the smoke test hit its 10-minute limit on PRs #100 and #102 (twice), spending it
  waiting out Workday and Qualcomm 429s.
- **Why:** four retries with 5–40 s waits on each throttled request; a 429 says nothing about
  whether an adapter still parses its board.
- **Fix:** the smoke test uses one retry and reports a 429 as THROTTLED with a warning, not as a
  broken adapter. Other failures still fail it. PR #104.

## 2026-12-08: Job-board gigs buried the HN jobs
- **What broke:** Himalayas (~1,700 jobs) and Jobicy (~160) filled the list, many "AI trainer",
  annotation, rating and transcription gigs; HN jobs were hard to find.
- **Fix:** `skip_titles` in `config/boards.yaml`, applied only to job boards
  (`sources/board_screen.py`), and a Source filter (company boards, Hacker News, job boards). PR #102.
- **Guard:** `tests/test_jobicy.py`, `tests/test_job_boards.py`, `tests/test_api.py`.

## 2026-12-08: "Verify company boards" fails when there is nothing it can check
- **What broke:** on PR #104 the check failed: its one unverified company, FarEye, answered HTTP 500
  from Darwinbox four times, so the script found "nothing checked" and exited 1.
- **Why:** the check runs on any change to `sources/http.py`; Darwinbox also refuses GitHub's
  runners at times. Not caused by the PR.
- **Fix:** none yet. Option: treat "the only companies to check all errored" as a warning, not a
  failure.

## 2026-12-07: Rippling boards with a locale weren't read
- **What broke:** boards linked as `ats.rippling.com/en-GB/<slug>` gave the slug `en-GB`.
- **Fix:** the pattern skips a locale segment; Saturn's slug corrected. PR #100.

## 2026-12-07: Merge to main showed `startup_failure`
- **What broke:** after merging #100 the workflows showed "An unexpected error has occurred".
- **Why:** a GitHub-side error; nothing in the repo.
- **Fix:** cancelled the stuck queued Deploy and re-ran it with "Run workflow".

## 2026-12-01: One dropped upload stopped the publish
- **What broke:** a scheduled run fetched every board, then failed at "Publish to Supabase" when
  one parallel job-text upload got `RemoteDisconnected`; the publish rolled back, as designed.
- **Fix:** `scripts/text_store.py` retries each request up to 3 times (1, 2, 4 s) on a dropped
  connection or 429/5xx; every request is safe to repeat. Commit 38939bc.

## 2026-11-22: Philips and BCG failed on non-ASCII job links
- **What broke:** their sitemaps list job pages under raw titles (Chinese text, a zero-width space);
  `http.client` sends only ASCII, so every such URL raised and the whole board was reported as a
  parse error.
- **Fix:** `ascii_url()` percent-encodes path, query and fragment as UTF-8 and IDNA-encodes the host
  (commit 2ee9e61). Encoded, not stripped: the sites serve the page at the encoded address.

## 2026-11-19 to 11-21: The daily run published nothing, and nobody noticed
- **What broke:** the daily run (the one that checks board status) crashed on
  `column "company" does not exist` in `open_jobs`, so for three days nothing was published.
- **Fix:** `open_jobs` reads the company name from `companies`; one failed status check no longer
  stops the run (commit 0aa1de0, PR #94).
- **Guard:** a failed "Fetch and publish jobs" run now opens a "Pipeline failing" GitHub issue,
  which emails and notifies the phone; the next passing run closes it (commit e18c8c8).

## 2026-11-19: Board report crashed on `KeyError: ai_jobs`
- **What broke:** the verify report expected every board entry to carry `ai_jobs`; Himalayas' didn't.
- **Fix:** added it to the entry (commit 69f9524).

## 2026-11-13: Careers detection stopped at company 179 of 461
- **What broke:** firstcry.com closed the connection mid-response; `RemoteDisconnected` isn't a
  `URLError`, so it escaped `HttpClient` and ended the run with its results.
- **Fix:** dropped connections are retried and then raised as `FetchError`, costing one company,
  not the run (commit 8240663).

## 2026-11-13: IBM blocks bots
- **What broke:** careers.ibm.com answers with an AWS WAF challenge, a deliberate block.
- **Fix:** IBM stays unread (noted in `companies.yaml`), and the Avature reader, with no other site
  to verify it on, was removed (commit 3e7639d). We don't work around blocks.

## 2026-11-13: Landing hero painted marigold
- **What broke:** the job card's highlighter used a global class `.hl`, the same name as the landing
  hero's section; the hero took its fill and `nowrap`, so text ran off the page.
- **Fix:** renamed to `.mark-sweep` (commit a8f1bf6).

## 2026-11-13: A senior Cisco job labelled fresher
- **What broke:** "Software Engineer (Python, Go, Ansible | 8-12 yrs)": years in the title were never
  read, so a batch line in the text made it fresher. A precision bug, the kind the project forbids.
- **Fix:** titles count for years, except internship/program/contract lengths; SDE III, L5+, Head,
  Snr and Team Leader mean senior. EXTRACT_VERSION 6. Fixture added first.

## 2026-11-12: A bot run overwrote a hand-set board
- **What broke:** a careers-detection run queued since PR 62 started from a commit where Intuit had
  no board, then rebased its results over the newer line with `-X theirs`.
- **Fix:** Intuit restored (64e14e3); detect and verify rebase with `-X ours`, so the branch's newer
  line wins (e848f84).

## 2026-11-12: Boards of other companies with the same name
- **What broke:** Clear (clear.in) got the US company CLEAR's Greenhouse board; Apollo got another
  Apollo's Ashby board. A slug that answers only proves someone took the name.
- **Fix:** a board is accepted only when detection confirmed it, its data mentions the company's
  website, its own name matches, or its slug contains the website's name (61fe24e); the two wrong
  matches undone (864ead4).

## 2026-11-12: Job seekers' profiles listed as HN jobs
- **What broke:** people post their own profile in "Who is hiring?" in the same
  "Name | Role | Place" shape as a company.
- **Fix:** `sources/hn.py` skips posts using the job-seeker template or written about the author with
  nothing an employer would say. Fixtures in `tests/test_hn_source.py`.

## 2026-11-04: Website backfill matched lookalikes
- **What broke:** the first website backfill matched lookalike domains (character.com for
  Character.AI) and followed a redirect to linkedin.com.
- **Fix:** reverted (53cfc07); after a review of 189 matches, the one wrong one (Microchip →
  microchip.ai) fixed by hand (bc8bb8b, e3c87b0).

## 2026-11-03: Sign-in silently off after deploy
- **What broke:** the last two deploys built with an empty Supabase URL and key, so sign-in was off
  with no error.
- **Fix:** the deploy reads them from a repo variable or secret and fails if neither is set (2720d01).

## 2026-10-19: Detection picked wrong boards
- **What broke:** careers detection put Moveworks onto ServiceNow's board and six YC companies onto
  ycombinator.com.
- **Fix:** weekly detection opens a PR, so a person checks each change before it goes live.

## 2026-10-07: Every Gemini call failed, and the eval said 100%
- **What broke:** `gemini-2.5-flash-lite` answered HTTP 404 to this key (retiring 2026-10-20); the
  first eval reported a false 100% because unanswered calls weren't counted as misses.
- **Fix:** try `gemini-3.5-flash-lite`, then `3.1`, then `2.5`, moving on at each 404
  (`GEMINI_MODEL` overrides); failed calls count against the eval.

## 2026-10-06: Workable throttling slowed every run
- **What broke:** Workable answers 429 with `Retry-After: 0`, and probing it for all ~260 companies
  (only 3 use it) made runs several times slower.
- **Fix:** probe Workable only when it's the guessed system; `apply.workable.com` paced at 5 s.

## Patterns worth remembering
- **Throttling is per platform, not per company.** Workday and Workable both throttle across
  tenants; pace them as one host.
- **A silent failure is the expensive kind.** The three-day publishing gap and the empty deploy
  keys both failed without a signal; each now fails loudly.
- **A slug or domain that answers isn't proof.** Boards and websites need evidence they belong to
  the company (website in the data, name match, or a person's review).
- **Bots that commit must not overwrite newer human edits** (`-X ours`).
- **One bad item must cost one item, not the run:** dropped connections, malformed URLs and a
  single failing board are caught where they happen.
