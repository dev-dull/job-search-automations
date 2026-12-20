# job-store

Flask + SQLite backend for the Job Board stack. Serves the inbox UI, runs server-side scoring against Anthropic, holds the `jobs` / `outcomes` / `company_targets` / `settings` tables, and provides the HTTP endpoints the poller and firefox-plugin both call.

The poller (`poller.py`) is a standalone HTTP client of the backend (it shares only the `adapters` package). The high-priority branch tool (`branch_high_priority.py`) lives in this same Python package because it imports the backend's `db`, `ranking`, and `urls` modules directly.

## What it does

- **Stores** every discovered job in `jobs.db` (SQLite). Dedupe by `dedupe_key` so the same posting reached via different URL shapes (Greenhouse embed wrapper vs `boards.greenhouse.io` direct) collapses to one row.
- **Scores** server-side. Both the plugin and the poller POST a description with no `fit_score`; this service calls Anthropic with the resume (any text format — read verbatim) and the prompt, persists the analysis, returns the score.
- **Ranks** on read with `fit_score * age_decay(posted_at) * platform_factor(ats)`. Recomputed every request so stale rows naturally drift down without needing a manual rerank pass.
- **Triages** via the UI at `/`: ranked list, status filters, apply/dismiss/outcome buttons, cleanup-stale button, re-rank-all button.
- **Manages targets** via `/companies`: company_targets CRUD with per-company deny lists, last_polled timestamps, and an auto-resolve probe for wrapper pages that embed a supported ATS.

## Files

| File | Role |
|---|---|
| `app.py` | Flask routes, `detect_ats()`, `probe_embedded_ats()`, the inbox/companies views, cleanup |
| `db.py` | Schema (`jobs`, `outcomes`, `company_targets`, `settings`), upsert/list helpers |
| `ranking.py` | Pure functions for `age_decay`, `platform_factor`, `compute_rank_score` |
| `urls.py` | `canonicalize_url` (storage-canonical) and `compute_dedupe_key` (gh:N, ashby:N, etc.) |
| `anthropic_client.py` | Resume loading, scoring prompt and schema, the Anthropic API call |
| `poller.py` | Targeted-company poller CLI (see below) |
| `branch_high_priority.py` | Bulk-creates branches in the resume repo for jobs above a fit/rank threshold |
| `csv_import.py` | One-shot CLI to seed `outcomes` from a historical job-hunt CSV |
| `adapters/{greenhouse,ashby,icims,lever,rippling,workday}.py` | Per-ATS `list_jobs(identifier) -> [job, …]` |
| `templates/index.html` `templates/companies.html` `static/style.css` | Inbox + companies UI |
| `requirements.txt` | `flask` + `anthropic` |

## Setup

```bash
cd job-board/job-store
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...
export RESUME_PATH=~/wip/resume/resume_details.yaml
flask --app app run --port 5000
```

Open `http://127.0.0.1:5000/`. The DB is created on first run; `jobs.db` is gitignored.

Optional seeding step (historical platform-success stats so the smoothing prior isn't doing all the work):

```bash
.venv/bin/python csv_import.py path/to/your/job-hunt-outcomes.csv
```

Only rows flagged `Applied=TRUE` are imported.

## Running the poller

```bash
.venv/bin/python poller.py --show-locations       # print the location allowlist/denylist
.venv/bin/python poller.py --target 5 --dry-run   # preview a single target
.venv/bin/python poller.py                        # poll all targets
.venv/bin/python poller.py --set-locations "United States,USA,US-,Remote,Americas"
```

The poller is a **pure HTTP client** of job-store — it holds no DB access. It reads targets (`/companies.json`), existing URLs (`/jobs/urls`), and location settings (`/settings/locations`) over HTTP, walks each adapter's full response, skips already-seen postings (matched by dedupe key, so plugin-discovered URL variants count — #71), filters by deny list and location, lazy-fetches descriptions, POSTs survivors to `/jobs/score`, and stamps `last_polled` via `/companies/<id>/polled`. This lets it run anywhere with network reach to the backend (e.g. the Helm chart's CronJob).

The backend URL comes from `--backend` or the `JOB_STORE_URL` env var (default `http://127.0.0.1:5000`). `--max-new N` caps per-target spend on first polls of big tenants.

## HTTP API

### `POST /jobs/score`

At most `SCORING_CONCURRENCY` (default 2) scoring calls run at once, whoever sends them, so slow scoring can't take all of gunicorn's request threads from the inbox and its health probes. Over the cap: 429 with `"busy": true, "scored": false`, nothing spent.

Every 409 says whether this request paid for a scoring call (`"scored": true|false`). Scores one posting at a time across every producer, keyed by dedupe key (so two postings sharing a truncated Ashby/Lever/Rippling key also wait on each other, at no cost): a POST for a posting that's being scored right now gets 409 with `"in_flight": true, "scored": false` (check `GET /jobs/score` shortly), instead of paying again. The job-store runs as one process, so this holds for the poller, plugin, overnight agent and MCP server alike.

A request sent with `"strict": true` (the MCP server sends it) carries only `url` (and optionally `discovered_by`); any other field, `description` and `force` included, gets 422. The job-store reads the listing from the ATS itself (`adapters/*.fetch_posting`: one request per submission) and scores that, so the stored text and the score never come from the submitter. The URL must be an `https://` posting on an ATS the job-store can read (Greenhouse, Lever, Ashby, Workday, iCIMS, Rippling), on that ATS's own host: anything else gets 422, so a strict submitter can't choose what the job-store fetches, and a page on another host that carries a posting id (`gh_jid`, `ashby_jid`) can't occupy a real listing's key. The fetch happens only once the request holds a scoring slot (so fetches count against `SCORING_CONCURRENCY`), and only one ATS fetch runs at a time. The posting the ATS returned must be the one the URL's dedupe key names (a URL whose path and `gh_jid`/`ashby_jid` disagree gets 422). A posting the ATS says doesn't exist (404/410, Workday's "removed", an Ashby board that lists other postings but not this one) gets 422 with `gone: true`; a fetch that fails any other way (refused, rate-limited, timed out, no posting data on the page) gets 502. Neither stores anything, and every strict refusal says `"scored": false` (plus `"fetched": true` once the ATS was asked). A posting the board already holds is answered from the cache without fetching. Precomputed-score writes take the same per-posting claim as scoring.

Refuses (409, before any scoring) a URL whose dedupe key belongs only to a different posting, or that only partly identifies one (an 8-character `ashby_jid` is never assumed to be the stored posting): Ashby, Lever and Rippling keys keep only 8 hex digits of the posting UUID, so two postings can share one, and the new posting would otherwise be merged into the other's row.

Called by the plugin (extract-and-post) and the poller (after filtering). Body:

```json
{
  "url": "https://boards.greenhouse.io/...",
  "title": "Senior DevOps Engineer",
  "description": "About the role...",
  "ats_platform": "greenhouse",
  "discovered_by": "plugin"
}
```

Backend canonicalizes the URL, dedupes via `dedupe_key`, calls Anthropic if the row is new (or `force: true` is set), persists `analysis_json`, returns `{id, fit_score, company, analysis, rank_score, status}`. Legacy callers that already have a `fit_score` and `analysis` skip the Anthropic step.

### `GET /jobs/score?url=<encoded>`

Read-only lookup. Returns the existing score for a URL without spending another Anthropic call. Used by the plugin's toolbar-badge updater.

### `GET /jobs?status={open|applied|closed|all}`

JSON list of jobs in the named view, with live-recomputed ranks, best first. Optional filters (none means every matching row, as before):

- `gated=0|1` — only postings that passed every hard gate (`0`) or only floored ones (`1`)
- `since=24h|7d|<ISO date>` — only postings discovered since then (UTC)
- `limit=1..500` — applied after the rank sort, so it keeps the best rows

### `GET /jobs/<id>`

One job, decorated like a `GET /jobs` row, including its outcome fields.

### `GET /jobs/seen?url=<encoded>`

Whether the board already holds this posting, matched by dedupe key (computed server-side, so URL variants and tracking params still match). Returns `{url, dedupe_key, seen, id, row_url, status, scored, ambiguous, candidates}` (`row_url` is the matched row's stored URL). When several rows share the key, `id` is the exact posting (same stored URL, else the same posting UUID); if that still leaves more than one, `ambiguous` is true and `candidates` lists them. `seen` with `id: null` means the key is known but every row with it is a different posting. Never scores.

### `POST /jobs/<id>/{apply,dismiss,outcome}`

Form-encoded. `apply` records the resume-repo branch name; `dismiss` closes the row; `outcome` records `referral`, `callback`, `callback_at`, `ghosted`, `rejected`, `offer`, `notes`. Marking `rejected` also auto-closes the row.

**Scripts and other non-browser callers must send `Accept: application/json`.** They get `{"id", "status"}`, a 404 for an unknown id, and a 4xx with a JSON `error` for anything refused, instead of a redirect that looks the same whether or not anything was saved.

**`outcome` changed in this release.** Without `Accept: application/json`, the route now saves only forms rendered by the current inbox (they carry `shown_*` fields), and only the fields the user changed. Any other form post, including a script that sends every field the way the old contract described, saves **nothing** and is redirected to the inbox with `stale_form=1`. Callers that relied on the old full-replace behaviour should switch to the JSON form below.

With `Accept: application/json`:

- `outcome` **patches**: only the fields sent change (`1`/`0` for the flags, text for `callback_at`/`notes`), in one statement, so a concurrent update to another field isn't erased.
- `expected_url` (optional, any URL form of the posting): if it doesn't resolve to the row's dedupe key, the write is refused with 409. SQLite can give a deleted row's id to a new posting, so a caller that picked the id earlier can be sure it still means the same posting. Ashby, Lever and Rippling keys keep only the first 8 hex digits of the posting UUID, so for those, when both URLs name a posting UUID (`ashby_jid` or a UUID path segment), it must match too. The write itself is pinned to the checked row's key and stored URL.
- `apply` marks only open (`discovered`/`ranked`) jobs, as the inbox's Apply button does. It refuses (409) a job that's already applied (the answer includes its `branch` and `applied_at`, so a caller that lost a response can tell the first attempt worked), closed, or has a recorded rejection.

**Don't run an older job-store against this database once this release has run, not even one meant only to serve reads.** Older versions lose data that this one keeps:

- At startup, before serving anything, the older duplicate merge keeps only applied/closed rows under a shared key and deletes the rest, including open rows this release keeps because they carry outcome data (notes, a callback date). The outcome goes with them.
- Older inbox saves clear `callback_at` (the form doesn't send it).
- Older cleanup deletes rows whose only outcome data is a `callback_at`.

Redeploying the newer version can't bring back what they deleted. If you must go back, restore a database backup taken before upgrading.

### `POST /admin/rerank` `POST /admin/cleanup`

The `cleanup` liveness probe only fetches plain http(s) URLs on the default port and never follows redirects (a 3xx counts as alive), since it runs from the job-store's network against URLs producers supplied.

`rerank` recomputes and persists `rank_score` for every row (mostly cosmetic since reads recompute live). `cleanup` deletes age-aged and dead-URL rows in `discovered`/`ranked` status that have no outcome data; threshold via the `cleanup_days_threshold` setting.

### `/companies` `/companies/<id>` `/companies.json`

Companies UI + JSON read. POST `/companies` accepts a careers URL; if it isn't on a supported ATS, the backend fetches it and looks for an embedded Greenhouse/Ashby/Lever/Workday board. Probe-at-create checks keep bad targets out:

- **Workday** URLs (careers page, job-detail link, or bare tenant host) are resolved to `{host, lang?, site}` and **verified against the live CXS API before saving** — an unresolvable site is rejected with a 422 instead of creating a target that 404s on every poll.
- **Rippling** board slugs are verified against the public board API before saving.
- **iCIMS** tenants are probed for the crawlable classic-iframe listing at create time — crawlable tenants (e.g. HealthEdge) become watchable; bot-guarded ones (e.g. Rivian) are rejected with a clear error (plugin-only scoring still works for individual postings).
- **Greenhouse custom domains** (e.g. `jobs.elastic.co`) expose no board token in the page; paste a posting link carrying `gh_jid` and the backend guesses candidate tokens from the domain, **verifies the specific posting exists on that board**, and stores the canonical `boards.greenhouse.io/<board>` target. A wrong guess (or a closed posting) fails closed.

### `GET /resume`

Returns the on-disk resume (content, mtime, sha256). Used by the plugin and as a sanity-check that `RESUME_PATH` resolves.

## Ranking math

```
rank_score = fit_score * age_decay(posted_at OR discovered_at) * platform_factor(ats)

age_decay(d):
  days = today - d
  return clamp(1.0 - days / 45, 0.3, 1.0)

platform_factor(p):
  smoothed = (callbacks + 2) / (applied + 10)
  return clamp(0.5 + (smoothed / global_callback_rate) * 0.5, 0.5, 1.5)
```

Constants live at the top of `ranking.py`. Plan to revisit once you have at least 30 outcomes in the system; until then the smoothing prior dominates per-platform stats.

## Production notes

Single-writer SQLite, `PRAGMA journal_mode = WAL` for read concurrency. Suitable for one-user homelab use. For cluster deployment, see the (planned) Dockerfile and Helm chart issues on the repo.

`flask run` is fine for dev. For something sustained, swap in `gunicorn -w 1 -b 127.0.0.1:5000 app:app` (single worker since SQLite tolerates one writer).

## Running with Docker

The `Dockerfile` produces a gunicorn-served image. The resume and API key are injected at runtime — never baked into the image — and the DB lives at `JOBS_DB_PATH` so it can sit on a mounted volume.

```bash
docker build -t job-store .
docker run --rm -p 5000:5000 \
  -e ANTHROPIC_API_KEY=sk-ant-... \
  -e RESUME_PATH=/etc/job-store/resume.yaml \
  -v "$PWD/resume.yaml:/etc/job-store/resume.yaml:ro" \
  -v job-store-data:/data \
  job-store
```

| Env var | In the image | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | injected at run | server-side scoring |
| `RESUME_PATH` | injected at run | mount the resume read-only and point here |
| `JOBS_DB_PATH` | defaults to `/data/jobs.db` | DB location; keep it on the mounted volume so state survives restarts (WAL/SHM siblings land in the same dir). Unset, it defaults next to the code for local `flask run`. |

CI builds and pushes `ghcr.io/dev-dull/job-store:{git-sha}` (and `:latest` on `main`) via `.github/workflows/build-job-store.yaml`.
