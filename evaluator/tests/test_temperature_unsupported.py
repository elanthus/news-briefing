"""A model that accepts no temperature is sent none, and every record says so."""
from __future__ import annotations

import unittest
from pathlib import Path

from evaluator.adapters import OpenAiCompatibleAdapter, adapter_for, production_adapter_for
from evaluator.preflight import _Checks, _protocol_checks

HAIKU = "anthropic/claude-haiku-5.5"


def temperature_check(providers: list[tuple[str, str]], pinned: float | None) -> dict[str, object]:
    checks = _Checks()
    _protocol_checks(checks, {"controls": {"temperature": pinned}}, providers=providers, prompt_versions={},
                     suite_path=Path("suite"), corpus_path=Path("corpus"), trials=1, timeout=30, temperature=0.0,
                     reasoning=None, reasoning_effort=None, run_kind="exploratory", execution_seed=None,
                     cost_ceiling_usd=None)
    return next(item for item in checks.items if item["name"] == "protocol_control:temperature")


class TemperatureUnsupportedTests(unittest.TestCase):
    def test_direct_adapter_sends_and_records_no_temperature(self) -> None:
        adapter = adapter_for("openrouter", HAIKU, temperature=0.2)
        assert isinstance(adapter, OpenAiCompatibleAdapter)
        self.assertNotIn("temperature", adapter._payload("request"))
        controls = adapter.generation_controls()
        self.assertIsNone(controls["temperature"])
        self.assertIn("sends no temperature", controls["disclosure"])
        other = adapter_for("openrouter", "z-ai/glm-5.3", temperature=0.2)
        assert isinstance(other, OpenAiCompatibleAdapter)
        self.assertEqual(other._payload("request")["temperature"], 0.2)
        self.assertEqual(other.generation_controls()["temperature"], 0.2)

    def test_production_adapter_records_the_temperature_sent(self) -> None:
        self.assertIsNone(production_adapter_for("openrouter", HAIKU, temperature=0).generation_controls()
                          ["temperature"])
        self.assertEqual(production_adapter_for("openrouter", "z-ai/glm-5.3").generation_controls()
                         ["temperature"], 0)

    def test_protocol_pin_is_compared_with_the_temperature_sent(self) -> None:
        self.assertTrue(temperature_check([("openrouter", HAIKU)], None)["ok"])
        self.assertFalse(temperature_check([("openrouter", HAIKU)], 0.0)["ok"])
        self.assertTrue(temperature_check([("openrouter", "z-ai/glm-5.3")], 0.0)["ok"])
        # One run-wide pin cannot describe a run that sends a temperature to one model and none to another.
        self.assertFalse(temperature_check([("openrouter", HAIKU), ("openrouter", "z-ai/glm-5.3")], 0.0)["ok"])

    def test_providers_that_take_no_temperature_do_not_decide_the_pin(self) -> None:
        cli = [("codex-cli", "gpt"), ("claude-code-cli", "sonnet")]
        # With a model that is sent none, the pin is null.
        self.assertTrue(temperature_check([("openrouter", HAIKU), *cli], None)["ok"])
        self.assertFalse(temperature_check([("openrouter", HAIKU), *cli], 0.0)["ok"])
        # With a model that is sent the run's temperature, or with no OpenRouter model, the pin is that value.
        self.assertTrue(temperature_check([("openrouter", "z-ai/glm-5.3"), *cli], 0.0)["ok"])
        self.assertTrue(temperature_check(cli, 0.0)["ok"])


if __name__ == "__main__":
    unittest.main()
