# job-store Helm chart

Deploys the gunicorn'd [job-store](../README.md) image (Deployment + Service) to
a Kubernetes cluster (targets k3s 1.28+).

```bash
helm install job-store ./helm -n job-board --create-namespace -f values.yaml
```

Scoring credentials are required — see [Secrets](#secrets). Quick start:

```bash
helm install job-store ./helm -n job-board --create-namespace \
  --set secret.anthropicApiKey=sk-ant-... \
  --set-file secret.resume=./resume_details.yaml
```

Render without installing:

```bash
helm template job-store ./helm --debug
helm lint ./helm
```

## What this chart covers

One chart covers the whole job-store deployment. Each concern was added under
its own issue:

| Concern | Issue | Status |
|---|---|---|
| Deployment + Service | #35 | this chart |
| Persistence (PVC for `jobs.db`) | #36 | done — `jobs.db` is on a PVC (`persistence.enabled`); set `false` for a disposable `emptyDir` |
| Secret (`ANTHROPIC_API_KEY`, resume) | #37 | done — see [Secrets](#secrets) |
| Ingress + TLS | #38 | done — see [Ingress + TLS](#ingress--tls) (disabled by default) |
| Poller CronJob | #39 | done — see [Scheduled poller](#scheduled-poller) (enabled by default) |
| MCP server | #85 | see [MCP server](#mcp-server) (disabled by default) |

## Key values

| Key | Default | Notes |
|---|---|---|
| `image.repository` | `ghcr.io/dev-dull/job-store` | |
| `image.tag` | `latest` | pin to a `{git-sha}` in production |
| `image.pullPolicy` | `IfNotPresent` | |
| `imagePullSecrets` | `[]` | set if the GHCR package is private |
| `replicaCount` | `1` | **must stay 1** — see below |
| `resources` | 100m/128Mi req, 500m/512Mi limit | tune with profiling data |
| `service.type` / `service.port` | `ClusterIP` / `5000` | |
| `extraEnv` | `[]` | list of `{name, value}` appended to the container; app settings without a chart value go here (e.g. `SCORING_CONCURRENCY`, `PREFERENCES_PATH`, `COMPANY_ADJUSTMENTS_PATH`, `ANTHROPIC_MODEL`) |
| `probes.liveness.*` / `probes.readiness.*` | `GET /healthz`; see `values.yaml` | initial delay, period, timeout |
| `nameOverride` / `fullnameOverride` | `""` | standard chart name overrides |
| `persistence.enabled` | `true` | PVC for `jobs.db`; `false` → disposable `emptyDir` |
| `persistence.storageClass` | `""` | `""` = cluster default; `"-"` = no dynamic provisioning; else the class name |
| `persistence.size` | `5Gi` | generous for a single-user inbox |
| `persistence.accessModes` | `["ReadWriteOnce"]` | RWO is correct for a single-writer deployment |
| `secret.create` | `true` | chart creates the Secret from the values below |
| `secret.existingSecret` | `""` | when set, use this externally-managed Secret instead |
| `secret.anthropicApiKey` | `""` | **required** when `create: true` |
| `secret.resume` | `""` | resume content (any text format); **required** when `create: true` **and** `resume.fromSecret: true` |
| `resume.path` | `/etc/job-store/resume.yaml` | where the app reads the resume (`RESUME_PATH`) |
| `resume.fromSecret` | `true` | mount the resume from the Secret; `false` → source it yourself |
| `initContainers` | `[]` | extra initContainers (e.g. git-clone the resume) |
| `extraContainers` | `[]` | sidecar containers (e.g. keep the resume fresh) |
| `extraVolumes` / `extraVolumeMounts` | `[]` | extra pod volumes / job-store mounts |
| `ingress.enabled` | `false` | create an Ingress; off → `port-forward`/LoadBalancer |
| `ingress.className` | `""` | ingress class (e.g. `nginx`); `""` = cluster default |
| `ingress.annotations` | `{}` | cert-manager / controller hints |
| `ingress.hosts` | `[{host: job-store.local, paths: [{path: /, pathType: Prefix}]}]` | |
| `ingress.tls` | `[]` | list of `{secretName, hosts}` |
| `poller.enabled` | `true` | create the poller CronJob(s) |
| `poller.schedule` | `""` | raw cron; overrides `scheduleSpec` when set |
| `poller.scheduleSpec.daysOfWeek` | `"*"` | cron DOW: `*`, `1-5`, `0,6`, … |
| `poller.scheduleSpec.times` | `[]` | explicit `HH:MM` list → one CronJob each |
| `poller.scheduleSpec.timesPerDay` | `6` | used when `times` empty; evenly spaced |
| `poller.args` | `["--max-new","50"]` | poller CLI args |
| `poller.concurrencyPolicy` | `Forbid` | no overlapping poll runs |
| `poller.image.*` | `""` | poller image; blank fields fall back to the main `image.*` |
| `poller.successfulJobsHistoryLimit` / `poller.failedJobsHistoryLimit` | `1` / `3` | finished Jobs kept |
| `poller.activeDeadlineSeconds` | `1800` | a poll run is killed after 30 minutes |
| `poller.resources` | 50m/64Mi req, 500m/256Mi limit | |

## Secrets

`ANTHROPIC_API_KEY` and the resume drive server-side scoring. The key is always
a Secret. The resume is **also** in the Secret by default (`resume.fromSecret:
true`), mounted read-only at `resume.path`; the Secret then needs both keys
`anthropic-api-key` and `resume`. The resume isn't a credential, though —
to source it independently (e.g. from a resume-as-code git repo), set
`resume.fromSecret: false` and the Secret only needs `anthropic-api-key` (see
[Resume from a git repo](#resume-from-a-git-repo)).

**Chart-managed (quick start).** The chart creates the Secret:

```bash
helm install job-store ./helm -n job-board --create-namespace \
  --set secret.anthropicApiKey=sk-ant-... \
  --set-file secret.resume=./resume_details.yaml
```

With `secret.create: true`, `helm template`/`install` fails fast if either value
is unset.

**External Secret (production).** Manage the Secret out-of-band
(sealed-secrets / external-secrets / SOPS / Vault) and point the chart at it:

```bash
kubectl -n job-board create secret generic job-store-creds \
  --from-literal=anthropic-api-key=sk-ant-... \
  --from-file=resume=./resume_details.yaml   # any text format; or via your secrets operator

helm install job-store ./helm -n job-board \
  --set secret.create=false \
  --set secret.existingSecret=job-store-creds
```

### Resume from a git repo

Set `resume.fromSecret: false` and source the resume yourself via the generic
`initContainers` / `extraContainers` / `extraVolumes` / `extraVolumeMounts`
passthroughs — the chart bakes in no git logic. A read-only deploy key is the
only secret involved; the resume never enters your secret store and is re-cloned
fresh on each pod start.

```yaml
resume:
  fromSecret: false
  path: /resume/resume_details.yaml

extraVolumes:
  - name: resume
    emptyDir: {}
  - name: resume-clone-key            # read-only deploy key for the resume repo
    secret: { secretName: resume-clone-key, defaultMode: 0400 }
extraVolumeMounts:
  - { name: resume, mountPath: /resume }

initContainers:
  - name: clone-resume
    image: alpine/git:2.45.2
    env: [{ name: HOME, value: /tmp }]   # play nice with readOnlyRootFilesystem
    command: ["sh", "-c"]
    args:
      - >
        GIT_SSH_COMMAND="ssh -i /keys/id_ed25519 -o StrictHostKeyChecking=accept-new"
        git clone --depth 1 git@github.com:OWNER/resume.git /resume
    securityContext:
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities: { drop: ["ALL"] }
    volumeMounts:
      - { name: resume, mountPath: /resume }
      - { name: resume-clone-key, mountPath: /keys, readOnly: true }
      - { name: tmp, mountPath: /tmp }     # the chart's tmp emptyDir, or add your own
```

For **live** refresh without pod restarts, add a sidecar via `extraContainers`
that `git -C /resume pull`s on a loop (a separate CronJob can't help — the
`emptyDir` is per-pod). Otherwise the resume refreshes on `rollout restart`.

> The example mounts the chart's internal `tmp` emptyDir for `$HOME`; if that
> name ever changes, add your own tmp volume via `extraVolumes`.

### Job preferences (desirability, optional)

Set `PREFERENCES_PATH` to a free-text file describing the kind of work you want,
and the scorer adds a separate **desirability** score blended into ranking
(distinct from fit). It's plain config, not a secret — wire it with the generic
passthroughs (no chart-specific values needed):

```yaml
extraVolumes:
  - name: preferences
    configMap: { name: job-store-preferences }   # kubectl create configmap … --from-file
extraVolumeMounts:
  - { name: preferences, mountPath: /etc/job-store/prefs, readOnly: true }
extraEnv:
  - { name: PREFERENCES_PATH, value: /etc/job-store/prefs/preferences.txt }
```

Existing rows scored before this was set rank on fit alone until re-scored;
`rescore.py --limit N` (run in the pod) backfills the top-N highest-fit open rows
with bounded Anthropic spend.

## Ingress + TLS

Disabled by default. The Ingress is controller-agnostic — `className` and
`annotations` are pass-through, so it works with nginx-ingress, Traefik (k3s
default), etc.

> ⚠️ **The inbox has no authentication.** It surfaces personal data (applied
> history, branch names). Only expose it on a trusted network — a tailnet,
> WireGuard, or VPN — **never the public internet** until an auth layer lands.

**Recommended: cert-manager + nginx-ingress + Let's Encrypt.** With
[cert-manager](https://cert-manager.io/) installed and a `letsencrypt-prod`
`ClusterIssuer`, cert-manager provisions and renews the cert into the TLS Secret
named below:

```yaml
ingress:
  enabled: true
  className: nginx
  annotations:
    cert-manager.io/cluster-issuer: letsencrypt-prod
    nginx.ingress.kubernetes.io/ssl-redirect: "true"   # force HTTP -> HTTPS
  hosts:
    - host: job-store.internal.example.com
      paths:
        - path: /
          pathType: Prefix
  tls:
    - secretName: job-store-tls
      hosts:
        - job-store.internal.example.com
```

The HTTP→HTTPS redirect is controller-specific: `ssl-redirect` above for
nginx-ingress; on Traefik, redirect at the entrypoint (`web` → `websecure`) or
via a redirect middleware annotation. DNS for the host is yours to manage (or
let external-dns pick it up).

## Scheduled poller

Enabled by default. The poller runs as a CronJob and is a **pure HTTP client**
of job-store — it needs only `JOB_STORE_URL` (set automatically to the in-cluster
Service), **no DB volume and no Secret** (scoring is delegated to job-store).
`concurrencyPolicy: Forbid` prevents overlapping runs from racing.

Set the cadence without writing cron. Precedence: **`schedule` > `times` >
`timesPerDay`**.

```yaml
poller:
  scheduleSpec:
    daysOfWeek: "1-5"          # Mon–Fri  ("*" all, "0,6" weekends, "1,3,5" …)
    times: ["08:00", "13:00", "18:00"]   # exact clock times → one CronJob each
```

```yaml
poller:
  scheduleSpec:
    daysOfWeek: "*"
    timesPerDay: 4             # every 6h, on the hour (times must be empty)
```

```yaml
poller:
  schedule: "*/30 9-17 * * 1-5"   # raw cron escape hatch (overrides the above)
```

- `times` with mixed minutes (e.g. `08:00` + `13:30`) become **separate
  CronJobs**, since a single cron line can't fire at two different minutes.
- `timesPerDay: N` runs N times/day evenly spaced on the hour (6 → every 4h, the
  default; 24 → hourly). For exact control of minutes/times, use `times` or
  `schedule`.

## MCP server

Disabled by default. `mcp.enabled: true` adds a separate Deployment, Service
and Secret (and, optionally, an Ingress) running
[job-store-mcp](../../job-store-mcp/README.md): an MCP server that lets a
client like Claude Code read and triage the board, and add postings for
scoring under a daily cap (`mcp.maxSubmissionsPerDay`). It calls the
job-store's in-cluster Service, holds no data and no Anthropic key, and has no
company or admin tools.

```yaml
mcp:
  enabled: true
  token: ""              # or existingSecret: my-mcp-secret (key: mcp-token)
  ingress:
    enabled: true
    className: nginx
    annotations:
      cert-manager.io/cluster-issuer: letsencrypt-prod
      nginx.ingress.kubernetes.io/ssl-redirect: "true"
    hosts:
      - host: job-store-mcp.internal.example.com
        paths:
          - path: /mcp
            pathType: Prefix
    tls:
      - secretName: job-store-mcp-tls
        hosts:
          - job-store-mcp.internal.example.com
```

**Serve it over HTTPS only.** Clients send the bearer token on every request,
so plain HTTP exposes it to anyone on the path. Either configure `tls` as above
(see [Ingress + TLS](#ingress--tls)) or terminate TLS in front of the ingress,
and give clients an `https://` URL.

```bash
helm upgrade job-store ./helm -n job-board --reuse-values \
  --set mcp.enabled=true --set mcp.token="$(openssl rand -hex 32)"
```

**Rotating the token.** With `mcp.token`, `helm upgrade` with the new value
rolls the pod. With `mcp.existingSecret`, the chart can't see the Secret's
contents, so after updating it restart the Deployment yourself, or the old
token keeps working until the pod restarts. The Deployment is named
`<release fullname>-mcp`; look it up rather than guess:

```bash
kubectl -n job-board get deploy -l app.kubernetes.io/component=mcp
kubectl -n job-board rollout restart deployment/<name from above>
kubectl -n job-board rollout status deployment/<name from above>
```

**`helm rollback` brings old tokens back.** A token set through `mcp.token` is
stored in the release history, so rolling back to an earlier revision restores
that revision's token, revoked or not. If you need revocation to survive
rollbacks, keep the token in a Secret you manage (`mcp.existingSecret`), which
`helm rollback` doesn't touch. That only holds for rollbacks to revisions that
also used `existingSecret`: rolling back past the switch restores the old
chart-managed Secret *and* a Deployment that reads it, so the revoked token
works again. After switching, don't roll back past that revision; if you have
to, set `mcp.existingSecret` again right away.

| Key | Default | Notes |
|---|---|---|
| `mcp.enabled` | `false` | |
| `mcp.image.repository` / `tag` | `ghcr.io/dev-dull/job-store-mcp` / `latest` | pin to a `{git-sha}` in production |
| `mcp.token` | `""` | **required** when enabled without `existingSecret`; 32+ characters |
| `mcp.existingSecret` | `""` | a Secret with key `mcp-token` |
| `mcp.jobStoreUrl` | `""` | empty: this release's job-store Service |
| `mcp.allowedHosts` | `[]` | extra accepted `Host` values; the Service names and MCP ingress hosts are always allowed |
| `mcp.maxWritesPerHour` | `20` | cap on dismiss / outcome / mark-applied |
| `mcp.maxSubmissionsPerDay` | `10` | paid `submit_posting` calls per rolling 24 h; `-1` uncapped, `0` disables the tool |
| `mcp.maxFailedAuth` / `mcp.failedAuthWindowSec` | `10` / `300` | failed-attempt breaker |
| `mcp.image.pullPolicy` | `IfNotPresent` | |
| `mcp.service.type` / `mcp.service.port` | `ClusterIP` / `8080` | |
| `mcp.resources` | see `values.yaml` | |
| `mcp.ingress.*` | disabled | same shape as `ingress.*` |

> ⚠️ The MCP token protects only the MCP server. **The job-store Service is
> still unauthenticated** (#87): anything that can reach it directly bypasses
> the MCP server. Keep both on a trusted network, as for the inbox.

The MCP pods carry their own `app.kubernetes.io/name` (`<name>-mcp`), so the
job-store Service never selects them; the chart refuses to render if a long
name override would make the two collide. The Deployment runs one replica with
the `Recreate` strategy, because its limits are kept in memory: two serving
pods would mean two write budgets. A restart resets both limits.

## Firefox extension

The signed `.xpi` is **baked into the image** (released images bundle the
current plugin), so the inbox's "Install Firefox extension" link works out of
the box — under Helm and under plain `docker run` alike. Nothing to configure
here. See [`../../firefox-plugin/README.md`](../../firefox-plugin/README.md).

## Hard constraints

- **`replicaCount: 1` + `strategy: Recreate` are non-negotiable.** Two pods (or a
  rolling update's brief overlap) means two SQLite writers and a corrupt DB.
  Do not switch to `RollingUpdate` or scale up until the data layer becomes
  Postgres or similar.
- The pod runs **non-root with a read-only root filesystem**. The only writable
  paths are `/data` (the DB: the PVC, or an `emptyDir` when
  `persistence.enabled: false`) and an `emptyDir` at `/tmp` (gunicorn's worker
  heartbeat + control socket, via `HOME=/tmp`).
- The poller exits `3` when scoring stops after repeated timeouts; the CronJob's
  `podFailurePolicy` fails that Job instead of retrying it, so a struggling
  job-store isn't hit again straight away.

## Quick check after install

```bash
kubectl -n job-board port-forward svc/job-store 5000:5000
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:5000/   # -> 200
```
