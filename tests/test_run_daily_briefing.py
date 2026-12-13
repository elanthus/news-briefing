from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_runner.budget import GenerationBudget
from agent_runner.models import ProviderError
from agent_runner.runner import RunnerSettings, RunResult
from run_daily_briefing import PRODUCTION_MODEL_CHAIN, run_fallback_chain


class DailyBriefingFallbackTests(unittest.TestCase):
    @staticmethod
    def _settings(root: Path) -> RunnerSettings:
        return RunnerSettings(
            config_path=root / "config.json",
            prompt_path=root / "prompt.md",
            output_path=root / "briefing.md",
            corpus_path=root / "corpus.json",
        )

    def test_ready_but_degraded_attempt_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seen: list[str] = []

            def fake_run(provider, run_settings, run_dir, *, budget):
                seen.append(provider.model)
                run_dir.mkdir(parents=True)
                content = b"ready report with warnings\n"
                (run_dir / "final.md").write_bytes(content)
                run_settings.output_path.write_bytes(content)
                digest = hashlib.sha256(content).hexdigest()
                (run_dir / "manifest.json").write_text(
                    json.dumps({
                        "status": "complete",
                        "artifacts": {"final.md": digest},
                        "final": {
                            "status": "ready",
                            "artifact_type": "final",
                            "run_artifact": "final.md",
                            "output_sha256": digest,
                            "findings": [{"check": "source_health", "message": "one feed failed"}],
                        },
                    }),
                    encoding="utf-8",
                )
                return RunResult(0, run_dir, run_settings.output_path, "ready")

            with (
                patch("run_daily_briefing.run_workflow", side_effect=fake_run),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = run_fallback_chain(self._settings(root), root / "run", max_tokens=100_000)
        self.assertEqual(result.status, "ready")
        self.assertEqual(seen, [PRODUCTION_MODEL_CHAIN[0].model])

    def test_falls_back_in_order_and_preserves_failure_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self._settings(root)
            seen: list[tuple[str, float | None, str | None, int]] = []

            def fake_run(provider, run_settings, run_dir, *, budget):
                seen.append((
                    provider.model,
                    provider.temperature,
                    provider.reasoning_effort,
                    provider.max_tokens,
                ))
                run_dir.mkdir(parents=True)
                if provider.model == PRODUCTION_MODEL_CHAIN[0].model:
                    failure = ProviderError(
                        "openrouter HTTP 404: model not found",
                        transient=False,
                        status_code=404,
                        openrouter_model_404=True,
                    )
                    (run_dir / "manifest.json").write_text(
                        json.dumps({"status": "failed", "error": failure.record()}),
                        encoding="utf-8",
                    )
                    raise failure
                if provider.model != PRODUCTION_MODEL_CHAIN[-1].model:
                    preview = run_dir / "preview.md"
                    preview.write_text("quarantined fallback report\n", encoding="utf-8")
                    (run_dir / "manifest.json").write_text(
                        json.dumps(
                            {
                                "status": "complete",
                                "final": {
                                    "status": "rejected",
                                    "findings": [
                                        {
                                            "check": "ungrounded_link",
                                            "message": "outside corpus",
                                        }
                                    ],
                                },
                            }
                        ),
                        encoding="utf-8",
                    )
                    return RunResult(1, run_dir, preview, "rejected")
                final = run_dir / "final.md"
                content = b"ready MiMo report\n"
                final.write_bytes(content)
                run_settings.output_path.write_bytes(content)
                digest = hashlib.sha256(content).hexdigest()
                (run_dir / "manifest.json").write_text(
                    json.dumps(
                        {
                            "status": "complete",
                            "generation_totals": {
                                "calls": 2,
                                "latency_ms": 1250.0,
                                "input_tokens": 400,
                                "output_tokens": 80,
                                "cost_usd": 0.004,
                                "transport_attempts": 2,
                                "by_stage": {},
                            },
                            "citation_cardinality": {
                                "retained_items": 200,
                                "model_visible_handles": 200,
                                "selected_items": 25,
                            },
                            "artifacts": {"final.md": digest},
                            "final": {
                                "status": "ready",
                                "artifact_type": "final",
                                "run_artifact": "final.md",
                                "output_sha256": digest,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                return RunResult(0, run_dir, run_settings.output_path, "ready")

            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch("run_daily_briefing.run_workflow", side_effect=fake_run),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                result = run_fallback_chain(settings, root / "run", max_tokens=100_000)

            log = json.loads((root / "run/fallback-log.json").read_text(encoding="utf-8"))

        self.assertEqual(
            seen,
            [
                ("anthropic/claude-haiku-5.5", None, "high", 100_000),
                ("deepseek/deepseek-v4.1-flash-1017", 0.2, "high", 100_000),
                ("meta/muse-ember", 0.2, "high", 100_000),
                ("z-ai/glm-5.3", 0.2, "high", 100_000),
                ("google/gemini-3.7-flash", 0.2, None, 65_536),
            ],
        )
        self.assertEqual(result.status, "ready")
        self.assertEqual(result.selected_model, "google/gemini-3.7-flash")
        self.assertEqual(log["selected_model"], "google/gemini-3.7-flash")
        for attempt in log["attempts"][1:-1]:
            self.assertIn("ungrounded_link: outside corpus", attempt["failure_reason"])
        self.assertEqual(log["schema_version"], 2)
        self.assertEqual(log["attempts"][0]["failure"]["code"], "invalid_request")
        self.assertEqual(log["attempts"][0]["failure"]["status_code"], 404)
        self.assertIn("READY", stdout.getvalue())
        self.assertIn("FAILED", stderr.getvalue())

    def test_attempt_rows_record_their_share_of_the_shared_allowance(self) -> None:
        # The allowance is shared across the chain (and across backfill dates),
        # so each attempt records what it added: the only per-date attribution.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self._settings(root)
            budget = GenerationBudget()
            budget.known_spend_usd, budget.calls = 1.5, 7  # spend from an earlier backfill date

            def fake_run(provider, run_settings, run_dir, *, budget):
                run_dir.mkdir(parents=True)
                budget.reserve("prompt", {}, 10, 60)
                if provider.model == PRODUCTION_MODEL_CHAIN[0].model:
                    budget.settle(0.004)  # billed, then the attempt failed anyway
                    raise ProviderError("openrouter HTTP 500", transient=False, status_code=500)
                if provider.model == PRODUCTION_MODEL_CHAIN[1].model:
                    budget.settle(None)  # billing never arrived
                    preview = run_dir / "preview.md"
                    preview.write_text("quarantined\n", encoding="utf-8")
                    (run_dir / "manifest.json").write_text(json.dumps({
                        "status": "complete", "final": {"status": "rejected", "findings": []},
                    }), encoding="utf-8")
                    return RunResult(1, run_dir, preview, "rejected")
                budget.settle(0.002)
                budget.reserve("prose", {}, 10, 60)
                budget.settle(0.002)
                content = b"ready report\n"
                (run_dir / "final.md").write_bytes(content)
                run_settings.output_path.write_bytes(content)
                digest = hashlib.sha256(content).hexdigest()
                (run_dir / "manifest.json").write_text(json.dumps({
                    "status": "complete", "artifacts": {"final.md": digest},
                    "final": {"status": "ready", "artifact_type": "final", "run_artifact": "final.md",
                              "output_sha256": digest},
                }), encoding="utf-8")
                return RunResult(0, run_dir, run_settings.output_path, "ready")

            with (
                patch("run_daily_briefing.run_workflow", side_effect=fake_run),
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
            ):
                result = run_fallback_chain(settings, root / "run", max_tokens=100_000, budget=budget)
            log = json.loads((root / "run/fallback-log.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "ready")
        spends = [row["generation_spend"] for row in log["attempts"]]
        self.assertEqual([s["calls"] for s in spends], [1, 1, 2])
        self.assertEqual([s["unknown_cost_calls"] for s in spends], [0, 1, 0])
        self.assertEqual([round(s["known_usd"], 6) for s in spends], [0.004, 0.0, 0.004])
        # The earlier date's spend never leaks into this date's rows.
        self.assertAlmostEqual(log["generation_budget"]["known_spend_usd"], 1.508)
        self.assertEqual(log["generation_budget"]["calls"], 11)

    def test_ready_primary_stops_before_fallback_models(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self._settings(root)
            seen: list[str] = []

            def fake_run(provider, run_settings, run_dir, *, budget):
                seen.append(provider.model)
                run_dir.mkdir(parents=True)
                content = b"ready\n"
                (run_dir / "final.md").write_bytes(content)
                run_settings.output_path.write_bytes(content)
                digest = hashlib.sha256(content).hexdigest()
                (run_dir / "manifest.json").write_text(
                    json.dumps(
                        {
                            "status": "complete",
                            "generation_totals": {
                                "calls": 2,
                                "latency_ms": 1250.0,
                                "input_tokens": 400,
                                "output_tokens": 80,
                                "cost_usd": 0.004,
                                "transport_attempts": 2,
                                "by_stage": {},
                            },
                            "citation_cardinality": {
                                "retained_items": 200,
                                "model_visible_handles": 200,
                                "selected_items": 25,
                            },
                            "artifacts": {"final.md": digest},
                            "final": {
                                "status": "ready",
                                "artifact_type": "final",
                                "run_artifact": "final.md",
                                "output_sha256": digest,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                return RunResult(0, run_dir, run_settings.output_path, "ready")

            with (
                patch("run_daily_briefing.run_workflow", side_effect=fake_run),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = run_fallback_chain(settings, root / "run", max_tokens=20_000)
            log = json.loads((root / "run/fallback-log.json").read_text(encoding="utf-8"))

        self.assertEqual(seen, [PRODUCTION_MODEL_CHAIN[0].model])
        self.assertEqual(result.selected_model, PRODUCTION_MODEL_CHAIN[0].model)
        self.assertEqual(len(log["attempts"]), 1)

    def test_uncorrected_opaque_reference_advances_to_fallback_model(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self._settings(root)
            seen: list[str] = []

            def fake_run(provider, run_settings, run_dir, *, budget):
                seen.append(provider.model)
                run_dir.mkdir(parents=True)
                if provider.model == PRODUCTION_MODEL_CHAIN[0].model:
                    preview = run_dir / "preview.md"
                    preview.write_text("quarantined candidate\n", encoding="utf-8")
                    (run_dir / "manifest.json").write_text(
                        json.dumps({
                            "status": "complete",
                            "final": {
                                "status": "rejected",
                                "findings": [{
                                    "check": "opaque_reference_in_prose",
                                    "message": "summary contains citation_0042",
                                }],
                            },
                        }),
                        encoding="utf-8",
                    )
                    return RunResult(1, run_dir, preview, "rejected")

                content = b"fallback without opaque handles\n"
                (run_dir / "final.md").write_bytes(content)
                run_settings.output_path.write_bytes(content)
                digest = hashlib.sha256(content).hexdigest()
                (run_dir / "manifest.json").write_text(
                    json.dumps({
                        "status": "complete",
                        "artifacts": {"final.md": digest},
                        "final": {
                            "status": "ready",
                            "artifact_type": "final",
                            "run_artifact": "final.md",
                            "output_sha256": digest,
                        },
                    }),
                    encoding="utf-8",
                )
                return RunResult(0, run_dir, run_settings.output_path, "ready")

            with (
                patch("run_daily_briefing.run_workflow", side_effect=fake_run),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = run_fallback_chain(settings, root / "run", max_tokens=20_000)
            log = json.loads((root / "run/fallback-log.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "ready")
        self.assertEqual(seen, [candidate.model for candidate in PRODUCTION_MODEL_CHAIN[:2]])
        self.assertIn(
            "opaque_reference_in_prose",
            log["attempts"][0]["failure_reason"],
        )

    def test_ready_status_with_missing_artifacts_advances_to_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self._settings(root)
            seen: list[str] = []

            def fake_run(provider, run_settings, run_dir, *, budget):
                seen.append(provider.model)
                run_dir.mkdir(parents=True)
                if provider.model == PRODUCTION_MODEL_CHAIN[0].model:
                    return RunResult(0, run_dir, run_settings.output_path, "ready")
                content = b"verified fallback\n"
                (run_dir / "final.md").write_bytes(content)
                run_settings.output_path.write_bytes(content)
                digest = hashlib.sha256(content).hexdigest()
                (run_dir / "manifest.json").write_text(
                    json.dumps(
                        {
                            "status": "complete",
                            "artifacts": {"final.md": digest},
                            "final": {
                                "status": "ready",
                                "artifact_type": "final",
                                "run_artifact": "final.md",
                                "output_sha256": digest,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                return RunResult(0, run_dir, run_settings.output_path, "ready")

            with (
                patch("run_daily_briefing.run_workflow", side_effect=fake_run),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = run_fallback_chain(settings, root / "run", max_tokens=20_000)
            log = json.loads((root / "run/fallback-log.json").read_text(encoding="utf-8"))

        self.assertEqual(seen, [candidate.model for candidate in PRODUCTION_MODEL_CHAIN[:2]])
        self.assertEqual(result.selected_model, PRODUCTION_MODEL_CHAIN[1].model)
        self.assertEqual(
            log["attempts"][0]["failure_reason"],
            "ready result failed final artifact integrity checks",
        )


if __name__ == "__main__":
    unittest.main()
