"""A small HTTP client for the job-store API.

The MCP server is a client of the job-store's HTTP API only: it never opens
the SQLite file, and it reaches the job-store the same way the poller does.
Stdlib `urllib`, blocking; server.py runs calls in a worker thread.

Two rules the job-store's history makes necessary:
- Always send `Accept: application/json`. The write routes answer JSON to API
  callers and redirect only browsers.
- Never follow a redirect. An older job-store answers a write with a 302 to
  `/`, and `/` renders the whole inbox, re-ranking every open row: the
  expensive page the health probes were moved off (#50). A 302 from a write
  means the write happened; it is reported as success and not followed.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TIMEOUT_SEC = 30
USER_AGENT = "job-store-mcp/0.1"


class JobStoreError(Exception):
    """The job-store answered with an error, or couldn't be reached."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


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

    # -- plumbing --------------------------------------------------------------

    def _request(self, method: str, path: str, *, params: dict | None = None,
                 form: dict | None = None):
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
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as err:
            with err:
                if method == "POST" and err.code in (302, 303):
                    return {"ok": True, "note": "job-store redirected; write accepted"}
                raise JobStoreError(_error_message(err), status=err.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            raise JobStoreError(f"job-store unreachable: {err}") from None
        try:
            return json.loads(body) if body else {}
        except json.JSONDecodeError:
            raise JobStoreError("job-store returned non-JSON; is JOB_STORE_URL "
                                "pointing at the job-store?") from None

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

    def dismiss(self, job_id: int):
        return self._request("POST", f"/jobs/{int(job_id)}/dismiss", form={})

    def record_outcome(self, job_id: int, fields: dict):
        return self._request("POST", f"/jobs/{int(job_id)}/outcome", form=fields)

    def mark_applied(self, job_id: int, branch: str | None = None):
        form = {"branch": branch} if branch else {}
        return self._request("POST", f"/jobs/{int(job_id)}/apply", form=form)


def _error_message(err: urllib.error.HTTPError) -> str:
    try:
        body = err.read(4096)
        payload = json.loads(body)
        if isinstance(payload, dict) and payload.get("error"):
            return f"job-store {err.code}: {payload['error']}"
    except Exception:  # noqa: BLE001 - a body we can't parse is still an error
        pass
    return f"job-store {err.code}"
