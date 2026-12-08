"""Tests for .github/scripts/report_run.py (ADR-0029): a record for every outcome, Pushover only
for failures and recoveries, and never a failed job."""

import datetime as dt
import importlib.util
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

PATH = Path(__file__).parents[2] / ".github" / "scripts" / "report_run.py"
_spec = importlib.util.spec_from_file_location("report_run", PATH)
assert _spec is not None
assert _spec.loader is not None
rr = importlib.util.module_from_spec(_spec)
sys.modules["report_run"] = rr
_spec.loader.exec_module(rr)

NOW = dt.datetime(2026, 12, 8, 3, 30, tzinfo=dt.UTC)
PROVIDER = "projects/1/locations/global/workloadIdentityPools/records/providers/github-actions"

BASE_ENV = {
    "GITHUB_REPOSITORY": "owner/binance-futures-availability",
    "GITHUB_RUN_ID": "100",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_SHA": "abc123",
    "GH_TOKEN": "gh-token",
    "LATEST_DATE": "2026-12-07",
    "TOTAL_RECORDS": "2600000",
    "AVAILABLE_COUNT": "900000",
    "UNAVAILABLE_COUNT": "1700000",
    "VALIDATION_STATUS": "Passed",
    "RANKINGS_GENERATED": "true",
    "RANKINGS_ROWS": "640",
    "RUN_URL": "https://github.com/owner/binance-futures-availability/actions/runs/100",
    "TRIGGER": "schedule",
    "PUSHOVER_API_TOKEN": "po-token",
    "PUSHOVER_USER_KEY": "po-user",
    "RECORDS_GCP_PROJECT": "records-project",
    "RECORDS_WIF_PROVIDER": PROVIDER,
    "RECORDS_AREA": "test-area",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example/token?x=1",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req-token",
}


class FakeHttp:
    """Answers each endpoint the script calls and records every call."""

    def __init__(self, previous="success", firestore_status=200, sts_status=200, runs_status=200):
        self.calls = []
        self.previous = previous
        self.firestore_status = firestore_status
        self.sts_status = sts_status
        self.runs_status = runs_status

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, dict(headers), body))
        if url.endswith("/actions/runs/100"):
            return self.runs_status, {"run_started_at": "2026-12-08T03:00:00Z", "workflow_id": 7}
        if "/actions/workflows/7/runs" in url:
            runs = [
                {
                    "id": 100,
                    "status": "in_progress",
                    "conclusion": None,
                    "created_at": "2026-12-08T03:00:00Z",
                }
            ]
            if self.previous:
                runs.append(
                    {
                        "id": 99,
                        "status": "completed",
                        "conclusion": self.previous,
                        "created_at": "2026-12-07T03:00:00Z",
                    }
                )
                runs.append(
                    {
                        "id": 98,
                        "status": "completed",
                        "conclusion": "success",
                        "created_at": "2026-12-06T03:00:00Z",
                    }
                )
            return 200, {"workflow_runs": runs}
        if url.startswith("https://oidc.example/"):
            return 200, {"value": "github-jwt"}
        if url == rr.STS_URL:
            return self.sts_status, {"access_token": "fed-token"} if self.sts_status == 200 else {
                "error": "invalid_grant"
            }
        if url.endswith("documents:commit"):
            if self.firestore_status == 409:
                return 409, {"error": {"status": "ALREADY_EXISTS"}}
            return self.firestore_status, {} if self.firestore_status == 200 else {
                "error": {"message": "denied"}
            }
        if url == "https://api.pushover.net/1/messages.json":
            return 200, {"status": 1}
        raise AssertionError(f"unexpected call {method} {url}")

    def to(self, fragment):
        return [c for c in self.calls if fragment in c[1]]


def run(env_overrides=None, **http_kw):
    env = {**BASE_ENV, **(env_overrides or {})}
    fake = FakeHttp(**http_kw)
    assert rr.main(env=env, call=fake, now=NOW) == 0
    return fake


def committed_event(fake):
    ((_, _, headers, body),) = fake.to("documents:commit")
    assert headers["Authorization"] == "Bearer fed-token"
    write = json.loads(body)["writes"][0]
    assert write["currentDocument"] == {"exists": False}
    assert write["updateTransforms"] == [
        {"fieldPath": "received_at", "setToServerValue": "REQUEST_TIME"}
    ]
    return write["update"]


def pushover_form(fake):
    ((_, _, _, body),) = fake.to("api.pushover.net")
    return dict(urllib.parse.parse_qsl(body.decode()))


class TestRoutingByOutcome:
    def test_routine_success_writes_a_record_and_sends_no_push(self):
        fake = run({"JOB_STATUS": "success"})
        assert fake.to("api.pushover.net") == []
        fields = committed_event(fake)["fields"]
        assert fields["state"] == {"stringValue": "ok"}
        assert fields["exit_code"] == {"integerValue": "0"}
        assert fields["duration_ms"] == {"integerValue": str(30 * 60 * 1000)}
        assert "DB updated to 2026-12-07" in fields["summary"]["stringValue"]
        assert fields["extra"]["mapValue"]["fields"]["paged"] == {"booleanValue": False}

    def test_failure_pages_and_is_recorded(self):
        fake = run({"JOB_STATUS": "failure", "VALIDATION_STATUS": "Failed"})
        form = pushover_form(fake)
        assert form["title"] == "❌ DB Update Failed"
        assert form["priority"] == "0"
        assert form["url"] == BASE_ENV["RUN_URL"]
        fields = committed_event(fake)["fields"]
        assert fields["state"] == {"stringValue": "failed"}
        assert fields["extra"]["mapValue"]["fields"]["paged"] == {"booleanValue": True}

    def test_cancelled_pages_and_records_a_warning(self):
        fake = run({"JOB_STATUS": "cancelled"})
        assert pushover_form(fake)["title"] == "⚠️ DB Update Cancelled"
        assert committed_event(fake)["fields"]["state"] == {"stringValue": "warning"}

    @pytest.mark.parametrize("previous", ["failure", "cancelled", "timed_out"])
    def test_first_success_after_a_page_sends_recovered(self, previous):
        fake = run({"JOB_STATUS": "success"}, previous=previous)
        form = pushover_form(fake)
        assert form["title"].startswith("✅ DB Update Recovered")
        assert f"Recovered after: {previous}" in form["message"]
        extra = committed_event(fake)["fields"]["extra"]["mapValue"]["fields"]
        assert extra["previous_conclusion"] == {"stringValue": previous}

    def test_success_with_no_previous_run_sends_no_push(self):
        fake = run({"JOB_STATUS": "success"}, previous=None)
        assert fake.to("api.pushover.net") == []


class TestPageOnChange:
    """Owner's rule (2026-12-06): a failure pages only when it changes the state."""

    @pytest.mark.parametrize("status", ["failure", "cancelled"])
    @pytest.mark.parametrize("previous", ["failure", "cancelled", "timed_out", "startup_failure"])
    def test_repeat_of_a_paged_state_is_a_record_only(self, status, previous, capsys):
        fake = run({"JOB_STATUS": status}, previous=previous)
        assert fake.to("api.pushover.net") == []
        extra = committed_event(fake)["fields"]["extra"]["mapValue"]["fields"]
        assert extra["paged"] == {"booleanValue": False}
        assert extra["previous_conclusion"] == {"stringValue": previous}
        assert "already paged" in capsys.readouterr().out

    @pytest.mark.parametrize("previous", ["success", "skipped", "neutral"])
    def test_failure_after_a_run_that_did_not_page_pages(self, previous):
        fake = run({"JOB_STATUS": "failure"}, previous=previous)
        assert pushover_form(fake)["title"] == "❌ DB Update Failed"

    def test_failure_with_no_previous_run_pages(self):
        fake = run({"JOB_STATUS": "failure"}, previous=None)
        assert len(fake.to("api.pushover.net")) == 1

    def test_failure_pages_when_the_previous_run_is_unknown(self):
        fake = run({"JOB_STATUS": "failure"}, previous="failure", runs_status=500)
        assert len(fake.to("api.pushover.net")) == 1

    def test_a_failing_streak_pages_once_and_recovers_once(self):
        sequence = [
            ("success", "success"),
            ("failure", "success"),
            ("failure", "failure"),
            ("cancelled", "failure"),
            ("success", "cancelled"),
            ("success", "success"),
        ]
        pushes = []
        for status, previous in sequence:
            fake = run({"JOB_STATUS": status}, previous=previous)
            pushes.append(pushover_form(fake)["title"] if fake.to("api.pushover.net") else None)
            assert len(fake.to("documents:commit")) == 1  # every run is recorded
        assert pushes == [
            None,
            "❌ DB Update Failed",
            None,
            None,
            "✅ DB Update Recovered 2026-12-07",
            None,
        ]


class TestRecordWrite:
    def test_credential_exchange_uses_the_oidc_token_and_provider(self):
        fake = run({"JOB_STATUS": "success"})
        ((_, oidc_url, oidc_headers, _),) = fake.to("oidc.example")
        assert oidc_headers["Authorization"] == "bearer req-token"
        assert urllib.parse.quote(f"https://iam.googleapis.com/{PROVIDER}", safe="") in oidc_url
        ((_, _, _, sts_body),) = fake.to(rr.STS_URL)
        sts = json.loads(sts_body)
        assert sts["audience"] == f"//iam.googleapis.com/{PROVIDER}"
        assert sts["subject_token"] == "github-jwt"
        assert sts["subject_token_type"] == "urn:ietf:params:oauth:token-type:jwt"

    def test_document_name_and_schema(self):
        update = committed_event(run({"JOB_STATUS": "success"}))
        doc_id = update["name"].rsplit("/", 1)[1]
        assert (
            update["name"]
            == f"projects/records-project/databases/(default)/documents/events/{doc_id}"
        )
        assert len(doc_id) == 20
        assert set(doc_id) <= set(rr.CROCKFORD)
        f = update["fields"]
        assert f["schema"] == {"integerValue": "1"}
        assert f["area"] == {"stringValue": "test-area"}
        assert f["ts"] == {"timestampValue": "2026-12-08T03:30:00.000Z"}
        assert f["text"] == {"nullValue": None}
        assert f["run_id"] == {"stringValue": "100/1"}
        assert "received_at" not in f  # stamped by Firestore (REQUEST_TIME)

    def test_id_is_stable_per_run_attempt(self):
        a = committed_event(run({"JOB_STATUS": "success"}))["name"]
        b = committed_event(run({"JOB_STATUS": "success"}))["name"]
        c = committed_event(run({"JOB_STATUS": "success", "GITHUB_RUN_ATTEMPT": "2"}))["name"]
        assert a == b != c

    def test_already_exists_counts_as_delivered(self, capsys):
        run({"JOB_STATUS": "success"}, firestore_status=409)
        assert "already" in capsys.readouterr().out

    @pytest.mark.parametrize("var", ["RECORDS_GCP_PROJECT", "RECORDS_WIF_PROVIDER", "RECORDS_AREA"])
    def test_missing_variables_skip_the_record_with_a_warning(self, var, capsys):
        fake = run({"JOB_STATUS": "success", var: ""})
        assert fake.to("documents:commit") == []
        assert fake.to(rr.STS_URL) == []
        assert "::warning" in capsys.readouterr().out

    def test_missing_oidc_permission_warns_and_exits_zero(self, capsys):
        fake = run({"JOB_STATUS": "failure", "ACTIONS_ID_TOKEN_REQUEST_URL": ""})
        assert len(fake.to("api.pushover.net")) == 1  # the page still goes out
        assert "id-token: write" in capsys.readouterr().out

    @pytest.mark.parametrize("kw", [{"sts_status": 403}, {"firestore_status": 403}])
    def test_write_errors_never_fail_the_job(self, kw, capsys):
        run({"JOB_STATUS": "success"}, **kw)
        assert "not written" in capsys.readouterr().out

    def test_github_lookup_failure_still_records(self, capsys):
        fake = run({"JOB_STATUS": "success"}, runs_status=500)
        assert fake.to("api.pushover.net") == []
        assert committed_event(fake)["fields"]["duration_ms"] == {"nullValue": None}
        assert "run lookup failed" in capsys.readouterr().out


class TestAbsentValuesAreOmitted:
    def test_failure_before_stats_has_no_placeholder_text(self):
        env = {
            "JOB_STATUS": "failure",
            "LATEST_DATE": "",
            "TOTAL_RECORDS": "",
            "RANKINGS_GENERATED": "",
        }
        fake = run(env)
        form = pushover_form(fake)
        assert "Latest date" not in form["message"]
        assert "N/A" not in form["message"]
        fields = committed_event(fake)["fields"]
        assert "latest" not in fields["summary"]["stringValue"]
        assert fields["extra"]["mapValue"]["fields"]["total_records"] == {"nullValue": None}


def test_previous_conclusion_ignores_the_current_and_unfinished_runs():
    runs = [
        {"id": 5, "status": "in_progress", "created_at": "2026-12-08"},
        {"id": 4, "status": "queued", "created_at": "2026-12-07T12"},
        {"id": 3, "status": "completed", "conclusion": "failure", "created_at": "2026-12-07"},
        {"id": 2, "status": "completed", "conclusion": "success", "created_at": "2026-12-06"},
    ]
    assert rr.previous_conclusion(runs, 5) == "failure"
    assert rr.previous_conclusion(runs[:2], 5) is None
