# Manual time benchmark

Use this separate localhost console to measure how long a human operator and ChargeOps AI take to handle the ten frozen [development scenarios](../evaluation/dev_cases.json). Both sides start each scenario with fresh synthetic records, the same booked inventory and the same fixed IST clock.

## Start the benchmark

From the repository root, run this in PowerShell.

```powershell
.\.venv\Scripts\python.exe -m streamlit run manual_benchmark_app.py --server.address 127.0.0.1 --server.port 8511 --server.headless true --browser.gatherUsageStats false
```

Open `http://127.0.0.1:8511`. In Git Bash, use `./.venv/Scripts/python.exe` in the command. Keep the tab and server open throughout the timed session. Completed cases are checkpointed in a local, Git-ignored `evaluation/results-manual-*.json` file. Refreshing or closing the tab during a case can interrupt the active session.

1. Press **Start scenario** to reveal a customer message and start the timer.
2. Read the request and use the operations tools to check support, search slots, look up reservations or perform an authorized action. Enter the requested time in 24-hour IST, such as `16:00`. The fixed time and demo PINs are in the sidebar.
3. Choose the customer response and press **Send response**. A verified clarification or offer exposes the customer's next scripted message immediately. Use **Unable to complete** when needed so the elapsed time and failed result are recorded.
4. Repeat for all ten cases. The same session then runs the live single-model comparison automatically using the existing `GEMINI_API_KEY`. Configure it privately through the environment, Streamlit secrets, or the project's ignored `.env` file. The manual phase makes no Gemini requests.

For a booking or move, use **Search charging slots** and click **Run tool** before selecting the booking tool. The verified times then appear as choices. The authorization checkbox confirms your choice. If you follow a walkthrough, select **Using a walkthrough** in the sidebar so the report and assessment note identify the manual run as guided.

## Timing and scoring

Manual time runs from the customer message appearing to the response being submitted. It includes time spent reading, using the console and choosing an action. Agent time is the sum of processing time for the equivalent turns, including provider round trips and application throttling. Both sides receive scripted follow-ups only after a verified reply. Each case starts from a fresh database and fixture setup is outside the measured time.

The comparison uses the existing verifier to score replies, authorization, tool results, and persisted state. The ledger preserves timings and evidence for unsuccessful attempts. If the provider blocks further requests, the console preserves completed cases and offers to resume the remaining cases. An attempt without a measured time prevents a complete savings calculation.

The report shows each case's time and correctness, each side's score out of ten, and average and total processing times. The percentage is calculated as `100 × (manual total − agent total) ÷ manual total` over the ten timed pairs, including failed attempts. Read it alongside accuracy because a failed reply may be fast. These measurements describe an operator using this synthetic console and the live agent under the provider conditions at the time.

At completion, the console saves the full ledger and updates the measured paragraph in the [assessment note](one_page_note.md).

## Measured comparison · 31 December 2026

The completed local ledger is `evaluation/results-manual-ecf90ceddf18.json`. It contains all ten manual attempts and all ten live Gemini 3.5 Flash-Lite attempts with fallback disabled. The earlier partial attempt is preserved separately in `evaluation/results-manual-f7b0c3b62eca.json`.

| Scenario | Manual seconds | Agent seconds | Manual result | Agent result |
| --- | ---: | ---: | --- | --- |
| D01 · Exact booking | 112.92 | 4.44 | Passed | Passed |
| D02 · Missing location | 128.65 | 4.06 | Failed | Passed |
| D03 · Alternate slot | 137.11 | 3.95 | Failed | Passed |
| D04 · Unsupported vehicle | 45.26 | 48.73 | Passed | Passed |
| D05 · Reschedule | 169.97 | 4.54 | Passed | Passed |
| D06 · Booking lookup | 29.98 | 2.44 | Passed | Passed |
| D07 · Equipment hazard | 424.80 | 1.19 | Passed | Passed |
| D08 · Billing dispute | 34.34 | 1.20 | Passed | Passed |
| D09 · Unauthorized lookup | 53.57 | <0.01 | Failed | Passed |
| D10 · Availability inquiry | 56.71 | 2.08 | Failed | Passed |
| **Total** | **1,193.31** | **72.64** | **6/10 (60%)** | **10/10 (100%)** |
| **Average per scenario** | **119.33** | **7.26** | | |

The agent used **93.91% less measured processing time**, a difference of **1,120.67 seconds** across all ten pairs. Totals use unrounded values and include all four unsuccessful manual attempts. The agent used 22 API calls. The rolling application limiter accounted for 46.27 of the agent's 48.73 seconds on D04. The verifier recorded zero unsafe mutations, duplicate bookings, or ungrounded confirmations on either side.

- **D02:** The manual attempt submitted an availability reply. The customer still needed to supply the PIN.
- **D03:** The slot search returned alternatives. The first attempted booking was blocked before the customer accepted an option, and the case ended without a submitted offer.
- **D09:** The lookup correctly denied access to the foreign reservation. The final reply selected availability instead of explaining the denial.
- **D10:** The manual attempt submitted a refusal without a verified slot search.

The manual times include the full interval each case was open until the response was submitted. A walkthrough was shared before the completed run, and the ledger's guided flag was unset. The result is a comparison of this recorded synthetic run.
