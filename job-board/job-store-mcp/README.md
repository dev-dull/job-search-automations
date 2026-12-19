# job-store-mcp

An [MCP](https://modelcontextprotocol.io) server in front of the
[job-store](../job-store/README.md), so an MCP client (Claude Code, an agent
running on a schedule, and so on) can read and triage the job board in plain
language: "what's new and not floored this week?", "why is #212 floored?",
"dismiss 3 and 7".

It is a client of the job-store's HTTP API and nothing else. It holds no data,
needs no Anthropic key, and never opens the SQLite file.

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `search_inbox` | read | postings, best rank first; filters `status`, `gated`, `since`, `limit` |
| `get_job` | read | one posting: scores, gates with evidence, strengths, gaps, outcome |
| `get_score` | read | the stored analysis for a URL; **free**, never scores |
| `is_seen` | read | whether the board already holds a URL, by its dedupe key |
| `list_companies` | read | the watched companies |
| `dismiss_job` | write | close a posting |
| `record_outcome` | write | referral / callback / ghosted / rejected / offer / notes; only the fields given change |
| `mark_applied` | write | record that the user applied |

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

Deliberately absent: paid scoring, adding or editing companies, the
`/admin/*` routes, and anything that applies to a job.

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
| `MCP_MAX_FAILED_AUTH` | `10` | |
| `MCP_FAILED_AUTH_WINDOW_SEC` | `300` | |
| `PORT` | `8080` | |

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
