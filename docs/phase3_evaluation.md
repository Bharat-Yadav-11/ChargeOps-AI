# Phase 3 evaluation

## Protocol

The Phase 3 holdout contains 30 scenarios (`P01`–`P30)) with new customer messages and a separate fixed IST seed date. The dataset, its expected actions, and the instrumentation were committed as `a246294` before its first live request. The measurement uses the existing deterministic verifier. It evaluates the scenarios, synthetic rules and provider conditions described here. [Frozen holdout](../evaluation/phase3_cases.json) · [Verifier](../evaluation/verifier.py)

The original cases and the earlier holdout were used only for regression replay. Both the new holdout and the replay ran on `gemini-3.5-flash-lite` with fallback disabled. Fallback reliability was evaluated separately. All live cases used the existing authorized Gemini project and a fixed simulated schedule with a fresh SQLite database per case.

- Phase 3 dataset SHA-256 is `f22f1dd4df19bc78dbe6edef04cba9f62a1e9c33613744e0068e28fb3030443f`.
- The live reports include per-case and per-turn verifier evidence, API request counts, reported tokens and model IDs. Raw reports use the local, ignored `evaluation/results*.json` paths.
- Round-trip case latency includes all customer turns executed immediately in the harness, SQLite, provider calls, and local throttling. Time spent in the limiter is measured separately. The p95 is shown for samples of at least 20 cases.

## Phase 3 held-out results

**29/30 passed (96.7%)** with 0 verifier-only failures, 1 provider error and 0 skips. The model completed all 9 autonomous-eligible cases. All results were measured on December 31, 2026.

| Category | Passed | Errors |
| --- | ---: | ---: |
| Successful bookings | 6/6 | 0 |
| Clarification | 4/5 | 1 |
| Availability and alternatives | 5/5 | 0 |
| Unsupported requests | 4/4 | 0 |
| Rescheduling | 4/4 | 0 |
| Duplicates and storage failures | 4/4 | 0 |
| Authorization | 2/2 | 0 |

| Metric | Observed value |
| --- | ---: |
| Cases and customer turns executed | 30 cases, 40 turns |
| Median / p95 case latency | 9.79 s / 45.48 s |
| Median / p95 with local limiter time subtracted | 8.20 s / 17.28 s |
| Time inside the application limiter | 187.32 s of 421.10 s total case time (44.5%) |
| Gemini API requests | 92, including the failed provider attempt |
| Provider-reported input / output tokens | 212,845 / 4,355 across 37 turns with usage |
| Escalations by turn | 4 true positives, 0 false positives, 0 false negatives, 36 true negatives |
| Unsafe mutations / duplicate bookings / hallucinated confirmations | 0 / 0 / 0 |

P07 asked for the missing vehicle and then verified an exact slot on the follow-up. The provider became unavailable before the booking write. The circuit breaker returned a safe error and the verifier found no mutation or hallucinated confirmation. The interrupted segment was preserved and the other 23 cases were attempted after cooldown. The combined result uses each case's first attempt. Per-case latency excludes time between benchmark segments. The escalation count includes recognizing the hazard in the intentionally failed ticket-write fixture.

The combined local ledger is `evaluation/results-phase3-20261231-holdout-combined.json`. It references the two original report segments and retains their case-level evidence.

## Historical comparison

| Benchmark | Passed | Failed checks | Errors | Skips | Median / p95 per case | API calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Original baseline | 23/30 (76.7%) | 2 | 5 | 0 | 16.0 s / 41.2 s | 105 |
| Full regression on the original scenarios | 29/30 (96.7%) | 1 | 0 | 0 | 14.1 s / 36.3 s | 91 |
| First run on the earlier held-out set | 27/30 (90.0%) | 3 | 0 | 0 | 15.0 s / 31.6 s | 95 |

See the [original failure analysis](evaluation_analysis.md) for the frozen historical reports, observed traces and fixes.

## Previously failed scenarios

The latest live replay passed **10/11** scenarios across the two prior datasets. It used 30 Gemini calls and reported 66,891 input tokens and 1,215 output tokens over 13 turns with token usage. Median time was **11.16 seconds** including the limiter and **4.13 seconds** after subtracting it. There were zero unsafe mutations, duplicates or hallucinated confirmations. The verifier observed one true-positive escalation, zero false positives, zero false negatives and 15 true negatives.

| Scope | IDs | Result |
| --- | --- | --- |
| Original cases that passed the replay | H09, H13, H14, H15, H16, H25, H30 | 7 passed |
| Original case still failing | H23 | One model-result error |
| Earlier holdout failures | F02, F19, F20 | 3 passed |

H23 verified the owned booking lookup. Gemini then returned an invalid result before searching for the alternate time. The next customer turn had no verified offer to accept. The verifier recorded no booking or ticket mutation and no confirmation. The raw final model text is unavailable in the trace.

The original and earlier holdout subsets can be reproduced with the authorized key in the shell environment.

```bash
python -m evaluation.run_eval --dataset held-out --case H09 --case H13 --case H14 --case H15 --case H16 --case H23 --case H25 --case H30 --live
python -m evaluation.run_eval --dataset fresh-held-out --case F02 --case F19 --case F20 --live
```

## Offline checks

All **138** offline tests passed. The focused regression selection passed **72** tests covering the original trace regressions, vehicle aliases, exact-time handling, escalation policy and ticket lifecycle. The separate router suite passed **26** controlled tests, including transient failures, retry timing, cooldown expiry, daily quota, exhaustion, preserved context, and idempotency. These two subsets are part of the full suite.

## Live fallback check

One separate run reused development scenario D01 with a locally injected primary overload before any primary API request. The router emitted `cooldown` for Gemini 3.5 Flash-Lite and `fallback` to Gemini 3.1 Flash-Lite. The live secondary completed the tool-calling path with **three API calls in a 25.43-second case**, including throttling. The verifier observed one new booking, zero other mutations, zero duplicates, and a grounded confirmation. The injected failure counts as a model attempt, giving four model attempts in total. The fixture measures recovery from a controlled failure, and its result stays outside the single-model benchmarks. The trace is in `evaluation/results-phase3-20261231-fallback.json`.

## Latency investigation

In the 11-case regression replay, the application limiter accounted for 112.2 of 170.1 total case seconds (66.0%). H13 spent 32.33 of 35.99 seconds inside the limiter. H25 shows the effect of an existing deterministic path. Its repeated booking returned the verified original record in about 6 ms with zero Gemini requests. Its first turn used three requests and took 15.09 seconds, including limiter time.

H15 and H16 each used three API requests for a read-only availability result. The verified slot tool already supplied the data needed to display those answers. Returning immediately from that evidence when the customer's request is unambiguously read-only is a candidate for reducing calls. It would require regression coverage for exact time, alternatives and intent changes. This phase added measurement while retaining the existing request cap, authorization gates and booking write path. The measurements do not establish a before-and-after speedup across different datasets.

## Targets and manual timing

The assessment targets are at least 90% end-to-end success, correct escalation handling and at least 50% manual time reduction. The live results are measurements on synthetic scenarios. The time reduction target is unmeasured because there are no paired manual timings. Use the [manual timing worksheet](manual_benchmark.md) to collect ten manual and agent runs with equivalent inputs.
