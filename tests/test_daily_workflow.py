from __future__ import annotations

import re
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
WORKFLOW = (REPOSITORY / ".github/workflows/daily-briefing.yml").read_text(encoding="utf-8")


def _step(name: str) -> str:
    return WORKFLOW.split(f"- name: {name}", 1)[1].split("- name:", 1)[0]


def _steps() -> list[tuple[str, str]]:
    """Return every job step as (label, text); unnamed steps use their ``uses:`` value."""
    body = WORKFLOW.split("\n    steps:\n", 1)[1]
    chunks = re.split(r"^      - ", body, flags=re.M)[1:]
    steps = []
    for chunk in chunks:
        text = "- " + chunk
        name = re.search(r"^[- ] name: (.+)$", text, re.M)
        uses = re.search(r"uses: (\S+)", text)
        label = name.group(1) if name else uses.group(1) if uses else text
        steps.append((label, text))
    return steps


def _with_inputs(step: str) -> dict[str, str]:
    """Parse the active ``key: value`` lines of a step's ``with:`` block."""
    block = step.split("\n        with:\n", 1)[1]
    inputs = {}
    for line in block.splitlines():
        match = re.fullmatch(r"          ([\w-]+):\s*(\S.*?)\s*", line)
        if match is None:
            break
        inputs[match.group(1)] = match.group(2)
    return inputs


class DailyWorkflowTests(unittest.TestCase):
    def test_supports_manual_dispatch_only(self) -> None:
        triggers = WORKFLOW.split("permissions:", 1)[0]
        self.assertIn("workflow_dispatch:", triggers)
        manual_dispatch = triggers.split("workflow_dispatch:", 1)[1]
        mode_input = manual_dispatch.split("      mode:\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("        required: true", mode_input)
        self.assertIn("        default: single-day", mode_input)
        self.assertIn("        type: choice", mode_input)
        self.assertIn("          - single-day", mode_input)
        self.assertIn("          - backfill-7-days", mode_input)
        report_date_input = manual_dispatch.split("      report_date:\n", 1)[1].split(
            "\n\n", 1
        )[0]
        self.assertIn("Optional YYYY-MM-DD", report_date_input)
        self.assertIn("        required: false", report_date_input)
        self.assertIn("        type: string", report_date_input)
        for automatic_trigger in ("push:", "pull_request:"):
            self.assertNotIn(automatic_trigger, triggers)

    def test_has_no_github_schedule(self) -> None:
        # The Worker in scheduler/ dispatches the daily run. GitHub's cron ran
        # 8 to 17 hours late and its run replaced the on-time briefing.
        triggers = WORKFLOW.split("permissions:", 1)[0]
        self.assertNotIn("schedule:", triggers)
        self.assertNotIn("cron:", WORKFLOW)
        on_block = WORKFLOW.split("\non:\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(re.findall(r"^  (\w+):", on_block, re.M), ["workflow_dispatch"])

    def test_steps_invoke_daily_publish_subcommands_with_manual_inputs(self) -> None:
        capture_step = _step("Capture briefing window")
        restore_step = _step("Restore private corpus window")
        generation_step = _step("Generate the daily or backfill reports")
        self.assertIn("run: python3 daily_publish.py capture-window", capture_step)
        self.assertIn("run: python3 daily_publish.py restore-corpus", restore_step)
        self.assertIn("run: python3 daily_publish.py generate-reports", generation_step)
        self.assertNotIn("run: |", capture_step + restore_step + generation_step)
        for step in (restore_step, generation_step):
            self.assertIn("MANUAL_MODE: ${{ inputs.mode }}", step)
            self.assertIn("MANUAL_REPORT_DATE: ${{ inputs.report_date }}", step)

    def test_checks_out_main_without_persisted_credentials(self) -> None:
        checkout = next(step for step in _steps() if step[0].startswith("actions/checkout@"))
        self.assertEqual(
            _with_inputs(checkout[1]),
            {"ref": "main", "persist-credentials": "false"},
        )

    def test_build_step_always_replaces_existing_reports(self) -> None:
        # Every run is a dispatch, so the flag is unconditional.
        build_step = _step("Build static archive")
        self.assertRegex(build_step, r"\n {10}args\+=\(--replace-existing\)\n")
        self.assertEqual(WORKFLOW.count("--replace-existing"), 1)
        self.assertNotIn("GITHUB_EVENT_NAME", WORKFLOW)
        self.assertNotIn("github.event_name", WORKFLOW)
        self.assertIn("args+=(--corpora-dir corpora)", build_step)

    def test_restored_corpora_are_encrypted_and_uploaded_as_private_archive(self) -> None:
        self.assertIn("actions: read", WORKFLOW.split("jobs:", 1)[0])
        encrypt_step = _step("Encrypt retained corpora and diagnostics")
        upload_step = _step("Upload private corpus archive")
        self.assertIn(
            "python private_archive.py create \\\n"
            "              --output private-artifacts/corpus-archive.tar.gz.enc \\\n"
            "              corpora",
            encrypt_step,
        )
        self.assertIn("name: briefing-corpus-archive", upload_step)
        self.assertIn("path: private-artifacts/corpus-archive.tar.gz.enc", upload_step)
        self.assertIn("retention-days: 14", upload_step)

    def test_secrets_are_scoped_to_the_steps_that_use_them(self) -> None:
        secret_names = (
            "GITHUB_TOKEN",
            "github.token",
            "CORPUS_ARCHIVE_PASSPHRASE",
            "OPENROUTER_API_KEY",
            "SCRAPECREATORS_API_KEY",
        )
        expected = {
            "Restore private corpus window": {
                "GITHUB_TOKEN", "github.token", "CORPUS_ARCHIVE_PASSPHRASE",
            },
            "Generate the daily or backfill reports": {
                "OPENROUTER_API_KEY",
                "SCRAPECREATORS_API_KEY",
            },
            "Encrypt retained corpora and diagnostics": {"CORPUS_ARCHIVE_PASSPHRASE"},
        }
        steps = _steps()
        self.assertTrue(steps)
        self.assertTrue(set(expected).issubset({label for label, _body in steps}))
        for label, body in steps:
            with self.subTest(step=label):
                present = {secret for secret in secret_names if secret in body}
                self.assertEqual(present, expected.get(label, set()))
        self.assertNotIn("env:", WORKFLOW.split("steps:", 1)[0])

    def test_deploy_is_gated_on_prior_history_unless_explicitly_allowed_empty(self) -> None:
        """The prior-history download step tolerates failure with
        continue-on-error so diagnostics still upload, but a missing
        prior-history.json must not silently reach the deploy steps — a
        transient download failure would otherwise look identical to "there
        is genuinely no history yet" and quietly wipe the published archive.
        build_site.py refuses to run without either --prior-history or an
        explicit --allow-empty-history, so wiring that through here is what
        actually stops the deploy."""
        # Assert the behavioral fields, not the human-readable description copy:
        # the boolean input exists, defaults off, is wired to the build env, and
        # selects exactly one of --allow-empty-history / --prior-history. The
        # flag wins even when a prior history was downloaded: its job is to
        # start the archive over, which is the only way past a deployed history
        # at a retired schema, so the download step is skipped under it too.
        self.assertIn("allow_empty_history:", WORKFLOW)
        self.assertIn("type: boolean", WORKFLOW)
        self.assertIn("default: false", WORKFLOW)
        self.assertIn("ALLOW_EMPTY_HISTORY: ${{ inputs.allow_empty_history }}", WORKFLOW)
        download_step = WORKFLOW.split("- name: Download prior live history", 1)[1].split("- name:", 1)[0]
        self.assertIn("if: always() && !inputs.allow_empty_history", download_step)
        self.assertRegex(
            WORKFLOW,
            r'if \[\[ "\$ALLOW_EMPTY_HISTORY" == "true" \]\]; then\s+'
            r'(#[^\n]*\n\s+)?rm -f prior-history\.json\s+'
            r'args\+=\(--allow-empty-history\)\s+'
            r'elif \[\[ -f prior-history\.json \]\]; then\s+'
            r'args\+=\(--prior-history prior-history\.json\)',
        )
        # No "|| true" or continue-on-error around the build step itself: a
        # missing prior history without the escape hatch must fail the job.
        build_step = WORKFLOW.split("- name: Build static archive", 1)[1].split(
            "- name:", 1
        )[0]
        self.assertNotIn("continue-on-error", build_step)

    def test_prior_downloads_bypass_the_pages_cache(self) -> None:
        for name, filename in (
            ("Download prior live history", "history.json"),
            ("Download prior metrics ledger", "metrics.json"),
        ):
            step = _step(name)
            with self.subTest(step=name):
                self.assertIn("if: always()", step)
                self.assertIn("continue-on-error: true", step)
                self.assertIn("-H 'Cache-Control: no-cache'", step)
                self.assertIn(
                    f'"https://elanthus.github.io/news-briefing/{filename}?v=$GITHUB_RUN_ID"', step
                )
                for flag in ("--fail", "--max-filesize 50000000", "--retry 3", "--remove-on-error"):
                    self.assertIn(flag, step)

    def test_only_a_definite_404_starts_a_new_metrics_ledger(self) -> None:
        """metrics.json keeps every date; a transient download failure must
        stop the build rather than restart the ledger from seven days."""
        download = _step("Download prior metrics ledger")
        self.assertIn("--write-out '%{http_code}'", download)
        self.assertRegex(
            download,
            r'if \[\[ ! -f prior-metrics\.json && "\$status" == "404" \]\]; then\s+'
            r"touch prior-metrics-absent",
        )
        build = _step("Build static archive")
        self.assertRegex(
            build,
            r"\[\[ -f prior-metrics\.json \]\]; then\s+"
            r"args\+=\(--prior-metrics prior-metrics\.json\)\s+"
            r"elif \[\[ -f prior-metrics-absent \]\]; then\s+"
            r"args\+=\(--allow-empty-metrics\)\s+fi",
        )
        self.assertNotIn("continue-on-error", build)

    def test_uploads_only_encrypted_diagnostics_even_when_generation_needs_review(self) -> None:
        self.assertIn("- name: Upload encrypted briefing diagnostics\n        if: always()", WORKFLOW)
        self.assertIn("name: briefing-diagnostics-${{ github.run_id }}", WORKFLOW)
        self.assertIn("private-artifacts/briefing-diagnostics.tar.gz.enc", WORKFLOW)
        self.assertIn("python private_archive.py create", WORKFLOW)
        self.assertIn("corpora reports runs", WORKFLOW)
        self.assertNotIn("path: |\n            corpora", WORKFLOW)
        self.assertIn("retention-days: 14", WORKFLOW)


if __name__ == "__main__":
    unittest.main()
