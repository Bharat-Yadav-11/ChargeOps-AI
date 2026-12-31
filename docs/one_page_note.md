# ChargeOps AI · Hopcharge assessment

**Bharat Bhushan**

### What the agent handles

A customer can describe an EV charging request in their own words. ChargeOps checks coverage, vehicle support and live demo inventory, then autonomously books an exact slot, looks up a reservation, or reschedules it. Gemini interprets requests and calls validated Python tools. SQLite records the outcome and prevents conflicting reservations. Every booking confirmation comes from a saved record.

The agent asks for missing information and gets explicit approval for an alternate slot. It records a simulated ticket for a current equipment fault, hazard, payment dispute or exceptional request. The customer can request review. A simulated operator verifies and closes the ticket through a separate control.

### How well it works and how I measured it

On 30 new synthetic cases frozen before testing, Gemini 3.5 Flash-Lite passed **29/30 (96.7%)** with fallback disabled. The score includes one provider error. It completed all 9 eligible routine cases autonomously. Median case time was 9.79 seconds. The verifier examined tool activity and SQLite records and observed zero unsafe changes, duplicate bookings or ungrounded confirmations. The original baseline was 23/30. The latest replay of previously failed cases passed 10/11. [Evaluation details](phase3_evaluation.md)

<!-- manual-benchmark:start -->
In one 10-scenario synthetic run, the operator took 1,193.3 seconds and the agent took 72.6 seconds (119.3 and 7.3 seconds per task). The agent used 93.9% less measured processing time. Verified accuracy was 6/10 manually and 10/10 for the agent. The totals include all four unsuccessful manual attempts.
<!-- manual-benchmark:end -->
[Manual benchmark](manual_benchmark.md)

### What I would delegate in my first six months

I would start with first-pass issue triage, log analysis, regression test drafting and verification, routine reporting, and documentation updates. I would give each agent a narrow task and a way to verify its output. I would keep human review for security decisions, high-risk changes, and customer-impacting actions.

### Where I would spend the time

I would use the time to investigate difficult failures, improve system reliability and performance, and make better architecture decisions. I would work with operations and customers to see where charging requests get stuck and which changes would have the biggest effect.
