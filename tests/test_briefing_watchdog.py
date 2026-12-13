"""The watchdog re-dispatches a dropped daily run while its date can still be recovered."""

from __future__ import annotations

import io
import json
import re
import unittest
import urllib.error
import urllib.request
import urllib.response
from collections.abc import Callable, Mapping
from contextlib import redirect_stdout
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any
from unittest import mock

import briefing_watchdog as watchdog
import run_daily_briefing
import site_metrics

REPOSITORY = Path(__file__).resolve().parent.parent
WORKFLOW = (REPOSITORY / ".github/workflows/daily-briefing-watchdog.yml").read_text(encoding="utf-8")
DAILY_WORKFLOW = (REPOSITORY / ".github/workflows/daily-briefing.yml").read_text(encoding="utf-8")

TODAY = date(2026, 11, 16)
YESTERDAY = date(2026, 11, 15)
# November dates are on Eastern Standard Time, UTC-5.
MORNING = datetime(2026, 11, 16, 15, 0, tzinfo=UTC)  # 10:00 Eastern
AFTERNOON = datetime(2026, 11, 16, 21, 0, tzinfo=UTC)  # 16:00 Eastern
EVENING = datetime(2026, 11, 17, 0, 41, tzinfo=UTC)  # 19:41 Eastern
TOO_LATE = datetime(2026, 11, 17, 4, 30, tzinfo=UTC)  # 23:30 Eastern
HISTORY = frozenset({YESTERDAY - timedelta(days=1), YESTERDAY})


def _run(run_id: int, started: datetime, *, status: str = "completed", event: str = "workflow_dispatch",
         jobs: int | None = None, updated: datetime | None = None, title: str | None = None) -> watchdog.Run:
    if jobs is None and status in watchdog.UNFINISHED:
        jobs = 1
    if title is None:
        title = "Daily briefing single-day today" if event == "workflow_dispatch" else "Daily briefing"
    return watchdog.Run(run_id, event, status, title, started, updated or started + timedelta(minutes=7), jobs)


class DecideTests(unittest.TestCase):
    def test_recorded_date_needs_nothing(self) -> None:
        decision = watchdog.decide(now=EVENING, recorded=HISTORY | {TODAY}, runs=[])
        self.assertEqual((decision.dispatch, decision.cancel, decision.alerts), (False, (), ()))
        self.assertEqual(decision.target, TODAY)

    def test_waits_for_the_daily_dispatch_before_the_dispatch_window(self) -> None:
        decision = watchdog.decide(now=MORNING, recorded=HISTORY, runs=[])
        self.assertFalse(decision.dispatch)
        self.assertEqual(decision.alerts, ())
        self.assertIn("waiting until 10:30 Eastern for the daily dispatch", decision.reason)

    def test_dispatches_when_no_run_appeared_by_the_afternoon(self) -> None:
        decision = watchdog.decide(now=AFTERNOON, recorded=HISTORY, runs=[])
        self.assertTrue(decision.dispatch)
        self.assertEqual(decision.alerts, ())
        self.assertIn("by 10:30 Eastern", decision.reason)

    def test_dispatch_window_opens_at_10_30_eastern_standard_time(self) -> None:
        # 15:29 UTC on 2026-11-16 is 10:29 EST.
        before = watchdog.decide(now=datetime(2026, 11, 16, 15, 29, tzinfo=UTC), recorded=HISTORY, runs=[])
        at = watchdog.decide(now=datetime(2026, 11, 16, 15, 30, tzinfo=UTC), recorded=HISTORY, runs=[])
        self.assertEqual((before.target, before.dispatch), (TODAY, False))
        self.assertEqual((at.target, at.dispatch), (TODAY, True))

    def test_cancels_a_jobless_run_and_dispatches_at_once(self) -> None:
        # The 2026-11-11 failure: created, never given a job.
        orphan = _run(7, AFTERNOON - timedelta(minutes=61), status="queued", jobs=0)
        decision = watchdog.decide(now=AFTERNOON, recorded=HISTORY, runs=[orphan])
        self.assertTrue(decision.dispatch)
        self.assertEqual(decision.cancel, (7,))

    def test_a_jobless_run_younger_than_the_threshold_counts_as_live(self) -> None:
        fresh = _run(7, AFTERNOON - timedelta(minutes=30), status="queued", jobs=0)
        decision = watchdog.decide(now=AFTERNOON, recorded=HISTORY, runs=[fresh])
        self.assertEqual((decision.dispatch, decision.cancel), (False, ()))

    def test_any_live_run_blocks_dispatch_including_one_from_yesterday(self) -> None:
        # A run queued on the daily concurrency group behind a long one has no job yet either.
        long_running = _run(5, AFTERNOON - timedelta(hours=20), status="in_progress")
        waiting = _run(6, AFTERNOON - timedelta(hours=2), status="pending", jobs=0)
        decision = watchdog.decide(now=EVENING, recorded=HISTORY, runs=[long_running, waiting])
        self.assertEqual((decision.dispatch, decision.cancel), (False, ()))
        self.assertIn("run 5", decision.reason)

    def test_a_failed_daily_run_is_retried_without_waiting_for_the_dispatch_window(self) -> None:
        failed = _run(8, MORNING - timedelta(hours=1))
        self.assertTrue(watchdog.decide(now=MORNING, recorded=HISTORY, runs=[failed]).dispatch)

    def test_a_run_from_the_retired_github_schedule_still_counts_for_its_date(self) -> None:
        # Such a run can still be listed on the day the schedule is removed. It
        # covers its start date but is not a dispatched run.
        failed = _run(8, AFTERNOON - timedelta(hours=1), event="schedule")
        manual = [_run(9 + n, AFTERNOON - timedelta(minutes=50 - n), event="workflow_dispatch")
                  for n in range(watchdog.MAX_MANUAL_RUNS - 1)]
        decision = watchdog.decide(now=AFTERNOON, recorded=HISTORY, runs=[failed, *manual])
        self.assertTrue(decision.dispatch)

    def test_a_just_finished_run_gets_time_for_pages_to_serve_it(self) -> None:
        finished = _run(8, EVENING - timedelta(minutes=12), updated=EVENING - timedelta(minutes=5))
        decision = watchdog.decide(now=EVENING, recorded=HISTORY, runs=[finished])
        self.assertFalse(decision.dispatch)
        self.assertIn("finished less than", decision.reason)

    def test_a_failed_manual_run_is_retried_while_under_the_cap(self) -> None:
        # The 2026-11-19 failure: the recovery run also failed to deploy.
        manual = [_run(9 + n, EVENING - timedelta(hours=1 + n), event="workflow_dispatch")
                  for n in range(watchdog.MAX_MANUAL_RUNS - 1)]
        decision = watchdog.decide(now=EVENING, recorded=HISTORY, runs=manual)
        self.assertTrue(decision.dispatch)
        self.assertEqual(decision.alerts, ())

    def test_stops_dispatching_at_the_manual_run_cap(self) -> None:
        manual = [_run(9 + n, EVENING - timedelta(hours=1 + n), event="workflow_dispatch")
                  for n in range(watchdog.MAX_MANUAL_RUNS)]
        decision = watchdog.decide(now=EVENING, recorded=HISTORY, runs=manual)
        self.assertFalse(decision.dispatch)
        self.assertEqual(decision.alerts, (TODAY,))

    def test_a_stuck_manual_run_is_cancelled_and_replaced_under_the_cap(self) -> None:
        stuck = _run(9, EVENING - timedelta(hours=2), event="workflow_dispatch", status="queued", jobs=0)
        decision = watchdog.decide(now=EVENING, recorded=HISTORY, runs=[stuck])
        self.assertEqual((decision.dispatch, decision.cancel, decision.alerts), (True, (9,), ()))

    def test_a_stuck_manual_run_at_the_cap_is_cancelled_but_not_replaced(self) -> None:
        earlier = [_run(20 + n, EVENING - timedelta(hours=4 + n), event="workflow_dispatch")
                   for n in range(watchdog.MAX_MANUAL_RUNS - 1)]
        stuck = _run(9, EVENING - timedelta(hours=2), event="workflow_dispatch", status="queued", jobs=0)
        decision = watchdog.decide(now=EVENING, recorded=HISTORY, runs=[stuck, *earlier])
        self.assertEqual((decision.dispatch, decision.cancel, decision.alerts), (False, (9,), (TODAY,)))

    def test_late_evening_alerts_instead_of_dispatching(self) -> None:
        decision = watchdog.decide(now=TOO_LATE, recorded=HISTORY, runs=[])
        self.assertFalse(decision.dispatch)
        self.assertEqual(decision.alerts, (TODAY,))
        self.assertIn("next date", decision.reason)

    def test_unrecorded_yesterday_is_reported_once_it_cannot_be_recovered(self) -> None:
        recorded = frozenset({YESTERDAY - timedelta(days=1)})
        decision = watchdog.decide(now=MORNING, recorded=recorded, runs=[])
        self.assertEqual(decision.alerts, (YESTERDAY,))
        self.assertFalse(decision.dispatch)

    def test_yesterday_is_not_reported_while_its_run_is_still_going(self) -> None:
        just_after_midnight = datetime(2026, 11, 16, 5, 10, tzinfo=UTC)  # 00:10 Eastern
        late_run = _run(4, datetime(2026, 11, 16, 4, 55, tzinfo=UTC), status="in_progress")
        decision = watchdog.decide(now=just_after_midnight, recorded=frozenset({YESTERDAY - timedelta(days=1)}),
                                   runs=[late_run])
        self.assertEqual(decision.alerts, ())

    def test_a_new_ledger_does_not_report_dates_before_it(self) -> None:
        self.assertEqual(watchdog.decide(now=AFTERNOON, recorded=frozenset(), runs=[]).alerts, ())
        self.assertEqual(watchdog.decide(now=AFTERNOON, recorded=frozenset({TODAY}), runs=[]).alerts, ())

    def test_a_rerun_gets_the_full_hour_from_its_own_start(self) -> None:
        # GitHub keeps a re-run's created_at; the watchdog measures from the attempt's start.
        rerun = _run(7, AFTERNOON - timedelta(minutes=10), status="queued", jobs=0)
        decision = watchdog.decide(now=AFTERNOON, recorded=HISTORY, runs=[rerun])
        self.assertEqual((decision.dispatch, decision.cancel), (False, ()))

    def test_unrecorded_yesterday_waits_for_pages_after_its_run_finishes(self) -> None:
        after_midnight = datetime(2026, 11, 16, 5, 41, tzinfo=UTC)  # 00:41 Eastern
        late_run = _run(4, datetime(2026, 11, 16, 4, 50, tzinfo=UTC),
                        updated=datetime(2026, 11, 16, 5, 35, tzinfo=UTC))
        recorded = frozenset({YESTERDAY - timedelta(days=1)})
        self.assertEqual(watchdog.decide(now=after_midnight, recorded=recorded, runs=[late_run]).alerts, ())
        later = after_midnight + watchdog.SETTLE_AFTER
        self.assertEqual(watchdog.decide(now=later, recorded=recorded, runs=[late_run]).alerts, (YESTERDAY,))

    def test_a_manual_run_for_another_date_does_not_stand_in_for_today(self) -> None:
        other = _run(9, EVENING - timedelta(hours=1), event="workflow_dispatch",
                     title="Daily briefing single-day 2026-11-14")
        decision = watchdog.decide(now=EVENING, recorded=HISTORY, runs=[other])
        self.assertTrue(decision.dispatch)
        self.assertEqual(decision.alerts, ())

    def test_manual_runs_naming_today_count_toward_the_cap(self) -> None:
        explicit = [_run(9 + n, EVENING - timedelta(hours=1 + n), event="workflow_dispatch",
                         title="Daily briefing single-day 2026-11-16")
                    for n in range(watchdog.MAX_MANUAL_RUNS)]
        decision = watchdog.decide(now=EVENING, recorded=HISTORY, runs=explicit)
        self.assertFalse(decision.dispatch)
        self.assertEqual(decision.alerts, (TODAY,))


class CoversTests(unittest.TestCase):
    STARTED = AFTERNOON

    def _covers(self, title: str, day: date, event: str = "workflow_dispatch") -> bool:
        return watchdog.covers(_run(1, self.STARTED, event=event, title=title), day)

    def test_today_runs_and_retired_scheduled_runs_prepare_their_start_date(self) -> None:
        for title, event in (("Daily briefing", "schedule"), ("Daily briefing single-day today", "workflow_dispatch"),
                             ("Daily briefing", "workflow_dispatch")):
            with self.subTest(title=title, event=event):
                self.assertTrue(self._covers(title, TODAY, event))
                self.assertFalse(self._covers(title, YESTERDAY, event))

    def test_explicit_date_prepares_only_that_date(self) -> None:
        self.assertTrue(self._covers("Daily briefing single-day 2026-11-10", date(2026, 11, 10)))
        self.assertFalse(self._covers("Daily briefing single-day 2026-11-10", TODAY))
        for refused in ("Daily briefing single-day 2026-02-30", "Daily briefing single-day soon"):
            with self.subTest(title=refused):
                self.assertFalse(self._covers(refused, TODAY))

    def test_backfill_prepares_seven_dates_ending_on_its_start(self) -> None:
        self.assertTrue(self._covers(watchdog.BACKFILL_TITLE, TODAY))
        self.assertTrue(self._covers(watchdog.BACKFILL_TITLE, TODAY - timedelta(days=6)))
        self.assertFalse(self._covers(watchdog.BACKFILL_TITLE, TODAY - timedelta(days=7)))

    def test_titles_match_the_daily_workflow_run_name(self) -> None:
        run_name = DAILY_WORKFLOW.split("run-name: >-\n", 1)[1].split("\n\n", 1)[0]
        self.assertNotIn("event_name", run_name)
        self.assertIn(f"inputs.mode == 'backfill-7-days' && '{watchdog.BACKFILL_TITLE}'", run_name)
        self.assertIn(f"format('{watchdog.SINGLE_DAY_PREFIX}{{0}}', inputs.report_date || 'today')", run_name)


class DaylightTests(unittest.TestCase):
    def test_daylight_time_uses_the_eastern_date(self) -> None:
        # 02:30 UTC on 2026-07-02 is 22:30 EDT on 2026-07-01.
        decision = watchdog.decide(now=datetime(2026, 7, 2, 2, 30, tzinfo=UTC), recorded=frozenset(), runs=[])
        self.assertEqual(decision.target, date(2026, 7, 1))
        self.assertTrue(decision.dispatch)

    def test_dispatch_window_opens_at_10_30_eastern_daylight_time(self) -> None:
        # 14:29 UTC on 2026-07-01 is 10:29 EDT; the Worker dispatched at 09:30 EDT.
        before = watchdog.decide(now=datetime(2026, 7, 1, 14, 29, tzinfo=UTC), recorded=frozenset(), runs=[])
        at = watchdog.decide(now=datetime(2026, 7, 1, 14, 30, tzinfo=UTC), recorded=frozenset(), runs=[])
        self.assertEqual((before.target, before.dispatch), (date(2026, 7, 1), False))
        self.assertEqual((at.target, at.dispatch), (date(2026, 7, 1), True))


class FakeApi:
    def __init__(self, responses: Mapping[str, Any], fail_posts: Mapping[str, int] | None = None) -> None:
        self.responses = dict(responses)
        self.fail_posts = dict(fail_posts or {})
        self.gets: list[tuple[str, dict[str, str]]] = []
        self.posts: list[tuple[str, Mapping[str, object] | None]] = []

    def get(self, path: str, query: Mapping[str, str] | None = None) -> Any:
        self.gets.append((path, dict(query or {})))
        response = self.responses[path]
        return response(dict(query or {})) if callable(response) else response

    def post(self, path: str, body: Mapping[str, object] | None = None) -> None:
        if path in self.fail_posts:
            raise urllib.error.HTTPError(path, self.fail_posts[path], "refused", Message(), None)
        self.posts.append((path, body))


def _api_run(run_id: int, status: str, started: str = "2026-11-16T20:21:04Z") -> dict[str, object]:
    return {"id": run_id, "event": "workflow_dispatch", "status": status,
            "display_title": "Daily briefing single-day today",
            "created_at": "2026-11-10T20:21:04Z", "run_started_at": started, "updated_at": "2026-11-16T20:30:00Z"}


class ListRunsTests(unittest.TestCase):
    def test_counts_jobs_only_for_unfinished_runs_and_filters_by_attempt_start(self) -> None:
        api = FakeApi({
            "actions/workflows/daily-briefing.yml/runs": {"workflow_runs": [
                _api_run(1, "completed"), _api_run(2, "queued"),
                _api_run(3, "completed", started="2026-11-14T20:00:00Z"),
                _api_run(4, "in_progress", started="2026-11-13T20:00:00Z"),
            ]},
            "actions/runs/2/jobs": {"total_count": 0, "jobs": []},
            "actions/runs/4/jobs": {"total_count": 1, "jobs": []},
        })
        since = datetime(2026, 11, 15, 5, 0, tzinfo=UTC)
        runs = watchdog.list_runs(api, since)
        # Run 3 finished before ``since``; run 4 is older but still going.
        self.assertEqual([(run.id, run.jobs) for run in runs], [(1, None), (2, 0), (4, 1)])
        self.assertEqual(runs[0].started_at, datetime(2026, 11, 16, 20, 21, 4, tzinfo=UTC))
        self.assertEqual((runs[0].event, runs[0].title), ("workflow_dispatch", "Daily briefing single-day today"))
        self.assertEqual(api.gets[0][1], {"branch": "main", "per_page": "100"})

    def test_refuses_a_malformed_response(self) -> None:
        since = datetime(2026, 11, 15, tzinfo=UTC)
        for payload in ({}, {"workflow_runs": [{**_api_run(1, "queued"), "id": True}]},
                        {"workflow_runs": [{**_api_run(1, "completed"), "display_title": None}]},
                        {"workflow_runs": [{**_api_run(1, "completed"), "run_started_at": "2026-11-16T20:21:04"}]}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                watchdog.list_runs(FakeApi({"actions/workflows/daily-briefing.yml/runs": payload}), since)


class LedgerTests(unittest.TestCase):
    def test_reads_dates_from_the_current_ledger_schema(self) -> None:
        row = site_metrics.metrics_row(day=TODAY, disposition="blocked", provenance=None, semantic_audit=None,
                                       integrity=None, generation_failures=3, findings_count=0, advisory_findings=0)
        raw = json.dumps(site_metrics.ledger_payload([row])).encode()
        self.assertEqual(watchdog.recorded_dates(raw), frozenset({TODAY}))

    def test_refuses_another_ledger_schema(self) -> None:
        with self.assertRaises(ValueError):
            watchdog.recorded_dates(json.dumps({"schema_version": 1, "rows": []}).encode())


def _decision(**changes: object) -> watchdog.Decision:
    base: dict[str, Any] = {"target": TODAY, "dispatch": False, "cancel": (), "alerts": (), "reason": "test"}
    return watchdog.Decision(**{**base, **changes})


class ApplyTests(unittest.TestCase):
    def _apply(self, decision: watchdog.Decision, api: FakeApi) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            watchdog.apply(decision, api, run_url="https://github.com/o/r/actions/runs/1")
        return output.getvalue()

    def test_nothing_to_do_makes_no_calls(self) -> None:
        api = FakeApi({})
        self._apply(_decision(), api)
        self.assertEqual((api.gets, api.posts), ([], []))

    def test_dispatches_a_single_day_run_on_main(self) -> None:
        api = FakeApi({})
        self._apply(_decision(dispatch=True), api)
        self.assertEqual(api.posts, [("actions/workflows/daily-briefing.yml/dispatches",
                                      {"ref": "main", "inputs": {"mode": "single-day"}})])

    def test_a_refused_cancel_does_not_stop_the_dispatch(self) -> None:
        api = FakeApi({}, fail_posts={"actions/runs/7/cancel": 409})
        output = self._apply(_decision(dispatch=True, cancel=(7,)), api)
        self.assertIn("Could not cancel run 7: HTTP 409", output)
        self.assertEqual([path for path, _ in api.posts], ["actions/workflows/daily-briefing.yml/dispatches"])

    def test_opens_one_issue_per_missing_date(self) -> None:
        api = FakeApi({"issues": [
            {"title": "Daily briefing missing for 2026-11-15"},
            {"title": "Daily briefing missing for 2026-11-16", "pull_request": {}},
        ]})
        self._apply(_decision(alerts=(YESTERDAY, TODAY)), api)
        self.assertEqual([body["title"] for _, body in api.posts if body],
                         ["Daily briefing missing for 2026-11-16"])
        body = api.posts[0][1]
        assert body is not None
        self.assertIn("cannot be regenerated", str(body["body"]))
        self.assertIn("https://github.com/o/r/actions/runs/1", str(body["body"]))

    def test_finds_an_existing_issue_on_a_later_page(self) -> None:
        def pages(query: dict[str, str]) -> list[dict[str, object]]:
            if query["page"] == "1":
                return [{"title": f"Unrelated {n}"} for n in range(watchdog.ISSUE_PAGE_SIZE)]
            return [{"title": "Daily briefing missing for 2026-11-16"}]
        api = FakeApi({"issues": pages})
        self._apply(_decision(alerts=(TODAY,)), api)
        self.assertEqual(api.posts, [])
        self.assertEqual([query["page"] for _, query in api.gets], ["1", "2"])

    def test_refuses_to_open_an_issue_without_seeing_every_page(self) -> None:
        full = [{"title": "Unrelated"}] * watchdog.ISSUE_PAGE_SIZE
        api = FakeApi({"issues": full})
        with self.assertRaises(ValueError):
            self._apply(_decision(alerts=(TODAY,)), api)
        self.assertEqual(api.posts, [])


class GitHubApiTests(unittest.TestCase):
    def test_requires_a_repository_and_token(self) -> None:
        for repository, token in (("", "t"), ("owner/name/extra", "t"), ("owner/name", "")):
            with self.subTest(repository=repository), self.assertRaises(ValueError):
                watchdog.GitHubApi(repository, token)


class WatchdogWorkflowTests(unittest.TestCase):
    def test_runs_hourly_and_manual_runs_default_to_dry_run(self) -> None:
        triggers = WORKFLOW.split("permissions:", 1)[0]
        self.assertIn('cron: "41 * * * *"', triggers)
        dry_run = triggers.split("      dry_run:\n", 1)[1]
        self.assertIn("        default: true", dry_run)
        self.assertIn("        type: boolean", dry_run)
        for automatic_trigger in ("push:", "pull_request:"):
            self.assertNotIn(automatic_trigger, triggers)

    def test_permissions_cover_only_dispatch_cancel_and_issues(self) -> None:
        permissions = WORKFLOW.split("permissions:\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(sorted(line.strip() for line in permissions.splitlines()),
                         ["actions: write", "contents: read", "issues: write"])

    def test_uses_no_secrets_and_checks_out_main_without_credentials(self) -> None:
        self.assertNotIn("secrets.", WORKFLOW)
        self.assertIn("          ref: main\n          persist-credentials: false", WORKFLOW)
        self.assertIn("python3 -S briefing_watchdog.py $DRY_RUN", WORKFLOW)
        for action in re.findall(r"uses: (\S+)", WORKFLOW):
            self.assertRegex(action, r"@[0-9a-f]{40}$")

    def test_dispatched_mode_is_one_the_daily_workflow_accepts(self) -> None:
        self.assertIn("workflow_dispatch:", DAILY_WORKFLOW)
        self.assertIn("          - single-day", DAILY_WORKFLOW)
        self.assertTrue((REPOSITORY / ".github/workflows" / watchdog.WORKFLOW_FILE).is_file())


# Health checks. The chain is read from run_daily_briefing, so these tests hold
# for any chain of three or more models.
CHAIN = tuple(candidate.model for candidate in run_daily_briefing.PRODUCTION_MODEL_CHAIN)
LAST = len(CHAIN)
START = date(2026, 12, 11)


def _day(offset: int) -> date:
    return START + timedelta(days=offset)


def _row(day: date, *, attempt: int | None = 1, count: int | None = None, blocked: int | None = None,
         model: str | None = None, repair: str = "none") -> dict[str, Any]:
    """A validated ledger row. ``repair`` is none, failed, rejected, or applied."""
    row: dict[str, Any] = dict.fromkeys(site_metrics.ROW_FIELDS)
    row.update(date=day.isoformat(), disposition="ready", findings_count=0, advisory_findings=0)
    if blocked is not None:
        row.update(disposition="blocked", failed_attempts=blocked or None,
                   fallback_used=(blocked > 1) if blocked else None)
        return site_metrics.parse_row(row)
    assert attempt is not None
    row.update(attempt_index=attempt, attempt_count=count or LAST, failed_attempts=attempt - 1,
               fallback_used=attempt > 1, provider="openrouter",
               model=model or (CHAIN[attempt - 1] if attempt <= LAST else "other/model"),
               review_status="complete", review_complete=True, flags_raised=2, flags_confirmed=1,
               repair_decision="original_retained")
    costs = {"initial_review": 0.03, "repair_generation": None, "followup_review": None}
    if repair == "failed":
        costs["repair_generation"] = 0
    elif repair in ("rejected", "applied"):
        costs.update(repair_generation=0.002, followup_review=0.03)
        row["followup_status"] = "complete"
        if repair == "applied":
            row["repair_decision"] = "repaired_applied"
    else:
        assert repair == "none"
    row["phase_costs_usd"] = costs
    return site_metrics.parse_row(row)


def _ledger(rows: list[dict[str, Any]]) -> bytes:
    return json.dumps(site_metrics.ledger_payload(rows)).encode()


class ChainAlertTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertGreaterEqual(LAST, 3, "the mixed-position tests need a third chain position")

    def _titles(self, rows: list[dict[str, Any]]) -> list[str]:
        return [alert.title for alert in watchdog.chain_alerts(rows, CHAIN)]

    def test_two_failed_dates_do_not_alert_and_three_do(self) -> None:
        healthy = _row(_day(-1))
        two = [healthy, _row(_day(0), attempt=2), _row(_day(1), attempt=2)]
        self.assertEqual(self._titles(two), [])
        three = [*two, _row(_day(2), attempt=2)]
        self.assertEqual(self._titles(three), [f"Model chain position 1 failing since {_day(0)}"])

    def test_the_title_keeps_the_first_date_while_the_streak_grows(self) -> None:
        rows = [_row(_day(n), attempt=2) for n in range(3)]
        first = self._titles(rows)
        rows += [_row(_day(n), attempt=2) for n in range(3, 6)]
        self.assertEqual(self._titles(rows), first)
        self.assertEqual(first, [f"Model chain position 1 failing since {_day(0)}"])

    def test_a_success_ends_the_streak_and_a_new_streak_has_a_new_start(self) -> None:
        rows = [_row(_day(0), attempt=2), _row(_day(1), attempt=2), _row(_day(2)),
                *(_row(_day(n), attempt=2) for n in range(3, 6))]
        self.assertEqual(self._titles(rows), [f"Model chain position 1 failing since {_day(3)}"])

    def test_a_date_with_no_row_neither_extends_nor_breaks_a_streak(self) -> None:
        rows = [_row(_day(0), attempt=2), _row(_day(2), attempt=2)]
        self.assertEqual(self._titles(rows), [])
        rows.append(_row(_day(3), attempt=2))
        self.assertEqual(self._titles(rows), [f"Model chain position 1 failing since {_day(0)}"])

    def test_a_row_for_another_chain_length_ends_the_look_back(self) -> None:
        other = _row(_day(0), attempt=2, count=LAST + 1, model=CHAIN[1])
        rows = [other, _row(_day(1), attempt=2), _row(_day(2), attempt=2)]
        self.assertEqual(self._titles(rows), [])
        rows.append(_row(_day(3), attempt=2))
        self.assertEqual(self._titles(rows), [f"Model chain position 1 failing since {_day(1)}"])
        longer_blocked = _row(_day(0), blocked=LAST + 1)
        self.assertEqual(watchdog.chain_streak([longer_blocked], 1, LAST), [])

    def test_a_blocked_date_counts_for_the_positions_its_failures_reach(self) -> None:
        rows = [_row(_day(0), attempt=3), _row(_day(1), blocked=LAST), _row(_day(2), attempt=3)]
        self.assertEqual(self._titles(rows), [f"Model chain position {p} failing since {_day(0)}" for p in (1, 2)])
        # The spending allowance stopped this blocked date after the first model.
        rows[1] = _row(_day(1), blocked=1)
        self.assertEqual(self._titles(rows), [f"Model chain position 1 failing since {_day(0)}"])

    def test_a_blocked_date_with_no_recorded_failures_is_not_a_failure(self) -> None:
        rows = [_row(_day(0), attempt=2), _row(_day(1), blocked=0), _row(_day(2), attempt=2)]
        self.assertEqual(self._titles(rows), [])

    def test_positions_one_and_two_failing_open_two_issues(self) -> None:
        rows = [_row(_day(n), attempt=3) for n in range(3)]
        alerts = watchdog.chain_alerts(rows, CHAIN)
        self.assertEqual([alert.title for alert in alerts],
                         [f"Model chain position {p} failing since {_day(0)}" for p in (1, 2)])
        self.assertIn(f"The model now at that position in PRODUCTION_MODEL_CHAIN is {CHAIN[1]}.", alerts[1].body)
        self.assertIn(f"- {_day(2)}: published by {CHAIN[2]} at chain position 3", alerts[1].body)

    def test_the_body_names_only_chain_models_and_blocked_dates(self) -> None:
        rows = [_row(_day(0), attempt=2, model="someone@example/model"), _row(_day(1), blocked=LAST),
                _row(_day(2), attempt=2)]
        body = watchdog.chain_alerts(rows, CHAIN)[0].body
        self.assertIn(f"- {_day(0)}: published by a model not in the current chain at chain position 2", body)
        self.assertIn(f"- {_day(1)}: blocked after {LAST} chain models failed", body)
        self.assertNotIn("@", body)

    def test_a_long_streak_lists_only_the_recent_dates(self) -> None:
        rows = [_row(_day(n), attempt=2) for n in range(watchdog.MAX_LISTED_DAYS + 2)]
        body = watchdog.chain_alerts(rows, CHAIN)[0].body
        self.assertIn("- 2 earlier dates not listed", body)
        self.assertNotIn(f"- {_day(1)}:", body)

    def test_refuses_a_chain_model_outside_the_id_pattern(self) -> None:
        with self.assertRaises(ValueError):
            watchdog.chain_alerts([], (*CHAIN[:-1], "@someone/model"))

    def test_a_patched_chain_changes_which_rows_count(self) -> None:
        rows = [_row(_day(n), attempt=2) for n in range(3)]
        self.assertEqual(watchdog.chain_alerts(rows, (*CHAIN, "extra/model")), [])


class RepairAlertTests(unittest.TestCase):
    def _titles(self, rows: list[dict[str, Any]]) -> list[str]:
        return [alert.title for alert in watchdog.repair_alerts(rows)]

    def test_outcome_of_each_kind_of_day(self) -> None:
        self.assertIsNone(watchdog.repair_outcome(_row(START)))
        self.assertTrue(watchdog.repair_outcome(_row(START, repair="failed")))
        self.assertFalse(watchdog.repair_outcome(_row(START, repair="rejected")))
        self.assertFalse(watchdog.repair_outcome(_row(START, repair="applied")))
        self.assertIsNone(watchdog.repair_outcome(_row(START, blocked=LAST)))

    def test_two_failed_repairs_do_not_alert_and_three_do(self) -> None:
        rows = [_row(_day(-1), repair="applied"), _row(_day(0), repair="failed"), _row(_day(1), repair="failed")]
        self.assertEqual(self._titles(rows), [])
        rows.append(_row(_day(2), repair="failed"))
        self.assertEqual(self._titles(rows), [f"Briefing repairs failing since {_day(0)}"])

    def test_dates_without_a_repair_attempt_are_skipped(self) -> None:
        # The December 2026 pattern: a day with nothing to repair between failed repairs.
        rows = [_row(_day(0), repair="failed"), _row(_day(1)), _row(_day(2), repair="failed"),
                _row(_day(3), blocked=LAST), _row(_day(4), repair="failed")]
        self.assertEqual(self._titles(rows), [f"Briefing repairs failing since {_day(0)}"])

    def test_a_reviewed_and_rejected_candidate_ends_the_streak(self) -> None:
        rows = [_row(_day(0), repair="failed"), _row(_day(1), repair="rejected"),
                _row(_day(2), repair="failed"), _row(_day(3), repair="failed")]
        self.assertEqual(self._titles(rows), [])

    def test_the_body_lists_each_failed_date(self) -> None:
        rows = [_row(_day(n), repair="failed") for n in range(3)]
        body = watchdog.repair_alerts(rows)[0].body
        for n in range(3):
            self.assertIn(f"- {_day(n)}: repair attempted; no candidate reached follow-up review", body)


def _model_entry(model_id: str, expires: str | None = None) -> dict[str, object]:
    return {"id": model_id, "name": "ignored", "expiration_date": expires}


def _model_list(*entries: dict[str, object], filler: int = watchdog.MIN_LISTED_MODELS) -> dict[str, Any]:
    data = [*entries, *(_model_entry(f"filler/model-{n}") for n in range(filler))]
    return {"data": data, "total_count": len(data), "links": {"next": None}}


def _raw(payload: object) -> bytes:
    return json.dumps(payload).encode()


MODELS = watchdog.Models(CHAIN, CHAIN, ("judge/one", "judge/two"))
HEALTHY = [_model_entry(model) for model in (*CHAIN, *MODELS.judges)]


class ModelListTests(unittest.TestCase):
    def _titles(self, *entries: dict[str, object]) -> list[str]:
        listing = watchdog.parse_model_list(_raw(_model_list(*entries)))
        return [alert.title for alert in watchdog.listing_alerts(listing, MODELS)]

    def test_a_healthy_list_asks_for_nothing(self) -> None:
        self.assertEqual(self._titles(*HEALTHY), [])

    def test_a_missing_chain_model_is_reported(self) -> None:
        self.assertEqual(self._titles(*HEALTHY[1:]), [f"Model {CHAIN[0]} is no longer listed on OpenRouter"])

    def test_a_missing_judge_is_not_reported(self) -> None:
        # The public list does not carry the Decisions API judges.
        self.assertEqual(self._titles(*HEALTHY[:LAST]), [])

    def test_an_expiration_date_is_reported_for_chain_models_and_judges(self) -> None:
        entries = [*HEALTHY]
        entries[1] = _model_entry(CHAIN[1], "2026-12-31")
        entries[LAST] = _model_entry(MODELS.judges[0], "2027-01-15")
        self.assertEqual(self._titles(*entries), [f"Model {CHAIN[1]} expires on OpenRouter on 2026-12-31",
                                                  f"Model {MODELS.judges[0]} expires on OpenRouter on 2027-01-15"])

    def test_refuses_a_malformed_or_partial_list(self) -> None:
        complete = _model_list(*HEALTHY)
        malformed: list[object] = [
            [], {"data": {}}, {**complete, "total_count": len(complete["data"]) + 1},
            {**complete, "total_count": str(len(complete["data"]))},
            {**complete, "links": {"next": "/api/v1/models?page=2"}}, {**complete, "links": {}},
            {key: value for key, value in complete.items() if key != "links"},
            _model_list(*HEALTHY, filler=watchdog.MIN_LISTED_MODELS - len(HEALTHY) - 1),
            _model_list(*HEALTHY, {"name": "no id", "expiration_date": None}),
            _model_list(*HEALTHY, {"id": "no/expiration-key"}),
            _model_list(*HEALTHY, _model_entry(CHAIN[0])),
            _model_list(*HEALTHY, _model_entry("x/y", "2026-12-31T00:00:00Z")),
            _model_list(*HEALTHY, _model_entry("x/y", "2026-02-30")),
            _model_list(*HEALTHY, {"id": "x/y", "expiration_date": 20261231}),
        ]
        for payload in malformed:
            with self.subTest(payload=str(payload)[:80]), self.assertRaises(ValueError):
                watchdog.parse_model_list(_raw(payload))
        with self.assertRaises(ValueError):
            watchdog.parse_model_list(_raw(complete)[:-10])

    def test_configured_models_match_the_id_pattern(self) -> None:
        models = watchdog.production_models()
        self.assertEqual(models.chain, CHAIN)
        self.assertEqual(set(models.listed) - set(CHAIN), set(models.listed[LAST:]))
        self.assertEqual(len(models.judges), 2)
        with self.assertRaises(ValueError):
            watchdog.Models(CHAIN, CHAIN, ("Judge/Upper",))


class FakeHttps(urllib.request.HTTPSHandler):
    def __init__(self, status: int = 200, body: bytes = b"", headers: Mapping[str, str] | None = None) -> None:
        super().__init__()
        self.status, self.body, self.headers = status, body, dict(headers or {})
        self.requests: list[urllib.request.Request] = []

    def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
        self.requests.append(req)
        headers = Message()
        for name, value in self.headers.items():
            headers[name] = value
        response = urllib.response.addinfourl(io.BytesIO(self.body), headers, req.full_url, self.status)
        response.msg = "fake"  # type: ignore[attr-defined]
        return response


class FetchModelListTests(unittest.TestCase):
    def test_fetches_the_fixed_url_without_credentials(self) -> None:
        handler = FakeHttps(body=b"{}")
        self.assertEqual(watchdog.fetch_model_list(handler), b"{}")
        request = handler.requests[0]
        self.assertEqual(request.full_url, "https://openrouter.ai/api/v1/models")
        # urllib adds Host itself; nothing else, such as Authorization or Cookie, is sent.
        self.assertEqual({name.lower() for name, _ in request.header_items()}, {"accept", "host", "user-agent"})
        self.assertEqual(request.get_header("User-agent"), watchdog.USER_AGENT)

    def test_refuses_an_oversized_response(self) -> None:
        with mock.patch.object(watchdog, "MAX_MODEL_LIST_BYTES", 10), self.assertRaises(ValueError):
            watchdog.fetch_model_list(FakeHttps(body=b"x" * 11))

    def test_does_not_follow_a_redirect(self) -> None:
        handler = FakeHttps(status=302, headers={"Location": "https://example.com/models"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            watchdog.fetch_model_list(handler)
        caught.exception.close()
        self.assertEqual(len(handler.requests), 1)


def _failing() -> bytes:
    raise urllib.error.URLError("offline")


class HealthAlertTests(unittest.TestCase):
    STREAK = _ledger([_row(_day(n), attempt=2, repair="failed") for n in range(3)])

    def _health(self, ledger: bytes, fetch: Callable[[], bytes],
                load: Callable[[], watchdog.Models] = lambda: MODELS) -> tuple[list[str], str]:
        output = io.StringIO()
        with redirect_stdout(output):
            alerts = watchdog.health_alerts(ledger, load_models=load, fetch_models=fetch)
        return [alert.title for alert in alerts], output.getvalue()

    def test_runs_all_three_checks(self) -> None:
        titles, _ = self._health(self.STREAK, lambda: _raw(_model_list(*HEALTHY[1:])))
        self.assertEqual(titles, [f"Model chain position 1 failing since {_day(0)}",
                                  f"Briefing repairs failing since {_day(0)}",
                                  f"Model {CHAIN[0]} is no longer listed on OpenRouter"])

    def test_a_failed_fetch_skips_only_the_model_list_check(self) -> None:
        titles, output = self._health(self.STREAK, _failing)
        self.assertEqual(len(titles), 2)
        self.assertIn("::warning::Skipped the OpenRouter model list check after URLError", output)

    def test_an_unreadable_ledger_skips_only_the_ledger_checks(self) -> None:
        titles, output = self._health(b"{", lambda: _raw(_model_list(*HEALTHY[1:])))
        self.assertEqual(titles, [f"Model {CHAIN[0]} is no longer listed on OpenRouter"])
        self.assertIn("Skipped the generation streak check after JSONDecodeError", output)
        self.assertIn("Skipped the repair streak check after JSONDecodeError", output)

    def test_unloadable_models_skip_the_checks_that_need_them(self) -> None:
        def broken() -> watchdog.Models:
            raise ImportError("broken")
        titles, output = self._health(self.STREAK, lambda: _raw(_model_list(*HEALTHY)), broken)
        self.assertEqual(titles, [f"Briefing repairs failing since {_day(0)}"])
        self.assertEqual(output.count("after ImportError"), 2)


class OpenAlertTests(unittest.TestCase):
    ALERT = watchdog.IssueRequest("Model chain position 1 failing since 2026-12-11", "Body.\n")

    def _open(self, api: FakeApi, alerts: tuple[watchdog.IssueRequest, ...] = (ALERT,)) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            watchdog.open_alerts(alerts, api, run_url="https://github.com/o/r/actions/runs/1")
        return output.getvalue()

    def test_opens_a_new_issue_with_the_run_link(self) -> None:
        api = FakeApi({"issues": [{"title": self.ALERT.title, "pull_request": {}}]})
        self._open(api, (self.ALERT, self.ALERT))
        self.assertEqual(api.posts, [("issues", {"title": self.ALERT.title,
                                                 "body": "Body.\n\nWatchdog run: https://github.com/o/r/actions/runs/1\n"})])
        self.assertEqual(api.gets[0][1]["state"], "all")

    def test_an_open_or_closed_issue_with_the_title_suppresses_a_new_one(self) -> None:
        for state in ("open", "closed"):
            with self.subTest(state=state):
                api = FakeApi({"issues": [{"title": self.ALERT.title, "state": state}]})
                self._open(api)
                self.assertEqual(api.posts, [])

    def test_too_many_issues_to_check_opens_nothing_and_does_not_raise(self) -> None:
        api = FakeApi({"issues": [{"title": "Unrelated"}] * watchdog.ISSUE_PAGE_SIZE})
        output = self._open(api)
        self.assertEqual(api.posts, [])
        self.assertIn("::warning::Could not open health issues after ValueError", output)

    def test_no_alerts_make_no_calls(self) -> None:
        api = FakeApi({})
        self._open(api, ())
        self.assertEqual((api.gets, api.posts), ([], []))


class MainTests(unittest.TestCase):
    """main applies the missed-run decision first and keeps it whatever the health checks do."""

    LEDGER = _ledger([_row(_day(n), attempt=2) for n in range(3)])

    def _main(self, argv: list[str], api: FakeApi, fetch_models: Callable[[], bytes],
              decision: watchdog.Decision) -> str:
        output = io.StringIO()
        env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "t", "GITHUB_RUN_ID": "1"}
        with (mock.patch.dict("os.environ", env), redirect_stdout(output),
              mock.patch.object(watchdog, "GitHubApi", return_value=api),
              mock.patch.object(watchdog, "fetch_ledger", return_value=self.LEDGER),
              mock.patch.object(watchdog, "list_runs", return_value=[]),
              mock.patch.object(watchdog, "decide", return_value=decision),
              mock.patch.object(watchdog, "fetch_model_list", fetch_models)):
            self.assertEqual(watchdog.main(argv), 0)
        return output.getvalue()

    def test_a_failing_health_check_does_not_change_the_missed_run_outcome(self) -> None:
        api = FakeApi({"issues": []})
        output = self._main([], api, _failing, _decision(dispatch=True))
        self.assertEqual(api.posts[0], ("actions/workflows/daily-briefing.yml/dispatches",
                                        {"ref": "main", "inputs": {"mode": "single-day"}}))
        self.assertIn("Skipped the OpenRouter model list check", output)
        self.assertEqual([body["title"] for _, body in api.posts[1:] if body],
                         [f"Model chain position 1 failing since {_day(0)}"])

    def test_dry_run_reports_alerts_and_opens_nothing(self) -> None:
        api = FakeApi({})
        output = self._main(["--dry-run"], api, lambda: _raw(_model_list(*HEALTHY[1:])),
                            _decision(dispatch=True, alerts=(TODAY,)))
        self.assertEqual((api.gets, api.posts), ([], []))
        reported = json.loads(output.strip().splitlines()[-1])["health_alerts"]
        self.assertIn(f"Model chain position 1 failing since {_day(0)}", reported)
        self.assertIn(f"Model {CHAIN[0]} is no longer listed on OpenRouter", reported)


if __name__ == "__main__":
    unittest.main()
