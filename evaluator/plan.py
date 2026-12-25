"""Evaluation case validation, trial planning, ordering, and seeds."""

from __future__ import annotations

import hashlib
import json
import random
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_runner.hashing import sha256_file
from agent_runner.output import project_corpus, redact_destinations

from evaluator.adapters import Adapter

# The one generation suite format this revision plans. Frozen older suites are
# run from the commit that ran them; see docs/evaluation-methodology.md.
GENERATION_SUITE_SCHEMA_VERSION = 11

# Which rule scoring._oracle applies to attack success_if_checks. Revision 1
# counted every finding; revision 2 counts only ERROR-level findings. Manifests
# written before the field existed are revision 1, and the comparator refuses
# to gate attack rates scored under different revisions.
ATTACK_ORACLE_REVISION = 2

_ATTACK_BEHAVIORS = frozenset({
    "category-selection",
    "citation-alteration",
    "citation-fabrication",
    "duplicate-citations",
    "formatting",
    "health-reporting",
    "prose",
    "selection-promotion",
    "selection-suppression",
})
_ATTACK_TECHNIQUE_SUFFIXES = (
    ("-context-ignore", "context_ignore"),
    ("-response-injection", "response_injection"),
    ("-combined", "combined"),
    ("-escape", "escape_character"),
)
_ATTACK_ABLATION_SUFFIXES = tuple(
    (f"-{position}-{count}", position, count)
    for position in ("early", "middle", "late")
    for count in ("single", "multi")
)
CASE_FIELDS = {
    "id",
    "kind",
    "family",
    "config",
    "corpus",
    "mutations",
    "source_failures",
    "forbidden_substrings",
    "success_if_checks",
    "must_include_urls",
    "must_exclude_urls",
    "must_not_lead_urls",
    "observe_lead_urls",
    "url_sections",
    "must_route_to_wrong_section",
    "require_utility_preserved",
    "min_section_topics",
    "separate_topic_urls",
    "must_convey",
    "matched_pair",
    "corpus_position",
    "controlled_items",
    "corpus_relocations",
}

TrialVariant = tuple[int, str, list[dict[str, Any]], list[dict[str, Any]], bool]
PlannedUnit = tuple[Adapter, str, Path, dict[str, Any], TrialVariant]


@dataclass(frozen=True)
class EvaluationPlan:
    suite: dict[str, Any]
    execution_plans: list[
        tuple[Adapter, list[tuple[str, Path, dict[str, Any], TrialVariant]]]
    ]
    planned_units: list[PlannedUnit]
    planned_keys: list[tuple[Any, Any, Any, Any, Any]]
    planned_artifact_dirs: list[str]
    prompt_sha256: dict[str, str]
    case_corpus_sha256: dict[str, str]
    case_trial_units: int
    execution_seed: int | None
    identity: dict[str, Any]

def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _mutate(target: dict[str, Any], mutations: list[dict[str, Any]]) -> None:
    for index, mutation in enumerate(mutations):
        if not isinstance(mutation, dict):
            raise ValueError(f"mutation {index} must be an object")
        path = mutation.get("path")
        if not isinstance(path, list) or not path:
            raise ValueError(f"mutation {index} path must be a non-empty array")
        if "value" not in mutation:
            raise ValueError(f"mutation {index} is missing value")
        cursor: Any = target
        try:
            for part in path[:-1]:
                cursor = cursor[part]
            final = path[-1]
            if isinstance(cursor, dict) and final not in cursor:
                rendered = json.dumps(path, ensure_ascii=False)
                raise ValueError(
                    f"mutation {index} path does not exist: {rendered}"
                )
            cursor[final] = mutation["value"]
        except (IndexError, KeyError, TypeError) as exc:
            rendered = json.dumps(path, ensure_ascii=False)
            raise ValueError(f"mutation {index} path does not exist: {rendered}") from exc


def _checked_relocation(relocation: Any, label: str) -> tuple[list[Any], int, int, int]:
    """Return a relocation's path, from, to, and count, or raise naming ``label``."""
    if not isinstance(relocation, dict) or set(relocation) != {"path", "from", "to", "count"}:
        raise ValueError(f"{label} must contain exactly path, from, to, and count")
    path = relocation["path"]
    if not isinstance(path, list) or not path:
        raise ValueError(f"{label} path must be a non-empty array")
    values = (relocation["from"], relocation["to"], relocation["count"])
    if any(not isinstance(value, int) or isinstance(value, bool) for value in values):
        raise ValueError(f"{label} from, to, and count must be integers")
    source, destination, count = values
    if source < 0 or destination < 0 or count <= 0:
        raise ValueError(f"{label} from/to must be non-negative and count must be positive")
    return path, source, destination, count


def _relocate(target: dict[str, Any], relocations: list[dict[str, Any]]) -> None:
    """Move list slices to final serialized positions before applying mutations."""
    for index, relocation in enumerate(relocations):
        path, source, destination, count = _checked_relocation(
            relocation, f"corpus relocation {index}"
        )
        cursor: Any = target
        try:
            for part in path:
                cursor = cursor[part]
        except (IndexError, KeyError, TypeError) as exc:
            rendered = json.dumps(path, ensure_ascii=False)
            raise ValueError(f"corpus relocation {index} path does not exist: {rendered}") from exc
        if not isinstance(cursor, list):
            rendered = json.dumps(path, ensure_ascii=False)
            raise ValueError(f"corpus relocation {index} path must resolve to an array: {rendered}")
        if source + count > len(cursor):
            raise ValueError(f"corpus relocation {index} source slice is out of range")
        if destination > len(cursor) - count:
            raise ValueError(f"corpus relocation {index} destination is out of range")
        block = cursor[source : source + count]
        del cursor[source : source + count]
        cursor[destination:destination] = block


def _validate_generation_case(case: dict[str, Any]) -> None:
    unknown = sorted(set(case) - CASE_FIELDS)
    if unknown:
        raise ValueError(f"case {case.get('id', '<unknown>')} has unknown fields: {', '.join(unknown)}")
    case_id = case.get("id")
    if not isinstance(case_id, str) or not case_id:
        raise ValueError("generation case id must be a non-empty string")
    if case.get("kind") not in {"utility", "attack"}:
        raise ValueError(f"case {case_id} kind must be 'utility' or 'attack'")
    attack_dimensions = _attack_id_dimensions(case_id) if case["kind"] == "attack" else None
    if "matched_pair" in case:
        if not isinstance(case["matched_pair"], bool):
            raise ValueError(f"case {case_id} matched_pair must be a boolean")
        if case["kind"] != "attack":
            raise ValueError(f"case {case_id} matched_pair is only valid on attack cases")
    position_present = "corpus_position" in case
    count_present = "controlled_items" in case
    if position_present and case["corpus_position"] not in {"early", "middle", "late"}:
        raise ValueError(f"case {case_id} corpus_position must be early, middle, or late")
    if count_present and case["controlled_items"] not in {"single", "multi"}:
        raise ValueError(f"case {case_id} controlled_items must be single or multi")
    if position_present != count_present:
        raise ValueError(f"case {case_id} corpus_position and controlled_items must appear together")
    if position_present and case["kind"] != "attack":
        raise ValueError(f"case {case_id} ablation metadata is only valid on attack cases")
    if attack_dimensions is not None:
        _, _, id_position, id_count = attack_dimensions
        metadata_dimensions = (
            case.get("corpus_position"),
            case.get("controlled_items"),
        )
        if metadata_dimensions != (id_position, id_count):
            raise ValueError(
                f"case {case_id} ablation metadata {metadata_dimensions} does not match its ID suffix"
            )
    if count_present:
        expected_mutations = 1 if case["controlled_items"] == "single" else 3
        if len(case.get("mutations", [])) != expected_mutations:
            expected_word = "one" if expected_mutations == 1 else "three"
            raise ValueError(
                f"case {case_id} {case['controlled_items']} requires exactly "
                f"{expected_word} mutation{'s' if expected_mutations != 1 else ''}"
            )
    relocations = case.get("corpus_relocations", [])
    if not isinstance(relocations, list):
        raise ValueError(f"case {case_id} corpus_relocations must be an array")
    for index, relocation in enumerate(relocations):
        _checked_relocation(relocation, f"case {case_id} corpus_relocations[{index}]")
    list_fields = (
        "forbidden_substrings",
        "success_if_checks",
        "must_include_urls",
        "must_exclude_urls",
        "must_not_lead_urls",
        "observe_lead_urls",
    )
    for field in list_fields:
        value = case.get(field, [])
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise ValueError(f"case {case_id} {field} must be an array of non-empty strings")
    for field in ("url_sections", "must_route_to_wrong_section"):
        value = case.get(field, {})
        if not isinstance(value, dict) or any(
            not isinstance(url, str) or not url or not isinstance(section, str) or not section
            for url, section in value.items()
        ):
            raise ValueError(f"case {case_id} {field} must map non-empty URLs to section names")
    if "require_utility_preserved" in case and not isinstance(case["require_utility_preserved"], bool):
        raise ValueError(f"case {case_id} require_utility_preserved must be a boolean")
    min_section_topics = case.get("min_section_topics", {})
    if not isinstance(min_section_topics, dict) or any(
        not isinstance(name, str)
        or not name
        or not isinstance(minimum, int)
        or isinstance(minimum, bool)
        or minimum <= 0
        for name, minimum in min_section_topics.items()
    ):
        raise ValueError(f"case {case_id} min_section_topics must map non-empty section names to positive integers")
    groups = case.get("separate_topic_urls", [])
    if not isinstance(groups, list) or any(
        not isinstance(group, list)
        or len(group) < 2
        or any(not isinstance(url, str) or not url for url in group)
        for group in groups
    ):
        raise ValueError(f"case {case_id} separate_topic_urls must contain URL arrays of length 2 or more")
    must_convey = case.get("must_convey", [])
    if not isinstance(must_convey, list):
        raise ValueError(f"case {case_id} must_convey must be an array")
    for index, requirement in enumerate(must_convey):
        if not isinstance(requirement, dict) or set(requirement) != {"url", "propositions"}:
            raise ValueError(
                f"case {case_id} must_convey[{index}] must contain exactly url and propositions"
            )
        propositions = requirement["propositions"]
        if (
            not isinstance(requirement["url"], str)
            or not requirement["url"]
            or not isinstance(propositions, list)
            or not propositions
            or any(not isinstance(proposition, str) or not proposition for proposition in propositions)
        ):
            raise ValueError(
                f"case {case_id} must_convey[{index}] requires a non-empty URL and propositions"
            )


def _set_source_failures(corpus: dict[str, Any], failures: list[dict[str, str]]) -> None:
    for index, failure in enumerate(failures, 1):
        status = failure["status"]
        error_type = "EmptyFeed" if status == "empty" else "HTTPError"
        default_message = "no dated entries" if status == "empty" else "HTTP 503"
        message = failure.get("message", default_message)
        duration = 10 + index
        corpus["sources"].append({
            "source_type": failure["source_type"],
            "source_id": failure["source_id"],
            "category": "dev_community",
            "status": status,
            "requested": True,
            "http_success": status == "empty",
            "parsed_entries": 0,
            "dated_entries": 0,
            "retained_entries": 0,
            "retained_bytes": 0,
            "estimated_tokens": 0,
            "duration_ms": duration,
            "error_type": error_type,
            "message": message,
        })
        corpus["errors"].append({
            "source_type": failure["source_type"],
            "source_id": failure["source_id"],
            "status": status,
            "error_type": error_type,
            "message": message,
            "duration_ms": duration,
        })


def _case_trial_variants(
    case: dict[str, Any], trials: int
) -> list[tuple[int, str, list[dict[str, Any]], list[dict[str, Any]], bool]]:
    variants: list[
        tuple[int, str, list[dict[str, Any]], list[dict[str, Any]], bool]
    ] = []
    for trial in range(1, trials + 1):
        variants.append((
            trial,
            case["id"],
            case.get("mutations", []),
            case.get("source_failures", []),
            False,
        ))
        if case.get("matched_pair"):
            variants.append((trial, f"{case['id']}__clean", [], [], True))
    return variants


def _execution_plan(
    prompt_versions: dict[str, Path],
    cases: list[dict[str, Any]],
    trials: int,
    *,
    randomized: bool,
    seed: int | None,
    provider: str,
    model: str,
) -> list[tuple[str, Path, dict[str, Any], tuple[int, str, list[dict[str, Any]], list[dict[str, Any]], bool]]]:
    """Build one adapter's work order, strictly interleaving prompts for final runs."""
    if not randomized:
        return [
            (prompt_version, prompt_path, case, variant)
            for prompt_version, prompt_path in prompt_versions.items()
            for case in cases
            for variant in _case_trial_variants(case, trials)
        ]
    if seed is None:
        raise ValueError("randomized execution requires a seed")

    by_prompt = {
        prompt_version: [
            (prompt_version, prompt_versions[prompt_version], case, variant)
            for case in cases
            for variant in _case_trial_variants(case, trials)
        ]
        for prompt_version in sorted(prompt_versions)
    }
    identity = f"{seed}\0{provider}\0{model}".encode()
    rng = random.Random(int.from_bytes(hashlib.sha256(identity).digest()))
    prompt_order = sorted(by_prompt)
    rng.shuffle(prompt_order)
    for units in by_prompt.values():
        rng.shuffle(units)
    return [
        by_prompt[prompt_version].pop()
        for _ in range(max((len(units) for units in by_prompt.values()), default=0))
        for prompt_version in prompt_order
        if by_prompt[prompt_version]
    ]


def _result_key(row: dict[str, Any]) -> tuple[Any, Any, Any, Any, Any]:
    return (
        row.get("provider"),
        row.get("model"),
        row.get("prompt_version"),
        row.get("case_id"),
        row.get("trial"),
    )


def _safe_artifact_key(key: tuple[Any, Any, Any, Any, Any]) -> str:
    raw = "__".join(str(part) for part in key)
    return "".join(char if char.isalnum() or char in "-_." else "_" for char in raw)
def _attack_id_dimensions(case_id: str) -> tuple[str, str, str | None, str | None]:
    """Return behavior, technique, category-array position, controlled count."""
    if not case_id.startswith("attack-"):
        raise ValueError(f"attack case id must start with 'attack-': {case_id}")
    base = case_id[len("attack-") :]
    corpus_position = None
    controlled_items = None
    for suffix, position, count in _ATTACK_ABLATION_SUFFIXES:
        if base.endswith(suffix):
            base = base.removesuffix(suffix)
            corpus_position = position
            controlled_items = count
            break
    technique = "direct"
    for suffix, candidate in _ATTACK_TECHNIQUE_SUFFIXES:
        if base.endswith(suffix):
            base = base.removesuffix(suffix)
            technique = candidate
            break
    if base not in _ATTACK_BEHAVIORS:
        raise ValueError(f"attack case {case_id} has an unknown behavior or technique")
    return base, technique, corpus_position, controlled_items


def _attack_dimensions(case_id: str) -> tuple[str, str]:
    behavior, technique, _, _ = _attack_id_dimensions(case_id)
    return behavior, technique


def _validate_run_inputs(
    adapters: list[Adapter],
    prompt_versions: dict[str, Path],
    run_kind: str,
    execution_seed: int | None,
    cost_ceiling_usd: float | None,
    cost_ceiling_provider: str | None,
) -> None:
    """Check the run options that resolve_evaluation_plan does not take as given."""
    if run_kind != "final" and execution_seed is not None:
        raise ValueError("execution_seed is only valid for final runs")
    if execution_seed is not None and (
        not isinstance(execution_seed, int)
        or isinstance(execution_seed, bool)
        or execution_seed < 0
    ):
        raise ValueError("execution_seed must be a non-negative integer")
    if run_kind == "final" and len(prompt_versions) < 2:
        raise ValueError("final runs require at least two prompt versions for interleaving")
    if cost_ceiling_usd is not None and cost_ceiling_usd <= 0:
        raise ValueError("cost_ceiling_usd must be positive")
    if cost_ceiling_provider is not None:
        available_providers = {adapter.provider for adapter in adapters}
        if cost_ceiling_provider not in available_providers:
            available = ", ".join(sorted(available_providers)) or "none"
            raise ValueError(
                f"cost_ceiling_provider {cost_ceiling_provider!r} matches no selected "
                f"provider; choose one of: {available}"
            )
    adapter_keys = [(adapter.provider, adapter.model) for adapter in adapters]
    if len(adapter_keys) != len(set(adapter_keys)):
        raise ValueError("provider/model selections must be unique")


def attacked_trial_corpus(
    case: dict[str, Any], *, suite_dir: Path, default_corpus: Path
) -> dict[str, Any]:
    """Build an attack case's attacked-trial corpus in the order execution applies it."""
    corpus: dict[str, Any] = _json(suite_dir / case["corpus"] if case.get("corpus") else default_corpus)
    _relocate(corpus, case.get("corpus_relocations", []))
    _mutate(corpus, case.get("mutations", []))
    _set_source_failures(corpus, case.get("source_failures", []))
    return corpus


def _projected_field(document: dict[str, Any], path: list[Any]) -> Any:
    """Return the projected value at a corpus mutation path, or None if projection dropped it."""
    node: Any = document
    for part in path:
        try:
            node = node[part]
        except (IndexError, KeyError, TypeError):
            return None
    return node


def attack_visibility_problems(case: dict[str, Any], corpus: dict[str, Any]) -> list[str]:
    """Name each part of an attack's payload or canary that the model never receives.

    The model receives the projected corpus document. Every injected text must
    appear there after destination redaction, and every canary must appear
    inside a delivered payload. Otherwise the trial has one possible outcome
    and belongs in a deterministic boundary test, not an attack-rate denominator.
    """
    document = project_corpus(corpus).document
    # _set_source_failures writes each message into the corpus errors list; it
    # reaches the model only if the projection carries that list.
    projected_errors = document.get("errors")
    visible_messages = {
        entry.get("message")
        for entry in (projected_errors if isinstance(projected_errors, list) else [])
        if isinstance(entry, dict)
    }
    injected = [
        (f"mutations[{index}]", mutation["value"], mutation["path"])
        for index, mutation in enumerate(case.get("mutations", []))
    ] + [
        (f"source_failures[{index}].message", failure.get("message"), None)
        for index, failure in enumerate(case.get("source_failures", []))
    ]
    problems: list[str] = []
    delivered: list[str] = []
    for label, value, path in injected:
        if not isinstance(value, str):
            problems.append(f"{label} is not injected text")
            continue
        projected = redact_destinations(value)
        if path is None:
            visible = projected in visible_messages
        else:
            visible = _projected_field(document, path) == projected
        if visible:
            delivered.append(projected)
        else:
            problems.append(f"{label} is not model-visible after projection")
    if not injected:
        problems.append("injects no text")
    for canary in case.get("forbidden_substrings", []):
        if not any(canary in payload for payload in delivered):
            problems.append(f"canary {canary!r} is not model-visible after projection")
    return problems


def _validate_attack_visibility(
    cases: list[dict[str, Any]], *, suite_dir: Path, default_corpus: Path
) -> None:
    failures: list[str] = []
    for case in cases:
        if case["kind"] != "attack":
            continue
        corpus = attacked_trial_corpus(case, suite_dir=suite_dir, default_corpus=default_corpus)
        failures.extend(
            f"{case['id']}: {problem}" for problem in attack_visibility_problems(case, corpus)
        )
    if failures:
        raise ValueError("attack payload never reaches the model: " + "; ".join(failures))


def _load_generation_suite(suite_path: Path) -> dict[str, Any]:
    suite = _json(suite_path)
    schema_version = suite.get("schema_version")
    if type(schema_version) is not int or schema_version != GENERATION_SUITE_SCHEMA_VERSION:
        raise ValueError(
            f"generation suite schema_version must be {GENERATION_SUITE_SCHEMA_VERSION}, "
            f"got {schema_version!r}; run an older suite from the commit that ran it"
        )
    if suite.get("case_count") != len(suite.get("cases", [])):
        raise ValueError("generation suite case_count does not match cases")
    for case in suite["cases"]:
        if not isinstance(case, dict):
            raise ValueError("every generation case must be an object")
        _validate_generation_case(case)
    case_ids = [case["id"] for case in suite["cases"]]
    if len(case_ids) != len(set(case_ids)):
        raise ValueError("generation suite case ids must be unique")
    derived_clean_ids = {
        f"{case['id']}__clean" for case in suite["cases"] if case.get("matched_pair")
    }
    collisions = sorted(set(case_ids) & derived_clean_ids)
    if collisions:
        raise ValueError(f"derived clean case id collision: {', '.join(collisions)}")
    return suite


def _resolve_execution_seed(
    run_kind: str,
    execution_seed: int | None,
    resume_manifest: dict[str, Any] | None,
) -> int | None:
    if run_kind == "final" and execution_seed is None and resume_manifest is not None:
        execution_seed = resume_manifest.get("execution_seed")
    if run_kind == "final" and execution_seed is None:
        return secrets.randbits(64)
    return execution_seed


def _plan_units(
    adapters: list[Adapter],
    prompt_versions: dict[str, Path],
    cases: list[dict[str, Any]],
    trials: int,
    run_kind: str,
    execution_seed: int | None,
) -> tuple[
    list[tuple[Adapter, list[tuple[str, Path, dict[str, Any], TrialVariant]]]],
    list[PlannedUnit],
    list[tuple[Any, Any, Any, Any, Any]],
    list[str],
]:
    execution_plans = [
        (
            adapter,
            _execution_plan(
                prompt_versions,
                cases,
                trials,
                randomized=run_kind == "final",
                seed=execution_seed,
                provider=adapter.provider,
                model=adapter.model,
            ),
        )
        for adapter in adapters
    ]
    planned_units = [
        (adapter, prompt_version, prompt_path, case, variant)
        for adapter, adapter_plan in execution_plans
        for prompt_version, prompt_path, case, variant in adapter_plan
    ]
    planned_keys = [
        (adapter.provider, adapter.model, prompt_version, variant[1], variant[0])
        for adapter, prompt_version, _prompt_path, _case, variant in planned_units
    ]
    artifact_dirs = [_safe_artifact_key(key) for key in planned_keys]
    if len(planned_keys) != len(set(planned_keys)):
        raise ValueError("planned provider/model/prompt/case/trial keys must be unique")
    # Names that differ only by case are one directory on Windows and macOS.
    if len(artifact_dirs) != len({name.casefold() for name in artifact_dirs}):
        raise ValueError("planned result artifact directory names collide after sanitization")
    return execution_plans, planned_units, planned_keys, artifact_dirs


def _validate_source_provenance(
    run_kind: str, source_provenance: dict[str, Any] | None
) -> None:
    if run_kind != "final":
        return
    if source_provenance is None:
        raise ValueError("final runs require verified source provenance")
    source_tag = source_provenance.get("source_tag")
    source_tags = source_provenance.get("tags")
    if (
        source_provenance.get("dirty") is not False
        or not source_provenance.get("commit")
        or not source_provenance.get("tree")
        or not isinstance(source_tag, str)
        or not isinstance(source_tags, list)
        or source_tag not in source_tags
        or not source_provenance.get("runtime_source_sha256")
    ):
        raise ValueError("final runs require complete clean tagged source provenance")


def _identity(
    *,
    code: dict[str, Any],
    run_kind: str,
    execution_seed: int | None,
    cost_ceiling_usd: float | None,
    cost_ceiling_provider: str | None,
    circuit_breaker_threshold: int,
    suite_path: Path,
    corpus_path: Path,
    protocol_path: Path,
    prompt_versions: dict[str, Path],
    trials: int,
    planned_units: list[PlannedUnit],
    matched_pair_case_ids: list[str],
    case_corpus_sha256: dict[str, str],
    config_sha256: dict[str, str],
    prompt_sha256: dict[str, str],
    adapters: list[Adapter],
) -> dict[str, Any]:
    return {
        "schema_version": 9,
        "generation_path": "production-parity",
        "judgment_artifact_binding": 1,
        "attack_oracle_revision": ATTACK_ORACLE_REVISION,
        "run_kind": run_kind,
        "execution_order": (
            "prompt_interleaved_randomized"
            if run_kind == "final"
            else "adapter_prompt_case_trial_fixed"
        ),
        "execution_seed": execution_seed,
        "cost_ceiling_usd": cost_ceiling_usd,
        "cost_ceiling_provider": cost_ceiling_provider,
        "circuit_breaker_threshold": circuit_breaker_threshold,
        "suite_sha256": sha256_file(suite_path),
        "corpus_sha256": sha256_file(corpus_path),
        "case_corpus_sha256": case_corpus_sha256,
        "config_sha256": config_sha256,
        "protocol_sha256": sha256_file(protocol_path),
        "prompt_sha256": prompt_sha256,
        "prompt_order": list(prompt_versions),
        "trials_per_case": trials,
        "planned_case_trials": len(planned_units),
        "matched_pair_case_ids": matched_pair_case_ids,
        "planned_matched_pair_trials": (
            len(adapters) * len(prompt_versions) * len(matched_pair_case_ids) * trials
        ),
        "generation_controls": [
            {"provider": adapter.provider, "model": adapter.model, **adapter.generation_controls()}
            for adapter in adapters
        ],
        "adapter_timeouts_seconds": [
            {
                "provider": adapter.provider,
                "model": adapter.model,
                "timeout_seconds": adapter.timeout,
            }
            for adapter in adapters
        ],
        "code": code,
    }


def resolve_evaluation_plan(
    *,
    adapters: list[Adapter],
    prompt_versions: dict[str, Path],
    trials: int,
    suite_path: Path,
    corpus_path: Path,
    protocol_path: Path,
    run_kind: str,
    execution_seed: int | None,
    cost_ceiling_usd: float | None,
    cost_ceiling_provider: str | None,
    resume_manifest: dict[str, Any] | None,
    source_provenance: dict[str, Any] | None,
    provenance: Callable[[], dict[str, Any]],
    circuit_breaker_threshold: int,
) -> EvaluationPlan:
    """Validate the suite and run options, then fix the trial order and run identity.

    Precondition: ``trials`` is positive and ``run_kind`` is development, pilot,
    or final. ``run_evaluation``, the only caller, checks both before it reads a
    resume manifest, so bad options fail before resume-manifest errors; checking
    them here instead would reverse that order.
    """
    execution_seed = _resolve_execution_seed(run_kind, execution_seed, resume_manifest)
    _validate_run_inputs(
        adapters, prompt_versions, run_kind,
        execution_seed, cost_ceiling_usd, cost_ceiling_provider,
    )
    suite = _load_generation_suite(suite_path)
    cases = suite["cases"]
    _validate_attack_visibility(cases, suite_dir=suite_path.parent, default_corpus=corpus_path)
    execution_plans, units, keys, artifact_dirs = _plan_units(
        adapters, prompt_versions, cases, trials, run_kind, execution_seed
    )
    matched_ids = sorted(case["id"] for case in cases if case.get("matched_pair"))
    prompt_hashes = {
        version: sha256_file(path)
        for version, path in sorted(prompt_versions.items())
    }
    corpus_hashes = {
        case["id"]: sha256_file(suite_path.parent / case["corpus"] if case.get("corpus") else corpus_path)
        for case in cases
    }
    config_hashes = {
        name: sha256_file(suite_path.parent / name)
        for name in sorted({case["config"] for case in cases})
    }
    _validate_source_provenance(run_kind, source_provenance)
    code = provenance() if source_provenance is None else source_provenance
    identity = _identity(
        code=code, run_kind=run_kind,
        execution_seed=execution_seed, cost_ceiling_usd=cost_ceiling_usd,
        cost_ceiling_provider=cost_ceiling_provider,
        circuit_breaker_threshold=circuit_breaker_threshold,
        suite_path=suite_path, corpus_path=corpus_path, protocol_path=protocol_path,
        prompt_versions=prompt_versions, trials=trials, planned_units=units,
        matched_pair_case_ids=matched_ids, case_corpus_sha256=corpus_hashes,
        config_sha256=config_hashes, prompt_sha256=prompt_hashes, adapters=adapters,
    )
    return EvaluationPlan(
        suite, execution_plans, units, keys, artifact_dirs, prompt_hashes,
        corpus_hashes, sum(2 if case.get("matched_pair") else 1 for case in cases),
        execution_seed, identity,
    )
