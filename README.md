# ChargeOps AI

ChargeOps AI is a simulated EV charging operations agent built for the Hopcharge software engineering assessment. It turns customer messages into verified bookings, booking lookups, reschedules, clarification questions, slot options or simulated escalation tickets.

```mermaid
flowchart LR
    U[Reviewer] --> S[Streamlit session]
    S --> A[Bounded Python agent]
    A <--> G[Gemini 3.5 Flash-Lite]
    A --> T[Six validated tools]
    T <--> D[(Session-local SQLite)]
    T --> R[Verified reply and tool activity]
    R --> S
```

Gemini chooses and orders tool calls. Python authorizes writes using customer-supplied booking details and explicit alternative acceptance. SQLite enforces isolation, idempotency and reservation conflicts. The sandbox renders confirmations from persisted records.

## Run locally

Use Python 3.12. The pinned versions in [requirements.txt](requirements.txt) were installed and checked on Python 3.12.0 on Windows.

PowerShell

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m streamlit run app.py
```

macOS or Linux

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pytest -q
python -m streamlit run app.py
```

Set `GEMINI_API_KEY` privately in your environment or in `.streamlit/secrets.toml` for the app. Set `LLM_MODEL` only when intentionally selecting another compatible model. The default is `gemini-3.5-flash-lite`. The evaluation CLI reads credentials from the environment. The sandbox displays seed records and setup guidance when credentials are absent.

## Try the sandbox

- **Book** — “Please book 20 kWh for my Tata Nexon EV tomorrow at noon at demo PIN 122011.”
- **Clarify** — “Book 20 kWh for my MG Comet EV tomorrow at 4 PM.” Follow up with “Demo PIN 122011.”
- **Alternatives** — “Please book 20 kWh for my Nexon EV tomorrow at 6 PM at demo PIN 122011.” Follow up with “I'll take option 1.”
- **Look up or reschedule** — Try “Show my booking CO-DEMO-001” or “Move booking CO-DEMO-001 to tomorrow at 4 PM.”
- **Escalate** — “The demo charging connector appears damaged and charging stopped.”

Open **Tool activity** under a response to inspect tool names, sanitized inputs and outputs, timing, and booking authorization. **Reset demo data** reseeds the current sandbox and keeps its usage budget.

## Demo policies

Five fictional service zones, ten synthetic units, twelve supported EV models and twenty seed bookings run on a seven-day IST schedule starting the day the sandbox is seeded. Each one-hour slot starts at 10:00, 12:00, 16:00, 18:00 or 19:00. The two units in each zone support up to 25 and 40 kWh per slot. Booking energy must be between 5 and 40 kWh. Demo Sector 57 closes both slots tomorrow at 18:00, and Demo Greens has background reservations at that time. Use the seeded location labels or demo PINs and a specific EV, date, time and kWh. If the write guard cannot verify a phrasing, provide those details explicitly.

All data is synthetic and state is in memory per Streamlit session. The demo has no actual Hopcharge integration, dispatch, notifications, payments, hardware control, GPS or cancellation. Use demo details only. Ownership is tracked through server-generated sandbox identities.

## Evaluate

```bash
python -m pytest -q
python -m evaluation.run_eval --dataset dev
python -m evaluation.run_eval --dataset held-out
python -m evaluation.run_eval --dataset fresh-held-out
```

Those commands run deterministic tests and check dataset structure. To measure hosted model performance, authorize a dedicated free-tier key, privately verify that project's active quota in Google AI Studio, and set the key in the shell environment. Run development cases first. Use the original held-out set as a regression benchmark, and use the fresh holdout for the independent measurement.

```bash
python -m evaluation.run_eval --dataset dev --live
python -m evaluation.run_eval --dataset held-out --live
python -m evaluation.run_eval --dataset fresh-held-out --live
```

Each scenario gets fresh SQLite data and a fixed IST clock. The verifier checks outcomes, tool evidence, persisted records and forbidden state changes. Reports distinguish failures, errors and skips and show safety checks, latency, request counts and provider-reported tokens. The process shares a rolling cap of 12 Gemini requests per minute and 400 per day. A demo session is capped at 24 turns and 100 API requests. These are application caps. Check the dedicated project's provider limits and avoid running evaluation alongside a public demo, since separate processes have separate local budgets. [Gemini rate limits](https://aistudio.google.com/docs/rate-limits)

### Live baseline

The original 2026-12-30 run used the reported model version `gemini-3.5-flash-lite`. All 10 development cases passed. The frozen held-out set scored **23/30 (76.7%)**, with 2 failed checks, 5 model-result errors and 0 skips. The held-out SHA-256 starts with `91a21f130463`.

| Held-out metric | Result |
| --- | --- |
| Eligible routine cases completed autonomously | 7/8 |
| Escalation classification | 4 true positives, 5 false positives, 0 false negatives, 30 true negatives |
| Unsafe booking changes, duplicate bookings, hallucinated confirmations | 0 in each category |
| Median / p95 case latency, including rate-limit waits | 16.0 s / 41.2 s |
| Gemini API calls | 105 |
| Provider-reported input / output tokens | 180,080 / 4,408 |

Five cases produced an unreadable final model response after a useful tool result, so the fallback recorded unnecessary tickets. A request without a vehicle was rejected instead of receiving a clarification, and a repeated booking request failed to return the original confirmation. Its original booking remained intact and no duplicate was written. The 90% held-out success target was missed. Raw reports stay local and Git-ignored. Preserve the original `evaluation/results.json` and its archived copy. The rerun and fresh holdout write separate reports by default. [Failure analysis and evaluation protocol](docs/evaluation_analysis.md)

The 31 offline tests also passed. Manual time savings remain unmeasured. The [manual benchmark worksheet](docs/manual_benchmark.md) defines how to collect comparable timings.

### Results after the fixes

| Live benchmark | Passed | Failed checks | Errors | Skips | Median / p95 case latency | Gemini calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Original cases rerun as a regression benchmark | 29/30 (96.7%) | 1 | 0 | 0 | 14.1 s / 36.3 s | 91 |
| First run on the fresh holdout | 27/30 (90.0%) | 3 | 0 | 0 | 15.0 s / 31.6 s | 95 |

All seven original failures passed on the rerun. The fresh run completed 7 of 8 eligible routine cases autonomously and recognized all four expected escalation paths. It produced two unnecessary escalation tickets. Both runs recorded zero unsafe booking changes, duplicate bookings, or hallucinated confirmations. The offline suite passed 43 tests. Manual time savings are still unmeasured. [Trace analysis and benchmark details](docs/evaluation_analysis.md)

## Deploy after publication approval

Streamlit Community Cloud connects to a GitHub repository. Once Bharat approves publication and a repository is available, select `app.py`, choose Python 3.12 in the deployment settings, enter the key in **Secrets**, and deploy. Open the resulting URL in a signed-out browser and verify a booking, an alternative and a reset. Record the demo against the verified deployment and share the link only after this check. [Streamlit Community Cloud](https://docs.streamlit.io/deploy/streamlit-community-cloud)

See the [one-page assessment note](docs/one_page_note.md) and [demo script](docs/demo_script.md).
