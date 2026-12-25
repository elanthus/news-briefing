#!/usr/bin/env python3
"""Drive daily publication workflow orchestration with injectable subprocesses.

The GitHub Actions environment supplies ``GITHUB_ENV``, ``GITHUB_EVENT_NAME``,
``MANUAL_MODE``, ``MANUAL_REPORT_DATE``, ``REPORT_TODAY``, ``WINDOW_START``, and
``WINDOW_END``. For local testing, ``capture-window`` accepts
``--snapshot-end-epoch`` and ``--github-env``, and ``restore-corpus`` and
``generate-reports`` accept ``--today`` in place of ``REPORT_TODAY``. The other
values are read only from the environment.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Protocol

from agent_runner.budget import GenerationBudget
from agent_runner.checkpoint import utc_now
from publication_schema import parse_workflow_run_id
from publication_time import new_york
from run_daily_briefing import write_chain_logs

NEW_YORK = new_york()


class CommandResult(Protocol):
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str]], CommandResult]


def _run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, text=True, capture_output=True, check=False)


def _invoke(command: Sequence[str], runner: CommandRunner) -> CommandResult:
    result = runner(command)
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.stderr:
        print(
            result.stderr,
            end="" if result.stderr.endswith("\n") else "\n",
            file=sys.stderr,
        )
    return result


def _calendar_date(value: str) -> date | None:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _validated_target(value: str, today: date) -> date | None:
    parsed = _calendar_date(value)
    if parsed is None:
        print("::error::report_date must be a real calendar date in YYYY-MM-DD form")
        return None
    oldest = today - timedelta(days=13)
    if not oldest <= parsed <= today:
        print(
            "::error::report_date must be inside the retained private corpus "
            f"window ({oldest.isoformat()} through {today.isoformat()})"
        )
        return None
    return parsed


def capture_window(
    *,
    snapshot_end_epoch: int,
    github_env: Path,
    root: Path = Path("."),
) -> int:
    for name in ("briefing-history", "corpora", "reports", "runs"):
        (root / name).mkdir(parents=True, exist_ok=True)
    window_end = datetime.fromtimestamp(snapshot_end_epoch, UTC)
    window_start = window_end - timedelta(days=1)
    today = window_end.astimezone(NEW_YORK).date()
    values = (
        ("WINDOW_START", window_start.isoformat(timespec="seconds")),
        ("WINDOW_END", window_end.isoformat(timespec="seconds")),
        ("REPORT_TODAY", today.isoformat()),
    )
    with github_env.open("a", encoding="utf-8") as destination:
        for key, value in values:
            destination.write(f"{key}={value}\n")
    return 0


def restore_corpus(
    *,
    today: date,
    event_name: str,
    manual_mode: str,
    manual_report_date: str,
    root: Path = Path("."),
    runner: CommandRunner = _run,
) -> int:
    report_dates = _report_dates(
        event_name=event_name,
        manual_mode=manual_mode,
        manual_report_date=manual_report_date,
        today=today,
    )
    if report_dates is None:
        return 1
    corpora = root / "corpora"
    corpora.mkdir(parents=True, exist_ok=True)
    restore = _invoke([
        sys.executable, "restore_private_corpora.py", "--output-dir", str(corpora),
        "--newest", today.isoformat(),
    ], runner)
    if restore.returncode == 4:
        print("No unexpired private archive remains; starting a fresh corpus window")
    elif restore.returncode != 0:
        print("::error::Private corpus restoration failed")
        return restore.returncode
    return 0


def _report_dates(
    *, event_name: str, manual_mode: str, manual_report_date: str, today: date
) -> list[date] | None:
    if event_name == "workflow_dispatch" and manual_mode == "single-day" and manual_report_date:
        parsed = _validated_target(manual_report_date, today)
        return [parsed] if parsed is not None else None
    if event_name == "workflow_dispatch" and manual_mode == "backfill-7-days":
        return [today - timedelta(days=days_ago) for days_ago in range(6, -1, -1)]
    return [today]


def _published_page(record_path: Path) -> bool:
    """Whether a publication record puts its run's page on the site.

    The site keeps the earlier page of a date when the later run has neither of
    these dispositions (``build_site.PAGE_DISPOSITIONS``).
    """
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(record, dict) and record.get("disposition") in ("ready", "review_required")


def generate_reports(
    *,
    today: date,
    window_start: str,
    window_end: str,
    event_name: str,
    manual_mode: str,
    manual_report_date: str,
    root: Path = Path("."),
    runner: CommandRunner = _run,
    workflow_run_id: int | None = None,
) -> int:
    report_dates = _report_dates(
        event_name=event_name,
        manual_mode=manual_mode,
        manual_report_date=manual_report_date,
        today=today,
    )
    if report_dates is None:
        return 1
    budget_path = root / "runs" / "generation-budget.json"
    GenerationBudget.open(budget_path)
    unsuccessful: list[str] = []
    for value in report_dates:
        report_date = value.isoformat()
        retained = root / "corpora" / f"{report_date}.json"
        # A rerun's corpus stays apart from the retained one until its run
        # publishes. Otherwise a failed rerun would leave the earlier page beside
        # an audit manifest built from a corpus that page never used. The first
        # corpus of a date is retained at once, so an interrupted run keeps it.
        staged = value == today and retained.is_file()
        corpus = root / "runs" / "fetched" / retained.name if staged else retained
        record_path = root / "briefing-history" / f"{report_date}.json"
        run_dir = root / "runs" / report_date
        report = root / "reports" / f"{report_date}.md"
        corpus_ready = False
        generated_page = False
        if value == today:
            corpus.parent.mkdir(parents=True, exist_ok=True)
            fetched = _invoke([
                sys.executable, "fetch_news.py",
                "--window-start", window_start,
                "--window-end", window_end,
                "--report-date", report_date,
                "--output", str(corpus),
            ], runner)
            if fetched.returncode == 0:
                corpus_ready = True
            else:
                print(f"::warning::Corpus fetch failed for {report_date}")
                unsuccessful.append(report_date)
        elif corpus.is_file():
            print(f"Reusing privately restored corpus for {report_date}")
            corpus_ready = True
        else:
            print(
                f"::warning::Skipping {report_date}: no private stored corpus is available"
            )
            unsuccessful.append(report_date)
            continue
        budget = GenerationBudget.open(budget_path)
        if corpus_ready and not budget.available():
            try:
                run_dir.mkdir(parents=True, exist_ok=False)
            except FileExistsError:
                # A budget stop must not replace earlier ready/failure evidence.
                pass
            else:
                write_chain_logs(run_dir, utc_now(), [], budget)
            unsuccessful.append(report_date)
            print(f"::warning::Generation stopped for {report_date}: {budget.stop_reason}")
        elif corpus_ready:
            generated = _invoke([
                sys.executable, "run_daily_briefing.py",
                "--corpus", str(corpus),
                "--run-dir", str(run_dir),
                "--jev-review-dir", str(run_dir / "jev-review"),
                "--output", str(report),
                "--force",
                "--max-corrections", "3",
                "--max-tokens", "100000",
                "--generation-budget", str(budget_path),
            ], runner)
            generated_page = generated.returncode == 0
            if not generated_page:
                unsuccessful.append(report_date)
                print(
                    f"::warning::All briefing models failed for {report_date}; "
                    f"see {run_dir}/fallback-log.json in the encrypted "
                    "briefing-diagnostics workflow artifact"
                )
        else:
            print(
                f"::warning::Skipping briefing generation for {report_date}: "
                "no corpus is available"
            )
        publication_command = [
            sys.executable, "prepare_publication.py",
            "--run-dir", str(run_dir),
            "--corpus", str(corpus),
            "--history-dir", str(record_path.parent),
            "--date", report_date,
        ]
        identity = parse_workflow_run_id(workflow_run_id)
        if identity is not None:
            publication_command.extend(["--workflow-run-id", str(identity)])
        prepared = _invoke(publication_command, runner)
        if prepared.returncode != 0:
            unsuccessful.append(report_date)
            print(f"::warning::Publication preparation failed for {report_date}")
        if staged and corpus_ready and corpus.is_file():
            # The run directory can hold an earlier run's page, so this run must
            # also have generated one.
            if generated_page and prepared.returncode == 0 and _published_page(record_path):
                corpus.replace(retained)
            else:
                print(f"Keeping the earlier corpus for {report_date}: this run published no page")
    if unsuccessful:
        print(
            "::error::Briefing generation or preparation incomplete for "
            + ", ".join(sorted(set(unsuccessful)))
            + "; deploying failure records does not make these briefings successful"
        )
        return 1
    return 0


def _date_argument(value: str) -> date:
    parsed = _calendar_date(value)
    if parsed is None:
        raise argparse.ArgumentTypeError("must be a real YYYY-MM-DD date")
    return parsed


def check_publication_outcome(generation: str, deployment: str) -> int:
    """Report generation and deployment independently, including skipped steps."""
    if generation != "success":
        print("::error::Briefing generation/preparation failed or was skipped; "
              "site deployment may contain failure records or older briefings.")
    if deployment != "success":
        print("::error::The site was not deployed; publication may be stale.")
    return int(generation != "success" or deployment != "success")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    capture = subparsers.add_parser("capture-window")
    capture.add_argument("--snapshot-end-epoch", type=int, default=None)
    capture.add_argument("--github-env", type=Path, default=None)
    restore = subparsers.add_parser("restore-corpus")
    restore.add_argument("--today", type=_date_argument, default=None)
    generate = subparsers.add_parser("generate-reports")
    generate.add_argument("--today", type=_date_argument, default=None)
    subparsers.add_parser("check-outcome")
    args = parser.parse_args(argv)
    if args.command == "check-outcome":
        return check_publication_outcome(
            os.environ.get("GENERATION_OUTCOME", ""),
            os.environ.get("DEPLOYMENT_OUTCOME", ""),
        )
    if args.command == "capture-window":
        github_env = args.github_env or Path(os.environ["GITHUB_ENV"])
        return capture_window(
            snapshot_end_epoch=(
                args.snapshot_end_epoch
                if args.snapshot_end_epoch is not None
                else int(time.time())
            ),
            github_env=github_env,
        )
    today = args.today if isinstance(args.today, date) else _date_argument(
        os.environ["REPORT_TODAY"]
    )
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    manual_mode = os.environ.get("MANUAL_MODE", "")
    manual_report_date = os.environ.get("MANUAL_REPORT_DATE", "")
    if args.command == "restore-corpus":
        return restore_corpus(
            today=today,
            event_name=event_name,
            manual_mode=manual_mode,
            manual_report_date=manual_report_date,
        )
    return generate_reports(
        today=today,
        event_name=event_name,
        manual_mode=manual_mode,
        manual_report_date=manual_report_date,
        window_start=os.environ["WINDOW_START"],
        window_end=os.environ["WINDOW_END"],
        workflow_run_id=parse_workflow_run_id(os.environ.get("GITHUB_RUN_ID", "")),
    )


if __name__ == "__main__":
    sys.exit(main())
