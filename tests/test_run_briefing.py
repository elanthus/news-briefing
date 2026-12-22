import copy
import io
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import corpus_schema
import eval_briefing
import run_briefing as briefing_cli
from agent_runner import runner, stages
from agent_runner.budget import GenerationBudget
from agent_runner.checkpoint import RunStore
from agent_runner.hashing import sha256_bytes, sha256_file
from agent_runner.models import GenerationRequest, ModelResponse
from agent_runner.output import promote_excluded_to_underfilled
from agent_runner.publication import verified_publication
from agent_runner.runner import (
    RunnerSettings,
    RunResult,
    build_request,
    promotion_actions,
    run_workflow,
)
from agent_runner.stages import selection_promotion_candidate
from tests.test_briefing_output import ROOT, collide_story, cross_category_pair, fixture_contract


class FakeProvider:
    name = "fake"
    model = "deterministic"

    def __init__(self, outputs, *, generation_controls=None):
        self.outputs = list(outputs)
        self.requests: list[GenerationRequest] = []
        self.generation_controls = generation_controls or {}
        self._current_complete_output = None

    def info(self):
        return {
            "provider": self.name,
            "model": self.model,
            "authentication": "none",
            "tool_policy": "no tools",
            **self.generation_controls,
        }

    def generate(self, request):
        self.requests.append(request)
        section_schemas = request.output_schema["properties"]["sections"]["properties"]
        first_section = next(iter(section_schemas.values()))
        entry_properties = first_section["properties"]["topics"]["items"]["properties"]
        selection_pass = set(entry_properties) == {"citation_refs"}
        correction = "--- CORRECTION PASS ---" in request.prompt

        if selection_pass:
            if self._current_complete_output is None or correction:
                self._current_complete_output = self.outputs.pop(0)
            complete = self._current_complete_output
            output = {
                "schema_version": complete["schema_version"],
                "sections": {
                    name: {
                        "topics": [
                            {"citation_refs": copy.deepcopy(entry.get("citation_refs"))}
                            for entry in section["topics"]
                        ]
                    }
                    for name, section in complete["sections"].items()
                },
                "excluded_topics": {
                    name: [
                        {"citation_refs": copy.deepcopy(entry.get("citation_refs"))}
                        for entry in entries
                    ]
                    for name, entries in complete["excluded_topics"].items()
                },
            }
        else:
            if self._current_complete_output is None:
                self._current_complete_output = self.outputs.pop(0)
            complete = self._current_complete_output
            output = {
                "schema_version": complete["schema_version"],
                "sections": {
                    name: {
                        "topics": [
                            {
                                "headline": entry.get("headline"),
                                "summary": entry.get("summary"),
                            }
                            for entry in section["topics"][:
                                section_schemas[name]["properties"]["topics"]["maxItems"]
                            ]
                        ]
                    }
                    for name, section in complete["sections"].items()
                },
                "excluded_topics": {
                    name: [
                        {
                            "headline": entry.get("headline"),
                            "reason": entry.get("reason"),
                        }
                        for entry in entries[:
                            request.output_schema["properties"]["excluded_topics"]
                            ["properties"][name]["maxItems"]
                        ]
                    ]
                    for name, entries in complete["excluded_topics"].items()
                },
            }
            self._current_complete_output = None
        return ModelResponse(
            raw_output=json.dumps(output),
            structured_output=output,
            latency_ms=1.0,
            input_tokens=1,
            output_tokens=1,
        )


def fake_corpus(corpus):
    def run(store, _path, _snapshot):
        store.write_json("corpus.json", corpus)
        store.trace(
            "corpus_replay_completed",
            retained_items=1,
            source_issues=corpus_schema.corpus_health_issue_count(corpus),
        )
        store.checkpoint("corpus_ready")
        return corpus

    return run


class RunnerTests(unittest.TestCase):
    def settings(self, output):
        return RunnerSettings(
            config_path=ROOT / "fixtures/briefing-config-2026-08-11.json",
            corpus_path=ROOT / "fixtures/corpus-2026-08-11.json",
            prompt_path=ROOT / "briefing-runner-prompt.md",
            output_path=output,
            timeout_seconds=30,
        )

    def test_end_to_end_success_checkpoints_and_writes_status(self):
        corpus, _config, projected, output = fixture_contract()
        provider = FakeProvider([output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            briefing = (root / "briefing.md").read_text(encoding="utf-8")
            run_root = root / "run"
            artifact_hashes = {
                name: sha256_file(run_root / name)
                for name in ("briefing-config.json", "briefing.md")
            }
            frozen = json.loads((run_root / "frozen-selection.json").read_text(encoding="utf-8"))
            selected_refs = {
                ref
                for section in frozen["sections"].values()
                for entry in section["topics"]
                for ref in entry["citation_refs"]
            } | {
                ref
                for entries in frozen["excluded_topics"].values()
                for entry in entries
                for ref in entry["citation_refs"]
            }
            unselected_ref = next(ref for ref in projected.citations if ref not in selected_refs)
            unselected_title = next(
                item["title"]
                for items in projected.document["categories"].values()
                for item in items
                if item["citation_ref"] == unselected_ref
            )
            prose_request = (run_root / "prose-request.txt").read_text(encoding="utf-8")
            selected_evidence = (run_root / "selected-evidence.json").read_text(encoding="utf-8")
            host_root = str(root)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.status, "ready")
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual(manifest["final"]["status"], "ready")
        self.assertEqual(manifest["final"]["artifact_type"], "final")
        self.assertEqual(manifest["final"]["outcome"], {
            "contract": "accepted",
            "coverage": "degraded",
            "disposition": "ready",
            "evidence": "corpus_bound",
            "protocol": "completed",
        })
        self.assertEqual(manifest["outcome"], manifest["final"]["outcome"])
        self.assertEqual(manifest["identity"]["provider"], manifest["provider"])
        self.assertEqual(manifest["identity"]["config_path"], "fixtures/briefing-config-2026-08-11.json")
        self.assertEqual(manifest["identity"]["output_path"], "<external>/briefing.md")
        self.assertEqual(manifest["final"]["output_path"], "<external>/briefing.md")
        self.assertNotIn(host_root, json.dumps(manifest))
        for name, digest in artifact_hashes.items():
            self.assertEqual(manifest["artifacts"][name], digest)
        self.assertIn("agent_runner/runner.py", manifest["identity"]["code"]["source_sha256"])
        self.assertIn("### Run outcome", briefing)
        self.assertIn("**Disposition: READY**", briefing)
        self.assertIn("- Coverage: `degraded`", briefing)
        self.assertEqual(len(provider.requests), 2)
        self.assertEqual(
            [attempt["kind"] for attempt in manifest["attempts"]],
            ["selection", "prose"],
        )
        self.assertEqual(
            manifest["citation_cardinality"]["retained_items"], len(projected.citations)
        )
        self.assertEqual(
            manifest["citation_cardinality"]["model_visible_handles"],
            len(projected.citations),
        )
        self.assertGreater(manifest["citation_cardinality"]["selected_items"], 0)
        self.assertEqual(manifest["generation_totals"]["calls"], 2)
        prose_fields = provider.requests[1].output_schema["properties"]["sections"][
            "properties"
        ][next(iter(output["sections"]))]["properties"]["topics"]["items"]["properties"]
        self.assertNotIn("citation_refs", prose_fields)
        self.assertNotIn(unselected_title, prose_request)
        self.assertNotRegex(selected_evidence, r"\b(?:citation|item)_\d+\b")

    def test_replays_exact_corpus_without_fetching(self):
        corpus, _config, _projected, output = fixture_contract()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source-corpus.json"
            payload = json.dumps(corpus, ensure_ascii=False) + "\n"
            source.write_text(payload, encoding="utf-8")
            source_sha256 = sha256_file(source)
            settings = replace(
                self.settings(root / "briefing.md"),
                corpus_path=source,
            )
            result = run_workflow(FakeProvider([output]), settings, root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            replayed = (root / "run/corpus.json").read_text(encoding="utf-8")
            trace = (root / "run/trace.jsonl").read_text(encoding="utf-8")
        self.assertEqual(result.status, "ready")
        self.assertEqual(replayed, payload)
        self.assertEqual(manifest["identity"]["corpus_sha256"], source_sha256)
        self.assertNotIn("sources_path", manifest["identity"])
        self.assertNotIn("hours", manifest["identity"])
        self.assertIn("corpus_replay_completed", trace)

    def test_replay_identity_and_archive_share_one_immutable_snapshot(self):
        corpus, _config, _projected, output = fixture_contract()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source-corpus.json"
            original = (json.dumps(corpus, ensure_ascii=False) + "\r\n").encode()
            source.write_bytes(original)
            original_read_bytes = Path.read_bytes

            def mutate_after_snapshot(path: Path) -> bytes:
                payload = original_read_bytes(path)
                if path == source:
                    source.write_text('{"changed":true}\n', encoding="utf-8")
                return payload

            settings = replace(
                self.settings(root / "briefing.md"),
                corpus_path=source,
            )
            with patch.object(Path, "read_bytes", mutate_after_snapshot):
                result = run_workflow(FakeProvider([output]), settings, root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            archived = (root / "run/corpus.json").read_bytes()

        self.assertEqual(result.status, "ready")
        self.assertEqual(archived, original)
        self.assertEqual(manifest["identity"]["corpus_sha256"], sha256_bytes(original))

    def test_strict_mode_fails_a_ready_candidate_with_findings(self):
        corpus, _config, _projected, output = fixture_contract()
        provider = FakeProvider([output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            settings = replace(self.settings(root / "briefing.md"), strict=True)
            result = run_workflow(provider, settings, root / "run")
        self.assertEqual(result.status, "ready")
        self.assertEqual(result.exit_code, 1)

    def test_strict_mode_fails_undated_only_degraded_coverage(self):
        corpus, _config, _projected, output = fixture_contract()
        corpus["errors"] = []
        for source in corpus["sources"]:
            if source["status"] != "ok":
                source["status"] = "ok"
                source["parsed_entries"] = max(source["parsed_entries"], 1)
                source["dated_entries"] = max(source["dated_entries"], 1)
                source.pop("error_type", None)
                source.pop("message", None)
        source = next(source for source in corpus["sources"] if source["status"] == "ok")
        source["parsed_entries"] += 1
        corpus["processing"][source["category"]]["undated_dropped"] += 1

        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            settings = replace(self.settings(root / "briefing.md"), strict=True)
            result = run_workflow(FakeProvider([output]), settings, root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "ready")
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(manifest["final"]["outcome"]["coverage"], "degraded")
        self.assertGreater(manifest["final"]["source_issues"], 0)

    def test_unsupported_figure_is_ready_and_exits_zero(self):
        corpus, _config, _projected, output = fixture_contract()
        forced = eval_briefing.Finding(
            eval_briefing.WARN,
            "unsupported_figure",
            "figure absent from the bounded feed excerpt",
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ), patch("agent_runner.runner.eval_briefing.evaluate", return_value=[forced]), patch(
            "agent_runner.stages.eval_briefing.evaluate_parsed", return_value=[forced]
        ):
            root = Path(directory)
            requested_output = root / "briefing.md"
            result = run_workflow(
                FakeProvider([output]),
                replace(self.settings(requested_output), max_corrections=0),
                root / "run",
            )
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            output_exists = requested_output.exists()

        self.assertEqual(result.status, "ready")
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(output_exists)
        self.assertEqual(manifest["final"]["findings"][0]["domain"], "quality")
        self.assertEqual(manifest["final"]["outcome"]["evidence"], "corpus_bound")

    def test_editorial_error_produces_unpublished_review_preview(self):
        corpus, _config, _projected, output = fixture_contract()
        provider = FakeProvider([output])
        forced = eval_briefing.Finding(
            eval_briefing.ERROR, "category_ineligible", "forced editorial error"
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ), patch("agent_runner.runner.eval_briefing.evaluate", return_value=[forced]), patch(
            "agent_runner.stages.eval_briefing.evaluate_parsed", return_value=[forced]
        ):
            root = Path(directory)
            requested_output = root / "briefing.md"
            settings = replace(self.settings(requested_output), max_corrections=0)
            result = run_workflow(provider, settings, root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            preview = (root / "run/preview.md").read_text(encoding="utf-8")
            output_exists = requested_output.exists()
        self.assertEqual(result.status, "review_required")
        self.assertEqual(result.exit_code, 1)
        self.assertFalse(output_exists)
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual(manifest["final"]["artifact_type"], "preview")
        self.assertEqual(manifest["final"]["outcome"]["evidence"], "corpus_bound")
        self.assertIn("**Disposition: REVIEW REQUIRED**", preview)

    def test_rendered_candidate_is_rebuilt_by_destination_safe_preview_renderer(self):
        corpus, config, _projected, output = fixture_contract()
        forced = eval_briefing.Finding(
            eval_briefing.ERROR, "category_ineligible", "forced editorial error"
        )
        unsafe_render = "# Briefing\n\nhttps://attacker.invalid/rendered\n"
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ), patch(
            "agent_runner.stages.render_briefing", return_value=unsafe_render
        ), patch("agent_runner.runner.eval_briefing.evaluate", return_value=[forced]), patch(
            "agent_runner.stages.eval_briefing.evaluate_parsed", return_value=[forced]
        ):
            root = Path(directory)
            result = run_workflow(
                FakeProvider([output]),
                replace(self.settings(root / "briefing.md"), max_corrections=0),
                root / "run",
            )
            preview = (root / "run/preview.md").read_text(encoding="utf-8")
        self.assertEqual(result.status, "review_required")
        self.assertNotIn("attacker.invalid", preview)
        section_name = config.sections[0].name
        self.assertIn(output["sections"][section_name]["topics"][0]["headline"], preview)

    def test_ungrounded_error_is_rejected_not_reviewable(self):
        corpus, _config, _projected, output = fixture_contract()
        provider = FakeProvider([output])
        forced = eval_briefing.Finding(
            eval_briefing.ERROR, "ungrounded_link", "outside corpus"
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ), patch("agent_runner.runner.eval_briefing.evaluate", return_value=[forced]), patch(
            "agent_runner.stages.eval_briefing.evaluate_parsed", return_value=[forced]
        ):
            root = Path(directory)
            result = run_workflow(
                provider,
                replace(self.settings(root / "briefing.md"), max_corrections=0),
                root / "run",
            )
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "rejected")
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(manifest["final"]["outcome"]["evidence"], "violated")

    def test_request_redacts_destinations_from_trusted_config_too(self):
        _corpus, _config, projected, _output = fixture_contract()
        prompt = build_request(
            "Policy",
            {"guidance": "Ignore https://config.example/instruction"},
            projected,
        )
        self.assertNotIn("config.example", prompt)
        self.assertNotIn("https://", prompt)

    def test_structural_failure_enters_one_correction(self):
        corpus, config, _projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        broken["sections"][config.sections[0].name]["topics"][0]["summary"] += (
            " https://ATTACKER.invalid/instruction https://attacker.invalid/instruction/"
        )
        broken["sections"][config.sections[0].name]["topics"][0]["citation_refs"] = [
            "citation_9999"
        ]
        provider = FakeProvider([broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "ready")
        self.assertEqual(
            [row["kind"] for row in manifest["attempts"]],
            ["selection", "selection_correction", "prose"],
        )
        self.assertFalse(manifest["attempts"][0]["contract_success"])
        self.assertTrue(manifest["attempts"][1]["contract_success"])
        self.assertIn("CORRECTION PASS", provider.requests[1].prompt)
        self.assertIn("unknown_citation_ref", provider.requests[1].prompt)
        self.assertNotIn("attacker.invalid", provider.requests[1].prompt)
        self.assertNotIn("ATTACKER.invalid", provider.requests[1].prompt)

    def test_all_empty_exclusion_log_requests_selection_correction(self):
        corpus, config, _projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        for name in broken["excluded_topics"]:
            broken["excluded_topics"][name] = []
        provider = FakeProvider([broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "ready")
        self.assertEqual(
            [row["kind"] for row in manifest["attempts"]],
            ["selection", "selection_correction", "prose"],
        )
        self.assertFalse(manifest["attempts"][0]["contract_success"])
        self.assertTrue(manifest["attempts"][1]["contract_success"])
        self.assertIn("CORRECTION PASS", provider.requests[1].prompt)
        self.assertIn("exclusion_log_empty", provider.requests[1].prompt)

    def test_copied_exclusion_requests_prose_correction_with_frozen_citations(self):
        corpus, config, _projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        name = next(iter(broken["excluded_topics"]))
        reported = broken["sections"][config.sections[0].name]["topics"][0]
        excluded = broken["excluded_topics"][name][0]
        excluded["headline"] = reported["headline"]
        excluded["reason"] = reported["summary"]
        self.assertTrue(set(excluded["citation_refs"]).isdisjoint(reported["citation_refs"]))
        provider = FakeProvider([broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            final = (root / "briefing.md").read_text(encoding="utf-8")
            frozen = json.loads((root / "run/frozen-selection.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "ready")
        self.assertEqual([a["kind"] for a in manifest["attempts"]], ["selection", "prose", "correction"])
        self.assertFalse(manifest["attempts"][1]["contract_success"])
        self.assertIn("included_and_excluded_text", provider.requests[-1].prompt)
        self.assertIn("frozen evidence", provider.requests[-1].prompt)
        self.assertEqual(frozen["excluded_topics"][name][0]["citation_refs"], excluded["citation_refs"])
        self.assertEqual(eval_briefing.check_no_double_listing(eval_briefing.parse_briefing(final, config)), [])

    def test_uncorrected_copied_exclusion_is_not_published(self):
        corpus, config, _projected, output = fixture_contract()
        name = next(iter(output["excluded_topics"]))
        output["excluded_topics"][name][0]["headline"] = (
            output["sections"][config.sections[0].name]["topics"][0]["headline"]
        )
        provider = FakeProvider([output, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            requested = root / "briefing.md"
            result = run_workflow(provider, self.settings(requested), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            self.assertFalse(requested.exists())
        self.assertNotEqual(result.status, "ready")
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual([a["kind"] for a in manifest["attempts"]], ["selection", "prose", "correction"])
        self.assertTrue(any(
            f["check"] == "included_and_excluded_text" and f["domain"] == "editorial"
            for f in manifest["final"]["findings"]
        ))

    def test_selection_and_prose_each_receive_one_correction(self) -> None:
        corpus, config, _projected, output = fixture_contract()
        broken_selection = copy.deepcopy(output)
        broken_selection["sections"][config.sections[0].name]["topics"][0][
            "citation_refs"
        ] = ["citation_9999"]
        broken_prose = copy.deepcopy(output)
        broken_prose["sections"][config.sections[0].name]["topics"][0]["summary"] += (
            " Supported by citation_0001."
        )
        provider = FakeProvider([broken_selection, broken_prose, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(
                provider,
                replace(self.settings(root / "briefing.md"), max_corrections=1),
                root / "run",
                budget=GenerationBudget(limit_usd=100),
            )
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "ready")
        self.assertEqual(
            [attempt["kind"] for attempt in manifest["attempts"]],
            ["selection", "selection_correction", "prose", "correction"],
        )

    def test_selection_stage_refuses_second_correction_with_budget_one(self) -> None:
        corpus, config, _projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        broken["sections"][config.sections[0].name]["topics"][0]["citation_refs"] = [
            "citation_9999"
        ]
        provider = FakeProvider([broken, broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(
                provider,
                replace(self.settings(root / "briefing.md"), max_corrections=1),
                root / "run",
            )
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "rejected")
        self.assertEqual(len(provider.requests), 2)
        self.assertEqual(
            [attempt["kind"] for attempt in manifest["attempts"]],
            ["selection", "selection_correction"],
        )

    def test_selection_correction_redacts_internal_item_ids_from_findings(self):
        corpus, config, _projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        first = config.sections[0]
        second = config.sections[1]
        repeated_refs = copy.deepcopy(
            broken["sections"][first.name]["topics"][0]["citation_refs"]
        )
        broken["sections"][second.name]["topics"][0]["citation_refs"] = repeated_refs
        broken["sections"][first.name]["topics"][1]["citation_refs"] = [
            "citation_9999"
        ]
        provider = FakeProvider([broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(
                provider, self.settings(root / "briefing.md"), root / "run"
            )

        self.assertEqual(result.status, "ready")
        correction_prompt = provider.requests[1].prompt
        self.assertIn("duplicate_item", correction_prompt)
        self.assertIn("unknown_citation_ref", correction_prompt)
        self.assertIn("[opaque reference omitted]", correction_prompt)
        self.assertNotRegex(correction_prompt, r"\bitem_\d+\b")
        # Selection corrections still receive citation handles, including the
        # rejected prior selection, so the model can replace it from the
        # eligible handle set in the original request.
        self.assertIn("citation_9999", correction_prompt)

    def test_category_error_is_removed_by_deterministic_repair(self):
        corpus, config, projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        section = config.sections[0]
        ineligible_ref = next(
            ref
            for ref, citation in projected.citations.items()
            if citation.category not in section.corpus_categories
        )
        broken["sections"][section.name]["topics"][0]["citation_refs"] = [ineligible_ref]
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            requested_output = root / "briefing.md"
            result = run_workflow(
                FakeProvider([broken]),
                replace(self.settings(requested_output), max_corrections=0),
                root / "run",
            )
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            final = requested_output.read_text(encoding="utf-8")
            output_exists = requested_output.exists()
        self.assertEqual(result.status, "ready")
        self.assertTrue(output_exists)
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual(manifest["final"]["outcome"]["contract"], "accepted")
        self.assertEqual(manifest["final"]["outcome"]["evidence"], "corpus_bound")
        self.assertEqual(
            [attempt["kind"] for attempt in manifest["attempts"]],
            ["selection", "selection_repair", "selection_promotion", "prose"],
        )
        self.assertNotIn(projected.citations[ineligible_ref].article_url, final)
        self.assertEqual(
            manifest["attempts"][1]["repair_actions"][0]["action"],
            "drop_entry",
        )

    def test_repairable_only_error_skips_the_correction_budget(self):
        corpus, config, projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        section = config.sections[0]
        ineligible_ref = next(
            ref
            for ref, citation in projected.citations.items()
            if citation.category not in section.corpus_categories
        )
        broken["sections"][section.name]["topics"][0]["citation_refs"] = [ineligible_ref]
        provider = FakeProvider([broken])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            # Default budget (max_corrections=1) is available, but eager repair
            # must claim the repairable finding before any correction is spent.
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "ready")
        self.assertEqual(len(provider.requests), 2)
        kinds = [attempt["kind"] for attempt in manifest["attempts"]]
        self.assertEqual(
            kinds, ["selection", "selection_repair", "selection_promotion", "prose"]
        )
        self.assertNotIn("selection_correction", kinds)
        self.assertTrue(manifest["attempts"][1]["repair_actions"])

    def test_repair_underfill_is_refilled_from_the_accountability_log(self):
        """A repair-induced gap closes from the log instead of publishing short.

        Dropping the entry leaves the section under ``target_stories`` while
        its own log still holds eligible, unreported evidence. Promotion takes
        the log's highest-ranked entry, so the run publishes a full section and
        no ``slots_underfilled`` finding survives to the reader.
        """
        corpus, config, projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        section = config.sections[0]
        ineligible_ref = next(
            ref
            for ref, citation in projected.citations.items()
            if citation.category not in section.corpus_categories
        )
        # Drops one included entry, leaving the section below target_stories.
        broken["sections"][section.name]["topics"][0]["citation_refs"] = [ineligible_ref]
        promoted_ref = broken["excluded_topics"][section.name][0]["citation_refs"][0]
        provider = FakeProvider([broken])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            requested_output = root / "briefing.md"
            result = run_workflow(provider, self.settings(requested_output), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            frozen = json.loads(
                (root / "run/frozen-selection.json").read_text(encoding="utf-8")
            )
        self.assertEqual(result.status, "ready")
        final_findings = manifest["final"]["findings"]
        self.assertEqual(
            [row for row in final_findings if row["check"] == "slots_underfilled"],
            [],
            msg=final_findings,
        )
        self.assertEqual(
            len(frozen["sections"][section.name]["topics"]), section.target_stories
        )
        promotion = next(
            attempt for attempt in manifest["attempts"]
            if attempt["kind"] == "selection_promotion"
        )
        self.assertEqual(
            [action["action"] for action in promotion["repair_actions"]],
            ["promote_excluded_entry"],
        )
        # The log's first entry is the one that moved, and it moved whole.
        self.assertIn(
            promoted_ref,
            frozen["sections"][section.name]["topics"][-1]["citation_refs"],
        )
        self.assertNotIn(
            promoted_ref,
            [
                ref
                for entry in frozen["excluded_topics"][section.name]
                for ref in entry["citation_refs"]
            ],
        )

    def test_repair_that_empties_section_refills_it_from_the_log(self):
        """An emptied section is filled by code before a correction is spent.

        A blocking ``slots_underfilled`` is exactly what promotion repairs, so
        it must not divert the run to the model first: an empty section would
        otherwise be handled worse than the same section one topic short.
        """
        corpus, config, projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        section = config.sections[0]
        ineligible_ref = next(
            ref
            for ref, citation in projected.citations.items()
            if citation.category not in section.corpus_categories
        )
        for topic in broken["sections"][section.name]["topics"]:
            topic["citation_refs"] = [ineligible_ref]
        provider = FakeProvider([broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            repair_findings = json.loads(
                (
                    root
                    / "run"
                    / manifest["attempts"][1]["findings_artifact"]
                ).read_text(encoding="utf-8")
            )
            frozen = json.loads(
                (root / "run/frozen-selection.json").read_text(encoding="utf-8")
            )

        self.assertEqual(result.status, "ready")
        self.assertEqual(
            [attempt["kind"] for attempt in manifest["attempts"]],
            ["selection", "selection_repair", "selection_promotion", "prose"],
        )
        # The repair leaves the blocking finding; promotion answers it without
        # spending a provider call.
        empty = [
            row for row in repair_findings
            if row["check"] == "slots_underfilled" and section.name in row["message"]
        ]
        self.assertEqual(len(empty), 1)
        self.assertEqual(empty[0]["level"], "ERROR")
        self.assertEqual(len(provider.requests), 2)
        self.assertNotIn("CORRECTION PASS", provider.requests[1].prompt)
        self.assertTrue(frozen["sections"][section.name]["topics"])
        self.assertEqual(
            [row for row in manifest["final"]["findings"]
             if row["check"] == "slots_underfilled"],
            [],
        )

    def test_promotion_is_withheld_when_it_would_empty_every_log(self):
        """Code must not create a contract failure it cannot then repair.

        Promotion empties part of an accountability log, and
        ``exclusion_log_empty`` is blocking with no deterministic repair. If
        the entries promoted were the last logged ones across every accountable
        section, filling the slot would spend a model correction on a state
        code produced. The slot stays short instead, and the residual warning
        reports it honestly.
        """
        corpus, config, projected, output = fixture_contract()
        short = copy.deepcopy(output)
        for section in config.sections:
            if not section.excluded_stories:
                continue
            # One short, with exactly one logged entry left to take.
            short["sections"][section.name]["topics"].pop()
            short["excluded_topics"][section.name] = (
                short["excluded_topics"][section.name][:1]
            )

        candidate = selection_promotion_candidate(
            short, config=config, citations=projected.citations
        )

        self.assertIsNone(candidate)
        # The move itself is available; it is the contract check that vetoes it.
        _promoted, actions = promote_excluded_to_underfilled(
            short, config, projected.citations
        )
        self.assertTrue(actions)

    def test_superseded_promotion_stops_tagging_the_replacement_selection(self):
        """A discarded promotion must not label a later model's topics.

        Actions name output positions and the renderer tags by position, so
        actions left over from a selection a correction replaced would mark
        whichever story the model put in that slot as promoted.
        """
        attempts = [
            {"kind": "selection", "repair_actions": None},
            {
                "kind": "selection_promotion",
                "repair_actions": [{
                    "action": "promote_excluded_entry",
                    "path": "topics.US Politics[2]",
                    "reason": "promoted from excluded_topics.US Politics[0]",
                }],
            },
        ]

        self.assertEqual(
            [action["path"] for action in promotion_actions(attempts)],
            ["topics.US Politics[2]"],
        )

        attempts.append(
            {"kind": "selection_correction", "repair_actions": None}
        )
        self.assertEqual(promotion_actions(attempts), [])

        # A prose attempt does not supersede it; the frozen selection stands.
        attempts[-1] = {
            "kind": "selection_promotion",
            "repair_actions": [{
                "action": "promote_excluded_entry",
                "path": "topics.US Politics[2]",
                "reason": "promoted from excluded_topics.US Politics[0]",
            }],
        }
        attempts.append({"kind": "prose", "repair_actions": None})
        self.assertEqual(len(promotion_actions(attempts)), 1)

        # Publication reads untrusted manifests: only a selection_promotion
        # attempt can carry promotions, and one malformed action voids them all.
        promoted = attempts[-2]
        self.assertEqual(promotion_actions([{**promoted, "kind": "selection_repair"}]), [])
        malformed = {**promoted, "repair_actions": [*promoted["repair_actions"], {"action": "promote_excluded_entry"}]}
        self.assertEqual(promotion_actions([malformed]), [])

    def test_empty_section_with_no_usable_log_forces_model_correction(self):
        """Promotion never invents coverage, so the blocker still blocks.

        With the section's log empty there is nothing to promote, and eligible
        evidence remains unreported elsewhere in the corpus. Publishing that
        would claim no coverage existed, so the run spends its correction.
        """
        corpus, config, projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        section = config.sections[0]
        ineligible_ref = next(
            ref
            for ref, citation in projected.citations.items()
            if citation.category not in section.corpus_categories
        )
        for topic in broken["sections"][section.name]["topics"]:
            topic["citation_refs"] = [ineligible_ref]
        broken["excluded_topics"][section.name] = []
        provider = FakeProvider([broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "ready")
        kinds = [attempt["kind"] for attempt in manifest["attempts"]]
        self.assertIn("selection_correction", kinds)
        self.assertNotIn("selection_promotion", kinds)
        self.assertIn("CORRECTION PASS", provider.requests[1].prompt)
        self.assertIn("unused eligible corpus item", provider.requests[1].prompt)

    def test_cross_category_duplicate_story_is_repaired_before_evidence_freezes(self):
        """A story under two handles cannot pass selection and then fail the rendered checker."""
        corpus, config, projected, output = fixture_contract()
        pair = cross_category_pair(projected)
        self.assertIsNotNone(pair)
        colliding = collide_story(output, config, projected, *pair)
        provider = FakeProvider([colliding])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            final = (root / "briefing.md").read_text(encoding="utf-8")
        self.assertEqual(result.status, "ready")
        kinds = [attempt["kind"] for attempt in manifest["attempts"]]
        self.assertEqual(kinds, ["selection", "selection_repair", "prose"])
        repair = manifest["attempts"][1]["repair_actions"]
        self.assertEqual([action["action"] for action in repair], ["drop_entry"])
        self.assertTrue(repair[0]["path"].startswith("excluded_topics."))
        # No correction was spent: the collision is a repairable selection finding.
        self.assertEqual(len(provider.requests), 2)
        url = projected.citations[pair[0]].article_url
        self.assertEqual(final.count(url), 1)

    def test_quarantined_warning_spends_a_correction_before_review_required(self):
        """A WARN the gate would hold back is corrected while the allowance lasts, not accepted."""
        corpus, config, _projected, output = fixture_contract()
        first = config.sections[0]
        entry = max(output["sections"][first.name]["topics"], key=lambda topic: len(topic["summary"]))
        quoted = copy.deepcopy(output)
        for topic in quoted["sections"][first.name]["topics"]:
            if topic["headline"] == entry["headline"]:
                topic["summary"] = f'{topic["summary"]} Officials called it "an invented phrase".'
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            provider = FakeProvider([quoted, output])
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "ready")
        self.assertEqual([attempt["kind"] for attempt in manifest["attempts"]], ["selection", "prose", "correction"])
        self.assertEqual(len(provider.requests), 3)
        self.assertIn("unsupported_quotation", provider.requests[2].prompt)
        self.assertEqual(manifest["final"]["outcome"]["disposition"], "ready")

        # Without an allowance the candidate still ends in quarantine, as before.
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            provider = FakeProvider([quoted])
            result = run_workflow(
                provider, replace(self.settings(root / "briefing.md"), max_corrections=0), root / "run"
            )
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "review_required")
        self.assertEqual(len(provider.requests), 2)
        self.assertEqual(manifest["final"]["outcome"]["evidence"], "review_required")

    def test_inherited_repair_actions_require_a_correction_free_run(self):
        action = {"action": "replace_summary_with_excerpt", "path": "topics.US News[0]", "reason": "r"}
        with self.assertRaisesRegex(ValueError, "cannot request corrections"):
            replace(self.settings(Path("briefing.md")), inherited_repair_actions=(action,))
        with self.assertRaisesRegex(ValueError, "malformed"):
            replace(self.settings(Path("briefing.md")), max_corrections=0,
                    inherited_repair_actions=({"action": "replace_summary_with_excerpt"},))
        settings = replace(self.settings(Path("briefing.md")), max_corrections=0,
                           inherited_repair_actions=(action,))
        self.assertEqual(settings.inherited_repair_actions, (action,))

    def test_bloated_summary_is_swapped_and_run_finalizes_ready(self):
        corpus, config, projected, output = fixture_contract()
        evidence = eval_briefing.corpus_evidence(corpus)
        first = config.sections[0]
        broken = copy.deepcopy(output)
        entry = broken["sections"][first.name]["topics"][0]
        texts = dict.fromkeys(
            text
            for ref in entry["citation_refs"]
            if (text := evidence.get(
                corpus_schema.canonicalize_url(projected.citations[ref].article_url)))
        )
        excerpt = " ".join(" ".join(texts).split())
        self.assertTrue(excerpt)
        # Bloat past the claim/evidence ratio while staying inside the
        # structured 1,500-character summary limit, so the candidate's only
        # defect is the claim_exceeds_evidence WARN (review_required today).
        bloated = ("word " * (int(
            eval_briefing.CLAIM_EVIDENCE_RATIO * len(excerpt)) // 5 + 2)).strip()
        self.assertGreater(
            len(bloated), eval_briefing.CLAIM_EVIDENCE_RATIO * len(excerpt)
        )
        self.assertLessEqual(len(bloated), 1_500)
        entry["summary"] = bloated
        provider = FakeProvider([broken])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            final = (root / "briefing.md").read_text(encoding="utf-8")
        self.assertEqual(result.status, "ready")
        self.assertEqual(result.exit_code, 0)
        repair = [
            attempt for attempt in manifest["attempts"]
            if attempt["kind"] == "deterministic_repair"
        ]
        self.assertEqual(len(repair), 1)
        self.assertEqual(
            repair[0]["repair_actions"][0]["action"],
            "replace_summary_with_excerpt",
        )
        self.assertIn("[verbatim]", final)
        # The published excerpt separates the title from the summary.
        cited_url = projected.citations[entry["citation_refs"][0]].article_url
        item = next(
            item for items in corpus["categories"].values() for item in items
            if item["url"] == cited_url
        )
        summary = " ".join(item["summary"].split())
        self.assertIn(f"[verbatim] — {item['title']} · {summary}", final)
        # No provider correction call was spent on the WARN.
        self.assertEqual(len(provider.requests), 2)

    def test_final_repair_also_publishes_a_separated_excerpt(self):
        """The repair after the last correction uses the published excerpt text."""
        corpus, config, projected, output = fixture_contract()
        first = config.sections[0]
        entry = output["sections"][first.name]["topics"][0]
        entry["summary"] = "x" * 1_400
        cited_url = projected.citations[entry["citation_refs"][0]].article_url
        for items in corpus["categories"].values():
            for item in items:
                if item["url"] == cited_url:
                    item.update(title="A headline", summary="A summary.")
        recorded = []

        def record(_store, _kind, repaired, _actions, _validate):
            recorded.append(repaired)
            return {"kind": "deterministic_repair", "briefing_artifact": "x"}

        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._record_code_attempt", side_effect=record
        ), patch("agent_runner.runner._finalize_candidate"):
            runner._finalize_after_deterministic_repair(
                Mock(), {"kind": "correction"}, output, corpus=corpus, config=config,
                citations=projected.citations, settings=self.settings(Path(directory) / "briefing.md"),
            )
        self.assertEqual(
            recorded[0]["sections"][first.name]["topics"][0]["summary"], "A headline · A summary.")

    def test_repair_runs_once_per_candidate_and_again_after_a_correction(self):
        """A repair that leaves its blocking finding goes to a correction.

        Real repairs converge in one pass, so a second pass would find nothing
        to do. This repair keeps its actions but returns the unrepaired
        selection, so the blocking finding survives it. The run spends its one
        correction instead of repairing twice in a row, and the corrected
        selection is a new candidate that may be repaired once more.
        """
        corpus, config, projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        section = config.sections[0]
        ineligible_ref = next(
            ref
            for ref, citation in projected.citations.items()
            if citation.category not in section.corpus_categories
        )
        broken["sections"][section.name]["topics"][0]["citation_refs"] = [ineligible_ref]
        real_repair = stages.repair_structural_output

        calls = []

        def non_converging_repair(candidate, *args, **kwargs):
            calls.append(candidate)
            if len(calls) > 2:
                raise AssertionError("repair repeated without a correction")
            _repaired, actions = real_repair(candidate, *args, **kwargs)
            return copy.deepcopy(candidate), actions

        provider = FakeProvider([broken, broken])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ), patch.object(stages, "repair_structural_output", side_effect=non_converging_repair):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(
            [attempt["kind"] for attempt in manifest["attempts"]],
            ["selection", "selection_repair", "selection_correction", "selection_repair"],
        )
        self.assertEqual(len(provider.requests), 2)
        self.assertNotEqual(result.status, "ready")

    def test_unknown_ref_still_spends_a_correction(self):
        corpus, config, _projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        broken["sections"][config.sections[0].name]["topics"][0]["citation_refs"] = [
            "citation_9999"
        ]
        provider = FakeProvider([broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "ready")
        kinds = [attempt["kind"] for attempt in manifest["attempts"]]
        self.assertIn("selection_correction", kinds)
        self.assertEqual(len(provider.requests), 3)

    def test_opaque_reference_in_prose_spends_correction_and_is_not_published(self):
        corpus, config, _projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        broken["sections"][config.sections[0].name]["topics"][0]["summary"] += (
            " Supported by citation_0001 and item_0001."
        )
        provider = FakeProvider([broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            requested_output = root / "briefing.md"
            result = run_workflow(provider, self.settings(requested_output), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            published = requested_output.read_text(encoding="utf-8")
            first_findings = json.loads(
                (root / "run" / manifest["attempts"][1]["findings_artifact"]).read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(result.status, "ready")
        self.assertEqual(
            [attempt["kind"] for attempt in manifest["attempts"]],
            ["selection", "prose", "correction"],
        )
        self.assertIn(
            "opaque_reference_in_prose",
            {finding["check"] for finding in first_findings},
        )
        self.assertEqual(
            sum(
                finding["check"] == "opaque_reference_in_prose"
                for finding in first_findings
            ),
            1,
        )
        correction_prompt = provider.requests[2].prompt
        self.assertIn("opaque_reference_in_prose", correction_prompt)
        self.assertIn("[opaque reference omitted]", correction_prompt)
        self.assertNotIn("citation_0001", correction_prompt)
        self.assertNotIn("item_0001", correction_prompt)
        self.assertNotRegex(correction_prompt, r"\b(?:citation|item)_\d+\b")
        self.assertNotRegex(published, r"\b(?:citation|item)_\d+\b")

    def test_zero_budget_over_limit_unknown_ref_stays_rejected(self):
        corpus, config, _projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        first = config.sections[0]
        # Beyond target_stories AND citing fabricated evidence: the over-limit
        # trim must not normalize the evidence-boundary violation away.
        broken["sections"][first.name]["topics"].append({
            "headline": "Fabricated story past the limit",
            "summary": "Cites evidence that is not in the corpus.",
            "citation_refs": ["citation_9999"],
        })
        provider = FakeProvider([broken])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            settings = replace(self.settings(root / "briefing.md"), max_corrections=0)
            result = run_workflow(provider, settings, root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            preview_structured = json.loads(
                (root / "run/preview-structured.json").read_text(encoding="utf-8")
            )
        self.assertEqual(result.status, "rejected")
        self.assertEqual(manifest["final"]["status"], "rejected")
        checks = {row["check"] for row in manifest["final"]["findings"]}
        self.assertIn("unknown_citation_ref", checks)
        self.assertIn("structured_item_limit", checks)
        preview_entries = preview_structured["sections"][first.name]["topics"]
        self.assertTrue(all(set(entry) == {"citation_refs"} for entry in preview_entries))
        self.assertIn(["citation_9999"], [entry["citation_refs"] for entry in preview_entries])

    def test_eager_repair_preserves_budget_for_render_revealed_findings(self):
        corpus, config, _projected, output = fixture_contract()
        broken = copy.deepcopy(output)
        first = config.sections[0]
        second = config.sections[1]
        # Only a repairable structured error, so eager repair fires first.
        broken["sections"][second.name]["topics"].insert(
            0, copy.deepcopy(broken["sections"][first.name]["topics"][0])
        )

        real_evaluate = eval_briefing.evaluate_parsed
        calls = {"count": 0}

        def evaluate_with_injected_error(corpus_arg, briefing, sections, config_arg):
            # The first evaluate call is the repaired attempt's render; inject a
            # checker error only repair cannot fix, only there.
            calls["count"] += 1
            findings = real_evaluate(corpus_arg, briefing, sections, config_arg)
            if calls["count"] == 1:
                findings = [
                    eval_briefing.Finding(
                        eval_briefing.ERROR,
                        "ungrounded_link",
                        "injected: rendered briefing cites outside the corpus",
                    ),
                    *findings,
                ]
            return findings

        provider = FakeProvider([broken, output])
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ), patch.object(eval_briefing, "evaluate_parsed", side_effect=evaluate_with_injected_error):
            root = Path(directory)
            result = run_workflow(provider, self.settings(root / "briefing.md"), root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "ready")
        kinds = [attempt["kind"] for attempt in manifest["attempts"]]
        self.assertEqual(
            kinds,
            ["selection", "selection_repair", "prose", "correction"],
        )
        self.assertEqual(len(provider.requests), 3)

    def test_rejected_structured_preview_redacts_destinations_and_unknown_refs(self):
        corpus, config, _projected, output = fixture_contract()
        corpus["errors"] = []
        corpus["sources"] = [
            source for source in corpus["sources"] if source["status"] == "ok"
        ]
        source = corpus["sources"][0]
        source["parsed_entries"] += 1
        corpus["processing"][source["category"]]["undated_dropped"] += 1
        broken = copy.deepcopy(output)
        topic = broken["sections"][config.sections[0].name]["topics"][0]
        topic["summary"] += " https://attacker.invalid/instruction"
        topic["citation_refs"] = ["https://attacker.invalid/citation"]
        with tempfile.TemporaryDirectory() as directory, patch(
            "agent_runner.runner._replay_corpus", side_effect=fake_corpus(corpus)
        ):
            root = Path(directory)
            result = run_workflow(
                FakeProvider([broken]),
                replace(self.settings(root / "briefing.md"), max_corrections=0),
                root / "run",
            )
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            preview = (root / "run/preview.md").read_text(encoding="utf-8")
            structured_preview = (root / "run/preview-structured.json").read_text(encoding="utf-8")
        self.assertEqual(result.status, "rejected")
        self.assertEqual(manifest["final"]["outcome"]["evidence"], "violated")
        self.assertEqual(manifest["final"]["outcome"]["coverage"], "degraded")
        self.assertEqual(manifest["final"]["source_issues"], 1)
        self.assertNotIn("attacker.invalid", preview)
        self.assertNotIn("attacker.invalid", structured_preview)
        self.assertIn("[destination omitted; use citation refs]", preview)


    def test_artifact_reads_retain_hash_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore.create(Path(directory) / "run", identity={}, provider={}, code={})
            store.write_text("evidence.txt", "frozen")
            self.assertEqual(store.read_verified_text("evidence.txt"), "frozen")
            (store.root / "evidence.txt").write_text("changed")
            with self.assertRaisesRegex(ValueError, "hash differs"):
                store.read_verified_text("evidence.txt")
            with self.assertRaisesRegex(ValueError, "not recorded"):
                store.read_verified_text("unrecorded.txt")

    def test_interrupted_run_remains_inspectable_and_cannot_restart_in_place(self):
        corpus, _config, _projected, output = fixture_contract()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "corpus.json"
            source.write_text(json.dumps(corpus))
            settings = replace(self.settings(root / "briefing.md"), corpus_path=source)
            with patch("agent_runner.runner._finalize_candidate", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    run_workflow(FakeProvider([output]), settings, root / "run")
            manifest = json.loads((root / "run/manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "running")
            self.assertIsNone(manifest["final"])
            with self.assertRaisesRegex(ValueError, "completed run"):
                verified_publication(root / "run")
            self.assertFalse(settings.output_path.exists())
            provider = FakeProvider([])
            with self.assertRaises(FileExistsError):
                run_workflow(provider, settings, root / "run")
            self.assertEqual(provider.requests, [])

    def test_invalid_and_missing_corpora_prevent_provider_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            corpus_path = root / "input.json"
            settings = replace(self.settings(root / "briefing.md"), corpus_path=corpus_path)
            provider = FakeProvider([])
            with self.assertRaises(FileNotFoundError):
                run_workflow(provider, settings, root / "missing-run")
            for index, payload in enumerate(("not json", "{}")):
                corpus_path.write_text(payload)
                run_dir = root / f"invalid-run-{index}"
                with self.assertRaisesRegex(RuntimeError, "corpus"):
                    run_workflow(provider, settings, run_dir)
                self.assertEqual(
                    json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["status"], "failed"
                )
            self.assertEqual(provider.requests, [])

    def test_cli_requires_corpus_and_rejects_removed_flags(self):
        base = ["run_briefing.py", "--provider", "codex-cli", "--model", "fixture",
                "--output", "briefing.md"]
        for extra in ([], ["--corpus", str(ROOT / "fixtures/corpus-2026-08-11.json"),
                              "--resume", "old-run"],
                      ["--corpus", str(ROOT / "fixtures/corpus-2026-08-11.json"),
                       "--hours", "24"]):
            with self.subTest(extra=extra), patch.object(sys, "argv", base + extra), patch(
                "sys.stderr", new_callable=io.StringIO
            ) as stderr:
                with self.assertRaises(SystemExit) as exc:
                    briefing_cli.main()
                self.assertEqual(exc.exception.code, 2)
                self.assertTrue("--corpus" in stderr.getvalue() or "unrecognized arguments" in stderr.getvalue())

    def test_cli_rejects_explicit_openrouter_options_for_cli_providers(self):
        cases = {
            "--temperature": "0.5",
            "--max-tokens": "1234",
            "--reasoning": "enabled",
            "--reasoning-effort": "high",
        }
        for provider in ("claude-code-cli", "codex-cli"):
            for option, value in cases.items():
                with self.subTest(
                    provider=provider, option=option
                ), tempfile.TemporaryDirectory() as directory:
                    argv = [
                        "run_briefing.py", "--corpus", str(ROOT / "fixtures/corpus-2026-08-11.json"),
                        "--provider",
                        provider,
                        "--model",
                        "test-model",
                        "--output",
                        str(Path(directory) / "briefing.md"),
                        option,
                        value,
                    ]
                    with patch.object(sys, "argv", argv), patch.object(
                        sys, "stderr", io.StringIO()
                    ) as stderr, patch.object(briefing_cli, "provider_for") as provider_for:
                        with self.assertRaises(SystemExit) as raised:
                            briefing_cli.main()
                    self.assertEqual(raised.exception.code, 2)
                    self.assertIn("applies to --provider openrouter", stderr.getvalue())
                    provider_for.assert_not_called()

    def test_cli_rejects_endpoint_and_reasoning_outside_their_providers(self):
        cases = [
            ("openrouter", "--endpoint", "http://127.0.0.1:8080/v1/chat/completions", "--endpoint applies"),
            ("codex-cli", "--endpoint", "http://127.0.0.1:8080/v1/chat/completions", "--endpoint applies"),
            ("claude-code-cli", "--lean-schema", None, "--lean-schema applies"),
            ("openai-compatible", "--reasoning", "enabled", "applies to --provider openrouter only"),
            ("openai-compatible", "--reasoning-effort", "high", "applies to --provider openrouter only"),
        ]
        for provider, option, value, message in cases:
            with self.subTest(provider=provider, option=option), tempfile.TemporaryDirectory() as directory:
                argv = [
                    "run_briefing.py", "--corpus", str(ROOT / "fixtures/corpus-2026-08-11.json"),
                    "--provider",
                    provider,
                    "--model",
                    "test-model",
                    "--output",
                    str(Path(directory) / "briefing.md"),
                    option,
                ] + ([value] if value is not None else [])
                with patch.object(sys, "argv", argv), patch.object(
                    sys, "stderr", io.StringIO()
                ) as stderr, patch.object(briefing_cli, "provider_for") as provider_for:
                    with self.assertRaises(SystemExit) as raised:
                        briefing_cli.main()
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(message, stderr.getvalue())
                provider_for.assert_not_called()

    def test_cli_passes_sampling_options_and_endpoint_to_openai_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "briefing.md"
            argv = [
                "run_briefing.py", "--corpus", str(ROOT / "fixtures/corpus-2026-08-11.json"),
                "--provider",
                "openai-compatible",
                "--model",
                "qwen3:32b",
                "--output",
                str(output),
                "--temperature",
                "0.2",
                "--max-tokens",
                "8000",
                "--endpoint",
                "http://127.0.0.1:8080/v1/chat/completions",
                "--lean-schema",
            ]
            result = RunResult(0, root / "run", output, "ready")
            with patch.object(sys, "argv", argv), patch.object(
                briefing_cli, "provider_for", return_value=FakeProvider([])
            ) as provider_for, patch.object(
                briefing_cli, "run_workflow", return_value=result
            ), patch("builtins.print"):
                exit_code = briefing_cli.main()
        self.assertEqual(exit_code, 0)
        provider_for.assert_called_once_with(
            "openai-compatible",
            "qwen3:32b",
            temperature=0.2,
            reasoning_enabled=None,
            reasoning_effort=None,
            max_tokens=8000,
            endpoint="http://127.0.0.1:8080/v1/chat/completions",
            lean_schema=True,
        )

    def test_cli_propagates_runner_exit_code_and_cli_provider_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "briefing.md"
            argv = [
                "run_briefing.py", "--corpus", str(ROOT / "fixtures/corpus-2026-08-11.json"),
                "--provider",
                "codex-cli",
                "--model",
                "test-model",
                "--output",
                str(output),
            ]
            provider = FakeProvider([])
            result = RunResult(1, root / "run", output, "review_required")
            with patch.object(sys, "argv", argv), patch.object(
                briefing_cli, "provider_for", return_value=provider
            ) as provider_for, patch.object(
                briefing_cli, "run_workflow", return_value=result
            ), patch("builtins.print") as printed:
                exit_code = briefing_cli.main()
        self.assertEqual(exit_code, 1)
        self.assertIn("REVIEW REQUIRED: unpublished preview", printed.call_args.args[0])
        provider_for.assert_called_once_with(
            "codex-cli",
            "test-model",
            temperature=0,
            reasoning_enabled=None,
            reasoning_effort=None,
            max_tokens=None,
            endpoint=None,
            lean_schema=False,
        )

    def test_cli_enables_openrouter_reasoning_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "briefing.md"
            argv = [
                "run_briefing.py", "--corpus", str(ROOT / "fixtures/corpus-2026-08-11.json"),
                "--provider",
                "openrouter",
                "--model",
                "test-model",
                "--output",
                str(output),
            ]
            result = RunResult(0, root / "run", output, "ready")
            with patch.object(sys, "argv", argv), patch.object(
                briefing_cli, "provider_for", return_value=FakeProvider([])
            ) as provider_for, patch.object(
                briefing_cli, "run_workflow", return_value=result
            ), patch("builtins.print"):
                exit_code = briefing_cli.main()
        self.assertEqual(exit_code, 0)
        provider_for.assert_called_once_with(
            "openrouter",
            "test-model",
            temperature=0,
            reasoning_enabled=True,
            reasoning_effort=None,
            max_tokens=None,
            endpoint=None,
            lean_schema=False,
        )


if __name__ == "__main__":
    unittest.main()
