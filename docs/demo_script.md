# ChargeOps AI demo script

**Recording status** — Ready to record. Target duration is five minutes or less.

| Time | Show and say |
| --- | --- |
| 0:00–0:25 | Explain the problem. “A charging request starts as a message. ChargeOps checks whether it can be fulfilled, handles routine requests and brings in a reviewer for faults. This demo uses synthetic data.” |
| 0:25–1:20 | Reset the sandbox and select **Book a charge**. Show the booking ID, the new row and the IST time. Expand **Tool activity** and point to the availability result and saved reservation. |
| 1:20–2:25 | Select **Clarify a request** and supply “Demo PIN 122011.” Then select **Offer alternatives**. Show the options and the bookings table. Reply “Book option 1” and show the exact slot the agent wrote. |
| 2:25–3:20 | Select **Escalate a fault**, show the urgent ticket, and ask to close it using its actual ID. Show `pending_review`. In **Simulated operator review**, confirm the review and close the ticket. Show `resolved` in the table. |
| 3:20–4:20 | Show the evaluation report. “The original score was 23 out of 30. On 30 new cases, the single-model run passed 29. The remaining case stopped on a provider error. We observed zero unsafe changes, duplicate bookings or ungrounded confirmations. Median case time was 9.79 seconds. Manual time savings are still unmeasured.” Show the separate fallback test result. |
| 4:20–5:00 | Explain what you would delegate next, such as issue triage and regression checks. End with the time you would spend on reliability and difficult debugging, then invite the reviewer to try a new charging request. |

Use a fresh sandbox and keep credentials out of the recording. If an example returns a different model outcome, show the tool result and the verified state. [Evaluation report](phase3_evaluation.md)
