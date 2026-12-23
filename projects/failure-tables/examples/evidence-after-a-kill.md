# Failure table: a finished direct review keeps the evidence it owes

Edited for publication: session and person names, job and commit ids and source line numbers are removed. File, function and test names refer to a private tree that is not part of this repository.

A direct review's outcome is built with `deliveries: []` (`lib/dispatcher.mjs`) and committed to the attempts ledger. Its `attempt` and `review-subject` events are written later. A broker killed in between leaves a ledger that says completed, no evidence, and nothing that remembers the debt.

**Root cause:** the outcome does not name the events it owes.

## Change

1. **Owe.** Before the final `outcome` record, the dispatcher builds the `attempt` event, and the `review-subject` event under today's condition (a review, started, `ok`, tree re-verified). Each event that passes `validateEvent` goes into that same record as `{itemId: '<permitId>:<position>', destination: 'events', event}`, the `attempt` at position 1 and the `review-subject` at 2 (0 stays free for the decision event of the later store wiring). Pending items are read in item id order, so the `attempt` is always delivered before its `review-subject`. Outcome and debt are one atomic ledger write.
2. **Deliver.** The broker's `attemptsDrain` is the only publisher and the only acknowledger of these items, for the first delivery and for every replay. It reads the event body back from the attempt's `outcome` record and hands it to the dispatcher, which appends it `{durable: true, unique: true}` through the normal reader gate. It acknowledges only a durable line, a durable duplicate, or a subject that a closed reader gate sent to the existing durable pending queue. After any other failed append the debt stays in the ledger. The direct core's own `deliverOnce` always refuses (`lib/router/core/execute.mjs`), so the broker supplies this delivery itself when none is injected.
3. **When.** After settlement of the run (awaited), once at broker start as soon as the dispatcher exists, and on every slot sweep. Start and sweep also drain when the switches are off, so a debt left by a crash clears itself. An injected `deliverOnce` is driven by its caller only, as today. Drains run one after another; `cleanup` waits for the running one before it shuts the dispatcher down, as it waits for every other event write today.
4. **Replace.** When the outcome carried a debt, today's own writes (`fireEvent`, `writeReviewSubject`) do not run. The subject still feeds `subjectWrites`, so `reviewSubjectRecorded` is looked up in the log as today.
5. **Unchanged.** A core without the broker's `deliverOwed` (bridge, injected test cores) keeps today's path and `deliveries: []`. No new file, queue or setting. `lib/router/core/execute.mjs` and both ledger modules are untouched.

## Invariants

- **D1.** A committed `outcome` of a run that got a handle names every valid event it owes, or the core has no `deliverOwed`.
- **D2.** One `attempt` line per attempt and at most one `review-subject` line, with the ids and bodies fixed at commit. Fields the reader gate removes from an `attempt` line while it is closed are removed as today; the store's unique append already treats that line as the same record. Such an item is not held back: the gate can stay closed for a day, and a held item would hide the finished attempt and block a switch-off for as long. A subject owed by the ledger and also waiting in the reader-gate queue (a kill or a refused acknowledgement between the queue's add and the ack) is replayed from that queue with `unique` as well, so the two paths never write two lines. Without a valid `attempt` event nothing is owed: a subject never travels without its attempt line, and today's path runs.
- **D3.** Acknowledge only after durable publication. Until then the item is pending and `safeToReverse` is false. One exception: after a refused settlement the dispatcher marks the subject void, because a held review must have no subject. The drain acknowledges a void item unpublished, in as many passes as that takes (S3).
- **D6.** The `attempt` line is written before its `review-subject` line, also when the event ids sort the other way. A subject whose `attempt` could not be delivered in this pass waits for the next one.
- **D7.** Owed events are not delivered while their own review is not settled in this process. A sweep in that time leaves them pending. After a restart no review is open, and the replay delivers them.
- **D4.** Delivery never launches, retries, settles or changes an outcome.
- **D5.** An event that can never be written (invalid) is never owed, so it cannot hold the reversal fence.

## Steps and faults

| Step | Process kill or broker restart | Settings reload fails | Switch flips off | Disk full or write failure |
|---|---|---|---|---|
| **S1** Build events, before the commit | No outcome in the ledger: held as today. That is RT-31, not this change. | Ledger record keeps its present rule | In-flight work may still record | Nothing written yet |
| **S2** Commit outcome with debt | Atomic rename: both or neither. **F1** | As S1 | Recorded; the debt fences reversal until delivered. **F4** | Commit refused: held `ATTEMPT_RECORD_FAILED`, no subject, as today. A failure after the rename (directory sync) is ambiguous: the record is repeated once with the same `eventId` (only when a debt was built), and `duplicate` counts as recorded. When it still does not count as recorded (both answers uncertain, although the first may have committed), every event of the debt is voided: a later drain acknowledges them unpublished and today's fresh `attempt` line is the only one. A failed stop-verified record means the final record is not sent. **F6** |
| **S3** Settle | Kill: outcome and debt stand, S4 replays. **F1** | No effect | No effect | Settlement refused: result held, the subject item is void and acknowledged unpublished, also when the ledger refuses the first acknowledgements; the `attempt` line is delivered. **F7** |
| **S4** Publish `attempt` | Replay at start publishes it once. **F1** | Delivery reads no settings | Delivery continues. **F4**, **F5** | Item stays pending, the job completes with the pending note, the sweep retries without a restart. **F3** |
| **S5** Publish `review-subject` | `attempt` answers duplicate, subject is published once, also when the reader-gate queue replays the same subject. **F2** | As S4 | As S4 | As S4. Reader gate closed: kept in the durable queue with its own retry timer, then acknowledged. **F8** |
| **S6** Acknowledge | Both lines exist: duplicates, then acknowledged. No second line. **F2** | An invalid switch refuses the ack; the item stays pending until the next sweep | Ack is allowed while off | Item stays pending; the next sweep gets duplicates and acknowledges. **F3** |
| **S7** Broker stop | The stop waits for a running drain, which starts no further item. **F10** What is left is replayed at the next start, also with the switches off. **F5** | As S4 | As S4 | As S4 |

## Tests (red first)

Real broker, real dispatcher, real JSON ledger, a synthetic model adapter. Kills are a real `SIGKILL` of a child process.

- **F0** control, no fault: one `decision`, `attempt` and `review-subject`; nothing pending; `reviewSubjectRecorded: true`.
- **F1** kill after the outcome commit, before the first append. After restart: exactly one of each, linked to the same delegation and attempt, no new launch, reversal unsafe before delivery and safe after it. The kill comes inside the save, so the dispatcher has no answer yet and the events are still marked unsettled (D7): the new process has no marks and its start drain delivers, which is right for a saved outcome.
- **F2** kill between the two appends, and kill after both and before the ack: exactly one of each.
- **F3** appends fail (`ENOSPC`), then work again: pending and unsafe meanwhile, delivered by a sweep without a restart, exactly one of each.
- **F11** the subject's event id sorts before the attempt's: the attempt line still comes first in one pass, and a refused attempt append leaves the subject unwritten.
- **F11** also when the attempt's entry cannot be read back in one pass.
- **R5** a sweep between the unclear answer and its repeat, and a sweep before a refused settlement: one `attempt` line, no subject, nothing pending.
- **F4** switch off while the review runs: evidence once, then reversal safe.
- **F5** kill as F1, restart with the admission, attempts and adapter switches all off and a store that holds the appends: new work is fenced (`ATTEMPTS_REVERSAL_FENCED`); after the appends are released the same request is no longer refused with that code, and both lines exist once.
- **F6** ambiguous commit: one repeat, `duplicate` accepted, result `completed`. A refused commit still holds and yields no subject. Both answers uncertain although the first committed: one `attempt` line, no subject, nothing pending. A failed stop-verified record: the final record is not sent. An invalid `attempt` event: nothing is owed.
- **F7** refused settlement: no `review-subject`, one `attempt`, nothing pending. Again with the first acknowledgements refused.
- **F8** reader gate closed: nothing written through it, the subject is queued, written once after it opens.
- **F10** stop during a slow delivery: the stop ends only after that drain, nothing is written after it, and the next start delivers what is left, once. Also after a kill, with the START drain running: a held append, and a held acknowledgement (the dispatcher's own shutdown waits for an append in flight, so only the acknowledgement step shows that `cleanup` waits for the drain chain).
- **F9** completed run with a malformed report: one `attempt`, no subject, nothing pending.

## Considered and rejected

Append the events first and commit the outcome last. It needs no debt, but a kill in between leaves evidence for an attempt that has no outcome. Nothing closes such an attempt, so it blocks a switch-off (RT-31).

## Known limits

- **The caller still sees `WORKER_DIED` after a kill.** The evidence is recovered, the reply is not. The merge gate's check g reads only the events, so such a review counts there although nobody received its findings.
- **RT-31 is not covered.** An attempt with no outcome owes nothing here and still blocks a switch-off.
- **Pre-prompt stops** (model not found, handshake cancelled) keep `deliveries: []`: nothing ran, so no review evidence is lost.
- **A void mark lives in memory.** It covers a refused settlement and a final record that did not count although it may have been saved. The void items are acknowledged at once, before the review returns. If the process is killed, or a stop begins, in that short moment, or the ledger refuses the acknowledgements until then, the next start delivers what the saved outcome names: a completed `attempt` and its `review-subject`, beside the failed `attempt` line the held run may have written. The ledger then says completed, and the reviewed tree was re-verified. Main's own core refuses no settlement after an authorized run, so only the unclear save can lead there.
- **An append that never answers** holds the job and the stop, as every event write does today (`drainEvents`).
- **A conflicting line** (same id, another body) is never acknowledged. The item stays pending and visible in the attempts status; only outside edits of the log can cause it.
- **Ledger growth.** The event bodies stay in the recorded outcome, about 1.7 KB on a 3 KB attempt.
- **Rolling back to an older release with a debt pending** leaves the item pending there. Drain first.
