# Q-B — what CRITICAL does

Q-C leans on "CRITICAL, halt entries" in three places and never says what either
half means. R5 added a fourth site and S1 a fifth. This is that decision.

## 1. What CRITICAL does

Three things, and only three, because the obvious fourth is a stub:

1. **A log line at `CRITICAL`**, with a fixed field set per the `extra=` schema
   discipline: `event`, `symbol`, `site`, `category`, `detail`, and — where one
   exists — `order_list_id`. Enums cross as `.value`, timestamps as `isoformat()`.
2. **A halt flag on `Portfolio`.** State lives on `Portfolio`; policy lives in
   `RiskManager`. A halt is state, and `Portfolio` already carries a per-day halt
   in all but name (`realised_pnl` driving `DAILY_LOSS_HALT`), so an operational
   halt is the same shape rather than a new concept.
3. **Nothing else.** `notifications/` is a pair of stubs and is deliberately out
   of M5's scope: a notifier that raises inside a handler that must not raise is
   its own failure class, and wiring one in the milestone that first sends orders
   stacks two novel risks. **CRITICAL in M5 means "a log line and a halt", and an
   operator who is not reading logs will not learn about it.** Written plainly so
   nobody assumes otherwise.

> **ANNOTATED AT M5k: the owner ratified CRITICAL as the log line alone;
> `_log.critical(` sites went from 10 at M5j to 12 at HEAD (grep over `src/`),
> and none sets a flag. This settles §1's shape, not site 4's N-cycle
> question.** The ratification is recorded in the body of `3e444f0`, whose
> subject begins `feat(execution): a diverged pass with no fill escalates`:
> *"The departure is RATIFIED by ruling rather than repaired here, and it is the
> shape the ten existing `_log.critical` sites already take."* The instrument
> is `git grep -c '_log.critical('` over `src/` at `milestone/M5j` and at HEAD:
> 9 in `execution/executor.py` and 1 in `execution/reconciliation_driver.py`,
> then 9 and 3. `Portfolio` carries no halt field.
>
> **What survives:** item 1 -- the log line and its fixed field set -- and item
> 3 entire, including *"an operator who is not reading logs will not learn
> about it"*, which is truer now that the log line is all there is. Item 2 is
> not withdrawn as a design; it is not built, and the owner ruled that its
> absence is not a defect to repair at each new `CRITICAL` site.

### The halt does not survive a restart, and there is no mechanism in M5 to make it

`Portfolio` is in-memory and per-run; `persistence/` is a stub and is deliberately
deferred. So a restart clears every halt.

> **ANNOTATED AT M5k: FALSE since M5h: the store persists pending records and
> the ledger; positions and holds are still in-memory.** `persistence/store.py`
> landed at `5db4921` (2026-08-29), inside M5h: it is absent at
> `milestone/M5g` and present at `milestone/M5h`, MEASURED by
> `git cat-file -e` at each tag. `PersistedState` holds `pending`, `ledger`, a
> per-day history and a lifetime total; no field holds a `Position`, and M5k's
> `Position.settlement_hold` lives on the position, so a restart still clears
> every hold. The sentence has been false through three rotations -- M5h's,
> M5i's and M5j's -- each of which ran step 4 over this file.
>
> **What survives:** *"a restart clears every halt"*, and the amnesia argument
> for sites 2 and 5 below -- both rest on positions not being persisted, which
> is still true. What expired is only the claim that nothing is.
>
> **ANNOTATED AT M5l P83 (C33): "both rest on positions not being persisted,
> which is still true" IS NO LONGER TRUE, and neither is "positions and holds
> are still in-memory".** Since C30 every open position keeps a record, held
> positions included, and a boot resolves each against the venue (P-3k).
> **What survives:** *"a restart clears every halt"*, since no halt flag
> exists; and the amnesia argument, which now covers only what is still
> unpersisted: the P-3b count, the hold mark (re-derived at boot from the
> venue's fills) and Site B's bar count.

For sites 3 and 4 that is acceptable, because **boot reconciliation re-detects the
condition** — the divergence is still there, the stale stamp is still stale.

For **site 2 it is a hole**: a partial fill on a protective leg is recorded nowhere
durable, so a restart forgets it and the bot resumes trading against a quantity it
does not know. Stated as a known limitation of M5, not as a design.

> **ANNOTATED AT M5l P81 (C32a): "a restart forgets it and the bot resumes
> trading against a quantity it does not know" IS NO LONGER TRUE of a stored
> position.** From C32a the boot reads every leg of each stored position's
> order list, and a partly filled leg refuses the boot, by the project owner's
> Q11. **What survives:** the partial fill is still recorded nowhere durable,
> since the record holds requested values only; it is re-read from the venue at
> boot, not remembered.

For **site 5 it is subtler and worth spelling out.** Positions are not persisted
either, so on restart `positions` is empty and site 5's condition *cannot fire* —
there is no `Position` to lack a stop. What the next run sees instead is a base
holding it did not open, which is the **unmanaged-holding** state (see the
boot-adoption decision in `QC_PROTECTIVE_ORDERS.md`). So site 5's two reachable
routes — a `stop_loss.enabled` flip between runs, and the placement-unknown state —
are **within-run only** under M5.

That does not weaken site 5's argument; it sharpens what "terminal" means.
**Terminal = nothing the bot can do *while running* resolves it.** A restart
"resolves" it by forgetting, which is amnesia rather than resolution — and the
unmanaged-holding state it lands in is the honest description of what is actually
known afterwards.

> **ANNOTATED AT M5l P83 (C33): THE PARAGRAPHS ABOVE, *"Positions are not
> persisted either, so on restart `positions` is empty and site 5's condition
> *cannot fire*"*, AND *"A restart 'resolves' it by forgetting"*, ARE NO LONGER
> TRUE OF A STORED POSITION, which the owner's R-A ruling held as written
> through C32b.** Under R3 a persisted position whose protective legs were
> cancelled and whose base is still held is restored UNKNOWN and sold at boot,
> with one `boot_position_unprotected` CRITICAL; one whose base is gone is
> dropped unbooked at CRITICAL (`Gone`). Neither becomes an unmanaged holding,
> and `positions` is not empty after a restart. **What survives:** a holding
> with NO record is still counted toward equity and never adopted, and site 5's
> within-run routes are unchanged.

## 2. The five binding sites

Three categories, not two. The distinction is **what can clear it**.

| # | Site | Origin | Category |
|---|---|---|---|
| 1 | Cancel failed for any reason other than `-2011`; venue state unknown. Do not sell; leave protection in place | Q-C §4b | **Resolvable by observation** |
| 2 | A protective leg executed *partially*. Do not sell | Q-C §4b | **Terminal** |
| 3 | Unprotected divergence; re-place at the next generation **failed**. Do not auto-close | Q-C §7 | **Terminal** |
| 4 | Staleness exceeded, detected in the per-candle driver on a quiet bar | R5 | **Self-clearing** |
| 5 | An open position has no computable stop while `stop_loss.enabled` is true | S1 | **Terminal** |

> **ANNOTATED AT M5k: THE TABLE ABOVE IS NO LONGER THE LIST OF `CRITICAL`
> EMITTERS, AND M5k ADDED THREE THAT NO ROW NAMES.** Found by content: every
> `_log.critical(` in `src/` at HEAD, read to the `event` it emits, against the
> same census at `milestone/M5j`. Each is classified here in this document's
> own three categories, by what can clear it.
>
> | Event (site) | Condition | Category |
> |---|---|---|
> | `exit_unbookable` (`reconciliation_driver.py`, the diverged escalation) | A pass whose position-level verdict is `DIVERGED` and whose legs reported no fill: the requested legs are terminal and nothing is left to price | **Terminal**. Its own resolution text reads *"OPERATOR ONLY: no leg reported a fill, so there is nothing to price and nothing is booked."* It fires on every pass while the condition holds; the position is retained, untrusted, and entries are refused portfolio-wide |
> | `exit_settlement_held` (`reconciliation_driver.py`'s `_settle`, and `executor.py`'s `_hold_close` at the sell and at the resolution) | An exit FILLED and its settlement shows a fee in an asset this ledger cannot subtract, or a fill that is not a sell (R2) | **Terminal**. Emitted once; the position is HELD and no longer reconciled (ruling A), and a `CLOSE` for it is refused (ruling B). A restart releases the hold by forgetting it, which is §1's amnesia rather than a resolution |
> | `close_record_resolved`, outcome `settlement_timeout` (`executor.py`, the close-resolution line) | A close whose sell filled and whose settlement could not be read within `_SETTLEMENT_RETRY_BARS` of the symbol's own candles | **Terminal**, as the promotion of a condition that was **resolvable by observation** until then: each deferral is a `WARNING` (`close_settlement_deferred`) and a later successful read books it. This is the shape site 4's paragraph below prescribes -- a distinct marker first, promotion after N -- built with a count the executor holds in memory |
>
> **ANNOTATED AT M5l P82 (C32b-1): the `exit_settlement_held` row's "A
> restart releases the hold by forgetting it" IS NO LONGER TRUE of a hold the
> reconciler made.** At boot the exit is re-settled from the venue's fills and
> re-held: its record is kept with no position, the symbol blocked, and one
> `exit_settlement_held` CRITICAL carries `site=boot` (Q5(b)). A hold beside a
> pending close is still released by a restart until C32b-3. **What survives:**
> the row's category -- terminal, operator only.
>
> **ANNOTATED AT M5l P82 (C32b-3): THE CLAUSE "A hold beside a pending close
> is still released by a restart until C32b-3" IS NOW PAST.** From C32b-3 boot
> reads the close's sell by the client id the close record derives. A sell that
> FILLED is settled at boot and booked ledger-only, or held in the same way as
> any other exit (Q5(b)), and the close record is removed either way. So a
> hold beside a close is re-derived at boot and keeps its record, as the
> reconciler's does. **What survives:** the row's category, and a close with no
> position record beside it, which is still released on its first candle.
>
> **Two changes to emitters that already existed, for completeness.**
> `close_sold_unpriced`'s `CRITICAL` is gone with `_sold_unpriced`, by the
> project owner's Decision 2. And `close_sold_unbooked` now also takes an
> unpriced sell against a position with no cost basis, by 3b-2a's PIN-1.
>
> **What survives:** the five sites, their categories, and the rule that a
> condition's category is decided by what can clear it. None of the three
> additions is one of the five sites. Whether any should be numbered into this
> table is a decision this annotation does not take.
>
> **ANNOTATED AT M5o P163 (C10): THE SENTENCE *"`close_sold_unbooked` now also takes an
> unpriced sell against a position with no cost basis, by 3b-2a's PIN-1"* IS NO LONGER
> TRUE, BECAUSE THE EVENT NO LONGER EXISTS.** R-OG replaced the drop with a recorded
> pending booking: `close_booking_pending` (WARNING) when the sale is recorded and
> `close_booking_abandoned` (CRITICAL, once, at the attempt ceiling, the record held and
> never deleted) when it cannot be booked. Like the three additions above, neither is one
> of the five sites, and whether the CRITICAL should be numbered into the table is a
> decision this annotation does not take. **What survives:** the five sites and the rule
> that a condition's category is decided by what can clear it; the abandoned booking is
> cleared only by an operator or a restart.
>
> **ANNOTATED AT M5l P91 (C45): A FOURTH EMITTER NO ROW NAMES.** The feed
> watchdog (`data/watchdog.py`, P-3l) logs `feed_silent_critical` at `CRITICAL`
> when a pair has accepted no closed bar for five of its timeframes. It is
> **Self-clearing**, by this document's rule that the category is what can
> clear it: the next accepted bar ends the episode and logs `feed_resumed` at
> `INFO` with the gap. It is built in the shape the Self-clearing paragraph
> below prescribes, a distinct marker first (`feed_silent` at `WARNING`, 1.5
> timeframes) and the `CRITICAL` after, once per episode. It is the log line
> alone, with no halt flag, by the owner's ratification of that shape (`M5k-006`)
> and the P91 ruling that reporting without repair is accepted for the outage.
> It is not one of the five sites. **What survives:** the five sites and their
> categories; the count of `_log.critical(` sites in the M5k annotation above is
> a dated measurement and is left as it was.
>
> **ANNOTATED AT M5l P93 (C47): ANOTHER EMITTER NO ROW NAMES.** The
> reconciliation driver (`reconciliation_driver.py`, `_count_failed_pass`, P-3b)
> logs `settlement_timeout_held` at `CRITICAL` on a position's fifth failed
> settlement pass, with `Position.hold_settlement()`. It is **Terminal**, as
> the promotion of a condition that was **resolvable by observation** until
> then: each earlier failed pass is a `WARNING` (`exit_settlement_deferred` or
> `exit_book_refused`, carrying `failed_passes`), and a later whole read books it.
> It is the same shape as the `settlement_timeout` row above -- a distinct
> marker first, promotion after N -- with the count on the position rather than
> held by the executor, and with HOLD where the executor RELEASES: a restart is
> the hold's only retry, through the boot's re-settlement from the persisted
> record. It is its own event and not `exit_settlement_held`, because that
> event's hold is the terminal-fee hold fed by a `HeldExit` this commit does
> not widen. Emitted once, the log line alone, with no halt flag (`M5k-006`).
> **What survives:** the five sites and their categories, and the
> `exit_settlement_held` row.

> **ANNOTATED AT M5l P94 (C53): ANOTHER EMITTER NO ROW NAMES.** The executor
> (`executor.py`, `_hold_unbookable_close`, P-3c) logs `close_unbookable_held` at
> `CRITICAL` when `require_bookable` refuses a verdict AFTER the bot's own MARKET
> sell filled, and holds the position. It is **Terminal**: nothing the bot can do
> while running resolves a booking guard that refused a filled sell, and a
> restart is the only retry, through the boot's re-settlement from the record.
> Emitted once, the log line alone, with no halt flag (`M5k-006`), and
> unreachable under the ruled ladder. It is not one of the five sites.
> **What survives:** the five sites and their categories.

> **ANNOTATED AT M5l P95 (C55): THE SAME EMITTER NOW SERVES A SECOND SITE.**
> `close_unbookable_held` is also logged from `_resolve_close` (Site B), with
> `site=resolution`, when `require_bookable` refuses the verdict for a sell a
> later bar's re-read found filled. Same classification as the row above:
> **Terminal**, emitted once, the log line alone, with no halt flag (`M5k-006`),
> unreachable under the ruled ladder, and not one of the five sites. Before P95 that
> raise ran as a failed read and ended as `settlement_timeout` (`M5l-240`).
> **What survives:** the five sites and their categories.

> **ANNOTATED AT M5o P164 (C5), under R-OG-1: THE `close_record_resolved`, OUTCOME `settlement_timeout` ROW ABOVE IS NO
> LONGER AN EMITTER, AND TWO NEW ONES REPLACE IT.** The row's condition (a close whose sell filled and whose settlement
> could not be read within `_SETTLEMENT_RETRY_BARS` of the symbol's own candles) no longer ends in a `CRITICAL` drop:
> with a position held the sale is RECORDED unmeasured (`close_booking_pending`, a `WARNING`) and the driver reads it by its
> order id. The new emitters, found by content: `close_booking_abandoned` with `leg=sale` (`reconciliation_driver.py`,
> `_count_sale_failure`), at the eighth failed read of the sale's own fills, and `close_record_resolved` with outcome
> `filled_and_orphaned` (`executor.py`, `_hold_orphan_sale`), a filled sell with no position to book it against. Both are
> **Terminal** and the log line alone, with no halt flag (`M5k-006`): the first is the promotion, after eight observations,
> of a condition that was resolvable by observation until then, and the record is HELD, never deleted; the second is a
> sale already at the venue that only an operator can enter. Neither is one of the five sites. **What survives:** the five
> sites and their categories, and the *"A restart..."* sentences above for holds that are not these.

**Self-clearing (4).** The refusal frees the budget the reconciler needs, so the
condition resolves on its own. Escalate at a *distinct* marker and promote to
terminal only if it fails to clear within N reconciliation cycles. Escalating a
self-clearing condition at the same level as a terminal one is how a `CRITICAL`
line stops being read.

> **SITE 4 SPLIT AT M5e: THE REFUSAL HALF LANDED, THE ESCALATION HALF IS
> BLOCKED — and it is blocked by two decisions that are each correct.**
> Annotated rather than rewritten; nothing above is wrong, and what follows is
> the half this section did not anticipate needing.
>
> The refusal half exists. `RefusalStage.POSITION_STALE` sits ahead of the
> committed-risk guard in `RiskManager.evaluate`, reads
> `risk.max_position_staleness_s`, and treats an unstamped position as
> maximally stale.
>
> **The escalation half cannot be built as specified.** Section 1 of this
> document defines `CRITICAL` as three things, of which the second is **a halt
> flag on `Portfolio`** — and no halt flag exists anywhere in `src/`. The
> N-cycle promotion above needs state carried *between* reconciliation passes,
> and M5e's driver commit **deliberately refused** to hold any: a driver that
> remembers position state becomes a second source of truth for a fact the
> position already owns, and the stamp is that fact.
>
> **So the two decisions conflict, and naming that is all this annotation
> does.** "Promote after N cycles" requires a counter; "the driver holds no
> cross-pass state" forbids one. Neither is wrong. Resolving it needs a third
> place for the count — the position, a halt object, or somewhere not yet
> designed — and choosing is not attempted here.
>
> *Arming condition:* **the halt flag's first writer**, which
> is the first thing that needs any of §1's three parts to exist.

> **ANNOTATED AT M5k: TWO PLACES FOR A CROSS-PASS FACT NOW EXIST, AND NEITHER
> ANSWERS THE QUESTION ABOVE.** *"Resolving it needs a third place for the
> count -- the position, a halt object, or somewhere not yet designed."* M5k
> built one of each shape for other purposes. A mark on the POSITION:
> `Position.settlement_hold`, written by `hold_settlement` and read by the
> reconciliation pass to leave a held position out. And a per-symbol COUNT held
> by the EXECUTOR: `_settlement_deferrals`, advanced only by that symbol's own
> candles and read against `_SETTLEMENT_RETRY_BARS`. Both are in memory only.
>
> They are evidence that the driver's statelessness can be kept while a count
> lives elsewhere; they are not a site-4 design, and nothing here chooses
> between them. **The arming condition above is unchanged and did not fire**:
> no halt flag was written in M5k, and §1's annotation records that the owner
> ratified `CRITICAL` without one -- so its caller may never be written, which
> is failure mode 2 in `CLAUDE.md`'s arming-condition rule. Since M5k's
> rotation the commit-time audit reads this document too (`CLAUDE.md`'s
> *"AMENDED AT M5k's ROTATION, BY ANNOTATION: THE AUDIT READS EVERY DOCUMENT THAT CARRIES AN ARMING CONDITION"*),
> and `scripts/check_arming_conditions.py` now finds the condition and reports
> it UNPARSED, because its bold span names no backticked site -- accepted as
> such by ruling, as Q-C §3's is -- while whether it is stranded is carried to
> the next milestone's open items.
>
> **What survives:** the conflict as stated, both decisions, and the refusal
> half of site 4.

**Resolvable by observation (1).** The halt persists until a query succeeds. Retry
the query on the reconciliation cadence; it costs one round trip against the
reserved floor.

**Terminal (2, 3, 5).** Nothing the bot can do. Requires an operator. Site 5 is the
sharpest of the three: reconciliation is **structurally silent** on a position with
nothing requested — Q-C §7 keys divergence off what was *requested*, so there is
nothing to compare — which means no amount of budget, cadence or patience resolves
it. Its only automatic remedy is a strategy `CLOSE` on that symbol, which may never
come.

### Site 5 against the unmanaged-holding refusal — distinct, deliberately

Both gate entries and both concern a symbol whose protection story is incomplete.
They were designed two turns apart and were checked against each other before
either was written down. They must not converge:

| | Site 5 | Unmanaged holding |
|---|---|---|
| `RefusalStage` | `COMMITTED_RISK_UNKNOWN` | `UNMANAGED_HOLDING` |
| Scope | **Portfolio-wide** — the committed-risk sum is unknown, so no daily-loss limit can be checked (`NO_MARK_PRICE`'s shape) | **Per-symbol** — the ledger is intact |
| Clears | Never, within a run | Never within a run; across a restart, once the operator sells |
| Escalation | **`CRITICAL`, terminal** | **Boot `WARNING`, once** |

**The escalation asymmetry is load-bearing.** An unmanaged holding is an ordinary,
benign state of a shared account and will be true on many boots. If it escalated at
`CRITICAL` it would train an operator to skim `CRITICAL` lines, and site 5 — the one
condition that genuinely cannot resolve — would be read as noise. That is the
failure this document's three-category split exists to prevent, applied here between
two refusals rather than within one.

Message text, written so neither can be mistaken for the other:

- `COMMITTED_RISK_UNKNOWN` — *"BTCUSDT holds an open position with no computable
  stop while risk.stop_loss.enabled is true. Committed risk cannot be summed, so no
  daily-loss limit can be checked and all entries are refused. **Nothing in this
  process will resolve this**; see docs/QB_ESCALATION.md site 5."*
- `UNMANAGED_HOLDING` — *"BTCUSDT: the account held 0.5 BTC at boot that this bot
  did not open. It is counted toward equity and **the bot will not trade or sell
  it**. Entries on BTCUSDT are excluded while it remains."*

The first says nothing will fix it. The second says the holding is yours and the bot
is standing off.

## 3. Halt entries, keep exits — the failure classes

`CLOSE` traverses the same handler chain as an entry and is ungateable by the locked
rule that an exit must always be permitted. Five classes follow, and the first and
third change the design.

**Class A — the halt does not stop what caused it.** Site 1 fires because a cancel
failed and the venue state is unknown. The halt gates *entries*. So the next bar's
`CLOSE` on that symbol re-enters cancel -> query -> sell, the sequence that just
failed, and will likely fail again — three round trips per bar, indefinitely.
**Consequence: site 1 needs a per-symbol *exit* suppression distinct from the
portfolio-wide entry halt.** A halt that leaves the failing path running is not a
halt.

**Class B — budget starvation under a halt.** Halted entries cost zero dispatch, so
budget is free — but a failing exit sequence (Class A) consumes it at three round
trips a bar. **Contained by the reserved `B_recon` floor**, and this is the case that
justifies the floor most directly: without it, the reconciliation that would clear
site 1 is starved by the exits that site 1 keeps retrying.

**Class C — portfolio-wide halt for a per-symbol cause.** Sites 1, 2, 3 and 5 are
each about one position. For sites 2 and 5 the *committed-risk sum* is genuinely
unknown, so portfolio-wide is correct — the same logic as `NO_MARK_PRICE`. For
**site 1 the ledger is intact**; only that symbol's venue state is unknown.
**Consequence: site 1 halts that symbol, not the portfolio.** Halting everything for
a failed cancel is overreach and trains an operator to override the halt.

**OPEN — site 3's halt scope is unassigned, and this note does not assign it.** The
paragraph above names sites 1, 2, 3 and 5 in its premise, then gives portfolio-wide
to 2 and 5 and per-symbol to 1, and never returns to 3. Both readings are available
from its own reasoning and neither is obviously right:

- **Per-symbol, like site 1** — the ledger is intact. Realised P&L, equity and the
  position's recorded size are not in doubt; what failed is one symbol's protection
  failing to re-place.
- **Portfolio-wide, like site 5** — the position is unprotected, so its committed
  risk is not truthfully computable, and the committed-risk sum that gates every
  entry is wrong portfolio-wide rather than on that symbol alone.

**Marked for adjudication.** See the open defect in `QC_PROTECTIVE_ORDERS.md` §7,
which is the same fact seen from the other document: under site 3 the position's
requested `stop_loss` is non-`None`, so the committed-risk sum prices a level known
not to rest. Whether that makes the state per-symbol or portfolio-wide is exactly
the question left open here.

> **Still open after M5a, and M5a shipped evidence bearing on it rather than an
> answer.** `COMMITTED_RISK_UNKNOWN` now exists as a `RefusalStage` and refuses
> **portfolio-wide**, before the limits are consulted, whenever
> `Portfolio.committed_risk` reports any position it could not price. So the
> *mechanism* a portfolio-wide reading of site 3 would use is built and behaves as
> Class C's second bullet describes.
>
> **That is not an adjudication and must not be read as one.** Nothing in `src/`
> assigns `Position.protection` yet, so site 3's state cannot arise and the shipped
> refusal has never seen it. What M5a settled is narrower and worth having: the
> refusal is scoped by `stop_loss.enabled`, so "stops are off" and "no computable
> stop while stops are on" are already distinguished — which is a discriminator any
> answer to this question will need, whichever way it goes.
>
> **What survives unchanged:** the question, both readings, and the reason neither
> is obviously right. The natural moment to settle it is M5d, when the reconciler
> that produces the state is written.

> **ANNOTATED AT M5j's ROTATION: THE SENTENCE ABOVE IS FALSE, AND IT WAS
> FALSIFIED BY M5f RATHER THAN BY THIS MILESTONE.**
>
> The clause is *"Nothing in `src/` assigns `Position.protection` yet, so site
> 3's state cannot arise and the shipped refusal has never seen it."* Its
> premise no longer holds.
>
> **WHAT ASSIGNS IT TODAY, derived by content rather than counted.** `Position`
> carries two writer methods in `core/models.py` — `record_reconciliation`,
> which takes a protection state and a timestamp, and
> `record_partial_reconciliation`, which takes the state alone — and each ends
> in the same assignment. Three call sites in `execution/reconciliation.py`
> reach them: the pass writes the classifier's verdict, the partial form writes
> protection without stamping when legs remain unresolved, and the resolver
> writes its own verdict after point-querying. Beside those,
> `execution/executor.py` assigns the field at four sites — once at
> construction, where every `Position` is built at `ProtectionState.UNKNOWN`,
> and three times directly on the close paths.
>
> **IT IS NOT MERELY REACHABLE BUT ROUTINE.** The frozen capture this rotation
> was taken against — SHA-256
> `bfc8ffddc494f288e710df00918507c7027bcfe538096def4d32172ed2af8d3d`,
> 4,252,169 bytes, 22,127 lines — holds **191** `reconciliation_untrusted`
> records, each one a pass that wrote a protection state the bot declined to
> trust.
>
> **THE PROVENANCE IS THE PART WORTH KEEPING.** `OrderExecutor` has constructed
> a `Position` since M5f `8ca878e`, so this sentence has been false since that
> commit — through M5g, M5h and M5i, three rotations, each of which ran step 4
> over this file. **Its sibling in `QC_PROTECTIVE_ORDERS.md` said the same thing
> in different words and WAS annotated at M5h's rotation**; this one was missed,
> and nothing reported the asymmetry because nothing compares two documents
> against each other.
>
> **What found it was step 4 of this rotation**, read as written rather than
> skimmed: *"a later decision can invalidate a paragraph in one of them and
> nothing will prompt a re-read, because the milestone that superseded it was
> editing different files."* That is exactly what happened, and the interval
> was three milestones.
>
> **WHAT SURVIVES, and it is the paragraph's actual subject.** The refusal
> being scoped by `stop_loss.enabled` is unchanged and still the discriminator
> any answer will need. The question is unchanged. What expired is only the
> claim that the state cannot arise — and the block above is right that M5a
> settled nothing here, which is why this annotation settles nothing either.
>
> **Site 3's own status is a separate question and is NOT resolved here.**
> Whether a position has ever carried `DIVERGED` in operation is answered in
> `QC_PROTECTIVE_ORDERS.md` §7, where this rotation re-verified it against the
> same capture.

**Class D — the halt is a ratchet toward flat.** Entries stop, exits continue, so the
book only shrinks. That is intended, and worth stating so it is not mistaken for a
bug: a halted bot converges on flat and then idles.

**Class E — selling against unknown protection.** Under site 1 the *confirming query*
is the step that is failing, and Q-C §4b is explicit that the query — not the cancel
response — is what decides whether to sell, because `-2011` cannot distinguish
"already cancelled" from "already filled" and the two demand opposite actions. So
under site 1 a `CLOSE` **cannot be safely executed**, which is Class A's suppression
seen from the other side.

### The locked rule this appears to violate, and why it does not

> *"An exit must always be permitted — a limit that could trap an open position would
> be a risk rule that creates risk."*

That lock governs **risk limits**: a policy refusing a legitimate action. Suppressing
an exit because we cannot determine what we hold is not a limit — it is refusing to
act on unknown state, which is what Q-C §4b already mandates in the same breath
("Do NOT sell"). The lock is not violated; it is out of scope.

`CLAUDE.md` says so on the bullet itself, because the next reader will land on
exactly this and read a contradiction.

> **ANNOTATED AT M5k: TWO MORE `CLOSE` REFUSALS OF THE SAME OUT-OF-SCOPE KIND.**
> `OrderExecutor.dispatch` refuses a `CLOSE` while a close record is pending
> for the symbol (`close_pending`, the project owner's ruling) and a `CLOSE`
> for a held position (`close_settlement_held`, ruling B), both before any leg
> is read. Each refuses a double-sell of base already sold, not an exit, and
> `CLAUDE.md` annotates both on the "exit must always be permitted" bullet.
>
> **What survives:** everything above. No limit gates a `CLOSE`; these, like
> Class E, refuse to act on a venue state the bot already knows.

> **ANNOTATED AT M5m's CLOSE (P153): CLASS E HAS FIRED IN PRODUCTION, ONCE, AND DID WHAT IT SPECIFIES.** MEASURED in the S4
> capture (SHA-256 `94201d916846288855d31c37931812c6149c09ed59b140a53af56e3e50b5bae9`, pid 3152): at `2026-10-29T08:53:01Z`
> a `CLOSE` for BTCUSDT met two `collaborator_failed` reads (`phase=close-confirm`, `ExchangeAPIError`, *"Internal error;
> unable to process your request. Please try again."*, one per leg), the plan was `decision=halt` (*"leg(s) SL, TP could not be
> read, so the venue state is unknown. An unread leg is not a leg that executed nothing"*), the dispatch was refused as
> `close_halted`, and nothing was sold. No untrusted pass followed and the position kept both legs (both read `NEW`, nothing
> executed, at the next `CLOSE`, `09:45:01Z`), which sold it. It was the first `collaborator_failed` line in any capture
> this file knows of (`CLAUDE.md` records zero in the earlier ones). **What survives:** everything above. This was a Class E
> halt on an unreadable leg and not a partial-leg halt: the 36 other `decision=halt` plans of the run are partly executed
> stop legs under `docs/QC_PROTECTIVE_ORDERS.md` section 4b (33 on pid 14600, 3 on pid 20100).

> **M5h ADDS A PROPERTY THIS DOCUMENT'S MODEL OF `CRITICAL` DOES NOT HAVE: THE
> WORDING IS PART OF THE CONTROL.** Nothing above is withdrawn — Class E is
> implemented as specified, the confirming query still decides, and "do not sell
> on unknown state" is what the close path does.
>
> **Q-B §1 defines `CRITICAL` as a log line and a halt flag and nothing else.**
> That is a statement about MECHANISM, and M5h found it incomplete as a statement
> about CONSEQUENCE. The close path's `CRITICAL` told an operator the position
> was unprotected and still open, and instructed them to *"sell the base manually
> and restart"*. On a timed-out sell that instruction is **destructive**: the
> sell may already have filled, and following it sells twice.
>
> So a `CRITICAL` here is not merely a notification whose presence matters — its
> TEXT prescribes an irreversible human action, and the text can be wrong in a
> way the mechanism cannot detect. M5h split the branch in two for exactly this:
> a sell that PROVABLY did not happen keeps the operator-only wording, and a sell
> whose outcome is UNKNOWN gets its own event saying *do not intervene, wait for
> the next candle's verification*. Both polarities are pinned by test — the
> guidance present AND the manual-sell instruction absent — because a
> present-only assertion passes with the dangerous sentence sitting beside it.
>
> **The transferable part, and it belongs in this document rather than in the
> executor:** where an escalation's text names an action, the escalation is a
> control and inherits `CLAUDE.md`'s rule that **a control that errs permissively
> is worse than no control, because it reports safety.** Q-B's five sites should
> be read with that question asked of each: does this line tell an operator to
> DO something, and is that instruction safe in every state that reaches it?
> This annotation does not answer it for the other four.

## 4. Clearing a halt

| Category | Cleared by |
|---|---|
| Self-clearing (4) | Reconciliation catching up; automatic |
| Resolvable by observation (1) | A successful query on the reconciliation cadence |
| Terminal (2, 3, 5) | Operator action. In M5 that means a restart, plus boot re-detection — **except site 2**, which a restart forgets, and **site 5**, which a restart converts into an unmanaged holding rather than resolving (§1) |

> **ANNOTATED AT M5l P81 (C32a): the table's "site 2, which a restart forgets"
> IS NO LONGER TRUE of a stored position.** From C32a a stored position with a
> partly filled protective leg refuses the boot (Q11); see site 2's annotation
> above. **The site 5 clause is no longer true of a stored position either:** a
> position whose protective legs were cancelled with its base still held
> classifies `RestoreAndClose`, which refuses the boot until C32b sells it (R3,
> Q4(b)); it does not become an unmanaged holding. **What survives:** both
> sites are still terminal and still need an operator within a run, and site
> 5's paragraph above -- *"Positions are not persisted either"* -- stays as
> written through C32b by the owner's R-A ruling.
>
> **ANNOTATED AT M5l P82 (C32b-2): "which refuses the boot until C32b sells
> it" IS NO LONGER TRUE -- C32b sells it now.** Such a position is restored
> UNKNOWN with no debit, one `boot_position_unprotected` CRITICAL names it,
> and the executor's own `CLOSE` path sells it once on that symbol's first
> candle (R3, Q4(b)). **What survives:** it still does not become an
> unmanaged holding.
