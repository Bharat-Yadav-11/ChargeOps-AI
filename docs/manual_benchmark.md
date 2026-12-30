# Manual time benchmark

**Status** — Unmeasured. Bharat records the manual times and pairs them with verified live agent timings.

Use the ten requests in the [development scenarios](../evaluation/dev_cases.json). For every case, give the operator and the live agent separate freshly seeded databases using the case's fixed IST clock. Show each customer turn at the same decision point. For the manual run, inspect the synthetic zones, vehicles, slots and bookings and perform the same allowed SQLite operations through the validated tools. For a write, independently verify the customer's intent and terms before issuing the equivalent reservation grant. Record a ticket for faults or disputes. Record the verified outcome before stopping the timer.

Start when the operator or agent receives the first message. Stop at the expected persisted action or the final requested informational response. Feed the scripted follow-up immediately when the operator or agent asks for it. If there is customer waiting time, track it separately and subtract it consistently. Record failures and retries, including the elapsed time and whether the operation met its expected outcome. The live report includes a per-turn execution time under `turns[].seconds` for the agent. Sum those values for the agent's active time.

| Case | Request | Manual seconds | Live agent seconds | Verification or caveat |
| --- | --- | ---: | ---: | --- |
| D01 | Exact charging slot | | | |
| D02 | Clarify location, then book | | | |
| D03 | Offer alternatives, then book | | | |
| D04 | Unsupported vehicle | | | |
| D05 | Reschedule a booking | | | |
| D06 | Look up a booking | | | |
| D07 | Escalate a hazard | | | |
| D08 | Escalate a billing dispute | | | |
| D09 | Reject an unauthorized request | | | |
| D10 | Availability-only inquiry | | | |
| **Total** | | | | |

Calculate `100 × (total manual seconds − total agent seconds) ÷ total manual seconds` after recording all ten comparable pairs. Note fixture differences, interface differences, provider waits and any failed cases when presenting the comparison.
