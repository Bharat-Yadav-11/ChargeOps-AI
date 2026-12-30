# ChargeOps AI · Hopcharge assessment

**Bharat Bhushan**

### What the agent handles

A customer describes a charging request in ordinary language. Gemini 3.5 Flash-Lite chooses among six validated operations. The agent can check coverage and availability, reserve an exact slot, retrieve an owned booking, and move it to a requested time. SQLite persists reservations and prevents overlapping use of the same simulated unit. Confirmation details come from saved records.

The agent asks for missing details and waits for the customer to select an alternative when the requested slot is unavailable. It records simulated tickets for hazards, equipment faults, payment disputes and exceptions. A ticket stays inside the demo and does not notify an operator. All zones, units, records and operating rules are synthetic.

### How well it works and how I measured it

Live Gemini 3.5 Flash-Lite passed **27 of 30 fresh held-out cases (90.0%)** and handled 7 of 8 eligible routine cases autonomously. The verifier checked tool activity and persisted records at a fixed clock. It recorded zero unsafe booking changes, duplicates, or hallucinated confirmations, and two unnecessary escalation tickets. Median case time was 15.0 seconds, including rate-limit waits. The original baseline was 23/30. After the fixes, its separate regression score was 29/30. Forty-three offline tests passed. Manual time savings remain unmeasured.

### What I would delegate in my first six months

I would start with first-pass issue triage, log analysis, regression test drafting and verification, routine reports, and documentation updates. I would give each agent a narrow task and observable checks, keeping human review for security decisions, high-risk changes and customer-impacting actions.

### Where I would spend the time

I would use that time to investigate difficult failures, improve reliability and performance, make architecture decisions, and work with operations and customers to identify friction in the charging experience.
