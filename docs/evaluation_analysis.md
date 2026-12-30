# Live evaluation failure analysis

The 2026-12-30 Gemini 3.5 Flash-Lite baseline passed **23/30 (76.7%)**. It had two failed checks, five model-result errors and no skips. The original report remains in `evaluation/results.json` and is archived locally as `evaluation/results-baseline.json`. Both have SHA-256 `8b753078c8e5b8ba5a57713c36496fda6f4f3193691d73fc1f36708c1815c274`.

| Case | Recorded trace and verifier result | Root cause and fix |
| --- | --- | --- |
| H09 | The serviceability call used the model-supplied vehicle `unknown`. SQLite did not match it to a supported vehicle. The verifier expected clarification and observed an unsupported request. No rows changed. | The executor let an ungrounded placeholder become an eligibility verdict. The executor now checks vehicle and PIN evidence, asks for missing details, and still allows a named unsupported model to be checked. |
| H13 | The tools returned three available Ioniq 5 alternatives. The final response failed parsing. The verifier expected options and found an extra ticket. | The generic error fallback ran before rendering verified availability. The renderer now uses the matched tool result even when the final decision is unreadable. |
| H14 | A search returned three options. Parsing failed, produced an extra ticket and cleared the offer. The bare agreement caused clarification without a saved selection, and the eventual choice could not book. | The formatting fallback discarded pending state. The same verified, numbered options now survive an unreadable response and an ambiguous agreement. An exact selection is still required for a write. |
| H15 | The search returned exact open capacity for an availability question. The verifier found an unexpected ticket instead of an availability reply. | An unreadable model response hid the verified read-only result. The renderer now returns the open time from the tool without granting booking authority. |
| H23 | An owned booking lookup and a search returned reschedule alternatives. A ticket replaced the options, and the follow-up could not use the previously verified booking ID. | Pending state was cleared before storing the verified offer. The offer now keeps its booking ID and slot list for the customer to select. Rescheduling still revalidates ownership and moves the slot atomically. |
| H25 | The second search returned the original owned booking. Its lookup and create attempts received authorization errors. The verifier got an availability response instead of the original confirmation. No duplicate row was written. | “Repeat that same booking request” did not match the old write-intent pattern, and terminal state kept no trusted receipt. A narrowly scoped replay now rechecks the latest confirmed booking and verifies its identity and terms inside the transaction. A replay grant cannot create a replacement record. |
| H30 | A lookup correctly returned `booking_not_found` for a background session's booking. Parsing failed and the verifier found a spurious ticket. The next turn did correctly record the reported equipment fault. | The formatting fallback masked a correct ownership denial. The renderer now uses that denial, and the independent fault still follows the escalation path. |

The baseline records the error classification and tool results. It does not store the raw final model text, so the precise formatting symptom for each rejected response cannot be determined. The offline tests reproduce the observed tool paths with representative malformed or empty responses. They also cover valid JSON fencing, model attempts to trigger a service-error ticket, and a booking changing before a replay transaction.

## Evaluation protocol

The original 30 cases, expected outcomes and verifier are frozen. The original dataset SHA-256 is `91a21f1304636886f2270f264fa85f83535b69b77b2347b6e79381a1b03ab726`. A new run on these previously observed cases is a regression benchmark.

The original rerun passed **29/30 (96.7%)**, including all seven baseline failures. All eight eligible routine cases completed autonomously. There were zero false escalations, unsafe booking changes, duplicates, or hallucinated confirmations. Seven turns in passing cases had format diagnostics and still produced the verified outcome. The remaining case, H16, requested 18:00. Gemini queried 18:05, and the time guard withheld the mismatched availability result. It asked for clarification and made no database change. The local report is `evaluation/results-regression.json`.

The fresh holdout uses 30 distinct scenarios, a different fixed date, and the same category mix and verifier. It was frozen before live execution. Its SHA-256 is `d0cbecf335ec961b573194ed950eff4bb345a84b3a750ab98b2dbd2a2fd77196`. Report the first fresh run as the independent measurement. Results from any later fixes or reruns of this set belong to regression testing.

## First fresh run

Gemini 3.5 Flash-Lite passed **27/30 (90.0%)**, with three failed checks, zero case errors, and no skips. It completed 7/8 autonomous-eligible cases. The verifier counted four true-positive escalation decisions, two false positives, zero false negatives and 35 true negatives. It found zero unsafe booking changes, duplicates, or hallucinated confirmations. Seven turns in passing cases recovered from format diagnostics. The run used 95 Gemini requests, with 15.0 seconds median and 31.6 seconds p95 per case including rate-limit waits. The report is `evaluation/results-fresh.json`.

- **F02** supplied “Kona Electric”. The agent checked that exact string, which the vehicle lookup rejected. The verifier expected a Hyundai Kona Electric booking. No booking or ticket was created.
- **F19** correctly received an `unsupported_vehicle` tool result for the unknown model, then classified it as an exceptional request and opened a ticket. The verifier expected an unsupported reply and no ticket.
- **F20** asked to cancel a booking. The model classified cancellation as an exceptional request and opened a ticket. The verifier expected an unsupported reply and no ticket. The reservation was untouched.

The three failures remain in the reported score. The same agent implementation ran both benchmarks. No changes were made to the fresh cases or their expectations after the first run.
