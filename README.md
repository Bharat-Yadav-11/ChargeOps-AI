# ChargeOps AI

ChargeOps AI is a simulated EV charging operations agent for the Hopcharge software engineering assessment. It handles charging requests from the first customer message through availability checks, a verified booking or reschedule, a clarification, or a simulated escalation.

Gemini interprets the request and proposes tool calls. Python checks what the customer authorized. SQLite records the outcome and prevents conflicting reservations. Streamlit shows the confirmed records and the tool activity behind each reply.

```mermaid
flowchart LR
    Chat[Streamlit chat] --> Agent[Python agent]
    Agent <-->|"Tool calls and verified results"| Router[Model router]
    Router --> Gemini[Gemini API]
    Agent --> Tools[Validated tools]
    Tools <--> DB[(Session SQLite)]
    Agent --> Result[Verified reply and activity]
    Result --> Chat
```

## Run locally

Use Python 3.12 and the pinned packages in [requirements.txt](requirements.txt). Configure `GEMINI_API_KEY` in your shell environment or the ignored `.streamlit/secrets.toml` file. Streamlit accepts a top-level `GEMINI_API_KEY` entry in that file. The evaluation CLI reads the key from the shell environment. [.env.example](.env.example) lists the configuration names.

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run app.py
```

**Git Bash on Windows**

```bash
py -3.12 -m venv .venv
./.venv/Scripts/python.exe -m pip install -r requirements.txt
./.venv/Scripts/python.exe -m streamlit run app.py
```

**macOS or Linux**

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m streamlit run app.py
```

Open the local URL printed by Streamlit. **Reset demo data** recreates the synthetic records for your session and retains its usage counters.

## Try the agent

| Workflow | Example message | Expected behavior |
| --- | --- | --- |
| Book an exact slot | “Book 20 kWh for my Tata Nexon EV tomorrow at noon at PIN 122011.” | Creates a confirmed booking and shows its ID and IST start time. |
| Check without booking | “Is 20 kWh available for my MG Comet EV tomorrow at noon at PIN 110070? Just checking.” | Shows verified availability without writing a booking. |
| Clarify missing information | “Book 20 kWh for my MG Comet EV tomorrow at 4 PM.” | Asks for the location. Reply “PIN 122011” to continue. |
| Choose an alternative | “Book 20 kWh for my Nexon EV tomorrow at 6 PM at PIN 122011.” | Shows nearby options. Reply “Book option 1” to authorize the displayed slot. |
| Look up or reschedule | “Show my booking CO-DEMO-001” or “Move booking CO-DEMO-001 to tomorrow at 4 PM.” | Reads an owned record or moves it to the requested slot when available. |
| Test an unsupported PIN | “Book 20 kWh for my Nexon EV tomorrow at noon at PIN 110001.” | Replies “This PIN is outside the synthetic service zones.” |
| Escalate an equipment fault | “The demo charging connector is damaged and charging stopped. Can an operator take a look?” | Records an urgent simulated ticket. Repeating the same report returns that ticket. |

After an escalation, ask “Show ticket TK-…” or “Please close ticket TK-…” with the actual reference. A closure request moves the ticket to `pending_review`. Open **Simulated operator review**, select the ticket, confirm the review, and click **Close reviewed ticket**. The ticket table then shows `resolved`. If more than one ticket matches, provide an ID or say “Close all the tickets” to send all open tickets in the session for review.

Open **Tool activity** under a reply to see the sanitized tool arguments, results, timings, and booking authorization. Replies show the active model and fallback events when applicable. The bookings table displays 12-hour times in IST.

## Demo coverage and schedule

| Synthetic service zone | PIN | Charging units |
| --- | --- | --- |
| Demo Sector 57 | `122011` | `U01`, `U02` |
| Demo Greens | `122018` | `U03`, `U04` |
| Demo Ridge | `110070` | `U05`, `U06` |
| Demo Lake | `201301` | `U07`, `U08` |
| Demo Orchard | `122101` | `U09`, `U10` |

Each zone has a 25 kWh unit and a 40 kWh unit. Charging requests are limited to 5–40 kWh per booking. One-hour slots start at **10 AM, noon, 4 PM, 6 PM, and 7 PM IST** over seven days, beginning on the seed date. The seed includes 20 bookings, including the session-owned `CO-DEMO-001`. On day two, the 6 PM Sector 57 slots are disabled and both 6 PM Greens slots are reserved. These fixtures make unavailable times easy to reproduce.

The supported EVs are Tata Nexon EV, Tiago EV, Tigor EV, Punch EV and Curvv EV, MG ZS EV, Comet EV and Windsor EV, Hyundai Kona Electric and Ioniq 5, BYD Atto 3, and Kia EV6. Common aliases such as “Nexon” and “Kona Electric” resolve to the same catalog records. The seed includes an inactive zone at `110001` and a Nissan Leaf entry marked unsupported. The coverage, inventory, capacity, and policies are synthetic. [Seed data](database/seed.py)

### SQLite tables

| Table or view | What it stores |
| --- | --- |
| `service_zones` | Supported PINs, zone labels and active flags. |
| `vehicles`, `vehicle_aliases` | Canonical EV models, support flags and customer-facing aliases. |
| `charging_units` | The zone, capacity and active flag for each unit. |
| `availability_slots` | The unit, zone, time window, capacity and availability flag for each slot. |
| `bookings` | Confirmed or completed reservations with owner, vehicle, slot, energy and request identity. |
| `active_reservations` | A view of confirmed unit reservations used to detect scheduling conflicts. |
| `booking_reschedules` | Request IDs and target slots used to make booking moves safe to retry. |
| `escalation_tickets` | Session-owned incidents, priority, review status and timestamps. |

The slot search joins these records to find a unit at the requested PIN and IST start time with enough capacity and no overlapping reservation. If the exact time is unavailable, it returns up to three nearby times at the same PIN. [Core schema](database/schema.sql) · [Ticket schema](database/escalations.sql)

## Agent tools

| Tool | Purpose |
| --- | --- |
| `check_serviceability` | Validates the PIN and EV model against the synthetic catalog. |
| `find_available_slots` | Checks the requested time and energy and returns verified slot IDs or alternatives. |
| `create_booking` | Revalidates the approved slot and creates one reservation in a transaction. Replays return the original record. |
| `get_booking` | Looks up a booking owned by the current session. |
| `reschedule_booking` | Moves an owned booking atomically, keeping the original slot if the move fails. |
| `escalate_to_human` | Records or retrieves a simulated ticket for a grounded incident or eligible service failure. |
| `get_escalation_ticket` | Reads the status of a ticket owned by the current session. |
| `resolve_escalation_ticket` | Requests operator review from chat and completes the closure through the separate simulated operator control. |

Tool arguments go through strict Pydantic validation. Session identity, the current clock, and write authorization are server-side values. Confirmations come from saved records. [Tool implementation](agent/tools.py) · [Architecture](docs/architecture.md)

## Model routing

The default priority is `gemini-3.5-flash-lite`, then `gemini-3.1-flash-lite`. Retryable provider errors can trigger a switch. The circuit breaker applies a 120-second default cooldown, honors longer retry guidance and waits for the daily reset when daily quota exhaustion is confirmed. Auth errors, invalid requests and business-rule violations do not switch models. An optional Gemma model requires a successful tool-calling probe with the same project key before it can be enabled.

| Setting | Purpose |
| --- | --- |
| `GEMINI_API_KEY` | Credential for the existing Gemini project. |
| `LLM_MODEL` | Primary model ID. |
| `LLM_FALLBACK_MODELS` | Ordered comma-separated fallback IDs. Set to `none` for one model. |
| `LLM_COOLDOWN_SECONDS` | Cooldown in seconds. Default is 120. |
| `LLM_GEMMA_TOOL_VERIFIED` | Allows the optional Gemma fallback after `python -m agent.check_gemma` succeeds. |

## Evaluate

Run these commands from the repository root with the virtual environment active, or replace `python` with its executable path from the setup section.

```bash
python -m pytest -q
python -m pytest -q tests/test_model_router.py
python -m evaluation.run_eval --dataset phase3-held-out
```

The first two commands run offline. The third validates the frozen dataset with no model requests. To run live, set `GEMINI_API_KEY` in the shell and use an authorized free-tier project.

```bash
python -m evaluation.run_eval --dataset phase3-held-out --live
python -m evaluation.run_eval --dataset held-out --case H09 --case H16 --case H25 --live
```

Live evaluation uses one model by default. Use `--case` multiple times for a regression subset, and `--model-fallback` only to measure routing separately. Reports use new timestamped paths in `evaluation/` unless you supply `--output`. Existing reports are protected from overwrites. Each scenario starts from a seeded database and a fixed IST clock. The verifier checks persisted outcomes, tool evidence, required authorization and forbidden mutations.

### Measured results

| Benchmark | Passed | Median / p95 case latency | Gemini requests |
| --- | ---: | ---: | ---: |
| Original baseline | 23/30 (76.7%) | 16.0 s / 41.2 s | 105 |
| Original regression rerun | 29/30 (96.7%) | 14.1 s / 36.3 s | 91 |
| Earlier independent holdout | 27/30 (90.0%) | 15.0 s / 31.6 s | 95 |
| Phase 3 independent holdout | **29/30 (96.7%)** | **9.79 s / 45.48 s** | **92** |

The Phase 3 holdout used Gemini 3.5 Flash-Lite with fallback disabled. All 30 scenarios were attempted and the score includes one provider error. The agent completed 9 of 9 eligible routine cases autonomously, with zero unsafe mutations, duplicate bookings, or hallucinated confirmations. The separate replay of previously failed cases passed 10 of 11. All 138 offline tests passed, including 26 controlled model-routing checks. A separate live fallback check routed an injected primary failure to Gemini 3.1 Flash-Lite and verified one booking.

Manual time savings remain unmeasured. The full report records token utilization, escalation outcomes, the separate live fallback check, and latency spent in the rate limiter. [Phase 3 evaluation](docs/phase3_evaluation.md) · [Original trace analysis](docs/evaluation_analysis.md) · [Manual timing worksheet](docs/manual_benchmark.md)

## Project boundaries

Each Streamlit session has its own in-memory SQLite database. The demo uses synthetic data and supports booking, lookup, rescheduling, and simulated ticket review. Cancellation, payments, real dispatch, GPS, and charger control are outside its scope. Assessment materials include the [one-page note](docs/one_page_note.md) and the [demo script](docs/demo_script.md).
