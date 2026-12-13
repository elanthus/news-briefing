"""Allowlisted public explanations; raw provider and model text stays private."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from agent_runner.failures import parse_failure

MODEL_LABELS = {
    "anthropic/claude-haiku-5.5": "Claude Haiku 5.5",
    "deepseek/deepseek-v4.1-flash-1017": "DeepSeek V4.1 Flash",
    "meta/muse-ember": "Muse Ember",
    "z-ai/glm-5.3": "GLM 5.3",
    "google/gemini-3.7-flash": "Gemini 3.7 Flash",
    # Retired from the production chain on 2026-12-13. Published entries inside
    # the retention window still name them, and this map is the allowlist that
    # parses those entries.
    "tencent/hy3": "Tencent HY3",
    "deepseek/deepseek-v4-flash-0731": "DeepSeek V4 Flash",
}
FAILURE_MESSAGES = {
    "duplicate_story": "The generated briefing repeated a story and did not pass validation.",
    "validation_failed": "The generated briefing did not pass publication checks.",
    "empty_response": "The model provider returned no text.",
    "invalid_request": "The model provider rejected the request.",
    "rate_limited": "The model provider rate-limited the request.",
    "provider_unavailable": "The model provider was unavailable.",
    "output_truncated": "The model provider stopped before completing its response.",
    "correction_exhausted": "The generated briefing still failed checks after its correction budget was exhausted.",
    "generation_failed": "The model did not produce an accepted briefing.",
}


@dataclass(frozen=True)
class GenerationFailure:
    model: str
    reason: str

    def payload(self) -> dict[str, str]:
        return asdict(self)


def parse_generation_failures(raw: object) -> tuple[GenerationFailure, ...]:
    """Reject unexpected fields and free-form strings at the history boundary."""
    if not isinstance(raw, list) or len(raw) > len(MODEL_LABELS):
        raise ValueError("generation_failures must be a bounded array")
    failures: list[GenerationFailure] = []
    for row in raw:
        if (
            not isinstance(row, dict)
            or set(row) != {"model", "reason"}
            or not isinstance(row["model"], str)
            or row["model"] not in MODEL_LABELS
            or not isinstance(row["reason"], str)
            or row["reason"] not in FAILURE_MESSAGES
            or any(failure.model == row["model"] for failure in failures)
        ):
            raise ValueError("generation_failures contains an invalid model or reason")
        failures.append(GenerationFailure(row["model"], row["reason"]))
    return tuple(failures)


def summarize_failed_chain(raw: object) -> tuple[GenerationFailure, ...]:
    """Project the attempts of a failed fallback log, using only structured originating records.

    The attempts may be a non-empty prefix of the chain: the shared spending
    allowance can stop the chain before every model has run. Row ``i`` must
    name ``model_chain[i]``, so the list names the models that were tried.
    """
    if not isinstance(raw, dict) or raw.get("status") != "failed" or raw.get("schema_version") != 2:
        return ()
    chain, attempts = raw.get("model_chain"), raw.get("attempts")
    if (
        not isinstance(chain, list) or not chain or len(chain) > len(MODEL_LABELS)
        or any(not isinstance(model, str) or model not in MODEL_LABELS for model in chain)
        or len(set(chain)) != len(chain)
        or not isinstance(attempts, list) or not 1 <= len(attempts) <= len(chain)
        or raw.get("selected_model") is not None
        or raw.get("selected_run_dir") is not None
    ):
        return ()
    failures = []
    for model, row in zip(chain[:len(attempts)], attempts, strict=True):
        if (
            not isinstance(row, dict) or row.get("model") != model
            or row.get("status") not in ("failed", "quarantined")
        ):
            return ()
        failure = parse_failure(row.get("failure"))
        code = "generation_failed"
        if failure is not None:
            if "repeated_topic" in failure.checks:
                code = "duplicate_story"
            elif failure.code in FAILURE_MESSAGES:
                code = failure.code
        failures.append(GenerationFailure(model, code))
    return tuple(failures)
