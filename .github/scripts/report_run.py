#!/usr/bin/env python3
"""Report the outcome of one update-database run (ADR-0029, amends ADR-0022).

Every outcome becomes one record in the owner's records store (a Firestore ``events`` document, the
same schema the owner's other writers use). Pushover is kept only for what needs attention:

- failure or cancellation: paged when the previous completed run did not already page (page on change);
- success right after a run that paged: a "recovered" push, paired with that page;
- routine success: a record only, no push.

Credential: the job's own GitHub OIDC token, exchanged at Google STS through the records store's
workload identity pool (no stored key, no GitHub secret). Configuration is three repository variables,
``RECORDS_GCP_PROJECT``, ``RECORDS_WIF_PROVIDER`` and ``RECORDS_AREA`` (the store's area name, which
its schema requires); without them the record is skipped with a warning. Writing is append only: the document is created with ``exists: false``, and its id is
derived from the run, so a retry finds ALREADY_EXISTS and counts as delivered.

Best effort, never fails the job: every error is logged as a workflow warning and the exit code is 0.

Usage (from the workflow, with the env it sets): ``python .github/scripts/report_run.py``
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

SCHEMA = 1
SOURCE = "binance-futures-availability/update-database"
JOB = "update-database"
HOST = "github-actions"
SUMMARY_MAX = 500
TIMEOUT_S = 15
CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"
STS_URL = "https://sts.googleapis.com/v1/token"
FIRESTORE_URL = "https://firestore.googleapis.com/v1"
GITHUB_API = "https://api.github.com"
TIME_FIELDS = {"ts", "queued_at"}
# Conclusions of a previous run that sent a page; a success after one of them sends "recovered".
PAGED_CONCLUSIONS = {"failure", "cancelled", "timed_out", "startup_failure"}
STATE_FOR_STATUS = {"success": "ok", "failure": "failed", "cancelled": "warning"}

# (method, url, headers, body) -> (HTTP status, parsed JSON or {})
Http = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, Any]]


def warn(msg: str) -> None:
    """A workflow warning annotation: visible on the run page, never fails the step."""
    print(f"::warning title=report_run::{msg}")


def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> tuple[int, Any]:
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        status = e.code
    try:
        return status, json.loads(raw) if raw else {}
    except ValueError:
        return status, {}


def stable_id(key: str) -> str:
    """20 characters of the records store's id alphabet, derived from the run (not time-ordered)."""
    return "".join(CROCKFORD[b & 31] for b in hashlib.sha256(key.encode()).digest()[:20])


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def number_or_text(v: str | None) -> int | str | None:
    if v is None or v == "":
        return None
    return int(v) if v.isdigit() else v


def previous_conclusion(runs: list[Mapping[str, Any]], current_id: int) -> str | None:
    """Conclusion of the newest completed run of this workflow other than the current one."""
    done = [r for r in runs if r.get("id") != current_id and r.get("status") == "completed"]
    done.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return done[0].get("conclusion") if done else None


def _lines(*pairs: tuple[str, str | None]) -> str:
    """'Label: value' lines, leaving out every value that is absent."""
    return "\n".join(f"{label}: {value}" for label, value in pairs if value)


def pushover_notice(env: Mapping[str, str], previous: str | None) -> tuple[str, str, str] | None:
    """(title, message, sound) to push, or None when the run is a record only.

    Pages on change (owner's rule, 2026-12-06): a failure or cancellation pages only when the previous
    completed run did not already page; a repeat of a paged state is a record only. The first
    success after a paged run sends "Recovered", paired with that page. When the previous run is
    unknown (lookup failed, or no earlier run) a failure pages: missing a page is worse than a
    duplicate. The run link travels in Pushover's url field (send_pushover), so the body keeps to
    what the preview shows."""
    status = env.get("JOB_STATUS", "")
    latest = env.get("LATEST_DATE") or None
    validation = env.get("VALIDATION_STATUS") or None
    trigger = env.get("TRIGGER") or None
    if status == "success":
        if previous not in PAGED_CONCLUSIONS:
            return None
        body = _lines(
            ("Recovered after", previous), ("Database date", latest), ("Validation", validation)
        )
        return f"✅ DB Update Recovered {latest or ''}".rstrip(), body, "toy_story"
    if previous in PAGED_CONCLUSIONS:
        return None
    if status == "failure":
        body = _lines(("Validation", validation), ("Latest date", latest), ("Trigger", trigger))
        return "❌ DB Update Failed", f"Workflow failed\n{body}".rstrip(), "alien"
    body = _lines(("Job status", status), ("Trigger", trigger))
    return "⚠️ DB Update Cancelled", f"Workflow did not finish\n{body}".rstrip(), "mechanical"


def build_event(
    env: Mapping[str, str],
    *,
    now: dt.datetime,
    started_at: str | None,
    previous: str | None,
    paged: bool,
) -> dict[str, Any]:
    status = env.get("JOB_STATUS", "")
    state = STATE_FOR_STATUS.get(status, "warning")
    latest = env.get("LATEST_DATE") or None
    validation = env.get("VALIDATION_STATUS") or None
    if state == "ok":
        parts = [f"DB updated to {latest}" if latest else "DB updated"]
        if env.get("TOTAL_RECORDS"):
            parts.append(f"{env['TOTAL_RECORDS']} records")
        if env.get("AVAILABLE_COUNT"):
            parts.append(f"{env['AVAILABLE_COUNT']} available")
    else:
        parts = [f"update-database {status}" if status else "update-database did not finish"]
        if latest:
            parts.append(f"latest {latest}")
    if validation:
        parts.append(f"validation {validation}")
    if env.get("RANKINGS_GENERATED") == "true":
        parts.append(
            f"rankings {env.get('RANKINGS_ROWS')} symbols"
            if env.get("RANKINGS_ROWS")
            else "rankings generated"
        )
    elif state == "ok":
        parts.append("rankings not generated")
    summary = ", ".join(parts)
    if len(summary) > SUMMARY_MAX:
        summary = summary[: SUMMARY_MAX - 1] + "…"

    duration_ms = None
    if started_at:
        try:
            start = dt.datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            duration_ms = max(0, round((now - start).total_seconds() * 1000))
        except ValueError:
            duration_ms = None

    repo = env.get("GITHUB_REPOSITORY", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    attempt = env.get("GITHUB_RUN_ATTEMPT", "1")
    return {
        "schema": SCHEMA,
        "id": stable_id(f"{repo}/{run_id}/{attempt}/{JOB}"),
        "ts": iso(now),
        "area": env.get("RECORDS_AREA") or None,
        "source": SOURCE,
        "host": HOST,
        "job": JOB,
        "state": state,
        "exit_code": 0 if state == "ok" else None,  # GitHub exposes no job exit code
        "duration_ms": duration_ms,
        "summary": summary,
        "text": None,
        "text_sha256": None,
        "channel": None,
        "to": None,
        "run_id": f"{run_id}/{attempt}" if run_id else None,
        "url": env.get("RUN_URL") or None,
        "extra": {
            "repository": repo,
            "trigger": env.get("TRIGGER") or None,
            "sha": env.get("GITHUB_SHA") or None,
            "latest_date": latest,
            "total_records": number_or_text(env.get("TOTAL_RECORDS")),
            "available_count": number_or_text(env.get("AVAILABLE_COUNT")),
            "unavailable_count": number_or_text(env.get("UNAVAILABLE_COUNT")),
            "validation": validation,
            "rankings_generated": env.get("RANKINGS_GENERATED") == "true",
            "rankings_rows": number_or_text(env.get("RANKINGS_ROWS")),
            "previous_conclusion": previous,
            "paged": paged,
        },
        "queued_at": iso(now),
    }


def encode_value(v: Any, key: str | None = None) -> dict[str, Any]:
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"timestampValue": v} if key in TIME_FIELDS else {"stringValue": v}
    if isinstance(v, list):
        return {"arrayValue": {"values": [encode_value(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: encode_value(x) for k, x in v.items()}}}
    raise TypeError(f"cannot store a {type(v).__name__}")


def commit_body(project: str, event: Mapping[str, Any]) -> dict[str, Any]:
    """One create-only write (needs only datastore.entities.create); Firestore stamps received_at."""
    name = f"projects/{project}/databases/(default)/documents/events/{event['id']}"
    return {
        "writes": [
            {
                "update": {
                    "name": name,
                    "fields": {k: encode_value(v, k) for k, v in event.items()},
                },
                "currentDocument": {"exists": False},
                "updateTransforms": [
                    {"fieldPath": "received_at", "setToServerValue": "REQUEST_TIME"}
                ],
            }
        ]
    }


def access_token(env: Mapping[str, str], provider: str, call: Http) -> str:
    """GitHub OIDC token -> Google STS federated access token (no service account)."""
    req_url, req_token = (
        env.get("ACTIONS_ID_TOKEN_REQUEST_URL"),
        env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN"),
    )
    if not req_url or not req_token:
        raise RuntimeError("no GitHub OIDC token (the job needs permissions: id-token: write)")
    audience = urllib.parse.quote(f"https://iam.googleapis.com/{provider}", safe="")
    status, j = call(
        "GET", f"{req_url}&audience={audience}", {"Authorization": f"bearer {req_token}"}, None
    )
    if status != 200 or not j.get("value"):
        raise RuntimeError(f"GitHub OIDC token request failed: HTTP {status}")
    body = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "audience": f"//iam.googleapis.com/{provider}",
        "scope": "https://www.googleapis.com/auth/datastore",
        "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "subject_token": j["value"],
    }
    status, j = call(
        "POST", STS_URL, {"Content-Type": "application/json"}, json.dumps(body).encode()
    )
    if status != 200 or not j.get("access_token"):
        raise RuntimeError(
            f"STS token exchange failed: HTTP {status} {j.get('error', '')} {j.get('error_description', '')}".strip()
        )
    return str(j["access_token"])


def write_record(event: Mapping[str, Any], env: Mapping[str, str], call: Http) -> str:
    """'written', 'already' or 'skipped: <why>'. Raises on a failed write."""
    missing = [
        k for k in ("RECORDS_GCP_PROJECT", "RECORDS_WIF_PROVIDER", "RECORDS_AREA") if not env.get(k)
    ]
    if missing:
        return f"skipped: repository variables not set: {', '.join(missing)}"
    project, provider = env["RECORDS_GCP_PROJECT"], env["RECORDS_WIF_PROVIDER"]
    token = access_token(env, provider, call)
    url = f"{FIRESTORE_URL}/projects/{project}/databases/(default)/documents:commit"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    status, j = call("POST", url, headers, json.dumps(commit_body(project, event)).encode())
    if status == 200:
        return "written"
    if status == 409 or (j.get("error") or {}).get("status") == "ALREADY_EXISTS":
        return "already"
    raise RuntimeError(
        f"Firestore commit failed: HTTP {status} {(j.get('error') or {}).get('message', '')}".strip()
    )


def send_pushover(env: Mapping[str, str], notice: tuple[str, str, str], call: Http) -> bool:
    token, user = env.get("PUSHOVER_API_TOKEN"), env.get("PUSHOVER_USER_KEY")
    if not token or not user:
        warn("Pushover credentials are missing; the page was not sent")
        return False
    title, message, sound = notice
    form = {
        "token": token,
        "user": user,
        "title": title,
        "message": message,
        "sound": sound,
        "priority": "0",
    }
    if env.get("RUN_URL"):
        form |= {"url": env["RUN_URL"], "url_title": "GitHub Actions run"}
    body = urllib.parse.urlencode(form).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    status, j = call("POST", "https://api.pushover.net/1/messages.json", headers, body)
    if status == 200:
        print(f"Pushover sent: {title}")
        return True
    warn(f"Pushover failed: HTTP {status} {j.get('errors', '')}")
    return False


def run_info(env: Mapping[str, str], call: Http) -> tuple[str | None, str | None]:
    """(this run's run_started_at, the previous completed run's conclusion), each None if unknown."""
    repo, run_id = env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_RUN_ID", "")
    if not repo or not run_id.isdigit():
        return None, None
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if env.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {env['GH_TOKEN']}"
    started = previous = None
    status, j = call("GET", f"{GITHUB_API}/repos/{repo}/actions/runs/{run_id}", headers, None)
    if status == 200:
        started = j.get("run_started_at")
        workflow_id = j.get("workflow_id")
        if workflow_id:
            url = f"{GITHUB_API}/repos/{repo}/actions/workflows/{workflow_id}/runs?per_page=10&exclude_pull_requests=true"
            status, j = call("GET", url, headers, None)
            if status == 200:
                previous = previous_conclusion(j.get("workflow_runs", []), int(run_id))
    if status != 200:
        warn(f"GitHub run lookup failed (HTTP {status}); no recovery notice is possible this run")
    return started, previous


def main(
    env: Mapping[str, str] = os.environ, call: Http = http, now: dt.datetime | None = None
) -> int:
    try:
        started, previous = run_info(env, call)
    except Exception as e:  # best effort: a lookup error must not stop the page or the record
        warn(f"GitHub run lookup error: {e}")
        started, previous = None, None

    notice = pushover_notice(env, previous)
    paged = False
    if notice is not None:
        try:
            paged = send_pushover(env, notice, call)
        except Exception as e:
            warn(f"Pushover error: {e}")
    else:
        why = (
            f"previous run ({previous}) already paged"
            if previous in PAGED_CONCLUSIONS
            else "routine success"
        )
        print(f"No Pushover ({why}): record only")

    event = build_event(
        env, now=now or dt.datetime.now(dt.UTC), started_at=started, previous=previous, paged=paged
    )
    try:
        result = write_record(event, env, call)
    except Exception as e:
        warn(f"record {event['id']} not written: {e}")
        return 0
    if result.startswith("skipped"):
        warn(f"record {event['id']} {result}")
    else:
        print(f"Record {event['id']} {result}: {event['state']} - {event['summary']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
