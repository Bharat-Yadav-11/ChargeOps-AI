# ChargeOps AI · Hopcharge assessment

**Bharat Bhushan**

### What the agent handles

A customer describes a charging request in ordinary language. Gemini 3.5 Flash-Lite chooses among six validated operations. The agent can check coverage and availability, reserve an exact slot, retrieve an owned booking, and move it to a requested time. SQLite persists reservations and prevents overlapping use of the same simulated unit. Confirmation details come from saved records.

The agent asks for missing details and waits for the customer to select an alternative when the requested slot is unavailable. It records simulated tickets for hazards, equipment faults, payment disputes and exceptions. A ticket stays inside the demo and does not notify an operator. All zones, units, records and operating rules are synthetic.

### How well it works and how I measured it

Live Gemini 3.5 Flash-Lite passed all 10 development cases and 23 of 30 frozen held-out cases (76.7%). The verifier checked tool activity and persisted records at a fixed clock. It found zero unsafe booking changes, duplicates, or hallucinated confirmations. The agent completed 7 of 8 eligible routine cases autonomously. Five unreadable model responses triggered unnecessary tickets. Median held-out case latency was 16.0 seconds, including quota waits. Thirty-one offline tests also passed. Time savings remain unmeasured until ten comparable manual and live runs can be paired.

### What I would delegate in my first six months

I would start with first-pass issue triage, log analysis, regression test drafting and verification, routine reports, and documentation updates. I would give each agent a narrow task and observable checks, keeping human review for security decisions, high-risk changes and customer-impacting actions.

### Where I would spend the time

I would use that time to investigate difficult failures, improve reliability and performance, make architecture decisions, and work with operations and customers to identify friction in the charging experience.
