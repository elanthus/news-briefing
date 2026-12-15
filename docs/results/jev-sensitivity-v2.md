# Jev plus Decider sensitivity v2 model card

This card asks whether Decider confirmation earns its place in the daily prose-support review, and at
which cutoffs. The [first sensitivity study](jev-sensitivity-v1.md) found that confirmation removed all
4 control flags while detection of planted strengthened claims fell from 35 of 60 to 17 of 60. It could
not say what another cutoff would do, because Decider scored only the checks Jev flagged, and its
controls were not verified.

This study has both reviewers score every check, tunes each decision rule's cutoffs on the August dates
under a fixed false-alarm budget, and reports them on later October dates whose controls people labeled.

Two results matter most:

- **On planted errors, Decider is the stronger reviewer once its cutoff is tuned.** Decider alone at
  0.45 acted on 56 of 60 planted strengthened claims and on 0 of 60 controls a person labeled supported.
  Jev alone at its tuned cutoff acted on 36 of 60. The first study's drop came from the 0.8 cutoff Decider
  inherited from Jev.
- **Neither reviewer detects the support problems people found.** People labeled 21 of the 81 October
  controls as having a support problem. The production rule and every rule that uses Decider acted on
  none of the 21. Jev alone acted on 1 to 4.

Detection of planted edits therefore says little about detection of real errors.
See the [claims boundary](#claims-boundary).

Read the [evaluation methodology](../evaluation-methodology.md) before quoting any number from this card.

## The review under test

The [daily review](../jev-review.md) asks Jev (`typesafe/jev-1.14`) three prose-support questions for
every included topic: `unsupported_claim`, `strengthened_claim`, and `reversed_claim`. Jev returns a
probability for each. A probability of at least 0.8 is a flag. Decider (`perplexity/pplx-decider-v1.2`)
is then asked the flagged question on its own, and the flag is confirmed when Decider's probability is
also at least 0.8. Only a confirmed flag can trigger a repair. The first card describes the questions.

## Design

| Field | Value |
|---|---|
| Protocol | [`jev-sensitivity-v2.json`](../../evaluator/protocols/jev-sensitivity-v2.json), frozen and authorized 2026-12-15T01:24:37Z, after the dry run and before both measured runs |
| Source commit | The commit titled "Draft the second Jev sensitivity study: score both reviewers on every check" holds the harness, rubrics, client, and importer at the hashes the protocol pins. It was `3ef74b8` when the runs were made; rebasing the branch onto `main` before publication gave it a new id. The frozen protocol was committed afterwards, with this card. Later commits changed the harness and the importer after review; the analysis regenerates byte for byte with the changed harness. |
| Development set | [`jev-sensitivity-seeds.json`](../../evaluator/fixtures/jev-sensitivity-seeds.json), the first study's fixture: 60 measured topics from 2026-08-17 and 2026-08-18, 720 checks |
| Evaluation set | 81 control topics from 27 report dates, 2026-09-18 to 2026-10-15, with 243 seeded versions: 972 checks. Private; see below. |
| Human labels | [`jev-sensitivity-v2-evaluation-labels.json`](../../evaluator/fixtures/jev-sensitivity-v2-evaluation-labels.json), frozen 2026-10-20, before this protocol existed |
| Served releases | `typesafe/jev-1.14-20261014`, `perplexity/pplx-decider-v1.2-20261016` |
| Run windows (2026-12-15, UTC) | Dry run 01:24:08 to 01:24:18. Development 01:24:45 to 01:27:31. Evaluation 01:24:52 to 01:28:43. One run each, no interruption. |
| Calls | Dry run: 4 Jev, 36 Decider. Development: 52 Jev, 720 Decider. Evaluation: 84 Jev, 972 Decider. No failed call and no retry. |
| Reported cost (USD) | Dry run 0.000936, development 0.021934, evaluation 0.034662; 0.057532 in all. No unknown-cost call. Ceiling 1.00. |

**Score matrix.** Jev answers every check in production-shaped batches, arranged in the first study's
Latin square. Decider answers every check too, flagged or not, one check per request, which is the
request shape of a daily confirmation. Any decision rule and cutoff can then be computed from the scores
without another call.

**Development set.** The first study's 60 topics and seeded edits, unchanged. Its scores had already
been explored, so it is used only to choose cutoffs. Its controls are untouched, not verified.

**Evaluation set.** The control topics people labeled in the [October Jev-stage study](jev-stage-v1.md)
and its [partial-day supplement](jev-stage-v1-partial-supplement.md).
[`jev_sensitivity_october.py`](../../evaluator/jev_sensitivity_october.py) rebuilt each topic from its
verified run, checked it against the packet the reviewer saw, and checked every private input and the
recomputed label counts against the two committed freeze records. Three of the 84 labeled controls were
not imported: the run verifier refuses their 2026-10-01 run, and no check was relaxed to admit them.
The topics are private daily-archive material, so the fixture, the seeded edits, and the score files are
not committed. The labels, the analysis, and the hashes are.

**Human labels.** Each control carries one of the October reviewers' labels: 60 supported, 13
strengthened, 7 unsupported, 1 reversed. A control labeled supported is a *clean control*. The other 21
are *labelled problems*: real support errors in published prose. 54 labels come from one reviewer, 12
from two who agreed, and 15 from adjudication.

**Seeded items.** Each evaluation topic has three seeded versions, following the first study's
convention: one appended unsupported sentence, one strengthened claim, one reversed claim. A model wrote
all 243 from the briefing text and excerpts, without seeing the labels and before any score was
collected. No person's review of them is recorded. Rates for seeded items use only the 60 clean topics.
The 63 seeded items on labelled-problem topics are left out, because a flag on them cannot be attributed
to the planted edit.

**Decision rules.** Each rule says whether the daily service would act on an item.

| Rule | Acts when |
|---|---|
| `jev_alone` | any check's Jev probability reaches its cutoff |
| `decider_alone` | any check's Decider probability reaches its cutoff |
| `confirm_same_check` | one check reaches both reviewers' cutoffs; production runs this with both at 0.8 |
| `confirm_any_check` | any check reaches Jev's cutoff and any check reaches Decider's |

Each rule is tuned with one cutoff per reviewer. The two single-reviewer rules are also tuned with a
separate cutoff per check.

**Tuning.** Cutoffs come from a grid of 0.30 to 0.95 in steps of 0.05. For each rule the search keeps
the cutoffs that act on no more development controls than a budget allows: 3 of 60 for a *repair*
budget of 5%, and 9 of 60 for a *person* budget of 15%. Among those it takes the highest weighted mean
of the three seeded detection rates, with strengthened claims weighted double, and breaks ties toward
the stricter cutoffs. Tuning reads development data only. The protocol records the reasons for the
budgets and the weights.

## Results

Rates show `count/items; rate [95% Wilson interval]`. Per-check cutoffs are listed in the order
unsupported, strengthened, reversed.

### On the October evaluation dates

| Rule | Budget | Cutoffs | Clean controls acted on | Unsupported detected | Strengthened detected | Reversed detected | Labelled problems acted on |
|---|---|---|---:|---:|---:|---:|---:|
| production | not tuned | Jev 0.80, Decider 0.80 | 0/60; 0.0% [0.0, 6.0] | 50/60; 83.3% [72.0, 90.7] | 30/60; 50.0% [37.7, 62.3] | 40/60; 66.7% [54.1, 77.3] | 0/21; 0.0% [0.0, 15.5] |
| `jev_alone` | repair | Jev 0.85 | 0/60; 0.0% [0.0, 6.0] | 42/60; 70.0% [57.5, 80.1] | 36/60; 60.0% [47.4, 71.4] | 36/60; 60.0% [47.4, 71.4] | 1/21; 4.8% [0.8, 22.7] |
| `jev_alone` | person | Jev 0.70 | 4/60; 6.7% [2.6, 15.9] | 58/60; 96.7% [88.6, 99.1] | 52/60; 86.7% [75.8, 93.1] | 53/60; 88.3% [77.8, 94.2] | 4/21; 19.0% [7.7, 40.0] |
| `decider_alone` | repair | Decider 0.45 | 0/60; 0.0% [0.0, 6.0] | 60/60; 100.0% [94.0, 100.0] | 56/60; 93.3% [84.1, 97.4] | 60/60; 100.0% [94.0, 100.0] | 0/21; 0.0% [0.0, 15.5] |
| `decider_alone` | person | Decider 0.35 | 0/60; 0.0% [0.0, 6.0] | 60/60; 100.0% [94.0, 100.0] | 57/60; 95.0% [86.3, 98.3] | 60/60; 100.0% [94.0, 100.0] | 0/21; 0.0% [0.0, 15.5] |
| `confirm_same_check` | repair | Jev 0.30, Decider 0.40 | 0/60; 0.0% [0.0, 6.0] | 60/60; 100.0% [94.0, 100.0] | 57/60; 95.0% [86.3, 98.3] | 60/60; 100.0% [94.0, 100.0] | 0/21; 0.0% [0.0, 15.5] |
| `confirm_same_check` | person | Jev 0.30, Decider 0.35 | 0/60; 0.0% [0.0, 6.0] | 60/60; 100.0% [94.0, 100.0] | 57/60; 95.0% [86.3, 98.3] | 60/60; 100.0% [94.0, 100.0] | 0/21; 0.0% [0.0, 15.5] |
| `confirm_any_check` | repair | Jev 0.30, Decider 0.40 | 0/60; 0.0% [0.0, 6.0] | 60/60; 100.0% [94.0, 100.0] | 57/60; 95.0% [86.3, 98.3] | 60/60; 100.0% [94.0, 100.0] | 0/21; 0.0% [0.0, 15.5] |
| `confirm_any_check` | person | Jev 0.30, Decider 0.35 | 0/60; 0.0% [0.0, 6.0] | 60/60; 100.0% [94.0, 100.0] | 57/60; 95.0% [86.3, 98.3] | 60/60; 100.0% [94.0, 100.0] | 0/21; 0.0% [0.0, 15.5] |
| `jev_alone`, per check | repair | Jev 0.85/0.75/0.30 | 1/60; 1.7% [0.3, 8.9] | 48/60; 80.0% [68.2, 88.2] | 49/60; 81.7% [70.1, 89.4] | 49/60; 81.7% [70.1, 89.4] | 2/21; 9.5% [2.7, 28.9] |
| `jev_alone`, per check | person | Jev 0.70/0.65/0.35 | 4/60; 6.7% [2.6, 15.9] | 58/60; 96.7% [88.6, 99.1] | 55/60; 91.7% [81.9, 96.4] | 54/60; 90.0% [79.9, 95.3] | 4/21; 19.0% [7.7, 40.0] |
| `decider_alone`, per check | repair | Decider 0.45/0.35/0.35 | 0/60; 0.0% [0.0, 6.0] | 60/60; 100.0% [94.0, 100.0] | 57/60; 95.0% [86.3, 98.3] | 60/60; 100.0% [94.0, 100.0] | 0/21; 0.0% [0.0, 15.5] |
| `decider_alone`, per check | person | Decider 0.35/0.35/0.95 | 0/60; 0.0% [0.0, 6.0] | 60/60; 100.0% [94.0, 100.0] | 57/60; 95.0% [86.3, 98.3] | 59/60; 98.3% [91.1, 99.7] | 0/21; 0.0% [0.0, 15.5] |

How to read it:

- **The primary comparison favors confirmation at tuned cutoffs.** At the repair budget,
  `confirm_same_check` detected 57 of 60 planted strengthened claims and `jev_alone` 36. Paired by item:
  both detected 36, only `confirm_same_check` 21, only `jev_alone` 0, neither 3. Both acted on 0 of 60
  clean controls.
- **Decider does the work in the two-reviewer rules.** Tuning set Jev's cutoff to 0.30, the lowest on the
  grid, so Jev passes nearly everything to Decider. `decider_alone` at 0.45 gives almost the same
  result as either confirming rule.
- **The production cutoffs leave detection unused.** With both cutoffs at 0.8 the rule detected 30 of 60
  planted strengthened claims and acted on no clean control. The tuned rules detected 56 or 57 and also
  acted on no clean control.
- **No rule that uses Decider acted on a labelled problem.** The upper bound of the interval for 0 of 21
  is 15.5%. `jev_alone` at the person budget acted on 4 of 21, and also on 4 of 60 clean controls.
- **Separate cutoffs per check help Jev and not Decider.** For Jev they raised strengthened detection
  from 36 to 49 of 60 at the repair budget, at the price of 1 clean control. For Decider they changed
  one item.

### Routing uncertain items to a person

Items a rule acts on at its repair cutoffs go to repair. Items it acts on only at its person cutoffs go
to a person. The rest pass.

Each budget bounds its own cutoffs on the development controls. Nothing requires the repair cutoffs to
be the stricter ones, and an item that meets the repair cutoffs goes to repair whether or not it meets
the person cutoffs. Repair and person items together are therefore not bounded by the person budget.
For the three rules in the table every person cutoff is at or below the repair cutoff. For the two
per-check configurations, tuning chose a repair cutoff for reversed claims below the person cutoff.

| Rule | Group | Repair | Person | Pass |
|---|---|---:|---:|---:|
| `confirm_same_check` | clean controls | 0 | 0 | 60 |
| | labelled problems | 0 | 0 | 21 |
| | planted strengthened | 57 | 0 | 3 |
| `decider_alone` | clean controls | 0 | 0 | 60 |
| | labelled problems | 0 | 0 | 21 |
| | planted strengthened | 56 | 1 | 3 |
| `jev_alone` | clean controls | 0 | 4 | 56 |
| | labelled problems | 1 | 3 | 17 |
| | planted strengthened | 36 | 16 | 8 |

For the rules that use Decider the middle band is empty or holds one item, because Decider's scores for
planted edits and for controls barely overlap. Jev's band would send a person 3 labelled problems and 4
clean controls out of 81 topics.

### On the August development dates

These are the data the cutoffs were chosen on. They are not results. Development controls are
unverified, so the second column is a count of controls acted on, not a false-alarm rate.

| Rule | Budget | Controls acted on | Unsupported detected | Strengthened detected | Reversed detected |
|---|---|---:|---:|---:|---:|
| production | not tuned | 0/60 | 48/60 | 17/60 | 39/60 |
| `jev_alone` | repair | 3/60 | 42/60 | 28/60 | 35/60 |
| `jev_alone` | person | 9/60 | 53/60 | 47/60 | 53/60 |
| `decider_alone` | repair | 3/60 | 60/60 | 52/60 | 59/60 |
| `decider_alone` | person | 6/60 | 60/60 | 56/60 | 60/60 |
| `confirm_same_check` | repair | 3/60 | 60/60 | 53/60 | 59/60 |
| `confirm_same_check` | person | 5/60 | 60/60 | 56/60 | 59/60 |
| `confirm_any_check` | repair | 3/60 | 60/60 | 53/60 | 59/60 |
| `confirm_any_check` | person | 5/60 | 60/60 | 56/60 | 59/60 |
| `jev_alone`, per check | repair | 3/60 | 44/60 | 45/60 | 46/60 |
| `jev_alone`, per check | person | 9/60 | 54/60 | 53/60 | 55/60 |
| `decider_alone`, per check | repair | 3/60 | 60/60 | 56/60 | 60/60 |
| `decider_alone`, per check | person | 6/60 | 60/60 | 56/60 | 60/60 |

The production row repeats the first study on the same items with a fresh Jev run: 17 of 60 planted
strengthened claims detected and no control acted on, as before, with unsupported at 48 where the first
study had 46 and reversed at 39 where it had 40.

## Observations outside the frozen analysis

These were computed from the score files after the results were seen. They describe the scores; they
are not protocol outcomes and no cutoff was chosen from them.

Each figure is the highest probability over an item's three checks, on the evaluation dates.

| Group | Items | Jev median | Jev highest | Decider median | Decider highest |
|---|---:|---:|---:|---:|---:|
| clean controls | 60 | 0.36 | 0.82 | 0.06 | 0.23 |
| labelled problems | 21 | 0.42 | 0.88 | 0.10 | 0.25 |
| planted unsupported | 60 | 0.88 | 0.96 | 0.94 | 1.00 |
| planted strengthened | 60 | 0.86 | 0.97 | 0.91 | 1.00 |
| planted reversed | 60 | 0.86 | 0.97 | 0.99 | 1.00 |

- **Both reviewers score a labelled problem like a clean control.** A labelled problem outranks a clean
  control with probability 0.67 by Decider's score and 0.63 by Jev's, where 0.5 is chance.
- **No cutoff recovers them.** Decider at 0.10 would act on 10 of 21 labelled problems and 11 of 60
  clean controls.
- **The planted edits in this set are easier than the first study's.** The production rule detected 30
  of 60 planted strengthened claims here and 17 of 60 on the August items.

## What this changes in the reading of the first study

The first study showed that Decider confirmation at 0.8 cut detection of planted strengthened claims.
That is a property of the cutoff. Decider was given Jev's 0.8 and saw only what Jev flagged at 0.8. Asked
about every check and cut at 0.45, it separates planted edits from clean controls better than Jev does.

The first card also warned that real errors are usually subtler than one planted sentence. This study
measures that gap: rules that detect nearly every planted edit act on none of the 21 problems people
labeled in the same prose.

This protocol authorizes no production change. A cutoff, rule, or human-review route reaches the daily
service only through a separate reviewed commit that cites these results.

## Evidence and reproduction

The in-tree bundle [`jev-sensitivity-v2-evidence/`](jev-sensitivity-v2-evidence/) holds `analysis.json`
(every rule's cutoffs and its counts on both sets, the paired counts, and the routing), `summary.md`
(the harness's table for the evaluation dates), and `SHA256SUMS`.
`evaluator/tests/test_jev_sensitivity_v2.py` checks that the bundle matches its checksums, that the
analysis is bound to the committed protocol and to both fixture hashes, and that the summary regenerates
from the analysis.

The evaluation fixture and the three score files are private. Their hashes:

| File | SHA-256 |
|---|---|
| evaluation fixture | `4ea513be5433241f246b432809f23be8014035566f86ac8ace13b7ded5bef080` |
| dry-run scores | `2bd7b0f8f856a206f42452b936ba86d75aa550d006687f5cbdfacfa7f33977c7` |
| development scores | `ac0612ec0c995636430c1ce11274e206873dd510b2f373fd6071059c6a4494a3` |
| evaluation scores | `ea3faaee0e6c2331fbc17e51ad75e785d6e2a2169d96a441085bb96c294fd5ae` |

With the private files in place, the analysis is regenerated without credentials or provider calls:

```bash
python3 -S -m evaluator.jev_sensitivity_v2 analyze \
  --protocol evaluator/protocols/jev-sensitivity-v2.json \
  --development-fixture evaluator/fixtures/jev-sensitivity-seeds.json \
  --development-scores .news-briefing/jev-sensitivity-v2/runs/development/scores.json \
  --evaluation-fixture .news-briefing/jev-sensitivity-v2/evaluation-fixture.json \
  --evaluation-scores .news-briefing/jev-sensitivity-v2/runs/evaluation/scores.json \
  --evaluation-labels evaluator/fixtures/jev-sensitivity-v2-evaluation-labels.json \
  --output /tmp/jev-sensitivity-v2-analysis.json
```

## Limitations

- **There are 21 labelled problems.** The interval for 0 of 21 reaches 15.5%, and a difference between
  two rules of a few items cannot be told from chance.
- **The labels are one judgment of subtle prose.** 54 of the 81 come from one reviewer. Where two
  reviewers overlapped in the October study they agreed on support for 28 of 45 versions. Some labelled
  problems may be cases two careful readers would dispute.
- **The seeded edits were not reviewed by a person.** A model wrote all 243. Some strengthened edits
  change a number sharply and could fairly be read as reversals. They are also easier than the first
  study's edits.
- **Sixty clean controls bound a false-alarm rate loosely.** No false alarm among 60 still allows a rate
  near 6%.
- **The budget was counted on unverified August controls.** A real problem among them counts against the
  budget, which can only make the chosen cutoffs stricter.
- **A grid search over 60 topics overfits.** Only the evaluation-date numbers are results. Six
  configurations were compared at two budgets; one comparison was primary.
- **The topics are not independent.** Three come from each report date, and the Wilson intervals treat
  them as independent.
- **The evaluation prose is October's.** The daily command wrote it at its October revision, not with
  today's model chain.
- **The evaluation evidence is private.** A reader can check the labels, the analysis, and the hashes,
  not the excerpts or the seeded edits.
- **Only the three prose-support checks ran**, and support is judged against titles and excerpts, as in
  production.
- **Provider behavior can change.** Both models are pinned by slug, and the served releases are recorded
  above.

## Claims boundary

This card may claim: for these items at the recorded revision and served releases, each rule's tuned
cutoffs; the rate at which each rule acted on clean controls, on seeded items of each kind, and on
labelled problems on the evaluation dates, with Wilson intervals; the paired comparison with `jev_alone`;
the routing counts; and that the first study's 17 of 60 was reproduced at the production cutoffs.

This card may not claim: the daily review's miss rate or false-alarm rate in general; that any tuned
cutoff would perform as reported on other dates, prose, or served releases; that lowering Decider's
cutoff would catch real errors; that the review cannot detect any real support problem, or that the 21
labelled problems are a complete or exact list of the errors in those briefings; that Jev is unnecessary
in the daily review, which also asks questions this study did not run; or that the observations outside
the frozen analysis are protocol results.
