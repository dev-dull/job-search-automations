# job-store-mcp

An [MCP](https://modelcontextprotocol.io) server in front of the
[job-store](../job-store/README.md), so an MCP client (Claude Code, an agent
running on a schedule, and so on) can read and triage the job board in plain
language: "what's new and not floored this week?", "why is #212 floored?",
"dismiss 3 and 7".

It is a client of the job-store's HTTP API and nothing else. It holds no data,
needs no Anthropic key, and never opens the SQLite file.

## Tools

| Tool | Kind | Arguments | What it does |
|---|---|---|---|
| `search_inbox` | read | `status` (`open` default, `applied`, `closed`, `all`), `gated` (bool), `since` (`24h`, `7d`, ISO date), `limit` (1–200, default 25) | postings, best rank first |
| `get_job` | read | `job_id` | one posting: scores, gates with evidence, strengths, gaps, outcome |
| `get_score` | read | `url` | the stored analysis for a URL; **free**, never scores |
| `is_seen` | read | `url` | whether the board already holds a URL, by its dedupe key: `seen`, `id`, `scored`, `ambiguous`, `candidates`, `dedupe_key` |
| `list_companies` | read | — | the watched companies |
| `dismiss_job` | write | `job_id`, `url` | close a posting |
| `record_outcome` | write | `job_id`, `url`, at least one of referral / callback / callback_at / ghosted / rejected / offer / notes | only the fields given change |
| `mark_applied` | write | `job_id`, `url`, optional `branch` (the board generates one if omitted) | record that the user applied; only open postings |
| `submit_posting` | **paid** | `url` | add a posting by its ATS URL and get the board's own opinion of it; capped per day (see below) |

The writes only record decisions the user made, and **none of them can be
undone through the API**, so they're annotated destructive (and not
idempotent), and clients should confirm before calling them.

Every write takes the posting's `url` as well as its id. The job-store refuses
the write (409) if the id now names a different posting, since SQLite can reuse
a deleted row's id. Outcome updates are applied by the job-store as a single
patch, so two updates to different fields can't erase each other. Writes need
a job-store from the same release or later. The server checks for that before
every write and refuses rather than lose those guarantees. While the MCP server
is enabled, **don't roll the job-store back** below that release: a rollback
that lands between the check and the write would get a full-replace write.

Deliberately absent: re-scoring (`force`), adding or editing companies, the
`/admin/*` routes, and anything that applies to a job.

### Adding postings: `submit_posting` (#98)

> **Upgrading a deployment that already has the MCP server enabled?**
> `submit_posting` is on by default (10 paid submissions a day). If the
> clients holding the token should only triage, set
> `MCP_MAX_SUBMISSIONS_PER_DAY=0` (Helm: `mcp.maxSubmissionsPerDay: 0`)
> **before** upgrading.

Takes one argument, the posting's `url` on its ATS. The job-store reads the
listing from the ATS itself (title, company, full text and posted date), then
scores and stores it through `POST /jobs/score`, and the tool returns the
board's verdict: rank, fit and desirability scores, the explanations behind
them, strengths and gaps, and any deal-breakers with quoted evidence.

The client never supplies the posting's text. So what's stored is the real
listing, and the board's verdict is an independent second opinion: an agent
that found and judged a posting can compare its own view with the board's
without the board having read the agent's summary.

Each new posting makes **one paid scoring call**, so:

- **It dedupes first.** If the board already holds a scored posting for that
  URL (by its dedupe key), it returns that result with `spent: false` and costs
  nothing. It never sends `force`, `fit_score` or `analysis`, so it can't
  trigger a re-score or plant a score.
- **It refuses ambiguous URLs.** If the URL's key belongs only to a *different*
  posting, or to several, it refuses; add those by hand. The job-store enforces
  the same rule itself: it picks a posting's row by exact URL, then by posting
  identity, and refuses (409, before scoring) a URL whose key belongs only to a
  different posting, so no producer can merge two postings into one row.
- **It submits only ATS postings the job-store can read.** It asks the
  job-store for strict handling: the URL must be a posting on Greenhouse,
  Lever, Ashby, Workday, iCIMS or Rippling, on that ATS's own host. Other
  URLs (a company's own careers page, LinkedIn, Taleo, job aggregators) are
  refused (422); add those through the inbox plugin. The job-store makes one
  request to the ATS per new submission (Ashby: one request for the
  company's board, since it has no per-posting API; Workday: a second, to its
  CXS API, only when the posting's page carries no posting data). If the ATS says the
  posting doesn't exist (404/410, Workday's "removed"), the answer is 422 with
  `gone: true`; if it refuses, rate-limits, times out or returns a page
  without posting data, the answer is 502 ("try later"), naming the ATS's
  HTTP status. After a 429 or a refusal the job-store holds off that host
  (an hour, or the host's `Retry-After`), and the tool's error says for how
  long; submissions to that host fail at once until then, without a request,
  and give back both allowances. Either way nothing is stored or scored. Stored URLs are fetched
  later by the cleanup sweep, from the job-store's own network, so a token
  holder mustn't be able to pick arbitrary destinations. A careers page that merely
  carries a posting's id is refused (422), so a submission can't occupy a real
  listing's key with other text and make the poller skip the real one.
  Partial identifiers (e.g. an 8-character `ashby_jid`) are never treated as a
  match for a stored posting.
- **It needs a job-store from the same release or later.** It checks the
  job-store's API level on every submission and refuses against an older one,
  since those safeguards would be missing. Before turning submissions on,
  confirm the job-store image is this release or later. Before rolling the
  job-store back, set `MCP_MAX_SUBMISSIONS_PER_DAY=0` (or disable the MCP
  server) and let in-flight submissions finish.
- **Two different postings can't share a truncated key.** Ashby, Lever and
  Rippling keys keep only 8 hex digits of the posting UUID. If one posting
  holds a key, a different posting with the same prefix is refused, both here
  and by the poller's seen-check, until the keys are widened (#100).
- **It checks the URL first:** an http(s) URL with a real host, up to 2,048
  characters. The job-store is stricter and refuses (422, free) anything but
  the posting's own `https://` URL with a lower-case host, no port or user
  name, and, for Ashby, Lever and Rippling, the full posting UUID in lower case
  (not a partial `ashby_jid`). A listing with under 100 characters of text
  isn't scored (422).
- **It runs one submission at a time.** Two submissions of the same posting
  can't both pass the dedupe check and both pay. Scoring also holds one of the
  job-store's four request threads while it waits, so running one at a time
  leaves the others for the inbox and its health probes.
- **It holds back a posting whose submission went unanswered.** The job-store
  stores a posting only after the paid call returns, so after a timeout it may
  still be scoring. That posting is refused for 15 minutes; check `is_seen`
  rather than resubmit.
- **It's capped.** `MCP_MAX_SUBMISSIONS_PER_DAY` (default **10**) limits paid
  submissions per rolling 24 hours. `-1` is uncapped, and `0` removes the tool.
  Each paid attempt also takes one slot of the hourly write cap
  (`MCP_MAX_WRITES_PER_HOUR`, shared with dismiss/outcome/apply), so even an
  uncapped daily setting is still rate-limited. Refusals and cache hits give
  both slots back, including a cache hit the job-store reports in its answer
  and any refusal the job-store explicitly marks `scored: false` (it refused
  before scoring: someone else is scoring that posting, a different posting
  holds the key, it isn't the ATS's own URL, it lacks the full posting id, the
  posting is gone, the job-store is busy, or the ATS didn't answer). When the
  job-store did ask the ATS (`fetched: true`), only the daily slot comes back:
  the hourly write slot stays used, so failed fetches are bounded per hour
  too.
  A refusal marked `scored: true`, or one that doesn't say, still counts. A submission that reaches the job-store counts even
  if scoring then fails or goes unanswered, because a failed scoring call can
  still be billed. The cap lives in this process: it resets on restart
  and doesn't cover the poller, plugin or overnight agent. A job-store-side
  budget for every producer is the stronger guard and is still to come.
- **It's audited.** Each attempt (paid, cached or refused) writes an
  `event: submit` line with the URL and the remaining allowance.
- Submitted postings are recorded as `discovered_by: mcp:<client name>`.
- **Who holds the token matters more with this tool.** Scoring evaluates the
  posting against your resume and preferences, and returns fresh explanations
  and gate evidence. The token is board-owner access: give it to
  your own client or agent, not to anyone else.
- **Other producers and the "being scored" 409.** When two producers hit the
  same posting at once, the second gets a 409 and moves on. If the first one's
  scoring then fails, nothing is stored, so the poller picks the posting up on
  its next run.
- **Pause submissions while running `rescore.py`.** That script writes straight
  to SQLite in its own process, outside the job-store's per-posting claim.

## Safety

- **Bearer token** in the `Authorization` header, compared in constant time.
  Tokens in the URL are never accepted, and the server keeps no access log, so
  a token a client puts in a URL doesn't end up in a log.
- **Failed-attempt breaker.** After `MCP_MAX_FAILED_AUTH` bad or missing tokens
  within `MCP_FAILED_AUTH_WINDOW_SEC`, every request gets 429 until the window
  rolls. It's global rather than per-IP because behind an ingress every caller
  has the controller's address. The tradeoff: a misconfigured client can lock
  out a good one for one window.
- **Write cap.** At most `MCP_MAX_WRITES_PER_HOUR` writes per hour (default 20).
  It's there for the user's own agent getting into a loop, since a mass
  dismiss can't be undone.
- **Audit log.** One JSON line per write on stdout: tool, arguments, time,
  result and the client's name and version. The token is never logged.
- **Host and Origin checks** (the MCP SDK's DNS-rebinding protection). Requests
  carrying an `Origin` header (that is, from a web page) are refused unless
  `MCP_ALLOWED_ORIGINS` lists that origin; it's empty by default.
- The breaker and the write cap are in memory, so run **one replica**.

**The job-store itself has no authentication** (#87). This token protects
only the MCP server: anyone who can reach the job-store Service directly
bypasses it. Keep both on a trusted network.

## Configuration

| Variable | Default | |
|---|---|---|
| `MCP_TOKEN` | — | **required**, 32+ characters (`openssl rand -hex 32`) |
| `JOB_STORE_URL` | — | **required**, e.g. `http://job-store:5000` |
| `MCP_ALLOWED_HOSTS` | empty | comma list of accepted `Host` values (`name:*` matches any port); empty skips the Host check |
| `MCP_ALLOWED_ORIGINS` | empty | browser origins allowed to call it; leave empty |
| `MCP_MAX_WRITES_PER_HOUR` | `20` | |
| `MCP_MAX_SUBMISSIONS_PER_DAY` | `10` | paid `submit_posting` calls per rolling 24 h; `-1` uncapped, `0` disables the tool |
| `MCP_MAX_FAILED_AUTH` | `10` | |
| `MCP_FAILED_AUTH_WINDOW_SEC` | `300` | |
| `PORT` | `8080` | |

Every numeric setting must be a whole number of at least 1, or the server won't
start; only `MCP_MAX_SUBMISSIONS_PER_DAY` also accepts `0` and `-1`.

The MCP endpoint is `/mcp` (Streamable HTTP). `/healthz` is open, for probes.

## Running it

In Kubernetes, enable it in the job-store chart (`mcp.enabled: true`; see the
[chart README](../job-store/helm/README.md#mcp-server)).

Locally:

```bash
pip install -r requirements.txt
MCP_TOKEN="$(openssl rand -hex 32)" JOB_STORE_URL=http://localhost:5000 \
  MCP_ALLOWED_HOSTS="localhost:*,127.0.0.1:*" python server.py
```

## Connecting a client

Any client that can send a custom header works. Claude Code:

```bash
claude mcp add --transport http job-board https://<your-mcp-host>/mcp \
  --header "Authorization: Bearer <token>"
```

Other clients take the same two things: the URL ending in `/mcp`, and the
`Authorization: Bearer <token>` header.

**claude.ai custom connectors aren't supported yet**: they can't send a custom
header, and putting the token in the URL is ruled out on a server that can
make writes. OAuth support is tracked in #86.

## Tests

```bash
pip install -r requirements.txt
python -m unittest discover -s tests
```

Without the MCP SDK installed, the SDK-dependent tests are skipped and the
rest still run.
