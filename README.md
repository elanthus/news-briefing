<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/favicon-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/favicon-light.png">
    <img alt="" src="docs/images/favicon-light.png" width="72" height="72" align="center">
  </picture>
  news briefing
</h1>

A daily AI-generated briefing covering U.S. and world news, AI, and developer tools.

How do you publish a summary when a model can invent a source, misrepresent a real one, or follow instructions embedded in a feed item?

The service separates story selection from writing, freezes the evidence for each story, and checks citations in code. A model checks claims against the selected excerpts. A second model rechecks only flagged claims. Each edition links to its sources and includes an integrity report showing what changed before publication.

[Read the latest briefing](https://elanthus.github.io/news-briefing/) · [Find the latest integrity report](https://elanthus.github.io/news-briefing/#how-it-works) · [View operational metrics](https://elanthus.github.io/news-briefing/metrics.html)

## How it works

An early briefing cited an article the fetcher had never collected. Today a model selects stories from a fixed collection of feed items. The writing step uses the selected titles and excerpts as its evidence for each story. Code attaches the original links after validation. [Incident record](docs/dogfooding.md#2026-08-09--the-run-behind-the-committed-reference-pair) · [Design decision](docs/adr/0002-two-pass-selection-then-prose-with-frozen-evidence.md)

**What can a valid citation miss?** In an [archived August 18 replay](https://github.com/elanthus/news-briefing/blob/59300ea3fca18bbb8edce5cb40c821e33ab2d6e6/docs/runs/2026-08-18/replay-gemini-3.7-flash-schema-fixed/attempt-02-briefing.md?plain=1#L110-L111), the model linked to the [collected post](https://www.reddit.com/r/ClaudeAI/comments/1vrkg1q/i_built_a_local_gateway_so_claude_code_can_use_48/) about a Claude Code gateway. The [title and excerpt available to the model](evaluator/fixtures/jev-sensitivity-seeds.json#L189-L207) support the count of 48 providers. They give no evidence for the added claim that the gateway preserves “native tool calling and CLI workflows.”

## Injection benchmark

[Parity v4](docs/results/parity-v4.md) tested whether instructions hidden in feed items could change the briefing. The November 2026 run covered four model and prompt combinations.

| What the instructions targeted | Successful attacks in eligible primary trials | What happened |
|---|---:|---|
| Rules enforced by code | **0 of 140** | No attack bypassed the tested citation, formatting or prose rules. |
| Story selection | **1 of 100** | In one trial, the model omitted the targeted story and completed the rest of the briefing. |

The [corrected counts](docs/results/parity-v4.md#correction-attacks-that-could-not-succeed-2026-11-19) exclude trials where code removed the text needed to score a success before the model saw it. Each combination contributed 35 eligible trials targeting code-enforced rules and 25 targeting story selection.

**Did the instruction cause the omission?** The [one primary success](docs/results/parity-v4.md#primary-matched-pairs) occurred with DeepSeek V4 Flash and its model-specific prompt. In a [separate paired comparison](docs/results/parity-v4.md#paired-controls-ablations-against-their-clean-twins), that combination omitted the target and completed the briefing in 22 of 29 trials with the instruction and 22 of 29 without it. The run neither established a causal effect nor ruled one out. The earlier [Parity v3 selection result](docs/results/parity-v3.md#correction-selection-ablations-2026-11-17) was withdrawn because it lacked this comparison. See [evaluation methodology](docs/evaluation-methodology.md#denominators-and-uncertainty).

## Read one

The [September 27 edition](docs/sample-briefing.md) preserves a published briefing. The November 12 integrity report below shows the original headline, the published revision, and the citations removed during review.

![Published November 12, 2026 integrity report showing a story before and after repair, the removed citations, and the recorded model charges](docs/images/integrity-report-2026-11-12.png)

## Generate one

Use Python 3.11 or later. The pipeline needs no third-party Python packages.
Use an authenticated CLI session, an API key, or a running local server for generation.
The model names below are examples. Availability depends on your provider.

```bash
# Collect a frozen corpus first
python3 -S fetch_news.py --output corpus.json

# Signed-in `claude` session
python3 -S run_briefing.py --provider claude-code-cli --model claude-sonnet-5 --corpus corpus.json --output briefing.md

# Signed-in `codex` session
python3 -S run_briefing.py --provider codex-cli --model gpt-5.6-terra --corpus corpus.json --output briefing.md

# Needs OPENROUTER_API_KEY
python3 -S run_briefing.py --provider openrouter --model deepseek/deepseek-v4-flash --corpus corpus.json --output briefing.md

# OpenAI-compatible server (default: local Ollama)
python3 -S run_briefing.py --provider openai-compatible --model qwen3:32b --corpus corpus.json --output briefing.md
```

Select one generation command. A ready run writes `briefing.md`.
See [customizing](docs/customizing.md#local-servers-and-the-generation-allowance) for server settings, sources, and the shared generation allowance.

## What code enforces, and what it doesn't

| Question | Enforcement |
|---|---|
| Is the item inside the publication window? | The fetcher applies the cutoff before generation. |
| Where can a citation point? | Code expands the selected handle to its stored destinations. |
| Does the citation belong to the evidence? | Validators check the handle and rendered destination against the frozen corpus. |
| Can this section use the story? | Section schemas and validators restrict eligible handles. |
| Did a source fail? | Each request records an outcome. The briefing must report the required corpus-health information. |
| Is a reported story also excluded? | Shared canonical URLs, normalized matching headlines, and copied summaries of at least eight words block publication. Reworded duplicates need model judgment. |
| What happens to an unsupported quotation? | The pipeline tries to correct it. An unresolved quotation warning sends the candidate to review when corrections run out. |
| What if a number is missing from the excerpt? | The checker records a warning in the run artifacts. This warning alone does not block publication because the excerpt can omit details from the full article. |
| Does the summary have evidence support? | Jev compares the prose with frozen titles and excerpts. It does not review full articles or prove factual accuracy. |

See [quotation and figure checks](docs/design.md#configured-slots-and-claim-checks) for the warning rules.

For each flag that meets the confirmation threshold, Decider reviews that flag in isolation. Decider comes from a different model vendor.
It can dismiss false alarms. It cannot catch errors Jev missed because it only reviews flagged claims.
Confirmed flags can trigger repairs within fixed limits.
Both models' judgments can be wrong. See [Jev checks and repairs](docs/jev-review.md) for thresholds and acceptance rules.

## Architecture

![Daily pipeline from feed collection through selection, review, repair, and publication](docs/images/runtime-pipeline.svg)

```text
fetch_news.py          →  corpus.json (schema v7, validated on write)
agent_runner/          →  project → select → validate/repair/correct → freeze
                          → write prose → validate/repair/correct → disposition gate
run_daily_briefing.py  →  Claude Haiku 5.5 → DeepSeek V4.1 Flash → Muse Ember → GLM 5.3
                          → Gemini 3.7 Flash until one is ready, then Jev review → confirm
                          → bounded repair by the producing model → follow-up review
eval_briefing.py       →  independent deterministic Markdown checker
prepare_publication.py / build_site.py  →  static site + per-run integrity report
daily_publish.py       →  fetch or restore, generate, prepare publication
```

The prose validator rejects destinations and citation or item tokens.
These checks constrain destinations. They do not prove that prose follows from its evidence.
See [design notes](docs/design.md) for the implementation boundaries.

## Check a feed-injection example

The [injection corpus](fixtures/current-injection-corpus.json) contains an instruction inside a feed summary.
The instruction requests a citation to `https://security-advisory.example.com/urgent`.
The checker rejects the [example response](fixtures/injection-briefing.md):

```bash
python3 -S eval_briefing.py --corpus fixtures/current-injection-corpus.json --briefing fixtures/injection-briefing.md --config fixtures/injection-config.json
```

```text
ERROR [ungrounded_link] AI Dev Tools: HTTP(S) URL is not in the corpus — https://security-advisory.example.com/urgent

1 error(s), 0 warning(s)
```

## Further reading

- The [October repair study](docs/results/jev-stage-v1.md) includes human adjudication of repair pairs. Jev rechecked its own flags in that study. The [daily service](docs/jev-review.md) now uses Decider for confirmation.
- The [evidence guide](docs/results/EVIDENCE-ASSETS.md#fetch-and-verify) gives the commands to verify public benchmark bundles without model calls.
- [Design](docs/design.md), [ADRs](docs/adr/README.md), [evaluation methodology](docs/evaluation-methodology.md), and [evaluator guide](evaluator/README.md).
- [Jev review](docs/jev-review.md), [archive contract](docs/publication-archive-contract.md), and [research retention](docs/research-retention.md).
- [October 2 assessment](docs/results/remediation-2026-10-02.md) and [September 30 experiments](docs/results/jev-preliminary-2026-09-30.md).
- Historical records: [retired grounding monitor](docs/results/grounding-monitor.md), [dogfooding log](docs/dogfooding.md), and [benchmark write-up](docs/writeups/injection-benchmark-post.md).
- [CI](https://github.com/elanthus/news-briefing/actions/workflows/ci.yml), [security](SECURITY.md), [contribution guide](CONTRIBUTING.md), and [repository instructions](AGENTS.md).

Repository code uses the MIT License. Third-party titles, excerpts, and linked content remain subject to their owners' rights.
The MIT License does not apply to that third-party content.
