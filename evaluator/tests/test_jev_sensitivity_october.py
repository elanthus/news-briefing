"""The October control import, checked on a synthetic study with no private file and no network."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from evaluator.jev_sensitivity import load_fixture
from evaluator.jev_sensitivity_october import (
    _study_paths,
    final_control_labels,
    october_topics,
    write_fixture,
)
from evaluator.jev_sensitivity_v2 import load_labels

RUN = "/private/day/run"
# name -> (section, index, first reviewer's support label, second reviewer's or None if unseen)
CONTROLS = {
    "single": ("US News", 0, "supported", None),
    "agreed": ("US News", 1, "strengthened", "strengthened"),
    "disputed": ("World Events", 0, "supported", "unsupported"),
}


def _version(name: str) -> dict[str, Any]:
    return {"headline": f"Headline {name}", "prose": f"The council approved the {name} budget on Monday.",
            "evidence": [{"title": f"Title {name}", "excerpt": f"Excerpt {name}"}]}


def _labels(reviewer: str, rows: list[tuple[str, list[str]]]) -> dict[str, Any]:
    return {"schema_version": 1, "reviewer": reviewer, "packet": "packet", "items": [
        {"packet_id": packet_id, "rationale": "because", "labels": {
            "support": support, "citations": ["all_relevant"] * len(support),
            "readability": ["readable"] * len(support),
            "meaning_preservation": "preserved" if len(support) == 2 else "not_applicable"}}
        for packet_id, support in rows]}


def _topics(run_dir: str) -> list[dict[str, Any]]:
    """What the run verifier returns: each included topic with production-shaped evidence."""
    if run_dir != RUN:
        raise ValueError("recorded evidence differs from the frozen corpus projection")
    return [{"position": {"bucket": "sections", "section": section, "index": index}, "included": True,
             "headline": f"Headline {name}", "prose": _version(name)["prose"],
             "evidence": [{"title": f"Title {name}", "summary": f"Excerpt {name}", "source": "Outlet",
                           "published": "2026-10-02T10:00:00+00:00"}]}
            for name, (section, index, _, _) in CONTROLS.items()]


class Study:
    """Packets, labels, one adjudicated disagreement, the keys, and a freeze record that pins them."""

    def __init__(self, root: Path, *, run_dir: str = RUN) -> None:
        self.root = root
        packets, adjudication = root / "packets", root / "adjudication"
        packets.mkdir()
        adjudication.mkdir()
        pair = {"versions": [_version("pair-original"), _version("pair-repaired")]}
        first = [{"packet_id": f"r1-{name}", "versions": [_version(name)]} for name in CONTROLS]
        second = [{"packet_id": f"r2-{name}", "versions": [_version(name)]}
                  for name, row in CONTROLS.items() if row[3] is not None]
        files: dict[Path, Any] = {
            packets / "reviewer-primary.json": {"items": [*first, {"packet_id": "r1-pair", **pair}]},
            packets / "reviewer-double.json": {"items": [*second, {"packet_id": "r2-pair", **pair}]},
            packets / "labels-r1.json": _labels("r1", [
                *((f"r1-{name}", [row[2]]) for name, row in CONTROLS.items()),
                ("r1-pair", ["supported", "supported"])]),
            packets / "labels-r2.json": _labels("r2", [
                *((f"r2-{name}", [row[3]]) for name, row in CONTROLS.items() if row[3] is not None),
                ("r2-pair", ["supported", "supported"])]),
            adjudication / "adjudication-packet.json": {"items": ["adj-1"]},
            adjudication / "decisions-adj.json": {"items": [{"adjudication_id": "adj-1", "decisions": [
                {"question": "support", "version": 0, "label": "unsupported"}]}]},
            root / "key.json": {"mapping": [{"adjudication_id": "adj-1", "first_packet_id": "r1-disputed"}]},
            root / "correspondence.json": {"mapping": [
                {"packet_id": f"r1-{name}", "kind": "control", "report_date": "2026-10-02", "sources": [run_dir],
                 "position": {"bucket": "sections", "section": section, "index": index}}
                for name, (section, index, _, _) in CONTROLS.items()]},
        }
        for path, value in files.items():
            path.write_text(json.dumps(value), encoding="utf-8")
        self.paths = _study_paths(root / "record.json", packets, adjudication, root / "key.json",
                                  root / "correspondence.json")
        self.write_record({"strengthened": 1, "unsupported": 1})

    def write_record(self, adjudicated: dict[str, int]) -> None:
        def digest(name: str) -> str:
            return hashlib.sha256(self.paths[name].read_bytes()).hexdigest()

        self.paths["record"].write_text(json.dumps({"adjudicated_outcomes": {
            "computed_at": "2026-10-19T22:57:16Z",
            "inputs_sha256": {
                "packets": {"reviewer-primary.json": digest("packet_r1"), "reviewer-double.json": digest("packet_r2")},
                "labels": {"r1": digest("labels_r1"), "r2": digest("labels_r2")},
                "adjudication_packet": digest("adjudication_packet"), "decisions": digest("decisions"),
                "key": digest("key"), "packet_correspondence": digest("correspondence")},
            "outcomes": {"controls": {"support": {"labels": adjudicated}}},
            "single_labeled": {"r1": {"outcomes": {"controls": {"support": {"labels": {"supported": 1}}}}}},
        }}), encoding="utf-8")


class OctoberImportTests(unittest.TestCase):
    def test_final_labels_follow_agreement_then_adjudication_then_the_single_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            self.assertEqual(final_control_labels(study.paths), {
                "r1-single": ("supported", "single_reviewer"), "r1-agreed": ("strengthened", "agreed"),
                "r1-disputed": ("unsupported", "adjudicated")})
            imported = october_topics([("study", study.paths)], _topics)
        self.assertEqual([(t["topic_id"], t["source"]["section"], t["label"]) for t in imported["topics"]], [
            ("O001", "US News", "supported"), ("O002", "US News", "strengthened"),
            ("O003", "World Events", "unsupported")])
        topic = imported["topics"][0]
        self.assertEqual((topic["split"], topic["day"]), ("measured", "2026-10-02"))
        # Evidence keeps the fields the daily review sees, and no local path leaves the key.
        self.assertEqual(topic["evidence"][0]["summary"], "Excerpt single")
        self.assertNotIn(RUN, json.dumps(imported))
        self.assertEqual((imported["labels_frozen_at"], imported["refused_runs"]), ("2026-10-19T22:57:16Z", []))

    def test_inputs_that_differ_from_the_freeze_record_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            study.write_record({"strengthened": 2})
            with self.assertRaisesRegex(ValueError, "differ from the freeze record's counts"):
                final_control_labels(study.paths)
            study.write_record({"strengthened": 1, "unsupported": 1})
            labels = json.loads(study.paths["labels_r1"].read_text(encoding="utf-8"))
            labels["items"][0]["labels"]["support"] = ["reversed"]
            study.paths["labels_r1"].write_text(json.dumps(labels), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "labels-r1.json: digest is not the one in the freeze record"):
                final_control_labels(study.paths)

    def test_a_topic_that_differs_from_what_the_reviewer_labeled_is_refused(self) -> None:
        def altered(run_dir: str) -> list[dict[str, Any]]:
            topics = _topics(run_dir)
            topics[1]["prose"] += " It passed 7 to 2."
            return topics

        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            with self.assertRaisesRegex(ValueError, "r1-agreed: the run's topic differs from what the reviewer"):
                october_topics([("study", study.paths)], altered)
            with self.assertRaisesRegex(ValueError, "two studies labeled the same topic"):
                october_topics([("study", study.paths), ("again", study.paths)], _topics)

    def test_a_run_the_verifier_refuses_loses_its_controls_visibly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory), run_dir="/private/other/run")
            imported = october_topics([("study", study.paths)], _topics)
        self.assertEqual(imported["topics"], [])
        self.assertEqual(imported["refused_runs"], [{
            "study": "study", "day": "2026-10-02",
            "reason": "recorded evidence differs from the frozen corpus projection",
            "controls": {"supported": 1, "unsupported": 1, "strengthened": 1, "reversed": 0}}])


class OctoberFixtureTests(unittest.TestCase):
    EDITS = {
        "unsupported": [{"op": "append", "text": " It passed 7 to 2."}],
        "strengthened": [{"op": "replace", "old": "approved", "new": "unanimously approved"}],
        "reversed": [{"op": "replace", "old": "approved", "new": "rejected"}],
    }

    def _write(self, root: Path, edits: dict[str, Any]) -> dict[str, Any]:
        study_root = root / "study"
        study_root.mkdir(exist_ok=True)
        if not (root / "topics.json").exists():
            imported = october_topics([("study", Study(study_root).paths)], _topics)
            (root / "topics.json").write_text(json.dumps(imported), encoding="utf-8")
        (root / "edits.json").write_text(json.dumps({"schema_version": 1, "edits": edits}), encoding="utf-8")
        return write_fixture(root / "topics.json", root / "edits.json", root / "fixture.json", root / "labels.json")

    def test_fixture_is_accepted_by_the_one_reader_and_its_labels_bind_to_its_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary = self._write(root, {topic: self.EDITS for topic in ("O001", "O002", "O003")})
            fixture = load_fixture(root / "fixture.json")
            digest = hashlib.sha256((root / "fixture.json").read_bytes()).hexdigest()
            labels, frozen_at = load_labels(root / "labels.json", fixture, digest)
            self.assertEqual(sorted(path.name for path in root.iterdir() if path.is_file()),
                             ["edits.json", "fixture.json", "labels.json", "topics.json"])
        self.assertEqual((summary["topics"], summary["items"], summary["fixture_sha256"]), (3, 12, digest))
        self.assertEqual(labels, {"O001-control": "supported", "O002-control": "strengthened",
                                  "O003-control": "unsupported"})
        self.assertEqual(frozen_at, "2026-10-19T22:57:16Z")
        # The human label travels in the labels file, never in the prose the reviewers under test see.
        self.assertFalse({"label", "label_basis"} & {key for topic in fixture["topics"] for key in topic})
        reversed_item = next(item for item in fixture["items"] if item["item_id"] == "O001-reversed")
        self.assertEqual(reversed_item["prose"], "The council rejected the single budget on Monday.")

    def test_one_destination_for_the_fixture_and_the_labels_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write(root, {topic: self.EDITS for topic in ("O001", "O002", "O003")})
            (root / "fixture.json").unlink()
            with self.assertRaisesRegex(ValueError, "different destinations"):
                write_fixture(root / "topics.json", root / "edits.json", root / "out.json", root / "out.json")
            self.assertFalse((root / "out.json").exists())

    def test_incomplete_or_inapplicable_edits_write_no_fixture(self) -> None:
        complete = {topic: self.EDITS for topic in ("O001", "O002", "O003")}
        absent = {**self.EDITS, "reversed": [{"op": "replace", "old": "vetoed", "new": "signed"}]}
        for edits, message in (
            ({"O001": self.EDITS}, "cover exactly the imported topics"),
            ({**complete, "O003": {"unsupported": self.EDITS["unsupported"]}}, "O003: edits must hold exactly"),
            ({**complete, "O002": absent}, "edit target must occur exactly once"),
            ({**complete, "O002": {**self.EDITS, "reversed": []}}, "only controls have no edit"),
        ):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory:
                with self.assertRaisesRegex(ValueError, message):
                    self._write(Path(directory), edits)
                self.assertFalse((Path(directory) / "fixture.json").exists())
                self.assertFalse((Path(directory) / "labels.json").exists())


if __name__ == "__main__":
    unittest.main()
