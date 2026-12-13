#!/usr/bin/env python3
"""Re-dispatch the daily briefing when its daily run is missing or fails.

A Cloudflare Worker (scheduler/) dispatches the daily run at 13:30 UTC; the
daily workflow has no GitHub schedule of its own. The dispatch can fail, for
example when the Worker's token expires, and GitHub can create a run and never
give it a job; the 2026-11-11 run sat that way for four days. No step of the
daily workflow runs in either case, so nothing inside it can notice. This
watchdog runs every hour, dispatched by the same Worker and, as a backup, by its
own GitHub schedule. It decides from two facts it reads fresh each time:

* whether the deployed ``metrics.json`` ledger has a row for the current
  ``America/New_York`` date, which every run that prepares a date writes,
  including blocked and unpublished days; and
* the Daily briefing workflow runs whose current attempt started since the
  start of the previous Eastern date, with a job count for each unfinished
  one. The daily workflow's run-name tells which date a run prepares.

A day can only be recovered while it is still the current Eastern date: an
earlier date is rebuilt only from a corpus its own run stored, and a run that
never started stored none. So the watchdog dispatches a ``single-day`` run
while fewer than ``MAX_MANUAL_RUNS`` dispatched runs have tried the date,
cancels a run that has had no job for an hour, and opens one issue per date it
cannot recover.

``decide`` is pure. ``main`` reads the ledger and runs, then applies the
decision through the GitHub REST API with the workflow's ``GITHUB_TOKEN``.
``--dry-run`` prints the decision and changes nothing.

After the missed-run decision is applied, three health checks can each ask
for an issue. They run later so they cannot delay a dispatch, and a check that
fails is logged and skipped:

* a fallback-chain position failed on ``STREAK_DAYS`` consecutive recorded
  dates, inferred from the ledger rows (``chain_streak``);
* the ``STREAK_DAYS`` most recent dates that attempted a repair each ended
  before a candidate reached follow-up review (``repair_outcome``); and
* a model in use is missing from OpenRouter's public model list, or the list
  gives it an expiration date (``listing_alerts``).

Each such issue is opened at most once per title, whether the existing issue
is open or closed. Issue text is built only from this repository's model ids,
chain positions, counts and validated dates.
"""

from __future__ import annotations

import argparse
import email.message
import json
import os
import re
import sys
import time as clock
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import IO, Any, Protocol

import site_metrics
from publication_time import new_york

NEW_YORK = new_york()
WORKFLOW_FILE = "daily-briefing.yml"
METRICS_URL = "https://elanthus.github.io/news-briefing/metrics.json"
API_ROOT = "https://api.github.com"
API_VERSION = "2026-03-10"
USER_AGENT = "news-briefing-watchdog/1.0"
MAX_API_BYTES = 2_000_000
MAX_LEDGER_BYTES = 50_000_000

# A run GitHub created but never gave a job is treated as dead after this long.
STUCK_AFTER = timedelta(minutes=60)
# Pages can take a few minutes to serve a run's deploy; a run that finished
# more recently than this is not yet evidence that the date went unrecorded.
SETTLE_AFTER = timedelta(minutes=20)
# The Worker dispatches the daily run at 13:30 UTC, which is 08:30 EST and
# 09:30 EDT, and its run appears within seconds. With no run at all by
# DISPATCH_FROM, the watchdog treats the dispatch as lost.
DISPATCH_FROM = time(10, 30)
# A run dispatched later than this could start after midnight and capture the
# next date instead of the missing one.
DISPATCH_UNTIL = time(23, 15)
# Dispatched runs allowed per date, the Worker's, a person's and the
# watchdog's together. A recovery run can fail too: on 2026-11-19 the day's
# first run and the first manual run both generated a briefing and then failed
# to deploy it. The cap bounds the extra model spend.
MAX_MANUAL_RUNS = 3
UNFINISHED = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")


SINGLE_DAY_PREFIX = "Daily briefing single-day "
_SINGLE_DAY_TITLE = re.compile(re.escape(SINGLE_DAY_PREFIX) + r"(\d{4}-\d{2}-\d{2})")
BACKFILL_TITLE = "Daily briefing backfill-7-days"
BACKFILL_DAYS = 7


@dataclass(frozen=True)
class Run:
    id: int
    event: str
    status: str
    # The run-name the daily workflow sets, which names a manual run's target.
    title: str
    # The current attempt's start. A re-run keeps created_at but captures its
    # window, and so its date, when the new attempt starts.
    started_at: datetime
    updated_at: datetime
    # Counted only for unfinished runs; None for a completed one.
    jobs: int | None


def covers(run: Run, day: date) -> bool:
    """Whether ``run`` prepares ``day``, from its run-name and start date.

    A run for "today", including the Worker's daily dispatch, prepares the
    Eastern date it starts on, and a backfill also prepares the six dates
    before it. A run with an explicit report date prepares only that date. A
    title the daily workflow did not write, or a run from another event such as
    the GitHub schedule the workflow once had, is treated as a run for its
    start date.
    """
    started = _eastern_date(run.started_at)
    if run.event == "workflow_dispatch":
        explicit = _SINGLE_DAY_TITLE.fullmatch(run.title)
        if explicit is not None:
            try:
                return date.fromisoformat(explicit.group(1)) == day
            except ValueError:
                return False
        if run.title.startswith(SINGLE_DAY_PREFIX) and run.title != f"{SINGLE_DAY_PREFIX}today":
            # A report date the daily workflow will refuse prepares no date.
            return False
        if run.title == BACKFILL_TITLE:
            return started - timedelta(days=BACKFILL_DAYS - 1) <= day <= started
    return started == day


@dataclass(frozen=True)
class Decision:
    target: date
    dispatch: bool
    cancel: tuple[int, ...]
    alerts: tuple[date, ...]
    reason: str

    def payload(self) -> dict[str, object]:
        return {
            "target": self.target.isoformat(),
            "dispatch": self.dispatch,
            "cancel": list(self.cancel),
            "alerts": [day.isoformat() for day in self.alerts],
            "reason": self.reason,
        }


def _eastern_date(moment: datetime) -> date:
    return moment.astimezone(NEW_YORK).date()


def _stuck(run: Run, now: datetime) -> bool:
    return run.status in UNFINISHED and run.jobs == 0 and now - run.started_at >= STUCK_AFTER


def decide(*, now: datetime, recorded: frozenset[date], runs: Sequence[Run]) -> Decision:
    """Choose what to do about the current Eastern date and the one before it."""
    local = now.astimezone(NEW_YORK)
    target, yesterday = local.date(), local.date() - timedelta(days=1)
    stuck = tuple(sorted(run.id for run in runs if _stuck(run, now)))
    live = [run for run in runs if run.status in UNFINISHED and run.id not in stuck]
    settling = [run for run in runs if run.status == "completed" and now - run.updated_at < SETTLE_AFTER]

    alerts: list[date] = []
    # The previous date is past recovering; say so once if no run recorded it.
    # A run for it that is still going or whose deploy Pages may not serve yet
    # holds the alert back. The span check keeps a new ledger from reporting
    # dates before it.
    if (
        recorded and min(recorded) <= yesterday and yesterday not in recorded
        and not any(covers(run, yesterday) for run in live + settling)
    ):
        alerts.append(yesterday)

    def outcome(reason: str, *, dispatch: bool = False, cancel: tuple[int, ...] = (),
                missing: bool = False) -> Decision:
        return Decision(target, dispatch, cancel, tuple(alerts + ([target] if missing else [])), reason)

    if target in recorded:
        return outcome(f"{target} is recorded")
    if live:
        # Includes a run waiting on the daily concurrency group behind another.
        return outcome(f"run {live[0].id} is {live[0].status}")
    today = [run for run in runs if covers(run, target)]
    settling_today = [run for run in settling if covers(run, target)]
    if settling_today:
        return outcome(f"run {settling_today[0].id} finished less than {SETTLE_AFTER} ago")
    manual = sum(run.event == "workflow_dispatch" for run in today)
    if manual >= MAX_MANUAL_RUNS:
        return outcome(f"{manual} dispatched runs for {target} already ran without recording it",
                       cancel=stuck, missing=True)
    if local.time() >= DISPATCH_UNTIL:
        return outcome(f"too late to recover {target}: a run started now could capture the next date",
                       cancel=stuck, missing=True)
    if stuck:
        return outcome(f"run {', '.join(map(str, stuck))} has had no job for {STUCK_AFTER}",
                       dispatch=True, cancel=stuck)
    finished = [run for run in today if run.status == "completed"]
    if finished:
        return outcome(f"run {finished[0].id} finished without recording {target}", dispatch=True)
    if local.time() < DISPATCH_FROM:
        return outcome(f"no run for {target} yet; waiting until {DISPATCH_FROM:%H:%M} Eastern for the daily dispatch")
    return outcome(f"no run recorded {target} by {DISPATCH_FROM:%H:%M} Eastern", dispatch=True)


# Health checks. Each is pure over validated ledger rows or a parsed model list
# and returns issue requests; main runs them after the missed-run decision.

# Consecutive observations that make a streak worth an issue.
STREAK_DAYS = 3
# A streak's issue lists at most this many of its most recent dates.
MAX_LISTED_DAYS = 14
# This repository's own OpenRouter model ids, e.g. "deepseek/deepseek-v4-flash-0731".
# Stricter than the ledger's identifier pattern: no "@", brackets or spaces, so
# an id is safe to place in an issue title or body.
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}/[a-z0-9][a-z0-9._:-]{0,127}")
CONFIGURED_IN = (
    "PRODUCTION_MODEL_CHAIN in run_daily_briefing.py, REPAIR_MODEL in agent_runner/semantic_repairs.py, "
    "and JEV_MODEL and DECIDER_MODEL in agent_runner/decisions.py"
)


@dataclass(frozen=True)
class IssueRequest:
    title: str
    body: str


@dataclass(frozen=True)
class Models:
    """The OpenRouter models this repository calls, each checked against ``MODEL_ID``."""

    # PRODUCTION_MODEL_CHAIN, in fallback order.
    chain: tuple[str, ...]
    # Chat-completions models: the chain and REPAIR_MODEL. Each should appear
    # in OpenRouter's public model list.
    listed: tuple[str, ...]
    # Decisions API judges. OpenRouter's public model list does not carry
    # them, so only an expiration date it shows for one is reported.
    judges: tuple[str, ...]

    def __post_init__(self) -> None:
        for model in (*self.chain, *self.listed, *self.judges):
            if not MODEL_ID.fullmatch(model):
                raise ValueError("a configured model id does not match MODEL_ID")


def chain_streak(rows: Sequence[Mapping[str, Any]], position: int, chain_length: int) -> list[Mapping[str, Any]]:
    """The current streak of recorded dates, oldest first, on which chain ``position`` (1-based) failed.

    The look-back starts at the newest row. These choices are product decisions:

    * A calendar date with no ledger row: nothing was observed, so it neither
      extends nor breaks a streak. Only rows are walked.
    * A row whose ``attempt_count`` is not ``chain_length``, or a blocked row
      with more failures than the chain has positions, describes another chain
      and ends the look-back.
    * A row with an ``attempt_index`` failed ``position`` when a later position
      produced it.
    * A blocked row failed ``position`` when its recorded failures reach it. A
      blocked row with no recorded failures is not a failure of any position.
    * Any other row is not a failure, so it ends the streak. That includes a
      date on which the position never ran because an earlier one succeeded or
      the spending allowance stopped the chain first.
    """
    streak: list[Mapping[str, Any]] = []
    for row in sorted(rows, key=lambda row: row["date"], reverse=True):
        failures = row["failed_attempts"] if row["disposition"] == "blocked" else None
        if row["attempt_index"] is not None:
            if row["attempt_count"] != chain_length:
                break
            failed = row["attempt_index"] > position
        elif failures is not None:
            if failures > chain_length:
                break
            failed = failures >= position
        else:
            failed = False
        if not failed:
            break
        streak.append(row)
    return streak[::-1]


def _iso(row: Mapping[str, Any]) -> str:
    # parse_row already refuses a non-ISO date; re-parsing keeps the text code-made.
    return date.fromisoformat(row["date"]).isoformat()


def _listed_days(rows: Sequence[Mapping[str, Any]], describe: Callable[[Mapping[str, Any]], str]) -> str:
    shown = rows[-MAX_LISTED_DAYS:]
    lines = [f"- {_iso(row)}: {describe(row)}" for row in shown]
    if len(rows) > len(shown):
        lines.insert(0, f"- {len(rows) - len(shown)} earlier dates not listed")
    return "\n".join(lines)


def chain_alerts(rows: Sequence[Mapping[str, Any]], chain: Sequence[str]) -> list[IssueRequest]:
    """One issue per chain position whose current failure streak reached ``STREAK_DAYS``."""
    models = Models(tuple(chain), tuple(chain), ())

    def published_by(row: Mapping[str, Any]) -> str:
        if row["attempt_index"] is None:
            return f"blocked after {int(row['failed_attempts'])} chain models failed"
        # The ledger's model field allows more than MODEL_ID, so only a model
        # that is in the current chain is named.
        model = row["model"] if row["model"] in models.chain else "a model not in the current chain"
        return f"published by {model} at chain position {int(row['attempt_index'])}"

    alerts = []
    for position, model in enumerate(models.chain, start=1):
        streak = chain_streak(rows, position, len(models.chain))
        if len(streak) < STREAK_DAYS:
            continue
        start = _iso(streak[0])
        alerts.append(IssueRequest(
            f"Model chain position {position} failing since {start}",
            f"Chain position {position} did not produce the briefing on {len(streak)} consecutive recorded "
            f"dates, starting {start}. The model now at that position in PRODUCTION_MODEL_CHAIN is {model}.\n\n"
            f"{_listed_days(streak, published_by)}\n\n"
            "The watchdog infers this from the metrics ledger, which does not name the failing model or the "
            "reason. Check whether the model is still listed on OpenRouter and read the day's fallback log. "
            "Dates with no ledger row are skipped. A row for a chain of another length ends the look-back.\n\n"
            "The watchdog opens this issue once. Closing it does not reopen it while the streak continues; a "
            "new streak has a new start date and opens a new issue.\n",
        ))
    return alerts


def repair_outcome(row: Mapping[str, Any]) -> bool | None:
    """Whether the date's repair attempt failed before follow-up review; None when no repair was attempted.

    ``semantic_integrity`` records a ``repair_generation`` cost, always a
    number, exactly when code started a repair, and a follow-up review status
    only after a repaired candidate passed validation and was reviewed again.
    A candidate reviewed and then rejected therefore counts as not failed.
    """
    phases = row["phase_costs_usd"]
    if row["followup_status"] is not None:
        return False
    if phases is None or phases["repair_generation"] is None:
        return None
    return row["repair_decision"] == "original_retained" and phases["followup_review"] is None


def repair_alerts(rows: Sequence[Mapping[str, Any]]) -> list[IssueRequest]:
    """An issue when the ``STREAK_DAYS`` most recent dates that attempted a repair all failed before follow-up."""
    streak: list[Mapping[str, Any]] = []
    for row in sorted(rows, key=lambda row: row["date"], reverse=True):
        outcome = repair_outcome(row)
        if outcome is None:
            continue
        if not outcome:
            break
        streak.append(row)
    streak.reverse()
    if len(streak) < STREAK_DAYS:
        return []
    start = _iso(streak[0])
    return [IssueRequest(
        f"Briefing repairs failing since {start}",
        f"The last {len(streak)} dates that attempted a review repair each ended without a candidate that "
        f"reached follow-up review, starting {start}. The original briefing was published each time.\n\n"
        f"{_listed_days(streak, lambda row: 'repair attempted; no candidate reached follow-up review')}\n\n"
        "The watchdog infers this from the metrics ledger: a repair cost was recorded and no follow-up "
        "review was. Dates that attempted no repair are skipped. A candidate that was reviewed and rejected "
        "is not counted. Check REPAIR_MODEL in agent_runner/semantic_repairs.py and the day's audit.\n\n"
        "The watchdog opens this issue once. Closing it does not reopen it while the streak continues.\n",
    )]


# OpenRouter's list had 466 models in December 2026 and answers with one page.
# Fewer than this many entries is taken as a partial answer, not as delistings.
MIN_LISTED_MODELS = 100
MAX_LISTED_MODELS = 20_000
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _expiration(value: object) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise ValueError("model list contains a malformed expiration_date")
    return date.fromisoformat(value)


def parse_model_list(raw: bytes) -> dict[str, date | None]:
    """Model id to expiration date, from one complete page of OpenRouter's public model list.

    Anything but a single, complete, well-formed page is refused, so that a
    truncated or partial answer cannot report a model as no longer listed: the
    page must say it has no next page, its ``total_count`` must equal its
    length, it must hold at least ``MIN_LISTED_MODELS`` entries, and every
    entry must have a string id, a strict ``YYYY-MM-DD`` or null
    ``expiration_date``, and an id no other entry has.
    """
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("model list is not an object")
    data, links = payload.get("data"), payload.get("links")
    if not isinstance(data, list) or not MIN_LISTED_MODELS <= len(data) <= MAX_LISTED_MODELS:
        raise ValueError(f"model list must hold {MIN_LISTED_MODELS} to {MAX_LISTED_MODELS} entries")
    if (type(payload.get("total_count")) is not int or payload["total_count"] != len(data)
            or not isinstance(links, dict) or "next" not in links or links["next"] is not None):
        raise ValueError("model list is not one complete page")
    listing: dict[str, date | None] = {}
    for entry in data:
        if (not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or entry["id"] in listing
                or "expiration_date" not in entry):
            raise ValueError("model list contains a malformed entry")
        listing[entry["id"]] = _expiration(entry["expiration_date"])
    return listing


def listing_alerts(listing: Mapping[str, date | None], models: Models) -> list[IssueRequest]:
    """Issues for a used model missing from the list or listed with an expiration date."""
    alerts = []
    for model in dict.fromkeys((*models.listed, *models.judges)):
        if model not in listing:
            if model in models.listed:
                alerts.append(IssueRequest(
                    f"Model {model} is no longer listed on OpenRouter",
                    f"OpenRouter's public model list ({len(listing)} models) does not include {model}, which "
                    "this repository calls through OpenRouter. Requests to it are expected to fail. Replace it "
                    f"where it is configured: {CONFIGURED_IN}.\n\n"
                    "The watchdog opens this issue once. Closing it does not reopen it.\n",
                ))
            continue
        expires = listing[model]
        if expires is not None:
            alerts.append(IssueRequest(
                f"Model {model} expires on OpenRouter on {expires.isoformat()}",
                f"OpenRouter's public model list gives {model}, which this repository uses, an expiration date "
                f"of {expires.isoformat()}. Requests to it are expected to fail after that date. Replace it "
                f"where it is configured: {CONFIGURED_IN}.\n\n"
                "The watchdog opens this issue once. Closing it does not reopen it.\n",
            ))
    return alerts


def _guarded(name: str, check: Callable[[], list[IssueRequest]]) -> list[IssueRequest]:
    try:
        return check()
    except Exception as error:  # A health check must never stop the missed-run watchdog.
        # Only the type is printed: a message can carry fetched text.
        print(f"::warning::Skipped the {name} check after {type(error).__name__}")
        return []


def health_alerts(ledger: bytes, *, load_models: Callable[[], Models],
                  fetch_models: Callable[[], bytes]) -> list[IssueRequest]:
    """Run each health check on its own; one that fails is logged and asks for nothing."""
    def rows() -> list[dict[str, Any]]:
        return site_metrics.parse_ledger(json.loads(ledger))

    return [
        *_guarded("generation streak", lambda: chain_alerts(rows(), load_models().chain)),
        *_guarded("repair streak", lambda: repair_alerts(rows())),
        *_guarded("OpenRouter model list", lambda: listing_alerts(parse_model_list(fetch_models()), load_models())),
    ]


def production_models() -> Models:
    """The configured models. Imported here, not at module load, so an import failure skips only these checks."""
    from agent_runner.decisions import DECIDER_MODEL, JEV_MODEL
    from agent_runner.semantic_repairs import REPAIR_MODEL
    from run_daily_briefing import PRODUCTION_MODEL_CHAIN

    chain = tuple(candidate.model for candidate in PRODUCTION_MODEL_CHAIN)
    return Models(chain, tuple(dict.fromkeys((*chain, REPAIR_MODEL))), (JEV_MODEL, DECIDER_MODEL))


# I/O. Everything below talks to GitHub or Pages; tests replace it with fakes.


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: email.message.Message,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def _read_bounded(response: Any, limit: int) -> bytes:
    payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError(f"response exceeded {limit} bytes")
    return bytes(payload)


class Api(Protocol):
    def get(self, path: str, query: Mapping[str, str] | None = None) -> Any: ...

    def post(self, path: str, body: Mapping[str, object] | None = None) -> None: ...


class GitHubApi:
    """Repository-scoped REST calls; the token never follows a redirect."""

    def __init__(self, repository: str, token: str) -> None:
        if not _REPOSITORY.fullmatch(repository):
            raise ValueError("GITHUB_REPOSITORY must be owner/name")
        if not token:
            raise ValueError("GITHUB_TOKEN is required")
        self._base = f"{API_ROOT}/repos/{repository}/"
        self._token = token
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _request(self, path: str, query: Mapping[str, str] | None, data: bytes | None) -> urllib.request.Request:
        url = self._base + path + (f"?{urllib.parse.urlencode(query)}" if query else "")
        return urllib.request.Request(
            url,
            data=data,
            method="POST" if data is not None else "GET",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json",
            },
        )

    def get(self, path: str, query: Mapping[str, str] | None = None) -> Any:
        with self._opener.open(self._request(path, query, None), timeout=30) as response:
            return json.loads(_read_bounded(response, MAX_API_BYTES))

    def post(self, path: str, body: Mapping[str, object] | None = None) -> None:
        data = json.dumps(body or {}).encode()
        with self._opener.open(self._request(path, None, data), timeout=30) as response:
            _read_bounded(response, MAX_API_BYTES)


def _int(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    return value


def _timestamp(value: object, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must carry a UTC offset")
    return parsed


def list_runs(api: Api, since: datetime) -> list[Run]:
    """Daily briefing runs on main whose current attempt started at or after ``since``, plus any unfinished run.

    The listing is filtered here rather than by the API's ``created`` filter,
    because a re-run keeps its original creation time. The newest hundred runs
    span months of this once-a-day workflow.
    """
    payload = api.get(f"actions/workflows/{WORKFLOW_FILE}/runs", {"branch": "main", "per_page": "100"})
    rows = payload.get("workflow_runs") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("GitHub run response has no workflow_runs array")
    runs = []
    for row in rows:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(field), str) for field in ("event", "status", "display_title")
        ):
            raise ValueError("GitHub run response contains a malformed run")
        run_id = _int(row.get("id"), "run id")
        started_at = _timestamp(row.get("run_started_at"), "run_started_at")
        if started_at < since and row["status"] not in UNFINISHED:
            continue
        jobs = None
        if row["status"] in UNFINISHED:
            # The jobs listing defaults to the latest attempt.
            listing = api.get(f"actions/runs/{run_id}/jobs", {"per_page": "1"})
            jobs = _int(listing.get("total_count") if isinstance(listing, dict) else None, "job count")
        runs.append(Run(
            id=run_id,
            event=row["event"],
            status=row["status"],
            title=row["display_title"],
            started_at=started_at,
            updated_at=_timestamp(row.get("updated_at"), "updated_at"),
            jobs=jobs,
        ))
    return runs


def recorded_dates(raw: bytes) -> frozenset[date]:
    """Dates in the deployed ledger; any schema but the current one is refused."""
    rows = site_metrics.parse_ledger(json.loads(raw))
    return frozenset(date.fromisoformat(row["date"]) for row in rows)


def fetch_ledger(url: str = METRICS_URL) -> bytes:
    request = urllib.request.Request(
        f"{url}?v={int(clock.time())}",
        headers={"Cache-Control": "no-cache", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return _read_bounded(response, MAX_LEDGER_BYTES)


OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
# The December 2026 list was about 0.9 MB for 466 models; eight times that
# leaves room for growth and still bounds memory.
MAX_MODEL_LIST_BYTES = 8_000_000


def fetch_model_list(*handlers: urllib.request.BaseHandler) -> bytes:
    """OpenRouter's public model list: no credentials, no redirects, bounded. Tests pass a fake handler."""
    opener = urllib.request.build_opener(_NoRedirect, *handlers)
    request = urllib.request.Request(
        OPENROUTER_MODELS_URL, headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with opener.open(request, timeout=20) as response:
        return _read_bounded(response, MAX_MODEL_LIST_BYTES)


def _issue_title(day: date) -> str:
    return f"Daily briefing missing for {day.isoformat()}"


def _issue_body(day: date, reason: str, run_url: str) -> str:
    return (
        f"No workflow run recorded a briefing for {day.isoformat()} (America/New_York), and the "
        "watchdog can no longer recover it.\n\n"
        f"Watchdog reason: {reason}.\n\n"
        "An earlier date is rebuilt only from a corpus its own run stored, so this date cannot be "
        "regenerated. The metrics page counts it as a date with no record.\n\n"
        f"Watchdog run: {run_url}\n"
    )


ISSUE_PAGE_SIZE = 100
MAX_ISSUE_PAGES = 50


def _open_issue_titles(api: Api) -> set[str]:
    return _issue_titles(api, "open")


def _issue_titles(api: Api, state: str) -> set[str]:
    """Titles of every issue in ``state``; the endpoint pages and also lists pull requests."""
    titles: set[str] = set()
    for page in range(1, MAX_ISSUE_PAGES + 1):
        issues = api.get("issues", {"state": state, "per_page": str(ISSUE_PAGE_SIZE), "page": str(page)})
        if not isinstance(issues, list):
            raise ValueError("GitHub issue response is not an array")
        titles.update(
            issue["title"] for issue in issues
            if isinstance(issue, dict) and "pull_request" not in issue and isinstance(issue.get("title"), str)
        )
        if len(issues) < ISSUE_PAGE_SIZE:
            return titles
    # Opening an issue without seeing them all could duplicate one.
    raise ValueError(f"more than {MAX_ISSUE_PAGES * ISSUE_PAGE_SIZE} {state} issues and pull requests")


def apply(decision: Decision, api: Api, *, run_url: str) -> None:
    for run_id in decision.cancel:
        try:
            api.post(f"actions/runs/{run_id}/cancel")
            print(f"Cancelled stuck run {run_id}")
        except urllib.error.HTTPError as error:
            # A run GitHub already finished answers 409; the dispatch still matters more.
            print(f"::warning::Could not cancel run {run_id}: HTTP {error.code}")
            error.close()
    if decision.dispatch:
        api.post(f"actions/workflows/{WORKFLOW_FILE}/dispatches", {"ref": "main", "inputs": {"mode": "single-day"}})
        print(f"::notice::Dispatched a single-day Daily briefing run for {decision.target}: {decision.reason}")
    if decision.alerts:
        open_titles = _open_issue_titles(api)
        for day in decision.alerts:
            if _issue_title(day) in open_titles:
                continue
            api.post("issues", {"title": _issue_title(day), "body": _issue_body(day, decision.reason, run_url)})
            print(f"::warning::Opened an issue: {_issue_title(day)}")


def open_alerts(issues: Sequence[IssueRequest], api: Api, *, run_url: str) -> None:
    """Open each health issue whose title no issue has had, open or closed.

    A missed-date issue is checked against open issues only. A health condition
    can outlast its issue, so a closed issue with the same title also counts;
    otherwise closing one would open a copy every hour. A failure is logged.
    """
    if not issues:
        return
    try:
        seen = _issue_titles(api, "all")
        for issue in issues:
            if issue.title in seen:
                continue
            api.post("issues", {"title": issue.title, "body": f"{issue.body}\nWatchdog run: {run_url}\n"})
            seen.add(issue.title)
            print(f"::warning::Opened an issue: {issue.title}")
    except Exception as error:  # The missed-run decision is already applied; only these issues are skipped.
        print(f"::warning::Could not open health issues after {type(error).__name__}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--dry-run", action="store_true", help="print the decision without acting on it")
    args = parser.parse_args(argv)
    now = datetime.now(UTC)
    api = GitHubApi(os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", ""))
    ledger = fetch_ledger()
    recorded = recorded_dates(ledger)
    start_of_yesterday = datetime.combine(_eastern_date(now) - timedelta(days=1), time(0), NEW_YORK)
    decision = decide(now=now, recorded=recorded, runs=list_runs(api, start_of_yesterday))
    print(json.dumps(decision.payload(), sort_keys=True))
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server}/{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
    if not args.dry_run:
        apply(decision, api, run_url=run_url)
    # After the decision is applied, so a slow model-list fetch cannot delay a dispatch.
    alerts = health_alerts(ledger, load_models=production_models, fetch_models=fetch_model_list)
    print(json.dumps({"health_alerts": [alert.title for alert in alerts]}, sort_keys=True))
    if not args.dry_run:
        open_alerts(alerts, api, run_url=run_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
