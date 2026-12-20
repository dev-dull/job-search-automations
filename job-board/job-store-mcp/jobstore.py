"""A small HTTP client for the job-store API.

The MCP server is a client of the job-store's HTTP API only: it never opens
the SQLite file, and it reaches the job-store the same way the poller does.
Stdlib `urllib`, blocking; server.py runs calls in a worker thread.

Two rules the job-store's history makes necessary:
- Always send `Accept: application/json`. The write routes answer JSON to API
  callers and redirect only browsers.
- Never follow a redirect. `/` renders the whole inbox, re-ranking every
  open row: the expensive page the health probes were moved off (#50).
- Refuse to write to a job-store older than the API this server needs. An
  older one ignores `expected_url` and replaces every outcome field instead
  of patching, so a write could land on the wrong posting or wipe recorded
  outcome fields. Before every write, the client checks that `/jobs/seen`
  exists (added in the same release as those guarantees). Every write, not
  just the first: a job-store rolled back while this server runs must not
  receive one.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TIMEOUT_SEC = 30
# A submission waits for the job-store's paid scoring call, which can take
# well over the read timeout (the poller allows 120 s).
SUBMIT_TIMEOUT_SEC = 180
USER_AGENT = "job-store-mcp/0.1"


class JobStoreError(Exception):
    """The job-store answered with an error, or couldn't be reached."""

    def __init__(self, message: str, status: int | None = None,
                 payload: dict | None = None):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # surfaces the 3xx as an HTTPError instead of following it


class JobStoreClient:
    def __init__(self, base_url: str, timeout: float = DEFAULT_TIMEOUT_SEC):
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("JOB_STORE_URL must start with http:// or https://")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _require_write_api(self):
        """Raise unless the job-store has the write guarantees (#96)."""
        try:
            self._request("GET", "/jobs/seen", params={"url": "https://example.com/"})
        except JobStoreError as err:
            raise JobStoreError(
                "job-store is too old for writes from this server (no "
                "/jobs/seen, so no expected_url check or outcome patching); "
                f"upgrade the job-store image. ({err})") from None

    # -- plumbing --------------------------------------------------------------

    def _request(self, method: str, path: str, *, params: dict | None = None,
                 form: dict | None = None, json_body: dict | None = None,
                 timeout: float | None = None,
                 check_hint: str = "check with get_job before retrying"):
        url = self.base_url + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        data = None
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif json_body is not None:
            data = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as err:
            with err:
                if 300 <= err.code < 400:
                    raise JobStoreError(
                        f"job-store answered {err.code} (a redirect), not JSON; "
                        "it may predate the API this server needs",
                        status=err.code) from None
                payload = _error_payload(err)
                raise JobStoreError(_error_message(err, payload), status=err.code,
                                    payload=payload) from None
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException) as err:
            # HTTPException covers a response cut short (IncompleteRead) or
            # malformed. For a POST the write may already have committed, so
            # say so rather than invite a blind retry.
            if method == "POST":
                raise JobStoreError(
                    f"no complete answer from the job-store ({type(err).__name__}); "
                    f"the write may or may not have happened: {check_hint}") from None
            raise JobStoreError(f"job-store unreachable: {err}") from None
        # A write answers with a JSON receipt ({"id", "status"}); anything
        # else means we can't tell whether it committed. Say so for POSTs.
        uncertain = ("; the write may or may not have happened: "
                     + check_hint) if method == "POST" else ""
        if not body:
            if method == "POST":
                raise JobStoreError("job-store sent an empty answer" + uncertain)
            return {}
        try:
            return json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise JobStoreError("job-store returned non-JSON (is JOB_STORE_URL "
                                "pointing at the job-store?)" + uncertain) from None

    # -- reads -----------------------------------------------------------------

    def list_jobs(self, *, status=None, gated=None, since=None, limit=None):
        params = {"status": status, "since": since, "limit": limit,
                  "gated": None if gated is None else int(bool(gated))}
        return self._request("GET", "/jobs", params=params)

    def get_job(self, job_id: int):
        return self._request("GET", f"/jobs/{int(job_id)}")

    def get_score(self, url: str):
        """Cached score for a URL, or None if the job-store hasn't scored it.
        GET only: this never triggers a paid scoring call."""
        try:
            return self._request("GET", "/jobs/score", params={"url": url})
        except JobStoreError as err:
            if err.status == 404:
                return None
            raise

    def seen(self, url: str):
        return self._request("GET", "/jobs/seen", params={"url": url})

    def companies(self):
        return self._request("GET", "/companies.json")

    # -- writes (each records a decision the user made) ----------------------

    def dismiss(self, job_id: int, expected_url: str):
        self._require_write_api()
        return self._request("POST", f"/jobs/{int(job_id)}/dismiss",
                             form={"expected_url": expected_url})

    def record_outcome(self, job_id: int, fields: dict, expected_url: str):
        """A patch: the job-store changes only the fields sent."""
        self._require_write_api()
        return self._request("POST", f"/jobs/{int(job_id)}/outcome",
                             form={**fields, "expected_url": expected_url})

    def submit(self, *, url: str, title: str, description: str,
               company: str | None, discovered_by: str, posted_at: str | None = None):
        """POST /jobs/score: store the posting and score it (one paid call,
        unless the job-store already holds a score for this exact URL)."""
        return self._request(
            "POST", "/jobs/score", timeout=SUBMIT_TIMEOUT_SEC,
            json_body=_submit_payload(url, title, description, company, discovered_by,
                                      posted_at),
            check_hint="check with is_seen before submitting it again")

    def mark_applied(self, job_id: int, expected_url: str, branch: str | None = None):
        self._require_write_api()
        form = {"expected_url": expected_url}
        if branch:
            form["branch"] = branch
        return self._request("POST", f"/jobs/{int(job_id)}/apply", form=form)


# -- submissions (paid) ------------------------------------------------------

def _submit_payload(url, title, description, company, discovered_by, posted_at=None):
    """The only fields a submission sends. Never `force` (re-scoring a known
    posting is the main way to waste money) and never `fit_score`/`analysis`
    (the job-store would store a caller-supplied score as if it were real)."""
    # strict: the job-store must take the posting from the ATS's own URL, not
    # a page that merely carries its id, so a submission can't occupy a real
    # listing's key with other content.
    payload = {"url": url, "title": title, "description": description,
               "discovered_by": discovered_by, "strict": True}
    if company:
        payload["company"] = company
    if posted_at:
        payload["posted_at"] = posted_at
    return payload


def _error_payload(err: urllib.error.HTTPError) -> dict:
    try:
        payload = json.loads(err.read(4096))
        return payload if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001 - a body we can't parse is still an error
        return {}


def _error_message(err: urllib.error.HTTPError, payload: dict) -> str:
    if payload.get("error"):
        return f"job-store {err.code}: {payload['error']}"
    return f"job-store {err.code}"
