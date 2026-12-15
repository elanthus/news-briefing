"""Build the jev-sensitivity-v2 evaluation fixture from the October human-labeled control topics.

The October Jev-stage study and its partial-day supplement had people label untouched
production topics for support. Those labels are frozen and their private inputs are
retained under ``.news-briefing/``. ``topics`` rebuilds each labeled control exactly as
the daily review saw it and attaches its final label. ``fixture`` adds the seeded edits
and writes the evaluation fixture with the labels file that binds to it.

One-shot tool. Remove this module and its tests once jev-sensitivity-v2.json is frozen
with the evaluation fixture's hash; after that the fixture is reproduced from the commit
that froze it.

Run with ``python3 -S -m evaluator.jev_sensitivity_october topics|fixture ...``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from agent_runner.audit_adjudication import _blinded, _read, _resolve, compare
from agent_runner.checkpoint import write_json_atomic
from agent_runner.hashing import sha256_file
from agent_runner.jev_review import load_verified_run

from evaluator.jev_sensitivity import EXPECTED_CHECK, KINDS, SEEDED_KINDS, apply_edit, load_fixture
from evaluator.jev_sensitivity_v2 import LABELS_SCHEMA_VERSION, PROTOCOL_ID, SUPPORT_LABELS

TOPICS_SCHEMA_VERSION = 1
EDITS_SCHEMA_VERSION = 1
LoadRun = Callable[[str], list[dict[str, Any]]]


def _verified_topics(run_dir: str) -> list[dict[str, Any]]:
    return load_verified_run(Path(run_dir)).topics


def _study_paths(record: Path, packets: Path, adjudication: Path, key: Path, correspondence: Path
                 ) -> dict[str, Path]:
    return {"record": record, "packet_r1": packets / "reviewer-primary.json", "labels_r1": packets / "labels-r1.json",
            "packet_r2": packets / "reviewer-double.json", "labels_r2": packets / "labels-r2.json",
            "adjudication_packet": adjudication / "adjudication-packet.json",
            "decisions": adjudication / "decisions-adj.json", "key": key, "correspondence": correspondence}


def _verify_frozen(record: dict[str, Any], paths: dict[str, Path]) -> None:
    """Fail closed unless every private input is the file the committed freeze record names."""
    pinned = record["adjudicated_outcomes"]["inputs_sha256"]
    expected = {"packet_r1": pinned["packets"]["reviewer-primary.json"],
                "packet_r2": pinned["packets"]["reviewer-double.json"],
                "labels_r1": pinned["labels"]["r1"], "labels_r2": pinned["labels"]["r2"],
                "adjudication_packet": pinned["adjudication_packet"], "decisions": pinned["decisions"],
                "key": pinned["key"], "correspondence": pinned["packet_correspondence"]}
    for name, digest in expected.items():
        if sha256_file(paths[name]) != digest:
            raise ValueError(f"{paths[name].name}: digest is not the one in the freeze record")


def final_control_labels(paths: dict[str, Path]) -> dict[str, tuple[str, str]]:
    """Each control's final support label and its basis, by the first reviewer's packet id.

    Two reviewers who agree settle a label. A disagreement takes the adjudicator's decision.
    A control only the first reviewer saw keeps that reviewer's label. The per-label counts
    must equal the counts the freeze record published, or nothing is returned.
    """
    record = _read(paths["record"])
    _verify_frozen(record, paths)
    first, second = _read(paths["packet_r1"]), _read(paths["packet_r2"])
    labels_first, labels_second = _read(paths["labels_r1"]), _read(paths["labels_r2"])
    rows = {row["first"]["packet_id"]: row for row in compare(first, labels_first, second, labels_second)["rows"]}
    adjudication_ids = {entry["adjudication_id"]: entry["first_packet_id"] for entry in _read(paths["key"])["mapping"]}
    decided: dict[str, dict[tuple[str, int | None], str]] = {}
    for entry in _read(paths["decisions"])["items"]:
        packet_id = adjudication_ids[entry["adjudication_id"]]
        if packet_id not in rows:
            raise ValueError(f"{entry['adjudication_id']}: decision does not name a shared item")
        decided[packet_id] = {(d["question"], d["version"]): d["label"] for d in entry["decisions"]}
    finals: dict[str, tuple[str, str]] = {}
    own = {entry["packet_id"]: entry["labels"]["support"] for entry in labels_first["items"]}
    for item in first["items"]:
        packet_id = item["packet_id"]
        if len(item["versions"]) != 1:
            continue  # a repair pair, not a control
        row = rows.get(packet_id)
        if row is None:
            label, basis = own[packet_id][0], "single_reviewer"
        else:
            resolved = _resolve(row["labels_first"], row["labels_second"], False, decided.get(packet_id, {}))
            label = resolved["support"][0]
            basis = "adjudicated" if ("support", 0) in decided.get(packet_id, {}) else "agreed"
        if label not in SUPPORT_LABELS:
            raise ValueError(f"{packet_id}: control has no final support label")
        finals[packet_id] = (label, basis)
    outcomes = record["adjudicated_outcomes"]
    published = (Counter(outcomes["outcomes"]["controls"]["support"]["labels"])
                 + Counter(outcomes["single_labeled"]["r1"]["outcomes"]["controls"]["support"]["labels"]))
    if Counter(label for label, _ in finals.values()) != published:
        raise ValueError("recomputed control labels differ from the freeze record's counts")
    return finals


def study_topics(name: str, paths: dict[str, Path], load_run: LoadRun = _verified_topics
                 ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """One study's labeled controls, rebuilt from their verified runs and checked against the packet.

    A run today's verifier refuses contributes no topic. Its controls are counted in the
    second result with the verifier's reason, so the loss is visible and no check is relaxed.
    """
    finals = final_control_labels(paths)
    packet = {item["packet_id"]: item for item in _read(paths["packet_r1"])["items"]}
    mapping = {entry["packet_id"]: entry for entry in _read(paths["correspondence"])["mapping"]}
    runs: dict[str, list[dict[str, Any]] | str] = {}
    topics = []
    refused: dict[str, dict[str, Any]] = {}
    for packet_id, (label, basis) in finals.items():
        entry = mapping[packet_id]
        if entry["kind"] != "control" or len(entry["sources"]) != 1:
            raise ValueError(f"{packet_id}: correspondence does not name one control run")
        run_dir = entry["sources"][0]
        if run_dir not in runs:
            try:
                runs[run_dir] = load_run(run_dir)
            except ValueError as exc:
                runs[run_dir] = str(exc)
        run = runs[run_dir]
        if isinstance(run, str):
            row = refused.setdefault(run_dir, {"study": name, "day": entry["report_date"], "reason": run,
                                               "controls": dict.fromkeys(SUPPORT_LABELS, 0)})
            row["controls"][label] += 1
            continue
        matches = [topic for topic in run if topic["position"] == entry["position"] and topic["included"]]
        if len(matches) != 1:
            raise ValueError(f"{packet_id}: run has no included topic at the recorded position")
        topic = matches[0]
        rebuilt = {"headline": topic["headline"], "prose": topic["prose"],
                   "evidence": [{"title": e["title"], "excerpt": e.get("summary")} for e in topic["evidence"]]}
        if [rebuilt] != _blinded(packet[packet_id]["versions"]):
            raise ValueError(f"{packet_id}: the run's topic differs from what the reviewer labeled")
        topics.append({
            "day": entry["report_date"],
            "source": {"study": name, "section": entry["position"]["section"], "index": entry["position"]["index"]},
            "headline": topic["headline"], "prose": topic["prose"], "evidence": topic["evidence"],
            "label": label, "label_basis": basis,
        })
    return topics, list(refused.values())


def october_topics(studies: Sequence[tuple[str, dict[str, Path]]], load_run: LoadRun = _verified_topics
                   ) -> dict[str, Any]:
    """All studies' labeled controls in date order, with stable topic ids."""
    topics: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for name, paths in studies:
        imported, lost = study_topics(name, paths, load_run)
        topics.extend(imported)
        refused.extend(lost)
    topics.sort(key=lambda topic: (topic["day"], topic["source"]["section"], topic["source"]["index"]))
    places = [(topic["day"], topic["source"]["section"], topic["source"]["index"]) for topic in topics]
    if len(set(places)) != len(places):
        raise ValueError("two studies labeled the same topic")
    frozen = [_read(paths["record"])["adjudicated_outcomes"]["computed_at"] for _, paths in studies]
    return {
        "schema_version": TOPICS_SCHEMA_VERSION, "protocol_id": PROTOCOL_ID,
        # Every label was final by the latest adjudication, before any v2 score existed.
        "labels_frozen_at": max(frozen),
        "freeze_records": {name: sha256_file(paths["record"]) for name, paths in studies},
        "refused_runs": refused,
        "topics": [{"topic_id": f"O{number:03d}", "split": "measured", **topic}
                   for number, topic in enumerate(topics, start=1)],
    }


def build_fixture(topics_file: dict[str, Any], edits_file: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Join the imported topics with the seeded edits into a fixture and its unbound labels."""
    if topics_file.get("schema_version") != TOPICS_SCHEMA_VERSION or topics_file.get("protocol_id") != PROTOCOL_ID:
        raise ValueError(f"topics schema_version must be {TOPICS_SCHEMA_VERSION} for {PROTOCOL_ID}")
    if (edits_file.get("schema_version") != EDITS_SCHEMA_VERSION or set(edits_file) != {"schema_version", "edits"}
            or set(edits_file["edits"]) != {topic["topic_id"] for topic in topics_file["topics"]}):
        raise ValueError("edits must cover exactly the imported topics")
    topics, items, labels = [], [], []
    for topic in topics_file["topics"]:
        edits = edits_file["edits"][topic["topic_id"]]
        if set(edits) != set(SEEDED_KINDS):
            raise ValueError(f"{topic['topic_id']}: edits must hold exactly {list(SEEDED_KINDS)}")
        for kind in KINDS:
            ops = [] if kind == "control" else edits[kind]
            items.append({"item_id": f"{topic['topic_id']}-{kind}", "topic_id": topic["topic_id"], "kind": kind,
                          "expected_check": EXPECTED_CHECK[kind], "edit": ops,
                          "prose": apply_edit(topic["prose"], ops)})
        labels.append({"item_id": f"{topic['topic_id']}-control", "support": topic["label"]})
        topics.append({key: value for key, value in topic.items() if key not in ("label", "label_basis")})
    fixture = {
        "schema_version": 1,
        "description": "Human-labeled control topics of the October Jev-stage study and its partial-day "
                       "supplement, each with seeded unsupported, strengthened, and reversed prose. Evidence "
                       "is private daily-archive material; this file is not committed.",
        "freeze_records": topics_file["freeze_records"], "kinds": list(KINDS), "topics": topics, "items": items,
    }
    return fixture, {"schema_version": LABELS_SCHEMA_VERSION, "protocol_id": PROTOCOL_ID, "fixture_sha256": None,
                     "frozen_at": topics_file["labels_frozen_at"], "labels": labels}


def write_fixture(topics_path: Path, edits_path: Path, fixture_path: Path, labels_path: Path) -> dict[str, Any]:
    """Write the fixture only if the one fixture reader accepts it, then bind the labels to its bytes."""
    if fixture_path.resolve() == labels_path.resolve():
        raise ValueError("the fixture and the labels need different destinations")
    fixture, labels = build_fixture(json.loads(topics_path.read_text(encoding="utf-8")),
                                    json.loads(edits_path.read_text(encoding="utf-8")))
    with tempfile.TemporaryDirectory(dir=fixture_path.parent) as directory:
        candidate = Path(directory) / "fixture.json"
        write_json_atomic(candidate, fixture)
        load_fixture(candidate)
        candidate.replace(fixture_path)
    labels["fixture_sha256"] = hashlib.sha256(fixture_path.read_bytes()).hexdigest()
    write_json_atomic(labels_path, labels)
    return {"topics": len(fixture["topics"]), "items": len(fixture["items"]),
            "fixture_sha256": labels["fixture_sha256"],
            "labels": dict(Counter(row["support"] for row in labels["labels"]))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    topics_parser = commands.add_parser("topics", help="import the labeled controls from the private study inputs")
    topics_parser.add_argument(
        "--study", nargs=6, action="append", required=True, type=str,
        metavar=("NAME", "FREEZE_RECORD", "PACKETS_DIR", "ADJUDICATION_DIR", "ADJUDICATION_KEY", "CORRESPONDENCE"))
    topics_parser.add_argument("--output", type=Path, required=True)
    fixture_parser = commands.add_parser("fixture", help="join imported topics and seeded edits into a fixture")
    fixture_parser.add_argument("--topics", type=Path, required=True)
    fixture_parser.add_argument("--edits", type=Path, required=True)
    fixture_parser.add_argument("--fixture", type=Path, required=True)
    fixture_parser.add_argument("--labels", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "topics":
        imported = october_topics([(name, _study_paths(*(Path(value) for value in rest)))
                                   for name, *rest in args.study])
        write_json_atomic(args.output, imported)
        summary: dict[str, Any] = {
            "topics": len(imported["topics"]), "days": len({topic["day"] for topic in imported["topics"]}),
            "labels": dict(Counter(topic["label"] for topic in imported["topics"])),
            "label_basis": dict(Counter(topic["label_basis"] for topic in imported["topics"])),
            "refused_runs": imported["refused_runs"]}
    else:
        summary = write_fixture(args.topics, args.edits, args.fixture, args.labels)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
