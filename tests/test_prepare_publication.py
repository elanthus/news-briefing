from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path

import corpus_schema
from agent_runner.failures import FailureRecord
from agent_runner.integrity import run_provenance
from prepare_publication import _degraded_sources, prepare_publication
from tests.fs_helpers import symlink


class PreparePublicationTests(unittest.TestCase):
    def test_exhausted_chain_publishes_only_allowlisted_failure_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = root / "run"
            chain.mkdir()
            (chain / "fallback-log.json").write_text(json.dumps({
                "schema_version": 2, "status": "failed", "model_chain": ["google/gemini-3.7-flash"],
                "attempts": [{"model": "google/gemini-3.7-flash", "status": "failed",
                              "failure": FailureRecord("invalid_request", status_code=400).payload(),
                              "failure_reason": 'ProviderError: openrouter HTTP 400: private-data'}],
            }))
            record = prepare_publication(chain, root / "missing.json", root / "history", date(2026, 9, 6))
            self.assertEqual(record.disposition, "blocked")
            self.assertEqual(record.generation_failures[0].reason, "invalid_request")
            self.assertNotIn("private-data", json.dumps(record.payload()))
            self.assertFalse((root / "history/2026-09-06.md").exists())

    def test_degraded_sources_follow_the_runner_corpus_health_predicate(self) -> None:
        threshold = corpus_schema.QUIET_SOURCE_DEGRADED_THRESHOLD
        crowded = [
            {"source_type": "rss", "source_id": f"feed-{n}", "category": "science",
             "status": "quiet"}
            for n in range(threshold + 1)
        ]
        cases = {
            "single quiet source": (
                {"errors": [], "sources": [crowded[0]]},
                (),
            ),
            "quiet sources past the threshold": (
                {"errors": [], "sources": crowded},
                tuple(f"rss:feed-{n}" for n in range(threshold + 1)),
            ),
            "undated drop": (
                {"errors": [], "sources": [{
                    "source_type": "reddit", "source_id": "cursor", "status": "ok",
                    "parsed_entries": 4, "dated_entries": 3,
                }]},
                ("reddit:cursor",),
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name, (corpus, expected) in cases.items():
                with self.subTest(name):
                    path = Path(tmp) / "corpus.json"
                    path.write_text(json.dumps(corpus), encoding="utf-8")
                    health = [{"source_type": row["source_type"], "source_id": row["source_id"],
                               "category": row.get("category", "science"), "status": row["status"],
                               "parsed_entries": row.get("parsed_entries", 3),
                               "dated_entries": row.get("dated_entries", 3)} for row in corpus["sources"]]
                    labels = _degraded_sources(health)
                    self.assertEqual(labels, expected)
                    self.assertEqual(
                        bool(labels), corpus_schema.corpus_health_degraded(corpus)
                    )

    def test_resolves_selected_ready_run_from_fallback_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = root / "run"
            selected = chain / "02-deepseek-deepseek-v4-flash-0731"
            selected.mkdir(parents=True)
            content = b"fallback briefing\n"
            (selected / "final.md").write_bytes(content)
            self._write_manifest(selected, "ready", "final", "final.md", content, [])
            (chain / "fallback-log.json").write_text(
                json.dumps(
                    {
                        "status": "ready",
                        "selected_run_dir": selected.name,
                        "selected_model": "deepseek/deepseek-v4-flash-0731",
                    }
                ),
                encoding="utf-8",
            )

            history = root / "history"
            record = prepare_publication(
                chain, root / "missing-corpus.json", history, date(2026, 8, 20)
            )

            self.assertEqual(record.disposition, "ready")
            self.assertEqual((history / "2026-08-20.md").read_bytes(), content)

    def test_fallback_log_without_a_safe_ready_selection_fails_closed(self) -> None:
        invalid_logs: tuple[object, ...] = (
            {"status": "ready", "selected_run_dir": ""},
            {"status": "ready", "selected_run_dir": ".."},
            {"status": "ready", "selected_run_dir": "../outside"},
            {"status": "failed", "selected_run_dir": "01-tencent-hy3"},
            ["malformed"],
        )
        for fallback_log in invalid_logs:
            with self.subTest(fallback_log=fallback_log), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                chain = root / "run"
                chain.mkdir()
                stale_content = b"stale root briefing\n"
                (chain / "final.md").write_bytes(stale_content)
                self._write_manifest(
                    chain, "ready", "final", "final.md", stale_content, []
                )
                (chain / "fallback-log.json").write_text(
                    json.dumps(fallback_log),
                    encoding="utf-8",
                )

                history = root / "history"
                record = prepare_publication(
                    chain, root / "missing-corpus.json", history, date(2026, 8, 20)
                )

                self.assertEqual(record.disposition, "blocked")
                self.assertFalse((history / "2026-08-20.md").exists())

    def test_fallback_selection_cannot_escape_through_a_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = root / "run"
            outside = root / "outside"
            chain.mkdir()
            outside.mkdir()
            content = b"outside briefing\n"
            (outside / "final.md").write_bytes(content)
            self._write_manifest(outside, "ready", "final", "final.md", content, [])
            symlink(chain / "outbound", outside, target_is_directory=True)
            (chain / "fallback-log.json").write_text(
                json.dumps({"status": "ready", "selected_run_dir": "outbound"}),
                encoding="utf-8",
            )

            history = root / "history"
            record = prepare_publication(
                chain, root / "missing-corpus.json", history, date(2026, 8, 20)
            )

            self.assertEqual(record.disposition, "blocked")
            self.assertFalse((history / "2026-08-20.md").exists())

    def test_ready_fallback_log_cannot_select_a_review_required_child(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = root / "run"
            selected = chain / "01-tencent-hy3"
            selected.mkdir(parents=True)
            preview = b"review-required fallback preview\n"
            (selected / "preview.md").write_bytes(preview)
            self._write_manifest(
                selected,
                "review_required",
                "preview",
                "preview.md",
                preview,
                [
                    {
                        "level": "WARN",
                        "check": "unsupported_quotation",
                        "domain": "evidence",
                        "message": "Verify the selected fallback report.",
                    }
                ],
            )
            (chain / "fallback-log.json").write_text(
                json.dumps(
                    {
                        "status": "ready",
                        "selected_run_dir": selected.name,
                        "selected_model": "tencent/hy3",
                    }
                ),
                encoding="utf-8",
            )

            history = root / "history"
            record = prepare_publication(
                chain, root / "missing-corpus.json", history, date(2026, 8, 20)
            )

            self.assertEqual(record.disposition, "blocked")
            self.assertFalse((history / "2026-08-20.md").exists())

    def test_copies_hash_bound_review_preview_and_detailed_findings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            preview = b"review-required preview\n"
            (run / "preview.md").write_bytes(preview)
            findings = [
                {
                    "level": "WARN",
                    "check": "unsupported_quotation",
                    "domain": "evidence",
                    "message": (
                        "US Politics: 'Fuel restrictions end early' includes a quotation "
                        "not supported by the cited corpus excerpts"
                    ),
                },
                {
                    "level": "WARN",
                    "check": "unsupported_figure",
                    "domain": "quality",
                    "message": "US Politics: 'Fuel restrictions end early' states '1'",
                },
                {
                    "level": "WARN",
                    "check": "low_claim_evidence_overlap",
                    "domain": "quality",
                    "message": "US Politics: claim and evidence share no distinctive terms",
                },
            ]
            structured = {
                "sections": {
                    "US Politics": {
                        "topics": [
                            {
                                "headline": "Fuel restrictions end early",
                                "summary": "Starts Sept. 1; see https://model.example/claim",
                                "citation_refs": ["citation_0001"],
                            }
                        ]
                    }
                }
            }
            self._write_manifest(
                run,
                "review_required",
                "preview",
                "preview.md",
                preview,
                findings,
                structured=structured,
            )
            corpus = root / "corpus.json"
            corpus.write_text(
                json.dumps(
                    {
                        "errors": [
                            {"source_type": "reddit", "source_id": "cursor"},
                            {"source_type": "reddit", "source_id": "cursor"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            history = root / "history"
            record = prepare_publication(run, corpus, history, date(2026, 8, 20))

            self.assertEqual(record.disposition, "review_required")
            self.assertEqual(record.findings_count, 1)
            self.assertIn("includes a quotation", record.findings[0].message)
            self.assertIsNotNone(record.findings[0].context)
            assert record.findings[0].context is not None
            self.assertEqual(record.findings[0].context.section, "US Politics")
            self.assertIn("https://model.example/claim", record.findings[0].context.model_authored)
            self.assertEqual(record.degraded_sources, ("source health unavailable",))
            self.assertEqual((history / "2026-08-20.md").read_bytes(), preview)
            # low_claim_evidence_overlap is one of the four advisory checks
            # (issue #171): it is visible, but never counted as actionable.
            self.assertEqual(len(record.advisory_findings), 1)
            self.assertEqual(record.advisory_findings[0].check, "low_claim_evidence_overlap")
            sidecar = json.loads((history / "2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["findings"][0]["message"], findings[0]["message"])
            self.assertEqual(len(sidecar["findings"]), 1)
            self.assertNotIn("unsupported_figure", json.dumps(sidecar))
            self.assertEqual(sidecar["advisory_findings"][0]["check"], "low_claim_evidence_overlap")
            self.assertEqual(
                sidecar["findings"][0]["context"]["headline"],
                "Fuel restrictions end early",
            )

    def test_copies_hash_bound_ready_final_without_exposing_finding_details(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"ready briefing\n"
            (run / "final.md").write_bytes(content)
            raw_findings = [
                {"level": "WARN", "check": "editorial", "domain": "editorial", "message": "note"},
                {
                    "level": "WARN",
                    "check": "unsupported_figure",
                    "domain": "quality",
                    "message": "figure absent from excerpt",
                },
            ]
            self._write_manifest(run, "ready", "final", "final.md", content, raw_findings)

            history = root / "history"
            record = prepare_publication(run, root / "missing-corpus.json", history, date(2026, 8, 20))

            self.assertEqual(record.disposition, "ready")
            self.assertEqual(record.findings_count, 1)
            self.assertEqual(record.findings, ())
            # unsupported_figure is a quality finding, but not one of the four
            # advisory checks (issue #171); it stays out of the public entry.
            self.assertEqual(record.advisory_findings, ())
            self.assertEqual((history / "2026-08-20.md").read_bytes(), content)
            sidecar = json.loads((history / "2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["advisory_findings"], [])

    def test_ready_run_with_only_quality_findings_has_zero_count_and_advisory_list(self) -> None:
        # Issue #171: a `ready` run whose only findings are nonblocking quality
        # notes must not read as "0 findings" with nothing to show for it.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"ready briefing\n"
            (run / "final.md").write_bytes(content)
            raw_findings = [
                {
                    "level": "WARN",
                    "check": "slots_underfilled",
                    "domain": "quality",
                    "message": (
                        "World Events: 2 topics, expected 5; "
                        "26 unused eligible corpus item(s) remain"
                    ),
                },
            ]
            self._write_manifest(run, "ready", "final", "final.md", content, raw_findings)

            history = root / "history"
            record = prepare_publication(run, root / "missing-corpus.json", history, date(2026, 8, 20))

            self.assertEqual(record.disposition, "ready")
            self.assertEqual(record.findings_count, 0)
            self.assertEqual(record.findings, ())
            self.assertEqual(len(record.advisory_findings), 1)
            self.assertEqual(record.advisory_findings[0].check, "slots_underfilled")
            sidecar = json.loads((history / "2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["findings_count"], 0)
            self.assertEqual(len(sidecar["advisory_findings"]), 1)
            self.assertEqual(sidecar["advisory_findings"][0]["check"], "slots_underfilled")

    def test_ready_run_malformed_finding_is_not_counted_as_actionable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"ready briefing\n"
            (run / "final.md").write_bytes(content)
            raw_findings = [
                {"level": "WARN", "check": "editorial", "domain": "editorial", "message": "note"},
                {"level": "WARN", "check": "editorial", "message": "missing domain"},
                {
                    "level": "WARN",
                    "check": "slots_underfilled",
                    "domain": "quality",
                    "message": "World Events: 2 topics, expected 5",
                },
            ]
            self._write_manifest(run, "ready", "final", "final.md", content, raw_findings)

            history = root / "history"
            record = prepare_publication(run, root / "missing-corpus.json", history, date(2026, 8, 20))

            self.assertEqual(record.disposition, "ready")
            self.assertEqual(record.findings_count, 1)
            self.assertEqual(record.findings, ())
            # The review list is all-or-nothing, so one malformed row empties it.
            self.assertEqual(record.advisory_findings, ())
            sidecar = json.loads((history / "2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["findings_count"], 1)
            self.assertEqual(sidecar["advisory_findings"], [])

    def test_ready_run_with_no_findings_has_empty_advisory_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"ready briefing\n"
            (run / "final.md").write_bytes(content)
            self._write_manifest(run, "ready", "final", "final.md", content, [])

            history = root / "history"
            record = prepare_publication(run, root / "missing-corpus.json", history, date(2026, 8, 20))

            self.assertEqual(record.disposition, "ready")
            self.assertEqual(record.findings_count, 0)
            self.assertEqual(record.advisory_findings, ())
            sidecar = json.loads((history / "2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["advisory_findings"], [])

    def test_ready_run_with_malformed_raw_finding_fails_soft_to_empty_advisory_list(self) -> None:
        # A malformed raw finding must not touch the `ready` disposition or the
        # actionable count; it only drops the (already-nonblocking) advisory
        # list for that run, the same fail-soft behavior _review_findings
        # already gives review_required.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"ready briefing\n"
            (run / "final.md").write_bytes(content)
            raw_findings = [
                {
                    "level": "WARN",
                    "check": "slots_underfilled",
                    "domain": "quality",
                    "message": "World Events: 2 topics, expected 5",
                },
                {"level": "WARN", "check": "exclusion_log_missing", "domain": "quality"},
            ]
            self._write_manifest(run, "ready", "final", "final.md", content, raw_findings)

            history = root / "history"
            record = prepare_publication(run, root / "missing-corpus.json", history, date(2026, 8, 20))

            self.assertEqual(record.disposition, "ready")
            self.assertEqual(record.findings_count, 0)
            self.assertEqual(record.advisory_findings, ())
            sidecar = json.loads((history / "2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["findings_count"], 0)
            self.assertEqual(sidecar["advisory_findings"], [])

    def test_structured_paths_attach_included_and_excluded_story_context(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            preview = b"review-required preview\n"
            (run / "preview.md").write_bytes(preview)
            findings = [
                {
                    "level": "ERROR",
                    "check": "category_ineligible_ref",
                    "domain": "editorial",
                    "message": (
                        "topics.AI News[0] uses citation_0001 from ineligible "
                        "category us_politics"
                    ),
                },
                {
                    "level": "ERROR",
                    "check": "duplicate_item",
                    "domain": "editorial",
                    "message": (
                        "excluded_topics.US News[0] repeats item_0001, already used "
                        "by topics.US Politics[0]"
                    ),
                },
            ]
            structured = {
                "sections": {
                    "AI News": {"topics": [{
                        "headline": "AI story",
                        "summary": "Summary",
                        "citation_refs": ["citation_0001"],
                    }]},
                },
                "excluded_topics": {
                    "US News": [{
                        "headline": "Excluded story",
                        "reason": "Lower impact",
                        "citation_refs": ["citation_0002"],
                    }],
                },
            }
            self._write_manifest(
                run,
                "review_required",
                "preview",
                "preview.md",
                preview,
                findings,
                structured=structured,
            )

            record = prepare_publication(
                run,
                root / "corpus.json",
                root / "history",
                date(2026, 8, 20),
            )

            included_context = record.findings[0].context
            excluded_context = record.findings[1].context
            self.assertIsNotNone(included_context)
            self.assertIsNotNone(excluded_context)
            assert included_context is not None
            assert excluded_context is not None
            self.assertEqual(included_context.section, "AI News")
            self.assertEqual(included_context.headline, "AI story")
            self.assertEqual(
                excluded_context.section,
                "Excluded Topics: US News",
            )
            self.assertEqual(excluded_context.headline, "Excluded story")

    def test_rejected_run_remains_status_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            preview = b"rejected preview"
            (run / "preview.md").write_bytes(preview)
            findings = [
                {"level": "ERROR", "check": "ungrounded_link", "domain": "evidence", "message": "bad link"}
            ]
            self._write_manifest(run, "rejected", "preview", "preview.md", preview, findings)

            history = root / "history"
            record = prepare_publication(run, root / "corpus.json", history, date(2026, 8, 20))

            self.assertEqual(record.disposition, "rejected")
            self.assertEqual(record.findings_count, 1)
            self.assertEqual(record.findings, ())
            self.assertFalse((history / "2026-08-20.md").exists())

    def test_hash_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"tampered preview"
            (run / "preview.md").write_bytes(content)
            findings = [
                {
                    "level": "WARN",
                    "check": "unsupported_quotation",
                    "domain": "evidence",
                    "message": "Verify it.",
                }
            ]
            self._write_manifest(run, "review_required", "preview", "preview.md", b"different", findings)

            history = root / "history"
            record = prepare_publication(run, root / "corpus.json", history, date(2026, 8, 20))

            self.assertEqual(record.disposition, "blocked")
            self.assertEqual(record.findings_count, 0)
            self.assertFalse((history / "2026-08-20.md").exists())

    def test_tampered_structured_artifact_is_not_exposed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            preview = "## US Politics\n\n**Fuel story** — Starts Sept. 1.\n".encode()
            (run / "preview.md").write_bytes(preview)
            findings = [
                {
                    "level": "WARN",
                    "check": "unsupported_quotation",
                    "domain": "evidence",
                    "message": "US Politics: 'Fuel story' states '1', which is unsupported",
                }
            ]
            self._write_manifest(
                run,
                "review_required",
                "preview",
                "preview.md",
                preview,
                findings,
                structured={
                    "sections": {
                        "US Politics": {
                            "topics": [{"headline": "Fuel story", "summary": "Starts Sept. 1."}]
                        }
                    }
                },
            )
            (run / "attempt-01-structured.json").write_text(
                '{"sections":{"US Politics":{"topics":[{"headline":"Fuel story",'
                '"summary":"https://attacker.invalid"}]}}}',
                encoding="utf-8",
            )

            record = prepare_publication(
                run,
                root / "corpus.json",
                root / "history",
                date(2026, 8, 20),
            )

            self.assertEqual(record.disposition, "review_required")
            self.assertIsNone(record.findings[0].context)
            self.assertNotIn(
                "attacker.invalid",
                (root / "history/2026-08-20.json").read_text(encoding="utf-8"),
            )

    def test_malformed_structured_attempt_metadata_is_not_exposed(self) -> None:
        malformed = (
            {"structured_name": "nested/attempt-01-structured.json"},
            {"attempt_index": 2},
        )
        for overrides in malformed:
            with self.subTest(**overrides), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                run = root / "run"
                run.mkdir()
                preview = "## US Politics\n\n**Fuel story** — Starts Sept. 1.\n".encode()
                (run / "preview.md").write_bytes(preview)
                findings = [{
                    "level": "WARN",
                    "check": "unsupported_quotation",
                    "domain": "evidence",
                    "message": "US Politics: 'Fuel story' states '1', which is unsupported",
                }]
                self._write_manifest(
                    run,
                    "review_required",
                    "preview",
                    "preview.md",
                    preview,
                    findings,
                    structured={"sections": {"US Politics": {"topics": [{
                        "headline": "Fuel story",
                        "summary": "Starts Sept. 1.",
                    }]}}},
                    **overrides,
                )

                record = prepare_publication(
                    run,
                    root / "corpus.json",
                    root / "history",
                    date(2026, 8, 20),
                )

                self.assertEqual(record.disposition, "review_required")
                self.assertIsNone(record.findings[0].context)

    def test_malformed_review_finding_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"preview"
            (run / "preview.md").write_bytes(content)
            findings = [{"level": "WARN", "check": "unsupported_quotation", "message": "missing domain"}]
            self._write_manifest(run, "review_required", "preview", "preview.md", content, findings)

            record = prepare_publication(
                run,
                root / "corpus.json",
                root / "history",
                date(2026, 8, 20),
            )

            self.assertEqual(record.disposition, "blocked")
            self.assertEqual(record.findings, ())

    def test_deterministic_repair_copies_repair_actions_to_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"ready briefing after repair\n"
            (run / "final.md").write_bytes(content)
            repair_actions = [
                {"action": "drop_entry", "path": "topics.AI News[1]", "reason": "duplicate item"},
                {"action": "drop_ref", "path": "topics.US News[0]", "reason": "ineligible category"},
            ]
            self._write_manifest(
                run, "ready", "final", "final.md", content, [],
                structured={"sections": {"AI News": {"topics": []}}},
                final_attempt_kind="deterministic_repair",
                final_repair_actions=repair_actions,
            )

            record = prepare_publication(
                run, root / "corpus.json", root / "history", date(2026, 8, 20),
            )

            self.assertEqual(record.disposition, "ready")
            self.assertEqual(len(record.repair_actions), 2)
            self.assertEqual(record.repair_actions[0]["action"], "drop_entry")
            self.assertEqual(record.repair_actions[0]["path"], "topics.AI News[1]")
            sidecar = json.loads((root / "history/2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["repair_actions"], repair_actions)

    def test_ready_run_without_repair_has_empty_repair_actions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"ready briefing\n"
            (run / "final.md").write_bytes(content)
            self._write_manifest(run, "ready", "final", "final.md", content, [])

            record = prepare_publication(
                run, root / "corpus.json", root / "history", date(2026, 8, 20),
            )

            self.assertEqual(record.disposition, "ready")
            self.assertEqual(record.repair_actions, ())
            sidecar = json.loads((root / "history/2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["repair_actions"], [])

    def test_rejected_run_keeps_repair_actions_out_of_the_sidecar(self) -> None:
        # Non-public dispositions retain only findings_count; repair provenance
        # is published only alongside a public artifact.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            preview = b"rejected preview\n"
            (run / "preview.md").write_bytes(preview)
            findings = [
                {
                    "level": "ERROR",
                    "check": "unknown_citation_ref",
                    "domain": "evidence",
                    "message": "topics.AI News[0] contains unknown citation ref 'citation_9999'",
                },
            ]
            self._write_manifest(
                run, "rejected", "preview", "preview.md", preview, findings,
                structured={"sections": {"AI News": {"topics": []}}},
                final_attempt_kind="deterministic_repair",
                final_repair_actions=[
                    {
                        "action": "drop_entry",
                        "path": "topics.AI News[1]",
                        "reason": "duplicate item",
                    },
                ],
            )

            record = prepare_publication(
                run, root / "corpus.json", root / "history", date(2026, 8, 20),
            )

            self.assertEqual(record.disposition, "rejected")
            self.assertEqual(record.repair_actions, ())
            sidecar = json.loads((root / "history/2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["repair_actions"], [])

    def test_review_required_findings_carry_structured_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            preview = b"review-required preview\n"
            (run / "preview.md").write_bytes(preview)
            findings = [
                {
                    "level": "WARN",
                    "check": "unsupported_quotation",
                    "domain": "evidence",
                    "message": (
                        "topics.AI News[0].summary includes a quotation "
                        "not supported by the cited corpus excerpts"
                    ),
                },
            ]
            structured = {
                "sections": {
                    "AI News": {"topics": [{
                        "headline": "Big AI story",
                        "summary": "Summary here",
                        "citation_refs": ["citation_0001"],
                    }]},
                },
            }
            self._write_manifest(
                run, "review_required", "preview", "preview.md", preview, findings,
                structured=structured,
            )

            record = prepare_publication(
                run, root / "corpus.json", root / "history", date(2026, 8, 20),
            )

            self.assertEqual(record.disposition, "review_required")
            ctx = record.findings[0].context
            self.assertIsNotNone(ctx)
            assert ctx is not None
            self.assertEqual(ctx.path, "topics.AI News[0]")
            self.assertEqual(ctx.section, "AI News")
            sidecar = json.loads((root / "history/2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["findings"][0]["context"]["path"], "topics.AI News[0]")

    def test_provenance_derived_from_manifest_and_fallback_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = root / "run"
            selected = chain / "02-deepseek-deepseek-v4-flash-0731"
            selected.mkdir(parents=True)
            content = b"fallback briefing\n"
            (selected / "final.md").write_bytes(content)
            self._write_manifest(
                selected, "ready", "final", "final.md", content, [],
                provider="openrouter",
                model="deepseek/deepseek-v4-flash-0731",
                prompt_sha256="b" * 64,
                extra_attempts=[
                    {"kind": "selection"},
                    {"kind": "selection_correction"},
                    {"kind": "prose"},
                    {
                        "kind": "deterministic_repair",
                        "repair_actions": [
                            {"action": "drop_entry", "path": "topics.AI News[1]", "reason": "duplicate"},
                        ],
                    },
                ],
            )
            (chain / "fallback-log.json").write_text(
                json.dumps({
                    "status": "ready",
                    "selected_run_dir": selected.name,
                    "selected_model": "deepseek/deepseek-v4-flash-0731",
                    "model_chain": ["tencent/hy3", "deepseek/deepseek-v4-flash-0731", "google/gemini-3.7-flash"],
                    "attempts": [
                        {
                            "index": 1, "model": "tencent/hy3",
                            "status": "failed", "run_dir": "01-tencent-hy3",
                        },
                        {
                            "index": 2, "model": "deepseek/deepseek-v4-flash-0731",
                            "status": "ready", "run_dir": selected.name,
                        },
                    ],
                }),
                encoding="utf-8",
            )

            record = prepare_publication(
                chain, root / "missing-corpus.json", root / "history", date(2026, 8, 20)
            )

            self.assertEqual(record.disposition, "ready")
            self.assertIsNotNone(record.provenance)
            assert record.provenance is not None
            self.assertEqual(record.provenance.provider, "openrouter")
            self.assertEqual(record.provenance.model, "deepseek/deepseek-v4-flash-0731")
            self.assertEqual(record.provenance.attempt_index, 2)
            self.assertEqual(record.provenance.attempt_count, 3)
            self.assertEqual(record.provenance.selection_corrections, 1)
            self.assertEqual(record.provenance.prose_corrections, 0)
            self.assertEqual(record.provenance.repair_action_count, 1)
            self.assertEqual(record.provenance.prompt_sha256, "b" * 64)
            sidecar = json.loads((root / "history/2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["provenance"]["attempt_index"], 2)
            self.assertEqual(sidecar["provenance"]["attempt_count"], 3)

    @staticmethod
    def _generation_cost(record) -> dict[str, object]:
        costs = [cost for cost in record.integrity["costs"] if cost["phase"] == "generation"]
        assert len(costs) == 1, record.integrity["costs"]
        return costs[0]

    def _ready_chain(self, root: Path, attempts: list[dict[str, object]],
                     timing: dict[str, object] | None = None) -> Path:
        chain = root / "run"
        selected = chain / "02-deepseek-deepseek-v4-flash-0731"
        selected.mkdir(parents=True)
        content = b"fallback briefing\n"
        (selected / "final.md").write_bytes(content)
        self._write_manifest(selected, "ready", "final", "final.md", content, [],
                             provider="openrouter", model="deepseek/deepseek-v4-flash-0731",
                             prompt_sha256="b" * 64,
                             started_at="2026-08-20T13:33:00+00:00", completed_at="2026-08-20T13:36:00+00:00")
        (chain / "fallback-log.json").write_text(json.dumps({
            "status": "ready", "selected_run_dir": selected.name,
            "selected_model": "deepseek/deepseek-v4-flash-0731",
            "model_chain": ["tencent/hy3", "deepseek/deepseek-v4-flash-0731", "google/gemini-3.7-flash"],
            "attempts": attempts, **(timing or {}),
        }), encoding="utf-8")
        return chain

    def test_generation_timing_spans_the_whole_chain_not_the_selected_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = self._ready_chain(root, [
                {"index": 1, "model": "tencent/hy3", "status": "failed", "run_dir": "01-tencent-hy3",
                 "generation_spend": {"known_usd": 0.0125, "unknown_cost_calls": 0, "calls": 2}},
                {"index": 2, "model": "deepseek/deepseek-v4-flash-0731", "status": "ready",
                 "run_dir": "02-deepseek-deepseek-v4-flash-0731",
                 "generation_spend": {"known_usd": 0.03, "unknown_cost_calls": 0, "calls": 2}},
            ], timing={"started_at": "2026-08-20T13:30:00+00:00", "completed_at": "2026-08-20T13:36:05+00:00"})
            record = prepare_publication(chain, root / "missing-corpus.json", root / "history", date(2026, 8, 20))
            # The failed first model's three minutes are part of what the day cost in time.
            self.assertEqual(record.integrity["generation_timing"],
                             {"started_at": "2026-08-20T13:30:00+00:00", "completed_at": "2026-08-20T13:36:05+00:00"})
            sidecar = json.loads((root / "history/2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["integrity"]["generation_timing"]["completed_at"], "2026-08-20T13:36:05+00:00")
            self.assertEqual(sidecar["integrity"]["version"], 2)

    def test_generation_timing_is_unrecorded_when_the_chain_log_cannot_be_trusted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            attempts = [{"index": 2, "model": "deepseek/deepseek-v4-flash-0731", "status": "ready",
                         "run_dir": "02-deepseek-deepseek-v4-flash-0731",
                         "generation_spend": {"known_usd": 0.03, "unknown_cost_calls": 0, "calls": 2}}]
            # Reversed timestamps are recorded but unusable: a warning and no value.
            chain = self._ready_chain(root, attempts, timing={
                "started_at": "2026-08-20T13:36:05+00:00", "completed_at": "2026-08-20T13:30:00+00:00"})
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                record = prepare_publication(chain, root / "missing-corpus.json", root / "history",
                                             date(2026, 8, 20))
            self.assertIsNone(record.integrity["generation_timing"])
            self.assertIn("generation timing is unusable", stderr.getvalue())
            # A chain log without timestamps is silently unrecorded, and the
            # selected run's own manifest span is not substituted for the chain's.
            shutil.rmtree(chain)
            chain = self._ready_chain(root, attempts)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                record = prepare_publication(chain, root / "missing-corpus.json", root / "history",
                                             date(2026, 8, 20))
            self.assertIsNone(record.integrity["generation_timing"])
            self.assertNotIn("generation timing", stderr.getvalue())

    def test_generation_timing_comes_from_the_manifest_without_a_fallback_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"manual briefing\n"
            (run / "final.md").write_bytes(content)
            self._write_manifest(
                run, "ready", "final", "final.md", content, [],
                provider="openrouter", model="tencent/hy3", prompt_sha256="c" * 64,
                started_at="2026-08-20T13:30:00+00:00", completed_at="2026-08-20T13:32:30+00:00",
            )
            record = prepare_publication(run, root / "missing-corpus.json", root / "history", date(2026, 8, 20))
            self.assertEqual(record.integrity["generation_timing"],
                             {"started_at": "2026-08-20T13:30:00+00:00", "completed_at": "2026-08-20T13:32:30+00:00"})

    def test_generation_cost_sums_every_chain_attempt_including_failed_ones(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = self._ready_chain(root, [
                {"index": 1, "model": "tencent/hy3", "status": "failed", "run_dir": "01-tencent-hy3",
                 "generation_spend": {"known_usd": 0.0125, "unknown_cost_calls": 1, "calls": 2}},
                {"index": 2, "model": "deepseek/deepseek-v4-flash-0731", "status": "ready",
                 "run_dir": "02-deepseek-deepseek-v4-flash-0731",
                 "generation_spend": {"known_usd": 0.03, "unknown_cost_calls": 0, "calls": 2}},
            ])
            record = prepare_publication(chain, root / "missing-corpus.json", root / "history", date(2026, 8, 20))
            self.assertEqual(record.disposition, "ready")
            cost = self._generation_cost(record)
            self.assertAlmostEqual(cost["reported_cost_usd"], 0.0425)
            self.assertEqual(cost["unknown_cost_calls"], 1)
            # Generation leads the cost list so the record reads chronologically.
            self.assertEqual(record.integrity["costs"][0]["phase"], "generation")
            sidecar = json.loads((root / "history/2026-08-20.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["integrity"]["costs"][0]["phase"], "generation")

    def test_generation_cost_is_unknown_when_any_attempt_lacks_a_recorded_share(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = self._ready_chain(root, [
                {"index": 1, "model": "tencent/hy3", "status": "failed", "run_dir": "01-tencent-hy3"},
                {"index": 2, "model": "deepseek/deepseek-v4-flash-0731", "status": "ready",
                 "run_dir": "02-deepseek-deepseek-v4-flash-0731",
                 "generation_spend": {"known_usd": 0.03, "unknown_cost_calls": 0, "calls": 2}},
            ])
            record = prepare_publication(chain, root / "missing-corpus.json", root / "history", date(2026, 8, 20))
            # A partial sum would read as a total; the date is unknown instead.
            self.assertEqual(self._generation_cost(record),
                             {"phase": "generation", "reported_cost_usd": None, "unknown_cost_calls": None})

    def test_generation_cost_outside_public_bounds_is_unknown_with_a_warning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = self._ready_chain(root, [
                {"index": 2, "model": "deepseek/deepseek-v4-flash-0731", "status": "ready",
                 "run_dir": "02-deepseek-deepseek-v4-flash-0731",
                 "generation_spend": {"known_usd": 250.0, "unknown_cost_calls": 0, "calls": 2}},
            ])
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                record = prepare_publication(chain, root / "missing-corpus.json", root / "history",
                                             date(2026, 8, 20))
            self.assertIsNone(self._generation_cost(record)["reported_cost_usd"])
            self.assertIn("generation spend exceeds the public record bounds", stderr.getvalue())

    def test_generation_cost_comes_from_the_manifest_budget_without_a_fallback_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"manual briefing\n"
            (run / "final.md").write_bytes(content)
            self._write_manifest(
                run, "ready", "final", "final.md", content, [],
                provider="openrouter", model="tencent/hy3", prompt_sha256="c" * 64,
                generation_budget={"schema_version": 1, "limit_usd": 25.0, "deadline_epoch": 1.0,
                                   "known_spend_usd": 0.0208, "unknown_reserved_usd": 0.0,
                                   "unknown_cost_calls": 0, "calls": 2, "in_flight_usd": 0.0,
                                   "stop_reason": None},
            )
            record = prepare_publication(run, root / "missing-corpus.json", root / "history", date(2026, 8, 20))
            cost = self._generation_cost(record)
            self.assertAlmostEqual(cost["reported_cost_usd"], 0.0208)
            self.assertEqual(cost["unknown_cost_calls"], 0)

    def test_exhausted_chain_still_publishes_its_generation_spend(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chain = root / "run"
            chain.mkdir()
            (chain / "fallback-log.json").write_text(json.dumps({
                "schema_version": 2, "status": "failed", "model_chain": ["google/gemini-3.7-flash"],
                "attempts": [{"model": "google/gemini-3.7-flash", "status": "failed",
                              "failure": FailureRecord("invalid_request", status_code=400).payload(),
                              "failure_reason": "ProviderError: openrouter HTTP 400: private-data",
                              "generation_spend": {"known_usd": 0.0, "unknown_cost_calls": 1, "calls": 1}}],
            }))
            record = prepare_publication(chain, root / "missing.json", root / "history", date(2026, 9, 6))
            self.assertEqual(record.disposition, "blocked")
            self.assertEqual(record.integrity["decision"], "unpublished")
            # The only cost on a blocked day is what its failed attempts spent.
            self.assertEqual(record.integrity["costs"],
                             [{"phase": "generation", "reported_cost_usd": 0.0, "unknown_cost_calls": 1}])
            self.assertNotIn("private-data", json.dumps(record.payload()))

    def test_provenance_defaults_to_single_attempt_without_a_fallback_log(self) -> None:
        # A manual run_briefing.py run has no fallback-chain log at all.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"manual briefing\n"
            (run / "final.md").write_bytes(content)
            self._write_manifest(
                run, "ready", "final", "final.md", content, [],
                provider="claude-code-cli",
                model="claude-opus-4",
                prompt_sha256="c" * 64,
            )

            record = prepare_publication(
                run, root / "missing-corpus.json", root / "history", date(2026, 8, 20)
            )

            self.assertIsNotNone(record.provenance)
            assert record.provenance is not None
            self.assertEqual(record.provenance.provider, "claude-code-cli")
            self.assertEqual(record.provenance.attempt_index, 1)
            self.assertEqual(record.provenance.attempt_count, 1)
            self.assertEqual(record.provenance.selection_corrections, 0)
            self.assertEqual(record.provenance.prose_corrections, 0)
            self.assertEqual(record.provenance.repair_action_count, 0)

    def test_provenance_absent_when_manifest_predates_provider_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"ready briefing\n"
            (run / "final.md").write_bytes(content)
            self._write_manifest(run, "ready", "final", "final.md", content, [])

            record = prepare_publication(
                run, root / "missing-corpus.json", root / "history", date(2026, 8, 20)
            )

            self.assertEqual(record.disposition, "ready")
            self.assertIsNone(record.provenance)
            sidecar = json.loads((root / "history/2026-08-20.json").read_text(encoding="utf-8"))
            self.assertIsNone(sidecar["provenance"])

    def test_provenance_is_absent_for_non_public_dispositions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            preview = b"rejected preview\n"
            (run / "preview.md").write_bytes(preview)
            findings = [
                {"level": "ERROR", "check": "ungrounded_link", "domain": "evidence", "message": "bad link"}
            ]
            self._write_manifest(
                run, "rejected", "preview", "preview.md", preview, findings,
                provider="openrouter", model="tencent/hy3", prompt_sha256="d" * 64,
            )

            record = prepare_publication(
                run, root / "corpus.json", root / "history", date(2026, 8, 20)
            )

            self.assertEqual(record.disposition, "rejected")
            self.assertIsNone(record.provenance)

    def test_provenance_warns_on_stderr_when_prompt_hash_is_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            content = b"ready briefing\n"
            (run / "final.md").write_bytes(content)
            self._write_manifest(
                run, "ready", "final", "final.md", content, [],
                provider="openrouter", model="tencent/hy3",
                prompt_sha256="not-a-sha256-digest",
            )

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                record = prepare_publication(
                    run, root / "missing-corpus.json", root / "history", date(2026, 8, 20)
                )

            self.assertEqual(record.disposition, "ready")
            self.assertIsNone(record.provenance)
            self.assertIn(str(run), stderr.getvalue())
            self.assertIn("provenance", stderr.getvalue())
            sidecar = json.loads((root / "history/2026-08-20.json").read_text(encoding="utf-8"))
            self.assertIsNone(sidecar["provenance"])

    def test_provenance_skips_malformed_attempt_rows_and_needs_an_attempt_list(self) -> None:
        manifest: dict[str, object] = {
            "provider": {"provider": "openrouter", "model": "tencent/hy3"},
            "identity": {"prompt_sha256": "e" * 64},
        }
        attempts = [
            "not an attempt",
            {"kind": "selection_repair", "repair_actions": "three"},
            {"kind": "deterministic_repair", "repair_actions": [
                {"action": "drop_entry", "path": "topics.AI News[1]", "reason": "duplicate"},
            ]},
            {"kind": "correction"},
        ]

        provenance = run_provenance({**manifest, "attempts": attempts})

        assert provenance is not None
        self.assertEqual(provenance["repair_action_count"], 1)
        self.assertEqual(provenance["prose_corrections"], 1)
        self.assertIsNone(run_provenance(manifest))
        self.assertIsNone(run_provenance({**manifest, "attempts": {"kind": "correction"}}))

    @staticmethod
    def _write_manifest(
        run: Path,
        status: str,
        artifact_type: str,
        artifact_name: str,
        digest_content: bytes,
        findings: list[dict[str, str]],
        *,
        structured: dict[str, object] | None = None,
        structured_name: str = "attempt-01-structured.json",
        attempt_index: int = 1,
        final_attempt_kind: str | None = None,
        final_repair_actions: list[dict[str, str]] | None = None,
        provider: str | None = None,
        model: str | None = None,
        prompt_sha256: str | None = None,
        extra_attempts: list[dict[str, object]] | None = None,
        generation_budget: dict[str, object] | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
    ) -> None:
        artifacts = {artifact_name: hashlib.sha256(digest_content).hexdigest()}
        attempts: list[dict[str, object]] = list(extra_attempts or [])
        final_attempt: dict[str, object] = {}
        if structured is not None:
            structured_content = json.dumps(structured, ensure_ascii=False).encode("utf-8")
            # The manifest keeps the declared name, but the file is always written
            # flat, so a nested structured_name stays unresolvable on disk.
            (run / Path(structured_name).name).write_bytes(structured_content)
            artifacts[structured_name] = hashlib.sha256(structured_content).hexdigest()
            attempt_row: dict[str, object] = {
                "index": attempt_index,
                "structured_artifact": structured_name,
            }
            if final_attempt_kind is not None:
                attempt_row["kind"] = final_attempt_kind
            if final_repair_actions is not None:
                attempt_row["repair_actions"] = final_repair_actions
            attempts.append(attempt_row)
            # final.attempt is pinned to 1: an attempt_index other than 1 makes the
            # final attempt unmatchable, which the malformed-metadata test relies on.
            final_attempt["attempt"] = 1
        manifest: dict[str, object] = {
            "status": "complete",
            "artifacts": artifacts,
            "attempts": attempts,
            "final": {
                "status": status,
                "artifact_type": artifact_type,
                "run_artifact": artifact_name,
                "findings": findings,
                **final_attempt,
            },
        }
        if provider is not None and model is not None:
            manifest["provider"] = {"provider": provider, "model": model}
        if prompt_sha256 is not None:
            manifest["identity"] = {"prompt_sha256": prompt_sha256}
        if generation_budget is not None:
            manifest["generation_budget"] = generation_budget
        if started_at is not None:
            manifest["started_at"] = started_at
        if completed_at is not None:
            manifest["completed_at"] = completed_at
        (run / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
