# M5 — the safety numbers

Six numbers M5 introduces, each with what it protects against, what a wrong
value costs in each direction, how it is measured, and **whether it has been
measured yet**.

This is a separate document rather than a `CLAUDE.md` section because these
numbers are *expected to be revised* — two have post-soak re-derivations already
scheduled. `CLAUDE.md` is meant to be stable; `docs/PHASE_HISTORY.md` is
append-only and never restates current state. A file of numbers-with-provenance
that will change fits neither, and splitting it across both guarantees drift.

## Status legend

Every number below is marked one of:

- **MEASURED** — a provenance line names the sample, the date and the method, and
  the value is derived from it.
- **BOUNDED** — a measurement exists and constrains what the value must clear, but
  **does not derive it**. The value is a policy choice made with that headroom in
  view. Both halves are recorded deliberately: a later reader must be able to see
  that the number is a choice *and* that re-running the measurement will not tell
  them what to change it to.
- **PLACEHOLDER — NOT MEASURED** — a rationale and **no sample behind it**. It must
  not be quoted as though it were measured, and must not ship to LIVE without its
  measurement.

**Five placeholders, one bounded.** That is the honest state at M5-0 and it is
written this way so a later reader cannot mistake a rationale for a sample, or a
policy choice for a derivation.

> **ANNOTATED AT M5k: SEVEN NUMBERS, SIX PLACEHOLDERS, ONE BOUNDED.** §7 adds
> `_SETTLEMENT_RETRY_BARS`, the settlement retention bound the project owner
> ruled at M5k, and it is a PLACEHOLDER. So *"Six numbers M5 introduces"* above
> and the tally in the paragraph above are the M5-0 state and are left as
> written. **What survives:** the three statuses, their definitions, and the
> reason there are only three. §7 needed no fourth.

> **ANNOTATED AT M5l (P61): SEVEN NUMBERS, FIVE PLACEHOLDERS, ONE MEASURED FOR
> ONE SESSION, ONE BOUNDED.** §6, `reconcile_deadline_s`, is now MEASURED,
> ONE SESSION: 300 samples of the three calls reconciliation makes, in one
> Testnet session from one machine (`M5l-038`, `M5l-039`). "One session" is a
> scope on the MEASURED status, not a fourth status -- its provenance line
> names the sample, the date and the method, which is the definition above.
> **Four sentences elsewhere that call `T_recon` unmeasured are superseded by
> it, one annotation for all four because they are one claim:** this
> section's *"`T_recon` is itself unmeasured"*; §4's *"`T_recon` is itself
> PLACEHOLDER"* and its *"The only latency samples in existence are M5e probe
> 2's six `get_open_orders` timings"*; and §5's *"`T_recon` is itself
> unmeasured"*. **What survives:** every other status in this file, and §4's
> and §5's arguments, which never depended on the value's size.

There are deliberately only three statuses. A fourth was drafted for
`dispatch_deadline_s` on the grounds that the coherence constraint *derives* it —
and withdrawn: the constraint narrows it but cannot produce it, because `alpha` is
a policy choice and `T_recon` is itself unmeasured, so what falls out is a
consequence of two other choices rather than a derivation from data. §5 also
carries its own measurement plan, which the withdrawn status flatly contradicted. A
status that houses exactly one entry, and that entry measurable, is a label rather
than a category.

---

## 1. `risk.max_entry_slippage`

**Type:** `Decimal`, `gt=0`, and **upper-bounded**. A value of `0.5` would place
a buy limit 50% above the close — inside `PERCENT_PRICE_BY_SIDE`'s 2x ceiling and
filling against anything. The bound is what stops the config expressing "market
order in disguise".

**Protects against:** paying an unbounded price for immediacy. The marketable
limit is the mechanism; this is the bound. Without it the alternative is `MARKET`,
whose fill price is set by the book rather than by us.

**Too tight costs:** missed entries, quietly. Under `FOK` a limit that cannot fill
*entirely* at or better expires — whole list, all legs, zero residue (MEASURED,
Q-C). On a thin book or a fast bar most signals become `entry_unfilled` lines and
the bot looks healthy while never trading.

**Too loose costs:** three things, and note which it is **not**. It does *not*
break the risk budget — Q-C §4 sizes at `entry_limit`, so realised entry-to-stop
distance <= planned. It costs (i) a take-profit computed from a higher entry, so
the target is less reachable; (ii) more quote consumed than the reference implied,
eating `free_quote`; and (iii) at the extreme, collision with
`PERCENT_PRICE_BY_SIDE` — a working price far above the 5-minute average is itself
band-refusable, so too-loose fails as a **whole-list rejection**, not gracefully.

**Measurement — read-only, no order, no fill.** Sample the distance from a bar's
close to the best ask **immediately after that close**, over the configured pairs
and timeframes. That distribution is the answer; pick the quantile you are willing
to miss.

**Provenance:** *(to be written when measured)*
`max_entry_slippage = X: the Nth percentile of close-to-ask on <pairs> over <N>
bars, measured <date> on Testnet.`

**Status: PLACEHOLDER — NOT MEASURED.**

> **ONE OBSERVATION EXISTS AND THE STATUS DOES NOT MOVE.** MEASURED
> 2026-08-27, run 2: a marketable limit at `79780.75` filled at `79701.05`
> against a bar close of `79701.04` — **one tick**, `1.25e-7` against a `1e-3`
> budget, leaving `79.70` of the limit unused.
>
> **It is a sample of the wrong distribution's tail, and recording it plainly
> would be worse than not recording it.** The prescription above asks for a
> percentile of **close-to-ask**; this is close-to-**fill**, a different
> quantity. It was taken with the ask unmoved for roughly one second, on the
> deepest book Testnet offers, for a `1821` USDT notional, on a quiet bar. It
> bounds nothing about a thin book, a fast bar, or an order large enough to
> walk the book — which are the only conditions under which this number does
> any work.
>
> **PLACEHOLDER — NOT MEASURED stands, and the value is unchanged.** What this
> adds is a single data point and the reason it is not evidence.
> `config.yaml`'s *"no sample exists"* is deliberately left alone: one
> observation of a different quantity is not a sample of this one.

---

## 2. The `PERCENT_PRICE_BY_SIDE` band margin

**Protects against:** a whole-list rejection at submission. The band is 0.5x–2x of
the 5-minute average, enforced at submission, and a violation refuses the **entire
list** (MEASURED, Q-C S4) — so a take-profit that drifts outside kills the entry
and the stop with it. The margin buffers the average *moving* between the moment
levels are computed (bar close) and the moment the exchange evaluates them
(submission).

**The five minutes are MEASURED, promoted from DOCUMENTED.** The filter states its
own interval: `avgPriceMins` arrives on the `PERCENT_PRICE_BY_SIDE` payload as a
JSON number, value `5`, on **both** configured symbols. So does the band itself —
`bidMultiplierUp` / `askMultiplierUp` `"2"` and `bidMultiplierDown` /
`askMultiplierDown` `"0.5"`, four fields rather than the two "0.5x–2x" implies.
*Provenance: `GET /api/v3/exchangeInfo` via `get_symbol_info`, Binance Spot
**TESTNET**, BTCUSDT and ETHUSDT, 2026-08-08, read-only, no order placed.* The
same `avgPriceMins: 5` appears on `NOTIONAL`.

> **ANNOTATED AT M5m P109 (C1), BY THE OWNER'S RULING R-AU: THE BAND IS NOT 0.5x-2x, AND IT IS
> NOT SYMMETRIC.** R-AU, verbatim: *"The stale 0.5x-2x band text (P107 S0b) is annotated in
> docs/M5_NUMBERS.md and docs/QC_PROTECTIVE_ORDERS.md and corrected in the config/models.py
> comment. The test fixture is left as data."* **MEASURED**, from the raw `exchangeInfo`
> responses stored at P105 C3 (`docs/RUN_LEDGER.md` section 31): on 2026-10-08, on Testnet and
> on mainnet alike, `bidMultiplierUp` is `1.2`, `bidMultiplierDown` `0.5`, `askMultiplierUp`
> `2` and `askMultiplierDown` `0.8`, over `avgPriceMins` 5; and on Testnet again, equal in
> every filter, on 2026-10-09 (section 36). So a buy's price must lie between 0.5x and 1.2x of
> the 5-minute average and a sell's between 0.8x and 2x. **What stops being true:** this
> section's *"The band is 0.5x-2x of the 5-minute average"*, and the paragraph's
> *"`bidMultiplierUp` / `askMultiplierUp` `"2"` and `bidMultiplierDown` / `askMultiplierDown`
> `"0.5"`"*, which is what Testnet answered on 2026-08-08: the up multiplier of a bid and the
> down multiplier of an ask have since changed. **What survives:** the four-field shape, the
> five minutes, the provenance of the 2026-08-08 reading as dated, and the status of the
> margin, **PLACEHOLDER -- NOT MEASURED**. The `SYMBOL_FULL_TESTNET` fixture in
> `tests/unit/test_exchange_mappers.py` and the 2 / 0.5 assertions in
> `tests/unit/test_exchange_info.py` are left as data, by the same ruling.

**This changes nothing about §2's status, and the distinction is the point:
measuring the INTERVAL did not measure the SERIES.** What is now measured is *how
many minutes* of average the filter uses. What remains unestablished is *which
number* it averages — specifically whether the `avgPrice` endpoint's value is the
value the filter is evaluated against, which is the prior question in the
measurement plan below and the thing the whole pre-check rests on. A margin still
cannot be derived from this. The status stays **PLACEHOLDER**.

**Too tight costs:** the pre-check passes and the exchange refuses anyway. One
refused signal, logged, `FilterRejectedError` naming the filter. **Observable and
free.**

**Too loose costs:** refusing signals the exchange would have accepted — silent
lost edge, refused at a stage an operator reads as a *risk* decision when it was a
guess about a moving average.

**The asymmetry sets the direction, and it is the design conclusion, not a
footnote: prefer too tight.** Because the exchange enforces the band itself, and
because a violation is a clean whole-list rejection rather than a partial anything,
the margin should be **small — biased toward letting the exchange be the judge**.
The pre-check exists to make a refusal legible and to save a round trip, not to be
the authority. That is also why the check sits at dispatch rather than in
`evaluate`.

**Measurement — read-only, with two corrections to the obvious method.**

1. **The interval is not the bar.** The quantity is drift over *bar close ->
   submission*, sub-second-to-seconds, dominated by our own latency. Sampling at
   bar-close cadence measures a minute of drift and yields a margin an order of
   magnitude too loose. Read `avgPrice` at bar close, read again after a delay
   equal to measured placement latency, record the difference.
2. **The series must be verified first.** Q-C treats the `avgPrice` endpoint's
   number and the number the filter is evaluated against as the same. Nothing
   establishes that, and the whole pre-check rests on it. Settled by a
   **rejection**: place a pending price just inside and just outside the band
   computed from `avgPrice` and see whether the boundary lands where predicted.
   **M5c, no fill.** This is a prior question to how large the margin should be.

**Status: PLACEHOLDER — NOT MEASURED**, and blocked behind the series check.

---

## 3. `alpha` — the pipeline headroom factor

**Not a config field.** It is the constant in the coherence constraint below.

**Protects against:** the candle pipeline falling behind and never recovering.
Handler work is inline on the stream dispatch task; when handler time approaches
the bar interval, a bar closing mid-handler is missed, and the buffer does not
backfill. The damage outlives the hole: the ATR bridge's second gate exists because
a gap re-masks to NaN long after warmup, so one missing bar can disable ATR stops
on that pair for `atr_period` bars afterwards.

**Too tight costs — and the cost is sharper than over-conservatism.** The boot
check refuses configurations that would work, so an operator lowers
`max_open_positions` or lengthens their shortest timeframe for a hazard that is not
there. Worse: a small `alpha` forces the dispatch deadline down, and a deadline
below real venue latency **times out a placement that in fact placed** — the
ambiguous write, the most expensive failure on the dispatch path. **A too-tight
`alpha` manufactures the exact failure it exists to prevent.**

**Too loose costs:** saturation. Jitter drops bars, *silently* — `_append` logs a
debug line for a non-advancing candle, but a candle that never arrives produces no
line at all, because nothing arrives to log it.

**Measurement — read-only, no exchange call, available today.** Both halves come
from the existing candle path:

- **Arrival lateness:** per candle, record `wall_clock_arrival - candle.close_time`
  — socket latency, event-loop scheduling and current handler cost together.
- **Current handler baseline:** time `_emit` end to end. Today that is strategy
  evaluation plus `IntentLogger`, sub-millisecond, which establishes that the whole
  budget is available to M5's new work.

Set `alpha` so `(1 - alpha) x T_min` comfortably exceeds the p99 of arrival
lateness. If arrivals land within ~200 ms of close on a 60 s bar, `alpha = 0.5` is
enormously conservative and 0.8 would be defensible; a fat tail pushes it down.

**This measurement is a PREREQUISITE OF M5a, not an item inside it**, because
`alpha` is an input to the boot refusal M5a builds, and a guessed `alpha` becomes a
config refusal operators hit for a reason nobody measured. It is also strictly
easier now and gets harder later: today the handler baseline is clean, and after
M5e arrival lateness is confounded by the very dispatch work `alpha` budgets for.
Measuring it after soak measures the wrong quantity.

**It must be measured from a scratchpad script, never by instrumenting `src/`.**
A file added under `scripts/` moves the documented `ruff format` and `mypy` counts;
instrumenting `_notify` makes a docs-only milestone a code milestone. Register a
throwaway subscriber through the public `on_candle` port — which exists precisely
so a second consumer needs no core change — record the numbers, discard the script.
And verify the tree afterwards by **checksum, not `git status`**: status sees only
tracked files, and this project's own history has a sweep that left `src/` modified
on disk and was caught by md5.

**Working value: `alpha = 0.5`. Status: BOUNDED.**

**Provenance.** TESTNET, shipped `config.yaml` pairs, 2026-08-06 09:14–10:44,
90 minutes, **108 records — 90 BTCUSDT/1m + 18 ETHUSDT/5m, exactly the expected
count, so NO BAR WAS MISSED.** That last fact is a second result hiding inside the
first, and it is the direct empirical answer to the question alpha exists to
guard: the pipeline kept up for the whole window, on the shipped configuration,
with nothing dropped.

Worst observed pipeline overhead was 1258.4 ms arrival lateness + 485.7 ms handler
= **1744.1 ms against a 60 000 ms bar, 2.9% of `T_min`**. Arrival lateness was
**stationary** across three equal thirds (p90 997 / 1212 / 1017 ms; maxima within
8% of each other). `alpha = 0.5` leaves 30 s of headroom against that worst case —
a **17x margin**.

**So jitter is not the binding term in the R2 constraint**, and `0.5` is a *policy*
choice rather than a derivation. Raising alpha does not buy headroom; it relocates
the constraint onto venue latency, which this probe does not sample. At
`alpha = 0.95` the constraint would admit `D ~ 24 s` — an 8 s per-call deadline
inside a three-call `CLOSE`, which is essentially the general
`exchange.requests_timeout_s` that §5 exists to reject.

Measurement method: two probes registered through the public `on_candle` port,
bracketing the engine's handler in registration order, so its duration is measured
without instrumenting it. Validated against an injected known answer immediately
before sampling.

---

## 4. `risk.max_position_staleness_s`

> **Renamed at M5a — the document follows the code.** This section was written as
> `max_position_staleness`; the field shipped as **`max_position_staleness_s`**,
> because every other duration in `config.yaml` carries its unit and a duration
> field that omits one is precisely the ambiguity that produced the
> `dispatch_deadline_s` conflation four commits were spent correcting. **The
> working value below is now the shipped default**, and everything else in this
> section — the measurement split, the too-tight/too-loose costs, the status —
> survives unchanged.

**Protects against:** trading on a ledger that no longer describes reality.
Concretely, the three dangerous readers: equity overstated => sizes too large
**and** the daily-loss threshold too generous; the realised loss unbooked; and
`start_cooldown` never called, so "do not re-enter what just stopped you out" is
silently off.

**Too tight costs two things, and the second is the one that matters.** It fires on
a healthy system, so entries are refused constantly. And because the refusal is what
frees budget, a too-tight value makes the refuse-reconcile-trade oscillation the
*normal operating mode* rather than a safety valve. That destroys its signal value:
an operator who sees the staleness line every bar stops reading it, and it is then
unavailable as a warning when it means something.

**Too loose costs:** the window in which a stop can have fired and the bot can still
open a *new* position — sized off overstated equity, with no cooldown, against a
daily-loss threshold that has not heard about the loss.

**Measurement — half is available now, half is not, and the split is stated rather
than blurred.**

- **Now, read-only:** the reconciliation round-trip distribution (`T_recon`) — poll
  a read endpoint on a timer and record latency. Sets the floor precisely.
- **Now, no exchange at all:** the **skip rate** — how often the budget would have
  skipped reconciliation — simulable from the `alpha` sample plus the arithmetic
  below, with nothing dispatching.
- **Not without fills:** how long a stop actually rests before triggering, which is
  what decides what staleness *costs* in practice. Soak quantity; after M5e.

Set it before M5e from the measurable half — `floor = p99(T_recon) + T_min`, times a
headroom multiplier chosen from the simulated skip rate — and **re-derive it after
soak**. The re-derivation is expected, not a surprise.

**Working value: `3 x T_min` (180 s on the shipped config).** That multiplier is a
**policy choice** — "two consecutive budget skips are normal" — not a measurement.
The floor on the shipped config is `60 s + T_recon`, so any value at or below ~63 s
fires on a healthy system.

> **ANNOTATED AT M5l P98 (R5): THE RATIONALE *"two consecutive budget skips are normal"*
> DOES NOT HOLD UNDER STRICT DEDUP (`M5l-072`, PRE-EXISTING).** Under `_is_due`'s strict `>`
> a skipped bar plus two unrefreshed due bars puts the stamp's age at about 3T plus the
> handling time, which is over a bound of 3T, so the multiplier does not follow from the
> rationale it was given. The multiplier is a policy choice and the paragraph says so; what
> it lacked was a mechanism, and `RiskConfig`'s own docstring already says the old rationale
> *"named no mechanism in this code and did not hold under strict dedup"*. **What survives:**
> the 180 s default, which the owner ruled KEPT at `9f188c4` as a policy choice and not a
> measurement; the floor, whose derivation the P70 annotation below supersedes.

**Shipped at M5a as `180.0`.** Its meaning is coupled to the shortest enabled
timeframe and its type is not: an operator who lengthens their shortest bar must
raise this by hand and **nothing checks it**. That asymmetry is deliberate rather
than an omission — a value that fires on a healthy system trains an operator to
skim the line, which is the worse failure direction, and it is then unavailable as
a warning when it means something.

> **ANNOTATED AT M5l (P70, C20): *"nothing checks it"* IS NO LONGER TRUE, here
> or where item 2 of the M5k block below quotes it.** Config load now refuses
> a value below `(1.5 + n - 1) x T + 1.0 s + 5 s`, where:
> - `T` is the shortest enabled timeframe;
> - `n` is `min(max_open_positions, enabled pairs)`;
> - the terms are one bar, the coherence check's half-bar of handling plus the
>   1.0 s transport overrun, one bar per call-cap deferral, and a 5 s margin.
>
> That is 156 s on the committed config (`M5l-084`), and the floor above's
> `60 s + T_recon` is superseded by it. The 5m working copy `M5k-075`
> describes would now be refused at load, not refuse entries at run time.
>
> **The floor bounds the churn-free healthy case only.** A position opening on
> a freed slot sorts first while unstamped, and churn can add deferrals
> beyond `n - 1`; no bound is claimed for it (`M5l-088`, `M5l-092`).
>
> **What survives:** that the value must be raised by hand, since nothing
> raises it for you, and that too tight is the worse direction.

**Status: PLACEHOLDER — NOT MEASURED.**

> **IT NOW HAS A READER, AND THE INSTRUCTION ABOVE WAS NOT CARRIED OUT.**
> Annotated at M5e's rotation; the value, the working figure and the status mark
> are all untouched.
>
> *"Set it before M5e from the measurable half"* — this did not happen. M5e
> landed the reader without setting the number, deliberately and in C2's shape:
> mechanism without a value. So the field is now **enforced arithmetic on an
> unmeasured threshold**, which is strictly better than an unenforced one and
> strictly worse than a measured one, and that is the honest description of what
> shipped.
>
> **The measurable half got harder to take, not easier.** The floor is
> `p99(T_recon) + T_min`, and `T_recon` is itself PLACEHOLDER — so the floor is
> expressed in terms of a second unmeasured number. The only latency samples in
> existence are M5e probe 2's six `get_open_orders` timings, which are
> **bimodal** at roughly 180 ms and 450 ms with nothing between; their mean falls
> in the empty gap and describes no call that happened. Six samples from one host
> bound no tail at all, so they cannot produce a `p99`.
>
> **Who reads it:** `RiskManager._stale_positions`, reached from `evaluate`
> ahead of the committed-risk guard, refusing new entries under
> `RefusalStage.POSITION_STALE`. **Unexercised** — nothing constructs a
> `Position` in `src/`, so no position has ever aged against this value outside
> a test.

> **TWO SENTENCES ABOVE ARE FALSE AT M5f, AND BOTH WERE TRUE WHEN WRITTEN.**
> Annotated rather than corrected: this is a measurement record, and what it
> believed is the point of it.
>
> **1. "The only latency samples in existence are M5e probe 2's six
> `get_open_orders` timings."** M5f timed **twelve more**, on a read-only and a
> write path, and the write path is the one this document had none of.
> `POST /api/v3/orderList/otoco`: 452.4, 471.2, 182.6, 181.7, 451.8, 454.1 ms.
> `GET /api/v3/allOrderList`: 189.9, 459.9, 450.1, 184.1, 182.3, 196.3 ms.
> *(TESTNET, 2026-08-21, six OTOCO placements with a working `LIMIT`+`FOK` 30%
> below the ask, nothing fillable; account digest identical before and after.)*
>
> **What that changes, and what it does not.** The bimodality is CONFIRMED on a
> second endpoint and on a WRITE -- the same ~182 ms / ~452 ms clusters with
> nothing between -- so "their mean describes no call that happened" is now
> measured across three endpoints rather than one. **A placement costs what a
> read costs**, which is the fact any funding rule needs and which this document
> could not previously state. What does NOT change: eighteen samples from one
> host still bound no tail and still cannot produce a `p99`, so the floor
> remains expressed in an unmeasured number and every PLACEHOLDER mark in this
> document stands.
>
> **2. "Unexercised — nothing constructs a `Position` in `src/`."** The
> executor constructs one, at `8ca878e`. The value is still unexercised **by a
> run**, which is a different and weaker claim: no position has aged against it
> outside a test because nothing has RUN, not because nothing can construct one.

> **ITEM 2'S CONCLUSION SURVIVES THE FIRST RUNS; ITS STATED REASON DOES NOT.**
> Annotated rather than corrected, because the two halves expired separately
> and only one of them did.
>
> **The reason is FALSE.** *"Because nothing has RUN"* — two supervised runs
> dispatched on 2026-08-27, the second holding one position for 2h 08m 51s.
>
> **The conclusion still HOLDS, by a mechanism the sentence never named.** No
> position aged against this value because the reconciler kept it fresh.
> MEASURED over run 2's 81 passes: inter-pass gaps of 60, 61, 119, 120 and
> 121 s, so the stamp's worst observed age was **121 s against a 180 s
> threshold** — 59 s of margin. `RefusalStage.POSITION_STALE` did not fire, and
> `_stale_positions` remains **unexercised by a run**, exactly as claimed.
>
> > **ANNOTATED at M5j, on both halves, and each moves in a different
> > direction.**
> >
> > **The correction above has itself been overtaken in scope.** "Two supervised
> > runs dispatched on 2026-08-27" was right and is now far short: a frozen
> > capture of `logs/trading_bot.log` holds **47 distinct pids**, with 12
> > substantial runs in the M5h window, 3 in M5i's and 2 after M5i's close. See
> > `docs/RUN_LEDGER.md`.
> >
> > **The conclusion is STRENGTHENED rather than weakened.**
> > `stage=position_stale` is **zero across the whole capture**, not merely
> > across run 2's 81 passes — so `_stale_positions` remains unexercised by
> > **every** run to date, on far more evidence than the sentence originally
> > rested on. MEASURED at M5j-C's census and re-measured at M5j-DOCS.
> >
> > One observation sharpens the margin claim without changing it. On
> > 2026-09-17 a connection-failure cluster left the gap between successful
> > reconciliation passes at **184 s against the 180 s threshold** — the
> > condition was satisfied and the guard did not fire, because it lives in
> > `RiskManager.evaluate` and no signal arrived in that window. The margin is
> > narrower than run 2 suggested, and what has kept the guard silent is partly
> > that nothing asked it.
>
> **Why annotate a sentence that is still true.** The conclusion now rests on a
> budget that was never contended rather than on the absence of a run, and the
> two fail differently: a second enabled pair, a slower venue or a skipped pass
> moves the first, and nothing moves the second. A later reader re-uses the
> reason, not the verdict. That is `M5f-011`'s shape — a justification going
> stale because nothing at its site re-checks the fact it rests on — reached
> here by the fact being superseded rather than moved.
>
> **PLACEHOLDER — NOT MEASURED stands.** Nothing here samples the quantity the
> number is about.

> **ANNOTATED AT M5k, ON THREE COUNTS, AND THE STATUS DOES NOT MOVE.**
>
> **1. THE GUARD HAS FIRED, ONCE.** The M5j annotation above reads
> *"`stage=position_stale` is **zero across the whole capture** … so
> `_stale_positions` remains unexercised by **every** run to date"*. That was
> true of its capture and is false of the next one. In
> `trading_bot.m5k-close-20260925T182818Z.log`, SHA-256
> `3f7f551cf5c20d62e38cbe789a297f1db0d1871a99388d88e3f3f0f6db797528`,
> `stage=position_stale` occurs **once**: `2026-09-24T19:25:00Z`, `pid=23540`,
> an ETHUSDT `BUY` refused with *"1 open position(s) have not been fully
> reconciled within 180.0s (BTCUSDT)"*. It is in the bytes that capture adds
> to `e747b3e80ce3be4f76da41da7262ef19adacfc3c34b0fcb739b4055dc44c2589`,
> where the count is zero. `docs/RUN_LEDGER.md` §19 records it.
>
> **2. THE COUPLING THIS SECTION WARNS OF HAS AN INSTANCE, `M5k-075`.** *"An
> operator who lengthens their shortest bar must raise this by hand and
> **nothing checks it**."* `M5k-075` records that the owner's working
> `config.yaml` -- uncommitted, and not opened for this annotation -- sets
> `180.0` against a shortest enabled timeframe of 5m, and
> `ReconciliationBudget.dedup_interval` is that timeframe. A pass re-reads a
> position only once its stamp is 300 s old, so a stamp reads stale for the
> 120 s after 180 s on every interval while a position is open. REASONED from
> the code and the config's text. The one refusal in item 1 is consistent with
> it and does not measure it: the guard runs inside `evaluate`, so it can fire
> only on a bar that brings a signal.
>
> **3. RULING A MAKES `POSITION_STALE` THE DESIGNED STEADY STATE OF A HELD
> POSITION.** A held position is never re-stamped, so once its age passes this
> value every entry is refused as `POSITION_STALE` for as long as it is held.
> That is the signal-value cost the "too tight" paragraph names, accepted in
> the ruling's own words: *"The un-cleared position will cross the staleness
> boundary, transitioning entry refusal from `COMMITTED_RISK_UNKNOWN` to
> `POSITION_STALE`."*
>
> **What survives:** the protects-against, both failure directions, the
> measurement split, the working value and its status. **PLACEHOLDER — NOT
> MEASURED stands**: one firing is not a sample of the quantity.

---

## 5. `risk.dispatch_deadline_s`

**Protects against:** an inline handler holding the candle pipeline for the length
of a venue stall. Bounds the whole dispatch sequence, not one call.

**Too tight costs:** a timed-out placement that in fact placed — the ambiguous
write. Recoverable (query by derived IDs, `-2010` as the venue-side idempotence
net), but it is the most expensive path in the system and the recovery leans on an
**unmeasured** classification for order lists.

**Too loose costs:** it fails the coherence constraint below, or passes it by
forcing `max_open_positions` down.

**It must be its own field.** `exchange.requests_timeout_s = 10` is a per-call
timeout for reads; a three-call `CLOSE` sequence at that value is 30 s, and two
pairs closing on the same minute is 60 s — the entire bar, before reconciliation
runs. **Roughly a third of `requests_timeout_s` is the right order of magnitude for
the derived per-call share on the shipped config**, and the constraint below is what
fixes it.

**Definitional, stated once so the two figures cannot be collapsed again.**
`risk.dispatch_deadline_s` — `D` — is the deadline for the **whole dispatch
sequence**, worst case the three-call `CLOSE`, and it is the only configured number.
The **per-call** figure is *derived*: `D` divided by the call count of the longest
sequence, which is what the constraint table's rightmost column reports. On the
shipped config the constraint admits `D <= 10.5 s`, whose derived per-call share is
3.5 s. The sentence above describes that derived per-call figure (~3.3 s against a
10 s general timeout); it has never described `D`. Reading it as `D` gives ~1.1 s per
call inside a three-call `CLOSE` — below plausible venue round-trip, which is the
ambiguous write, manufactured by the budget that exists to prevent it.

**A first-execution cost of order 100–500 ms is paid inside the first dispatch,
and it is an additive term in this budget.** Measured on TESTNET: the composed
decision path costs **~2 ms in steady state** — six full executions across two
runs at 1.2–2.4 ms, statistically indistinguishable from bars producing no signal
at all — but its *first* execution in a process costs far more. Two runs: 485.7 ms
on the first approved signal in one, 29.3 ms in the other with a further 229.1 ms
landing on the first candle instead. **The order of magnitude is stable; the split
and the size are not**, so this is recorded as a range and not a number.

Under M5e the first approved signal is also the first *order*, so this is paid on
top of venue latency, inside `dispatch_deadline_s`, **once per process**. Against
`D = 10.5 s` — the **ceiling** the constraint admits on the shipped config, not a
shipped default — a 485 ms excursion is **4.6%** of the whole dispatch budget spent
before the first byte reaches Binance, and it is larger at any admissible default:
**4.9% at 10.0, 5.4% at 9.0**. Run 2's `evaluate`-attributable 29.3 ms is 0.3% at the
ceiling. What the sample gives is a range from a fraction of a percent to five
percent, not a single figure.

The remedy is **not** to inflate `D`. `D` is not free: the constraint multiplies it
by `P_sim` and trades it against `N_max x T_recon` under a fixed `alpha x T_min`,
so covering a once-per-process cost by widening `D` permanently taxes every
subsequent bar. **The composed path is warmed at boot instead — an M5a decision** —
and the warm-up is timed and logged at boot as its anti-rot measure, because
boot-time code that exists only for timing rots silently and the failure is
invisible until the cost reappears on a real order.

What the evidence does **not** establish is *which* one-off cost this is. First-call
tz-database load in `_roll_day`, `decimal` context materialisation, a lazily
resolved import, or a GC pause coinciding with that bar are not separable without
instrumenting `evaluate` itself. Eliminated by the data: pandas/NumPy frame
building (every bar does it), the logging sink (a refused signal reached
`IntentLogger` in 2.0 ms, 62 bars earlier), and ATR warm-up (a percent stop never
calls it). **"One-off, cause unresolved"** is the honest statement.

**Measurement:** the placement round-trip distribution on Testnet, read-only for
the query half; the write half is measurable from M5c's expiring placements, which
are real submissions that cannot fill.

**Status: PLACEHOLDER — NOT MEASURED.** The coherence constraint below narrows it
but does not produce it — `alpha` is a policy choice and `T_recon` is itself
unmeasured — so the plan above is what settles it, with the cold-path term as an
empirical input.

> **Correction — `D` was mis-cited against its own table. Added at M5a-doc.**
> This section previously read: *"At `D ~ 3.5 s` from the constraint table, a 485 ms
> excursion is 14% of the whole dispatch budget."* The constraint table's `D` column
> reads **10.5 s** on the shipped row; **3.5 s is that row's "per call in a 3-call
> CLOSE" column.** The arithmetic was right for the number quoted
> (485 / 3500 = 14%) and the symbol was wrong.
>
> **Corrected: 485 ms is 4.6% of the constraint ceiling, not 14%** — 4.9% at a 10.0
> default, 5.4% at 9.0, and 0.3% for run 2's 29.3 ms.
>
> **This weakens the motivating fact for warming the composed path at boot, and the
> weakening is stated rather than absorbed.** The case rested on a once-per-process
> excursion consuming a seventh of the dispatch budget; on the corrected number it
> consumes about a twentieth. Taken with the bound recorded below — the warm-up
> removes ~11% of the one-off in one of the two runs — the empirical case is
> materially smaller than it reads.
>
> **What survives:** `D` is not free. The constraint multiplies it by `P_sim` and
> trades it against `N_max x T_recon` under a fixed `alpha x T_min`, so inflating
> `D` to cover a once-per-process cost still permanently taxes every bar. That
> argument never depended on the size of the excursion and is untouched.
>
> **What is now open:** whether a 4.6%-worst-case, partly-unattributed one-off
> justifies boot-time machinery that must be maintained and can rot. The warm-up is
> recorded in `CLAUDE.md`'s **Current state** and sequenced in
> `docs/NEXT_MILESTONE.md`; it is **not** in `CLAUDE.md`'s Locked decisions. It is
> not reopened by this commit, and is to be adjudicated on the corrected number.

> **Bound on what the warm-up removes — added at M5a-doc, not a resolution.**
> The first-execution paragraph says the one-off "is paid inside the first
> dispatch." That is true of run 1 and false of run 2, by this section's own
> numbers. The warm-up removes only the portion attributable to `evaluate`:
> **485.7 ms of 485.7 ms (~100%) in run 1, and 29.3 ms of 258.4 ms (~11%) in
> run 2.** The residual — 229.1 ms landing on the first *candle* rather than on the
> first approved signal — is **unattributed**. It is not inside `evaluate`, so no
> warm-up of the composed path reaches it, and the four-candidate list above does
> not separate it.
>
> **What survives unchanged:** the one-off is real, is once per process, is an
> additive term in this budget, and inflating `D` is still the wrong remedy for it.
> **What is now bounded rather than asserted:** how much of it the warm-up actually
> removes — between ~11% and ~100%, on a sample of two. The cause remains unknown
> and this note does not resolve it.

> **ANNOTATED at M5f — "THREE-CALL `CLOSE`" COUNTS Q-C §4b's THREE *STEPS* AS
> THREE *CALLS*, AND THAT EQUATION IS FALSE.** Nothing above is rewritten, no
> number is changed, and the status mark stands. `D` is still the whole
> sequence and the per-call figure is still derived from it by dividing by the
> call count of the longest sequence. Only the call count is wrong.
>
> **This one annotation covers every site in this document**, rather than
> repeating itself beside each — a duplicate annotation is permanent, and these
> are all one claim. The sites are: §3's *"inside a three-call `CLOSE`"*; §5's
> *"a three-call `CLOSE` sequence at that value is 30 s"*, *"worst case the
> three-call `CLOSE`"* and *"per call inside a three-call `CLOSE`"*; the
> correction block above, which quotes the table's *"per call in a 3-call
> CLOSE"* column; the constraint table's `D` row (*"worst case the 3-call
> `CLOSE`"*) and that column header; and the refusal-message section's *"its
> derived per-call share is `3.0 s`"*.
>
> **Why, from three measured facts, each quoted from where it lives.** Q-C §4b
> on the middle step: *"The confirming query decides what happens next, and it
> reads `executedQty` on each leg, not merely `status`"*. `OrderListEntry` in
> `core/models.py`, MEASURED against a captured payload: *"Q-C section 7's
> compare set (`status`, `executedQty`, `origQty`, legally-sendable prices) is
> therefore not obtainable from a list read-back at all; it needs a per-order
> query per leg."* And `ExchangeClient.get_order` in `core/interfaces.py`,
> MEASURED: *"immediately after a cancel, `get_own_open_orders` returned
> nothing while this endpoint still reported the order as `CANCELED`…
> never-placed, cancelled and filled are indistinguishable from there, and only
> this separates them."*
>
> So the confirm step is **per-leg point queries**: neither a list read-back
> nor an enumeration can serve it, and after a cancel the enumeration is empty.
> The cancel itself is one call — MEASURED at M5c, one cancel collapses the
> whole list — and the sell is one.
>
> **Measured worst cases, in calls.** OTOCO **5** (cancel + three point queries
> + sell). OTO **4**. Unprotected **1**, there being no protection to cancel.
> The recovery-bearing entry path **3** — place, did-it-place?, re-place.
>
> **NO REPLACEMENT PER-CALL SHARE IS STATED HERE.** Whether the confirm step
> queries all three legs or only the two protective ones is **UNRULED** and
> reserved to the project owner; it decides 5 against 4. Writing a divisor
> before that ruling would reproduce the defect this annotation records — a
> number derived from a step count nobody re-checked.
>
> **How it survived.** Every site above rests on a fact established elsewhere,
> and nothing at any of their sites re-checks it. The step-to-call equation was
> written before M5d measured what a list read-back carries and before M5e
> measured that enumeration and point query are different instruments. Ruled by
> the reviewer under delegation, not by the project owner.

> **ANNOTATED AT M5k: THE CLOSE NOW MAKES CALLS AFTER THE SELL, AND "OTOCO 5"
> COUNTS ONLY THE CALLS BEFORE IT.** `M5k-103` MEASURED the executor's call
> list on a close whose `MARKET` sell the venue did not price:
> `[*FULL_CLOSE, "get_order", "get_my_trades"]`. A priced sell ends
> `[*FULL_CLOSE, "get_my_trades"]`: every booking since `651d334` settles the
> sell's fills once before it books. So an OTOCO close is five calls to the
> sell and up to **seven** in all.
>
> **The two added calls are bounded by different budgets**, read from
> `execution/executor.py`. The `get_order` re-read reuses the dispatch-budget
> `CallBounds` sampled before the sell and is not re-sampled after it. The
> `get_my_trades` settlement runs on `settlement_bounds`, which the composition
> root builds as `reconcile_deadline_s` at one attempt, outside `D`. The
> coherence check's settlement term reserves that second call's time. REASONED
> from M5k-103's measured call list and the code; no run has timed either
> call.
>
> **What survives:** the rule that `D` bounds the sequence and the per-call
> share is derived from it; the five-against-four confirm-step question, still
> UNRULED; and every figure above.

> **ANNOTATED at M5h: `D` IS OVERRUN BY 1.0 s ON EVERY CLOSE, BY DESIGN, AND
> THE OVERRUN IS NOW PINNED RATHER THAN MERELY KNOWN.** Nothing above is
> withdrawn — `D = 9.0` is unchanged, its derivation is unchanged, and the
> per-call share stays UNRULED. What is added is the one call the whole-sequence
> bound does not reach.
>
> **MEASURED: the `MARKET` sell is the only venue WRITE in `src/` that cannot be
> handed the dispatch budget.** An AST census over `src/` finds four write call
> sites — two placements, the list cancel, and the sell — and three pass
> `timeout_s`/`attempts`. The cause is the **port**, not the call site:
> `ExchangeClient.create_order` takes a request and nothing else, where
> `BinanceClient.create_order` accepts both. The executor holds the port type, so
> the bounds its own call site computes cannot be handed over. Exactly two write
> methods on the port lack bounds and the other, `cancel_order`, has **zero call
> sites** — so the gap has one live consumer.
>
> **The bound that does apply is the transport's, and it is 10.0 s.**
> `requests_params={"timeout": 10}` reaches `aiohttp` as `ClientTimeout(total=10.0)`.
> Against `D = 9.0` that is an overrun of **1.0 s**, absorbed because
> `DispatchBudget.remaining_s` returns negatives deliberately and charges the
> overrun to the next invocation's share.
>
> **THE 43.5 s FIGURE IS ARITHMETICALLY RIGHT AND MEASURES THE WRONG PATH.** It
> reproduces exactly as `4 x 10.0 + 3.5` — MEASURED, `tenacity 9.1.4` giving
> waits `[0.5, 1.0, 2.0]` with `max=8.0` never binding. But the sell is placed
> with `idempotent=False`, which narrows the retry set to `RateLimitError` alone:
> MEASURED, `asyncio.TimeoutError` translates to `ExchangeConnectionError`, which
> is **not** in that set. So a connection timeout takes **one** attempt and 43.5
> is reachable only when the venue returns 429 on four consecutive attempts, each
> consuming nearly the full 10 s.
>
> **Why that distinction is worth the paragraph:** 43.5 implies the hazard is
> *too many retries*, and it is not — a single attempt already exceeds `D`. Anyone
> who "fixed" this by cutting `retry_attempts` would have left the mismatch
> entirely intact with a 4.3x smaller number to show for it. `CLAUDE.md`'s own
> block is **not** wrong here: it states 43.5 as the worst case *for a write*,
> names `RateLimitError` as its measurement basis, and already observes that a
> write exceeds `D` *"with no retry at all"*. No correction is made to it.
>
> **WHAT LANDED: an envelope, not a clamp.** `AppConfig` gained
> `_check_transport_fits_the_dispatch_deadline`, asserting
> `exchange.requests_timeout_s <= risk.dispatch_deadline_s +
> _TRANSPORT_OVERRUN_TOLERANCE_S`. On the shipped values it holds at **exact
> equality with zero headroom** — `10 <= 9.0 + 1.0` — which is the point: the
> tolerance is sized to the overrun that exists, so any widening is a new fact and
> is refused at config load. No execution-path code changed and no timeout value
> moved.
>
> **THE TRAP IT ALSO CATCHES, recorded because nothing else in this tree would.**
> MEASURED against `aiohttp 3.14.2`: a bare-number per-request `timeout` is coerced
> to `ClientTimeout(total=n)` which **replaces** the session's `DEFAULT_TIMEOUT`
> wholesale rather than overlaying it, so the library's `sock_connect=30` is
> **discarded**. At 10 that is harmless because 10 is stricter than the 30 it
> displaced; above 30 the connect phase is silently *looser* than with no
> per-request timeout at all. The envelope refuses such a value first at today's
> deadline — but only because of a neighbouring number, so the guard is
> conditional and is written down as such rather than trusted.
>
> **WHAT IS NOT CLOSED.** A clamp would make this *worse* before better: shortening
> the client-side abort from 10.0 s to `<= 9.0` widens the window in which an
> abandoned sell still lands at the venue. MEASURED, by absence — no `wait_for`,
> no `asyncio.timeout`, no `.cancel()` anywhere in `execution/` or the two exchange
> modules — nothing cancels an in-flight request, so expiry merely stops waiting.
> `dispatch_deadline_s` is not a timer at all: it is sampled before a call and
> never during one. Widening the port is therefore a ruling about
> `CLAUDE.md`'s *"a budget may refuse to BEGIN work; it must never abandon a write
> in flight"*, not an implementation detail, and it is **reserved to the project
> owner**.

---

## 6. `risk.reconcile_deadline_s`

**Protects against:** one slow position query consuming the reconciliation floor
and starving the rest of the pass.

**Too tight costs:** positions repeatedly time out and their stamps never advance,
which drives the staleness refusal — the safety valve firing for a reason unrelated
to staleness.

**Too loose costs:** with `max_open_positions` positions to visit, the pass will not
fit in its floor, and oldest-first iteration degrades from "graceful" to "only ever
reaches the oldest one".

**Measurement:** `v3_get_order_list` latency distribution against Testnet. Read-only,
no order.

**Working value: 3 s.**

**Status: PLACEHOLDER — NOT MEASURED.**

> **THE CALL THIS NUMBER IS BUDGETED FROM CANNOT RETURN WHAT RECONCILIATION
> NEEDS, and the correction runs CHEAPER rather than dearer.** Annotated at
> M5d; the working value is untouched, because what changes is the call it
> prices, not the latency of that call.
>
> `T_recon` is defined below as "one `v3_get_order_list` per position".
> **MEASURED at M5d: that endpoint returns each leg as an identity triple** --
> `{symbol, orderId, clientOrderId}`, no `status`, no `executedQty`, no
> `origQty`, no prices. Q-C §7's compare set is not in it, at any cost.
>
> **`get_open_orders` is where the compare set lives**, and it returns full
> order objects for **all three legs including pendings in `PENDING_NEW`**
> (MEASURED at M5d against a live OTOCO). Crucially it is keyed by **symbol**,
> not by position, and §6's `tb1-` prefix separates our legs from everyone
> else's in the result.
>
> **So the per-position term is the wrong shape.** One call per SYMBOL is
> amortised across every position on that symbol, where `N_max x T_recon`
> charges one call per POSITION. On the shipped `config.yaml` -- two symbols,
> `max_open_positions = 3` -- the constraint currently reserves for three calls
> where two suffice, so the coherence budget has headroom nobody has spent.
>
> **A mid-milestone finding briefly proposed the opposite** -- one list query
> plus one per-order query per leg, four calls per position -- and it was
> wrong: it measured correctly that the read-back is the wrong endpoint and
> then priced the wrong replacement. Recorded because the erroneous figure is
> the more alarming one, and a reader meeting it first should know it was
> superseded by measurement rather than by preference.
>
> **NOT re-derived here.** Restating the constraint needs the reconciler's real
> shape -- how many symbols it visits per pass, and whether a pass is
> per-symbol or per-position -- which is the milestone that builds it. What
> this annotation fixes is the DEFINITION the number is attached to, so the
> next derivation does not start from a call that cannot answer.

> **THE RECONCILER'S REAL SHAPE IS NOW KNOWN, and the annotation above asked
> for exactly it.** Added at M5e's rotation. The value and its status mark are
> untouched; what follows answers the question left open, and does not re-derive
> the constraint.
>
> **A pass is per-SYMBOL**, one `get_own_open_orders` per due symbol, and
> positions are keyed by symbol on `Portfolio` — so at the position limit the
> symbol count and the position count coincide, and the headroom the annotation
> above identified is **zero exactly when it would be needed**. It exists only
> where `max_open_positions` exceeds the number of configured pairs.
>
> **The number now bounds two things, not one.** M5e's driver derives from it
> the per-call `timeout_s` **and**, through `max_open_positions`, a total call
> count for the whole reconciliation phase — the pass plus the point queries
> that resolve absent legs, which the annotation above did not know would exist.
> `attempts` is forced to 1 by `attempts x timeout_s <= T_recon`; splitting the
> deadline into a per-attempt share would be a tail claim the six bimodal
> samples cannot support.
>
> **One consequence is recorded in `NEXT_MILESTONE.md` rather than here**, since
> it is a config relation and not a number: completing an `L`-leg position costs
> `1 + L` calls, so `max_open_positions >= L + 1` where `L` is the count of
> enabled protective levels. The coherence constraint below cannot catch a
> violation — `n_max` carries a positive coefficient, so **lowering** the limit
> only loosens the inequality.
>
> **Still NOT re-derived.** The constraint's arithmetic is unchanged and no
> figure here moves. Both statuses stay PLACEHOLDER.

> **ANNOTATED AT M5k: THE NUMBER NOW BOUNDS THREE THINGS.** The annotation
> above counts two: the per-call `timeout_s` of a reconciliation call, and the
> phase's total call count. The third is **the settlement fetch at every
> booking site.** `engine/modes.py` builds the executor's `settlement_bounds`
> as `timeout_s=settings.config.risk.reconcile_deadline_s, attempts=1`, so
> Site A's settlement after the bot's own sell and Site B's at resolution both
> run at `T_recon`. The reconciliation driver's settlement, made in
> `_book_exits`, is bounded at `reconcile_deadline_s` and one attempt as well.
> It runs outside the phase's `max_calls` (`M5k-060`), and the coherence
> check's third term, `min(N_max, P_sim) x T_recon`, is what reserves its time.
>
> **What survives:** the value, its PLACEHOLDER status, and the two readings
> above. A too-tight value now has a third cost beside the staleness one: a
> settlement that times out defers the booking, and at Site B each deferral
> spends one of §7's bars.

> **ANNOTATED AT M5l: *"Working value: 3 s"* IS NOT THE COMMITTED VALUE FROM
> `9f364dd`.** The owner's commit *"config: operator settings for testnet
> runs"* sets `reconcile_deadline_s: 2.3` and enables ETHUSDT/5m beside
> BTCUSDT/1m. **The status is unchanged: PLACEHOLDER -- NOT MEASURED.** 2.3
> is not a sample of anything.
>
> **What 2.3 buys is budget, not measurement (`M5l-033`).** RENDERED by
> validating the committed config at `9f364dd` through `AppConfig`, reading
> the committed blob and writing nothing: accepted at `2 x 9.0 + 3 x 2.3 +
> 2 x 2.3 = 29.5 s` against `0.5 x 60 = 30.0 s`. The same config with
> `reconcile_deadline_s = 3.0`, in memory only, is REFUSED at 33.0 s, with
> the check's own message. So 2.3 is the value that brings the committed
> two-pair config inside the budget, with 0.5 s to spare, and the
> "too tight" cost above -- timeouts that stop stamps advancing and defer
> settlements -- is now the one to watch.
>
> **What survives:** everything above; 3 s stays the working value this
> section reasoned about.

> **ANNOTATED AT M5l (P61): MEASURED, ONE SESSION; WORKING VALUE 2.3 s, KEPT
> BY THE OWNER ON THAT DATA.** Annotated in place; nothing above is rewritten.
>
> **The measurement re-points (`M5l-038`).** *"Measurement:
> `v3_get_order_list` latency distribution against Testnet"* names a call
> reconciliation does not make. At `1f4a718` a pass makes, per position, one
> `get_own_open_orders(symbol)` (GET `openOrders`, `reconciliation.py`'s
> `reconcile_open_positions`), one `get_order(symbol, client_order_id)` (GET
> `order`) per unresolved leg in `resolve_unresolved_legs`, and one
> `get_my_trades(symbol, order_id)` (GET `myTrades`) per bookable exit in the
> driver's `_settle`. Those three are what is measured. The coherence table's
> `T_recon` row, *"one `v3_get_order_list` per position"*, is re-pointed the
> same way.
>
> **The result (`M5l-039`).** Measured through the bot's own `BinanceClient`,
> `attempts=1`, 100 samples of each call at least 1 s apart, BTCUSDT, Testnet,
> one session from this machine's network, 2026-09-27T04:18:47Z to
> 04:20:37Z, peak `x-mbx-used-weight-1m` 825. openOrders p50 0.156 s, p99
> 0.467 s; order p50 0.162 s, p99 0.460 s; myTrades p50 0.416 s, p99 0.458 s.
> **Max 0.467 s over all 300; zero errors, zero timeouts; zero samples over
> 2.3 s and zero over 3.0 s.** Bimodal, at about 0.15 s and 0.44 s -- the
> same shape as M5e probe 2's six timings.
>
> **The status changes from PLACEHOLDER -- NOT MEASURED to MEASURED, ONE
> SESSION.** One session from one network says nothing about tails under
> load or from another host, which is what "one session" scopes out.
>
> **The working value is 2.3 s, and the project owner kept it on that data.**
> 2.3 remains a choice rather than a sample -- it is what fits the committed
> config's budget -- and the data shows it clears the observed maximum by
> about 4.9x.
>
> **The budget's reconciliation terms bound the worst-case pass exactly
> (`M5l-046`).** Per pass the enumeration and the point queries share
> `max_calls = max_open_positions` calls, and settlement adds at most
> `min(N_max, P_sim)`, each call at `T_recon` with one attempt: `(N_max +
> min(N_max, P_sim)) x T_recon`, 11.5 s on the committed config, which is the
> coherence check's two reconciliation terms with nothing over. The call cap
> can defer completing a two-leg position to a later pass; it cannot lengthen
> one. At P59's p99 the realistic pass is about 2.3 s against that 11.5 s.
>
> **Superseded above by this block, each listed by content:** the
> *"Measurement:"* line; *"Working value: 3 s."*; *"Status: PLACEHOLDER --
> NOT MEASURED."*; the M5e block's *"a tail claim the six bimodal samples
> cannot support"* (300 samples now exist, and the argument for one attempt
> is unchanged) and its *"Both statuses stay PLACEHOLDER"* (this one no
> longer); the M5k block's *"What survives: the value, its PLACEHOLDER
> status"*; and the block immediately above's *"The status is unchanged:
> PLACEHOLDER -- NOT MEASURED"* and *"3 s stays the working value this
> section reasoned about"*. **What survives:** every reason above, the
> too-tight and too-loose costs, and *"2.3 is not a sample of anything"*.

---

## 7. `_SETTLEMENT_RETRY_BARS` — the settlement retention bound

> **Added at M5k's rotation.** The six sections above were written at M5-0;
> this one records a number the project owner ruled at M5k (Variant L), in the
> shape the others use.

**Type:** a module constant, not a config field — `_SETTLEMENT_RETRY_BARS:
Final = 5` in `execution/executor.py`, value read from the code. Its comment
there: *"How many of the symbol's OWN candles a close whose sell FILLED may wait
for its settlement before it is dropped unbooked at CRITICAL, outcome
`settlement_timeout`. Ruled by the project owner: five bars of the symbol's
timeframe, counted from the first deferral."*

**What it counts.** `OrderExecutor._settlement_deferrals` maps a symbol to the
number of that symbol's own candles seen since its close first deferred
settlement. The first deferral at either booking site sets it; only a candle of
that symbol advances it; `_release_close` clears it, and so does `_hold_close`,
because a held close is not a deferral (R2). At the bound the pending record is
dropped unbooked at `CRITICAL`, `close_record_resolved`, outcome
`settlement_timeout`.

**Protects against:** a filled close whose fee never becomes readable holding
its pending record — and with it the symbol's `close_pending` refusal and the
position's untrusted protection — for the life of the process.

**Too tight costs:** a trade whose fills the venue would have returned a bar
later is dropped unbooked, and an operator must enter it by hand. The ledger is
then short until they do.

**Too loose costs:** the symbol stays unable to close, and entries stay refused
portfolio-wide on the untrusted position, for longer before anyone is told.

**THE STALLED-FEED LIMIT, stated so it is not mistaken for a wall-clock
bound.** Quoted from the tracker's comment: *"The count is of the symbol's own
candles, so if that symbol's feed stops, its count stops too, and its record is
held until the feed resumes or the process restarts -- while retries go on
during other symbols' candles."* Five bars is 5 minutes on a 1m symbol and 75
minutes on a 15m one, and unbounded on a symbol whose feed has stopped.

**In memory only.** After a restart there is no `Position`, so a restored close
classifies `POSITION_ABSENT`, fetches no settlement, and is released on the
first candle; the count is not persisted and does not need to be.

> **ANNOTATED AT M5l P82 (C32b-3): "After a restart there is no `Position`" IS
> NO LONGER TRUE OF A CLOSE WHOSE POSITION'S RECORD IS ON DISK.** Boot reads
> that close's sell: a filled sell is booked ledger-only at boot, or held
> (Q5(b)), and the close record is removed, so no restored close of that kind
> enters the count. A sell that never sold, with the protection cancelled and
> the base held, is sold again by R3 and its record removed. A close beside a
> position restored on a live list keeps its record, which Site B releases on
> the first candle. **What survives:** the count is in memory only and resets
> at a restart, and a close with no position record beside it is still
> released unbooked on its first candle.

**Measurement.** How long the venue takes to return a filled order's fills from
`myTrades` after the fill. Nothing in this repository has measured it: the only
`myTrades` captures were read long after their fills.

**Working value: 5.**

**Status: PLACEHOLDER — NOT MEASURED.**

> **ANNOTATED AT M5l P93 (C47): THE NUMBER IS NOW SHARED, AND TWO SENTENCES
> ABOVE STOP BEING TRUE.** *"`_SETTLEMENT_RETRY_BARS: Final = 5` in
> `execution/executor.py`"* is false: that line reads `_SETTLEMENT_RETRY_BARS:
> Final = SETTLEMENT_RETRY_LIMIT`, and the value, **5**, is
> `bookability.SETTLEMENT_RETRY_LIMIT`, which the reconciliation driver also
> reads (P-3b, the owner's P92-4). And *"a module constant, not a config field"*
> is true of both names. **The driver reads it as FAILED SETTLEMENT PASSES, not
> bars,** counted on `Position.failed_settlement_passes`; at the bound it HOLDS
> the position at `CRITICAL` (`settlement_timeout_held`) where the executor
> RELEASES it unbooked. One pass is one due-position read, which is one
> shortest-timeframe bar on a healthy feed. **What survives:** the unit
> description, the stalled-feed limit and the in-memory-only count for the
> executor, and the status -- still PLACEHOLDER, still not measured.
>
> **The executor's read count at the bound is SIX, not five** (`M5l-216`):
> Site A reads once at the sell, then five bars of the symbol's own candles
> each read, and the read on the fifth is the one that drops. Pinned by
> `test_a_deferred_close_is_read_six_times_before_it_is_dropped`. REPORTED, not
> changed: the ruling's wording, *"five bars of the symbol's timeframe,
> counted from the first deferral"*, is met by it.
>
> **ANNOTATED AT M5o P164 (C5), under R-OG-1: THE EXECUTOR NO LONGER DROPS AT THE
> BOUND, AND THREE SENTENCES ABOVE STOP BEING TRUE OF IT.** *"before it is dropped
> unbooked at CRITICAL, outcome `settlement_timeout`"* (the code comment as quoted),
> *"At the bound the pending record is dropped unbooked at `CRITICAL`"* and *"Too
> tight costs: a trade whose fills the venue would have returned a bar later is
> dropped unbooked, and an operator must enter it by hand"* are false of the
> executor. At the bound, with a position held, the sale is RECORDED on it as a
> pending booking whose own fills are unmeasured, the close record is released, and
> the reconciliation driver reads the sale by its order id until it settles or a
> ceiling of 8 attempts raises one `CRITICAL` naming the leg. With no position the
> sale is recorded as an orphan sale and held. So the bound's cost when too tight
> is now a WARNING and a few more reads, not a trade missing from the ledger. The
> read count of six at the bound, and `test_a_deferred_close_is_read_six_times_...`
> whose name still says "dropped", are unchanged. **What survives:** the unit
> (the symbol's own bars), the stalled-feed limit, the in-memory-only count, and
> the status: still PLACEHOLDER, still not measured. A PARTIAL fill keeps its
> current handling until H5 (R-OG-1 (c)).
>
> **ANNOTATED AT M5o P166 (C5), under R-OH: *"A PARTIAL fill keeps its current handling until H5"* IS NO LONGER TRUE AT THE
> EXECUTOR.** At Site A and at Site B a partial sale's own fills are now settled ONCE and its executed part is booked
> (`Portfolio.book_partial_exit`), the position is kept and the remainder is sold one attempt per bar (section 8 below). The
> settlement is the same read as a whole sale's and defers through the same path and the same five-bar bound. **What survives:**
> the unit, the stalled-feed limit, the in-memory-only count and the placeholder status; and the driver and the boot meet a
> partial leg as before until P166's C6 and C7.

---

## 8. `REMAINDER_ATTEMPT_LIMIT` -- the attempts to sell a partly executed exit's remainder

**Status: PLACEHOLDER -- NOT MEASURED.** Added at M5o P166 (C5), for the owner's R-OH (2) and (4).

**Type:** a module constant, `REMAINDER_ATTEMPT_LIMIT: Final = 5` in `execution/remainder.py`; not a config field. **What it
bounds:** after an executed part of an exit is booked, the executor sells the remainder with `MARKET` orders, ONE attempt per bar of
the symbol's own candles (`OrderExecutor._complete_exit`), every attempt counting -- a failed one, one that executed nothing, an
unknown outcome and a partial one alike. After the fifth the position is HELD, once, at `CRITICAL` (`remainder_unsold_held`), the
executed parts already booked, and entries stay refused.

**Why five, and it is reasoning and not a sample.** An extra attempt is the intended exit again, so it costs a fee and slippage the
exit was always going to pay; each partial attempt shrinks the remainder, so the bound is on stalling and not on progress; five
matches `bookability.SETTLEMENT_RETRY_LIMIT` and `_SETTLEMENT_RETRY_BARS`, so an operator reads one number, "five bars"; and the
S4 cost of failing closed was 43 hours of refused entries (order 5431129), which argues against a bound below the settlement one.

**Too tight costs** a held position and a manual sale where one more bar would have filled it. **Too loose costs** more bars of an
unprotected position and refused entries while a thin book is retried. **The count is IN MEMORY ONLY**: a restart is the
operator's retry, as for `failed_settlement_passes`. **UNMEASURED:** how many attempts a thin Testnet book needs; nothing has
sold a remainder at a venue. The owner's to change.

> **ANNOTATED AT M5o P167 (C10): THE BOUND IS RATIFIED AT 5, AND "THE OWNER'S TO CHANGE" HAS BEEN EXERCISED ONCE, TO KEEP IT.** The
> owner's R-OH-1 (2), verbatim: *"The attempt bound is 5, one attempt per bar of the position's own timeframe; H7 measures it."*
> The status line above, **PLACEHOLDER -- NOT MEASURED**, stays true of the evidence and is now a ruled number rather than the
> executing session's proposal. **What survives:** every sentence above about what it bounds and what too tight and too loose
> cost, and that it is unmeasured: H7 is the item that measures it. `docs/RUN_LEDGER.md` section 112 read three real partly
> executed stops (the market-type `STOP_LOSS` legs filled 8.995, 14.554 and 14.099 percent below their triggers), but no remainder
> was sold by the bot at a venue, so the number of attempts a thin book needs is still unobserved.

---

## The coherence constraint

Per **candle-handler invocation** — the right unit, because two pairs whose bars
coincide produce two back-to-back invocations, each with a full budget:

```
P_sim x D  +  N_max x T_recon  <=  alpha x T_min
```

> **ANNOTATED AT M5k: A THIRD TERM, SETTLEMENT, IS ADDED BY THE PROJECT OWNER'S
> RULING.** The check now reads
> `P_sim x D + N_max x T_recon + min(N_max, P_sim) x T_recon <= alpha x T_min`.
> The formula above stays standing, because it was true when decided. The
> reason in one line: **a settlement fetch per exiting position is real work
> the check did not count.** Each fetch is bounded by `T_recon` at one
> attempt, and `min(N_max, P_sim)` caps the positions that can exit on one
> bar, because positions are keyed by symbol. On the committed single-pair
> `config.yaml` the check reads 21.0 s against 30.0 s; two 1-minute-led pairs
> at `T_recon = 3.0` read 33.0 s and are refused.

> **ANNOTATED AT M5l P89 (C41, P-3o): THE RECONCILIATION TERM COUNTS THE CALL
> CAP, `max(N_max, L + 1)`, NOT `N_max`.** Three sentences in this document
> say otherwise, each true when written and listed here by content. The
> formula above and its M5k restatement, *"`N_max x T_recon`"*; the M5e
> annotation's *"`max_open_positions >= L + 1` where `L` is the count of enabled
> protective levels. The coherence constraint below cannot catch a violation"*;
> and the `M5l-046` paragraph's *"`max_calls = max_open_positions` calls ...
> `(N_max + min(N_max, P_sim)) x T_recon`, 11.5 s on the committed config"*.
> Now the cap is `RiskConfig.reconcile_call_cap`, the validator reserves
> `reconcile_call_cap x T_recon`, and the position limit no longer has to
> cover `L + 1` because the cap does. **Unchanged:** the settlement term,
> `min(N_max, P_sim) x T_recon`, which counts positions that can exit on one
> bar; every configuration with `N_max >= L + 1`, including the committed one
> (11.5 s of reconciliation terms, 29.5 s in all); and the figures in this
> document. A single-position config with a take-profit now loads and is
> budgeted at 3 reconciliation calls plus 1 settlement.

| Symbol | Meaning | Source |
|---|---|---|
| `D` | `risk.dispatch_deadline_s` — the whole sequence, worst case the 3-call `CLOSE` | config |
| `T_recon` | `risk.reconcile_deadline_s` — one `v3_get_order_list` per position | config |
| `N_max` | `risk.limits.max_open_positions` | config |
| `P_sim` | enabled pairs whose bars can close in the same instant; worst case, all of them | derived from `trading.pairs` |
| `T_min` | shortest enabled timeframe, via `timeframe_to_ms` | derived from `trading.pairs` |
| `alpha` | headroom factor, §3 | constant |

Reconciliation does **not** carry `P_sim`, because passes are deduplicated by
`last_reconciled_at`: the second invocation on a coinciding minute finds every stamp
fresh and does nothing. Dispatch does, because two pairs can each emit a signal on
the same minute.

### Worked, on the shipped `config.yaml`

`pairs` = BTCUSDT/**1m**, ETHUSDT/**5m**, both enabled => `T_min = 60 s`,
`P_sim = 2` (they coincide every fifth minute). `max_open_positions = 3`.
`alpha = 0.5` => budget 30 s.

| `T_recon` | Reconciliation (N=3) | Left for dispatch | `D` (P=2) | Per call in a 3-call CLOSE |
|---|---|---|---|---|
| 2 s | 6 s | 24 s | 12.0 s | 4.0 s |
| **3 s** | **9 s** | **21 s** | **10.5 s** | **3.5 s** |
| 5 s | 15 s | 15 s | 7.5 s | 2.5 s |

> **ANNOTATED AT M5k: THE COMMITTED `config.yaml` HAS NOT HAD THIS SHAPE SINCE
> 2026-08-27.** Read from the committed blob, `git cat-file -p
> HEAD:config.yaml` (blob `362029e5e54aa259ece3758bd923bea8e141a0b8`): BTCUSDT/1m
> **enabled**, ETHUSDT/5m **disabled**, `max_open_positions = 3`,
> `dispatch_deadline_s = 9.0`, `reconcile_deadline_s = 3.0`. The commit that
> changed it is `50691b3`, subject *"config: disable ETHUSDT for the first
> supervised run"*; at its parent both pairs are enabled, read the same way.
>
> **So on the committed file `P_sim = 1`, not 2.** `T_min` is still 60 s and
> the budget still 30 s. Under the check as it now reads -- the settlement term
> is annotated at the formula above -- the committed values give
> `1 x 9.0 + 3 x 3.0 + min(3, 1) x 3.0 = 21.0 s` against 30.0 s, the figure the
> commit that added the term reports. The owner's working copy differs from the
> committed file and is not read here.
>
> **What survives:** the table as arithmetic for two pairs that can close on
> the same minute, which is still the case the check has to refuse or admit,
> and every row of it for the two-term formula it was computed under.

> **SUPERSEDED AT `9f364dd`: THE COMMITTED FILE HAS THIS SHAPE AGAIN.** The
> annotation immediately above -- ETHUSDT/5m **disabled**, *"`P_sim = 1`, not
> 2"*, 21.0 s -- was true of the blob it read and is false from the owner's
> commit *"config: operator settings for testnet runs"*: both pairs are
> enabled, so `P_sim = 2`, and `reconcile_deadline_s` is 2.3. The same
> supersession covers the formula annotation's *"On the committed
> single-pair `config.yaml` the check reads 21.0 s"*. RENDERED at `9f364dd`,
> three terms: `2 x 9.0 + 3 x 2.3 + 2 x 2.3 = 29.5 s` against 30.0 s,
> accepted; at `T_recon = 3.0` refused at 33.0 s (`M5l-033`, and §6).
>
> **AND THE `10.5 s` CEILING IS FALSE, independently of this commit
> (`M5l-034`).** Four places in this document state that the constraint
> *admits* `D <= 10.5 s` on the shipped config: §5's *"On the shipped config
> the constraint admits `D <= 10.5 s`"*, its *"Against `D = 10.5 s` -- the
> **ceiling** the constraint admits on the shipped config"*, the correction
> block's *"reads **10.5 s** on the shipped row"*, and the refusal section's
> *"`9.0` sits **1.5 s under the 10.5 s ceiling**"*. That is the two-term
> formula at `T_recon = 3.0`; the check has had a settlement term since
> `e511e6d`. RENDERED at `9f364dd`, varying only `dispatch_deadline_s` in
> memory: 9.25 accepted, 9.26 refused. **The ceiling on the committed config
> is 9.25 s**, and `D = 9.0` sits 0.25 s under it. One annotation for all
> four, because they are one claim.
>
> **What survives:** the table as two-term arithmetic, as above, and every
> percentage §5 computes from 10.5 s as arithmetic on that number.

### Where it is enforced

An `AppConfig` `model_validator(mode="after")` — **not** `RiskConfig`, which cannot
see `trading.pairs`. Pure, runs at config load, costs no round trip, fails before any
client exists: the same posture as `_pair_timeframes`' duplicate-symbol refusal.
`config/models.py` importing `timeframe_to_ms` from `utils/helpers` opens no cycle.

> **BUILT at M5a as `_check_dispatch_budget_fits_the_bar`, exactly as specified
> here, plus two things this section did not anticipate.**
>
> **`alpha` lives as a module constant beside the validator, not as a config
> field.** §3 sets its value but never says where it should live. It is a property
> of the pipeline's headroom policy, not of an operator's account, so exposing it
> would invite tuning the safety margin rather than the thing breaching it. Its
> docstring carries the word **BOUNDED** and points back at §3, because BOUNDED is
> the one status a reader must not read as MEASURED.
>
> **An empty enabled-pair list is VACUOUSLY SATISFIED and returns early — this is
> not an oversight and must not be "fixed" into a refusal.** There is no pipeline
> to overrun and `T_min` is undefined rather than zero. `engine.modes.live_system`
> already refuses an empty enabled-pair set *at boot*, with a message about the
> operational consequence; refusing here too would give one configuration two
> different errors depending on which check ran first, and would move a boot
> refusal into config load where `main.py` reports it on a different stream.
>
> It is also the case that would have broken the suite: `tests/conftest.py` writes
> no `trading:` key at all, so `pairs` falls to its default empty list on **every**
> config-loading test, and a naive `min()` over enabled pairs raises on all of
> them.

### The refusal message

Worked with **`dispatch_deadline_s = 11.0`**, chosen *because it breaches*: it
illustrates the refusal and is **not a proposed default**.

> **The default is no longer open — M5a shipped `9.0`.** This paragraph used to
> end *"The shipped default is an open decision this document does not settle."*
> It is settled: `9.0` sits **1.5 s under the 10.5 s ceiling** the constraint
> admits on the shipped pair list, and its derived per-call share is `3.0 s`. The
> `11.0` above stays exactly as written — it is the *breaching* example, its whole
> job is to be refused, and replacing it with the shipped value would make the
> worked message one that is never emitted, which is the defect this section was
> rewritten to fix in the first place.
>
> **What survives:** everything else here, including that `D` is the whole-sequence
> deadline and `3.0 s` is derived from it rather than configured. **The message
> below is now the text the code actually emits** — verified by a test that asserts
> each of its four inputs appears — rather than a specification of one.

```
risk.dispatch_deadline_s = 11.0 x 2 pair(s) that can close simultaneously,
plus risk.reconcile_deadline_s = 3.0 x limits.max_open_positions = 3,
is 31.0s. That exceeds 50% of the shortest enabled timeframe
(BTCUSDT/1m = 60s, budget 30.0s).

The signal handler runs inline on the candle pipeline, so a bar closing
while it is still working is missed and never backfilled -- and a gap
re-masks ATR to NaN long after warmup, disabling ATR stops on that pair.

Lower risk.dispatch_deadline_s, lower risk.limits.max_open_positions, or
configure a longer shortest timeframe in config.yaml.
```

The previous worked example used `10.0`, giving `2 x 10.0 + 3 x 3.0 = 29.0s` against
a 30.0s budget; the constraint is `<=`, so 29.0 passes and the message would never
have been emitted for its own numbers.

> **ANNOTATED AT M5k: "THE MESSAGE BELOW IS NOW THE TEXT THE CODE ACTUALLY
> EMITS" HAS BEEN FALSE SINCE `e511e6d`**, the commit whose subject begins
> `feat(execution): refuse a second close while one is pending, count
> settlement`. It added a settlement clause to the first sentence and two
> remedies to the last. The text the code emits at HEAD, for this section's own
> inputs -- `dispatch_deadline_s = 11.0`, both pairs enabled,
> `reconcile_deadline_s = 3.0`, `max_open_positions = 3` -- rendered by
> validating those values through `AppConfig` rather than transcribed:
>
> ```
> risk.dispatch_deadline_s = 11.0 x 2 pair(s) that can close simultaneously, plus risk.reconcile_deadline_s = 3.0 x limits.max_open_positions = 3, plus settlement at risk.reconcile_deadline_s = 3.0 x 2 position(s) that can exit on one bar, is 37.0s. That exceeds 50% of the shortest enabled timeframe (BTCUSDT/1m = 60s, budget 30.0s).
>
> The signal handler runs inline on the candle pipeline, so a bar closing
> while it is still working is missed and never backfilled -- and a gap
> re-masks ATR to NaN long after warmup, disabling ATR stops on that pair.
>
> Lower risk.dispatch_deadline_s, lower risk.reconcile_deadline_s, lower
> risk.limits.max_open_positions, enable fewer pairs, or configure a longer
> shortest timeframe in config.yaml.
> ```
>
> The first line is one line because the code builds it without a break. So
> `11.0` is refused at 37.0 s where the block above says 31.0 s, and the
> `10.0` of the paragraph above -- 29.0 s under two terms -- is now refused
> too, at `20.0 + 9.0 + 6.0 = 35.0 s`.
>
> **What survives:** the choice of a breaching example, the middle paragraph
> word for word, and the reason the example was rewritten in the first place.
> The block above stays as the M5a text it was.

> **ANNOTATED AT M5l (P68, C16): THE M5k BLOCK ABOVE IS NO LONGER WHAT THE
> CODE EMITS, AND ITS "the middle paragraph word for word" NO LONGER
> SURVIVES.** C16 prints every term and the total exactly, never rounded
> (`M5l-065`). It also replaced the middle paragraph, whose *"is missed"* and
> *"a gap re-masks ATR to NaN"* were both wrong (`M5l-073`, `M5l-064`).
> Rendered through `AppConfig` for the same inputs, and not transcribed:
>
> ```
> risk.dispatch_deadline_s = 11.0 x 2 pair(s) that can close simultaneously = 22.0s, plus risk.reconcile_deadline_s = 3.0 x limits.max_open_positions = 3 = 9.0s, plus settlement at risk.reconcile_deadline_s = 3.0 x 2 position(s) that can exit on one bar = 6.0s, is 37.0s. That exceeds 50% of the shortest enabled timeframe (BTCUSDT/1m = 60s, budget 30.0s).
>
> The signal handler runs inline on the candle pipeline, so a bar closing
> while it is still working waits in the stream's queue and is handled late;
> if the wait lasts long enough for that queue to fill, the socket is torn
> down and every bar still queued is lost and never backfilled. A lost bar
> leaves no NaN to warn anyone: the indicators count rows, not time, so SMA
> and ATR silently span the gap.
>
> Lower risk.dispatch_deadline_s, lower risk.reconcile_deadline_s, lower
> risk.limits.max_open_positions, enable fewer pairs, or configure a longer
> shortest timeframe in config.yaml.
> ```
>
> **What survives:** the breaching example, its total of 37.0 s, the
> remedies word for word, and both blocks above as the text they were.
