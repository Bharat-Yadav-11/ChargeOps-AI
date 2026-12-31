# ChargeOps AI architecture

ChargeOps AI uses one bounded tool-calling agent. Streamlit keeps the customer session, Gemini interprets requests, Python validates tool calls, and SQLite stores the operational state. The same agent can use a second model when its configured provider route fails.

## Request flow

```mermaid
sequenceDiagram
    actor Customer
    participant UI as Streamlit
    participant Agent as Python orchestrator
    participant Router as Model router
    participant DB as Validated tools and SQLite

    Customer->>UI: Charging or ticket request
    UI->>Agent: Session and customer message
    Agent->>Agent: Check input and extract verified context
    Agent->>Router: Ask the active model for actions
    Router-->>Agent: Proposed tool call
    Agent->>DB: Validate arguments, ownership and authorization
    DB-->>Agent: Verified result
    Agent-->>UI: Grounded reply and activity
    UI-->>Customer: Confirmation, options or clarification
```

The orchestrator supplies a server-generated request ID and an IST clock. It keeps pending booking facts, an offered slot list and its booking reference, recent verified receipts, and a separate ticket follow-up context. The model may propose multiple tools, subject to time, token, request, and tool budgets. Known ticket actions and exact replays can use deterministic paths with zero model calls. The server renders terminal receipts from verified tool or database data. [Orchestrator](../agent/orchestrator.py) · [Conversation state](../agent/state.py)

## Scheduling and database safety

The seed creates isolated data for the five demo zones and two units per zone. Availability starts by validating the PIN and EV alias, then filters the zone's active units and future slots by capacity and overlapping confirmed reservations. Exact writes require matching customer evidence for the PIN, vehicle, energy, date and time. A different time becomes an offer, which requires explicit selection before booking.

A server-issued reservation grant binds a write to the verified slot and terms. The SQLite write transaction rechecks inventory, ownership and idempotency. A partial unique index and overlap triggers guard reservations even if two requests compete. A reschedule updates the existing booking and records its request ID atomically, preserving the original on failure. [Tools](../agent/tools.py) · [Schema](../database/schema.sql) · [Demo seed](../database/seed.py)

## Escalation lifecycle

New reports require evidence of a current incident. Ticket lookups, updates and resolution requests follow their own path. Status and writes are session-scoped. An exact repeated report returns the original ticket and its current status. A closure request moves an owned open ticket to `pending_review`; an ambiguous request asks for a ticket ID. Explicit bulk review updates the current session's open tickets in one transaction. The separate simulated operator control authorizes the `resolved` transition after confirmation. Repeat requests preserve the existing status and timestamps. [Ticket intent](../agent/ticket_intent.py) · [Ticket schema](../database/escalations.sql)

## Provider recovery

The normal chain is Gemini 3.5 Flash-Lite followed by Gemini 3.1 Flash-Lite. Gemma 4 26B enters the chain only after the project's tool-calling probe succeeds and the gate is enabled. Retryable rate, overload and network failures mark a model unavailable for at least the default 120-second cooldown, subject to provider retry timing. Confirmed daily limits defer eligibility until midnight Pacific or the later retry time. Project-wide limits can pause the full chain. A recovered model becomes eligible for a new turn. Permanent configuration errors and business-rule outcomes follow their normal handling.

A fallback starts with application state and verified tool results. It constructs a new provider session so function calls, their response IDs, and provider-specific metadata stay with the model that produced them. A terminal database write ends the turn immediately. It never needs another model response to confirm the write. The app limits a session to 24 turns and 100 API requests. Its process-wide rolling budgets are 12 requests per minute and 400 per day. [Router](../agent/router.py) · [Gemini adapter](../agent/provider.py)

## Verification

Offline tests exercise scheduling rules, transactional rollback, authorization, ticket state transitions, response handling and router faults with an injected clock. The live harness creates a fresh database for each fixed-clock case and compares persisted records, authorization and tool activity with the frozen expectations. Single-model accuracy runs and fallback checks use separate measurement protocols. Reports capture actual requests, provider-reported tokens, wall latency and time spent in the application limiter. [Test suite](../tests) · [Evaluation harness](../evaluation/run_eval.py) · [Verifier](../evaluation/verifier.py)
