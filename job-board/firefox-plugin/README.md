# firefox-plugin

Firefox MV3 extension. Thin client to the `job-store` backend: extract the job description from whatever page you're on, POST it to the backend, render the score that comes back. Also surfaces a "watch this company" button when the page is on a supported ATS so you can add it to the poller's company_targets in one click.

The plugin holds no API key, no resume, and no scoring prompt. Server-side scoring lives in job-store; see [`../docs/server-side-scoring.md`](../docs/server-side-scoring.md) for the rationale.

## What it does

- Recognizes job postings on Greenhouse, Ashby, Lever, Workday, LinkedIn, iCIMS, BambooHR, Workable, Gem, Rippling, Taleo, and IBM Careers.
- Extracts the JD via in-page DOM selectors (tier-1 ATS-specific, tier-2 generic), with fallbacks to canonical APIs (Greenhouse `boards-api` and Ashby `posting-api`) when the in-page DOM is JS-rendered.
- POSTs the JD to `job-store/jobs/score` (no `fit_score` in the body so the backend scores it). Renders the structured response.
- Local cache of recent scores so re-opening on the same URL renders instantly without round-tripping the backend.
- Toolbar badge shows the score number for any page you've already scored. On a cache miss, the background script asks the backend whether it has a score for this URL.
- "Watch this company" button POSTs to `/companies` to add the page's company to the poller's targets, when the page is on a supported ATS.
- Recognizes its own backend URL and shows a friendly "you're on the inbox" state instead of trying to score the inbox itself.

## Architecture

- **`manifest.json`** Manifest V3. `host_permissions` for the supported ATS hosts plus localhost (for the default backend URL). `optional_host_permissions: ["*://*/*"]` so the user can grant access to a hosted backend URL at runtime.
- **`background.js`** Sets the briefcase emoji icon via OffscreenCanvas. Listens to `tabs.onActivated`, `tabs.onUpdated`, and `browser.storage.onChanged` for `scoreCache` to keep the toolbar badge in sync per tab.
- **`lib.js`** Loaded into both popup and background. Holds the score cache, the URL canonicalizer (`gh:`, `ashby:`, `lever:`, `rippling:`, `icims:`, `taleo:`, `linkedin:` collapse forms, mirroring the backend's dedupe keys), the careers-index URL detector, and the backend-lookup fallback.
- **`popup.html` / `popup.js` / `popup.css`** The action popup. Handles the extract → POST → render flow, the cache notice, the watch bar, the Re-score button, the manual-paste fallback, and the "this is your job-store inbox" state.
- **`options.html` / `options.js` / `options.css`** Settings page. Only setting is the backend URL. Localhost works out of the box; any other host triggers a one-time Firefox permission prompt the first time you click Save or Test.

## Install from the job board (recommended)

If the backend is serving a signed `.xpi`, the inbox page shows a **⤓ Install
Firefox extension** link (top-right). Click it and confirm Firefox's prompt —
that's it. The `.xpi` is Mozilla-signed (unlisted), so it installs on stock
release Firefox with **no `about:config` changes** and persists across restarts.
"Unlisted" just means it isn't in AMO's public catalog; only people using your
job board ever see it.

### Publishing a signed version (maintainer)

Signing is automated by [`.github/workflows/sign-extension.yaml`](../../.github/workflows/sign-extension.yaml).

**One-time setup:**
1. Create a free [addons.mozilla.org](https://addons.mozilla.org/) developer
   account and generate API credentials at
   `https://addons.mozilla.org/developers/addon/api/key/`.
2. Add them as repo secrets: `AMO_JWT_ISSUER` and `AMO_JWT_SECRET`.

**Each release:**
1. Bump `manifest.json` `version` (AMO refuses to re-sign an existing version).
2. Push a **`plugin-v<version>`** tag (e.g. `plugin-v0.1.0`) — a namespace
   separate from the Gemini Actions' `vX.Y.Z` releases:
   ```bash
   git tag plugin-v0.1.0 && git push origin plugin-v0.1.0
   ```
   `sign-extension.yaml` runs `web-ext sign --channel=unlisted`, publishes the
   signed `.xpi` to the floating **`plugin-latest`** release (not marked
   "Latest", so it doesn't displace the actions' release), then triggers an
   image rebuild.
3. The image rebuild bakes the `.xpi` into `ghcr.io/.../job-store:latest` (the
   build pulls `releases/download/plugin-latest/job-fit-scorer.xpi`). Pull the
   new image and the `/extension` install link works under both `docker run` and
   Helm — nothing else to configure. Backend-only image builds also re-bake the
   current plugin, so it's never dropped.

The `/extension` route serves the `.xpi` from `EXTENSION_DIST_DIR` (the image
sets this to `/app/extension`; for a local `flask run` it defaults to
`firefox-plugin/dist/`). The route 404s and the inbox hides the link when no
`.xpi` is present.

**Local signing** (instead of CI):

```bash
cd job-board/firefox-plugin
npx web-ext sign --channel=unlisted \
  --api-key=$AMO_JWT_ISSUER --api-secret=$AMO_JWT_SECRET \
  --artifacts-dir=dist
```

### Auto-update (optional)

Off by default — the committed manifest has no `update_url`, because it's
deployment-specific and the public repo shouldn't pin one host. To enable
background updates ("check for updates" in `about:addons`), point the signed xpi
at your own job-store:

1. Set a repo **Actions variable** `EXTENSION_UPDATE_URL` to
   `https://<your-host>/extension/updates.json` (Settings → Secrets and variables
   → Actions → Variables). The sign workflow injects it into the manifest at sign
   time only; the committed manifest stays clean.
2. Cut a new signed release (bump `version`, push a `plugin-v*` tag).

job-store serves `/extension/updates.json` (built from the baked-in xpi, with an
`update_hash`) and `/extension` (the xpi itself), so once a future signed version
is deployed, installed clients pick it up automatically.

**Takes effect from the *next* release.** `update_url` lives in the *installed*
xpi's manifest, so the version you install must already carry it. Set the
variable, release that version, install it once; subsequent releases then
auto-update. Versions signed before this was configured still need a manual
re-install to upgrade.

## Install (development)

1. Open `about:debugging#/runtime/this-firefox` in Firefox.
2. Click **Load Temporary Add-on…**.
3. Pick `manifest.json` from this directory.
4. The options page opens on first install. Set the backend URL to `http://127.0.0.1:5000` (the job-store default).
5. Click Test. If the backend's reachable you'll see "Reachable. Currently N open jobs in inbox."
6. Click Save.
7. Visit a job posting on any supported ATS and click the briefcase icon in the toolbar.

Temporary add-ons are unloaded when Firefox restarts; re-pick the manifest each session. For a persistent install, use the signed flow above ([Install from the job board](#install-from-the-job-board-recommended)).

## Pointing at a hosted backend

When you move job-store off `127.0.0.1`, change the backend URL in the options page. The first time you click Save (or Test) on a non-localhost URL, Firefox prompts to grant the extension access to that host. Accept it. The plugin retries the test automatically.

To revoke later: `about:addons` → Job Fit Scorer → Permissions → uncheck the host.

## Local cache

The plugin stores the most recent ~200 scoring results in `browser.storage.local` under `scoreCache`, keyed by the canonical posting id (`gh:N`, `ashby:<uuid prefix>`, `lever:…`, `rippling:…`, `icims:<tenant>:N`, `taleo:<org>:N`, `linkedin:N`, or a normalized URL for non-canonicalizable pages). On a cache hit, the popup renders instantly and the toolbar badge picks up the score number; on a cache miss, the background script asks the backend via `GET /jobs/score?url=<encoded>` and populates the cache from there.

The **Evaluate** button appears when neither cache knows the posting. The backend lookup matches by dedupe key, so other URL forms of a scored posting are found, but if the lookup itself fails (backend unreachable, an error response) Evaluate can appear for a posting that's already scored. Evaluate, Re-score and the error Retry all POST with `force: true`, so each click pays for a fresh scoring call; if you're unsure, reopen the popup once the backend is reachable before clicking Evaluate.

The popup shows refusals as "backend scoring failed: HTTP 409/429 …", followed by the start of the backend's answer. None of them is charged:

- `429` (`busy`): too many scoring calls are running. Try again in a minute.
- `409` with `in_flight: true`: something else (the poller, the overnight agent, the MCP server) is scoring this posting right now. Reopen the popup in a minute and the finished score loads from the backend.
- Any other `409`: a different posting already holds this URL's dedupe key (Ashby, Lever and Rippling keys are truncated), so this one can't be stored. Read the error text.

## Manual paste

If the JD can't be extracted from the page (JS-heavy ATS that doesn't expose a useful API, paywalled content, etc.), the popup shows a "no job posting detected" state with a textarea. Paste the JD and click "Score this." Manual paste skips the local cache (since there's no stable URL key) but still POSTs to the backend so the row lands in the inbox.

## Files

| File | Purpose |
|---|---|
| `manifest.json` | MV3 manifest, permissions, optional host permissions for non-localhost backends |
| `background.js` | Toolbar badge updater, briefcase icon paint, options-page-on-install |
| `lib.js` | Shared helpers: URL canonicalization, cache, careers-index detection, badge paint |
| `popup.html` / `popup.js` / `popup.css` | Action popup: extract, render, watch bar, manual paste |
| `options.html` / `options.js` / `options.css` | Settings: backend URL with permission grant |
