# Job Board

Components that work together to discover, score, and triage job postings:

| Component | Role | Path |
|---|---|---|
| **job-store** | Flask + SQLite backend. Inbox UI, scoring endpoint, dedupe, company-targets CRUD, ranking math. Single source of truth for the resume, the prompt, the schema, and the Anthropic API key. | `job-store/` |
| **poller** | CLI that walks `company_targets`, fetches current openings from each ATS, dedupes, applies title and location filters, and POSTs survivors to `job-store/jobs/score` for scoring. A pure HTTP client of job-store (no DB access); lives inside `job-store/` only to share the `adapters` package. | `job-store/poller.py` |
| **firefox-plugin** | Browser extension. Extracts the JD from whatever page you're on, POSTs it to job-store, renders the score. Also surfaces a "watch this company" button when the page is on a supported ATS. | `firefox-plugin/` |
| **overnight agent** | Discovery beyond the watch list: crawls public sources (HN "Who is hiring", WeWorkRemotely), prescreens on a self-hosted LLM for free, and submits only the survivors for paid scoring, then writes a morning report. Never adds companies to the watch list. | `overnight/` |
| **job-store-mcp** | Optional MCP server in front of job-store's API: an AI agent can search and triage the inbox, record outcomes, and submit a posting URL for scoring (capped per day). Separate image; enabled through the Helm chart. | `job-store-mcp/` |

## How they talk

```
  browser tab on       on a schedule      overnight, beyond       an AI agent
  a job posting              |            the watch list         (MCP client)
        |                    |                  |                      |
        v                    v                  v                      v
+----------------+   +--------------+   +-----------------+   +------------------+
| firefox-plugin |   |    poller    |   | overnight agent |   |  job-store-mcp   |
| extract JD     |   |  (CronJob)   |   | local prescreen |   |  URL only,       |
+-------+--------+   +------+-------+   +--------+--------+   |  daily cap       |
        |                   |                    |            +--------+---------+
        |   POST /jobs/score (no fit_score)      |                     |
        +-------------------+--------------------+---------------------+
                            |
                            v
              +---------------------------+     HTTP     +---------+
              |         job-store         |<-------------| browser |
              |  Flask + SQLite           |    GET /     | (inbox) |
              |  Inbox UI at /            |              +---------+
              |  Companies CRUD at        |
              |  /companies               |
              +-------------+-------------+
                            |
                            | Anthropic API (server-side scoring; resume +
                            |  prompt live in job-store, not in any producer)
                            v
                    api.anthropic.com
```

Every producer (plugin, poller, overnight agent, MCP server) POSTs to `/jobs/score` without a `fit_score`. job-store calls Anthropic, persists the analysis, and returns the score; none of them ever sees the API key. The plugin, poller and overnight agent send the description they extracted; the MCP server sends only a URL and job-store fetches the listing from the ATS itself. The MCP server also reads the board (`GET /jobs`, `/jobs/seen`) and records triage decisions through job-store's JSON API, on the agent's behalf.

Because scoring costs money, job-store guards it: a posting it has already scored comes back from cache for free (unless the request sets `force`, as the plugin's Re-score button does), only one scoring call per posting runs at a time (a second request gets `409` with `in_flight: true`), and at most `SCORING_CONCURRENCY` calls run at once (more get `429`). Neither refusal is charged; retry later.

## Configuration

job-store reads these env vars:

| Variable | Required | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | yes | server-side scoring |
| `RESUME_PATH` | yes | absolute path to the resume file — any text format (YAML/JSON/Markdown/LaTeX/HTML), read verbatim (e.g. `/path/to/resume.yaml`) |
| `ANTHROPIC_MODEL` | no | defaults to `claude-haiku-4-5` |
| `GROWTH_KEYWORDS` | no | comma-separated phrases the scorer rewards (career-growth signal) |
| `PREFERENCES_PATH` | no | path to a free-text file describing the kind of work you want. Enables a separate **desirability** score ("do I want it", distinct from fit's "am I a match") that's blended into ranking. Read verbatim, any text format. Without it, scoring and ranking use fit alone. |
| `COMPANY_ADJUSTMENTS_PATH` | no | path to a per-company rank-nudge file (`Company Name: -25  # note` per line, `#` comments). Applies deterministic outside-view adjustments (layoff history, review-site reality) at rank time — no LLM calls. Keys match case-insensitively, including as substrings of the stored company name. Keep this file in your private repo alongside your preferences. |
| `JOBS_DB_PATH` | no | SQLite DB location; defaults next to the code (the container sets `/data/jobs.db`) |
| `SCORING_CONCURRENCY` | no | most scoring calls in flight at once (default 2); further requests get `429` and spend nothing |
| `EXTENSION_DIST_DIR` | no | dir holding the signed Firefox `.xpi` served at `/extension`. Released images bake it in at `/app/extension`; local `flask run` defaults to `firefox-plugin/dist/` |

The poller has no env-var requirements of its own; it talks to job-store over HTTP. It honors `JOB_STORE_URL` for the backend URL. It stops submitting after two scoring timeouts in one run and exits `3` (the chart's CronJob treats that as a failed Job and doesn't retry it); see [`job-store/README.md`](job-store/README.md) for its flags and exit codes.

The plugin's only configuration is the backend URL, set on its options page; there's no default, so set it before first use (e.g. `http://127.0.0.1:5000` for local dev).

The overnight agent and the MCP server have their own settings: see [`overnight/README.md`](overnight/README.md) and [`job-store-mcp/README.md`](job-store-mcp/README.md).

## Running locally

```bash
cd job-board/job-store
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...
export RESUME_PATH=/path/to/resume.yaml
flask --app app run --port 5000
```

In another terminal:

```bash
cd job-board/job-store
.venv/bin/python poller.py --dry-run        # preview
.venv/bin/python poller.py                  # live run
```

For the plugin in development: open `about:debugging` in Firefox, load `job-board/firefox-plugin/manifest.json` as a temporary add-on, then point its backend URL at `http://127.0.0.1:5000` on the options page. For a permanent install, a deployed job-store serves a Mozilla-signed `.xpi` at `/extension` (the inbox shows an **Install** link) — see the firefox-plugin README.

## Deploying to a cluster

job-store ships as a container image (`ghcr.io/dev-dull/job-store`, tagged `:latest` and `:<git sha>`) and a Helm chart. The image bundles the signed Firefox plugin when a `plugin-latest` release exists at build time (otherwise the inbox has no install link and `/extension` returns 404); the chart runs the Deployment + Service, a PVC for `jobs.db`, the API-key Secret, optional Ingress + TLS, the poller as a CronJob, and optionally the MCP server (`ghcr.io/dev-dull/job-store-mcp`, off by default). See [`job-store/helm/README.md`](job-store/helm/README.md). For the end-to-end picture of how dev, build, signing, and deploy fit together, see the [root README](../README.md#how-it-all-works-together).

## Component-specific docs

- **job-store** internals and routes: [`job-store/README.md`](job-store/README.md)
- **Helm chart** (Kubernetes deployment): [`job-store/helm/README.md`](job-store/helm/README.md)
- **firefox-plugin** install, dev, and signing: [`firefox-plugin/README.md`](firefox-plugin/README.md)
- **overnight agent** sources, prescreen, and running it: [`overnight/README.md`](overnight/README.md)
- **MCP server** tools, caps, and deployment: [`job-store-mcp/README.md`](job-store-mcp/README.md)
- **Architecture history** and the rationale for the original three-component split: [`docs/automation-plan.md`](docs/automation-plan.md)
- **Server-side scoring** design (why scoring lives in job-store, not in the plugin or the poller): [`docs/server-side-scoring.md`](docs/server-side-scoring.md)
- **iCIMS adapter** notes and deferred-decision context: [`docs/icims-adapter-notes.md`](docs/icims-adapter-notes.md)

## Companion: GitHub Actions

This repo also hosts a collection of composite GitHub Actions used by a separate resume-as-code repo for tailoring and scoring at commit time. See the top-level `README.md` for those: `gemini-qualified`, `gemini-tailor`, `gemini-cover-outline`, `gemini-last-looks`.
