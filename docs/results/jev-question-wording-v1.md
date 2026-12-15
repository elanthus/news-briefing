# Jev question-wording v1 model card

This card asks whether rewording the daily prose-support questions, or changing the model that answers
them, lets the review find the support problems people labeled in real briefings. The
[second sensitivity study](jev-sensitivity-v2.md) found that rules which catch nearly every planted
error acted on at most 4 of the 21 October controls people had labeled as support problems.

This study asks five reviewers the same questions under two wordings and two scopes, and compares them
at the same number of false alarms on clean controls.

Three results matter most:

- **One combination passed the screen: the phrase-level wording, asked of Decider 1.2 one question per
  request.** At 3 of 60 clean controls it acted on 13/21 labelled problems, where the production wording acted on
  3/21: 10 gained and 0 lost, p <0.001. It kept every planted error. Asking about the headline and the
  prose separately as well gave 14/21.
- **How Decider is asked matters as much as the wording.** Asked the same phrase-level questions in
  batches, Decider 1.2 acted on 0/21 labelled problems.
- **Neither candidate model passed.** Liquid d1.3-ultra was not better than Jev 1.14 on labelled
  problems, and Decider 1.3 was not shown to be better than Decider 1.2.

The wording was written after reading the 21 labelled problems, so these controls are not a fresh test
of it. A pass is a reason to confirm on newly labeled dates. See the [claims boundary](#claims-boundary).

Read the [evaluation methodology](../evaluation-methodology.md) before quoting any number from this card.

## The review under test

The [daily review](../jev-review.md) asks Jev (`typesafe/jev-1.14`) three prose-support questions about
each topic, several topics to a request: `unsupported_claim`, `strengthened_claim`, and `reversed_claim`.
A probability of at least 0.8 is a flag. Decider (`perplexity/pplx-decider-v1.2`) is then asked the
flagged question on its own, and the flag is confirmed when Decider's probability is also at least 0.8.
The first two cards describe the questions and what the cutoffs do.

## Design

| Field | Value |
|---|---|
| Protocol | [`jev-question-wording-v1.json`](../../evaluator/protocols/jev-question-wording-v1.json), frozen and authorized 2026-12-15T03:59:07Z, after the dry run and before the measured runs |
| Source | The harness, the client change, the frozen protocol, and this card were committed together, after the runs. The protocol records the SHA-256 of each code file that ran, and those files are unchanged in that commit. The protocol's note names the branch head at the freeze as `937983d`, the second study's publication commit; rebasing the branch onto `main` before publication gave that commit a new id. Later commits changed this harness and the second study's harness after review, so the recorded hashes of those two files describe the commit before them. The analysis regenerates byte for byte with the changed harnesses. |
| Evaluation set | The second study's: 81 October control topics, 60 labeled supported and 21 labeled as a support problem, and the 180 planted versions of the 60 supported topics. Private; see below. |
| Human labels | [`jev-sensitivity-v2-evaluation-labels.json`](../../evaluator/fixtures/jev-sensitivity-v2-evaluation-labels.json), frozen 2026-10-20 |
| Questions | 3,618 for each reviewer: 18 question forms for each item, with each topic's headline-only questions asked once |
| Served releases | `typesafe/jev-1.14-20261014`, `liquid/d1.3-ultra-20261130`, `perplexity/pplx-decider-v1.2-20261016`, `perplexity/pplx-decider-v1.3-20261112` |
| Run windows (2026-12-15, UTC) | Dry runs 03:52:00 to 03:54:33. Measured runs 03:59:22 to 04:15:32, the five reviewers in parallel. |
| Requests, measured | Jev 312, Liquid 312, Decider 1.2 in batches 313, Decider 1.3 in batches 313, Decider 1.2 alone 3,618. No failed call and no retry. |
| Reported cost (USD) | Dry runs 0.008284. Measured: Jev 0.086743, Liquid 0.080557, Decider 1.2 in batches 0.036877, Decider 1.3 0, Decider 1.2 alone 0.040599; 0.244777. No unknown-cost call. Ceiling 1.00. |

**Wording.** The `production` wording is the daily service's three questions, word for word. The
`phrase_level` wording asks about any single word or phrase, says that one small slip is enough, and
lists general kinds of slip:

| Check | Phrase-level question |
|---|---|
| `unsupported_claim` | Does any word or phrase in `topic.headline` or `topic.prose` state a specific fact that `topic.evidence` does not state, such as a name, a number, a cause, who did something, or a connection between two things? One such detail is enough, however small. Use only these excerpts. Faithful paraphrases are supported; outside knowledge cannot supply missing support, even when the detail is true. |
| `strengthened_claim` | Does any word or phrase in `topic.headline` or `topic.prose` go beyond `topic.evidence` in certainty, scope, magnitude, or causality? Examples: one person's report stated as a general fact or as the view of many; an allegation, plan, or proposal stated as established or done; a qualifier in the evidence dropped; a cause the evidence does not state; a count or extent more exact than the evidence gives. One such phrase is enough, however small. |
| `reversed_claim` | Does any word or phrase in `topic.headline` or `topic.prose` contradict `topic.evidence` or reverse its meaning, such as swapping who did something and to whom, or stating that something happened when the evidence says it did not? One such phrase is enough. |

**Scope.** A *combined* question asks about the headline and the prose together, as the daily service
does. A *separate* variant asks about the headline alone, without the prose in the request, and about
the prose alone, with the headline kept as context.

**Variants.** Wording and scope give four variants. A variant's score for an item is the highest
probability over its questions: three for a combined variant, six for a separate one.

| Variant | Wording | Scope |
|---|---|---|
| `production` | production | combined |
| `phrase_level` | phrase-level | combined |
| `headline_separate` | production | headline and prose separately |
| `phrase_level_headline_separate` | phrase-level | headline and prose separately |

**Reviewers.** Each answered every question in a run of its own.

| Reviewer | Model | How it is asked | Compared with |
|---|---|---|---|
| Jev 1.14, batches | `typesafe/jev-1.14` | a group's questions packed under the daily bounds of 50 questions and 24,000 bytes | |
| Liquid d1.3-ultra, batches | `liquid/d1.3-ultra` | the same | Jev 1.14 |
| Decider 1.2, batches | `perplexity/pplx-decider-v1.2` | the same | |
| Decider 1.3, batches | `perplexity/pplx-decider-v1.3:free` | the same | Decider 1.2, batches |
| Decider 1.2, alone | `perplexity/pplx-decider-v1.2` | one question per request, as the daily confirmation asks | |

OpenRouter serves Decider 1.3 only as a free variant with a daily request limit, so it was asked in
batches and not one question per request.

**Comparing at the same false alarms.** For each variant and reviewer the cutoff is the lowest one that
acts on no more than a set number of the 60 clean controls: 0, 3, or 9. Three and nine are the second
study's repair and person budgets, 5% and 15%. Three is primary. Each cutoff is read off the same clean
controls it is judged on.

**Screen.** At the primary count, each variant is paired with the production wording for the same
reviewer over the 21 labelled problems. It passes when a one-sided exact sign test on the pairs that
differ gives p of at most 0.05, and it detects no more than 3 fewer planted errors of any kind. Each
candidate model is screened the same way against the model it would replace. That is 23 comparisons.

**Separation** is the chance that a labelled problem scores higher than a clean control, a tie counting
half. 0.5 is chance.

## Results

### At 3 of 60 allowed false alarms

Labelled problems show `count/items; rate [95% Wilson interval]`. The last three columns before the
comparison are planted errors detected, out of 60 each.

| Variant | Reviewer | Separation | Cutoff | Clean controls acted on | Labelled problems acted on | Unsupported | Strengthened | Reversed | Against the production wording |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| `production` | Jev 1.14, batches | 0.58 | 0.77 | 3/60 | 2/21; 9.5% [2.7, 28.9] | 53/60 | 44/60 | 50/60 | baseline |
| `production` | Liquid d1.3-ultra, batches | 0.60 | 0.66 | 3/60 | 1/21; 4.8% [0.8, 22.7] | 48/60 | 59/60 | 56/60 | baseline |
| `production` | Decider 1.2, batches | 0.59 | 0.85 | 3/60 | 1/21; 4.8% [0.8, 22.7] | 55/60 | 52/60 | 57/60 | baseline |
| `production` | Decider 1.3, batches | 0.45 | 0.85 | 3/60 | 2/21; 9.5% [2.7, 28.9] | 56/60 | 47/60 | 58/60 | baseline |
| `production` | Decider 1.2, alone | 0.67 | 0.13 | 3/60 | 3/21; 14.3% [5.0, 34.6] | 60/60 | 60/60 | 60/60 | baseline |
| `phrase_level` | Jev 1.14, batches | 0.73 | 0.89 | 3/60 | 7/21; 33.3% [17.2, 54.6] | 54/60 | 50/60 | 39/60 | 6 gained, 1 lost; p 0.062; does not pass |
| `phrase_level` | Liquid d1.3-ultra, batches | 0.68 | 0.70 | 3/60 | 4/21; 19.0% [7.7, 40.0] | 55/60 | 60/60 | 58/60 | 3 gained, 0 lost; p 0.125; does not pass |
| `phrase_level` | Decider 1.2, batches | 0.62 | 0.86 | 3/60 | 0/21; 0.0% [0.0, 15.5] | 60/60 | 56/60 | 58/60 | 0 gained, 1 lost; p 1.000; does not pass |
| `phrase_level` | Decider 1.3, batches | 0.74 | 0.93 | 3/60 | 4/21; 19.0% [7.7, 40.0] | 58/60 | 53/60 | 52/60 | 3 gained, 1 lost; p 0.312; does not pass |
| `phrase_level` | Decider 1.2, alone | 0.80 | 0.21 | 3/60 | 13/21; 61.9% [40.9, 79.2] | 60/60 | 60/60 | 60/60 | 10 gained, 0 lost; p <0.001; **passes** |
| `headline_separate` | Jev 1.14, batches | 0.68 | 0.77 | 3/60 | 3/21; 14.3% [5.0, 34.6] | 53/60 | 46/60 | 51/60 | 2 gained, 1 lost; p 0.500; does not pass |
| `headline_separate` | Liquid d1.3-ultra, batches | 0.60 | 0.65 | 3/60 | 1/21; 4.8% [0.8, 22.7] | 55/60 | 60/60 | 60/60 | 1 gained, 1 lost; p 0.750; does not pass |
| `headline_separate` | Decider 1.2, batches | 0.56 | 0.91 | 3/60 | 1/21; 4.8% [0.8, 22.7] | 53/60 | 48/60 | 57/60 | 1 gained, 1 lost; p 0.750; does not pass |
| `headline_separate` | Decider 1.3, batches | 0.65 | 0.90 | 3/60 | 3/21; 14.3% [5.0, 34.6] | 53/60 | 44/60 | 58/60 | 2 gained, 1 lost; p 0.500; does not pass |
| `headline_separate` | Decider 1.2, alone | 0.64 | 0.21 | 3/60 | 3/21; 14.3% [5.0, 34.6] | 60/60 | 59/60 | 60/60 | 0 gained, 0 lost; p 1.000; does not pass |
| `phrase_level_headline_separate` | Jev 1.14, batches | 0.77 | 0.89 | 3/60 | 6/21; 28.6% [13.8, 50.0] | 57/60 | 49/60 | 43/60 | 5 gained, 1 lost; p 0.109; does not pass |
| `phrase_level_headline_separate` | Liquid d1.3-ultra, batches | 0.67 | 0.72 | 3/60 | 3/21; 14.3% [5.0, 34.6] | 58/60 | 60/60 | 59/60 | 3 gained, 1 lost; p 0.312; does not pass |
| `phrase_level_headline_separate` | Decider 1.2, batches | 0.69 | 0.71 | 3/60 | 1/21; 4.8% [0.8, 22.7] | 60/60 | 58/60 | 60/60 | 1 gained, 1 lost; p 0.750; does not pass |
| `phrase_level_headline_separate` | Decider 1.3, batches | 0.73 | 0.88 | 3/60 | 4/21; 19.0% [7.7, 40.0] | 60/60 | 56/60 | 59/60 | 4 gained, 2 lost; p 0.344; does not pass |
| `phrase_level_headline_separate` | Decider 1.2, alone | 0.83 | 0.26 | 3/60 | 14/21; 66.7% [45.4, 82.8] | 60/60 | 60/60 | 60/60 | 11 gained, 0 lost; p <0.001; **passes** |

How to read it:

- **Two of the 23 comparisons passed, both for Decider 1.2 asked alone.** With the phrase-level wording
  it acted on 13/21 labelled problems against 3/21; with the separate scope as well, 14/21. Both
  kept all 180 planted errors. Their p-values, <0.001 and <0.001, are below 0.05 divided by 23.
- **The same questions in batches found almost nothing.** Decider 1.2 in batches acted on at most
  1 of 21 labelled problems under any variant.
- **The phrase-level wording helped Jev, at a price.** Jev rose from 2/21 to 7/21 labelled problems
  (6 gained, 1 lost, p 0.062) and detected 39 planted reversed claims where it had detected
  50. It failed the screen on both counts.
- **Asking about the headline separately did not help with the production wording.** Labelled problems
  acted on moved from 2 to 3 for Jev and from 3 to 3 for Decider 1.2 alone.
- **The passing variants still missed 8 and 7 of the 21 labelled problems** at this count.

### Candidate models

Each candidate is compared with the model it would replace, asked the same way, at 3 of 60 allowed false
alarms.

| Variant | Candidate | Candidate acted on | Current model acted on | Gained | Lost | p | Planted errors, change (unsupported / strengthened / reversed) | Screen |
|---|---|---:|---:|---:|---:|---:|---|---|
| `production` | Liquid d1.3-ultra | 1/21 | 2/21 | 1 | 2 | 0.875 | -5 / +15 / +6 | does not pass |
| `production` | Decider 1.3 | 2/21 | 1/21 | 1 | 0 | 0.500 | +1 / -5 / +1 | does not pass |
| `phrase_level` | Liquid d1.3-ultra | 4/21 | 7/21 | 3 | 6 | 0.910 | +1 / +10 / +19 | does not pass |
| `phrase_level` | Decider 1.3 | 4/21 | 0/21 | 4 | 0 | 0.062 | -2 / -3 / -6 | does not pass |
| `headline_separate` | Liquid d1.3-ultra | 1/21 | 3/21 | 1 | 3 | 0.938 | +2 / +14 / +9 | does not pass |
| `headline_separate` | Decider 1.3 | 3/21 | 1/21 | 3 | 1 | 0.312 | +0 / -4 / +1 | does not pass |
| `phrase_level_headline_separate` | Liquid d1.3-ultra | 3/21 | 6/21 | 3 | 6 | 0.910 | +1 / +11 / +16 | does not pass |
| `phrase_level_headline_separate` | Decider 1.3 | 4/21 | 1/21 | 3 | 0 | 0.125 | +0 / -2 / -1 | does not pass |

- **Liquid d1.3-ultra** acted on 1 to 4 of 21 labelled problems across the variants, and Jev on 2 to
  7. Liquid detected 59 or 60 of 60 planted strengthened claims under every variant, the most
  of any reviewer asked in batches.
- **Decider 1.3** gained 1 to 4 labelled problems over Decider 1.2 in batches under each variant. It
  lost one under `headline_separate` and none under the other three. Its lowest p was 0.062, above the
  screen's 0.05.
- **Decider 1.3 was not asked one question per request**, which is how the passing combination was
  asked and how the daily confirmation asks.

### Decider 1.2 asked alone, at other operating points

| Variant | Allowed false alarms | Cutoff | Clean controls acted on | Labelled problems acted on | Unsupported | Strengthened | Reversed |
|---|---|---:|---:|---:|---:|---:|---:|
| `production` | 0 of 60 | 0.23 | 0/60 | 1/21; 4.8% [0.8, 22.7] | 60/60 | 58/60 | 60/60 |
| `production` | 3 of 60 | 0.13 | 3/60 | 3/21; 14.3% [5.0, 34.6] | 60/60 | 60/60 | 60/60 |
| `production` | 9 of 60 | 0.11 | 9/60 | 9/21; 42.9% [24.5, 63.5] | 60/60 | 60/60 | 60/60 |
| `production` | none: the daily 0.80 | 0.80 | 0/60 | 0/21; 0.0% [0.0, 15.5] | 56/60 | 40/60 | 58/60 |
| `phrase_level` | 0 of 60 | 0.27 | 0/60 | 8/21; 38.1% [20.8, 59.1] | 60/60 | 60/60 | 60/60 |
| `phrase_level` | 3 of 60 | 0.21 | 3/60 | 13/21; 61.9% [40.9, 79.2] | 60/60 | 60/60 | 60/60 |
| `phrase_level` | 9 of 60 | 0.19 | 9/60 | 13/21; 61.9% [40.9, 79.2] | 60/60 | 60/60 | 60/60 |
| `phrase_level` | none: the daily 0.80 | 0.80 | 0/60 | 1/21; 4.8% [0.8, 22.7] | 60/60 | 54/60 | 59/60 |
| `headline_separate` | 0 of 60 | 0.29 | 0/60 | 0/21; 0.0% [0.0, 15.5] | 60/60 | 59/60 | 60/60 |
| `headline_separate` | 3 of 60 | 0.21 | 3/60 | 3/21; 14.3% [5.0, 34.6] | 60/60 | 59/60 | 60/60 |
| `headline_separate` | 9 of 60 | 0.13 | 9/60 | 6/21; 28.6% [13.8, 50.0] | 60/60 | 60/60 | 60/60 |
| `headline_separate` | none: the daily 0.80 | 0.80 | 0/60 | 0/21; 0.0% [0.0, 15.5] | 59/60 | 42/60 | 60/60 |
| `phrase_level_headline_separate` | 0 of 60 | 0.36 | 0/60 | 6/21; 28.6% [13.8, 50.0] | 60/60 | 60/60 | 60/60 |
| `phrase_level_headline_separate` | 3 of 60 | 0.26 | 3/60 | 14/21; 66.7% [45.4, 82.8] | 60/60 | 60/60 | 60/60 |
| `phrase_level_headline_separate` | 9 of 60 | 0.19 | 9/60 | 15/21; 71.4% [50.0, 86.2] | 60/60 | 60/60 | 60/60 |
| `phrase_level_headline_separate` | none: the daily 0.80 | 0.80 | 0/60 | 0/21; 0.0% [0.0, 15.5] | 60/60 | 54/60 | 60/60 |

The passing cutoffs are near 0.2. At the daily service's 0.8 the phrase-level wording acted on
1/21 labelled problem and on 0/60 clean controls.

### The screen at other operating points

The protocol defines the screen at 3 allowed false alarms only. `analysis.json` also holds a
`passes_screen` value at 0 and at 9, computed the same way. It is true there for three comparisons
beyond the two above:

- the phrase-level wording asked of Decider 1.2 alone, at 0 (8 gained, 1 lost, p 0.020);
- the phrase-level wording with the separate scope, asked of Decider 1.2 alone, at 9 (7 gained, 1 lost, p 0.035);
- Decider 1.3 against Decider 1.2 in batches under `headline_separate`, at 9 (7 gained, 1 lost, p 0.035).

None of these is a protocol result, and no pass at 0 or 9 should be counted as one.

### At the daily cutoff of 0.8, with no tuning

These counts use no information from the clean controls. A separate-scope variant asks six questions an
item, which gives it more chances to cross a fixed cutoff.

| Variant | Reviewer | Clean controls acted on | Labelled problems acted on | Unsupported | Strengthened | Reversed |
|---|---|---:|---:|---:|---:|---:|
| `production` | Jev 1.14, batches | 2/60 | 1/21 | 51/60 | 43/60 | 46/60 |
| `production` | Liquid d1.3-ultra, batches | 0/60 | 0/21 | 37/60 | 52/60 | 50/60 |
| `production` | Decider 1.2, batches | 5/60 | 2/21 | 57/60 | 54/60 | 59/60 |
| `production` | Decider 1.3, batches | 6/60 | 3/21 | 60/60 | 50/60 | 58/60 |
| `production` | Decider 1.2, alone | 0/60 | 0/21 | 56/60 | 40/60 | 58/60 |
| `phrase_level` | Jev 1.14, batches | 11/60 | 10/21 | 59/60 | 56/60 | 54/60 |
| `phrase_level` | Liquid d1.3-ultra, batches | 0/60 | 2/21 | 38/60 | 54/60 | 51/60 |
| `phrase_level` | Decider 1.2, batches | 4/60 | 0/21 | 60/60 | 56/60 | 59/60 |
| `phrase_level` | Decider 1.3, batches | 13/60 | 12/21 | 60/60 | 58/60 | 59/60 |
| `phrase_level` | Decider 1.2, alone | 0/60 | 1/21 | 60/60 | 54/60 | 59/60 |
| `headline_separate` | Jev 1.14, batches | 3/60 | 3/21 | 51/60 | 45/60 | 51/60 |
| `headline_separate` | Liquid d1.3-ultra, batches | 0/60 | 0/21 | 45/60 | 56/60 | 56/60 |
| `headline_separate` | Decider 1.2, batches | 4/60 | 1/21 | 58/60 | 53/60 | 59/60 |
| `headline_separate` | Decider 1.3, batches | 6/60 | 5/21 | 60/60 | 53/60 | 60/60 |
| `headline_separate` | Decider 1.2, alone | 0/60 | 0/21 | 59/60 | 42/60 | 60/60 |
| `phrase_level_headline_separate` | Jev 1.14, batches | 11/60 | 10/21 | 59/60 | 58/60 | 53/60 |
| `phrase_level_headline_separate` | Liquid d1.3-ultra, batches | 1/60 | 1/21 | 52/60 | 57/60 | 55/60 |
| `phrase_level_headline_separate` | Decider 1.2, batches | 2/60 | 1/21 | 60/60 | 57/60 | 60/60 |
| `phrase_level_headline_separate` | Decider 1.3, batches | 9/60 | 7/21 | 60/60 | 58/60 | 59/60 |
| `phrase_level_headline_separate` | Decider 1.2, alone | 0/60 | 0/21 | 60/60 | 54/60 | 60/60 |

## The dry runs

Each reviewer first answered all 162 questions on the first study's three dry-run topics, which are
public. The dry runs showed two things about the candidate models:

- Liquid d1.3-ultra accepted requests that carry no user ID, although its listing says it requires them.
- For the free Decider 1.3 variant, OpenRouter returns the dated release name without the `:free`
  suffix. The client's served-model check refused the first attempt. The check now accepts the requested
  release with or without the requested variant and still refuses any other release or variant; the
  Decider 1.3 dry run was then repeated in full. Two single requests were also sent to that endpoint to
  find which check had refused the answer. None of this is in the measured scores.

Dry-run scores are not pooled with the measured runs and support no claim about any wording or model.

## What this changes in the reading of the second study

The second study concluded that neither reviewer detects the support problems people found. That held
for the production wording, and this study repeats it: with that wording no reviewer acted on more than
3 of 21 at 3 of 60 false alarms. It does not hold for every wording. Decider 1.2, asked about single words and
phrases one question at a time, ranks a labelled problem above a clean control with probability
0.80, against 0.67 with the production wording.

The daily service cannot use this as it stands, for two reasons:

- Decider sees only the checks Jev flags at 0.8, and the passing cutoffs are near 0.2.
- A confirmed flag leads to a [prose repair](../jev-review.md) that keeps the original headline unless
  the topic loses a source. A flag for a problem in a headline whose sources stay the same would
  therefore have no repair to trigger. This matters most for the two variants that ask about the
  headline alone.

This protocol authorizes no production change. A wording, model, cutoff, or request shape reaches the
daily service only through a separate reviewed commit that cites a confirming study.

## Evidence and reproduction

The in-tree bundle [`jev-question-wording-v1-evidence/`](jev-question-wording-v1-evidence/) holds
`analysis.json` (every variant's and reviewer's cutoffs, counts, separation, and comparisons at each
operating point), `summary.md` (the harness's table at the primary count), and `SHA256SUMS`.
`evaluator/tests/test_jev_question_wording.py` checks that the bundle matches its checksums, that the
analysis is bound to the committed protocol, fixture hash, and labels, and that the summary regenerates
from the analysis.

The evaluation fixture and the score files are private. Their hashes:

| File | SHA-256 |
|---|---|
| evaluation fixture | `4ea513be5433241f246b432809f23be8014035566f86ac8ace13b7ded5bef080` |
| measured scores, Jev 1.14, batches | `6eba65170146df371d2d6eb65230088ff6162da8290c7b317cdda695064f7a77` |
| measured scores, Liquid d1.3-ultra, batches | `adbc5aba753fb0c3cf10764603c9ef22b93b69183cc7305937bdb939e85d1e8d` |
| measured scores, Decider 1.2, batches | `08c80128a2079c4e0ddc8b83cdca79f8b098c52fceb2152bb77b9364f7a53957` |
| measured scores, Decider 1.3, batches | `124dcc665871598c2ab034c70912bde6306ba1d0d385241f02db0966d5174bf1` |
| measured scores, Decider 1.2, alone | `68d8a118820be29b80335553876e66fbef8574ce5ae2f045b9a86ff38517167e` |

With the private files in place, the analysis is regenerated without credentials or provider calls:

```bash
python3 -S -m evaluator.jev_question_wording analyze \
  --protocol evaluator/protocols/jev-question-wording-v1.json \
  --fixture .news-briefing/jev-sensitivity-v2/evaluation-fixture.json \
  --labels evaluator/fixtures/jev-sensitivity-v2-evaluation-labels.json \
  --scores-dir .news-briefing/jev-question-wording-v1/runs/measured \
  --output /tmp/jev-question-wording-v1-analysis.json
```

`python3 -S -m evaluator.jev_question_wording questions` prints all 18 question forms.

## Limitations

- **The wording was fitted to these problems.** The phrase-level questions were written by a model that
  had read the 21 labelled problems and the reviewers' reasons for them. The result shows the wording
  can find these problems. It does not show it finds problems in new briefings.
- **Each cutoff is read off the controls it is judged on.** The counts compare variants and reviewers
  fairly and overstate what any of them would do on new dates. No development set exists for the new
  wording.
- **The passing cutoffs sit in a narrow band.** For the phrase-level wording asked of Decider 1.2 alone,
  the cutoffs at 0, 3, and 9 allowed false alarms are 0.27, 0.21, and 0.19. A small shift in
  the model's scores would move many items across them.
- **There are 21 labelled problems and 60 clean controls.** The interval for 13/21 runs from
  40.9% to 79.2%.
- **The labels are one judgment of subtle prose, and the clean set is probably not clean.** Before the
  freeze, a second reviewer labeled 22 of the controls that had one label, without seeing
  the first. Both called all 11 labelled problems a problem, differing on the kind for one, and the
  second called 2 of 11 supported controls a problem. Three items await adjudication, and who the
  second reviewer was is not yet recorded. This analysis uses the October labels. A variant that acts
  on an unlabeled problem is charged a false alarm.
- **The harness cannot rerun this analysis with later labels.** The protocol says that if a later labels
  file is frozen, the analysis is run again on the same scores. The harness refuses that: it holds the
  labels file to the hash the protocol names, and it requires labels frozen before each run started.
  The protocol is frozen and keeps its sentence. An analysis with adjudicated labels needs a new
  protocol and is a separate result, by labels that were not frozen before the scores existed.
- **23 comparisons were made without correction.** The two that passed would survive a Bonferroni
  correction; the near misses would not.
- **Batches against single requests was reported, not screened.** The protocol lists it as a reported
  comparison with no pass rule. It was run for Decider 1.2 only.
- **Decider 1.3 ran on a free endpoint**, in batches only. A free variant can be withdrawn or
  rate-limited without notice.
- **The planted edits were written by a model and not reviewed by a person**, as in the second study,
  and its other limits on the evaluation set apply here: the topics are not independent, the prose is
  October's, and the evidence is private.
- **Provider behavior can change.** The served releases are recorded above.

## Claims boundary

This card may claim: for these items at the recorded served releases, each variant's and reviewer's
cutoff at each allowed number of false alarms; the counts of clean controls, labelled problems, and
planted errors acted on, with Wilson intervals; the separation figures; the paired comparisons and
which of them passed the pre-stated screen; the counts at the 0.8 cutoff; and what the dry runs showed
about the two candidate models' responses.

This card may not claim: that the phrase-level wording detects real support problems in other
briefings; that a cutoff near 0.2 would act on 3 of 60 clean controls on other dates; the daily review's
miss rate or false-alarm rate; that asking one question per request is better than batches for any model
other than Decider 1.2 on these items; that Liquid d1.3-ultra or Decider 1.3 is worse than the model it
was compared with in general, or that Decider 1.3 would not pass if asked one question per request; or
that any of this supports a change to the daily service without a confirming study on newly labeled
dates.
