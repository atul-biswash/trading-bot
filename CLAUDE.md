# Binance Spot Trading Bot

Production-grade automated Binance Spot trading bot in Python. **Treat this as
software that will eventually manage real money.** Every design decision
prioritises correctness, safety and robustness over speed of development.

Detailed build history: `docs/PHASE_HISTORY.md`
Current task: `docs/NEXT_MILESTONE.md`
Protective-order contract: `docs/QC_PROTECTIVE_ORDERS.md`

---

## Working method — non-negotiable

1. **One milestone at a time.** Finish and verify before moving on. If a task is
   too large, split it and do the first part only.
2. **Design before code.** Explain the approach, why it was chosen, and the
   alternatives — then stop and wait for my confirmation before implementing.
   If you see a better architecture than the one I proposed, say so first.
3. **Verify empirically.** Introspect the real code before relying on any API,
   shape or contract. Never assume a signature. Confirm the green baseline
   *before* changing anything.
4. **Never skip testing. Never trade code quality for speed.**
5. End every milestone with: summary of work, next recommended step, potential
   improvements — then stop for confirmation.

Standards: Clean Architecture, SOLID, DRY, KISS, PEP 8, full type hints, proper
exception handling. No hardcoded secrets — `.env` for secrets, `config.yaml` for
behaviour.

---

## The money rule — the single most important invariant

**Money is `Decimal` in the domain, never `float`.** Enforced, not documented:

```python
Money = Annotated[Decimal, BeforeValidator(_reject_float)]   # core/models.py
```

Every price, quantity and balance field uses it. Constructing one from a `float`
raises `ValidationError`. `numpy.float64` is caught by the same check — it is a
`float` subclass and is what `DataFrame.iloc` returns, which is the realistic
leak path. `int` and `str` pass through because both convert exactly.

**A `Money` field has TWO guards, and the line above shows one.** The second is
pydantic's own `allow_inf_nan=False` default for `Decimal`, which rejects
`Decimal("NaN")`, `Decimal("Infinity")` and `Decimal("-Infinity")` *after*
`_reject_float` has passed them — measured, all three raise. It is load-bearing
rather than incidental: `Portfolio.record_realised_pnl` already depends on it in
those words, *"the assignment raises on a non-finite result — `Money` rejects
those independently of the float guard"*, which is half of what makes a failed
accrual leave the ledger untouched. A reader who knows only `_reject_float`
would think a non-finite total lands silently.

**"`int` and `str` pass through" is true of a `Money` FIELD and false of `Money`
ARITHMETIC**, and the two are one line apart in practice. At the field both
convert exactly, as stated. In arithmetic `int` still works — `Decimal("2") * 5`
is `Decimal("10")` — but `str` raises, and with a message that points at the
wrong thing: `can't multiply sequence by non-int of type 'decimal.Decimal'`,
because Python read the `str` as a sequence to repeat. Note the neighbouring
hazard that makes this worth stating: `"5.5" * 2` **succeeds**, silently, as
string repetition.

`Decimal * float` raises `TypeError`, so any config value used in money
arithmetic needs a deliberate conversion boundary.

**There is exactly one `Decimal`→`float` boundary**, in the data layer:
`BufferedMarketDataProvider.get_dataframe()` produces float64 OHLCV because
indicator maths runs on NumPy. `last_candle()` returns full `Decimal` precision.
Anything needing a price takes it from the candle, never the frame.

**The `float`→`Decimal` boundaries are two, both named and singular.** The
primary is config load, done once by pydantic — *a config field becomes `Decimal`
at the milestone that first multiplies it by money **or compares it against
money**.* Comparison is the same boundary crossing as multiplication, minus the
warning: `Decimal * float` raises `TypeError`, so that crossing announces itself,
but `Decimal < float` is silent and decides against
`0.1000000000000000055…` rather than the `0.1` written in `config.yaml`. A field
consumed only by comparison would never trigger its own conversion. The second is
`risk/rules.py::_atr_to_decimal`, for the ATR value: a runtime float64 market
statistic (indicator maths runs on NumPy) that a stop price needs as `Decimal`.
Both are single, tested functions using the shortest-repr form — never scatter
`Decimal(str(x))` ad-hoc through business logic. Note the deliberate asymmetry:
these edges are where a float is *allowed* to become a Decimal; the domain is
where it is forbidden.

**A MONEY FIGURE CROSSES A DOMAIN BOUNDARY ONLY AS AN AMOUNT PAIRED WITH ITS
ASSET, NEVER AS A BARE `Decimal`.** Ruled by the project owner. The money rule
above makes a figure exact; it says nothing about what the figure is
denominated in, and exactness in the wrong currency is still the wrong number.

**The worked case is a fee.** Binance charges commission per fill in the quote
asset, the base asset or BNB, and the choice is the venue's rather than ours.
`Portfolio.close_position` computes `pnl` and `proceeds` by subtracting `fee`
from quote-denominated terms. Both operands are `Decimal`, so subtracting a BNB
fee from a USDT P&L **succeeds silently** — no exception, no validation error,
and a plausible number written to the ledger. **The type system cannot catch
this**, because `Decimal` encodes precision and not denomination, and this is
precisely the class of error the `Money` guard was built to prevent one level
down.

So a fee-aware ledger method **enforces `fee_asset == quote_asset` or routes
through an explicit converter**, and refuses rather than assuming when it can do
neither. The same obligation binds any future figure with a currency: a
conversion rate, a funding charge, a rebate.

> **ANNOTATED AT M5k: THIS RULE IS NOW ENFORCED IN CODE FOR A FEE.** Two
> mechanisms, each MEASURED from the tree. `Fee` in `core/models.py` is an
> amount and its asset in one required value, so a fee cannot cross a boundary
> without its denomination. And `Portfolio.close_position` takes `fee: Fee`,
> with no default, and refuses a fee whose asset is not `quote_asset` with
> `FeeUnresolvableError` *"before anything is written, for a symbol not held
> as much as for one held"*, in its own docstring's words. There is no
> converter, so the rule's refuse-rather-than-assume branch is the one built.
> **What survives:** the rule entire, and its reach beyond fees -- a conversion
> rate, a funding charge or a rebate still has no type and no guard.

**It constrains work not yet written, which is why it is here rather than in a
docstring.** Nothing in `src/` carries a commission today — `commission` occurs
zero times there and `commissionAsset` zero times anywhere in the repository —
so there is no site to attach it to. It was ruled for `M5j-012`, whose item in
`docs/NEXT_MILESTONE.md` records what the port would have to change; the
invariant binds whoever does that work, and a bare `Decimal` fee crossing the
port is the specific thing it forbids.

> **ANNOTATED AT M5k: "Nothing in `src/` carries a commission today —
> `commission` occurs zero times there" IS FALSE (`P45-F2`).** MEASURED:
> `git grep -c -E 'commission|commissionAsset' HEAD -- src` finds **14 lines
> in 4 files** -- 11 in `exchange/models.py` and one each in `core/models.py`,
> `core/portfolio.py` and `execution/executor.py`. The work this paragraph
> said was not yet written was written at M5k: `VenueFill` and
> `get_my_trades` at the wire, `Fee` and `Trade` in the domain, and
> `settle_exit` summing one order's fills for every booking site. **What
> survives:** the invariant, and the reason it was put here rather than in a
> docstring -- it still binds the ENTRY half, which nothing yet carries.

**A FEE-AWARE LEDGER IS WIRED AT EVERY BOOKING SITE OR AT NONE — THE
TWO-OF-THREE FIX IS REJECTED.** Ruled by the project owner at M5j. Two of
`close_position`'s three callers could be handed a fee once the port carries
one; the third reads `get_order` point queries, whose responses carry no fills
array, so it needs `myTrades` and therefore a **new port method** rather than a
wider one. Wiring the reachable two would make the ledger **net of fees on some
closes and gross on others**, with no reader able to tell which without knowing
which close path ran. A ledger whose stated purpose is to match an exchange
statement cannot be net in part, and a partial wiring is worse than none because
it looks finished.

**AND `fee=Decimal(0)` IS FORBIDDEN AS AN INTERIM STUB.** Threading the
parameter through with a zero changes no behaviour, passes the gate unchanged,
and closes the item that names the defect while leaving the defect exactly where
it is. It is the shape this file warns about elsewhere — a proxy holding while
the thing it stands for does not — and it is worse than leaving the call sites
bare, because a bare call site still reads as unfinished.

> **ANNOTATED AT M5k: BOTH RULINGS ARE DISCHARGED FOR EXIT FEES at `651d334`**,
> the commit whose subject begins `feat(accounting): exits book net of the
> venue's own fee`. All three booking sites -- the reconciliation driver's
> `_book_exits`, the executor's own sell and its resolution -- settle the exit
> order's fills and pass that settlement's fee to `close_position`, in the same
> commit; `close_position`'s `fee` has no default, so a zero cannot be
> threaded through as a stub. **What survives, and it is half of each:** the
> ENTRY fee is booked at no site, by the project owner's ruling R-a, so the
> two-of-three rejection's own test -- a ledger that matches an exchange
> statement -- is not yet met. The ledger is partial-net by fee SIDE, not by
> booking site, and the live-trading block below is what that half waits on.

**The log sink is a third edge, and it is safe.** `JsonFormatter` serialises via
`json.dumps(payload, default=str)`, so a `Decimal` reaches a JSON log line as a
**string** — `"50.000"`, exact, never a JSON number and never a float. A bare
`json.dumps(Decimal(...))` would raise `TypeError`; `default=str` is what catches
it. Any downstream consumer must therefore parse those fields back as `Decimal`,
never as a number.

The sharp edge: `default=str` is a **catch-all**, not a money-aware hook. Any
object it does not recognise lands as its `repr` rather than failing, so passing
a non-plain value through `extra=` produces a plausible-looking log line and no
error. That is the same convention-not-enforcement shape as the `metadata` rule
below — the type does not stop you, only the discipline does.

**Structured fields reach both sinks, and that took work.** `PlainFormatter`
appends `extra=` fields as logfmt (`key=value`, quoted when the value contains
whitespace, `=` or a quote) using `str()`, matching the JSON path's
`default=str` — so a `Decimal` renders `50.000` identically in text and JSON.
Before it, text mode **silently dropped** every structured field while JSON kept
them: same call site, lossy output, no error. There are **three** plain sinks,
not two — `RichHandler`, the `StreamHandler` used when `rich` is missing, and
the file handler.

**The `Decimal` agreement does not extend to enums — pass `.value`.** The two
sinks render a `str, Enum` member *differently*, and neither one errors:
`json.dumps` sees a `str` subclass and emits the underlying value (`"BUY"`),
while `PlainFormatter` calls `str()` and gets `"SignalAction.BUY"`. Same call
site, same field, two answers — the exact asymmetry the `PlainFormatter` work
above closed for the general case, reopened by the `str, Enum` decision (`UP042`)
that keeps `str(member)` qualified. So `extra=` takes `signal.action.value`,
never `signal.action`. Verified in
`tests/unit/test_modes.py::TestLogSchema::test_enums_cross_as_values_so_both_sinks_agree`,
which asserts against both formatters rather than trusting either.

The same reasoning applies to a `datetime`: `default=str` would carry it, but
`extra=` passes an explicit `.isoformat()` rather than leaning on the catch-all.

**The rule, stated positively rather than as a list of patched cases: only
`str`, `int`, `float`, `bool`, `None` and `Decimal` may cross `extra=`
unconverted.** Everything else is converted at the call site — an enum by
`.value`, a `datetime` by `.isoformat()`, an exception by `type(exc).__name__`
and `str(exc)`. The whitelist is the point: `default=str` is a catch-all, so an
unlisted type produces a plausible line rather than an error, and the *only*
signal that something is wrong is the two sinks quietly disagreeing. Note this
is the same admissible set as `Signal.metadata` minus the reason they differ —
`metadata` forbids `Decimal` because it is persisted, `extra=` requires it
because it is money.

**`extra=` field names are validated — enforced, not convention.**
`Logger.makeRecord` raises at the *call site*:
`KeyError: "Attempt to overwrite 'name' in LogRecord"`. The reserved set is every
`LogRecord` attribute plus `message` and `asctime`, and it contains plausible
field names — `module`, `name`, `process`, `thread`, `msg`, `args`, `levelname`.
This is one of the few things in this area the runtime enforces rather than the
discipline. Note `message`/`asctime` are *not* on a fresh record:
`logging.Formatter.format` assigns them while rendering, so any code diffing a
post-format record against a fresh one must add them back or it will report the
log message as a caller-supplied field.

---

## Architecture

Clean Architecture. `core/` holds domain models and abstract ports; outer layers
implement them and depend inward only.

Files marked † are **docstring-only stubs**. Check before assuming behaviour.

```
src/trading_bot/
  main.py        CLI entry point (run · backtest · strategies)
  core/          models · enums · interfaces (ports) · portfolio · assessment
                 · exceptions
  config/        settings · pydantic config models
  exchange/      base · binance_client · models (mappers) · websocket_client
                 · ids
  data/          market_data · historical · aggregation · kline_recorder · watchdog · repository†
  indicators/    hand-written TA functions · breakout (Donchian, Keltner, momentum)
  strategies/    base · registry · helpers · examples/ · m5n/ (research candidates, not in the live registry)
  engine/        live_engine · modes (composition root)
  risk/          manager · rules · position_sizing
  execution/     executor · placement · dispatch_budget · resolution
                 · reconciliation · reconciliation_driver · close_plan
                 · bookability · booking_line · restoration · order_manager†
  backtesting/   engine · portfolio† · metrics · exchange_info · replay · fill_model
                 · simulated_executor · regimes · evidence · candidate · overrides · protocol
                 · selection · gate · readmark · d1_trail · d1_executor · d1_risk · sharpe_stats
  paper/         simulator†
  persistence/   store · database† · models†
  notifications/ base† · telegram†
  utils/         logger · helpers · instance_lock · provenance
scripts/         check.py (the gate) · check_testnet.py · download_data.py
                 · download_exchange_info.py
                 · check_findings.py · check_gate_counts.py
                 · check_arming_conditions.py · run_census.py
                 · mutation_survey.py · worktree_survey.py · survey_hook.py · abc_double_census.py
                 · cancel_testnet_order_list.py · clear_testnet_holdings.py
                 · probe_x1.py · release_position.py
                 · normalize_ledger_exponents.py · trade_census.py
                 · regime_labels.py
                 · record_testnet_klines.py (+ recorder_task.xml)
                 · n2_archive_check.py · n2_verify_bars.py · n3_entry_counts.py · n4_trade_counts.py
                 · s4_compare.py · s4_daily.py · s4_explore.py · s4_latch_compare.py · s4_wick_annotate.py · s5_report.py · s6_mark_read.py · s6_rehearsal.py · s6_select.py · s6_sweep.py
                 · s7_gate.py · s7_null.py · store_check.py · n7_evaluate.py
```

### `__all__` declares importability, not authorship

**A module's `__all__` says what a caller may import from it, not where the type
was defined.** A type stays in a module's `__all__` while that module binds the
name and holds the code producing or consuming it; `__module__` is the authority
on where it lives.

So a type may legitimately appear in **two** `__all__` lists — one because it is
defined there, one because it is that package's public surface — and neither is a
duplicate to be tidied away. `ProtectiveLevels` is the worked example: it is
defined in `core/models.py` and re-exported by `risk/rules.py`, which is still
where the code that computes it lives.

The rule matters because the tempting reading is the opposite one — that `__all__`
tracks definitions — and acting on it deletes a name a caller is importing. Settled
at M5b commit 6 (`e99f3a7`) when `ProtectiveLevels` moved.

### Key seams

- **`MarketDataProvider`** — `get_dataframe(symbol, timeframe)` (float64 OHLCV,
  tz-aware UTC `DatetimeIndex` named `open_time`), `last_candle` (Decimal),
  `is_ready`, `on_candle`. It **appends before it notifies**, so a candle handed
  to a subscriber is already `buffer[-1]`.
- **`Strategy.generate_signal(symbol, candles, *, last_candle: Candle)`** — the
  frame is for indicator maths; `last_candle` is the only admissible source for
  `Signal.price` and `Signal.timestamp`.
- **`TradingEngine.on_signal(handler)`** — where risk and execution attach. The
  engine does **not** enrich signals; a signal leaves the strategy complete, so
  backtest and live share one code path. Handlers are isolated: one that raises
  is logged and cannot stop the others or the feed.
- **`RiskManager.evaluate(signal, *, portfolio) -> RiskAssessment`** — the seam
  execution picks up. `assessment.intent` is the approved, sized, protected
  `EntryIntent` or `ExitIntent`; `None` with a `reason` is a normal, expected
  answer. (This read `TradeIntent` until M5b commit 9 split the type; the name
  is corrected here rather than the seam changing.)

### A composition root closes what it hands over — injected or not

Adapters below a root close only what they **built**:
`BufferedMarketDataProvider` keys teardown on `owns_client = client is None`,
because an injected object belongs to its caller. A composition root **is** that
caller and has no caller of its own, so it **inverts** that convention and closes
the client unconditionally. Without the inversion an injected client is closed by
nobody — on the success path *and* on the path where the stream fails to build.

**This binds every root, not just `live_system`.** The two not yet written are
`paper/simulator.py` and `backtesting/engine.py`, and their author will read
`owns_client`, conclude that injected means not-ours, and leak a live aiohttp
session on every boot — silently, because a leaked session fails no test. Read
the rule here, not the convention one layer down.

> **ANNOTATED AT M5m P106 (C4): *"The two not yet written are `paper/simulator.py` and
> `backtesting/engine.py`"* IS NO LONGER TRUE OF THE SECOND.** `backtest_system` in
> `backtesting/engine.py` is a third root and follows the rule: the replay client is closed
> unconditionally by the root's outermost scope, the provider is built with
> `owns_client=False` so that its `stop` closes nothing, and the engine's and the provider's
> scopes nest inside it. Pinned by `test_the_client_is_closed_when_the_run_completes`,
> `..._when_a_later_boot_step_fails` and `..._when_the_body_raises` in
> `tests/unit/test_backtest_engine.py`, each reading the close count as exactly one.
> **What survives:** `paper/simulator.py` is still unwritten and its author is still bound by
> the paragraph above; the rule entire.

Two mechanics make the inversion safe, and both are load-bearing rather than
incidental. Teardown is **nested, not one `finally`** — one scope per object,
opened immediately after that object is bound, so a boot that fails at step 2
cannot raise `UnboundLocalError` over the real error, and the ordering is
structural instead of remembered. And `close()`/`stop()` must be **idempotent**,
which they already have to be: `AsyncClient.create` calls `close_connection()`
in its own `except` before re-raising.

Stated in `engine/modes.py`'s module docstring, under *"Ownership: this root
closes the client unconditionally"*; this is the authority's copy of it.

### Lifecycle methods are idempotent — `track`, `start`, `stop`

Every lifecycle method may be called more than once; the second call is a no-op,
never an error. The rule is about *the second call*, not about "no side effects":
`start` genuinely does work the first time, and what it may not do is fail,
duplicate that work, or leave the object worse than the first call left it.

It is **consumed** by `live_system`, whose nested teardown reaches
`provider.stop()` on a path where `engine.stop()` has already stopped it —
*"Safe to reach twice, every `stop()` on this path is documented idempotent"*.
The root's correctness therefore rests on a promise made in other files, and
until now in no central one.

**The contract is spelled three ways across nine sites, and that is the reason it
belongs here rather than in a docstring.**

| Spelling | Sites |
|---|---|
| `Idempotent.` | `MarketDataProvider.stop` (the port), `BufferedMarketDataProvider.track` / `.start` / `.stop`, `TradingEngine.start` / `.stop`, `BinanceMarketDataStream.start`, `setup_logging` |
| `Safe to call any time.` | `BufferedMarketDataProvider.stop`, `TradingEngine.stop` |
| `Safe to call more than once and even if start was never called.` | `BinanceMarketDataStream.stop` |

**A grep for `Idempotent` finds eight of the nine and misses
`BinanceMarketDataStream.stop`** — which spells the contract out in full
instead, and is the one site where the longer phrase says more than the word
would. Every method the root's double-teardown depends on is now reachable that
way. The grep is looser than it sounds, though: it returns **eleven** hits in
`src/`, three of them `binance_client.py` docstrings about **HTTP-retry**
idempotence, which is a different sense of the word.

> **THIS READ "six of the nine and misses `TradingEngine.stop`" UNTIL M5g, AND
> THE COUNT IS CORRECTED IN PLACE RATHER THAN ANNOTATED.** A count is a live
> description of the tree, not a record of an observation: when the tree moves
> the old number is simply wrong, and this file's own count-coupling rule
> treats documented counts as hand-updated facts. What is genuinely historical
> is kept here instead.
>
> **Both `stop` methods were unguarded, and each was found by a different
> instrument.** `TradingEngine.stop` logged twice on every teardown, so
> supervised run 2 surfaced it in one evening (`M5g-079`, guarded at
> `1d299a6`). `BufferedMarketDataProvider.stop` **logs nothing**, so no run
> could ever have shown it — it was found only by surveying the family by hand
> (`M5g-090`). The original point stands and is sharpened: the spelling drift
> was real, it concealed two defects, and running the bot could reach only one
> of them.
>
> **The two guards key on DIFFERENT predicates, deliberately, and that is the
> transferable part.** `TradingEngine.stop` reads `_started`, because it
> releases only what `start()` acquired. `BufferedMarketDataProvider.stop`
> reads a separate `_stopped`, because the stream's own `AsyncClient` is opened
> at CONSTRUCTION and a never-started provider still has to release it —
> MEASURED, the `_started` predicate there fails three existing tests. So
> "guard your lifecycle method with the started flag" is the wrong lesson to
> carry away: **the predicate is "have I already released?", and only sometimes
> is that the same question as "did I start?"**

Two consequences. **A new lifecycle method inherits the obligation** — a
`reconciler.stop()` that raises on a second call breaks teardown, not itself. And
**a root may not paper over double-teardown with a "did I already stop?" flag**:
that is a second source of truth for a fact the object already owns, and it goes
stale the moment anything else calls `stop()`.

### Handler isolation is THREE layers, not one

The `TradingEngine.on_signal` bullet above names the layer nearest the decision
path. It is the last of three, and every layer isolates for the same reason: a
buggy subscriber must not be able to kill the feed the rest of the bot depends
on.

| Layer | Isolator | Subscribers |
|---|---|---|
| stream | `BinanceMarketDataStream._dispatch` | the provider's per-pair handler |
| provider | `BufferedMarketDataProvider._notify` | the engine's candle hook |
| engine | `TradingEngine._emit` | signal handlers |

**Naming all three matters now, and specifically the middle one.** M5's
reconciliation driver is a candle subscriber, not a signal subscriber — it has to
be, because reconciliation runs over *every* open position on *any* pair's candle
while `on_signal` skips quiet bars. So it attaches to `_notify`, the layer the
authority did not mention, and a driver written on the assumption that the
engine's isolation covered it would be relying on a guarantee from the wrong
seam.

> **ANNOTATED BY THE PROJECT OWNER'S RULING A AT M5k: "EVERY OPEN POSITION"
> NOW EXCLUDES A HELD ONE.** The ruling, verbatim: *"Once
> `Position.unbookable_fee_mismatch` is set, the reconciliation driver skips
> active protective checks, order queries, and trade settlement on subsequent
> passes."* The flag is `Position.settlement_hold` (PIN-1); the locked
> polling decision carries the full annotation. **What survives here is the
> whole of this paragraph's argument**: the driver still has to be a candle
> subscriber, because it still reconciles every UNHELD position on any pair's
> candle while `on_signal` skips quiet bars.

**Isolation contains a failure; it does not report one, at any layer.** The
consecutive-failure counter is fed from `_evaluate` only, so a permanently broken
subscriber at *any* of the three produces a traceback every bar forever and
quarantines nothing — which is why M4a's chained signal handler is written never
to raise, and why the reconciliation driver must be written the same way. Making
that visible rather than merely contained is Q-A's, and Q-A is blocked on soak
data.

---

## Locked decisions — do not re-litigate without an explicit reason

**Ordering inside a multi-write method**
- **The fallible step precedes the irreversible one, in every method that writes
  more than one field.** Everything that can raise runs first, so a failure leaves
  the object exactly as it was; only then are the writes committed. Stated on
  `Portfolio.open_position` and `close_position`, but it binds every multi-write
  method rather than those two: `record_realised_pnl` was the second instance
  (M5b commits 2 and 3) and will not be the last.

  The failure it prevents is a **half-applied** write, which is worse than a
  refused one because nothing reports it. `record_realised_pnl` committed the day
  roll before the accrual that could fail, so a failed accrual destroyed the
  previous day's realised facts and zeroed a new day nothing was booked into.

  Note the interaction with `validate_assignment=True`, because it is what makes
  the ordering observable rather than merely tidy: each assignment re-validates,
  so a method that writes twice is briefly observable between the two writes. That
  is why `Position` may not carry a `model_validator` while
  `advance_trailing_stop` writes twice, and why collapsing those writes is a
  prerequisite rather than a cleanup.

**Domain**
- Value objects are **frozen** pydantic models; `Position` is mutable by design.
- `core/` imports pandas only under `TYPE_CHECKING`. Outer layers import normally.
- `SignalAction` is `BUY | SELL | CLOSE`. **There is no `HOLD`** —
  `generate_signal` returning `None` is the only "no opinion". `SELL` means "open
  a short" and is unreachable on spot, so strategies emit `BUY`/`CLOSE` only.

**Strategies**
- **Edge-triggered, not level-triggered.** A cross fires on the transition bar
  and is silent while the condition persists, or execution places a duplicate
  order every bar.
- **Stateless recomputation** from the buffer, never state on `self`. Identical
  after a restart, after a reconnect re-delivers a corrected bar, and in backtest.
- `warmup_period` is **derived from the indicator NaN contract**, never guessed.
  Indicators express warmup as leading `NaN` — never zero, never back-filled.
- **Nobody mutates anybody else's frame, and the two halves of that are stated in
  different files.** `get_dataframe` returns `frame.copy()`, which is what makes
  its *"callers may mutate the result freely"* true — a strategy may add indicator
  columns in place without corrupting the buffer, and the buffer is the shared
  state the whole single-threaded design rests on. Going the other way, **every
  function in `indicators/` is pure: the caller's input is never mutated**, and
  the output carries the input index unchanged.

  Together they mean an indicator can be fed a strategy's own Series, or another
  indicator's output, or a slice of the frame, without anyone needing to know who
  else holds a reference. Break either half and the failure is a wrong *number* on
  a later bar in a different component — no exception, no test failure, and
  nothing to grep for.

  The cost is the copy, per pair per bar, on a bounded buffer. It is paid
  deliberately and is not to be optimised away in favour of a documented
  "please don't mutate this": the whole point is that the guarantee does not
  depend on every future caller having read the docstring.
- **Insufficient data is not an error.** Short input returns all-`NaN` / `None`;
  raising would count toward the engine's quarantine and disable a pair that
  only needed more candles.
- `strength` stays `1.0` unless there is a defensible measure. A fabricated
  confidence that a later layer might multiply a position size by is worse than
  an honest constant; diagnostics go in `metadata` instead.
- **`metadata` values are enforced plain `int`/`float`/`str`/`bool`/`None`** by
  `_reject_exotic_metadata`, matched on **exact type** rather than `isinstance`.
  It gets persisted and logged, and a NumPy scalar would serialise to a repr
  like `np.float64(1.5)` rather than failing. Note this is the *opposite*
  discrimination from `_reject_float`: there the whole `float` family is
  rejected so `isinstance` is right; here `float` is allowed and
  `numpy.float64` is not, and no `isinstance` test separates them. Exact-type
  matching also rejects every NumPy scalar without `core/` naming NumPy.

**Enums, and which way an unclassified member should fall**
- **Each enum takes the defaulting direction whose WRONG ANSWER IS THE CHEAP
  ONE.** M5a set two in opposite directions on purpose, and read side by side they
  look inconsistent unless the generating rule is stated. `OrderStatus.is_open` is
  a **blacklist** of terminal states, so a member nobody has classified defaults to
  *open* and being wrong costs one wasted round trip against the reserved
  reconciliation floor; as a whitelist it defaulted to *closed*, which stops a
  reconciler watching an order still working at the venue.
  `_TRUSTED_PROTECTION` is a **whitelist**, so an unclassified `ProtectionState`
  defaults to *untrusted*; trusting it by default would make committed risk
  **understate** and let an entry through on the strength of protection that does
  not exist. The two failure directions are not comparable, which is why this is a
  decision per field rather than a house preference.

  > **`ACTIVE` WAS ADMITTED TO `_TRUSTED_PROTECTION` AT M5e, and it is the one
  > member that may be.** The whitelist direction above is unchanged and still
  > governs every other member. `ACTIVE` inverts against it because it is
  > **earned rather than assumed**: the classifier returns it only when every
  > requested leg was found resting at the venue, at its requested trigger, for
  > the requested quantity, under the requested list id, with nothing executed.
  > It is the only member whose truth is measured, so it is the only one allowed
  > to carry the expensive error direction.
  >
  > **What it unblocks is TRADING, not a defect.** Left untrusted, a correctly
  > protected position counts uncomputable and refuses every entry
  > portfolio-wide — the interlock firing on the healthy path, which the
  > executor's first position would have hit.
  >
  > **Membership says nothing about WHEN protection was verified**, and that is
  > what admitting it made load-bearing: the discriminator reads the set and not
  > `last_reconciled_at`. `RefusalStage.POSITION_STALE` is what closes that, and
  > it landed in the same milestone.
- **`EXPIRED_IN_MATCH`'s classification is UNMEASURED and sits on the open side.**
  Nothing in this tree defines it and neither does `python-binance`. It looks
  terminal, and "it looks terminal" is the whole of the case for it. **Moving it
  requires a measurement, not an argument from its name.**
- **An enum member is not written until something writes it.** `ProtectionState`
  shipped with **two** members — `ABSENT_BY_DESIGN` and `UNKNOWN` — while Q-C names
  five; `PENDING`, `ACTIVE` and `DIVERGED` land with the milestones that first
  assign them. The reason is the *field*, not the enum: `Position.protection` is
  the one field whose wrong value is **silent**, because `ABSENT_BY_DESIGN` is the
  off-switch for the divergence detector on that position. An unwritten member is
  a plausible-looking value within reach of whoever is nearest a construction site
  and needs something to type. Adding a member later is additive and moves no
  fixture; removing one already assigned somewhere is not.

**Risk**
- Rounding **down** to `step_size` for quantities (`ROUND_DOWN`). Rounding up can
  overspend a balance and get the order rejected — or filled.
- **`_enforce` REJECTS an off-tick `stop_price`; it does not round it.** The
  asymmetry with `price` is deliberate. `price` is legitimately *derived* at
  dispatch — an entry limit from a candle close and a slippage multiplier — so
  putting it on the tick is part of constructing it. `stop_price` **arrives**
  tick-rounded from `risk/rules.py` by contract, toward its reference, direction
  chosen per level; an off-tick one means an upstream broke that contract.
  Rounding it would use `ROUND_DOWN`, and on a long's `STOP_LOSS` the trigger sits
  *below* its reference, so rounding down moves it **away** from entry and the
  realised stop distance **grows** — an unbooked breach of `risk_per_trade`
  arriving through the component that exists to catch exactly that. Rounding by
  inferred direction was rejected too: it would make the dispatch adapter read
  *risk semantics* off `OrderType` and side, and what a level means is risk's
  business. Note this **converts** the defect rather than closing it — `_enforce`
  detects that an upstream failed to protect the trigger; it does not protect it.

  > **THE `price` HALF IS STILL TRUE OF `OrderRequest` AND DOES NOT GENERALISE
  > TO AN ORDER LIST.** Annotated rather than corrected, because nothing above
  > is wrong -- only its scope was never stated.
  >
  > The asymmetry rests on `price` being "legitimately *derived* at dispatch".
  > **That premise expired for order lists at M5b commit 10**, when
  > `entry_limit` began arriving from `risk.rules.derive_entry_limit` ALREADY
  > tick-rounded under `ROUND_CEILING`. Rounding it DOWN at dispatch would move
  > it below the reference price and invert `EntryIntent`'s
  > `entry_limit >= reference_price` -- the one invariant D3 identified as able
  > to invert silently.
  >
  > So order-list enforcement **rejects all three prices and rounds only the
  > quantity**, where `_enforce` rounds one and rejects one. `_enforce` itself is
  > unchanged and remains correct for the `OrderRequest` it takes.
  >
  > **The transferable part is the shape, not the instance:** a justification
  > that depends on a fact established elsewhere goes stale silently when that
  > fact moves, because nothing at the justification's site re-checks it. Two
  > instances landed one commit apart at M5d (this, and the committed-risk
  > lowest-leg check), which is a pattern rather than a coincidence -- so a
  > justification resting on a distant invariant should NAME the invariant at
  > its own site.
- **The independent last line of defence must not be WEAKER than the sizing it
  re-checks.** `_enforce` read raw `LOT_SIZE` while sizing used the **effective**
  filters, so a quantity the sizer would have refused could pass the guard meant
  to catch it — the two agreed only by coincidence on symbols where
  `MARKET_LOT_SIZE` does not bind. It also skipped the notional check whenever
  `price is None`, which is every stop-type order, and that is the wrong half to
  skip: the exchange evaluates `stopPrice × quantity`, and a stop below the entry
  carries the *smaller* notional and is the leg rejected first. A plain `MARKET`
  order remains unchecked and is documented as such — there is no client-side
  price to multiply.
- Exchange filters are applied **in sizing**, not deferred to execution:
  `BinanceClient._enforce` signals violations by *raising*, and "too small to
  trade" is routine, not exceptional. `_enforce` stays as an independent last
  line of defence.
- "No trade" is a **frozen value object carrying its reason**, never a bare
  `Decimal(0)`, `None`, or an exception. See `SizingDecision`. Protective results
  follow suit: frozen, `Money`-typed `ProtectiveLevels` / `TrailingStopUpdate` /
  `ExitDecision`.
- `equity` means **total portfolio value in quote currency**, not free balance.
  A caller must *separately* confirm free balance covers the resulting order; that
  clause lives on the `size_position` port docstring and is repeated here because
  it is the half people drop.
- **The daily-loss limit counts committed risk, not only realised loss, and the
  basis is mark-to-stop.** An account 4% down realised, holding a position whose
  resting stop commits another 2%, is not "4% down" for the purposes of a 5% cap.
  A limit that counts only money already gone breaks its own promise
  **structurally** — it permits opening position N+1 while position N's committed
  loss is unbooked — and it does so on a perfect feed, not merely under polling.
  Polling widens that window; this closes it and the pre-existing one together.

  The check compares `realised_today(now) + Σ min(0, (binding_stop − mark) ×
  quantity)` against the threshold. **Mark-to-stop, never entry-to-stop.**
  Entry-to-stop would drag a third basis — position-lifetime, possibly spanning
  days — into a comparison that already has two, and would count the
  entry-to-mark portion once on the left while the mark-based equity already
  counts it as `limit_percent` of itself on the right. That overlap is
  `1 + limit_percent`, not `2×`; the reason to reject entry-to-stop is basis
  coherence, not magnitude. Mark-to-stop leaves both left-hand terms "from today /
  from now" and the entry-to-mark portion counted exactly once, as the scale
  effect the M3 approximation already documents.

  **`realised_pnl` is untouched and still holds realised facts only.** The
  committed term lives in the *check*, not in the ledger — which is what keeps the
  ledger matching an exchange statement.

  **`binding_stop` is selected exactly as `should_exit` selects it** —
  `max(stop_loss, trailing_stop)` for a long, `min` for a short. Reading
  `position.stop_loss` directly would compute a trailed position's committed risk
  off a level that is no longer operative, and it would **overstate**, refusing
  entries for risk that is not there. Two components disagreeing about which stop
  protects a position is the defect M4b existed to remove.

  > **SUPERSEDED at M5b commit 13 — the paragraph above is correct about its
  > mechanism and wrong about this system.** It holds only if the trailing level
  > is operative, and it landed before the design that would have made it so.
  > Nothing places or amends an order for a trailing level: Q-C §3 fixes the list
  > at three legs and none is a trailing leg, Q-C §5 retains the fields "pending
  > the trailing milestone", and `advance_trailing_stop` is `trailing_stop`'s only
  > writer in `src/` and has no caller. A trailed position whose process dies is
  > protected at `stop_loss`, not at the trail.
  >
  > **The rule is now: committed risk prices off what RESTS AT THE VENUE.**
  > `_binding_stop` returns `position.stop_loss`. The resting set is a consequence
  > of Q-C §3's three legs rather than a preference, so venue-side trailing becomes
  > eligible later without re-opening this. Measured: `sl=88, tr=95, mark=100,
  > qty=10` booked `-50` where what rests gives `-120` — a 58% understatement,
  > under a config shaped like the shipped one.
  >
  > **What SURVIVES:** the last sentence. Two components disagreeing about which
  > stop protects a position is still the defect to avoid — and `should_exit` still
  > preferring the trail is not such a disagreement, because the two answer
  > different questions. `should_exit` asks whether to exit **now**;
  > `_binding_stop` asks what happens if the bot **stops running**. Only the second
  > is what committed risk means, and a test pins the asymmetry so it is not
  > "fixed" into consistency.
- **An uncomputable committed risk is a refusal, not a zero — and the
  discriminator is `stop_loss.enabled`.** A position with no computable stop
  contributes `0` to the sum, which tells the limit check that an *unprotected*
  position carries *no forward risk* — the exact inverse of the truth. So
  `committed_risk` returns the sum **and** the count of positions it could not
  price, and a non-zero count refuses entries, in the shape `NO_MARK_PRICE`
  already has: an inability to compute, refusing before the limits are consulted.

  Scoped by `stop_loss.enabled`, because the two states are not the same fact.
  Stops **on** and a position without one is a divergence, and refusing is
  correct — and it cannot clear, so it escalates (`docs/QB_ESCALATION.md`, site 5).
  Stops **off** and the operator has declared they own their exits via
  `SignalAction.CLOSE` — a style Q-C deliberately preserved — so the check degrades
  to realised-only, documented, and honest *because the operator opted out*. Same
  discriminator already locked for the sub-tick case: `stop_loss.enabled`
  distinguishes "stops are off" from "no level fits right now".

  > **This claim was FALSE when written and was restored true at M5b commit 12 —
  > by making its counterexample unreachable, not by amending the prose above.**
  > `RiskConfig(stop_loss.enabled=False, trailing_stop.enabled=True)` loaded, and a
  > position carrying only a trailing stop priced committed risk off it: measured
  > `total=-50, uncomputable=0`, so the check did **not** degrade to realised-only
  > and `COMMITTED_RISK_UNKNOWN` did not fire either, because nothing was
  > uncomputable.
  >
  > Commit 12 added a **fourth** check to `_check_protective_coverage` refusing a
  > trailing stop with no stop-loss, so that configuration can no longer be built
  > and the sentence above is true again. Both-disabled stays reachable — the check
  > keys on the trailing stop *with* no stop-loss, never on the absence of a stop
  > alone. It is reachable only once take-profit is also disabled, since the third
  > check fires first, so an operator meets two refusals in sequence.
- **A protective level rounds toward its reference** so its realised distance can
  only shrink — the initial stop toward entry (realised loss ≤ the
  `risk_per_trade` budget), the trailing stop toward the high-water mark, the
  take-profit toward entry. Uses `round_to_tick` (`ROUND_CEILING` / `ROUND_FLOOR`);
  `round_price` keeps `ROUND_DOWN` for order dispatch.
- **A sub-tick protective distance is representable, not a raise** — the level is
  `None` with its reason in `ProtectiveLevels.basis`. A stop can go sub-tick from
  a quiet market (transient) and the path runs every signal, so a raise would log
  a traceback on every bar forever. (It would *not* quarantine the pair: the
  engine counts **strategy** failures only — handler exceptions are caught and
  isolated in `_emit`.) Only incoherent *inputs* raise (non-positive price,
  non-finite or negative ATR).
- **The trailing stop is pure**: its high-water mark lives on `Position`;
  `update_trailing_stop` returns the new level, and `max` / `min` make "never
  moves against the position" a code property. `should_exit` is a pure predicate
  returning which rule fired (a stop beats the take-profit on one price).
- **State is `Portfolio`; policy is `RiskManager`.** The manager holds config, a
  market-data reference, injected per-pair filters (`PairContext`) and an
  injected `Clock`, performs **no I/O**, and takes the portfolio per call.
  `Portfolio` is mutable with `validate_assignment=True` and never reads a clock —
  every time-dependent method takes `now`, and a naive `datetime` raises.
- **The manager's order of operations is forced, not chosen:** preconditions →
  equity → `_approve` → ATR → levels → stop gate → size → affordability → intent.
  (Nine steps, and `_approve` is private: the public `approve` was deleted at M5b
  commit 8 when the port widened to carry `evaluate`.)
- **A stop that is enabled but not placeable this bar skips the entry — for every
  sizing method**, not just `risk_per_trade`. The operator asked for a stop; the
  state is transient. `stop_loss.enabled` distinguishes "stops are off" from "no
  level fits the tick right now".
- **The ATR bridge gates twice**: `is_ready(atr_period + 1)` before building the
  frame, then `isfinite` on the scalar — bar count alone is not sufficient,
  because a bad tick re-masks to NaN long after warmup. No ATR ⇒ refuse the
  signal; never fall back to a percent stop.
- **Client-side exit evaluation is fed the closed candle's `close`**, never its
  high/low — triggering on a price the bar has already left is optimistic in
  backtest and dishonest live. `check_exit` / `advance_trailing_stop` live on the
  manager; *driving* them from the candle subscription is execution's job, because
  an exit check is per-candle-per-position and `on_signal` skips quiet bars.

  > **SCOPED at M5c to `check_exit` alone — the clause is annotated, not
  > deleted, because it is correct about `check_exit` and about the seam.** It
  > assigns execution the job of driving **two** methods, and the second one has
  > no work to drive. Measured: `advance_trailing_stop` has **zero call sites in
  > `src/`** and is `trailing_stop`'s **only** writer there, so what it writes is
  > a level that nothing places, amends or cancels at the venue — Q-C §3 fixes
  > the order list at three legs and none is a trailing leg. Driving it would
  > produce a level no order rests on, which is precisely the client-side
  > protection Q-C §1 rejected outright.
  >
  > So: **`check_exit` is execution's to drive; `advance_trailing_stop` is not
  > assignable to anyone yet.** The blocking question is *does the trailing level
  > rest at the venue, or does it not exist?* — stated in
  > `docs/NEXT_MILESTONE.md`'s item 2, which is the single home for it. This
  > annotation does **not** answer it and does **not** amend §3's leg set.

  **Q-C re-scoped this rule; it did not repeal it.** It governs *client-side*
  evaluation, where the bot chooses when to act. A protective order resting at the
  exchange triggers **intrabar**, and that fill is not a client decision — so the
  close-only rule does not describe it and must not be applied to it. The
  consequence is recorded rather than hidden: `backtesting/` must model intrabar
  triggering to keep backtest and live on one code path, and that is the largest
  cost Q-C carries. See `docs/QC_PROTECTIVE_ORDERS.md`.
- **An intent is not an `OrderRequest`** — no take-profit field, and
  `stop_price` there means "this order's trigger". Mapping intent → orders is
  execution's job. Under Q-C the target of that mapping is an **order-list
  request** for three of the four branches; `OrderRequest` expresses only the
  neither-enabled single `LIMIT`, for which M5a gave it the `time_in_force` field
  it lacked. The request's own field wins over `order_request_to_params`'
  keyword, which stays as the fallback for requests that state nothing — so a
  working `LIMIT` leg that must be `FOK` says so itself. (This bullet read
  `TradeIntent` until M5b commit 9 deleted that type; the argument is about the
  intent family and is unchanged by the split described immediately below.)

  > **"THREE OF THE FOUR BRANCHES" IS TWO. Annotated rather than corrected,
  > because the sentence is part of a locked decision's REASONING and not a
  > status line.** Everything else in this bullet stands, including the
  > conclusion it supports -- `OrderRequest` needed `time_in_force`, and it got
  > it at M5a.
  >
  > MEASURED, from two places that agree. Q-C section 2's table maps four
  > configurations to THREE outcomes: `stop + TP` to an OTOCO list, `stop only`
  > to an OTO list, `TP only` to **refused at config load**, and `neither` to a
  > single `LIMIT`+`FOK`. And `build_placement` in
  > `src/trading_bot/execution/placement.py` has exactly those four branches,
  > of which two return an order-list request.
  >
  > **The take-profit-only row has no mapping target at all** -- it is refused
  > before an intent exists, so it is not a branch the mapping serves. Counting
  > it as one is what makes three out of four; counting only the rows that
  > reach a request gives two out of four.
  >
  > Outstanding since `0c43b32` and declared as `M5f-020`. It had already
  > propagated into one authorisation before being caught, which is why a count
  > inside reasoning is worth annotating rather than leaving: the reasoning is
  > what a later author quotes.
- **`TradeIntent` splits into `EntryIntent` and `ExitIntent`; it does not fork a
  field.** Under Q-C an entry carries `entry_limit` — a derived, marketable limit
  — while a `CLOSE` dispatches `MARKET` and has no limit price at all. One field
  cannot carry both, and a field that means different things by `side` makes
  `_check_invariants` conditional on `side`, which is an invariant somebody
  eventually inverts.

  `EntryIntent`: `symbol`, `side=BUY`, `quantity`, `reference_price` (the candle
  close), `entry_limit`, and `levels` — **required**, because the four-way
  placement branch reads `levels.stop_loss is None` / `levels.take_profit is None`
  to route, and "neither enabled" is still a `ProtectiveLevels` with both absent
  and a `basis` saying why. `ExitIntent`: `symbol`, `side=SELL`, `quantity`,
  `reference_price`.

  Invariants. `EntryIntent`: `quantity > 0`; `entry_limit > 0`;
  `reference_price > 0`; **`entry_limit >= reference_price`**;
  `levels.symbol == symbol`; **`levels.entry_price == entry_limit`**;
  `side is OrderSide.BUY`. `ExitIntent`: `quantity > 0`; `reference_price > 0`;
  `side is OrderSide.SELL`.

  `entry_limit >= reference_price` is new and earns its place: it makes Q-C §4's
  slippage *direction* a property of the type, unfakeable independently of
  whatever constraint `max_entry_slippage` carries in config. It is the one thing
  that could silently invert.

  The cost is a union `RiskAssessment.intent` that every consumer must narrow.
  There is exactly one consumer today, so the cost is paid once, at its cheapest.
  Dropping the intent from the `CLOSE` path was rejected: `RiskAssessment`'s
  validator binds `approved` to `intent is not None`, and `approved` is locked as
  the only authoritative field.
- **The log line follows the split.** On an entry, `entry` is the `entry_limit` —
  the price actually sent — and a sibling `reference` carries the candle close, so
  the applied slippage is visible in one record instead of inferred from two. On
  an exit there is **no `entry` field at all** — absent, not null, per the schema
  rule — and `order_type="MARKET"` says so, because "at what price" is genuinely
  unknown until it fills. A field that would have to lie is omitted. `order_type`
  is present on **both** branches, and that is what makes the absent `entry`
  legible: `MARKET` says *why* there is no price, so a reader is not left
  inferring absence from absence.

**Protective orders (Q-C — full reasoning in `docs/QC_PROTECTIVE_ORDERS.md`)**
- **Entry and protection are placed in one order-list call.** No client-side /
  exchange split. Protection is *accepted* atomically with the entry; acceptance
  is **not** activation, and the fill path is unmeasured.
- **Leg types are fixed:** working `LIMIT`+`FOK`, below `STOP_LOSS`, above
  `TAKE_PROFIT` — all three stop-market or marketable, none post-only.
  `LIMIT_MAKER` was rejected for an activation-rejection mode whose blast radius
  on the sibling stop is unmeasured.
- **The placement shape branches four ways and the branch is irreducible.**
  `PERCENT_PRICE_BY_SIDE` refuses a whole list at submission, so a "never fills"
  dummy leg to force one shape is impossible.
- **When one protective leg fills, its sibling ends with it -- OBSERVED, NOT
  CONTRACTED, and ruling A's cost rests on it.** Accepted by the project owner
  as Case 1 at M5k (PIN-2), recorded as `M5k-080`. MEASURED over the log
  capture whose SHA-256 is
  `e747b3e80ce3be4f76da41da7262ef19adacfc3c34b0fcb739b4055dc44c2589`: of 148
  per-pass lines naming a FILLED protective leg, 144 show the sibling
  `EXPIRED`, 4 did not read it, and 0 show it live. DOCUMENTED by the venue,
  per the owner: an OCO expires the other order when one executes. **Nothing
  in the tree contracts it** -- its only statement is a comment in
  `classify_protection`, *"OCO semantics mean a triggered stop cancels its
  target"*. It matters because of ruling A: a HELD position is no longer
  reconciled, so a sibling leg that stayed live would be a resting sell for
  base already sold that nothing watches, and nothing in `src/` cancels one.
  It holds only while every protective leg is placed inside ONE order list.

  *Arming condition:* **whoever next edits `build_placement` to place protective legs outside one OTOCO/OCO/OTO order list.**

- **Take-profit without a stop is refused at config load, and that refusal is a
  JUDGEMENT about payoff shape, not a measurement.** Nothing downstream is unable
  to compute it and the exchange would accept it; this bot accepted it until M5a
  added the refusal to `_check_protective_coverage`, whose message names the
  opinion as ours in those words. Both-disabled stays reachable with a boot
  warning. The refusal keys on take-profit **with** no stop, never on the absence
  of a stop alone — `SignalAction.CLOSE` exists so a strategy can own its exits.
- **Reconciliation is keyed off what was REQUESTED, never off what is absent**,
  and compares only fields that round-trip. `contingencyType` never says
  `"OTOCO"`, so shape comes from leg count or our own IDs.
- **`translate_binance_error` must match message text, not code.** `-2010` and
  `-2011` each carry several meanings, and `-2010 'Duplicate order sent.'` is a
  *success* signal under deterministic client order IDs.
- **A NEGATIVE `cummulativeQuoteQty` IS AN ABSENT QUOTE TOTAL, NEVER A NEGATIVE
  ONE.** The project owner's Decision 3 at M5k, verbatim: *"In `to_order` (and
  wherever raw venue orders are parsed), evaluate `cummulativeQuoteQty`. If the
  value is strictly less than zero (`< 0`), map `filled_quote_quantity` to
  `None` and emit a structured `WARNING` identifying the order."* Its
  rationale, in the owner's words: *"Binance venue documentation specifies
  negative values indicate data unavailability on certain order records."* The
  WARNING is `venue_quote_total_unavailable`, the mappers' second scoped
  exception to purity. Zero stays present at the venue's exponent. Downstream
  the verdict is `NO_QUOTE_TOTAL`, never a negative booking: MEASURED at M5k,
  without the mapping a negative total classified `BOOKABLE` and would have
  been credited (`M5k-091`). No capture holds a negative or an absent total, so
  the state it defends is DOCUMENTED and not observed (`M5k-093`).
- **`assessment.decision.rule is None` means "the limits passed", NOT
  "approved".** `RiskAssessment` has no `rule` field at all; the rule is reached
  through `decision`, and is doubly optional — `decision` may be `None`, and
  even when present `rule` may be. **Five refusal paths carry a decision with
  `approved=True` and `rule=None`**: an unmanaged holding, the ATR bridge, an
  unplaceable stop, the sizer, and affordability, all of which refuse *after* the
  limits passed. Branching on rule presence reads all five as approvals.
  **`RiskAssessment.approved` is the only authoritative field** — its validator
  binds it to `intent is not None`, so the two cannot drift.
- **`evaluate` reports where it stopped; nothing infers it.**
  `RiskAssessment.stage` is a `RefusalStage` (in `core/enums.py`, beside
  `RiskRule`), set at the site that refuses. **Required but nullable** — no
  default, so every construction site says something and an approval says `None`
  deliberately. The validator mirrors `RiskDecision`'s, on the **opposite axis**:
  `approved != (stage is None)` — present on a refusal, like `rule`, and
  therefore inverted against `intent` directly above it. Adding a refusal path
  cannot forget a stage, because the parameter is required.
- **The stage vocabulary is deliberately coarser than `RiskRule`.**
  `LIMIT_REFUSED` covers all five limit rules: the stage says *where* evaluation
  stopped, `decision.rule` says *which* limit fired, and the decision is
  populated at that site. Splitting it would duplicate `RiskRule` into a second
  hand-synced vocabulary. `NO_MARK_PRICE` is separate because it refuses
  *before* the limits are consulted — an inability to compute equity, not a
  verdict. **There is no `UNCLASSIFIED`**: every member is reachable, and an
  unreachable one invites defensive branching and becomes a lazy default for the
  next refusal added. The logger's `stage is None` branch is mypy narrowing plus
  a health check, logged at `ERROR` against a fixed literal — never raised or
  asserted, because `IntentLogger` runs inside the handler that must not raise.
- **`Position.protection` is required and non-nullable — no default.** The
  tempting default is `ABSENT_BY_DESIGN`, on the grounds that it keeps one
  `Position` shape for the whole milestone and is immediately reachable under a
  both-disabled config. Reject it: `ABSENT_BY_DESIGN` asserts "no protection is
  expected here", and that assertion is the **off-switch for the divergence
  detector** on that position. A `Position` built by a path that forgot the field
  would be one the reconciler has been instructed to ignore, and the instruction
  came from nobody. A default should be the value most likely to be *noticed* when
  wrong; this is the value least likely to be.

  Same reasoning as `RiskAssessment.stage`, one notch stronger. `stage` is
  *required but nullable* because "no stage" is a real state; `protection` has a
  member for every real state, so it is required and non-nullable — and a new
  construction site cannot forget it, because it will not construct. `Position` is
  constructed nowhere in `src/` today, so the whole bill is fixtures.

  **Do not add a `model_validator` to `Position` in M5** — not even to enforce
  "`ABSENT_BY_DESIGN` implies both levels absent". `Position` carries
  `validate_assignment=True`, so a `mode="after"` validator re-runs on *every*
  assignment and would observe the intermediate state between
  `advance_trailing_stop`'s two writes. The prescribed fix — collapse those writes
  into one method on `Position` — has to land first, and it is not M5's.

  **THE EXECUTOR CONSTRUCTS EVERY `Position` WITH `ProtectionState.UNKNOWN`.**
  Ruled at M5e. No position is trusted until the reconciler has seen its
  protection resting at the venue — acceptance is not activation, and a
  placement response is not an observation of what rests.

  The error direction decides it: a position wrongly marked `UNKNOWN` costs
  entries until the next pass corrects it, while one wrongly marked `ACTIVE` is
  priced off a stop nobody confirmed. And ruling this way **does not foreclose**
  stamping at construction later, if `orderReports` is ever measured and shown
  to carry the compare set; ruling the other way requires that measurement
  **first**, and obtaining it requires a dispatch.

  It also settles what `last_reconciled_at is None` means, by collapsing the
  question: unstamped implies `UNKNOWN` implies untrusted implies uncomputable,
  so every reading of `None` coincides in behaviour and the choice is a label
  rather than a decision. `None` is treated as maximally stale.

  **This is a constraint on a caller that does not exist**, which is exactly why
  it is written here. Nothing enforces it, because nothing constructs a
  `Position` yet.
- **Requested protective levels are immutable ONCE SET, not immutable after
  entry.** The distinction is load-bearing. Reconciliation is keyed off what was
  *requested*; a position with nothing requested gives it nothing to compare, so
  the reconciler is **structurally silent** on it and no amount of budget or
  cadence resolves the state. Such a position also refuses every entry,
  portfolio-wide, permanently.

  So a position that has *never* had a requested stop is outside the immutability
  rule's premise, and protection may be **re-requested** through the same
  next-generation machinery Q-C §7 specifies for unprotected divergence. A level
  that *has* been set stays immutable. `trailing_stop` is explicitly outside this
  rule in both directions — it is rewritten every bar by design.

  Where detectable at boot it is refused at boot, before any socket, in the family
  of the five existing root refusals. Where it is not, it escalates as a terminal
  `CRITICAL` — see `docs/QB_ESCALATION.md`, site 5.
- **Pre-existing base holdings are counted toward equity and never adopted as
  positions.** Not adopting at all is unsafe — `has_position` would be `False`
  regardless of what the account holds, so a `BUY` passes `ALREADY_IN_POSITION`
  and pyramids onto a manual holding, sized against an equity that excludes it.
  Adopting fully manufactures the stopless-position state at every boot and means
  the bot eventually sells an asset a human bought. So: count them, refuse entries
  on their symbol, never construct a `Position`. `CLOSE` then finds none and
  returns `NOTHING_TO_CLOSE`, so "the bot never sells it" is enforced by the
  existing code path rather than a new guard. Materiality is `min_notional` —
  a holding too small to sell is dust. The snapshot is taken at boot **before any
  `Position` exists**, which is what stops `equity` double-counting bot-owned base.
  See `docs/QC_PROTECTIVE_ORDERS.md` §5b.

  > **ANNOTATED AT M5l P81 (C32a), with P77 S6's text as the project owner
  > accepted it at P78:** *"Restored positions exist before the snapshot (I5)
  > and are excluded from it, so the exclusion now does the work the ordering
  > did. A holding with no record is still never adopted."* From C32a
  > `live_system` restores positions from the store before
  > `_snapshot_unmanaged_holdings` runs, and that snapshot skips every symbol
  > the portfolio already holds. **What survives:** the decision entire --
  > count pre-existing holdings, refuse entries on their symbol, never
  > construct a `Position` for one.

**Execution**
- **The signal handler may perform I/O; it may not perform *unbounded* I/O.** The
  old rule was "no I/O", it lived in one docstring in `engine/modes.py`, and it was
  the consequence stated as the prohibition: handlers are awaited sequentially from
  `_on_candle`, itself awaited from the provider's `_notify` on the stream's
  dispatch task, so handler latency is charged directly to the candle pipeline.
  M4a's handler was I/O-free because it had nothing to do. M5's places orders. The
  invariant that survives is **the candle pipeline must never be blocked by latency
  we do not bound ourselves** — a budget, not an abstinence.

  Dispatch stays **inline**. A bounded queue with a single consumer was rejected:
  it makes `Portfolio` writable from a task that is not the one reading it, and the
  first bug that buys is a **duplicate entry** — signal enqueued, not yet placed,
  next bar's `BUY` sees `has_position` false and enqueues a second. That is a money
  bug traded for a data bug (a missed bar, which the buffer already tolerates and
  already logs). Fire-and-forget was rejected outright: unbounded tasks, no
  ordering, no backpressure, exceptions parked in objects nobody awaits.
- **A budget may refuse to BEGIN work. It must never abandon a write in flight.**
  A placement that runs past its share overruns; the overrun is charged to the next
  invocation's dispatch share. Abandoning a submission mid-flight produces a state
  nobody can read.
- **Reconciliation holds a reserved floor; dispatch cannot borrow from it.** The
  budget splits `B_dispatch + B_recon`, and the skip rule points at dispatch:
  **between skipping a placement and skipping a reconciliation, skip the
  placement.** A skipped placement is a missed trade — a refusal, a value, logged,
  with a reason. A skipped reconciliation is a ledger drifting from reality *while
  the bot keeps trading on it*, and its three dangerous readers are equity
  (overstated ⇒ sizes too large **and** the daily-loss threshold too generous),
  realised P&L (the loss unbooked) and cooldown (never started after a stop-out).
  The floor is what stops a `CLOSE`-emitting strategy from starving reconciliation:
  `CLOSE` is ungateable by design, costs three round trips, and would otherwise
  hold the whole budget every bar.
- **The dispatch deadline is its own field, not `exchange.requests_timeout_s`.** On
  the shipped `config.yaml` a three-call `CLOSE` at the general 10-second timeout is
  30s, and two pairs closing on the same minute is 60s — the entire bar, before
  reconciliation has run. **The field bounds the whole dispatch sequence — worst
  case that three-call `CLOSE` — and is the only configured number; the per-call
  share is derived from it, not set.** On the shipped `config.yaml` the coherence
  constraint admits `D <= 10.5s`, whose derived per-call share is ~3.5s. It is that
  *derived* figure that is roughly a third of the general timeout, never the field
  itself — read the two as one and the per-call deadline lands near 1.1s, below
  plausible venue round-trip, which manufactures the ambiguous write the budget
  exists to prevent. The arithmetic that fixes it is enforced at config load: see
  `docs/M5_NUMBERS.md`.

  > **ANNOTATED at M5f — "THREE-CALL `CLOSE`" COUNTS Q-C §4b's THREE *STEPS* AS
  > THREE *CALLS*, AND THAT EQUATION IS FALSE.** Nothing above is rewritten and
  > no number is changed. The rule stands: the field bounds the whole sequence,
  > it is the only configured number, and the per-call share is derived from it
  > by dividing by the call count of the longest sequence. **Only the call count
  > is wrong**, and with it the `30s` and `60s` arithmetic in the first sentence.
  >
  > **It covers the bullet three lines above this one too** — *"`CLOSE` is
  > ungateable by design, costs three round trips"* — which is the same claim in
  > different words, in a different locked decision. Named here rather than
  > annotated separately, because a duplicate annotation is permanent.
  >
  > **Why, from three measured facts, each quoted from where it lives.** Q-C
  > §4b on the middle step: *"The confirming query decides what happens next,
  > and it reads `executedQty` on each leg, not merely `status`"*.
  > `OrderListEntry` in `core/models.py`, MEASURED against a captured payload:
  > *"Q-C section 7's compare set (`status`, `executedQty`, `origQty`,
  > legally-sendable prices) is therefore not obtainable from a list read-back
  > at all; it needs a per-order query per leg."* And `ExchangeClient.get_order`
  > in `core/interfaces.py`, MEASURED: *"immediately after a cancel,
  > `get_own_open_orders` returned nothing while this endpoint still reported
  > the order as `CANCELED`… never-placed, cancelled and filled are
  > indistinguishable from there, and only this separates them."*
  >
  > So the confirm step is **per-leg point queries** — neither an enumeration
  > nor a list read-back can serve it, and after a cancel the enumeration is
  > empty. The cancel is one call (MEASURED at M5c: one cancel collapses the
  > whole list) and the sell is one.
  >
  > **Measured worst cases, in calls.** OTOCO **5**, OTO **4**, unprotected
  > **1**, and the recovery-bearing entry path **3** — place, did-it-place?,
  > re-place. So the two limbs disagree, which is what makes the divisor a
  > ruling rather than an arithmetic step.
  >
  > **NO REPLACEMENT SHARE IS STATED HERE.** Whether the confirm step queries
  > all three legs or only the two protective ones is **UNRULED** and reserved
  > to the project owner; it decides 5 against 4. Ruled by the reviewer under
  > delegation, not by the project owner.

  > **ANNOTATED AT M5l (`M5l-034`): *"On the shipped `config.yaml` the
  > coherence constraint admits `D <= 10.5s`"* IS FALSE, and was before
  > `9f364dd`.** The 10.5 s is the two-term formula at two pairs and
  > `T_recon = 3.0`; the check has carried a third, settlement, term since
  > `e511e6d`. RENDERED at `9f364dd` by validating the committed config
  > through `AppConfig` with only `dispatch_deadline_s` varied, in memory:
  > `D = 9.25` is accepted and `D = 9.26` refused. So the ceiling on the
  > committed file is **9.25 s**, and the shipped `D = 9.0` sits 0.25 s under
  > it. **What survives:** the rule entire -- the field bounds the whole
  > sequence, is the only configured number, and the per-call share is
  > derived from it -- and the M5f annotation above.
- **A timed-out write is resolved by query, never by retry.**
  `BaseExchangeClient._call` already narrows placement to `idempotent=False`,
  retrying only `RateLimitError` — a 429 is rejected pre-acceptance, and an
  order-list submission is refused as a unit, so nothing partial survives one. A
  **connection** timeout is different: the placement may have landed. Mark it
  unknown and **query the IDs we would have sent**, which Q-C §6 makes derivable at
  generation 0 by pure computation, no persistence, no I/O. This is that scheme's
  first real use and the reason it was designed that way.

  Found ⇒ it placed; reconcile. Not found ⇒ nothing rests; re-place at the **same**
  generation. Query failed ⇒ re-place anyway, because a duplicate lands as
  `-2010 'Duplicate order sent.'`, which Q-C §8 classifies as a **success signal**.
  The re-place is idempotent *by the venue*, not by us.

  > **FALSIFIED FOR ORDER LISTS at M5c. The sentence immediately above is the one
  > that fails**, quoted so it cannot be mistaken for a neighbouring claim:
  > *"Query failed ⇒ re-place anyway, because a duplicate lands as `-2010
  > 'Duplicate order sent.'` … The re-place is idempotent by the venue, not by
  > us."*
  >
  > **Measured: it is not.** An exact duplicate order list is **accepted** — a new
  > `orderListId`, new leg `orderId`s, and the leg `clientOrderId`s honoured
  > byte-for-byte — 0.647 s after the original, with both control arms also
  > accepted, so neither the list ID nor the leg IDs are deduplicated. Full
  > provenance and the table are in `docs/QC_PROTECTIVE_ORDERS.md` §8. **There is
  > no venue-side idempotence for order lists to rest on.**
  >
  > **The asymmetry is what makes this fatal rather than partial.** The
  > measurement was taken against a *terminated* original. A rejection there would
  > have generalised **upward** to the live case; **acceptance does not generalise
  > downward**. And the recovery path cannot know which state it is in — that
  > ambiguity is the entire reason it exists. **So there is no state in which the
  > rule is known safe**, rather than one uncovered corner.
  >
  > **The worst case, and it is UNMEASURED:** the original placed, its working leg
  > filled, protection live — and the re-place opens a **second entry**. A double
  > position, unprotected by anything that counted it, arriving through the path
  > written to prevent exactly that. Nothing measured says the venue refuses it,
  > and after the above there is no longer a reason to expect it to.
  >
  > **No replacement rule is written here, deliberately.** This is a locked
  > decision being unlocked, and it gets its own Phase 1 rather than a repair
  > improvised inside an annotation.

  > **THE ANNOTATION ABOVE IS ITSELF WRONG, corrected here rather than deleted,
  > because the rule it broke says so — a finding later found wrong is annotated
  > in a subsequent block, never amended. This is that rule's first real use.**
  >
  > **The recovery rule is NOT falsified. It stands exactly as written.** Arm 10
  > measured the live case directly: a list confirmed live by read-back
  > immediately beforehand — `listOrderStatus: EXECUTING`, `listStatusType:
  > EXEC_STARTED`, working leg `NEW`, both pendings `PENDING_NEW` — was
  > resubmitted byte-identical and returned **`-2010`, HTTP 400, `"Duplicate
  > order sent."`**. That is precisely the success signal Q-C §8 classifies, in
  > precisely the state this recovery path runs in. *(TESTNET, BTCUSDT,
  > 2026-08-12.)*
  >
  > **Why the earlier annotation was wrong, which is the transferable part.**
  > Every arm of the first probe ran against a **terminated** original. The arm
  > set was therefore **structurally incapable of distinguishing ID release from
  > absence of deduplication** — the two hypotheses predict identical results in
  > every state it sampled. All three acceptances were correct observations; they
  > were observations of the wrong state. **The defect was in the design of the
  > arm set, not in any measurement it made.**
  >
  > **The actual rule, measured: a client order ID is unique against LIVE orders
  > only; a terminal order's ID is RELEASED and immediately reusable** — see Q-C
  > §6. The re-place branch table against that rule is in Q-C §8; the one branch
  > still not measured is a filled working leg with live pendings, which needs a
  > fill.
  >
  > **`M5c-B` at `9c47858` is annotated by this commit and is not amended.** The
  > worst case it names is not established and is now the *less* likely reading,
  > since the pending legs' IDs remain live and a byte-identical re-place would
  > collide with them.

  > **SUPERSEDED FOR ONE BRANCH ONLY, BY THE PROJECT OWNER, at M5f. The rule
  > above is not falsified and the annotation immediately preceding this one is
  > not withdrawn — both were correct when written and remain correct for every
  > branch this block does not name.**
  >
  > **The ruling, verbatim: "Fail-closed on UNRESOLVED states for Ruling 2."**
  >
  > **WHICH BRANCH.** Exactly one: *"Query failed ⇒ re-place anyway."* On a
  > verdict of `UNRESOLVED` the caller now **keeps its pending record and
  > re-places nothing**, retrying the query on the next candle-handler
  > invocation out of that invocation's fresh dispatch budget.
  >
  > **WHAT STANDS, unchanged.** That a timed-out write is resolved **by query,
  > never by retry** — the whole first paragraph. That the IDs are derivable at
  > generation 0 by pure computation. That `-2010 'Duplicate order sent.'` is a
  > **success signal**, and the arm-10 measurement establishing it against a
  > **live** list. The *"found"* branch is not merely untouched but implemented:
  > a `PLACED_LIVE` verdict now records the position it proves exists.
  >
  > **THE GROUNDS, and they are the owner's rather than a new measurement.**
  > Q-C §8's re-place branch table marks one row **REASONED and never
  > measured**: placed, working leg **filled**, pendings still live. That is the
  > row in which a re-place opens a **second, unprotected entry**. The preceding
  > annotation names it as the one branch still unmeasured and says it *"needs a
  > fill"*; obtaining that measurement is separately reserved. So the reversal is
  > a choice about an **unmeasured** row, not a correction of a measured one —
  > and it takes the reading whose wrong answer is reversible: a refused recovery
  > costs a missed trade, a duplicated entry cannot be un-placed.
  >
  > **WHAT FAIL-CLOSED COSTS AS THE TREE NOW BEHAVES.** An `UNRESOLVED` verdict
  > leaves an order list that **may be live** with no `Position` recorded against
  > it, and `reconcile_open_positions` iterates `portfolio.open_positions` — so a
  > list with no position is **structurally invisible** to the reconciler. What
  > bounds that is the pending record surviving to the next invocation and the
  > query being retried there: **up to one bar**, 60 s on the shipped pair list.
  > Within the window `has_position` is false for that symbol, but `dispatch`
  > refuses on it by its own pending guard rather than by any limit, so no second
  > entry can be opened against it.
  >
  > **The residual cost is process death inside that window.** `PendingPlacement`
  > is in-process and is not persisted, so a crash between the ambiguous write
  > and the next bar loses the only record that a list may be resting. That is the
  > whole of what fail-closed cannot bound, and it is smaller than it was: until
  > `0c10a38` a *successfully resolved* `PLACED_LIVE` also stranded its list, with
  > no bound at all.
  >
  > **WHERE THE CODE IS.** `OrderExecutor.__call__` in
  > `src/trading_bot/execution/executor.py`, landed at `8ca878e` and corrected at
  > `0c10a38`. Before `8ca878e` this conflict was two documents disagreeing; from
  > it, one of them executes.
  >
  > Ruled by the project owner.

  **That guarantee is MEASURED for a duplicate client order ID and UNMEASURED for a
  duplicate order *list*.** The recovery path's classifier depends on it. Settled by
  a rejection — resubmit an accepted list's exact parameters and read the error —
  and that measurement is M5c's, not a soak question.
- **Dispatch carries its own retry budget, supplied per call, not per client.**
  `retry_attempts=4` with `wait_exponential(multiplier=0.5, max=8.0)` can spend ~14s
  inside one call, and under an inline handler that is charged to the pipeline. A
  retry policy is a property of what is being asked, not of who is asking, and one
  client should not need a twin to say "this one is a write on the hot path".

  > **THE `~14s` DOES NOT REPRODUCE, and it is not loose prose — it is this
  > rule's stated evidence.** Annotated at M5d, not deleted, because a figure
  > removed leaves no trace that the rule ever rested on it.
  >
  > **It reproduces as none of the three quantities that exist.** Backoff alone is
  > **3.5 s**: `base.py:72` builds `stop_after_attempt(self._retry_attempts)` and
  > passes the configured `4` straight through with no `+1`, so four attempts mean
  > three waits, and `tenacity 9.1.4` computes
  > `multiplier * exp_base ** (attempt_number - 1)` — `0.5, 1.0, 2.0` — with
  > `max=8.0` never binding. A single attempt bounded by
  > `exchange.requests_timeout_s` is **10 s**. The worst case for a write is
  > **43.5 s** (4 x 10 + 3.5). MEASURED twice over: by reading the stop
  > construction, and by driving the real `_call` with a recording sleep against a
  > permanently failing `RateLimitError`, which reported 4 attempts and waits
  > `[0.5, 1.0, 2.0]`. **The derivation of `~14s` is unrecorded** and is not
  > reconstructed here.
  >
  > **The rule's PRINCIPLED half stands, untouched** — a retry policy is a property
  > of what is being asked, not of who is asking. **Its EMPIRICAL half now rests on
  > the corrected accounting**, which is a different argument reaching the same
  > place: the masking window is backoff *plus* attempt latency, and
  > `requests_timeout_s` binds **per attempt**, not per `_call`
  > (`BaseClient._get_request_kwargs` applies `self._requests_params` inside
  > `AsyncClient._request`, one HTTP round trip; `aiohttp 3.14.2` coerces a bare
  > number to `ClientTimeout(total=...)`, so it takes effect — MEASURED). On that
  > accounting a write exceeds `dispatch_deadline_s = 9.0` **with no retry at all**,
  > which is a stronger case for the rule than `~14s` was.
  >
  > **A caution the correction earned:** the first attempt to re-derive this
  > compared 3.5 s of backoff against 9.0 s and concluded the empirical half was
  > defused. That was wrong because it accounted for backoff and omitted latency.
  > **Note also that WHICH budget applies is unstated** — `D = 9.0`, or the
  > per-candle-handler pipeline budget `alpha x T_min = 30 s`. 43.5 s exceeds both,
  > so nothing turns on it here; it is flagged so the next reader does not pick one
  > without noticing there was a choice.
- **Fills are observed by polling, and the trigger is deliberately not the
  position's own bar.** Reconciliation runs over **every** open position on **any**
  pair's candle, so staleness is bounded by the *shortest* configured timeframe
  rather than the slowest position's. Passes are deduplicated by
  `last_reconciled_at` — a position is re-read only once its stamp is older than the
  shortest timeframe — so two pairs closing on the same minute pay for one pass, not
  two. Positions are visited **oldest stamp first**, so a pass cut short by the
  budget always advances the stalest one instead of starving a fixed tail.

  > **TRUE, AND RADICALLY INCOMPLETE: OBSERVATION IS WHERE IT ENDS.** MEASURED
  > at M5g's run 3 — a `STOP_LOSS` leg reported `FILLED` with `0.02257000`
  > executed on nine consecutive passes, the account realised `-35.38691640`
  > USDT, and **the ledger did not change**. Fills are observed. Nothing is
  > *done* with the observation.
  >
  > **What happens when a fill is seen:** the leg classifies `UNKNOWN`, that is
  > written to `Position.protection`, a warning is logged, and — because
  > `UNKNOWN` is outside `_TRUSTED_PROTECTION` — committed risk becomes
  > uncomputable and further entries are refused. **What does NOT happen:** the
  > position is not closed, no proceeds are credited, no realised P&L is
  > accrued. `record_realised_pnl` has one call site, inside `close_position`,
  > which has **zero callers** — so `realised_today` returns `Decimal(0)`
  > forever and the daily-loss limit's realised term is structurally dead.
  >
  > The bot does halt after a stop-out, but by the wrong mechanism and for a
  > wrong stated reason: it says protection is untrusted where the truth is that
  > the position is gone. That halt is in-process only, and a restart clears it
  > — equity self-corrects from the venue at boot while realised P&L cannot,
  > because nothing ever wrote it. **A restart heals the balance sheet and
  > erases the income statement.**

  A user-data stream is the correct successor and is deliberately deferred: a
  listen-key lifecycle, a second socket with its own reconnect story, and a **worse**
  failure mode than polling — a silently dead stream leaves us believing we are
  current, where polling's staleness is at least bounded by its own cadence. It
  would not remove the reconciler either; boot and divergence still need it.

  > **ANNOTATED BY THE PROJECT OWNER'S RULING A AT M5k: EVERY OPEN POSITION
  > EXCEPT A HELD ONE.** The ruling, verbatim: *"Once
  > `Position.unbookable_fee_mismatch` is set, the reconciliation driver skips
  > active protective checks, order queries, and trade settlement on
  > subsequent passes."* The flag is named `Position.settlement_hold` by the
  > owner's ruling PIN-1. A held position -- its exit FILLED and could not be
  > booked (R2) -- is left out of `reconcile_open_positions`'s due set: no
  > enumeration, no point query, no settlement, no stamp. Its stamp therefore
  > ages, and entries are refused first as `COMMITTED_RISK_UNKNOWN`, then as
  > `POSITION_STALE` once it passes `risk.max_position_staleness_s` -- the
  > accepted consequence, in the ruling's words: *"The un-cleared position
  > will cross the staleness boundary, transitioning entry refusal from
  > `COMMITTED_RISK_UNKNOWN` to `POSITION_STALE`."* No entry is admitted at
  > any instant between the two. **What survives:** every UNHELD position is
  > still reconciled on any pair's candle, and the dedup and oldest-first
  > rules above are unchanged.

  > **RE-RULED BY THE PROJECT OWNER AT M5l (P74, C26).** The ruling, verbatim:
  >
  > "Reconciliation runs, on any pair's candle, over every open position not
  > held under ruling A. A position is re-read once its stamp is strictly
  > older than the shortest enabled timeframe T. The staleness guard samples
  > the stamp only in `evaluate`, after reconciliation on the same candle, so
  > on a healthy feed the age it observes is at most T plus the time from the
  > candle's close to that read, plus one T for each consecutive call-cap
  > deferral of that position (M5l-066); after a feed gap the first candle can
  > find the stamp as old as the gap (M5l-095). Without position churn, and
  > because the per-pass call cap is max(max_open_positions, L + 1), so it is
  > at least L + 1 by construction, a healthy feed allows at most n - 1
  > consecutive deferrals, n being min(max_open_positions, enabled pairs)
  > (M5l-084); the config-load floor on
  > max_position_staleness_s is sized from that bound so the guard does not
  > fire on a healthy, churn-free system. Churn, a position opening on a freed
  > slot and sorting first while unstamped, can add deferrals beyond n - 1
  > (measured up to n + 1, M5l-092); no bound is claimed for it. What is
  > guaranteed is that any stamp over the configured bound refuses every entry
  > (risk/manager.py, _stale_positions and the POSITION_STALE refusal in
  > evaluate), measured with no entry admitted over the bound in every churn
  > arm and in the gap arm (M5l-092, M5l-095). The cost of churn is refused
  > entries and later detection of fills, never an entry admitted over the
  > bound. A failed call, or a neighbour whose legs never resolve, lets the
  > stamp age without bound; catching that is the guard's purpose."
  >
  > **What it supersedes:**
  > - The bullet's "so staleness is bounded by the *shortest* configured
  >   timeframe rather than the slowest position's". A bound exists only on
  >   a healthy feed, and it adds the handling time and one bar per call-cap
  >   deferral. P-2 item 2 in `docs/NEXT_MILESTONE.md` had carried the
  >   contradiction since M5g.
  > - *"a position is re-read only once its stamp is older than the shortest
  >   timeframe"* is sharpened to *strictly* older (`_is_due`'s `>`).
  > - The user-data paragraph's *"polling's staleness is at least bounded by
  >   its own cadence"* (`M5l-097`). It was false before this ruling: a failed
  >   call or unresolved legs let a stamp age without bound (`M5l-085`), and a
  >   feed gap is sampled whole (`M5l-095`). Polling's staleness is
  >   *visible* -- the stamp ages where the guard reads it -- not bounded.
  >
  > **What survives:** the trigger (any pair's candle, not the position's own
  > bar), the dedup by `last_reconciled_at`, oldest-stamp-first visiting, ruling
  > A's exclusion, and the user-data stream's deferral with its other reasons.
  > A silently dead stream still leaves the bot believing it is current. The
  > next bullet's *"The shortest timeframe is a floor, not a bound"* is
  > consistent with this ruling and unchanged.
  >
  > **AMENDED BY THE PROJECT OWNER AT M5l P89 (C41), one clause, in place.**
  > The owner's locked-text ruling replaced *"Because configuration load
  > refuses max_open_positions below L + 1,"* with *"Because the per-pass call
  > cap is max(max_open_positions, L + 1), so it is at least L + 1 by
  > construction,"*; the clause is lower-cased above where it continues a
  > sentence. Everything else in the ruling stands. The replaced clause is
  > recorded here because it was the ruling's text: it was true until C41
  > removed the refusal, and C41 made the cap `max(N, L + 1)` instead
  > (`docs/NEXT_MILESTONE.md` P-3o).
- **There is no static staleness guarantee — only what `last_reconciled_at`
  reports.** The shortest timeframe is a floor, not a bound: add the query's own
  latency, add every bar the budget skipped, add every bar that never arrived
  because the feed dropped and the buffer does not backfill. So the decision path
  **reads the stamp** rather than trusting the cadence: an open position staler than
  `risk.max_position_staleness_s` refuses new entries under its own `RefusalStage` —
  not because a limit fired, but because the ledger is not current enough for the
  limits to mean anything. That refusal is also what frees the budget the reconciler
  needs, so the system oscillates — trade, go stale, refuse, reconcile, trade —
  rather than wedging.

  The same check runs in the per-candle reconciliation driver, which fires on quiet
  bars where nothing evaluates. There the response is escalation, not refusal: a bot
  that is not trading is not harmed by staleness, but "an unmonitored open position
  and no alarm" is the state an operator most needs told.

  > **THE REFUSAL HALF LANDED AT M5e AS `RefusalStage.POSITION_STALE`; THE
  > ESCALATION HALF DID NOT, AND IS BLOCKED BY TWO CORRECT DECISIONS.** The
  > guard sits between `_mark_prices` and the committed-risk check — **ahead of
  > it deliberately, because staleness names the CAUSE where
  > committed-risk-unknown names the CONSEQUENCE**, and an operator reading "the
  > ledger is not current" can act where one reading "committed risk is unknown"
  > must work backwards to the same place. That ordering is pinned by a test on
  > an input the pass really produces.
  >
  > **It is UNGATED by `stop_loss.enabled`, where the guard beside it is gated,
  > and that is a real behaviour change.** The opt-out that gate honours is
  > about *committed risk* — the operator has declared they own their exits.
  > Staleness is about whether `positions`, `position_count` and `has_position`
  > describe reality, and a `CLOSE`-owning operator still needs `has_position`
  > correct or a `BUY` pyramids onto a position that closed at the venue. The
  > change is narrow: stops off implies *everything* off, such a position
  > classifies `ABSENT_BY_DESIGN` and is stamped on the first pass, so the guard
  > fires only once the pass **stops running** — and an operator who opted out of
  > protective orders is the least equipped to notice that unaided.
  >
  > **The escalation half is blocked**, and by two decisions that are each
  > correct: Q-B §1 defines `CRITICAL` as including a halt flag on `Portfolio`,
  > which does not exist, and its N-cycle promotion needs cross-pass state, which
  > the driver deliberately refuses to hold. See `docs/QB_ESCALATION.md`, site 4.

  > **ANNOTATED AT M5k: `CRITICAL` WITHOUT A HALT FLAG WAS RATIFIED BY THE
  > PROJECT OWNER at `3e444f0` (`M5k-006`), and until now this file did not
  > record it.** The body of that commit, whose subject begins
  > `feat(execution): a diverged pass with no fill escalates`: *"Q-B SECTION 1
  > DEFINES `CRITICAL` AS A LOG LINE AND A HALT FLAG. No halt flag exists
  > anywhere in `src/`; this emits the log line alone. The departure is
  > RATIFIED by ruling rather than repaired here, and it is the shape the ten
  > existing `_log.critical` sites already take."* So of the two blockers
  > above, the first -- Q-B's halt flag, which *"does not exist"* -- is no
  > longer a defect a new `CRITICAL` site must repair; a `CRITICAL` here is the
  > log line. `docs/QB_ESCALATION.md` §1 carries the same annotation.
  > **What survives:** the second blocker, unchanged. Q-B's N-cycle promotion
  > still needs cross-pass state the driver refuses to hold, so the escalation
  > half of site 4 is still not built. And the refusal half has now fired once
  > in production (`M5k-124`).

  > **ANNOTATED AT M5o P162 (H6, R-OD): *"and the buffer does not backfill"*, in
  > the first paragraph's list of what the shortest timeframe is a floor
  > beneath, IS NO LONGER TRUE OF A HOLE THE REPAIR CLOSES.** The sentence read
  > *"add every bar that never arrived because the feed dropped and the buffer
  > does not backfill."* From `fa805ed`, when a live closed bar arrives more
  > than one timeframe after the buffer's newest, the provider fetches the
  > missing bars over REST before appending it and inserts them without
  > notifying any subscriber (R-OF); a hole of `min(buffer_size, 1000)` bars or
  > more is repaired by a reseed. **What survives, and it is the bullet's
  > argument:** the shortest timeframe is still a floor and not a bound. A
  > failed, empty or defective answer leaves the hole and the gap guard exactly
  > as before; a partial answer leaves a smaller one; a hole with no live bar
  > after it is not repaired at all; a backtest keeps every hole it was given
  > (`backfill=False`); and the repair's own worst case, 3.5 s, is charged to
  > the candle pipeline and is not a term in the coherence validator (the
  > owner's question, `M5o-073`). The staleness stamp, the refusal and the
  > escalation half above are untouched. Recorded in `docs/RUN_LEDGER.md`
  > section 91 and the results section after it.
- **An exit must always be permitted — that rule governs *limits*, not
  venue-state uncertainty.** A limit that could trap an open position would be a
  risk rule that creates risk, which is why no limit gates a `CLOSE`. It does
  **not** require dispatching a sell whose outcome the bot cannot determine:
  under Q-C §4b a failed confirming query means "do NOT sell", and suppressing
  that symbol's exits is refusing to act on unknown state, not a limit. The two
  read as a contradiction unless the scope is stated, so it is stated here. See
  `docs/QB_ESCALATION.md`, Class E.

  > **ANNOTATED BY THE PROJECT OWNER'S RULING AT M5k: A SECOND `CLOSE` WHILE A
  > CLOSE RECORD IS PENDING IS REFUSED, AND THAT REFUSES A DOUBLE-SELL, NOT AN
  > EXIT.** A pending record of kind `"close"` in `OrderExecutor._pending` means
  > this bot has already cancelled the symbol's protection and sent its MARKET
  > sell. The exit has happened at the venue, or is being resolved. `dispatch`
  > now refuses a further `CLOSE` for that symbol before `_plan_close` runs,
  > with reason `close_pending`. Without the guard, the cancelled legs report
  > nothing executed, `plan_close` answers `SELL`, and `_execute_close` sends a
  > second MARKET sell: of base already sold, or of base this bot does not own.
  > **The rule above is unchanged**: no *limit* gates a `CLOSE`. This is the
  > venue-state case it already scopes out, and the refusal lifts when the
  > record resolves.

  > **ANNOTATED BY THE PROJECT OWNER'S RULING B AT M5k: A `CLOSE` FOR A HELD
  > POSITION IS REFUSED, AND THAT TOO REFUSES A DOUBLE-SELL, NOT AN EXIT.** The
  > ruling, verbatim: *"Refuse incoming `CLOSE` signals in `OrderExecutor` if
  > the target position is flagged with `unbookable_fee_mismatch` (paralleling
  > the active `close_pending` guard)."* The flag is named
  > `Position.settlement_hold` by the owner's ruling PIN-1; the ruling's own
  > name is kept above for traceability. A held position has an exit that
  > already FILLED at the venue and could not be booked (R2): a fee in an
  > asset this ledger cannot subtract, or a fill that is not a sell.
  > `dispatch` refuses a further `CLOSE` for it with reason
  > `close_settlement_held`, after the `close_pending` guard and before
  > `_plan_close` runs, so no leg is read. The executor-held case also holds a
  > close record and meets `close_pending` first -- one refusal, not two; this
  > guard is what covers the reconciler-held case, which has no record. **The
  > rule above is unchanged**: no *limit* gates a `CLOSE`. The exit has
  > happened; the refusal lifts only with the position, at a restart, because
  > the hold is in memory.
- **R6: NO SPECULATIVE VENUE QUERY WHEN AN EXIT IS UNBOOKABLE, MISSING OR
  DIVERGED — AND SETTLING A CONFIRMED FILL IS NOT ONE.** Ruled by the project
  owner at M5k. R6 forbids a query made to search for an explanation:
  `get_balances` probing to infer whether base left the account, or hunting
  for an order that is no longer where it was. It does not forbid
  `get_my_trades` for an order the venue has CONFIRMED FILLED. That is
  settlement accounting — the fee and fill time that booking an established
  fill needs — not a question about whether anything happened.

  **IT SUPERSEDES A5's FLAT FORM, "ZERO VENUE CALLS INSIDE `_book_exits`".**
  As of `9f3deb1` that form was recorded in two places. The docstring of
  `test_the_escalation_books_nothing_and_saves_nothing` in
  `tests/unit/test_reconciliation_driver.py` read *"R6: zero venue calls
  inside `_book_exits`, and the ledger untouched."* And the signature enforced
  it: `def _book_exits(` was synchronous and was called as
  `self._book_exits(reported, now=now)`, with no `await`, so it could not reach
  the async client at all. The commit that landed A5, `3e444f0`, states a
  narrower form, for the diverged branch alone: *"NOTHING IS BOOKED AND NO
  VENUE CALL IS MADE."* Whether `_book_exits` makes a call is from here a
  property of where a settlement fetch lands, not of R6.

  **TWO CASES THIS RULING DOES NOT SETTLE.** A `PARTIAL_FILL` exit, where the
  venue confirms an execution short of the position, and a `NO_QUOTE_TOTAL`
  exit, where the venue confirms the leg FILLED and reports no quote total,
  each sit on both sides of the line drawn above: unbookable, and confirmed
  filled. Whether `get_my_trades` for either is settlement or speculation is
  unruled, and nothing here should be read as deciding it.

  **WHERE A SETTLEMENT FETCH LIVES IS NOT RULED HERE.** It may run in the
  driver's async `__call__` and hand `_book_exits` what it fetched, leaving
  `_book_exits` synchronous and call-free; or `_book_exits` may itself become
  async. This rule holds under either and chooses neither.

  > **BOTH CASES ARE NOW RULED, AND SO IS WHERE THE FETCH LIVES -- by the
  > project owner, for the commit whose subject begins `feat(accounting):
  > exits book net of the venue's own fee`.** The three paragraphs above were
  > true when written and stay standing.
  >
  > **`PARTIAL_FILL` is not settled**: zero venue calls, no `close_position`,
  > and the position keeps `UNKNOWN` -- the behaviour it already had.
  > **`NO_QUOTE_TOTAL` is ruled; implemented in the follow-up commit**: one
  > `get_my_trades` for the order is permitted, and the sum of
  > `quote_quantity` across its fills supplies the missing total so the exit
  > books. MEASURED as a premise: on the seven multi-fill SELL orders
  > carrying a booking line, the summed `quoteQty` equals the venue's
  > `cummulativeQuoteQty` by value and by exponent, in the captures whose
  > SHA-256 are
  > `111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970`,
  > `b02a4ef6385f0c188496f265ba487302bb15929dc9061077e741ac3977062a1b` and
  > `e747b3e80ce3be4f76da41da7262ef19adacfc3c34b0fcb739b4055dc44c2589`.
  > That it holds where the total is ABSENT is reasoned: there, nothing can
  > be compared.
  >
  > **The fetch lives in `_book_exits`, which is now async**: exactly one
  > call per verified bookable exit, bounded by `reconcile_deadline_s` at one
  > attempt. Diverged and unbookable exits make none, and a failure skips
  > that position while the pass continues.

  > **ANNOTATED BY 3b-2, WHICH IMPLEMENTS `NO_QUOTE_TOTAL` UNDER THE PROJECT
  > OWNER'S DECISIONS 1 AND 2.** Two sentences above stop being true of the
  > tree, and both stay standing because they were true when written.
  > *"`NO_QUOTE_TOTAL` is ruled; implemented in the follow-up commit"* is
  > discharged here, not in the commit that followed it. *"Diverged and
  > unbookable exits make none"* is false for exactly one unbookable outcome:
  > `NO_QUOTE_TOTAL` now spends the one `get_my_trades` the ruling permits, and
  > books from that same settlement, holds, or defers. **What SURVIVES, and
  > Decision 1 is why:** *"`PARTIAL_FILL` is not settled: zero venue calls"*
  > stays TRUE whether or not the venue priced the fill. Decision 1, verbatim:
  > *"Reorder the evaluation sequence for unpriced fills to assess Actionable
  > status (A), Quantity completeness (P), and Cost basis presence (C) before
  > spending a venue call on Missing Quote Total (Q)."* A diverged, partial or
  > cost-basis-less exit makes none. Decision 2, verbatim: *"Deprecate and
  > remove `_sold_unpriced`. Route any trade query failure or incomplete fill
  > resolution at Site A directly through the standard deferral pathway to
  > Site B under the in-memory N = 5 bar retention ceiling."*

- **THE LEDGER IS NET OF EXIT FEES AND GROSS OF ENTRY FEES.** Ruled by the
  project owner at M5k as R-a, recorded in the fee commit's body -- the commit
  whose subject begins `feat(accounting): exits book net of the venue's own
  fee` -- as *"EXIT fees only: the ledger is net of exit fees and gross of
  entry fees, a partial-net ledger by fee SIDE"*. Every booking subtracts the
  exit order's settled fee; no site nets an entry commission, because entry-fee
  netting is the live-trading block's own subject. So `realised_pnl` is
  overstated by exactly the entry commissions, and a reader comparing it with
  an exchange statement will find that gap and nothing else. **It is not the
  two-of-three split the money rule rejects**: that was partial by booking
  SITE, where no reader could tell which close path ran; this is partial by fee
  SIDE, uniformly, and it is written here so it is not rediscovered as a
  defect.

  > **ANNOTATED AT M5o P168 (H3), under R-OD (*"Locked text falsified by an item
  > is annotated in place when that item lands"*): *"no site nets an entry
  > commission"*, *"GROSS OF ENTRY FEES"* AND *"`realised_pnl` is overstated by
  > exactly the entry commissions"* ARE NO LONGER TRUE OF A RECORDED QUOTE-ASSET
  > ENTRY FEE.** The project owner's H3 design, verbatim: *"The entry fee
  > (amount and asset, from H1's settlement) is persisted on the position. Under
  > R-OE: a quote-asset fee is added to the entry cost and allocated per part, so
  > realised P&L and the daily-loss input include it; a base-asset fee is
  > recorded only, and H4 nets it into quantities; a third-asset fee is
  > recorded, and the trade's net P&L is marked UNMEASURED (R-OC)."* From H3
  > `Position.entry_fees` is set from the entry's settlement, persisted at
  > schema 9, and `Portfolio._entry_cost` adds the quote-asset part, so the whole
  > close, the deferred booking, each part's share, the dust close and the
  > restored exit all net it. **What survives, and it is most of the bullet's
  > reasoning:** the ledger is still partial-net by fee KIND and not by booking
  > site. A BASE-asset entry fee is recorded and subtracted nowhere until H4; a
  > THIRD-asset fee is recorded and marks the trade UNMEASURED; a position whose
  > fees were never recorded (`entry_fees is None`, every position opened before
  > H3 and every restored from a schema-8 record) books GROSS and its booking
  > line says `entry_fee_unrecorded`. So a reader comparing `realised_pnl` with
  > an exchange statement still finds a gap, now bounded by those three cases.
  > Every commission any capture holds is still zero (`docs/RUN_LEDGER.md`
  > section 84), so no non-zero fee has been netted outside a test, and the live
  > block below is unchanged: it waits on H4's quantity netting and the fee
  > capture, not on this.

- **ONE `Trade` PER FILL; AGGREGATION BELONGS TO THE LEDGER, BY SUMMING, NEVER
  BY DIVIDING.** Decided at M5k by measurement, in the words of the commit that
  widened the port, `feat(core): a fee that cannot lose its denomination`:
  *"ONE `Trade` PER FILL, AND THE MEASUREMENT DECIDED IT RATHER THAN A
  PREFERENCE. An aggregate per order would have to publish a weighted average
  price, and `quote_quantity / quantity` reaches the 28-digit context precision
  on 10 of the 11 multi-fill orders measured"* (`M5k-031`). So
  `ExchangeClient.get_my_trades` returns one `Trade` per fill, and
  `settle_exit` totals one order's fee, quote quantity and quantity by
  addition. A figure that needs a unit price is derived by whoever needs it,
  from whole fills, and says so; the adapter never rounds a total the ledger
  must keep exact.

- **A CLOSE WHOSE SETTLEMENT CANNOT BE READ IS RETAINED FOR FIVE OF ITS OWN
  SYMBOL'S BARS, THEN DROPPED UNBOOKED AT `CRITICAL` -- N = 5, VARIANT L.**
  Ruled by the project owner at M5k. `_SETTLEMENT_RETRY_BARS: Final = 5` in
  `execution/executor.py`, whose comment reads: *"Ruled by the project owner:
  five bars of the symbol's timeframe, counted from the first deferral."*
  Empty fills, fills short of the executed quantity and transport failures are
  retained (Variant L); at the bound the record is dropped as
  `close_record_resolved`, outcome `settlement_timeout`, and an operator enters
  the trade by hand. The count is in memory only: after a restart there is no
  `Position`, so a restored close is released on its first candle. **THE
  STALLED-FEED LIMIT, which is why "five bars" is not a wall-clock bound:** the
  tracker's comment, *"The count is of the symbol's own candles, so if that
  symbol's feed stops, its count stops too, and its record is held until the
  feed resumes or the process restarts."* The number is PLACEHOLDER in
  `docs/M5_NUMBERS.md` §7.

  > **ANNOTATED AT M5l P82 (C32b-3), under the project owner's S6 standing
  > rule, with the text the owner substituted at P82 for P77 S6's row: the
  > bullet's *"after a restart there is no `Position`, so a restored close is
  > released on its first candle"* IS NO LONGER TRUE of a close beside a
  > position record.** *"After a restart the boot reads the close's sell beside
  > the position's record. A filled sell is booked ledger-only at boot, or held
  > (Q5(b)), and the close record is removed, so no restored close enters the
  > count. The count is still in memory only and resets at a restart. A close
  > with no position record beside it is still released on its first
  > candle."* **What survives:** N = 5, Variant L, the stalled-feed limit, and
  > the count's being in memory only.

  > **ANNOTATED AT M5l P93 (C47), with the text the project owner ruled at P94,
  > verbatim:** *"ANNOTATED AT M5l P93 (C47): the line quoted above now reads
  > `_SETTLEMENT_RETRY_BARS: Final = SETTLEMENT_RETRY_LIMIT`, the value 5 being
  > `bookability.SETTLEMENT_RETRY_LIMIT`, which the reconciliation driver also
  > reads. The executor reads the settlement once at Site A and once on each of
  > the five bars, the fifth read being the one that drops (M5l-216). What
  > survives: N = 5, Variant L and the stalled-feed limit."* Recorded in this
  > commit, C54, because C47 made the line false and the owner ruled the text
  > afterwards (`M5l-219`).

  > **ANNOTATED AT M5o P164 (C5), under the project owner's R-OG-1 and the P164
  > instruction to annotate every document that describes the drop: THE
  > HEADING'S *"THEN DROPPED UNBOOKED AT `CRITICAL`"* AND THE SENTENCE *"at the
  > bound the record is dropped as `close_record_resolved`, outcome
  > `settlement_timeout`, and an operator enters the trade by hand"* ARE NO
  > LONGER TRUE.** R-OG-1: *"Every branch that today ends in close_sold_unbooked
  > ends instead in a persisted record."* At the bound, with a position held,
  > the sale is RECORDED on it as a `PendingBooking` whose own fills are
  > unmeasured (`close_booking_pending`, a WARNING), the close record is
  > released, and the reconciliation driver reads the sale by its own order id
  > until it settles or a ceiling of 8 attempts raises one `CRITICAL` naming the
  > leg; the booking happens only when both legs are measured. With no position
  > the sale is recorded as an ORPHAN SALE (`close_record_resolved`, outcome
  > `filled_and_orphaned`) and held for the operator. **What survives:** N = 5,
  > Variant L, the retention itself and the stalled-feed limit; and a PARTIAL
  > fill, which is U10's shape and keeps its current handling (the position is
  > dropped though base remains) until H5 (R-OG-1 (c)).

- **AN EXIT THE LEDGER CANNOT BOOK IS HELD -- FETCHED ONCE, ONE `CRITICAL`, AND
  NEVER RETRIED -- by the project owner's ruling R2 at M5k.** The ruling,
  verbatim from the commit whose subject begins `feat(execution): hold an exit
  the ledger cannot book`: *"R2 (locked): a non-Incomplete FeeUnresolvableError
  -- a foreign-asset fee, or a non-SELL fill -- is terminal: one fetch, one
  CRITICAL, then HOLD; the mark lives on Position, in memory; the driver stays
  stateless (M5e); a restart releases the hold and converges on the unbooked
  drop."* The mark is `Position.settlement_hold` (PIN-1, *"Use
  `settlement_hold: bool = False` on `Position`"*). **The write order is
  PIN-5's**, *"`hold_settlement` must set `position.protection =
  ProtectionState.UNKNOWN`"*, and `hold_settlement` writes the protection
  first and the mark last, so an interrupted write leaves an untrusted,
  UNHELD position -- which is reconciled and retried -- never a held one whose
  protection still reads trusted. Its docstring states that the order is
  unprovable by mutation and pinned by no test; only that the write happens is
  pinned. A held
  position is no longer reconciled (ruling A), a `CLOSE` for it is refused
  (ruling B), and entries are refused portfolio-wide, first as
  `COMMITTED_RISK_UNKNOWN` and then as `POSITION_STALE`. **The restart
  semantics are amnesia, not resolution**: positions are not persisted, so a
  restart forgets the hold, and the trade is in the ledger only if an operator
  entered it.

  > **ANNOTATED AT M5l P82 (C32b-1), under the project owner's S6 standing
  > rule, with P77 S6's hold text as adjusted for Q5(b): the ruling's *"a
  > restart releases the hold and converges on the unbooked drop"* IS NO
  > LONGER TRUE of a hold the reconciler made.** A restart re-derives the hold
  > at boot from the venue's immutable fills and keeps a held record, with the
  > symbol blocked and no `Position`; it does not release it. **What
  > survives:** the rest of R2 -- one fetch, one `CRITICAL`, then HOLD; the
  > mark on `Position`, in memory; the stateless driver. A hold beside a
  > pending close record is still released by a restart until C32b-3. The
  > sentence after the quote, *"positions are not persisted, so a restart
  > forgets the hold"*, stays as written through C32b by the owner's R-A
  > ruling.

  > **ANNOTATED AT M5l P83 (C33), under the project owner's S6 standing rule,
  > with P77 S6's hold text as adjusted for Q5(b): THE SENTENCE THE R-A RULING
  > HELD THROUGH C32b, *"The restart semantics are amnesia, not resolution**:
  > positions are not persisted, so a restart forgets the hold, and the trade
  > is in the ledger only if an operator entered it"*, IS NO LONGER TRUE.**
  > *"From R1, positions are persisted. The hold is not recorded; it is
  > re-derived at boot from the venue's immutable fills, so a restart re-holds
  > rather than forgets"*, and keeps a held record with the symbol blocked and
  > no `Position` until an operator releases it with `scripts/release_position.py`
  > (C34). The trade is in the ledger only if the hold's fee could be settled
  > at boot or an operator entered it. **What survives:** the mark on
  > `Position` is in memory only, and a hold beside a close record is
  > re-derived the same way. The previous annotation's *"is still released by a
  > restart until C32b-3"* is past, as C32b-3 records.

  > **ANNOTATED AT M5l P93 (C47), with the text the project owner ruled at
  > P92-3, verbatim:** *"From M5l P93 the driver also holds an exit whose
  > settlement cannot be read after five failed passes (P-3b); a restart is that
  > hold's only retry, through the boot's re-settlement from the persisted
  > record. A fee-unresolvable hold is still fetched once and never retried."*
  > The heading's *"NEVER RETRIED"* stays true of the hold the ruling above
  > describes; the second hold is a different one. **What survives:** the
  > ruling quoted in this bullet, entire.

  **"R2" NAMES TWO DIFFERENT RULINGS IN THIS FILE (`P45-F14`), and this bullet
  is M5k's.** The M5h paragraph under Current state cites an earlier R2, from
  the close-resolution work (C5c): *"R2's grounds were that the cost basis is
  **unreconstructable** after a restart"*. That ruling is about whether a
  resolved close may be booked after a restart; this one is about a fee the
  ledger cannot subtract. Likewise "PIN-1" here means the naming ruling above;
  3b-2a's PIN-1, *"Route directly to `_sold_unbooked`"*, is a different ruling
  of the same label. Cite either by its content or its commit, never by the bare
  label.

- **A MISSING QUOTE TOTAL IS SUPPLIED FROM THE ORDER'S OWN FILLS, DECIDED AFTER
  EVERY FACT THAT MAKES A CALL UNNECESSARY, AND THE VENUE'S TOTAL WINS WHEN IT
  EXISTS.** Three rulings of the project owner at M5k, verbatim:
  - Decision 1: *"Reorder the evaluation sequence for unpriced fills to assess
    Actionable status (A), Quantity completeness (P), and Cost basis presence
    (C) before spending a venue call on Missing Quote Total (Q)."*
  - The 3b ruling: *"sum an order's fills' quote_quantity to supply a missing
    total, and re-classify."*
  - Decision 2: *"Deprecate and remove `_sold_unpriced`. Route any trade query
    failure or incomplete fill resolution at Site A directly through the
    standard deferral pathway to Site B under the in-memory N = 5 bar
    retention ceiling."*

  So `classify_bookability` reads `A > P > C > Q`: a diverged, partial or
  cost-basis-less exit spends no venue call, and only then does an unpriced
  whole fill spend the one `get_my_trades` that both settles its fee and
  supplies its total. The verdict carries `total_source`, `"venue"` or
  `"fills"`, and every booking line carries `quote_total_source`.
  `require_bookable` is the single guard between re-classification and
  `close_position` at all three sites. **When both figures exist, the venue's is
  booked** and one `WARNING`, `exit_quote_totals_disagree`, names both. That
  last clause is the architect's (H), reversible at one commit, and it is
  recorded here beside the rulings because it decides which figure the ledger
  holds.

  > **ANNOTATED AT M5o P163 (C10), under the project owner's R-OG and the P163
  > instruction to annotate in place every document that describes the unbooked
  > drop: *"a diverged, partial or cost-basis-less exit spends no venue call"* IS
  > NO LONGER TRUE OF THE COST-BASIS-LESS EXIT.** R-OG: *"An exit is never
  > blocked by missing bookkeeping, and a sale is never dropped from the books."*
  > The ladder's ORDER is unchanged (`A > P > C > Q`, so C is still decided before
  > Q's requery), but a complete sell against a position with no cost basis now
  > spends the ONE `get_my_trades` that settles the sale, at both `_sell_and_book`
  > and `_resolve_close`, and is RECORDED as a persisted `PendingBooking` on a
  > position that stays; `_sold_unbooked` and its `close_sold_unbooked` event are
  > deleted. **What survives:** a diverged or PARTIAL exit still spends none; the
  > five-bar bound and its `settlement_timeout` drop still apply to a settlement
  > that cannot be READ, and fact A (no position held) still releases, because
  > R-OG's mechanism needs both the sale's fills and a position to hold them
  > (`M5o-105`). The pre-sale entry read, the booking and its ceiling are in
  > `docs/M5O_CHARTER_DRAFT.md` section 13 and `docs/RUN_LEDGER.md`.

  > **ANNOTATED AT M5o P164 (C5), under R-OG-1: THE "What survives" CLAUSE ABOVE IS
  > NO LONGER TRUE OF TWO OF ITS THREE LIMBS.** *"the five-bar bound and its
  > `settlement_timeout` drop still apply to a settlement that cannot be READ"* is
  > false: the bound now records the sale as a pending booking whose own fills are
  > unmeasured, and no drop remains. *"fact A (no position held) still releases"* is
  > false: with no position the sale is recorded as an orphan sale and held. **What
  > survives:** *"a diverged or PARTIAL exit still spends none"*, which is the third
  > limb, and the pre-sale entry read, the booking and its ceiling. The P164
  > annotation under the five-bar bullet above carries the full account.

**Dependencies**
- **`python-binance`**, not the official Binance connector — built-in Testnet
  support, mature async/websocket managers, order helpers.
- **`pandas-ta` is NOT used and must not be reintroduced.** The 0.3.x line was
  pulled from PyPI; 0.4.x forces a heavyweight `numba`/LLVM dependency plus
  pinned NumPy/pandas — fragile for software that manages money. Indicators are
  small hand-written unit-tested functions in `indicators/`.
- `requirements.txt` is the single runtime dependency source; dev tools in
  `requirements-dev.txt`. **16 direct dependencies, every one pinned `==`**, in
  three labelled categories:

  | Category | Runtime | Dev |
  |---|---|---|
  | Pinned — imported by `src/` or `scripts/` | 8 | 7 |
  | Pinned — not imported, but executed on a gated path | 1 (`python-dotenv`) | 1 (`freezegun`) |
  | Floored, deliberately | 0 | 0 |

  The middle category is load-bearing and was got wrong once: **"nothing imports
  it" is not sufficient grounds for deletion.** `python-dotenv` is executed
  whenever `Secrets()` is built; `freezegun` is used as a `@freeze_time`
  decorator with no bare package import.

- **For a test-only dependency, "used" has three surfaces** — an import
  statement, a **decorator**, and a **fixture name in a test signature**. The
  third takes no import and no decorator, so grepping the package name misses it
  entirely. Check all three before deleting.

- Pins encode a **verified** version, not a working one: `pydantic`, `pandas` and
  `numpy` carry line comments saying so, because the `Money` guard *is* pydantic
  validation and the float64 leak path *is* `numpy.float64` being a `float`
  subclass. Raising one of those is never routine hygiene. Transitive
  dependencies still float — see the open items.

**Style**
- `timezone.utc` — do **not** switch to the `datetime.UTC` alias (`UP017` is
  suppressed project-wide for this reason).
- Enums are `str, Enum`, not `StrEnum` (`UP042` suppressed deliberately:
  `StrEnum` changes `str(member)` from `"OrderSide.BUY"` to `"BUY"`, which would
  alter logs and persisted strings).

  > **THE TRAP IS CONDITIONAL ON THE INTERPOLATION FORM, and the clause above
  > states it without the condition.** MEASURED on Python 3.12.10: `str(m)`,
  > `f"{m}"`, `format(m)` and `"%s" % m` all yield `L.STOP_LOSS`, but `m + ""`
  > yields `SL`. **Concatenation is safe and formatting is not.**
  >
  > **That asymmetry makes it worse than a uniform trap, which is why it is
  > worth an annotation rather than a footnote.** An author who reaches for
  > concatenation produces a correct string BY ACCIDENT and learns the hazard is
  > not real; the next author uses an f-string and ships a broken value. So "it
  > worked when I tried it" is not evidence here, and the rule cannot be
  > verified by spot-checking one call site.
  >
  > It also manifests as a **length** error rather than a character error --
  > `OrderListLeg.STOP_LOSS` is 22 characters -- so on a client order ID it
  > arrives as `-1100`'s misdiagnosis by a second route (M5c-C). The defence is
  > `.value` at every interpolation plus a guard that re-validates the result,
  > which is what `exchange/ids.py` does.
- No quoted annotations in new code (files carry `from __future__ import annotations`).
- New exception classes end in `Error`. `zip()` always takes `strict=`. Never
  use `l` as a variable name.
- **All files are LF**, pinned by `.gitattributes`. Write LF.
- **CONTENT GOES THROUGH A FILE-WRITING TOOL, NEVER THROUGH THE SHELL.** Prose,
  code, commit messages, probe scripts — anything whose exact bytes matter is
  written with the editor tooling, not embedded in a heredoc, a `-c` string or
  a backticked argument.

  **Three failures in one milestone, and none of them damaged anything** — a
  heredoc broke on quoting, a backtick corrupted content, and a multi-edit
  heredoc script aborted on an anchor mismatch. Each failed *before* writing,
  which is the reason this reads as a style rule rather than an incident
  report. What makes it worth a line here is the fourth fact: **the instruction
  against it had lived only in prompts.** Three occurrences of one failure,
  under a rule repeated every session and recorded nowhere in the tree, is the
  `phase_5_` shape — a rule that exists outside the repository cannot survive
  the session that heard it.

  The shell is still the right tool for *commands*. The boundary is whether the
  bytes are the point: `git commit -F <file>` is shell, and the file it names
  was written by the editor.

  > **THE COUNT IS SIX, AND THE REMEDY THIS SECTION PRESCRIBES HAS BEEN TRIED
  > AND HAS NOT WORKED.** The paragraph above diagnoses three failures as the
  > `phase_5_` shape — *"the instruction against it had lived only in prompts"* —
  > which implies that writing it into the tree would end them. It was written
  > into the tree. It failed twice more.
  >
  > **`M5g-046` is the fourth and the first where damage LANDED.** A Python
  > heredoc wrote CRLF into two LF-pinned fixture files — 1148 and 476 CR bytes
  > against a `.gitattributes` of `* text=auto eol=lf` — and **`git diff` hid
  > it**, showing only the eleven intended lines, because the index normalises.
  > The three earlier failures all aborted *before* writing, which is why this
  > read as a style rule; this one did not.
  >
  > **`M5g-106` is the fifth**, in a rotation task whose own prompt forbade
  > heredocs in capital letters. It aborted at the shell parser, so no damage —
  > but it happened under the written rule, with the rule quoted in the
  > instruction being followed.
  >
  > **The rule is not restated here, deliberately.** A further statement of it
  > would be the same remedy again. What is recorded instead is the evidence
  > about the remedy: six occurrences, three of them after the rule entered the
  > repository, and one that reached disk with the tree's own diff tool
  > concealing it.
  >
  > **`M5i-121` is the sixth.** A shell heredoc appending test functions to
  > `tests/unit/test_mutation_survey.py`, aborted at the bash parser on a nested
  > quote — no damage, like three of the six. It is recorded because of *when*:
  > the session's own instruction said **"Write tool, never a heredoc"**, and the
  > commit being written was the one that mechanises the survey's guards. The
  > rule was in the active instruction, in the tree, and in the subject matter,
  > and it still failed.
  >
  > **The aggregate above corrects in place; this ledger only ever appends.** The
  > digit describes the tree now, so leaving it at five would be a stale count
  > beside a live one. The per-occurrence records beneath it are observations and
  > nothing in them is altered — which is this file's count-versus-finding rule
  > applied to a paragraph that contains both.
- **Text that LEAVES a document to be committed or executed is ASCII. Text that
  stays in the document is house style, em dashes included.** This is a
  **propagation boundary, not a file rule**, which is why the right answer can
  differ between two paragraphs of the same file — and why "is CLAUDE.md ASCII?"
  is the wrong question to ask of it.

  **Commit messages: ASCII, mandatory.** They are an encoding surface — Windows,
  PowerShell, `git commit -F` — and this project has already had a sweep script
  crash mid-run on a console encoding error and leave `src/` **mutated on disk**,
  caught only by the next command's checksum. Every commit message in this
  repository is ASCII already; this records the reason rather than introducing
  the practice.

  **`.gitmessage`'s finding-line shape: ASCII**, for the same reason one step
  removed — it is a placeholder *copied out* into a commit message, so it
  inherits that surface. It is the shape that is covered, not the file.

  **This file's own prose: house style, and the existing em dashes are NOT TO BE
  SWEPT.** Said explicitly because the sweep has been forbidden twice in prompts
  and recorded nowhere in the tree, which is exactly the `phase_5_` shape: an
  instruction that exists only outside the repo and so cannot survive the session
  that heard it. A normalising pass would be several hundred changed lines that
  alter nothing and bury whatever else the commit carried.

  **Why this clause exists — finding YY.** The instruction was scoped three
  different ways across three consecutive authorisations, and the two conventions
  now sit in **adjacent sections of this file**: `505efcd` added prose in house
  style, `a7cf5e8` added pure ASCII. Nothing in the tree said which governed, so
  each author guessed. Both guesses were defensible, which is what made the drift
  invisible.
- `ruff format` is a gate (`make check`). It runs over `src tests scripts` — the
  same paths as `ruff check` — so a formatting failure surfaces in seconds,
  before pytest.
- `# fmt: off` / `# fmt: on` fences hand-laid data tables. It only works at
  **statement boundaries** — it does *not* protect a table inside a
  `@pytest.mark.parametrize` argument list. Define such tables at module level
  and reference them from `parametrize` (`_STOP_ROUNDING_CASES` is the worked
  example).
- **A fence buys layout, not line length.** `# fmt: off` suppresses the
  **formatter**; `E501` is a **lint** rule and is untouched by it. So a fenced
  wire fixture cannot fence itself a long row — a payload line copied verbatim
  from an API response will still fail `ruff check` at 100 characters, and the
  fence will not say so until the gate does. **Hand-lay each row across several
  lines inside the fence** (one dict per row, keys grouped as the wire groups
  them) and **never reach for `# noqa` to keep a wire row on one line**: the
  suppression rule is not relaxed for fixtures, and the reason to fence is that
  the *grouping* mirrors the contract, which survives wrapping perfectly well.

  > **CORRECTED at M5b's rotation: the enforcement half is FALSE.** `E501` is in
  > `pyproject.toml`'s `ignore` list (`"E501", # line length is the formatter's
  > job`), so a long row does **not** fail `ruff check`. Measured: a 146-character
  > line passes, exit 0. Inside a `# fmt: off` fence nothing objects to it at all —
  > the formatter is suppressed and the lint rule is off.
  >
  > **What SURVIVES is everything except that sentence**, and it survives on its
  > original reasoning rather than on enforcement: hand-lay each row anyway,
  > because the *grouping* is what mirrors the contract, and that is the whole
  > reason to fence. Do not reach for `# noqa` — now for the stronger reason that
  > it would suppress nothing. The `# fmt: off`-is-not-a-lint-suppression
  > distinction is still true and still worth knowing; only its worked consequence
  > was wrong.
  >
  > Note what this means for the gate: **line length is enforced by
  > `ruff format --check`, not by `ruff check`.** The formatter rewraps what it
  > can, and a fenced region is exactly where it cannot — so a fence is the one
  > place in this tree where an over-long line survives all four gate steps.
- **Fence only where layout is the sole carrier of a correspondence to an
  external contract.** Six fenced fixtures across five files:

  | File | Fixture | Contract it mirrors |
  |---|---|---|
  | `test_binance_client.py` | `KLINE_1`/`KLINE_2` | Binance REST positional kline array |
  | `test_exchange_mappers.py` | `KLINE_1`/`KLINE_2` | same |
  | `test_exchange_mappers.py` | `WS_KLINE_CLOSED`/`WS_KLINE_FORMING` | WS single-letter kline schema |
  | `test_websocket_client.py` | `_kline_event` | same |
  | `test_helpers.py` | paired rounding assertions | the two rounding directions, read side by side |
  | `test_risk_rules.py` | `_STOP_ROUNDING_CASES` | tick/percent case grid |

  Each keeps the raw wire shape deliberately: the mapper under test is what
  turns position into meaning, so a fixture that already knew the field names
  would test the helper with itself. Each carries a comment naming its columns
  in schema order.

  **Declined, and recorded as declined rather than missed:** `ORDER_LIMIT_NEW`,
  the `fields` tuple, `ERROR_SENTINEL`, and an aligned trailing comment on a
  `FakeSocket` argument. Their layout is convenient, not load-bearing. Spending
  the mechanism on those would blunt the signal that a fence means something.

**Config & safety**
- **Testnet is the default everywhere.** Live trading requires explicit
  confirmation. Every example defaults to Testnet.

  > **ANNOTATED: THIS DESCRIBES A CONFIRMATION THAT NO LONGER UNLOCKS
  > ANYTHING.** It was true only of `scripts/check_testnet.py`, whose
  > `--confirm-live` gated a read-only live check. With live refused at every
  > entry point there is nothing left to confirm; the flag is still accepted so
  > the documented command reaches the refusal rather than an argparse error.
  > The sentence is kept because it records the design the block suspended.

- **LIVE TRADING IS BLOCKED UNTIL ENTRY-FEE DEDUCTION AND BASE-QUANTITY NETTING
  ARE IMPLEMENTED IN THE SIZING AND PLACEMENT PIPELINE.** Ruled by the project
  owner at M5k. The bullet above says how live is entered; this one says it may
  not be entered yet, whatever confirmation is given.

  **MEASURED, from a capture.** In the `myTrades` capture whose SHA-256 is
  `111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970`, every BUY
  fill carries its commission in the BASE asset (128 of 128, `BTC`) and every
  SELL fill in the quote asset (178 of 178, `USDT`). Every commission in it is
  `0.00000000`, so it establishes the denomination and no amount.

  **MEASURED, from the tree: each site below is sized from the ORDERED
  quantity, and none nets a fee out of it.** The position is recorded with
  `quantity=intent.quantity,` by the dispatch caller of `_open_position`, or
  `quantity=record.quantity,` by the recovery caller, whose
  `record = PendingPlacement(` took `quantity=intent.quantity,`. Both
  protective legs are sent `"pendingQuantity":` from
  `format_decimal(request.quantity)`, the same figure as `"workingQuantity":`.
  The exit is sized `quantity=position.quantity,` twice over, in
  `intent = ExitIntent(` and in the `type=OrderType.MARKET,` sell; the
  classifier compares resting legs against the same
  `quantity=position.quantity,`; and the completeness test reads
  `if filled_quantity != position.quantity:`. The only fee subtraction in
  `src/` is in `Portfolio.close_position`, whose `fee: Decimal = Decimal(0),`
  is taken from quote-denominated P&L and proceeds; no site in `src/`
  subtracts a fee from a quantity.

  > **ANNOTATED AT M5k: THE QUOTED `fee: Decimal = Decimal(0),` IS FALSE
  > (`P45-F3`).** `close_position` now declares `fee: Fee`, required, with no
  > default -- MEASURED in `core/portfolio.py` -- and a fee in any asset but
  > the quote asset is refused before it writes. **What survives, and it is
  > the paragraph's point:** every quantity cited above is still sized from
  > the ordered quantity, the only fee subtraction in `src/` is still from
  > quote-denominated P&L and proceeds, and no site subtracts a fee from a
  > quantity. `settle_exit` sums the exit order's fees; nothing nets an entry
  > fee out of base.

  > **ANNOTATED AT M5o P172, BY THE OWNER'S R-OI-2 (3): THE TWO CODE
  > QUOTATIONS IN THE PARAGRAPH ABOVE ARE SUPERSEDED BY H4's HELD QUANTITY
  > (`abd2e3a`).** *"The exit is sized `quantity=position.quantity,` twice over"*
  > and *"the completeness test reads `if filled_quantity != position.quantity:`"*
  > are no longer what the tree says: the exit intent, the close record and the
  > `MARKET` sell are sized from `Position.sellable_quantity` (held less sold),
  > and completeness reads `if filled_quantity != held:` with `held` the same
  > property. **The classifier's `quantity=position.quantity,` quotation is NOT
  > covered by the ruling** and is left standing; the pass now compares a
  > resting leg with `Position.protective_quantity` when it has one
  > (`2a65692`). **What survives, and the ruling says
  > so: the block's lifting conditions are unchanged.** Live trading stays
  > blocked until entry-fee deduction and base-quantity netting are implemented,
  > and R-OI-2 (1) adds a requirement before any stop-only strategy runs live:
  > re-protecting a lone stop.

  **REASONED, not measured.** If the venue deducts a BUY's commission from the
  base asset received, the account holds the ordered quantity minus that
  commission while every protective leg and every exit is sized from the
  ordered quantity, so each of them asks to sell more base than is held.

  **UNMEASURED, and not to be inferred:** what the venue does with a sell or a
  protective leg larger than the base held; whether paying commission in BNB
  avoids the base deduction, which nothing here measured and on which this
  rule does not rest; and any behaviour on a live, fee-charging account. The
  capture above cannot answer the first, because every commission in it is
  zero.

  **NOTHING IN `src/` ENFORCES THIS.** MEASURED: no site refuses
  `TradingMode.LIVE`. `_require_live_connection_mode` admits it, and the one
  branch that names it on the run path, `if settings.mode is TradingMode.LIVE:`
  in `_cmd_run`, logs *"LIVE mode uses REAL funds. Ensure you understand the
  risks."* and continues. `--confirm-live` exists only in
  `scripts/check_testnet.py`. The block is a ruling, held by whoever reads it.

  > **ANNOTATED BY THE COMMIT THAT ADDS THE GUARD: THE PARAGRAPH ABOVE IS NO
  > LONGER TRUE, and it stays standing because it was true when written.**
  > `Settings.binance_credentials` now refuses before it reads any key slot:
  > `TradingMode.LIVE` with `LiveTradingBlockedError`, through
  > `refuse_live_trading`; PAPER and BACKTEST with `ConfigError`, *"PAPER and
  > BACKTEST modes do not use exchange credentials"*; and TESTNET is served
  > from the testnet slots only, with no fallback, refusing an empty one with
  > *"Missing Binance Testnet credentials"*. So the live slots are read nowhere
  > in `src/` or `scripts/` -- `binance_api_key` and `binance_api_secret`
  > survive only as `Secrets` declarations.
  >
  > **The entry points refuse first**, and each turns the refusal into
  > `SystemExit(LIVE_TRADING_BLOCKED_MESSAGE)`, exit 1: `main` in `main.py` for
  > `config.yaml` and `BOT_MODE`, ahead of `setup_logging`; `_cmd_run` for
  > `run --mode live`, where it replaces the warning that was this branch's
  > whole response; and `main` in `scripts/check_testnet.py` for `--mode live`,
  > which `--confirm-live` no longer unlocks. `tests/unit/test_live_guard.py`
  > pins each route separately. Added by the commit whose subject begins
  > `feat(config): refuse live trading at every entry point` -- a commit cannot
  > carry its own SHA.
  >
  > **It ENFORCES the block; it does not lift or discharge it.** Entry-fee
  > deduction and base-quantity netting are still unimplemented, and the
  > arming condition below still stands for the next edit to the mode
  > resolution.

  > **ANNOTATED BY THE FEE COMMIT: FROM HERE THE LEDGER IS NET OF EXIT FEES
  > AND GROSS OF ENTRY FEES**, by the project owner's ruling R-a -- exit fees
  > only, because entry-fee netting is this block's own subject. So the ledger
  > does NOT match an exchange statement: every entry commission is missing
  > from it, and realised P&L is overstated by exactly that. It is a
  > partial-net ledger by fee SIDE -- a different partiality from the
  > two-of-three split this file rejects, which was partial by booking SITE
  > -- and it is recorded here so it is not rediscovered as a defect.

  *Arming condition:* **whoever next edits the mode resolution in
  `Settings.__init__` or `_cmd_run`, or authorises a run in
  `TradingMode.LIVE`.** The first two are where a mode is decided —
  `self.mode: TradingMode = secrets.bot_mode or config.mode` and
  `settings.mode = mode_override` — and the third is the member that means
  real money.

- **THE BOT IS NEVER LAUNCHED FROM A DEVELOPMENT WORKING TREE.** Ruled by the
  project owner at M5k's rotation, verbatim: *"The bot must never be launched
  from an active development working tree. Supervised Testnet sessions must
  execute strictly from a dedicated, read-only deployment checkout or isolated
  worktree pinned to a pushed, immutable commit SHA."*

  **MEASURED, the reason (`M5k-123`).** In the capture
  `trading_bot.m5k-close-20260925T182818Z.log`, SHA-256
  `3f7f551cf5c20d62e38cbe789a297f1db0d1871a99388d88e3f3f0f6db797528`, eight
  booking lines carry `fee_asset=`, a key no commit before `651d334` writes. The
  first is at `2026-09-24T10:38:02Z`, `pid=24572`, seven hours before
  `651d334`'s committer date, while the reflog held HEAD at `e511e6d` with no
  commit between. So that run booked with code that no commit then contained,
  and nothing in the tree records which code it was.

  **REASONED, the trap a clean checkout does not avoid.** A development venv
  with an EDITABLE install imports the development `src/` wherever it is run
  from. MEASURED at M5k's rotation: this machine's `.venv` lists
  `binance-trading-bot 0.1.0` as editable at this repository's path, and run
  from an unrelated directory it resolves `trading_bot.__file__` to this
  repository's `src/trading_bot/__init__.py`. So a pinned checkout started with
  that interpreter would run the development tree's code while looking like the
  pinned commit. A deployment checkout therefore needs **its OWN venv with a
  NON-editable install**, and `trading_bot.__file__` must be shown to resolve
  inside that checkout before a session counts. That the non-editable install
  closes the gap is REASONED; no deployment checkout has been built.

  **NOT YET IMPLEMENTED -- M5l: the banner.** The owner's ruling continues:
  *"Ensure the startup banner explicitly logs `git rev-parse HEAD` and `git
  status --porcelain` dirty state ... on every boot."* Nothing does today
  (`M5k-132`). `main.py`'s banner is ASCII art and a mode line, no revision of
  `main.py` ever logged a commit, and `describe_vcs_state` is the mutation
  harness's function, not the bot's. Until the banner lands, no log line can
  say which code a run loaded, and this rule is held by whoever launches the
  bot.

  > **ANNOTATED BY M5l P-1: THE BANNER HAS LANDED, AND TWO SENTENCES ABOVE
  > ARE NO LONGER TRUE** -- *"Nothing does today"* and *"Until the banner
  > lands, no log line can say which code a run loaded"*. They stay standing
  > because they were true when written. The commits, in order: `fdf8d7b`
  > (C1, the config's resolved path and the digest of the bytes parsed),
  > `ac1162d` (C2a-1, the bounded git runner and the launch checkout),
  > `d74f78b` (C2a-2, the install, RECORD and the verdict), `f8898de` (C2b,
  > the boot line and the refusal in `main`) and `63d4615` (C2c, an
  > unrecorded module refuses).
  >
  > **What it does.** `main` logs one `event=boot_provenance` line
  > immediately after the banner on EVERY subcommand, and refuses `run`
  > before dispatch unless ALL hold: `install_kind=vcs`, `code_intact=true`,
  > `checkout_dirty=false`, `commits_agree=true` and `config_tracked=true`,
  > with the config's digest known. Any unknown refuses, and nothing
  > disables it -- no flag, environment variable or config key. `strategies`
  > and `backtest` log the line and are not refused: they touch no venue,
  > store or lock.
  >
  > **How it meets the owner's wording.** `git rev-parse HEAD` and `git
  > status --porcelain` run at every boot against the LAUNCH directory,
  > which is where the config, `.env`, the store and the lock are read
  > (`M5l-007`). The RUNNING code's commit is not asked of git: it is the
  > PEP 610 `vcs_info.commit_id` pip recorded when it built the install from
  > its own fresh clone (`M5l-004`), and the boot line says whether the two
  > agree.
  >
  > **THE DEPLOYMENT INSTALL -- the only shape the refusal accepts.**
  >
  > 1. Clone this repository from GitHub and check out the pushed commit to
  >    run, detached: `git clone <github url> <deployment clone>`, then
  >    `git -C <deployment clone> checkout --detach <sha>`. A commit never
  >    pushed cannot be cloned from GitHub, which is what makes the clone
  >    the doctrine's "pushed" half.
  > 2. Give it its OWN venv, inside the clone as `.venv`, which
  >    `.gitignore` ignores, so the checkout stays clean.
  > 3. Install by commit, NOT editable, from the deployment clone:
  >    `pip install "binance-trading-bot @ git+file:///<deployment clone>@<sha>"`.
  >    pip builds from its own fresh clone at `<sha>`, so the install records
  >    that commit and cannot carry uncommitted edits.
  > 4. Copy `.env` to the clone's root by hand (`M5l-042`). `Secrets` reads
  >    `env_file=".env"` relative to the launch directory, and `.env` is
  >    gitignored, so no clone carries it and none can commit it.
  > 5. Copy `data/state.json` from the development tree into the clone's
  >    `data/`, show the two SHA-256-equal, record that digest, and rename the
  >    development copy to `state.json.retired-<UTC>` so no second store for
  >    the account survives beside it (`M5l-035`, `M5l-037`).
  > 6. Only one deployment clone runs at a time on one account, and which one
  >    is recorded in `docs/RUN_LEDGER.md` (`M5l-021`, carried open): the
  >    instance lock is resolved against the launch directory, so two clones
  >    do not exclude each other.
  > 7. Before any evidence is read, record the run's start in
  >    `docs/RUN_LEDGER.md` -- `code_commit`, `config_sha256` and the UTC
  >    instant, all three taken from the `boot_provenance` line.
  > 8. Log captures and census tools read `<clone>\logs\trading_bot.log`, not
  >    the development tree's log.
  > 9. Leave `config.yaml` as committed at `<sha>` and launch from the clone
  >    with that venv's interpreter. A modified or untracked config refuses,
  >    and so does a config outside the checkout.
  >
  > **FOUR FACTS THE REFUSAL RESTS ON.**
  > - **A fresh clone cannot hit `M5l-024`'s shape.** With the repository's
  >   `src` on `sys.path`, metadata resolves `src/binance_trading_bot.egg-info`
  >   first, which has no `direct_url.json` -- but that directory is ignored
  >   by `.gitignore`'s `*.egg-info/` and is never cloned, and a VCS install
  >   builds in pip's own temporary clone. Any other copy of `trading_bot`
  >   imported ahead of the install is caught by the shadow guard,
  >   `os.path.samefile` between the distribution's `trading_bot/__init__.py`
  >   and the imported one (`M5l-016`).
  > - **`.pyc` IS NOT VERIFIED, by owner ruling** (`M5l-025`). RECORD lists
  >   compiled files without hashes, so a modified `__pycache__` file would
  >   load undetected. The threat model is accidental execution of the wrong
  >   code, not tampering.
  > - **A module RECORD does not list refuses** (`M5l-028`). Every `.py`
  >   under the installed `trading_bot/` must have a RECORD row, or
  >   `code_intact` is false with reason `unrecorded_file`; `__pycache__` and
  >   `.pyc` are out of scope, as above. RECORD is parsed directly, because
  >   `Distribution.files` silently drops a deleted file (`M5l-026`).
  > - **On Windows only a `.exe` git is called**: found by `shutil.which`,
  >   absolute as returned, and outside both the launch directory and the
  >   checkout. Windows searches the working directory first unless
  >   `NoDefaultCurrentDirectoryInExePath` is set, and returns a RELATIVE
  >   path when it does (`M5l-018`, `M5l-022`); a `.cmd` or `.bat` runs
  >   through `cmd.exe`, which re-parses the arguments.
  >
  > **What survives:** the doctrine entire, and the paragraph before this
  > one's *"no deployment checkout has been built"*, which is still true.

  > **ANNOTATED AT M5l (P61): *"no deployment checkout has been built"* IS NO
  > LONGER TRUE, here or in the paragraph before, and nor is this block's
  > *"which is still true"*.** At P59 a deployment clone was built in scratch
  > from GitHub at `1f4a718`, with its own venv and a VCS install, and booted
  > `strategies`: `verdict=accepted`, `install_kind=vcs`, `code_intact=true`
  > over 68 files, `commits_agree=true`, `config_tracked=true`, and the clone
  > clean after the boot and with a run's files present (`M5l-041`). So the
  > paragraph before's *"That the non-editable install closes the gap is
  > REASONED"* is now MEASURED for that clone. **What survives:** no
  > supervised run has yet been made from a deployment clone, and steps 4 to 8
  > above were added at P61 from P59's measurements.

  > **ANNOTATED AT M5l (P63): *"no supervised run has yet been made from a
  > deployment clone"* IS FALSE, AND WAS FALSE WHEN WRITTEN.** The block above
  > was committed at `2026-09-27T13:02:37Z`. By then two `run`s had already
  > been made from a deployment clone at `9f364dd`, before C4: pid 20112,
  > `03:48:10Z` to `03:48:26Z`, and pid 12808, `03:50:32Z` to `04:16:20Z`,
  > which placed no order. Nobody recorded them, and they were read only at P62
  > (`M5l-050`). That clone is retired, and `docs/RUN_LEDGER.md` section 22
  > records it. Then M5l's evidence run started from a fresh clone at `06089d5`:
  > pid 21520 at `2026-09-27T13:30:56Z`, whose start `docs/RUN_LEDGER.md`
  > section 21 records. **What survives:** steps 4 to 8 above, added at P61
  > from P59's measurements. The evidence run is the first to follow all of
  > them.

  > **ANNOTATED AT M5l P83 (C33): THREE ADDITIONS TO THE DEPLOYMENT
  > PROCEDURE, and step 5 above is corrected by the first.**
  >
  > 1. **Step 5's source is the ACTIVE deployment clone's store, not the
  >    retired development copy.** *"Copy `data/state.json` from the
  >    development tree into the clone's `data/`"* is replaced by: copy it from
  >    the clone the bot last ran from, `F:\trading bot\deploy\06089d5e01cb\data\state.json`
  >    while that is the active one, show the two SHA-256-equal and record the
  >    digest. The development copy is retired, per the project owner. What
  >    survives of step 5: the digest, and retiring the source so no second
  >    store for the account remains beside it.
  > 2. **A schema step, before the new clone's first boot (`M5l-107`).** The new
  >    clone's `SCHEMA_VERSION` in `persistence/store.py` must be greater than
  >    or equal to the copied file's `"schema"`. Compare them: the file's from
  >    `python -c "import json; print(json.load(open('data/state.json'))['schema'])"`,
  >    the build's from `python -c "from trading_bot.persistence.store import
  >    SCHEMA_VERSION; print(SCHEMA_VERSION)"`, both with the clone's own
  >    interpreter. A build older than the `positions` key reads a file that
  >    carries it WITHOUT error and erases every record at its first whole-file
  >    save, which is the loss the schema bump exists to prevent.
  > 3. **The release tool's operator rule (`M5l-125`).** When a boot refuses
  >    over a record, or the bot holds a position, resolve it at the venue
  >    first. Then stop the bot and run `python scripts/release_position.py
  >    --symbol SYMBOL --preview` from that clone's root, read the records and
  >    the preview, and type the symbol to release. **If you acted on a symbol
  >    by hand, release its record BEFORE restarting**: a boot that finds a
  >    record for a position you have already closed refuses, or sells base you
  >    no longer mean to sell. Never edit `data/state.json` by hand -- a file
  >    that no longer parses refuses every boot -- and never release while the
  >    bot runs, which the tool refuses. The tool's lock covers the clone it is
  >    run from and no other (`M5l-155`).

  > **ANNOTATED AT M5l P87 (C38): RETIRING A CLONE DISABLES ITS VENV, AND ONE
  > RUNNABLE CLONE PER ACCOUNT IS VERIFIED, NOT ASSUMED.** Step 6's *"Only one
  > deployment clone runs at a time on one account"* was held by whoever read
  > it. From P86 it is checked. **Retiring a clone** means renaming its
  > directory to `<clone>.retired-<UTC compact>` and renaming its `.venv` to
  > `.venv.disabled`, so that no retired clone holds `.venv\Scripts\python.exe`.
  > **The check (P86's H8):** after the new build exists, list the directories
  > under `F:\trading bot\deploy` and confirm that none except the new build
  > holds `.venv\Scripts\python.exe`; `Test-Path` on that path per directory is
  > the instrument. And **before a clone is retired, no shell may be inside
  > it**: at P86 a Windows Terminal window opened with `-d` on the old clone
  > held its directory open and the rename failed (`M5l-173`); only the `.venv`
  > rename, inside it, succeeded. **The "no bot is running" check** is
  > `Get-CimInstance Win32_Process` filtered on `Name -match 'python'`, and it
  > was tested at P87 against a venv interpreter under a path containing a
  > space: it finds both the venv's `python.exe` and its child `python3.12.exe`
  > (`M5l-171`). Run it immediately before reading a clone's files, not once at
  > the start of a session. **What survives:** steps 1 to 9 and the C33
  > additions above, unchanged.

---

## Quality gates — hard zero

```bash
python scripts/check.py     # THE GATE — all four steps, in this order
python scripts/check.py lint   # ruff check + ruff format --check
python scripts/check.py type   # mypy
python scripts/check.py test   # pytest
```

`scripts/check.py` **is** the gate; `make check` is a one-line delegation to it,
as are `make lint` / `type` / `test`. The definition lives in Python because
`make` is not installed on every development machine — a Makefile-native gate is
one that cannot be run where the work happens, and for five phases it never was.

**Never pipe `check.py`.** A shell pipeline's exit status is the *last* stage's
unless `set -o pipefail` is in force, so `python scripts/check.py | tail` reports
`tail`'s success no matter what the gate did. This has masked a non-zero exit
**twice** in this project: once hiding a `SIM108` finding in `check.py` itself,
once hiding a failing test. Both times the truncated output also discarded the
diagnostic that named the cause. Run it bare, let it print its own summary, and
read its own exit code.

**The gate enforces that itself, and there is a documented override this section
used to omit.** `scripts/check.py` refuses a piped stdout -- only a FIFO, since a
regular file (`> gate.log`) preserves both the exit status and every line -- and
the refusal is bypassed by the environment variable `CHECK_ALLOW_PIPE`, defined
at `scripts/check.py:170` and applied at `:220` as
`pipe_refusal(st_mode, allow_pipe=bool(os.environ.get(_ALLOW_PIPE_ENV)))`.

**The trigger is PRESENCE, not value, and the spelling invites the opposite
reading.** `CHECK_ALLOW_PIPE=0` **permits** the pipe, because `bool()` of a
non-empty string is true -- the file says so at `:168`, on the grounds that a
parser for falsey spellings would be a second thing to keep true for no gain.
Anyone who exports it as `0` believing they have disabled it has in fact enabled
it, and nothing reports that.

It is not an oversight. `:107` gives the reason: a legitimate non-interactive
consumer that reads the process's own status -- CI, a pre-commit hook, an editor
task -- needs a way through, because **no portable test distinguishes a pipe to
`tail` from a pipe to a log collector**. It is an environment variable rather
than a flag deliberately, since `--allow-pipe | tail` would be one keystroke from
the habit the guard exists to break, and there is no automatic `CI=true`
exemption because a developer with `CI` exported for another tool would be
silently unguarded.

**Everything above is unchanged by this: the hatch is for a consumer that reads
the exit status, never for reading the gate's output.** Do not set it while
running the gate for a commit -- a count quoted from a run that needed it is a
count whose exit status nobody checked.

The four steps, and what each reports when green:

```
ruff check src tests scripts           All checks passed!
ruff format --check src tests scripts  272 files already formatted
mypy                                   Success: no issues found in 135 source files
pytest                                 5516 passed, 4 skipped
                                       (5519 passed, 1 skipped with Testnet credentials)
```

**The gate's output is not a function of the tree alone — this is a property,
not a footnote.** It varies by **credentials** and by **network state**.

*Credentials.* The three integration tests are `skipif(not HAS_CREDENTIALS)`, so
the *same commit* reports:

- `5519 passed, 1 skipped` on a machine with Binance Testnet credentials in `.env`
- `5516 passed, 4 skipped` on a machine without them

**Both are honestly green.** A fresh clone, a new contributor, or the first CI
runner will see 5516 and must not read it as a regression against a documented
5519. Quote the count with its condition, never bare.

Only the `5519` is measured here; `5516 passed, 4 skipped` is that run minus the
three `skipif`-gated integration tests, which move from the passed column to the
skipped one. Say which is which rather than presenting both as observed. The
three were re-counted at M5i's rotation — one per integration module, still
three — because the subtraction is only as good as that number.

> **ANNOTATED AT M5m C3: AT THE COMMIT THAT MOVED THESE FIGURES THE ROLES WERE
> REVERSED, AND *"Only the `2244` is measured here"* WAS NOT TRUE OF IT.** Testnet
> answered `502 Bad Gateway` throughout (the venue-outage clause under *Standing
> authorities for commits*), so a credentialed run could not go green: it read
> three failures with 2241 tests passed and one skipped, the three failures being
> the three credential-gated tests. What was MEASURED is the uncredentialed run, in
> a disposable worktree with no `.env`: 2241 tests passed and four skipped. The `2244` is
> DERIVED, the 2241 plus the three tests that fail only for the outage. **What
> survives:** the sentence entire, which is true again at the next credentialed run
> with the venue up; that run confirms or corrects the `2244`, and a count that
> disagrees is a finding.

> **ANNOTATED AT M5m P101 (C0): THE `2244` IS NOW MEASURED, AND THE ANNOTATION ABOVE
> IS CLOSED.** With Testnet answering `200` (at `2026-10-07T17:38:54Z`, and again at
> `17:42:21Z` after the run), the credentialed gate on the tree at `228a3a4` read
> 2244 tests passed and one skipped in 178.44 s, with 144 files formatted and mypy over 85
> source files (`M5m-041`). So the derived figure was right, and *"Only the `2244` is
> measured here"* is true again. **What survives:** the annotation above as the record
> of what C3 could and could not observe.

**The lone skip in the credentialed run is NOT an integration test**, and that is
worth stating because the arithmetic reads oddly otherwise:
`tests/unit/test_logger.py` skips one case on Windows because `time.tzset` is
POSIX-only. So the skipped column never reaches zero on this machine, and a
reader reconciling 1 against 4 is seeing 3 integration skips added to it.

*Network.* The integration tests make live calls to Binance Testnet and two of
them wait on a real 1-minute bar, so they can fail for reasons that have nothing
to do with the tree. **One such flake was found and fixed:**
`test_testnet_provider_seeds_history_and_extends_it_live` asserted the first live
candle is always a *new* bar, but when the REST seed's last bar is the same bar
the stream then closes, `_append` replaces it in place instead — so the frame
grows by 0, not 1. The production behaviour was correct and the assertion was
wrong; it now asserts the invariant common to both paths. See
`docs/PHASE_HISTORY.md`.

It went unidentified for several sessions because the run that first hit it was
piped through `tail`, which discarded pytest's summary, and was re-run before the
output was read. The unit suite is deterministic at 1165, so **treat a lone
failure in a full run as suspect-integration, and read the output before
re-running.** `addopts` carries `-ra`, so the summary is always printed — it only
has to be allowed to reach the terminal.

**Count coupling — a known drift trigger with nothing enforcing it.** Each
documented number appears in **both** `CLAUDE.md` and `README.md`, updated by
hand. Which ones move depends on **what kind of file changed**, not on how big
the commit is:

| Change | `ruff format` | `mypy` | `pytest` |
|---|---|---|---|
| `tests/` file **added** | moves | **no** — `tests/` is outside mypy by policy | moves if it adds test functions |
| `src/` or `scripts/` file **added** | moves | moves | no |
| `src/` file **modified** | no | no | no |

In practice a `src/` file never arrives alone here — it arrives with its tests —
so a typical `src/` commit moves all three. Two counter-examples worth knowing,
both **historical illustrations whose figures are deliberately not updated**:
**D3**, one `src/` file *modified*, so `ruff format` held at 82 and `mypy` at 58
while `pytest` moved 554 → 569; and **M4a**, which filled the pre-existing
`engine/modes.py` stub — already counted by both gates — so `mypy` held at 58
and `ruff format` moved only for the one new test file.

**Grep for the NUMBER, not for the lines you remember.** `ruff format` and
`mypy` each appear in **three** places, not two: the fenced gate output above,
the gate-scope table below, and `README.md`. A pre-commit pass that checks the
two obvious ones leaves the scope table stale — the exact drift this section
exists to prevent. Searching for the digits also surfaces the historical
examples in the paragraph above; those are prose about a past commit and must be
left alone, which is easy to tell apart and impossible to notice if the grep
never ran.

**This rule has an inverse, and the two must be applied together.** Grepping the
digits guards against *missing* a site; the inverse guards against *hitting one
that is not a count*. A rule and its inverse kept in separate documents is how
one of them gets applied alone — which is exactly what nearly happened at M5b's
rotation.

> **THIS READ "Both live in `docs/NEXT_MILESTONE.md`'s process section" UNTIL
> M5i, AND THEY DID NOT LIVE THERE.** MEASURED at M5i's rotation: that file
> contains no such pair and no `grep`, `inverse` or `NUMBER` clause at all. The
> M5h rotation rewrote it — step 3 rewrites it every time — and the pair went
> with it, leaving this sentence pointing at nothing.
>
> **The third instance of the `phase_5_` shape one step inside the repository**,
> after the arming-condition rule and the ID scheme, both recorded in this file
> as exactly the same failure. The remedy is the one those two got: the rule
> lives HERE, in the file no rotation rewrites, and the paragraph above plus the
> "left alone" clause before it ARE the pair. Nothing is carried into the next
> `NEXT_MILESTONE.md`, because that is what lost it.
>
> **It was found by rule 3 of the three rescued at M5g** — *a rotation must READ
> every structural list in this file against the tree* — and it is that rule's
> first catch of a claim about ANOTHER file. A stale enumeration stops early and
> no phrase finds it; this one asserted a location, which is worse, because a
> reader who goes looking concludes the rule was never written.
>
> Both halves were exercised at M5i's rotation, which is how the gap surfaced:
> the digit grep found 18 lines, and the inverse spared a coincidental `118`
> that is a line-number citation, plus the D3, M4a and M5b historical figures.

**What each gate covers** — one boundary, stated once, and it is now deliberate
everywhere:

| Gate | Scope | Files |
|---|---|---|
| `ruff check` / `ruff format --check` | `src tests scripts` | 272 |
| `mypy` | `files = ["src/trading_bot", "scripts"]` | 135 |
| `pytest` | `tests/` (`testpaths`) | — |

`tests/` sits outside mypy **by policy** (see below). `scripts/` was outside all
three until it was brought in — an accident of the path list rather than a
decision, and the one that mattered most, since `check_testnet.py` connects to
Binance with real credentials. Note mypy uses `files`, not `packages`: the two
keys are mutually exclusive and mypy errors if both are set.

**THE FOUR STEPS ARE NOT A LADDER OF INCREASING STRICTNESS. They are four
instruments with different blind spots, which is why all four run to completion
before any is read (M5c-AN).** The run-all default reads like a convenience; it
is not. Measured at M5c: `core/exceptions.py` was left **unimportable** — a class
listed its own base before that base was defined, and class bases are evaluated
at runtime — and **mypy reported `Success`**, because it resolves symbols
order-insensitively and is structurally incapable of seeing it. `ruff` caught it
as `F821`; pytest failed collection in **sixteen** files.

So **a green step does not subsume a weaker-looking one**, and "mypy passed" is
not evidence the code runs. This is the complement of the interpreter guard's
lesson: there, a green gate had measured the wrong environment; here, a green
step measured the right tree and could not see the defect in it.

**Every verification in this project is a PROXY, and the failure mode is the
proxy holding while the thing it stands for does not.** Four instances this
milestone, each caught only by something downstream: an md5 held while the
mutation had drifted to a different anchor; a `grep` count held while the code it
implied was absent — four docstring hits, zero executable clauses; a documented
count held while the *instrument* differed, `grep -c` counting lines against a
count of occurrences; and mypy held while the module could not be imported.

The actionable half, and it is what keeps this from being an aphorism: **name
what the proxy stands for, and where a direct observation is available at
comparable cost, take it.** All four had one going spare — print the mutated
content rather than its hash; enumerate `except` clauses rather than grep lines;
state the instrument beside the number; import the module rather than type-check
it. Each cost one command.

**mypy and ruff must report ZERO.** This is a hard gate, not a baseline to diff
against. Any new finding is a regression.

Do **not** reach zero by adding `noqa` or `type: ignore`. Fix the code. If a
suppression is genuinely warranted, make it *self-removing* and justify it in a
comment. The worked example is now closed: `RiskManager.approve` carried
`# type: ignore[no-untyped-def]` on its unannotated `portfolio` until M3 typed
it, at which point `warn_unused_ignores` forced the deletion. **`type: ignore`
now appears nowhere in `src/`** — keep it that way.

Note `mypy` covers `files = ["src/trading_bot", "scripts"]`, so `tests/` is *not*
type-checked. A `# type: ignore` in a test is inert as far as the gate is
concerned; use one only to document a deliberate violation under test (passing a
`float` where `Money` is expected), never to silence a weakly-typed helper.

The 3 integration tests are read-only against Binance **Testnet**, never place an
order, and are gated by `tests/integration/credentials.py` (which reads through
`Secrets()`, so `.env` works — not just environment variables).

### Three harness traps, and each one hides its own evidence

They belong together because they share a failure mode: the tool reports
*something*, so nothing looks broken, and the missing part is what you needed.

1. **`addopts` already carries `-q`, so `pytest -q` is `-qq` — and `-qq`
   suppresses the summary line entirely.** Not shortens: removes. You get the
   progress dots and no `N passed`. **Witnessed, repeatedly, during M5b:** several
   `pytest ... -q | grep -E "passed|failed"` calls in that session returned
   nothing at all and read as a hung or empty run, when the suite had passed. Run
   the suite bare and let `addopts` supply the one `-q` it already has.
2. **Run `ruff` and `mypy` from the project root**, or their configuration is not
   the project's. Measured: `risk/manager.py` is clean from the root and reports
   **15 `E501` errors** under default configuration, because this project sets
   `line-length = 100` and ignores `E501`. The *mechanism* by which a wrong
   working directory loses the config is not measured here and is not asserted —
   what is measured is that the two configurations disagree loudly on a file that
   is clean under ours.
3. **`tests/unit/test_modes.py` imports its fixtures from
   `tests/unit/test_risk_manager.py`.** An import-time break in the latter fails
   both files, so a traceback naming `test_modes.py` may have nothing to do with
   it. Nothing else in `tests/` couples two modules this way.
4. **`pyproject.toml` sets `pythonpath = ["src"]`, and pytest prepends it AHEAD
   of `PYTHONPATH` — so a staged copy of `src/` cannot shadow the real one**
   (`M5i-119`). An M5i acceptance run copied `src/` to a temp directory, pointed
   `PYTHONPATH` at it, mutated the copy and measured **zero** failures: the real
   `trading_bot` had been imported throughout. This is the section's shape
   exactly — the tool reported something, nothing looked broken, and the missing
   part was the entire experiment. **A survey that appears to kill nothing is
   indistinguishable from one whose mutation never loaded**, and only a
   prediction of 4 exposed it.

   **So a mutation run against a mirrored or relocated tree needs an UNMUTATED
   CONTROL ARM.** Relocation has its own side effects — a copied `check.py`
   computes a different `_SRC` and fails an interpreter test for reasons
   unrelated to any mutation — and a kill is a failure present under the
   mutation and ABSENT at baseline. Where the target is under `src/`, the honest
   run is the one a real survey does: mutate in place through the harness, whose
   out-of-tree snapshot is what makes that safe.

   > **SUPERSEDED BY THE PROJECT OWNER AT M5k'S ROTATION: THE LAST SENTENCE
   > ABOVE NO LONGER GOVERNS.** The ruling, verbatim: *"Formally supersedes Trap
   > 4 based on `M5k-123`. Mutation surveys must execute strictly in isolated,
   > throwaway worktrees. Mutating `src/` in-place within the primary working
   > directory is permanently prohibited."* The rule that replaces it is under
   > **Mutation-testing an anti-rot test**, beside `M5i-084`'s out-of-tree
   > snapshot.
   >
   > **What survives, quoted:** *"A survey that appears to kill nothing is
   > indistinguishable from one whose mutation never loaded"*, and *"a mutation
   > run against a mirrored or relocated tree needs an UNMUTATED CONTROL ARM"*.
   > Both apply to the throwaway worktree with full force, because a worktree is
   > a relocated tree: that is why the replacing rule demands the import
   > location be proven and a baseline taken there. Only *"mutate in place
   > through the harness"* is withdrawn.

---

## Testing style

Unit tests are hermetic: no network, no real time, scripted fakes, injectable
seams — injected `sleep` for retry/backoff, injected `Clock` for the
time-dependent risk rules (daily-loss roll, cooldown expiry). `asyncio_mode=auto`.
Exact `Decimal` assertions in money code — no float tolerance, because a result
that is merely *close* is a bug and a tolerant test cannot detect the float leak
the domain exists to prevent.

**Select log records by logger name, never by position.** `caplog.at_level`
lowers the capture *handler*'s level globally, not just the named logger's, so
any collaborator that logs on its own lands in the same buffer whenever an
earlier test has left the root level low. `assert len(caplog.records) == 1`
therefore passes for a file run alone and fails in the full suite — it did, for
two tests, because `RiskManager.evaluate` emits its own `INFO` line. Filter with
`[r for r in caplog.records if r.name == ...]`.

**READ A LOG FIELD THROUGH `vars(record).get(key)`, AND ASSERT A LENGTH BEFORE
INDEXING -- NEVER TUPLE-UNPACK.** Approved by the project owner at M5k's
rotation. Both are about where a test fails, not whether it does. A direct
attribute read, `record.fee_asset`, raises `AttributeError` when the field is
absent; an unpack, `(record,) = records`, raises `ValueError` when the count is
wrong. Both are crashes under `M5i-115`'s classification, so a mutation that
drops the field or the line is reported as a crash rather than as a kill. Read
the field with `vars(record).get(key)` and compare it, assert an omission as
`key not in vars(record)`, and assert `len(records) == n` before indexing.
Earned by `M5k-071` (two of five kills were crashes from direct attribute
reads), `M5k-076` (the same mutations as assertion kills after the change) and
`M5k-113` (a hardened unpack, killed as an assertion under the orderings that
had crashed it).

### Asserting a classification: the exact type, and what ancestry is worth

**`type(result) is X` is the default; `isinstance` is not.** Where a family of
types refines a common base — the error classifier is the worked example —
`isinstance(result, Base)` keeps passing the moment a subclass lands, while
exercising nothing. Measured at M5c C3: a test asserting `isinstance(result,
OrderError)` on `-1013` would have survived `FilterRejectedError`'s arrival
unchanged (M5c-Q).

**An ancestry assertion is WEAK, NOT INERT, and the difference was itself got
wrong (M5c-AO).** It is blind to a **sideways** move — reclassify the subject to
another descendant of the same base and it still passes — and **not** blind to a
move **out** of the base, which it catches immediately. Both halves are measured:
a mutation returning plain `OrderError` left such a test passing while breaking
eight others; lifting `DuplicateOrderError` off `OrderError` failed it at once.

The rule that follows: **where the subclass relation is the point, assert the
exact type AND the ancestry in one place.** An ancestry-only assertion may stand
alone only if its docstring says what it does and does not pin — and it must say
the narrow thing, not "it pins nothing", which is the over-statement M5c-AO
recorded.

**Every message-matching family carries a NEAR-MISS test (M5c-AA).** The measured
string mapping is the easy half; the test that earns its place is the one
asserting a *reworded* message does **not** acquire the family's type. A pattern
loose enough to survive a rewording is a pattern that will silently reclassify
when the venue rewords, which is the whole failure message-matching exists to
prevent.

**A ruling NOT to act is testable exactly when the thing has an observable shape
(M5c-AE).** `-1128` is deliberately unclassified, and a test asserts it reaches
`ExchangeAPIError` carrying its code — so a later hand adding it to the classified
set fails immediately. Without such a test the ruling is prose and nothing
reports its reversal. Most of this project's disciplines cannot be checked; when
one *can*, check it.

### Name the test that pins each argument, and flag the ones with none

**For every argument a report or a design note makes, name the test that pins it,
and flag any argument that has none.** The flag is the point rather than the
coverage: an unpinned argument is not a defect, but an unpinned argument nobody
noticed is one waiting to happen — it reads as settled while nothing holds it.

Adopted at M5b commit 9 and used in every report after. It pays twice. It
separates *this is measured* from *this is reasoned*, which is the distinction
this project's contracts are built on. And it surfaces the arguments that are
**unpinnable** rather than merely unpinned — an absence proved by grep, a
property that cannot fire until a milestone that does not exist — which are worth
knowing about precisely because no future test will ever appear to cover them.

### Mutation-testing an anti-rot test

**"The test passes" and "the test bites" are different claims, and only the
second is worth anything for a test whose job is to catch drift.** Where a test
exists because two places must stay in agreement — the stage ladder against
`RiskManager.evaluate` is the worked example — prove it by breaking the code and
watching the *intended* test fail:

1. Apply one mutation. Run the suite.
2. Confirm the test that fails is the one meant to, **and that it reports the
   wrong value** — a wrong stage, not an `AttributeError` or a collection error.
   A crash means the mutation broke something else on the way and the assertion
   was never reached; that is not coverage.
3. **Restore in a `finally`, from a `shutil.copy2` byte copy, and verify by
   md5.**

**WHAT COUNTS AS A KILL IS THREE EXCEPTION TYPES, NOT ONE** — `M5i-115`, and it
sharpens step 2 rather than replacing it. The obvious reading of *"a wrong
stage, not an `AttributeError`"* is to credit only `AssertionError`. That is
wrong, and wrong in the expensive direction. Three pytest constructs are
assertions and only one of them raises `AssertionError`: a bare `assert`; an
unmet `pytest.raises`, which raises `Failed`; and `pytest.fail`. Worse, a test
whose contract is *"this must NOT raise"* fails by letting the exception ESCAPE
and can never report an `AssertionError` at all. MEASURED: under the narrow rule
one M5i survey credited 1 of 4 real kills and another 1 of 2 — false
abstentions, which this file already names as the direction that costs most.

**AND THE FRAME AN EXCEPTION COMES FROM IS NOT THE TEST.** Location is the
tempting discriminator and it is wrong in both directions: `(record,) = records`
raises `ValueError` INSIDE the test file and is a crash, while an unmet
`pytest.raises` raises from inside pytest and is a kill. Only the TYPE separates
them.

**CONTRACT AGAINST PUBLIC EXCEPTION API.** Name that type as
`pytest.fail.Exception`, never `from _pytest.outcomes import Failed`. They are
the SAME OBJECT — measured with `is` — but `pytest.fail` is documented API and
pytest sets `.Exception` on it, so a reorganisation carries the attribute along;
a stale private import would silently reclassify every `Failed` as a crash.
Note `Failed` and `SystemExit` are `BaseException` and not `Exception`, so
`issubclass` spans both where a bare `except Exception` would not.

**EVERY FILE SUBJECT TO MUTATION IS COMMITTED, OR CLONED TO AN IMMUTABLE
OUT-OF-TREE SNAPSHOT BEFORE THE FIRST BYTE MOVES** — `M5i-084`. Step 3's byte
copy says *how* to restore and was silent on *where the copy lives*. It lived
beside its target, inside `src/`, and was deleted in a `finally` **including on
the path where the restore had just failed** — which is precisely when a clean
copy is wanted. It is now a temp file outside the tree, its path printed before
anything is written, KEPT when a restore fails, and a mismatch raises rather
than returning. Mechanised in `scripts/mutation_survey.py`, so this is a
description of what the harness does rather than a discipline to remember.

**A MUTATION SURVEY RUNS ONLY IN A DISPOSABLE WORKTREE OUTSIDE THE REPOSITORY,
AND NO RESULT COUNTS UNTIL THE IMPORT LOCATION IS PROVEN.** Ruled by the project
owner at M5k's rotation, verbatim: *"Mutation surveys must execute strictly in
isolated, throwaway worktrees. Mutating `src/` in-place within the primary
working directory is permanently prohibited."* This supersedes harness trap 4's
*"mutate in place through the harness"*, which is annotated where it stands.
The procedure M5k ran from `f4a82bb` on, `M5k-090` being its first record:
- a detached worktree at the commit under test, outside the repository, with
  each changed file copied in and shown SHA-256-equal to the repository copy;
- before any result counts, `trading_bot.__file__` and each mutated module's
  `__file__` printed from that environment, and a pytest session hook
  recording that `trading_bot` and the `tests` package resolve inside the
  worktree on every run;
- an unmutated baseline in the worktree, since a kill is a failure present
  under the mutation and absent there;
- every restore shown SHA-equal, and the worktree removed afterwards, with
  `git worktree list` showing the main worktree only.

**The measured reason is `M5k-123`.** On 2026-09-24 the bot booked with code
that no commit then contained: a working tree was running. A primary working
directory that a supervised run may be launched from is exactly the place a
mutated `src/` must never exist, even for the length of one survey.
`M5i-084`'s snapshot above still governs where the byte copy lives; this rule
governs where the mutation happens.

**A FENCE IS REWRITTEN PER COMMIT** — `M5i-125`. A verification script carried
from the previous commit encodes *that* commit's allowed set, and the two
failure directions are not symmetric: reused on a commit that legitimately edits
a file the old set fenced, it cries FENCE BREACHED and someone investigates;
reused on a commit that edits a file the old set did not know about, it reports
FENCE HELD and says nothing. MEASURED both ways in M5i. The cheap error is loud
and the expensive one is silent, which is the same asymmetry the duplicate-
annotation rule turns on.

Step 3 is written that emphatically because both halves failed here. A sweep
script that restored *after* printing crashed mid-run on a console encoding
error and **left `src/` mutated on disk**; it was caught only by the next
command's checksum. Its replacement restored via `read_text`/`write_text`, which
round-trips newlines and produced a byte mismatch against this LF-pinned tree —
content-identical, checksum-different, and indistinguishable from a real
corruption until diffed. Never restore by re-reading and re-writing.

**A mutation proof asserts the mutated CONTENT, not merely that content
changed.** Verifying by checksum proves that **a** mutation applied; it does not
prove that **the** mutation applied, and the difference has already cost a wrong
result. So before running the suite, the harness prints or asserts the mutated
region — the inserted or altered lines, with enough surrounding context to
locate them — so the mutation that ran is identifiable from the output rather
than inferred from a hash. This **amends** the md5 discipline below rather than
replacing it: the checksum is still what proves the restore, and it is still
what catches a harness that silently did nothing.

**A RE-ANCHORED MUTATION IS A NEW MUTATION.** Its predicted failure set is
re-derived, never carried from the anchor it replaced. **Anchor drift is
invisible to a checksum by construction** — both the old and the new anchor
produce a file that differs from baseline, so every hash-based check passes
while the experiment quietly changes.

The worked example is M5c's hierarchy pass. The same reject-set mutation had run
at 8, 11, 11 and 11 across four commits; the fifth commit restructured the code
the anchor sat in, the harness was re-anchored a few lines lower — *inside* the
rule loop rather than ahead of it — and the prediction of 18 was carried across
unchanged. It observed 14. The reasoning was never wrong: re-running the
intended variant gives exactly 18, and the four tests the drifted variant spared
are precisely the four whose rows never reach a check placed inside the loop.
**The prediction was correct for the mutation described and wrong for the
mutation applied**, and nothing in the output distinguished the two.

**A MUTATION MUST BE VERIFIED TO MEAN WHAT ITS NAME SAYS, NOT ONLY TO HAVE
APPLIED (`M5e-079`).** The rule above catches an anchor that moved. This
catches an anchor that did not: the text matched exactly once, the checksum
changed, the mutated content printed — every check passed — and the semantics
were still not the ones predicted.

The worked example is M5e's staleness guard. A mutation named *"the guard
placed after `committed_risk`"* was applied by replacing the guard's input with
an empty list. **A guard whose input is emptied never fires; a guard moved
later fires later**, and only the second is an ordering claim. It predicted one
failure and produced four — correctly, for the mutation it had become. Re-run
as specified, by moving the refusal below the committed-risk guard, it matched
at one.

So the check is a sentence, not a tool: **state what the mutated code now does,
and confirm it is what the mutation's name asserts.** Emptying an input,
short-circuiting a condition and deleting a branch all read as "disable this"
in a diff and are three different experiments. Every mechanical safeguard this
project has — anchor counts, checksums, printed content — is blind to the
difference by construction, because each of them is satisfied.

**AND A PREDICTION MADE BEFORE THE TESTS EXIST IS INVALIDATED BY WRITING THEM
(`M5e-051`).** The same expiry, applied to predictions instead of to source
text. A prediction is made at report time, when the test set is still planned;
the act of implementing changes that set — a fixture gains a default, two tests
collapse into one, a helper turns out to be shared. Two consecutive commits
missed for exactly this cause before it was named.

So: **predict at report time, RE-DERIVE at the green baseline once the tests
exist, and treat the re-derivation as binding.** The first prediction is not
discarded — the gap between the two is itself evidence, and it has twice
pointed at a test that should not have existed in the form it was planned.

**Predicting which tests a mutation breaks means enumerating EVERY test
downstream of the mutated point, not only those testing the behaviour you have
in mind (M5c-U).** Moving the classifier's reject-set check ahead of its rule
loop was predicted to fail the three mapping tests it short-circuits and failed
five: the two loud-guard tests share the loop's path, so anything returning
before the loop disables the guard as silently as it disables the
classification. **A guard cannot report on a path that never reaches it** — and
that coupling was invisible until a prediction was wrong about it. Predicted
cardinalities of 1, 2, 3, 5, 8, 9, 11 and 18 have since held; the discipline is
to state the number *and* the list before running.

**AND THE ABSTENTIONS, IN ADVANCE — not only the failures.** The rule above
asks for the list of tests that WILL fail. Name also the tests that will NOT,
and why, **before** running: an undeclared pass is indistinguishable from
coverage, and after the fact nobody re-examines a green test. The existing
weaker forms are a docstring declaration made *after* the discovery, and the
post-hoc union audit across several mutations; both are useful and neither
prevents the same discovery being made twice.

**It pays before the mutation runs.** At M5g a new test asserting "exactly one
warning" filtered records by event name before counting — so it would have found
one summary whether or not 501 per-asset lines came back beside it. Writing the
prediction is what exposed it, and the test was rewritten to assert the total
before it ever landed. **The prediction is a review instrument, not merely a
scorekeeping one.**

**ONE MEMBER OF A FAMILY WITH A DEFECT IS A REASON TO READ THE WHOLE FAMILY.**
`TradingEngine.stop` was missing its idempotence guard and a two-hour supervised
run surfaced it, because it logged twice. Its sibling
`BufferedMarketDataProvider.stop` had the same defect, **logs nothing**, and no
run could ever have shown it — it was found by reading all nine lifecycle
methods in one pass. **A defect found by running is evidence about a family, not
about a method**, and the cheap move after any such find is to enumerate the
siblings and check each. The nine-site table above is what made that enumeration
possible in minutes.

**A COUNT IS NOT A FINDING, AND THEY ARE MAINTAINED IN OPPOSITE WAYS.** A count
describes the tree *now* — how many files the formatter sees, how many sites
carry a phrase — and when the tree moves the old number is simply **wrong**, so
it is **corrected in place**. A finding records **what was observed and when**,
and annotate-never-delete governs it: it is **annotated**, never amended, because
the value of the log is that it preserves what was believed. The test is not the
sentence's tone but its subject: *does this describe the tree, or does it record
an observation of it?* Getting this backwards produces either a permanent
annotation beside a stale number, or a silently rewritten record of a
measurement.

**THE SMALLEST CHANGE CAN BE WRONG IN THE ONE DIRECTION A CONTROL MAY NEVER
ERR.** Where a fix touches a risk control, ask which way its error points before
asking how small it is. M5g's worked example: booking a venue-triggered exit at
the stop price we *requested* needs no new measurement and is therefore the
smallest change available — and it is wrong, because a stop-market fills at
whatever the book gives. Measured on run 3, the trigger implies a loss of
`36.45` where the account moved `35.39`; in a gapping market the error grows and
always **under-reports the loss**. A control that errs permissively is worse than
no control, because it reports safety. **When the smallest change errs that way,
the first correct step is a measurement, not code.**

**MECHANISING THAT ENUMERATION MAKES IT AUDITABLE, NOT CORRECT (`M5e-080`),
and the difference is the hazard.** M5e's staleness commit parsed both test
modules with `ast` to find every test that drives `evaluate` while holding an
open position, rather than reading for them. The list it produced was wrong in
both directions: it **missed four** — two whose portfolios are built through
paths the heuristic did not model, and two parametrised entries whose fixtures
come from a table rather than a call — and **included one** that was put there
by reading a fixture rather than tracing it, whose case holds no open position
at all. Predicted 12, observed 15.

The tool was still worth writing, and the reason is precisely why it is worth a
warning: **a tool that is wrong legibly can be corrected, while eyeballing is
wrong invisibly.** What it must not buy is confidence. The output of an
enumerator is a *candidate set* to be traced, and the heuristic it encodes —
"this call, that construction" — is a model of the test suite that the test
suite is under no obligation to obey.

**A test absent from EVERY mutation's failure set is abstaining, not passing
(M5c-AB).** It is the cheapest audit available once several mutations have run:
collect the union of their failure sets and look at what never appears. Note
"every" is load-bearing — a test appearing in one mutation's set and not
another's is weak, not inert, which is the distinction M5c-AO cost a wrong
prediction to establish.

**CHECK EVERY CANDIDATE TEST'S FIXTURE FOR EXPRESSIVENESS BEFORE PREDICTING,
not after.** A test cannot fail on a mutation its fixture cannot express, and
that is a property of the *fixture*, not of the test's subject. The failure set
is therefore determined by inputs, not by intent: a test named for the very
thing being mutated will abstain if its input already conforms.

Worked twice at M5d. A reject-becomes-round mutation is invisible to every test
whose input is already *conforming*, so the test called
`test_enforcement_never_moves_a_price` abstained. And a leg-reordering mutation
is invisible to a test selecting `orders[1]`, because reversing three elements
leaves the middle fixed — which is worse than abstention, since under a mapper
that *did* reorder it would keep asserting against the right leg by accident.

**Doing the check changed the TESTS, not merely the predictions**, on both
occasions — a positional selector became a code-based one, and a missing
assignment assertion was written. That is why it is a step rather than a
caution. **Partly mechanisable**: nothing can decide expressiveness, but "the
abstention is declared in the docstring" is greppable, and declaring it is the
half that stops the same discovery being made twice.

**AN EXPRESSIVE FIXTURE STILL ABSTAINS IF THE ASSERTION DOES NOT LOOK.**
Expressiveness is a property of the *input*; the assertion is what converts it
into a failure. M5e's worked example:
`test_cancel_order_sends_integer_order_id` was given a fixture that could
express the mutation and abstained anyway, because it asserts only `status` —
the mutated field travels through the test untouched and unexamined. So the
fixture check has two halves, and passing the first proves nothing about the
second: *can this input express the mutation*, and *does anything in this test
read the thing the mutation moves*.

> **A SECOND MEASURED INSTANCE, five milestones on, and it over-predicted rather
> than under-predicted** — `M5i-095`. A survey predicted 9 kills and observed 6.
> The three that did not fire reach the mutated point and assert only portfolio
> state — `ledger is None`, `free_quote`, a record count — **all identical
> whether booking never ran or ran and failed**, because the write raises before
> it commits. The input half was checked; the assertion half was not, having
> been quoted in the same report that skipped it.
>
> Recorded as an instance rather than a new rule, because the rule above is
> already exactly right. What the repetition shows is that the first half is the
> one people remember: expressiveness is a property of the fixture and is
> visible while writing it, where "does the assertion look" is a property of the
> *comparison* and is only visible while reading it.

**SURVEY IN BOTH DIRECTIONS, AND THE SECOND DIRECTION IS DISTINCT FROM
EXPRESSIVENESS (`M5e-022`).** Expressiveness asks whether a test's input can
express the mutation. The second direction asks whether the test is
**downstream of the mutated code at all**. A prediction can pass the first and
fail the second: M5e's per-call-timeout commit predicted two failures and got
one, because the transport tests build their parameters inline against the
library client and never reach the helper being mutated. Their fixtures could
have expressed it; they were simply not on the path.

So the survey is two enumerations, not one: **which tests reach the mutated
code, and which of those the mutation could move.**

**AND A WRONG PREDICTION IS WORTH DIAGNOSING RATHER THAN CORRECTING
(`M5e-014`), because the diagnosis is where the coverage hole is.** That same
miss was not merely a bad guess. Following it showed the helper was pinned in
isolation and the library channel was pinned in isolation, while **nothing
pinned that a call site joins them** — a method that quietly stopped calling
`_with_call_timeout` would have failed zero tests. Two tests closed it.

That is a different failure from either survey direction, and it is the one
worth the most: **two things each covered, and the seam between them covered by
nothing.** A prediction that is wrong is the cheapest way this project has
found to locate such a seam, so the response to one is to ask what the surprise
implies about coverage — not to adjust the number and move on.

**A MISS IS NOT SYMMETRIC: ONE THAT KILLS MORE IS RECORDED, ONE THAT KILLS
FEWER HALTS THE SURVEY.** Approved by the project owner at M5k's rotation. A
mutation that kills MORE tests than predicted is recorded as a finding, with its
reach diagnosed. It is a reach error, and the extra kills are real coverage. One
that kills FEWER halts the survey until each missing kill is explained, because
an absent kill is indistinguishable from a mutation that never loaded -- the
expensive direction this file already names. Earned by `M5k-115` (q13,
predicted 2, observed 3: the rung was placed ahead of the venue rung as well)
and `M5k-045` (20 predicted, 21 observed); by `M5k-074`, where the same
mutation missed in both directions at once and would have halted under this
rule; and, for the expensive direction, by `M5i-119` and `M5i-095`.

**REASON FROM WHAT A THING REACHES, NEVER FROM WHAT IT IS FOR (M5h).** The
single most productive error of M5h, four times, and it is not carelessness —
each instance is a *plausible* inference from purpose that the tree declined to
honour. A test named for the thing being mutated, a sequence written as one
budgeted block, a clause whose intent matches its neighbour's: in every case the
intent was read and the reach was not.

**The four, dated, because the pattern is only visible in the series.**
`M5h-327` carried a prediction across a test that had been *strengthened* since
the prediction was made — the intent was unchanged and the reach had grown.
M5h-321a's Phase 1 over-predicted which tests would move by reasoning from what
they were *for*. M5h-321b's S3 compared two mutations by purpose when one
clause's **reach** differed from the other's. And the sell-bound Phase 1
predicted that the MARKET sell passes the dispatch budget, because the close
sequence is *written as* one budgeted sequence — it does not, and cannot.

**That last one narrows the rule into something checkable: WHEN A CALL SITE IS
CONSTRAINED, THE CONSTRAINT LIVES IN THE TYPE IT CALLS THROUGH.** The sell does
not *decline* to pass bounds; `ExchangeClient.create_order` takes a request and
nothing else, where the adapter's own method accepts both. No amount of reading
the close sequence would find that, because the constraint is one layer inward
in a file the sequence never mentions. So the question to ask of a puzzling call
site is not "what is this for" but "what does its **type** permit".

**AND IT WORKS WHEN APPLIED, which is why this is a practice and not a warning.**
B1's U1 was predicted at 6, then traced down to 5 *before running*, by asking
whether one test's fixture could express the mutation rather than whether its
name matched. It returned 5. A rule with only violations reads as a caution
nobody acts on; the value is in the pass that cost one minute and moved a number
that would otherwise have been wrong.

**A STRING ENUMERATOR CANNOT READ ASSERTION POLARITY (M5h).** Grep a test suite
for a message substring and a test asserting that phrase is **ABSENT** counts
identically to one asserting it present — so a safety test written to prove a
dangerous sentence is *not* emitted is scored as pinning that it *is*. There is
no flag for this; the instrument is blind by construction, because a substring
search has no access to the `assert`/`not in` around it.

Measured at `22e2304`, enumerating one guard's tests two ways. **The AST set
over-counts** by reaching other guards that share an exception type. **The string
set over-counts** by ignoring polarity. `B ⊆ A` held that day — and **the
containment was a fact about the tree at that moment, not a property of the two
instruments**, which is the whole finding: two enumerators agreeing tells you
nothing about either unless a disagreement was possible, and here one of them
could not have disagreed for the right reason.

**AND A SUBSTRING ASSERTION PINS WHEREVER ITS ANCHOR OCCURS, NOT THE PART YOU
MEANT** (`M5i-126`). The sibling failure, one level down: polarity is invisible
to a string search, and so is *position*. MEASURED — a test named
`..._names_the_cause_the_remedy_and_the_opt_out` asserts three substrings
against a whole refusal message, and **all three are satisfied by its opening
paragraph alone**, because the cause paragraph happens to quote the command and
the environment variable the remedy also names. Two thirds of what its name
claims is unheld, and a mutation replacing the entire remedy block killed
NOTHING.

**The diagnostic is cheap and nobody runs it: split the subject and re-test the
anchor against the half you did not mean.** It also caught a wrong prediction —
the prediction reasoned about the block being swapped rather than about the
string the assertion reads, which is *reason from what a thing reaches* applied
to an assertion instead of to code.

**A TOOL'S OUTPUT IS EVIDENCE ONLY WHERE A PREDICTION MADE IT FALSIFIABLE
(M5h).** Four instrument defects were corrected this milestone and **not one was
found by reading the tool.** Each was found because a prediction made *in
advance* disagreed with what the tool reported, and the disagreement had to be
explained:

- the byte printer appended a newline the bytes did not contain (`splitlines`
  without `keepends`), so the mutated region printed was not the region written;
- the ABC census under-reported **silently** on local-variable bindings and
  constructor injection — an absence that looked like a count;
- `3909a7e`: the survey parser read captured **log** lines beginning `ERROR ` as
  pytest collection errors, turning four real kills into abstentions;
- `21ad51e`: the survey decoded pytest's stdout with the console codepage and
  was destroyed by the mutation that failed the most tests.

**The direction is what matters, and three of the four err the same way: a false
ABSTENTION reports tests as BLIND WHEN THEY BIT.** That is the expensive
direction — a false kill is investigated and corrected within the hour, while a
false abstention is filed as coverage that does not exist and nobody revisits a
green test. Note also the self-selecting hazard in the last: the harder a
mutation bites, the more output it produces, and the more likely a fragile
parser is to fail on it. **An instrument most likely to break on the strongest
evidence is worse than no instrument**, and only a prediction can catch it.

**AN AGREEMENT IS EVIDENCE ONLY WHEN DISAGREEMENT WAS POSSIBLE AND WOULD HAVE
BEEN NOTICED.** Two independent derivations reaching the same answer tells you
the answer was obvious, not that it was right — if the second could not have
been contradicted by the first, because it did not know of it, then nothing was
tested. M5d's worked example: the list-ID suffix `-L` was chosen at commit 4 and
had already been sent by M5c's probe, and it is tempting to read the match as
convergent confirmation. It is not; `-L` for "list" is simply obvious. **Not
mechanisable** — nothing can detect that two derivations were independent, which
is exactly why it has to be asked out loud.

**WHERE A CONSTRAINT IS UNMEASURED, TAKE THE READING WHOSE WRONG ANSWER IS
REVERSIBLE.** The two errors are rarely symmetric, and the asymmetry usually
decides. M5d's case: whether `MARKET_LOT_SIZE` binds a *triggered* stop is
UNRESOLVED, so enforcement uses the stricter effective filters. If that turns
out to be unnecessary, relaxing later is a **widening** and nothing previously
accepted becomes rejected. Had we read the raw filters and it does bind, every
order in between was checked by a guard **weaker than the sizer** — and no later
edit can un-place them. **Not mechanisable**: which error is recoverable is a
judgement, and it is the judgement worth making explicitly rather than
defaulting to whichever reading is cheaper today.

**THE PIPE RULE'S REAL SCOPE IS ANY COMMAND WHOSE OUTPUT CANNOT BE
REGENERATED**, not `check.py`. The gate is merely the instance with a guard. A
command with **side effects** is exactly such a command: M5d piped a probe that
had just placed a real order through `head`, destroying its teardown output on a
script that could not be re-run without placing a second. Recovery was possible
only because the teardown happened to be independently observable. **Partly
mechanisable** — `scripts/check.py`'s FIFO refusal is the working precedent, and
a probe harness can refuse a piped stdout the same way.

**A CHECK IN THE SAME COMMAND CHAIN AS THE ACTION IT GATES IS NOT A GATE**
(`M5f-094`). Distinct from the pipe rule, and the distinction is where the
verdict goes: there the verdict **cannot be read**, here it **was** read — too
late, because the action had already run. A precondition joined to its action by
`&&` or `;` is a description of what should have been true, not a guard. This is
why every halt in this project's task prompts is *its own invocation*, and why an
authorisation states its precondition as a **check to run first** rather than as
a sentence for whoever pastes it.

> **ANNOTATED at M5e with a SECOND, INDEPENDENT reason. Regenerability stays
> the scope stated above; this adds a case that reaches commands whose output
> is perfectly regenerable.**
>
> **A pipeline's exit status is the LAST command's.** So any check whose verdict
> travels by exit code is destroyed by piping, whatever its output does. The
> gate's own section says this of `check.py`; what is added here is that the
> property belongs to **pipelines**, not to that script — a verdict-by-exit-code
> command is unsafe to pipe even when re-running it is free.
>
> **One occurrence, run in M5e**, and stated at that strength rather than
> inflated: `python scripts/check.py 2>&1 | tail -14` printed the guard's
> refusal, and the `echo GATE_EXIT=$?` beside it reported **0** — `tail`'s
> status, on a run where the gate never executed. `CLAUDE.md` already records a
> separate instance from M5b's rotation, where the same guard fired on
> `... | tail -12`.
>
> **The `-qq` case is a DIFFERENT failure mode and is not folded in.** `pytest
> -q` on top of `addopts`' own `-q` suppresses the summary line entirely — that
> is **output loss**, and the exit code survives it intact. The two are worth
> keeping apart because their remedies differ: output loss is recovered by
> re-running without the flag, while a destroyed exit status is not recoverable
> from the same output at all, since nothing in it records what the verdict was.

**A MUTATION ANCHOR WRITTEN AGAINST PRE-FORMAT SOURCE IS INVALID, AND THIS IS A
TOOLCHAIN PROPERTY RATHER THAN A DISCIPLINE.** The gate *rewrites source*:
`ruff format` runs over `src tests scripts` and will reflow a call, so an anchor
recorded before a format pass may match zero times after it. That will recur
whenever a mutation is planned before its target is formatted.

**The correct response is to assert the anchor count and abort with the tree
restored** — never re-anchor and carry the prediction across, because a
re-anchored mutation is a new mutation whose failure set must be re-derived, and
anchor drift is invisible to a checksum by construction. M5d's harness did
exactly this and refused to run, which is the rule surfacing as a **refusal**
rather than as a post-hoc explanation of a wrong number. **Mechanised, and it
stays mechanised**: read the anchor out of the formatted file immediately before
mutating, and assert its count.

**AND THE FORMATTER RUNS BEFORE THE SURVEY, SO THE MUTATED BYTES ARE THE BYTES
THAT WILL BE COMMITTED.** Approved by the project owner at M5k's rotation. The
rule above protects the ANCHOR; this protects the RESULT. A layout change made
after a survey changes the file every kill was measured on, and nothing in the
survey's output records that it happened. So `ruff format` runs over the
changed files before the first mutation, and any later layout change re-runs
the mutations whose killers live in the changed file, on the final bytes.
Earned at `222bdf4`: two calls in `test_executor.py` were collapsed to the
formatter's layout after its survey, and m4 and m5, whose killers live there,
had to be re-run in a fresh worktree -- they reproduced 1 and 3. From `c5dd7d5`
the formatter check ran first.

**An arm set that varies only one state cannot discriminate a state-dependent
behaviour (M5c-I).** M5c's duplicate order-list probe ran nine arms, every one
against a *terminated* original, and concluded that order lists are not
deduplicated. They are: a **live** list is refused. All nine observations were
correct and all nine were of the wrong state, because ID-release and
absence-of-deduplication predict identical results in every state that arm set
sampled — including both control arms designed to isolate which *field* was
keyed, which isolated the wrong axis entirely. **The defect was in the arm set's
design, not in any measurement it made.** So before concluding from a set of
arms, ask which states they did **not** vary; and where a claim depends on a
state, a discrimination run must vary that state.

**AN ENUMERATION DERIVED FROM WHAT THE CODE CAN DO IS BLIND TO WHAT ANOTHER
ACTOR CAN DO TO THE SAME ACCOUNT.** A bound over a hypothesis set is only as
complete as the enumeration, and an enumeration built by reading `src/`
silently assumes this process is the only writer.

M5j's worked example, and it cost a wrong bound rather than a wrong number. An
order list went terminal with nothing in the log, and the reasoning ran
*"nothing in the tree cancels a list, so a leg filled"* — true of the tree,
false of the world. Two hypotheses were enumerated, stop or take-profit, and
bounded at `-34.34` and `+74.11`. **Both legs were `CANCELED` with
`executedQty` zero and the base was sold by a `MARKET` order this bot did not
place; the realised figure was `+9.82569000`, outside both.** The arithmetic was
sound and the hypothesis space was not.

The check is one question asked out loud: **does this enumeration assume the
account has one writer?** Where the answer is yes and the account is shared with
a human, a script or another process, the set is open and the bound is a lower
bound on uncertainty rather than a bound on the value.

Note what it is NOT covered by. The arm-set rule immediately above is about
**states of the system under test** and assumes the experimenter controls the
arms; *reason from what a thing reaches* is about a call site's reach rather
than its purpose. Both live inside the tree. **Neither contemplates a writer
outside `src/`**, which is the whole of what this adds.

**Not mechanisable.** Nothing can enumerate the actions of an actor outside the
tree, which is exactly why the assumption has to be stated rather than detected.

Coverage found this way comes in three kinds, and they are not equivalent: an
assertion that catches the mutation; an *implication* that makes an ordinary
case double as the check (where one condition strictly implies another, the
normal test already pins the order); and enforcement by Python itself (swapping
a null-guard that also binds the name yields `NameError`). Only the first is
something a future edit can delete by accident.

### A discovery loop's budget must EXCEED the unknown it is discovering

An attempt cap on a schema-derivation walk is not a safety margin — it is a
guess about the answer. A walk that reveals **one field per round trip** needs a
budget larger than the field count, and the field count is precisely what the
walk exists to discover, so a cap chosen in advance can silently become the
finding instead of the endpoint's behaviour.

Q-C paid for this. The OTO schema walk was capped at 8 and needed 10: it stopped
having learned eight parameter names and **nothing about whether the shape is
accepted**, which was the actual question. The cap had to be raised and the walk
resumed from the derived set — one extra round trip, and a report whose headline
was "UNRESOLVED at the cap" rather than an answer.

Two rules follow. **Stopping at the cap is right; exceeding it silently is not** —
a walk that quietly runs long has stopped being a measurement with a stated cost.
And **report the cap as a possible cause** whenever a walk terminates on it, so
"the budget ran out" is never mistaken for "the endpoint refused".

**There is a fourth answer, and it is "do not write the test":
order-independence.** Before pinning an order, check that the two conditions can
both hold. `size_not_tradeable` and `unaffordable` look like an obvious adjacent
pair, and are not: `not is_tradeable` implies `quantity == 0` implies
`cost == 0`, so for any non-negative balance the two guards are **mutually
exclusive** and swapping them is unobservable rather than merely hard to
observe. A test that bit would need a state the exchange cannot produce, and
would then fail on a harmless refactor while pinning nothing. Recorded in
`docs/PHASE_HISTORY.md` (M4b, findings iii/iv) so it is not re-derived and
written next time.

---

## Git workflow

Commit at each verified milestone, never mid-milestone. Before committing, all
three gates must be green. Write the *why* in the commit body, not just the what.

> **ANNOTATED AT M5m P132: R-DQ RESTATES THIS RULE FOR CODE AND TESTS AND EXEMPTS DOCS-ONLY COMMITS FROM IT.** The project owner's ruling,
> recorded verbatim in `docs/NEXT_MILESTONE.md` (the block headed *ANNOTATED AT M5m P132 (C1)*): every commit that touches code
> or tests passes the full bare gate *before it is made*, docs-only commits exempt, and no code, test or script is drafted
> before the predictions commit about it exists. "Before committing" above means the gate run on the tree being committed, not
> a gate at the start and end of a piece of work: P130 gated its test commits with `ruff` and the file's own tests, and five
> commits left one test failing (`M5m-644`). **What stops being true:** that every commit, docs included, waits on the gate; a docs-only
commit is exempt by R-DQ. **What survives:** the rule for every commit that touches code or tests, entire.

I review via `git diff` — so keep mechanical changes (formatting, line endings,
renames) in **separate commits** from semantic ones. Never mix them.

**A DIFF OVER 1,500 CHANGED LINES HALTS, AND THE COMMIT IS SPLIT.** Ruled by the
project owner at M5k's rotation, verbatim: *"Any diff exceeding 1,500 changed
lines triggers an automatic halt and required commit split."* Changed lines
are added plus deleted, counted by `git diff --numstat` over the commit's paths.
The ceiling existed before only as a guide in task prompts, and three commits
went over it under owner-authorised waivers: `M5k-049` (the fee work at 1,574,
split into a preparatory commit and a fee commit), `M5k-054` (the fee commit,
waived to 1,588) and `M5k-114` (`c5dd7d5`, 1,735, authorised for that commit
only). **The ruling admits no waiver going forward**, so `M5k-114` is the last.
It is a ceiling on reviewability, which is this section's first concern: a
diff too long to review in one sitting is reviewed less than one that is not.

**ANY TEXT A CHANGE MAKES FALSE IN A FILE IT IS AUTHORISED TO EDIT IS CORRECTED
OR ANNOTATED IN PLACE, AND LISTED; IN A FILE IT IS NOT AUTHORISED TO EDIT, IT IS
REPORTED AND THE WORK HALTS.** The standing clause, approved by the project
owner at M5k's rotation. The listing is by content, before and after, in the
report and the commit body. A docstring or comment the change falsifies is part
of the change, and leaving it standing produces the tree this file keeps
warning about: a sentence that reads as current and is not. The halt on an
unauthorised file is what keeps an authorisation's fence meaningful. Earned by
`M5k-088` (a docstring made false and left standing, because the change set
did not name it), `M5k-089` (three made false, not one) and `M5k-108` (a
commit that corrected true text beyond its authorisation, accepted after the
fact).

**EVERY `git diff` AND `git show` NAMES ITS PATHS, AND NEVER INCLUDES AN
OWNER-HELD WORKING FILE.** Approved by the project owner at M5k's rotation. On
this machine `config.yaml` is the owner's working copy: modified, never staged,
and never opened. A bare `git diff` prints it, so every diff and show names the
paths it means, and `config.yaml` is never among them; its identity is checked
by digest alone. The committed blob may be read, with `git cat-file -p
HEAD:config.yaml`, where an authorisation allows it. Earned by `M5k-046` and
`M5k-050`: the gate reads the working file, not the committed one, and an owner
hunk arrived between two prompts.

> **SUPERSEDED FROM `9f364dd`: *"On this machine `config.yaml` is the owner's
> working copy: modified, never staged, and never opened"* IS NO LONGER TRUE.**
> The owner committed the working copy as `9f364dd`, *"config: operator
> settings for testnet runs"*, and pushed it; the committed blob's SHA-256 is
> the working copy's own P54 baseline, `5e75b97a...`. So `config.yaml` is
> **tracked, holds the operator settings, and is clean** -- in this checkout
> and in any deployment checkout of a commit that includes it, which is what
> the startup refusal needs (`config_tracked=true`, `checkout_dirty=false`).
> It still holds **no secrets**; those live in `.env`, which is gitignored and
> never committed. **What survives:** every diff and show still names its
> paths, and an owner hunk can still arrive between two prompts -- one did,
> as `9f364dd` itself, during P58 (`M5l-031`). A future owner edit makes the
> file modified again, and the rule then applies to it as written.

**Docs rotation, at the end of every milestone:**

1. Append the milestone to `docs/PHASE_HISTORY.md` — decisions and *why*,
   including alternatives rejected. It is a build log written in the tense it was
   decided: never restate current state there, and never renumber past entries.
2. Update this file **and `README.md` in the same commit** — "Current state", any
   new locked decision, and the baseline numbers taken from a **fresh gate run**
   (never a remembered count). The counts live on **18 lines** across the two
   files, and they are one atomic fact about one gate run: splitting them leaves a
   window in which the repo disagrees with itself, which is the drift the
   "grep for the NUMBER" warning below exists to prevent.

   > **THIS READ "four places" UNTIL M5i, AND IT DISAGREED WITH THIS FILE'S OWN
   > COUNT-COUPLING SECTION.** That section says `ruff format` and `mypy` each
   > appear in **three** places; if one figure alone is in three, the counts
   > together cannot be in four. MEASURED at M5i's rotation, by grepping the
   > digits: `ruff format` 3, `mypy` 3, credentialed `pytest` 6, uncredentialed
   > `pytest` 7 — **19 occurrences on 18 LINES**, because one line carries both
   > `pytest` figures. The count-coupling section was right and this was wrong.
   >
   > **STATE THE INSTRUMENT, because 19 and 18 are both correct answers to
   > different questions** — finding `ZZ`'s shape, and it was committed inside
   > this very sentence before being caught: an earlier draft listed the four
   > sub-counts and called their total 18, which is the occurrence count read as
   > a line count. Eighteen is what a rotation needs, since it edits lines.
   >
   > A fourth `118` also exists and is NOT a gate figure: a line-number citation
   > in the cite-by-content rule further down. It is why this edit was made by
   > CONTENT and not by substituting digits.
   >
   > **Corrected in place, not annotated away, and the direction is why it
   > mattered.** This is the sentence a rotation reads FIRST, and it understated
   > the work by a factor of four — wrong in the direction that leaves sites
   > stale, which is precisely the drift the next paragraph exists to prevent.
   > A count describes the tree; when the tree moves the old number is simply
   > wrong. The figure will move again: re-derive it by grepping the digits
   > rather than trusting this line.

   > **AT M5k's ROTATION: `scripts/check_gate_counts.py` RUNS TWICE, OUTGOING
   > FIGURES FIRST.** Approved by the project owner. The tool verifies the
   > structural count sites against figures it is given, and its REVIEW tier
   > lists bare prose tokens equal to those same figures. So run with only the
   > fresh figures it cannot see a prose line still holding the outgoing ones --
   > `M5k-125`, MEASURED at P45, where it printed REVIEW `none` over four stale
   > occurrences on three lines. The first run, with the figures the documents
   > still hold, lists every prose line to edit; the second, after the edit and
   > against a fresh gate run, must report every structural site ok. The two
   > runs are the grep-the-digits rule and its inverse, mechanised as far as
   > structure allows.
3. Rewrite `docs/NEXT_MILESTONE.md` for the next milestone, carrying forward any
   open items that are still open. This is the single home for live open items.

   **AN ARMING CONDITION NAMES ITS CALLER, NOT AN EVENT.** Every carried item
   states what would make it live, and an event-named condition dates the item by
   when the *world* will supply an answer. What actually arms it is the first
   **caller that cannot proceed without one**, and callers are ordered by the
   design rather than by events. Where the two orderings differ the caller comes
   first, because the design decides which component is written next. The check is
   cheap: ask which component is written next and whether it can be written
   without the answer.

   **The rule lived only in `NEXT_MILESTONE.md` from M5e until this rotation** —
   which is the file rewritten at every rotation, so it was one rewrite from
   being lost. That is the `phase_5_` shape one step inside the repository, and
   it is the second time this project has found a rule there; the ID scheme was
   the first.

   **THREE FAILURE MODES, and only the first two are badly written conditions.**

   1. **The condition names an event.** Measured twice at M5e: `M5d-072` said
      *"a fill"* and was needed by the classifier long before anything fills;
      `M5d-074` said *"the first dispatch"* and was needed by the reconciler,
      which is ordered **before** any dispatch. Both ran in the costly
      direction.
   2. **The condition names a component that does not exist.** `M5d-078`'s reads
      *"M5e's confirmation step"*, and there is no confirmation step because
      there is no executor. Distinct from mode 1: mode 1 names something real
      that happens too late, this names something that will never happen on its
      own — so the item is not deferred, it is stranded.
   3. **The condition FIRES and nothing notices.** Not a badly written condition
      at all. Item 14's read *"the executor, as the first caller that can produce
      a position capable of aging"*, and the refusal it named **landed at M5e's
      S1** — the condition was satisfied by the milestone that wrote it, and the
      item still read as waiting. Found by a rotation reading every condition in
      one pass, which is the only thing that has ever found one.

   Modes 1 and 2 are fixed as instances. **Mode 3 is the absence of a mechanism**,
   and there is none proposed here: nothing watches a condition for its own
   satisfaction, and the rotation pass that catches it happens once a milestone.
   What is required is only that the rotation *look* — read every arming
   condition and ask whether it has already fired.

   > **MODE 3 NOW HAS A CHEAPER CHECK THAN THE ROTATION, AND M5i IS WHY IT
   > EARNED ONE.** `M5h-352`'s condition read *"whoever next edits
   > `_sell_and_book`"*. **Eight M5i commits edited that file and one rewrote
   > that method**, adding a branch to it. The comment it named stayed. The
   > condition did not fail — it fired, eight times, and the only thing that
   > ever looks ran once at the end of the milestone. The paragraph above is
   > right that nothing watches; what it did not say is how long "once a
   > milestone" actually is.
   >
   > **AN ARMING CONDITION IS AUDITED AT COMMIT TIME BY ANY COMMIT TOUCHING ITS
   > NAMED SITE.** Before writing, grep `docs/NEXT_MILESTONE.md` for the symbols
   > the commit is about to edit; resolve or explicitly REAFFIRM each condition
   > that names one, in that commit. Reaffirming is a real outcome and must be
   > stated — an item left carried on purpose is not the same as one nobody
   > looked at, and mode 3 is exactly the inability to tell those apart.
   >
   > **It cost one grep on its first use**, in `812f9b2`, the commit that struck
   > `M5h-352`: ten conditions in the file, `_sold_unbooked` named in none,
   > `_sell_and_book` named in exactly one — the item being struck — and a third
   > mention that was a *different* condition explicitly excluding the method.
   > That last one is why the audit reads conditions rather than grepping the
   > file: a symbol appearing near a condition is not a condition naming it.
   >
   > **MECHANISING IT WAS CONSIDERED AND DEFERRED TO M5j**, so the next rotation
   > knows it was weighed rather than missed. A `scripts/` helper taking symbols
   > and printing the conditions that name them is straightforward; what stopped
   > it here is that it belongs with its first caller, and this rotation is a
   > documents commit whose fence is an empty `src/` path list. The manual form
   > is cheap enough to be worth having immediately, which is the argument for
   > writing the rule now and the tool later.

   > **AMENDED AT M5k's ROTATION, BY ANNOTATION: THE AUDIT READS EVERY DOCUMENT
   > THAT CARRIES AN ARMING CONDITION, NOT ONLY `docs/NEXT_MILESTONE.md`.**
   > Approved by the project owner. The sentence above -- *"Before writing, grep
   > `docs/NEXT_MILESTONE.md` for the symbols the commit is about to edit"* --
   > names one file, and conditions live in three places: that file,
   > `CLAUDE.md`, and the contracts under `docs/`. So before writing, the commit
   > reads the conditions in `docs/NEXT_MILESTONE.md`, in `CLAUDE.md` and in
   > every contract under `docs/` carrying one, and resolves or REAFFIRMS each
   > that names a site it edits. `scripts/check_arming_conditions.py <document>`
   > lists them per document, with their symbols, and fails closed on one it
   > cannot parse.
   >
   > **Earned twice.** `M5k-087`: by `d253cd5` two conditions lived in
   > `CLAUDE.md` -- the live-trading block's and `build_placement`'s -- where
   > the audit sentence does not look. And `M5k-118`: `docs/QB_ESCALATION.md`'s
   > halt-flag condition was written *"Arming condition, in caller terms:"*,
   > which the checker does not match, so pointed at that file it reported zero
   > candidates and exited clean. The marker is normalised at M5k's rotation,
   > and the lesson is the tool's own: a register reporting only what it
   > recognised prints a clean run over a document it cannot read. The
   > condition is now FOUND and reported UNPARSED, for the same reason as Q-C
   > §3's -- no backticked site in its bold span -- and is accepted as such by
   > ruling.
   >
   > **What survives:** the rule entire -- the audit at commit time, the
   > REAFFIRM outcome, reading conditions rather than grepping the file. Only its
   > one-file scope is widened.
4. **Re-read the contracts under `docs/` for prose this milestone superseded.**
   `QC_PROTECTIVE_ORDERS.md`, `QB_ESCALATION.md` and `M5_NUMBERS.md` are *decided
   documents*, not logs: a later decision can invalidate a paragraph in one of them
   and nothing will prompt a re-read, because the milestone that superseded it was
   editing different files. **`RUN_LEDGER.md` is the fourth and is read
   differently: it is an observation log, and a rotation ADDS to it rather than
   annotating it — a run that happened does not stop having happened.**
   **Annotate, never delete** — record what was superseded
   *and what survived*, since the two are rarely the same.

   This is the step the M5-0 rotation missed. Q-C §9 still specified
   `TradeIntent.price` changing meaning after D3 had split the type, and §1 still
   carried an instruction that had already been executed. A reader arriving cold at
   either would have built something nothing adopted.
5. **Create the milestone tag, and verify it RESOLVES.** This step runs *after*
   the closing commit exists — which is step 1's, since the `PHASE_HISTORY` entry
   is written last — because a tag cannot point at a commit that has not been
   made. It is the one step that is not itself a commit.

   ```bash
   git tag -a "milestone/<name>" <closing-sha> -m "<name> close: <one line>"
   git rev-parse "milestone/<name>^{commit}"
   ```

   **The second command is the step, not a flourish: verify the tag RESOLVES to
   the closing commit, never merely that it exists.** `git tag -l` prints the
   name of a tag pointing anywhere, and the next rotation's extraction is only as
   correct as what the tag points *at*. A tag on the wrong commit reproduces the
   precise defect the tag was adopted to remove — a well-formed subset, with no
   error to show for it — while `git tag -l` reports success.

   **A tag is a REF, not a commit.** It is carried by no commit, appears in no
   diff, and **`git push` does not carry it**: `git push origin milestone/<name>`
   is a separate act. Forget it and every clone but yours cannot run the next
   rotation's extraction at all, which is the hard failure working as designed.

**THREE RULES RESCUED FROM `docs/NEXT_MILESTONE.md` AT M5g'S ROTATION, BECAUSE
STEP 3 REWRITES THAT FILE AND THEY LIVED NOWHERE ELSE.** Each was measured at
zero occurrences here and one there. `M5f-092` was recovered once already by
`git log -S` archaeology; that is the cost of leaving a rule in the file the
rotation destroys.

1. **A milestone paragraph is RE-TENSED and SCOPED, never left standing as
   current.** When the next milestone's paragraph is added, the previous one is
   bound to its own close — *"still nothing placed an order at M5c's close"* is
   the shape — so a reader cannot mistake a past state for the present one.
   Recovered from `46da8ae` by `git log -S`, and written down here for the first
   time.
2. **A finding ID is `<milestone>-NNN`: three digits, zero-padded.** Not
   letters. M5d needed 90 identifiers and M5c exhausted a 26-letter namespace
   mid-milestone, so the two-character letter extension does not apply. This
   file previously *described* M5d's usage in an annotation and prescribed
   nothing; the prescription lived only in the rewritten file.
3. **A rotation must READ every structural list in this file against the tree**
   (`M5f-091`). A stale *claim* asserts something false and can be searched for;
   a stale **enumeration** stops early and **no phrase finds it**. Measured
   instances: a boot-order list ending at step 10, a subscriber paragraph naming
   subscriber zero only, two architecture trees listing two files under
   `execution/` where there are seven, and a count of an enumeration that
   drifted twice. Grepping cannot substitute; the lists must be read.

**The `PHASE_HISTORY` entry is written LAST, and it COUNTS ITSELF.** A rotation
cannot count itself if it writes the count before the commit that writes it
exists — M5b's entry said "five rotation commits" and six had landed (finding
MM). The fix that suggests itself, *completing the count in the final rotation
commit*, **does not work**: whichever commit writes the count is uncounted by it.

What makes the real fix small is that the **table** was never the problem — it
covers the *numbered* commits, and the rotation commits live in prose beneath it.
So the entry writes N **including itself** and names the last one as **"this
commit"** rather than by SHA, because a commit cannot know its own SHA before it
exists.

**Run the extraction command BEFORE writing that entry.** Its base is `tail -1`
of the last commit table, so the moment the entry lands the base jumps to the
current milestone's last numbered commit and every block the entry compiles falls
out of range. That is NN's third case, and running the extractor first is a
workaround rather than its remedy.

**A count and its list are a COUPLED PAIR (finding WW), and a milestone entry
contains two of them** — the numbered count against the table, and the rotation
count against the rotation list. At M5b the first held and the second drifted.
**Self-reference predicts which side drifts**: not the longer list, not the older
one, but the one whose subject is the rotation writing it.

There is no separate workflow document; these four steps are the procedure, and
they live here because this is the only file loaded into every session. Docs that
must be remembered to be read are how the four drifts found in the M3 audit got
in.

> **"These four steps" now reads FIVE — annotated rather than rewritten, because
> the sentence must change meaning and its digit is a trap.** M5e added the tag
> step above; everything else in the sentence is unchanged and correct.
>
> **The trap, MEASURED rather than assumed: `four steps` occurs four times in
> this file and only ONE of them is the rotation's.** The other three are the
> **gate's** — *"all four steps, in this order"*, *"The four steps, and what each
> reports when green"*, and *"THE FOUR STEPS ARE NOT A LADDER OF INCREASING
> STRICTNESS"*. A substitution by pattern would rewrite three correct statements
> about `scripts/check.py` into false ones, in a file where the gate's step count
> is load-bearing. This is the inverse hazard the count-coupling section names —
> grep the digits, then **edit by context** — firing on a phrase that counts
> nothing the gate reports.
>
> Ruled by the reviewer under delegation, not by the project owner.

### What rotation compiles FROM — a finding lands at its commit, not at rotation

M5b's closing rule, quoted from `docs/PHASE_HISTORY.md`: **"A finding destined for
`PHASE_HISTORY.md` is written there at the commit that produced it — not carried
to rotation. Rotation *compiles*; it must not be a finding's first contact with
disk."**

That entry nearly proved its own point by losing four of its findings. T, CC, EE
and GG were generated in Phase 1 reports, never folded into a commit message, and
therefore existed **only in chat** — one closed window from being irrecoverable.

**The obligation attaches to the two-phase artefacts, and it is written here
rather than left to a prompt.** Every Phase 1 report ends with a findings block,
each finding carrying an **ID** and a **MEASURED / REASONED / UNMEASURED** mark.
Every Phase 2 authorisation names **which finding lands in which commit message**.
A rule that depends on an assistant remembering it is the `phase_5_` shape
described below: build reasoning living outside the repo, invisible to every gate,
grep and review.

The commit message carries the block as the **last section of the body, before any
trailer**, in one of two shapes:

```
Findings: none
```

```
Findings:
- <ID> -- <one line>. <MEASURED | REASONED | UNMEASURED>.
```

> **ANNOTATED AT M5k'S ROTATION: `DOCUMENTED` IS A FOURTH MARK.** Approved by
> the project owner. It is for a claim that rests on the venue's published
> documentation and on nothing this project observed -- the mark Q-C has used
> since it was written, and the one a finding needs when the venue documents a
> rule the tree cannot measure. `M5k-080`'s OCO sibling expiry and Decision 3's
> negative `cummulativeQuoteQty` are the M5k instances. A claim that is partly
> observed and partly documented carries both marks, each on the part it
> covers. The template's line becomes
> `<MEASURED | REASONED | DOCUMENTED | UNMEASURED>`; the three-mark form above
> and the sentence naming three marks are left as written.

**`Findings: none` is mandatory, never an absent section.** An absent section is
indistinguishable from a forgotten one, which is M5b's failure exactly. This is
the same decision already locked for `RiskAssessment.stage` — *required but
nullable, no default, so every construction site says something and an approval
says `None` deliberately* — one notch weaker, because there a validator enforces
it and here nothing does.

**The probe hole, closed explicitly.** A scratchpad probe changes no file and
produces no commit, so *"the commit that produced it"* has no referent — and the
milestones with the most probe-derived findings are exactly the ones where this
matters. **A probe's findings land in the docs commit that records the
measurement, and the Phase 2 authorisation for that probe names that commit in
advance.** Without this clause, probe findings fall through the same hole M5b's
four fell through, and they do it while looking compliant.

**A findings block may be AMENDED only while the commit is unpushed, and only for
a finding that commit itself produced. Push closes the window.** State the reason
with the rule, because the rule is unreadable without it: without the window,
"amend it in later" is available to every commit, and the discipline degrades
back into exactly the deferral it replaced -- a finding written at rotation,
which is what M5b lost four of. A finding some *other* commit produced is not
covered: it is recorded late, in the block of the commit that notices it, naming
the commit that should have carried it. Reaching back for it would make the
precedent the window exists to bound.

**A finding later found WRONG is annotated in a subsequent block, never amended
-- even where the amend window above is open.** The window governs
**completeness**: a finding the commit produced and omitted. It does not govern
**correctness**. State the reason with the rule, because the two look
interchangeable: an amended finding leaves no trace that a finding on disk was
ever wrong, so the next reader learns nothing from it, in a log whose whole value
is recording what was believed and when. JJ at `8b7c688` is the worked example --
its measurement was sound and the inference drawn from it was not.

**An ID is allocated when it is WRITTEN TO DISK.** A finding named only in chat
holds no ID until it lands. The IDs are a flat unnamespaced sequence and nothing
checks uniqueness -- not the template, not the extractor, not the gate -- so two
sessions can spend the same letter on different findings and the collision is
silent, visible only to a reader holding both the chat and the log. When that
happened in M5c the committed `PP` kept its ID and the chat-only one was renamed:
annotate-never-delete applies to IDs too, and the copy on disk is the one with an
identity to protect.

**A RULING ID IS QUALIFIED BY THE PROMPT THAT GAVE IT -- `P33-PIN-1`, NEVER A
BARE `PIN-1`.** The architect's, approved at M5k's rotation. Finding IDs are
namespaced by milestone and checked by `scripts/check_findings.py`; ruling
labels are not namespaced at all, and each prompt restarts them. M5k reused
`PIN-1` for two different rulings -- the name `Position.settlement_hold` and
3b-2a's route to `_sold_unbooked` -- and this file uses a bare `R2` for both
M5h's cost-basis ruling and M5k's hold (`P45-F14`, `M5k-128`). A label that
names two things is a citation nobody can follow. So a ruling is cited by its
prompt-qualified label, by its content, or by the commit that records it --
never by the bare label -- and the labels already written are disambiguated
where they stand rather than renamed.

**From M5d onward an ID names its milestone — `M5d-A`, `M5d-B`, and so on.** The
paragraph above describes the flat sequence, and this supersedes it going
forward rather than correcting it: what was true of the flat scheme stays true of
the findings that used it. The reason is that namespacing *dissolves* the problem
instead of shrinking it — cross-milestone collision becomes **structurally
impossible** rather than a property nothing verifies, which is what finding TT
requires given that nothing checks uniqueness. An ID also becomes
**self-locating**: `M5d-C` says which entry to open.

> **FALSIFIED BY THE TREE, and annotated rather than corrected: M5d used
> `M5d-001`, never `M5d-A`.** Every identifier M5d allocated is three digits and
> zero-padded, running from `M5d-001` up to `M5d-090`. The paragraph above
> describes a scheme this project has never once used.
>
> **The letter scheme's capacity is 26 per milestone, and M5d needed more than
> three times it.** `M5d-090` above is an **identifier, not a count of findings**
> — written as one deliberately, so a later count-sweep does not mistake it for a
> figure to update. How many findings M5d produced is contested and does not
> matter here: the *lowest* defensible reading still exceeds 26 more than
> threefold, so the capacity conclusion holds under every reading of it.
>
> **The switch was forced by the same arithmetic that falsified "M5c finishes on
> the flat sequence"**, which the blockquote further down annotates in full and
> on exactly these grounds — *"a preference asserted as though it were a
> constraint reads exactly like one, and nothing distinguishes them at the point
> of writing."* Twice in two milestones an ID scheme ran out of room, and both
> times it was met by changing the scheme in flight rather than by having counted
> first. The rule that was supposed to prevent the second occurrence is in this
> same section — *"checking remaining capacity is the practice, not that letters
> keep running out"* — and it was not applied to the letter scheme itself.
>
> **Two further passages here are falsified by the same fact, named rather than
> edited.** The blockquote below states *"M5d onward is unchanged at `M5d-A`"*;
> it is not. And *"A namespace extends to two characters when its letters run
> out"* has no application to a digit namespace — `docs/NEXT_MILESTONE.md` says so
> in those words: *"the two-character letter extension does not apply."*
>
> **The digit scheme was never written into this file, and that is the sharper
> half.** Searched `CLAUDE.md`, every file under `docs/`, `README.md` and
> `.gitmessage` for *three digits* and *zero-padded*: **two hits, both in
> `docs/NEXT_MILESTONE.md`, and both about M5e.** M5d's identifiers were
> therefore allocated under a convention **no document in the tree ever stated**,
> while the authority prescribed a different one — and the single place the
> convention is now written is the one file rewritten at every rotation. That is
> the `phase_5_` shape moved one step inside the repository: not outside it, but
> in the document guaranteed not to survive the next milestone.
>
> Ruled by the reviewer under delegation, not by the project owner.

**M5c finishes on the flat sequence**, deliberately. Splitting one milestone's
entry across two schemes costs more than it saves, and the scheme changing at a
milestone boundary is legible in a way that changing mid-entry would not be. **The
flat IDs `JJ` through `ZZ` keep their identity permanently** — annotate-never-delete
applies to IDs, they are on disk, and later blocks already reference them by
name.

> **FALSIFIED BY EXHAUSTION one commit later, and annotated rather than
> rewritten, because the decision was made and then broken by arithmetic nobody
> ran.** `ZZ` was the last flat ID. M5c's next findings — the duplicate
> order-list probe's — had nowhere to go, so *"M5c finishes on the flat
> sequence"* was unsatisfiable from the moment it was written.
>
> **The remainder of M5c uses `M5c-A`, `M5c-B`, and so on.** M5d onward is
> unchanged at `M5d-A`. `JJ` through `ZZ` still keep their identity permanently —
> that half is untouched.
>
> **Why it failed is the part worth carrying: "do not split a milestone across
> two schemes" was a PREFERENCE, not a constraint, and it was stated without
> checking the remaining capacity.** A preference asserted as though it were a
> constraint reads exactly like one, and nothing distinguishes them at the point
> of writing. This is ZZ's class — a claim whose instrument was never run — one
> level up: ZZ was a number verified against the wrong instrument, this was a
> capacity never measured at all.
>
> **A probe's findings do NOT open the next milestone's namespace.** They belong
> to the milestone that produced them. Filing them under `M5d-` because they
> concern M5d's subject matter would make the ID name the wrong entry, and
> self-location — the property that justified namespacing in the first place — is
> the whole of what would be lost.

**A namespace extends to two characters when its letters run out: `…-Z`, then
`…-AA`, `…-AB`, and so on, in the SAME namespace.** State the ordering
explicitly, because it is obvious only to a reader who already knows it: **`Z`
precedes `AA`**, exactly as a spreadsheet column does, not the string ordering
that would put `AA` first.

Two alternatives were rejected, and the reasons are the instructive part. **A
second namespace** (`M5c2-`) invents a milestone that does not exist and destroys
**self-location** — the one property that justified namespacing at all, since
`M5c2-B` names no entry a reader can open. **Folding the remaining work into
fewer commits** lets the ID scheme dictate the **commit grain**, which is
backwards: the grain is a decision about reviewability, and an identifier is
bookkeeping that must bend to it rather than the reverse.

**A sequence was exhausted by counting twice in one milestone, and the second
time it was caught before the last ID was spent.** The flat sequence ran out at
`ZZ` and was discovered *at* exhaustion, with a ruling already written that could
not be satisfied. The `M5c-` namespace was measured at 22 of 26 used **while
three commits remained**, and the shortfall was raised then rather than on
contact. That difference is the whole value of the earlier lesson, and it is
recorded here so the next reader sees that checking remaining capacity is the
practice, not that letters keep running out.

**CITE A DOCUMENT BY CONTENT, NEVER BY LINE NUMBER — and note what makes this
more than tidiness: annotating a document is precisely what invalidates its line
numbers.** So the act this project performs most often on its contracts is the
act that rots every citation into them, and a rotation that annotates several
sections invalidates its own brief as it goes.

Measured three times at M5d, each a citation that had drifted before it was
used: `M5_NUMBERS.md:433` for a row at `:434`, Q-C `:101`/`:118` for labels at
`:102`/`:116`, and Q-C `:592` for a sentence moved to `:618` **by this
milestone's own earlier commit**. Grep the sentence; a line number is a proxy
for it, and the cheapest instrument is the direct one.

It shares its shape with the rule immediately below — a number and a position
are both proxies, and both go stale silently while continuing to look precise.

**A verification baseline states its INSTRUMENT, not only its number.** The same
concern one level down: `grep -c` counts matching **lines**, while a count of
**occurrences** is a different quantity — in this file today the two differ by
**8**. Quoting one and verifying against the other manufactures a delta that
nothing added. That is finding ZZ, and it was caught only because the baseline
happened to be taken twice; re-deriving a number is not sufficient when the
instrument itself can silently change.

**AN INSTRUMENT IS EVIDENCE ONLY FOR THE INSTANT IT READS, AS WELL AS FOR THE
PROPERTY IT READS.** A present-tense read is not evidence about a past census,
and the two failures compose: a command can read the right property at the wrong
moment and return a number that is correct about today and silent about the
question actually asked.

**Neither half of that was written down here before M5j**, and the property half
had been carried in session prose for several milestones as though it were a
committed rule. It was not; a search of this file, `README.md` and `docs/`
returned nothing. This paragraph is where both halves first land.

`M5j-018` is the worked instance. A bullet in `docs/RUN_LEDGER.md` records a
blind spot in a venue read taken at a stated instant. A `get_balances` read
taken now measures `locked` **now**, and nothing in this tree preserved the
per-asset `locked` column as it stood at the recorded moment — so that case is
**UNMEASURABLE IN RETROSPECT** rather than merely unmeasured.

**The distinction decides what to do about it, which is why it is worth a
name.** An unmeasured case is one derivation away from closure and is worth
scheduling. An unmeasurable one is closed to measurement altogether and stays
open as the honest record of that. Treating the second as the first produces a
task that can never be completed and a reader who assumes it merely has not been.

**The test: ask what the instrument would return if run again tomorrow, and
whether that answers the question actually asked.** Where the question names a
past instant and the instrument reads the present, the answer is no, however
exact the number.

**A CAPTURE-BOUND CLAIM CARRIES ITS DIGEST INLINE, IN THE SENTENCE.** This is
the operational form of the rule immediately above: an instrument is evidence
for the instant it read, so a claim derived from a capture is a claim about
those bytes and about no others. Writing the digest beside the claim is what
lets a later reader tell a superseded observation from a false one.

**The worked instance is a sentence in this file, and it went stale in three
days.** An M5j annotation read *"**No take-profit has ever filled** — still
true, zero `leg TP` fill clauses"*. It was true of the capture it was derived
from and is false of the next one. Nothing in the sentence said which — *"still
true"* names no bytes — so a reader meeting it after 2026-09-18 had no way to
see that it was a past observation rather than a present claim. The sibling
sentences in the same block that DID name their capture aged into the record
visibly; that one simply became wrong.

**A header is not enough, and that is the narrow point.** Putting the digest at
the top of a section leaves every figure beneath it unattributed the moment it
is quoted elsewhere — and figures are quoted elsewhere, which is how a count
arrives in a second document with no instrument attached. The digest belongs in
the sentence that makes the claim, not merely in the document that holds it.

**`venue_time` IS THE VENUE ORDER RECORD'S LIFECYCLE TIMESTAMP, AND IT IS
NEITHER OF THE TWO THINGS ITS NAME SUGGESTS.** Ruled at R3. `_exit_fill` in
`execution/reconciliation.py` assigns `venue_time=order.created_at`, and
`to_order` in `exchange/models.py` derives that as
`_first_ms(raw, "transactTime", "time", "updateTime")` — the first of those
keys the venue's own payload carries.

**It is NOT a client-side clock.** Every key it reads is supplied by the venue;
nothing local contributes, so it is not a receipt or dispatch instant measured
by this process.

**And it is NOT the matching-engine execution time.** That figure lives in
`myTrades.time` and does not cross this port at all. On a point-query response
for a resting protective leg there is no `transactTime`, so what survives is
`time` — the order's CREATION timestamp.

**The falsifying arithmetic needs no appeal to the code, which is why it is
worth keeping.** On 2026-09-18 a booking line carried
`venue_time=2026-09-18T13:29:00.594000+00:00` while this repository's own
placement line for the same order list is stamped `13:29:02Z`. The value
**precedes the placement by 1.4 seconds**, and a fill cannot precede the
placement that created the order. A 1h52m "detection gap" was asserted from that
field and disproved by a subtraction in the same two lines: the true detection
window was 119 seconds.

**The field is persisted**, so anything computing a holding period, a detection
latency or a fill-time ordering from it is wrong by the position's whole
lifetime. **The rename and the true fill time are scoped to the accounting
milestone**, with the port widening `M5j-012` describes.

> **"PERSISTED" MEANS DURABLE EXECUTION LOGGING, NOT `data/state.json` --
> ruled by the project owner.** MEASURED: `venue_time` occurs nowhere under
> `src/trading_bot/persistence/`; it reached durable storage only as a field
> of the `exit_booked` line. The paragraph's consequence stands on that
> reading: every captured log keeps the misleading value. **And the rename
> has landed**: the field is `ExitFill.order_created_at`, and the booking
> line carries `order_created_at` and `filled_at` -- the latest
> `myTrades.time` among the order's fills -- where it carried `venue_time`.

**ARGUE A SILENCE FROM PRESENCE, NOT FROM ABSENCE.** *"I searched and found
nothing"* is the weakest evidence this project produces, because it is returned
identically by a true absence, a wrong pattern, a rotated file and an instrument
that never ran. Where a claim rests on nothing having happened, find a POSITIVE
record that brackets the interval.

`M5j-019` is the worked instance. The claim was that no log line covers the
moment an order list went terminal. Stated as an absence it is unfalsifiable and
weak. Stated from presence it is neither: the last record carrying `pid=23348`
is at `2026-09-17T10:03:55Z`, the first carrying `pid=7296` is at `10:15:46Z`,
and **no record between them carries any pid at all**, so the interval is
bracketed by two positive observations and the event falls inside it.

**That distinguishes "nothing ran" from "something ran and did not log", which
an absence of matching lines cannot.** The upgrade is usually cheap: a process
identifier, a sequence number, a heartbeat — any field whose PRESENCE on both
sides of a gap converts a failure to match into a measurement.

**VERIFY THE TARGET IS PRESENT, BY CONTENT, BEFORE ANNOTATING — a duplicate
annotation is PERMANENT.** The pair to *"cite a document by content"* two rules
above: that one says how to *find* the sentence, this one says what to do before
*writing* beside it. Placed here rather than between them because that rule and
the next reference each other by position, and breaking a pointer while landing a
rule about broken pointers is not the joke to make.

**Permanence is the whole of the argument, and it is asymmetric with the
neighbouring failure.** A stale line number costs a re-grep: you notice, you
re-cite, nothing is left behind. A second annotation of a section already
annotated cannot be taken back, because **annotate-never-delete forbids removing
it** — so the tree keeps two blocks saying the same thing, and every later reader
must work out whether the duplication means two findings or one mistake. The
cheap error is recoverable and the expensive one is not, which is why this rule
asks for a check rather than care.

**Restored at M5e from finding `M5d-085`, whose original declaration is
unrecoverable.** `M5d-085` was cited as settled authority in two M5d rotation
commit bodies — *"both were verified present by content first, because a
duplicate annotation is permanent"* — and was declared in **no** `Findings:`
block and nowhere in the tree; both citing commits carry `Findings: none`. The
amend window is closed (`git rev-list --left-right --count @{u}...HEAD` reads
`0	0`), so it cannot be added retrospectively. **The quoted clause above is all
that survived; the paragraph beneath it is reasoning added at M5e and is not
M5d's** — said plainly so a later reader does not credit the argument to a
finding that never stated it.

Ruled by the reviewer under delegation, not by the project owner.

**A SEARCH FOR A SENTENCE A CHANGE MAY FALSIFY TOLERATES EMPHASIS AND LINE
BREAKS -- AND DOES NOT STRIP `_`.** Approved by the project owner at M5k's
rotation. A literal phrase finds a sentence only as it happens to be wrapped and
marked up, so the search allows `*` and backticks between words and any run of
whitespace, newlines included, where the phrase has a space. Earned by
`M5k-089`: a line break after "every" and the emphasis on "*any*" hid a false
docstring from both `M5k-088`'s search and the literal pattern that followed
it; a widened pattern found it.

**`_` is not emphasis for this purpose, and the tolerant search must not strip
it.** It joins identifiers: stripped, `POSITION_STALE` becomes `POSITIONSTALE`,
and a search for the identifier matches nothing. MEASURED at `6ef5aac`: the first
tolerant search for sentences saying `POSITION_STALE` had not fired stripped
`_` and returned no hit at all, over a file known to hold three. An empty result
from a search that should have hits is the signal, and it is the same shape as
a survey that kills nothing.

**An authorisation states its precondition as a CHECK TO RUN FIRST, not as an
instruction to whoever pastes it.** Three M5c findings share one shape -- MM, NN
and RR -- a premise asserted in prose that nothing verifies; the third was an
authorisation premised on work that had not in fact happened. A precondition
written as a sentence is read by the party who already believes it. Written as a
command it is read by the party who can falsify it.

**This is a DISCIPLINE attached to the Phase 1 / Phase 2 artefacts, not an
enforced check. Nothing fails when it is skipped.** `.gitmessage` at the
repository root pre-fills the block and is a **convenience, not enforcement**: it
applies only to commits written through the editor, never to `git commit -m` or
`-F`, and it does nothing until someone runs `git config commit.template
.gitmessage`, which is per-machine config rather than tracked state.

**Do not read this section's LENGTH as enforcement.** It is accumulating
conditions -- the mandatory `none`, the probe hole, the amend window, the ID
rule, the precondition rule -- and NOT ONE OF THEM CAN FAIL. Each is held up by
whoever is reading it, and the only thing that ever reports is a person
noticing. A longer rule is not a stronger one; the growth of this section is
evidence about how much is being asked of the discipline, not evidence that
anything has begun checking it.

A `commit-msg` hook was **rejected**, and not for being unavailable. It enforces
the block's *shape* and never its *truth* — `Findings: none` on a commit that
produced four is invisible to it. Its installation is local config too
(`core.hooksPath`), `--no-verify` bypasses it, a probe gives it no referent, and a
hook that aborts a commit produces a commit its author believes landed and did
not. That last failure is worse than the one it prevents.

**Rotation reads the blocks with one command.** Its base is the previous
milestone's closing SHA — the last row of that milestone's commit table in
`docs/PHASE_HISTORY.md` — **looked up, never hardcoded here**, because a SHA
written into this file is a count site by another name and would go stale the way
the documented counts do:

```bash
git log "$(sed -n 's/^| [0-9]* | `\([0-9a-f]*\)`.*/\1/p' docs/PHASE_HISTORY.md | tail -1)..HEAD" --format='@@@%h %s%n%b' | awk '/^@@@/{h=substr($0,4);p=0;next} /^Findings:/{print "";print h;p=1} p'
```

It prints nothing when no commit in the range carries a block. That is the state
every range was in before this rule, so an empty result means "not looked" as
readily as "no findings" — read it against `git log --oneline` over the same
range rather than alone.

> **SUPERSEDED at M5e — the anchor moves to a TAG, and a second check joins it.
> Annotated rather than rewritten, because the reasoning above is sound and only
> its instrument was unsatisfiable.**
>
> **What SURVIVED, and it is most of it.** The base must be *looked up* rather
> than hardcoded here — *"a SHA written into this file is a count site by another
> name"* is exactly right and is why the fix is a ref rather than a literal. The
> awk shape is unchanged. And the warning that an empty result means "not looked"
> as readily as "no findings" still holds for the new command.
>
> **What FAILED: the lookup could never return the commit the sentence names.**
> It asks for *"the previous milestone's closing SHA — the last row of that
> milestone's commit table"*, and those are two different commits **by
> construction** — a commit cannot write its own SHA into its own table, which
> this file already states one section below in the `PHASE_HISTORY` rule. So the
> last row necessarily *precedes* the closing commit. MEASURED: `6502acf` against
> M5c's closing `e2ecb80`, **5 commits apart**; `237256b` against M5d's `2378199`,
> **8 apart**. Run as written after M5d's table landed, the command reached **8 of
> that milestone's 19 commits and 1 of its 85 declared blocks**.
>
> **The base is now a TAG applied at milestone close**, named `milestone/<name>`:
>
> ```bash
> git log "milestone/M5d..HEAD" --format='@@@%h %s%n%b' | awk '/^@@@/{h=substr($0,4);p=0;next} /^Findings:[[:space:]]*$|^Findings: none[[:space:]]*$/{print "";print h;p=1} p'
> ```
>
> **BASH ONLY — it is `awk`, and it is a DISPLAY command whose output a human
> reads.** It produces no verdict and counts nothing; everything countable is
> the second check's. That is why it is not worth porting.
>
> **THE ANCHOR IS EXACT, AND BOTH HALVES ARE MANDATORY.** It read
> `/^Findings:/` until M5h, which matched any body line beginning with that
> token — **a WRAPPED PROSE SENTENCE included.** MEASURED: over M5g the loose
> anchor found 22 headers across 21 commits, because a line break in `c304b5d`
> put the word at column 0, and eighteen lines of ordinary prose printed as a
> findings block. Anchoring `^Findings:$` alone would be worse than the defect
> it fixes: it would silently drop all **13** `Findings: none` blocks in
> history. The trailing `[[:space:]]*` costs nothing — MEASURED byte-identical
> to a strict anchor on all four ranges, 850/1213/1067/657 lines, with
> declaration counts unmoved at 97/106/144/75 — and it removes a LATENT SILENT
> failure: a real header carrying trailing whitespace would otherwise match
> nothing, and the entire block would vanish with no sign that it had.
>
> **THE REASON TO RECORD IS THE FAILURE MODE, NOT THE CONVENIENCE.** An unknown
> ref is fatal — MEASURED: `fatal: ambiguous argument 'milestone/M5x..HEAD':
> unknown revision or path not in the working tree`, **exit 128, no output**.
> The table lookup fails the other way: it returns a *well-formed subset* that
> nothing signals distrust of, which is strictly worse than the empty result the
> paragraph above warns about. A procedure that cannot be run wrong is worth more
> than one that is convenient to run right.
>
> **A tag is a REF, not a commit.** It is carried by no commit, `git push` does
> not carry it, and `git push origin milestone/<name>` is a separate act that
> must not be forgotten at rotation. A clone without the tag cannot run the
> procedure at all — which is the hard failure above, working as intended.
>
> **A SECOND CHECK, because no anchor could ever have provided it.** The command
> above PRINTS; it counts nothing. It cannot tell you a finding was cited and
> never declared, and it cannot tell you a namespace carries a gap, a duplicate,
> or a commit with no block at all. **Until M5h nothing could** — and
> `docs/NEXT_MILESTONE.md` nonetheless asserted of M5g *"144 declarations, 144
> unique … no gap and no duplicate"*, four quantities no documented command
> produced. This is the command that produces them:
>
> ```powershell
> function Check-Findings($R, $MS) {
>   $P = "$MS-\d{3}"
>   $cited = @((git --no-pager log $R --format='%B' | Select-String -Pattern $P -AllMatches).Matches.Value | Sort-Object -Unique)
>   $decl  = @(git --no-pager log $R --format='%b' | ForEach-Object { if ($_ -match "^- ($MS-\d{3}) -- ") { $Matches[1] } })
>   $uniq  = @($decl | Sort-Object -Unique)
>   $dupes = @($decl | Group-Object | Where-Object Count -gt 1 | ForEach-Object { $_.Name })
>   $nums  = @($uniq | ForEach-Object { [int]$_.Substring($_.Length - 3) } | Sort-Object)
>   if ($nums.Count -gt 0) { $gaps = @(1..$nums[-1] | Where-Object { $nums -notcontains $_ }) } else { $gaps = @() }
>   $undecl = @($cited | Where-Object { $uniq -notcontains $_ })
>   $blockless = @()
>   foreach ($c in (git --no-pager rev-list $R)) {
>     $b = git --no-pager log -1 --format='%b' $c
>     if (-not ($b | Select-String -Pattern '^Findings:\s*$|^Findings: none\s*$' -Quiet)) { $blockless += (git --no-pager log -1 --format='%h' $c) }
>   }
>   "$MS declared=$($decl.Count) distinct=$($uniq.Count) dupes=[$($dupes -join ',')] gaps=[$($gaps -join ',')] cited-not-declared=[$($undecl -join ',')] blockless=[$($blockless -join ',')]"
> }
> Check-Findings "milestone/M5g..HEAD" "M5h"
> ```
>
> **POWERSHELL — AND THE CHECK IT REPLACES COULD NOT BE RUN HERE AT ALL.** That
> one used `<(...)` twice, and PowerShell rejects process substitution at the
> PARSER, before anything executes: `The '<' operator is reserved for future
> use.` MEASURED. It ran only under Git Bash, and no sentence in this file ever
> said so — which is how a documented procedure comes to be unrunnable on the
> machine the work happens on.
>
> **What it produces**, per range and in one line: the declaration-line count,
> the distinct-id count — *the two differing IS the duplicate* — every
> duplicated id, every gap in `001..max`, every id cited in a commit body and
> never declared, and every commit carrying no block.
>
> **MEASURED against three known answers.** It returns `M5d-085` and `M5d-088`
> for M5d, exactly as the check it replaces did. It returns
> `dupes=[M5e-054]` for the known-defective M5e range, so the negative control
> still fails. And it found `gaps=[85,86,87,88,89]` in M5d — **three of them,
> `M5d-086`, `M5d-087` and `M5d-089`, previously unknown**, with `M5d-087` and
> `M5d-089` appearing NOWHERE in the repository, in no commit message and no
> tracked file. Both older checks were blind to them by construction.
>
> **The "declared" side is a DECLARATION LINE, not merely "inside a block".** An
> id mentioned in another finding's prose no longer counts as declared. MEASURED
> free: the two definitions agree on every range — 85/85, 96/96, 106/106,
> 144/144, 75/75 — so the tightening closes a hole nobody has yet fallen into.
>
> **What it does NOT catch, stated so it is not mistaken for complete.** An ID
> living only in a *document* body and never in a commit message — `M5d-086` is
> the worked example, and every source here is a commit message. A declaration
> whose TEXT is wrong. A wrongly-marked `MEASURED` / `REASONED` / `UNMEASURED`.
> And a namespace that simply STOPS SHORT: ids are checked against the maximum
> *declared*, so a milestone that allocated 90 and declared 1..85 leaves no gap
> to find. Closing any of those needs a third source, which is not written here.
>
> Ruled by the reviewer under delegation, not by the project owner.

**The Claude.ai Project knowledge is a fourth drift surface, and nothing audits
it.** It is outside the repo, so no gate, grep or review touches it —
`MILESTONE_WORKFLOW.md` was referenced there for months while existing nowhere in
the tree. **This file is the authority.** Project knowledge should *point at* it,
not restate it; anything restated there will eventually contradict the code, and
the contradiction will be invisible from inside the repo.

**Second instance, and it is worse than the first: `phase_5_`.** It was four
milestones stale — announcing "Next: M4a" and reporting `pytest 569` — and it was
the **first artefact each session read**, so every session began from a wrong
milestone and a wrong count. No gate, grep or review in this project could see
it; it was found only because a rotation went looking for the artefact by name
and discovered it was not in the tree at all. Deleted from project knowledge at
M5b's rotation.

Two instances is the point. `MILESTONE_WORKFLOW.md` was a *dangling pointer* —
harmless if never followed. `phase_5_` was **stale content presented as current**,
which is the failure mode that actually misleads, and the one this surface will
keep producing as long as anything is restated there.

**A FIFTH DRIFT SURFACE, AND IT IS INSIDE THE REPOSITORY: NOTHING NOTICES THAT
A RUN HAPPENED.** `logs/trading_bot.log` is gitignored, the bot writes nowhere
else, and a run's findings reach disk only if somebody chooses to look. At M5g
**two supervised runs happened between sessions and no report in the milestone
knew of them** — one of which took the project's first complete trade and its
first realised loss. They were found only because a rotation step enumerated the
log's pids and got three where it expected one, and the rotation would otherwise
have sealed them out of the milestone entirely.

This is worse than the four surfaces above in one specific way: those hold
**stale claims**, which a reader can at least disagree with. This one holds
**no claim at all** — the evidence exists, in a file no gate, grep or review
reads, and the failure is silence rather than error. The log also rotates
(`backup_count: 5`), so a longer deployment discards old runs and any check
would then report clean because the evidence is gone.

**No mechanism is proposed here; that is the project owner's.** What is recorded
is the gap, its two instances, and the shape of the thing that found them —
comparing the log's distinct pids against the pids named in committed findings
blocks.

> **ANNOTATED at M5j: that instrument was run, and `docs/RUN_LEDGER.md` is
> where its output lives.** It found 47 distinct pids in a frozen capture, **33
> of them named nowhere in git history**, and the last commit to enumerate a run
> by pid covers one that began 2026-09-01 — so the practice this paragraph
> describes existed, worked, and stopped.
>
> **A SIXTH SURFACE, MEASURED AT M5j AND WORSE THAN THIS ONE.** This paragraph
> assumes the bot is the only writer. On 2026-09-17 an order list was cancelled
> and its base sold by orders this bot did not place, in a window holding **zero
> log lines** — and the silence is a property of the tree rather than an
> accident: `cancel_testnet_order_list.py`, `clear_testnet_holdings.py` and
> `check_testnet.py` each carry **zero** `setup_logging` occurrences, so none of
> them can write to `logs/trading_bot.log` at all. **The account is not a closed
> system, and the log is a record of what the BOT did rather than of what
> HAPPENED.** Who ran what is recorded nowhere in this tree.

---

## Standing authorities for commits

**MOVED HERE AT M5L P98 (R1 OF THE CLOSING ROTATION), BY THE PROJECT OWNER'S
RULING, FROM `docs/NEXT_MILESTONE.md`, WHERE IT LIVED FROM P78b.** That file is
rewritten by every rotation's step 3, and its own closing note says that a rule
moved into it is lost at the next one: the owner's script-edit rule was recorded
there at P94 and `M5l-244` named the risk. Rules live in this file. What follows is
the body of that section **verbatim, bar its heading**: the owner's rulings, each
quoted, and the records of how each came to be written down. Nothing in it is
reworded.

> **ANNOTATED AT M5m P99: THE TABLE'S LAST ROW AND THE LAST PARAGRAPH OF THIS
> SECTION ARE NOT PART OF THE MOVED BODY.** *"What follows is the body of that
> section verbatim"* is true of what P98 moved and of nothing added since. The
> venue-outage row and its paragraph were added by the owner's ruling at M5m P99,
> amendment 2, and each later authority takes its row the same way.

| Authority | Ruled by the owner at | Recorded in (committer date, UTC) |
|---|---|---|
| The standing docstring authority, with its `ast.dump` check | M5l P78b | `4b57f34`, 2026-09-28T19:06:45Z |
| The annotation authority, with the pre-existing-false-text rule | the owner's standing ruling from P68 | `989edfc`, 2026-09-30T05:56:05Z (P79, C30) |
| `docs/QB_ESCALATION.md` and `docs/QC_PROTECTIVE_ORDERS.md` join its file list | M5l P81, amendment 3 | `5a2307c`, 2026-09-30T20:20:15Z |
| The ruled-overturn authority | M5l P81 | `5a2307c`, 2026-09-30T20:20:15Z |
| The S6 standing rule, and the row P82 superseded | M5l P82 | `fa06d77`, 2026-09-30T20:51:04Z |
| A prompt's list of files to write never narrows the standing authority | M5l P88 | `5709b04`, 2026-10-02T12:25:33Z (C39) |
| The script-edit rule | M5l P94 | `b430ea4`, 2026-10-03T18:17:22Z |
| The venue-outage clause | M5m P99, amendment 2 | the commit whose subject begins `docs(claude): the venue-outage clause`, 2026-10-07 |

The date of a ruling is not the date of its recording: the owner states each in a
prompt, and the commit that quotes it follows. The right-hand column is what the
tree can show (`git log -S`, the first commit containing the ruling's text).

**This section is not locked-decision text.** It defines what a commit may annotate
without asking, so it changes only by the owner's ruling, and it is the authority
for which text a commit may annotate or correct in place.

**The standing docstring authority, ruled by the project owner at M5l P78b,
verbatim:**

> "STANDING DOCSTRING AUTHORITY, owner's ruling at M5l P78b, for this and every
> later commit:
> - A commit may correct or annotate docstring and comment text that it makes
>   false in any src/ file. It may not change code.
> - Verify it per such file: ast.dump of the module with every docstring removed
>   is identical before and after, and every changed line outside a docstring is
>   a comment line.
> - Report each verification.
> - Record the ruling verbatim in NEXT_MILESTONE beside the annotation
>   authority, in this commit."

**The annotation authority it was to sit beside is recorded nowhere in the
tree (`M5l-116`).** MEASURED at P78b: no document, and no commit message, has
ever contained the phrase. It has lived only in the owner's prompts, which is
the shape this project has recorded several times, of a rule held outside the
repository. As the prompts state it (P70 and P71, reported here, not quoted),
it covers `README.md`, `docs/NEXT_MILESTONE.md`, `docs/M5_NUMBERS.md`,
`docs/RUN_LEDGER.md`, and `CLAUDE.md` except its locked-decision text, with
per-prompt extensions for named `src/` docstrings and `config.yaml` comment
lines. The standing docstring authority above widens it for `src/` docstrings
and comments; it does not touch the documents' half.

**The annotation authority, recorded by the project owner at M5l P79 (C30),
verbatim:**

> "ANNOTATION AUTHORITY (owner's standing ruling, stated in prompts from M5l
> P68, recorded at P79): every commit annotates, in place and with no
> deletions, any text it makes false in README.md, docs/NEXT_MILESTONE.md,
> docs/M5_NUMBERS.md, docs/RUN_LEDGER.md, and CLAUDE.md except its
> locked-decision text; it greps for such text before committing and lists
> each annotation. PRE-EXISTING FALSE TEXT (owner's standing ruling, P68): text
> a commit did not make false is reported and declared, and does not halt."

> **ANNOTATED AT M5l P79 (C30): *"The annotation authority it was to sit beside
> is recorded nowhere in the tree"* IS NO LONGER TRUE.** The ruling is quoted
> immediately above. One detail of the reported paragraph differs from it: the
> owner dates the ruling to P68, where the paragraph cited it from *"P70 and
> P71"*. **What survives:**
> `M5l-116` as a record of what P78b measured, and the last sentence -- the
> standing docstring authority widens this one for `src/` docstrings and
> comments and does not touch the documents' half.

**WIDENED BY THE PROJECT OWNER AT M5l P81 (amendment 3), standing:**
`docs/QB_ESCALATION.md` and `docs/QC_PROTECTIVE_ORDERS.md` join the
annotation authority's file list, for this and every later commit. First used
at C32a, which annotates QB site 2 and its summary row and QC §5b
(`M5l-131`). `CLAUDE.md`'s locked-decision text stays excluded; C32a's one
annotation there, on pre-existing base holdings, was authorised for that
sentence alone, because the owner accepted P77 S6's text for it at P78.

**The ruled-overturn authority, ruled by the project owner at M5l P81,
verbatim:**

> "An existing assertion may change only when it encodes behaviour that a
> ruling named in the prompt explicitly overturns. The report lists each such
> change with the old assertion quoted, the new one, and the ruling; the test
> keeps its subject; and the mutation survey still kills through it. Any other
> broken assertion halts, as before."

First used at C32a, where the owner named Q3(a) as overturning the
first-candle resolution of restored placements, and five tests in
`tests/unit/test_modes.py` changed under it (`M5l-127`).

**The S6 standing rule, ruled by the project owner at M5l P82, verbatim:**

> "Any CLAUDE.md locked-decision sentence listed in P77 S6, accepted at P78 as
> adjusted for Q5(b), may be annotated with its accepted text in the commit
> that makes it false. No other locked text is authorised."

First used at C32b-1, on the R2 hold bullet's quoted ruling (`M5l-132`).

**THIS ROW OF P77 S6 IS SUPERSEDED BY THE OWNER AT P82.** The five-bar
retention bullet's S6 text, *"After a restart the `Position` is restored, so
Site B resolves a restored close and books it if its settlement reads. The
count still resets (R2)."*, does not describe the final design: Site B does
not book a restored close, because boot books or holds a close whose sell
filled and removes its record. The owner's amendment 2 substituted, and C32b-3
annotated `CLAUDE.md` with, this text: *"After a restart the boot reads the
close's sell beside the position's record. A filled sell is booked ledger-only
at boot, or held (Q5(b)), and the close record is removed, so no restored
close enters the count. The count is still in memory only and resets at a
restart. A close with no position record beside it is still released on its
first candle."* The other S6 rows are unchanged.

**A PROMPT'S FILE LIST DOES NOT NARROW THE STANDING AUTHORITY, ruled by the
project owner at M5l P88 and recorded in C39, verbatim:**

> "A prompt's list of files to write never narrows the standing authority."

It was needed at P87, whose prompt named three files to write while the
annotation authority covers README.md as well: the README text P87's ruling
made false was reported (`M5l-175`) rather than annotated, and C39 annotates
it.

**A SOURCE EDIT MADE BY SCRIPT IS ASSERTED, LF-SAFE AND REPORTED -- a standing
rule of the project owner at M5l P94, verbatim:**

> "A source edit made by script must assert exactly one match per site, write
> with newline='' so LF is preserved, and be reported as a script edit."

Earned by `M5g-046` (a heredoc script wrote CRLF into two LF-pinned fixtures and
`git diff` hid it). It has since worked once: at P94 a script's second
replacement asserted a match count of two -- its own first replacement had
created the second match -- and wrote nothing, so the file was left as it was.
First reported under the rule at C50, whose commit message carries the report.
It binds edits to `src/`, `tests/`, `scripts/` and the documents alike.

**A VENUE OUTAGE THAT FAILS ONLY THE CREDENTIAL-GATED INTEGRATION TESTS IS WAITED
OUT, NOT WORKED AROUND -- a standing rule of the project owner at M5m P99
(amendment 2), verbatim:**

> "When the gate's only failures are credential-gated integration tests, and a
> keyless ping to the venue returns a non-2xx status, the gate is re-run once the
> ping answers 200. If the outage outlasts the session, a commit that touches no
> venue code may proceed when every other figure matches its prediction, with the
> failures, the ping's status and its timestamp recorded verbatim in the commit
> message."

Earned by M5m's P99, whose first halt was this state. MEASURED on 2026-10-07: the
credentialed gate read three failures with 2145 tests passed and one skipped, the
three failures being the three `skipif(not HAS_CREDENTIALS)` integration tests, each on
`GET https://testnet.binance.vision/api/v3/ping` answering `502 Bad Gateway` from
CloudFront (the response dated `Wed, 07 Oct 2026 05:32:11 GMT`); a keyless GET of the
same URL answered `502` at `2026-10-07T05:46:38Z`. The gate section above already
says a lone failure in a full run is suspect-integration and that its output varies
with network state; this rule says what to do about it, and **it permits no other
failure**: a unit test that fails alongside the three is not covered, and neither is
a commit that touches venue code.

---

## Current state

Phases 1–4 complete. Phase 5 M1 (position sizing), M2 (protective exit rules) and
M3 (risk manager + `Portfolio`) complete, followed by a **pre-M4 hardening pass**
(see `docs/PHASE_HISTORY.md`) that moved the quality gate into
`scripts/check.py`, pinned every direct dependency, deleted six unused ones, made
`extra=` fields reach the text log sink, and closed the last three
convention-only guards — `Position` assignment, config immutability, and
`Signal.metadata`.

**M4a is complete: the decision path is wired.** `engine/modes.py` — a
docstring-only stub since Phase 1 — is now the composition root.
`live_system(settings)` is an `@asynccontextmanager` that builds the REST
client, primes a `PairContext` per distinct symbol, seeds a `Portfolio` from
`get_balances()`, then the provider, engine, `RiskManager` and `IntentLogger`,
registers **one** signal handler, and tears the whole thing down in three nested
scopes. `main.py` drives it with `async with`; that is the only production call
site. **Five** conditions refuse the boot before any socket exists — a duplicate
symbol, an unprimeable symbol, a missing quote asset, a mode with no composition
root, and an empty enabled-pair set.

The five are **not homogeneous**, which is what got the count written as four:
four raise `ConfigError` inside `engine/modes.py`, while the unprimeable symbol
**propagates** out of `client.get_symbol_info` and is documented only on
`_prime_pairs`. Counting the `raise ConfigError` sites therefore finds four and
misses the one that is not a refusal this file writes.

> **ANNOTATED AT M5l P82 (C32b-1, `M5l-136`): "Five conditions refuse the
> boot" IS NO LONGER THE COUNT, and C32a left it standing.** Later milestones
> added the corrupt-store refusal and V2's every-pair-excluded refusal, and
> C32a added P-3k's: a stored position record on a pair not enabled (R5), a
> failed order-list or leg read while records await resolution (Q6(a)), and
> every record the boot classifier refuses. **What survives:** each still
> refuses before any socket exists, and the paragraph above's point -- that
> counting `raise ConfigError` sites misses a refusal that propagates -- is
> unchanged.

**Nothing placed an order at M4a's close.** `IntentLogger` was the terminal
collaborator and it
logs: three events (`risk_refused`, `intent_dispatched`, `collaborator_failed`)
with a fixed field set each, absent fields absent rather than null. It is
deliberately not called `Executor` and not in `execution/` — claiming that stub
would make the stub inventory lie.

**M4b is complete: the stage moved into the domain.** `RefusalStage` now lives
in `core/enums.py` beside `RiskRule` — the direction was forced, since `engine/`
imports `risk/` and so `risk/` cannot import `engine/`. `RiskManager.evaluate`
sets `RiskAssessment.stage` at each of the twelve construction sites, and
`modes._refusal_stage` — which re-derived `evaluate`'s control flow in a second
file to label the log line — is deleted. `UNCLASSIFIED` left with it.
`RiskAssessment` itself did **not** move; that collided with the port question,
which Q-C has now decided (see below).

Done in three commits: a byte-identical mechanical move, then the field and its
invariant, then the deletion. The redundant ladder was kept for exactly one
commit so its answer could be compared against the new field across all ten
paths before being removed. The new ordering test is mutation-proved.

**Two sizing bugs were fixed before Q-C's design**, both independent of where
protection rests. `calculate_position_size` measured `min_notional` at the entry
price only, while Binance evaluates `stopPrice * quantity` for an algo order too —
so a stop resting below the entry carries the smaller notional and is the leg the
exchange rejects. Observed live, not deduced: a Testnet probe took `-1013 Filter
failure: NOTIONAL` on exactly that. No signature change was needed; `stop_price`
was already a parameter and the check simply ignored it. Separately,
`MARKET_LOT_SIZE` is now modelled — optional per symbol, with `effective_step_size`
/ `effective_min_qty` taking the stricter of it and `LOT_SIZE`, because whether it
binds a *triggered* stop is stated by neither the library nor `exchangeInfo`.

**Q-C is complete, and it is a written contract rather than code.**
`docs/QC_PROTECTIVE_ORDERS.md` decides where the protective levels live: entry
and protection go out in **one order-list call**, there is no client-side /
exchange split, and `check_exit` is demoted from actor to divergence monitor. It
was run as **two independent proposals** — one written here from the tree and the
probe record, one written in chat — then compared, with four disagreements pinned
and adjudicated. The schemas, forbidden fields, error-code overloads and
read-back asymmetries it relies on were measured across ten Testnet probe steps,
and every claim in the note is marked MEASURED, DOCUMENTED or UNMEASURED. Q-D was
folded in as a decision: the port widens and `RiskAssessment` moves with it.

**M5-0 is complete: the decisions that gate every M5 milestone are made and
written down.** M5 is six milestones, not one. D1 (dispatch stays inline, with a
per-call deadline, a per-bar budget and a reserved reconciliation floor), D2 (fills
observed by polling over every position on any candle; committed risk on a
mark-to-stop basis), D3 (`TradeIntent` splits into `EntryIntent` / `ExitIntent`)
and D4 (the safety numbers) are locked above. **Q-B** is settled in
`docs/QB_ESCALATION.md`: `CRITICAL` means a log line and a halt flag and nothing
else, across five binding sites in three categories.
`docs/M5_NUMBERS.md` holds the six numbers with their provenance and status;
`docs/QC_PROTECTIVE_ORDERS.md` gained §5b, settling that pre-existing holdings are
counted toward equity and never adopted as positions.

**The only `src/` change was to the gate's own invocation.** `scripts/check.py`
now refuses to run from an interpreter that cannot import this checkout's
`trading_bot` — the third time the gate was correct and the way it was invoked was
not.

**`alpha` is measured-but-not-derived**, which is why `M5_NUMBERS.md` carries a
BOUNDED status beside MEASURED and PLACEHOLDER. Worst pipeline overhead is 2.9% of
the shortest bar and no bar was missed across 90 minutes, so jitter is not the
binding term in the coherence constraint. The composed decision path costs ~2 ms
warm and 10²ms on its first execution in a process.

**M5a is complete: the vocabulary exists, and nothing in it performs I/O.**

*Config.* `RiskConfig` gained the five M5 safety fields —
`max_entry_slippage`, `price_band_margin`, `max_position_staleness_s`,
`dispatch_deadline_s`, `reconcile_deadline_s`. **Five of the six numbers in
`M5_NUMBERS.md` are PLACEHOLDER — NOT MEASURED**, and both the docstrings and
`config.yaml` say so in those words, so an operator cannot mistake a rationale
for a sample. Their types are not uniform, and the split is the money rule
applied field by field: the two that will multiply money are `Decimal`, the three
durations compared against clocks stay `float`. `AppConfig` gained the coherence
validator — `P_sim × D + N_max × T_recon <= alpha × T_min`, per candle-handler
invocation — which refuses a dispatch budget that cannot fit the shortest bar.
The shipped defaults pass with margin (`2 × 9.0 + 3 × 3.0 = 27.0` against `30.0`);
a third 1-minute pair takes it to 36.0 and is refused, which makes an added pair
a decision rather than a silent degradation. `_check_protective_coverage` gained
its third check: a take-profit with no stop is now **refused at load**.

*Domain.* `ProtectionState` in `core/enums.py`, with **two** members and a
docstring saying the omission of the other three is a decision. `Position` gained
`entry_bar_time`, `protection` (required, non-nullable), `order_list_id` and
`last_reconciled_at`. `Portfolio` gained `ge=0` on `free_quote`, `open_position` /
`close_position`, the unmanaged-holdings boot snapshot, and the mark-to-stop
committed-risk term. `OrderStatus` gained `PENDING_NEW` and `EXPIRED_IN_MATCH`,
and **`is_open` inverted from a whitelist of open states to a blacklist of
terminal ones**, so a future member defaults to OPEN. `SymbolInfo` models
`PERCENT_PRICE_BY_SIDE`, `MAX_NUM_ALGO_ORDERS` and `MAX_NUM_ORDER_LISTS`.
`Order` gained `order_list_id` and `stop_price`; `OrderRequest` gained
`time_in_force`.

*Exchange.* Three `_enforce` fixes, each its own commit: it now reads the
**effective** lot filters rather than raw `LOT_SIZE`, checks notional against a
stop-type order's **trigger** rather than skipping it, and **rejects** an off-tick
`stop_price` rather than rounding it — rounding would use `ROUND_DOWN`, which on a
long's stop moves the trigger *away* from entry and grows the realised stop
distance. `FilterRejectedError` exists, with one local raiser and no translator
until error parsing lands.

*The warm-up was dropped, not deferred.* `07d9309` corrected the figure that
motivated it from 14% to 4.6% of the constraint ceiling — the 14% read the
constraint table's per-call column as `D` — and it did not survive re-adjudication
on the corrected number. If it returns it belongs to the milestone that pays the
cost on a real order, not to boot-time code whose only purpose is timing.

**Still nothing placed an order at M5a's close.** `IntentLogger` remained the
terminal collaborator; `execution/` was still a pair of stubs.

**M5b is complete, in commits 0 through 13, and it added no I/O.** Both of its
prerequisites — the **mutation-on-read** in the portfolio's lazy day-roll, and
the requirement that the widened port not leave a path able to approve an entry
whose committed risk is unknown — were met before the port moved. `TradeIntent`
split into `EntryIntent` / `ExitIntent`, the assessment family moved to
`core/assessment.py`, the `RiskManager` port widened to carry `evaluate` and the
public `approve` was deleted, `entry_limit` became a derived marketable limit
under `ROUND_CEILING`, and `derive_entry_limit` joined the package surface.

Two tail commits closed defects found while measuring those: a trailing stop with
no stop-loss is now refused at config load, and **committed risk prices off what
rests at the venue** rather than off a trailing level that rests nowhere.

The gate as M5b left it, at `4926705`: `ruff check` clean, 85 files formatted,
mypy clean over 59 source files, 778 passed credentialed. **Those four figures
are pinned to that commit and are not a live count** — like the D3 and M4a
illustrations in the count-coupling section, they record a past run and are not
to be updated by a later gate.

**M5c is complete, in 21 commits, and it bought CERTAINTY rather than code.**
Its Phase 1 put the milestone's weight on the adapter surface — the order-list
port methods, the request type and mapper, the Q-C §6 ID scheme. **None of those
exist.** What landed instead is the Q-C §8 error classifier and four Testnet
probes, and the gap between the two is M5d's actual starting position rather
than a slippage figure.

**The classifier is six families, dispatched from a rule table.** `-2010` splits
on message text into `InsufficientBalanceError` and `DuplicateOrderError`;
`-2011` is `OrderNotFoundError`; `-1013` is `FilterRejectedError` with the filter
name captured; `-1100` is `MalformedRequestError`, the one family outside
`OrderError` because it is our bug rather than a refused trade; and
`-1106`/`-1158`/`-1159` are `ContractViolationError` on **code-only** rows,
because no message text for them exists in this repository. **Two codes are
deliberately UNclassified** — `-1128`, never observed, and `-1111`, which was
silently classified by a commit whose entire message is "phase 2" — and both are
pinned by tests, so a ruling not to act is enforced rather than recorded.

**The hierarchy pass is the part that will matter to M5d.** Every classified
venue error now descends from `ExchangeAPIError` and carries the exchange's code:
before it, six of seven classified outcomes discarded the code while the
*unclassified* fallthrough kept it, so the better we classified the less
machine-readable identity survived. `ContractViolationError` became
`MalformedRequestError`'s parent, which is what makes `except
ContractViolationError` — "catch our bug as a class" — expressible at all.

**Four probes converted assumed facts into measured ones**, and the first of them
was wrong in a way worth remembering. Arms 1–9 concluded that duplicate order
lists are not deduplicated; arms 10–11 measured the opposite for a **live** list.
The rule is **a client order ID is unique against LIVE orders only; a terminal
order's ID is released and immediately reusable**, identically for single orders
and lists — so `CLAUDE.md`'s timed-out-write recovery **stands as written**, and
the annotation that briefly called it falsified is itself annotated rather than
deleted. Also measured: the 36-character client-order-ID limit and its regex, the
insufficient-balance message, and that cancelling one leg of an OTO collapses the
whole list.

**Still nothing placed an order at M5c's close.** `execution/` was 15 lines of
docstring-only stubs, `IntentLogger` the terminal collaborator, and the adapter
had no order-list method. M5c specified the surface; M5d built it.

**M5d is complete, in 11 commits, and the adapter surface exists.** The chain
runs end to end in `exchange/`: `OtocoOrderListRequest` / `OtoOrderListRequest`
(frozen, `Money`-typed, the four `-1106` fields **unrepresentable** rather than
rejected) → per-leg filter enforcement → the two parameter mappers → the two
`BinanceClient` placement methods → `to_order_list`. Alongside it, the Q-C §6 ID
scheme in `exchange/ids.py`: generation-0 IDs derivable by pure computation, a
list-level form §6 never defined, and an output guard that distinguishes a
LENGTH violation from a CHARACTER-CLASS one — which the venue's own message
cannot, since it reports the first as the second.

**One Testnet order was placed and cancelled**, and it validated the chain: 15
of 16 parameters came from our own mapper and the venue accepted every one,
including all four generated IDs byte-for-byte. It also answered the milestone's
best open question — **`get_open_orders` returns pending protective legs in
`PENDING_NEW`**, so a recovery path asking "does anything rest" sees protection
that has not activated. A read-only probe before it captured the first real
order-list payload this repository has ever held.

**The `ExchangeClient` ABC is untouched across all 11 commits**, verified by an
empty diff rather than asserted. Nothing in `src/` placed an order list except
an executor, and at M5d's close `execution/` was still stubs — so declaring port
surface would have left it uncalled, which is the harm finding GG names. The
declaration landed with its caller at M5f, not M5e as this paragraph predicted.

**Two defects were found by measurement and closed inside the milestone.** The
response mapper read the leg array under an assumed key and mapped ZERO legs
from a three-leg payload without raising — and a test asserting the empty result
defended it. Both were corrected against a captured artefact. Separately, Q-C
§7's site-3 defect was **deferred** rather than fixed: closing it needs a
`ProtectionState` member no writer exists for, and attempting it would have
shadowed the entire limit layer behind `COMMITTED_RISK_UNKNOWN`.

**M5e is complete, and it built the reconciler — every piece of which is
INERT.** The chain exists end to end in `execution/`: `classify_protection`
(pure — requested levels against a compare set, returning a frozen verdict
carrying its reason), `reconcile_open_positions` (one `get_own_open_orders` per
due symbol, oldest stamp first, writing `Position.protection` and
`last_reconciled_at`), `resolve_unresolved_legs` (point-querying legs the
classifier could not resolve), and `ReconciliationDriver`, which subscribes to
candles from the composition root and spends a budget derived from config.
`core/interfaces.py` declares `get_own_open_orders` and `get_order`; **at M5e's
close the placement methods were still not declared**, because finding GG binds
a port declaration to its production caller and the only honest caller is an
executor. M5f declared them, with that caller, at `8ca878e`.

**Nothing constructed a `Position` in `src/` at M5e's close** — one `grep`, one
hit, the class definition itself. The executor now does, at `8ca878e`. So the
classifier, the resolver, the pass, the driver, the L-leg reservation,
`ACTIVE`'s trust and the staleness refusal had **never run against a real
position** — and they still have not, because nothing has RUN. The first live
position exercises all seven at once, plus the executor's own construction,
dispatch, budget and resolution. Each is pinned by tests over fabricated
positions; what nothing covers is their composition.

> **SUPERSEDED BY TWO SUPERVISED RUNS, and only PARTLY — the paragraph above
> is annotated rather than rewritten because its conclusion was right and its
> scope is now wrong.** *"They still have not, because nothing has RUN"* is
> FALSE: run 1 dispatched on 2026-08-27 and run 2 ran 2h 08m 51s the same day.
>
> **What ran, MEASURED over run 2's 81 reconciliation passes:**
> `classify_protection`, `reconcile_open_positions`, `ReconciliationDriver`,
> `ACTIVE`'s trust, `build_placement`, `DispatchBudget`, and the executor's
> dispatch and `Position` construction. Seven of eleven.
>
> **What did NOT, and this is the half that matters.**
> `resolve_unresolved_legs` was **called 81 times and made ZERO venue calls** —
> an `ACTIVE` assessment carries nothing unresolved and the resolver
> early-continues, so the log's `queries=2` is budget headroom rather than work
> (`M5g-085`). The L-leg reservation never bound, `RefusalStage.POSITION_STALE`
> never fired, and `resolve_placement` never ran because no placement was ever
> ambiguous.
>
> **The transferable part: a component that could not have failed was not
> confirmed.** Reading 81 clean passes as retiring the composition risk is the
> error this annotation exists to prevent — the passes are real evidence about
> the classifier and no evidence at all about the resolver.

> **TWO CLAUSES ABOVE ARE FALSE AFTER RUN 3, AND THE LESSON IS STRENGTHENED BY
> THE SAME RUN.** Annotated rather than corrected: the block above is a record
> of what run 2 measured, and its scoping clause — *"MEASURED over run 2's 81
> reconciliation passes"* — is what keeps most of it true.
>
> **False now.** *"The L-leg reservation never bound"*: in run 3 it was spent to
> its exact limit — a remainder of 2 against 2 unresolved legs, 18 point queries
> across 9 passes, and zero legs reporting `NOT YET QUERIED`. And **"seven of
> eleven" is nine of eleven**; `resolve_unresolved_legs` ran. What has still not
> run after FOUR runs is `resolve_placement` and `RefusalStage.POSITION_STALE`.
>
> **THE LESSON STANDS, AND RUN 3 IS ITS PROOF RATHER THAN ITS REFUTATION.** The
> resolver worked — but that is a *new observation*, not something run 2
> established. Anyone who had read run 2's clean passes as retiring the
> resolver's risk was asserting without evidence and was merely lucky.
>
> **Run 3 supplies a sharper instance than the one above.** `queries=2` appeared
> while **exactly two real queries were made** — the field's value coincided with
> the work done. A reader treating it as a query count is wrong in run 2 and
> right in run 3, with nothing in the line to separate them. **A field that is
> accidentally correct is more dangerous than one that is plainly wrong**,
> because inspection cannot catch it.

**Four decisions in it are load-bearing and are locked above:** the reservation
reserves what the first unresolved position *needs* rather than one call;
`ACTIVE` joined `_TRUSTED_PROTECTION`, which is what stops a correctly protected
position refusing every entry portfolio-wide; `RefusalStage.POSITION_STALE`
refuses while the ledger is not current; and **the executor must construct every
`Position` with `ProtectionState.UNKNOWN`** — a constraint on a caller that does
not exist yet, which is why it is written down rather than inferred.

**Still nothing placed an order at M5e's close.** `IntentLogger` was the
terminal collaborator and `execution/executor.py` was still a stub. The
reconciler shipped
before the first order by design: with only untrusted protection states, the
first position the executor opened would have refused every entry after it.

**M5f built the executor, in 19 numbered commits, and did not retire the risk
it made reachable.** `OrderExecutor` became the first code path in `src/` that
places an order: it refuses `CLOSE` by name, refuses the unprotected branch,
refuses while a placement is pending, refuses an exhausted budget and refuses a
client-side failure immediately, and otherwise builds an OTOCO or OTO seeded
from `candle.close_time`, marks a `PendingPlacement`, places under per-call
bounds, and on success records a `Position` at `ProtectionState.UNKNOWN`.
`build_placement`, `DispatchBudget` and `resolve_placement` landed with it, and
the two placement methods were declared on the port **with** that caller,
honouring finding GG. Its own summary is the durable part: **M5f made the
composition risk REACHABLE without retiring it** — the older premise, that
nothing constructs a `Position`, became false while its conclusion held,
because nothing had run.

**M5g ran it. Four times, and two of those runs were invisible to every report
in the milestone until a rotation step went looking.** The log carries three
pids where one was expected; runs 3 and 4 happened between sessions, and their
entire record was a gitignored file. That is recorded because the rotation
nearly sealed them out.

*What the runs proved.* **D2 is confirmed**: 81 reconciliation passes reading
`states="active=1"`, against the first run's 28 consecutive `diverged=1` — which
were the identifier-space defect, not divergence, fixed at `3970968` by
comparing a leg's own client id rather than the venue's numeric `orderListId`.
B2, V2, the instance lock and the PID field all ran. The excluded-holdings
collapse is verified in production: 501 lines became one, on the same account.

*What they exposed, and it is the largest open item in the tree.* Run 3 took
**the project's first complete trade**. The venue triggered the stop-loss, the
account realised **−35.38691640 USDT**, and **nothing in `src/` booked it**.
`Portfolio.record_realised_pnl` has exactly one call site — inside
`close_position` — and `close_position` has **zero callers**. So the ledger can
be opened and never closed: no proceeds credited, no position deleted, no
realised P&L accrued, and `realised_today` therefore returns `Decimal(0)`
permanently. **The daily-loss limit is a committed-risk limit wearing a
daily-loss limit's name**; no number of stop-outs can move it. The same gap
swallows a take-profit fill and a manual exit at the venue.

*The carried risk is nine of eleven, not retired.* `resolve_unresolved_legs`
ran for the first time in run 3 — 18 point queries, the L-leg reservation spent
to its exact limit — and the classifier reached `UNKNOWN` on a real divergence.
**`resolve_placement` and `RefusalStage.POSITION_STALE` have still not run after
four runs.**

**Q-A** stays unscheduled, and the reason has changed rather than gone away. It
needs soak data from `collaborator_failed` lines; the bot had run four times and
placed three order lists at M5g's close, and **not one such line had ever been
emitted** — measured across the whole log. The sample is still empty, so the
thresholds are still uncalibratable. See `docs/NEXT_MILESTONE.md`.

> **ANNOTATED at M5j, on three counts in the two paragraphs above, and the
> Q-A half is UNCHANGED.** `collaborator_failed` is still zero across the whole
> capture, so the sample is still empty and the thresholds are still
> uncalibratable — that sentence needed nothing.
>
> **`resolve_placement` HAS run**, on 2026-08-27, one `placement_ambiguous`
> followed a minute later by `placement_resolved outcome=placed_live`.
> `RefusalStage.POSITION_STALE` has still not fired — `stage=position_stale` is
> zero — so the two halves of that sentence now part company and are worth
> reading separately.
>
> **"Four runs" is UNMEASURED rather than wrong.** The `pid=` field begins at
> `2026-08-27 17:10:37` and the M5g window opens ~35 h earlier, so no census can
> enumerate M5g's runs. The same boundary makes "had run four times and placed
> three order lists" unverifiable in either direction.
>
> See `docs/RUN_LEDGER.md`, which holds the census and states the boundary.

> **ANNOTATED at M5k: `RefusalStage.POSITION_STALE` HAS FIRED (`M5k-124`), and
> three sentences that say it has not are now false.** Each was true of the
> evidence it named. They are, by content: the run-3 block's *"What has still
> not run after FOUR runs is `resolve_placement` and
> `RefusalStage.POSITION_STALE`"*; the M5g paragraph's *"`resolve_placement`
> and `RefusalStage.POSITION_STALE` have still not run after four runs"*; and
> the M5j annotation immediately above, *"`RefusalStage.POSITION_STALE` has
> still not fired — `stage=position_stale` is zero"*.
>
> MEASURED in `trading_bot.m5k-close-20260925T182818Z.log`, SHA-256
> `3f7f551cf5c20d62e38cbe789a297f1db0d1871a99388d88e3f3f0f6db797528`:
> `stage=position_stale` occurs **once**, at `2026-09-24T19:25:00Z`, `pid=23540`,
> an ETHUSDT `BUY` refused because BTCUSDT *"have not been fully reconciled
> within 180.0s"*. The capture section 19 of `docs/RUN_LEDGER.md` extends,
> SHA-256 `e747b3e80ce3be4f76da41da7262ef19adacfc3c34b0fcb739b4055dc44c2589`,
> counts it at zero.
>
> **What survives:** the run-2 block's *"`RefusalStage.POSITION_STALE` never
> fired"*, which is scoped to run 2's 81 passes and is still true of them; the
> Q-A sentence, since `collaborator_failed` is still zero across the newer
> capture; and the lesson the run-3 block draws. With `resolve_placement`
> having run on 2026-08-27, **both** of the paths those sentences named have now
> run in production.

**M5h closed the gap M5g opened, in 51 commits. The income statement survives a
restart.** At M5g's close `close_position` had zero callers and
`realised_today` returned `Decimal(0)` for ever; at M5h's it has **two**, the
store carries the ledger with a day's history and a lifetime total in both
directions, and a boot restores them. Three paths now write realised P&L: a
venue-triggered protective fill carried back through reconciliation, the bot's
own `CLOSE` sequence, and — new at the close — a close confirmed a bar *after* an
ambiguous dispatch.

*The close path is built, and it is the milestone's weight.* Q-C §4b's
cancel → confirm → sell runs end to end: one cancel collapses the list, the
confirming query re-reads per leg because it must see a leg that filled *during*
the cancel, and the sell is `MARKET` under a derivable close id. An exit's worth
arrives as the venue's own **quote total**, never a quotient — the domain gained
the field for it, and a partial fill fails closed because `close_position` has no
way to express one.

*What M5h learned that was not in any plan.* The `MARKET` sell is the **only
unbounded venue write in `src/`**, and the cause is the *port*:
`ExchangeClient.create_order` takes a request and nothing else where the adapter
accepts bounds, so the sell cannot be handed the budget its own call site
computes. The `43.5 s` figure carried through the milestone reproduces
arithmetically and **measures the wrong path** — retries on a write are narrowed
to `RateLimitError`, so a connection timeout takes one attempt and the real bound
is `10.0 s` against `D = 9.0`. A 1.0 s overrun, absorbed by design and now
refused at config load if it grows.

*And a standing property was reversed, deliberately.* Every C5c ruling rested on
the resolution path moving no figure. It now books one — but only where the
position is still in memory, because R2's grounds were that the cost basis is
**unreconstructable** after a restart, and that is an engineering limit rather
than a policy of forfeiting valid accounting. The restart case is unchanged.

> **ANNOTATED AT M5l P82 (C32b-3): "The restart case is unchanged" IS NO
> LONGER TRUE WHERE THE POSITION'S RECORD IS ON DISK, and the engineering
> limit it rests on is lifted there.** The store carries the requested
> economics (P-3k's records) and boot re-fetches the entry fill by GET, so the
> cost basis IS reconstructable. Boot reads a close's sell beside the record
> and books a filled one ledger-only, or holds it (Q5(b)), removing the close
> record; a sell that never sold is sold again by R3. **What survives:** a
> close with no position record beside it still finds no `Position` and drops
> unbooked on its first candle, and R2's reasoning stands for that case.

**Nothing had RUN at M5h's close, and nothing has run since.** Every path built
there was exercised by fabricated fixtures only, and three venue facts stood
unobserved after ~25 trades and 33 closes: no take-profit had ever filled,
`ALREADY_CLOSED` and `HALT` had never occurred, and `resolve_placement` had
never run. M5h's highest-value open item was `M5h-371` — a `CRITICAL` that could
report `filled_and_booked` while nothing was booked, because the label was
computed in the `try` and the write happened in the `finally` with nothing
pinning that they agree.

> **ANNOTATED at M5j: "nothing has run since" was FALSE WHEN WRITTEN, and the
> first half of that sentence is TRUE and stays standing.** Nothing had run at
> M5h's close in the sense the paragraph means — no supervised run had exercised
> the paths M5h built *before* that close. What is false is "since": MEASURED
> over a frozen capture of `logs/trading_bot.log`, **12 substantial runs fall in
> the M5h window and 3 in M5i's**, and the close path built at M5h ran in
> production **27 times** before M5h closed, first at `2026-09-06 06:15:03`.
>
> **The three venue facts, re-measured.** No take-profit had ever filled — still
> true, and still true today. `HALT` had never occurred — still true.
> **`ALREADY_CLOSED` occurred once**, on `2026-09-15T23:38:02Z`, three days
> after this close, so it was true here and is false now.
> **`resolve_placement` had run**, on 2026-08-27, before this close.
>
> **"~25 trades and 33 closes" is UNMEASURED and is left standing**: its
> instrument is unstated. The log's nearest equivalents at this close are **47
> placements and 30 closes** (27 by the bot's own CLOSE sequence, 3 from
> venue-triggered protective fills). See `docs/RUN_LEDGER.md`.

**M5i is complete, in 16 commits, and it closed `M5h-371` by making the label a
CONSEQUENCE of the write.** `_resolve_close` now selects its
`_CloseResolutionText` from `_book_resolved_close`'s **return value**, in the
`finally`, beside the action — so a booking that failed cannot be reported as
one that succeeded. A fourth outcome exists for exactly that state, because
reusing the released text would have swapped a label that lies about the ledger
for one that lies about the position.

*One criterion where there were three.* `execution/bookability.py` holds
`classify_bookability`, a pure predicate over four facts in a canonical order
`A > Q > P > C`, and `_bookable_total`, `_sell_and_book` and
`reconciliation_driver`'s row ladder each ask it. The three call-site copies
asked the same question in three different orders; a census test holds the site
count at one and a second test pins that the callers CONSUME it, because a count
of one is equally reachable by deleting the checks and routing nowhere.

> **ANNOTATED BY 3b-2: THE CANONICAL ORDER IS NOW `A > P > C > Q`**, by the
> project owner's Decision 1, and `_bookable_total` is `_bookability`. The
> paragraph records M5i's close and stays standing; what it says of the
> predicate -- one criterion, one census, three consumers -- is unchanged.

*The close-resolution prose now says what the code does.* A complete fill the
venue never priced is no longer called `close_partial_fill` beside an
instruction to sell base that is already gone; the unconfirmed branch no longer
claims "nothing was sold" on a path that cannot know it.

*And the mutation harness implements the contract its own docstring stated.* It
refuses a piped stdout, takes an out-of-tree snapshot before the first byte
moves, and tells a kill from a crash by the real exception class rather than by
parsing pytest's text — which at this repository's node-id lengths is truncated
away entirely under capture. Its acceptance test is that it reproduces, with no
human, every classification a human had made by hand.

**NOTHING HAS RUN, and M5i made that worse rather than better.** Every path is
still exercised by fabricated fixtures, exactly as at M5h's close — and M5i
added **two emitters** to paths no venue has ever exercised, so the composition
risk is larger again. The three unobserved venue facts are unchanged: **no
take-profit has ever filled**, **`ALREADY_CLOSED` and `HALT` have never
occurred**, **`resolve_placement` has never run**. See
`docs/NEXT_MILESTONE.md`.

> **ANNOTATED at M5j. The PREMISE is false and the CONCLUSION survives, which
> is why the paragraph stays standing rather than being rewritten.**
>
> **"NOTHING HAS RUN" is FALSE.** MEASURED over a frozen capture of
> `logs/trading_bot.log`: **3 substantial runs fall in the M5i window**, and
> **2 more runs followed M5i's close**, one of them trading for 8 h 40 m and
> booking 13 trades in a day. The capture is 21,209 lines across 47 distinct
> pids; `docs/RUN_LEDGER.md` holds the census, the command for each figure, and
> the digest of the file they came from.
>
> **What survives is the part about COMPOSITION.** The paths M5i *added* have
> still not run, so the risk this paragraph names is real and is unretired; only
> the sweeping premise was wrong.
>
> **The three venue facts, re-measured against that capture, one by one.**
> **No take-profit has ever filled** — still true, zero `leg TP` fill clauses,
> and sharpened by a take-profit leg that reached `CANCELED` having executed
> nothing. **`HALT` has never occurred** — still true, `decision=halt` is zero
> across 65 close plans. **`ALREADY_CLOSED` occurred once**, on
> `2026-09-15T23:38:02Z`, inside the M5i window and two days before this close.
> **`resolve_placement` ran** on 2026-08-27.
>
> **The instrument that missed two of those, recorded because it generalises.**
> The searches that reported them unobserved matched an enum's MEMBER NAME where
> the log carries its `.value`: `ALREADY_CLOSED` against `already_closed`,
> `TAKE_PROFIT` against the leg label `TP`. Twelve of this tree's eighteen enums
> have a value that differs from the name, and a sweep of every emission site in
> `src/` found the tree itself passes `.value` everywhere — the defect was in
> the searches, never in the code.

> **ANNOTATED AT R3: X1 IS OBSERVED AND STRUCK. Two sentences above are now
> false, one in the paragraph and one in the annotation beneath it.**
>
> **A TAKE-PROFIT LEG FILLED**, on 2026-09-18. So *"The three unobserved venue
> facts are unchanged: **no take-profit has ever filled**"* is false, and so is
> the annotation's own *"**No take-profit has ever filled** — still true"*.
> MEASURED against a capture whose SHA-256 is
> `bbdeb1787ac0caf5782229391ef6cf5931a046193d8b6fef078ef3941121e182` —
> 4,180,801 bytes, 21,781 lines, of which the capture behind the block above is
> a byte-exact prefix: **1** clause naming a filled `TP` leg against **162**
> naming a filled `SL` leg, the `SL` figure re-measured and unmoved, so this is
> a new event rather than a re-reading. BTCUSDT, `order_list_id=171948`, booked
> at `15:21:02Z` for `realised=63.0300952000` GROSS. `docs/RUN_LEDGER.md`
> section 15 holds the record and `docs/NEXT_MILESTONE.md` strikes the item.
>
> **`decision=halt` IS NOW THE SOLE REMAINING UNOBSERVED VENUE FACT.** Of the
> three this paragraph named, `resolve_placement` ran on 2026-08-27,
> `ALREADY_CLOSED` occurred on 2026-09-15, and the take-profit filled on
> 2026-09-18. `decision=halt` is re-measured at **zero** across **69** close
> plans on the newer capture.
>
> **THE SECOND SENTENCE IS THE ONE WORTH THE LESSON.** It said *"still true"*
> and named no capture, so nothing in it recorded which bytes it was true of —
> and a claim without its instrument cannot age visibly. The capture-digest
> rule below is that failure written down.

**M5j is complete, in 8 commits including this one, and 50 findings declared
across `M5j-001`–`M5j-050`, every commit carrying a block.** It began by
testing M5i's closing sentence — *"nothing has run"* — and the sentence was
false. The milestone's weight is not any one correction: it is that the
evidence had been sitting in a gitignored file for three milestones and no
instrument in the repository was pointed at it.

*What the log held.* A frozen capture was taken, given a digest, and
`docs/RUN_LEDGER.md` created to hold the census. **X3 and X2a were struck
first** — `resolve_placement` ran on 2026-08-27 and `ALREADY_CLOSED` occurred
on 2026-09-15, both already true when the milestone opened, and both missed by
the same defect: the searches matched an enum's MEMBER NAME where the log
carries its `.value`. **X1 was struck last and was observed rather than
re-read**: a take-profit leg filled on 2026-09-18, MEASURED against the capture
whose SHA-256 is
`bbdeb1787ac0caf5782229391ef6cf5931a046193d8b6fef078ef3941121e182` — one clause
naming a filled `TP` leg against 162 naming a filled `SL` leg, the `SL` figure
re-measured and unmoved.

**At M5j's close `decision=halt` was the sole remaining unobserved venue
fact.** Against that rotation's capture — SHA-256
`bfc8ffddc494f288e710df00918507c7027bcfe538096def4d32172ed2af8d3d` — it was
**zero across 75 close plans**, and the denominator was quoted with its capture
because it moved three times inside one milestone.

> **ANNOTATED AT M5m's CLOSE (P153): `decision=halt` OCCURRED, AND FOUR SENTENCES ABOVE ARE NO LONGER TRUE.** They are, by
> content: the M5h paragraph's *"`ALREADY_CLOSED` and `HALT` had never occurred"*, the M5i annotation's *"`HALT` had never
> occurred — still true"*, the M5i-close annotation's *"`HALT` has never occurred — still true, `decision=halt` is zero"*, and
> this paragraph's *"At M5j's close `decision=halt` was the sole remaining unobserved venue fact"* read as a present claim. Each
> was true of the evidence it named. MEASURED over the S4 capture, SHA-256
> `94201d916846288855d31c37931812c6149c09ed59b140a53af56e3e50b5bae9`: `event=close_planned` 339 = `decision=sell` 302 +
> `decision=halt` 37, the first at `2026-10-21T13:38:02Z` (`M5m-775`, `docs/RUN_LEDGER.md` section 82). **What survives:** the
> figures as records of the captures they name, and the point that the unobserved surface is the code's branches and not a
> list of venue facts. X1, X2a, X2b and X3 are all observed.

*The accounting item.* **`M5j-012` began as "three call sites omit `fee`" and
ended as an architectural accounting item.** At M5j's close the wiring inside
`core/portfolio.py` was complete on both limbs; what was missing was any figure
to pass, because `to_order` read sixteen wire keys and `fills` was not among
them. Three rulings were locked above: the denomination invariant, the
rejection of the two-of-three fix, and the prohibition on `fee=Decimal(0)` as a
stub.

*Two tools, and one marker.* `scripts/run_census.py` mechanises the ledger's
tables and **refuses a path under `logs/` before it reads a byte**;
`scripts/check_arming_conditions.py` keeps a parsed and an unparsed register
and **fails closed**, because a tool reporting only what it parsed prints a
clean run precisely when its parser is most broken. The one `src/` change was
a clean-shutdown marker attached to `TradingEngine.stop`'s existing emission
rather than added as a second line.

*And the rotation's own step 4 earned its place.* **It found a sentence in
`docs/QB_ESCALATION.md` that had been false for three milestones** — *"Nothing
in `src/` assigns `Position.protection` yet"* — falsified by M5f `8ca878e`, not
by M5j. Its sibling in `docs/QC_PROTECTIVE_ORDERS.md` said the same thing and
was annotated at M5h's rotation; this one was missed, because nothing compares
two documents against each other.

**M5k is complete, in 17 numbered commits and 6 rotation commits,
with 160 findings declared across `M5k-001`–`M5k-160`,
every commit carrying a block.** It closed the accounting gap M5j named: every
exit now books net of the fee the venue charged, at all three booking sites or
at none.

*The fee arrives through a new port method, not the old mapper.*
`get_my_trades` was modelled against a captured payload of thirteen keys, where
the pinned library's own docstring shows nine and omits `orderId`. It returns
one `Trade` per fill, carrying a `Fee` whose amount cannot be separated from its
asset. `settle_exit` aggregates one order's fills by summing and never
dividing. `close_position` takes that `Fee` as a required argument and refuses a
fee in any asset but the quote asset. **The ledger is net of exit fees and
gross of entry fees**, by the owner's ruling R-a.

*What a booking cannot settle is held, not dropped and not retried.* A fee in a
foreign asset, or a fill that is not a sell, is fetched once, logged once at
`CRITICAL`, and marked `Position.settlement_hold`. The reconciler then stops
visiting the held position (ruling A), a `CLOSE` for it is refused (ruling B),
and entries stay refused, first as `COMMITTED_RISK_UNKNOWN` and then as
`POSITION_STALE`. A restart releases the hold, because positions are not
persisted.

> **ANNOTATED AT M5l P82 (C32b-3): "A restart releases the hold" IS NO LONGER
> TRUE.** A restart re-derives the hold at boot from the venue's immutable
> fills and keeps a held record, with the symbol blocked and no `Position`; it
> does not release it (Q5(b)). This holds for a hold the reconciler made and,
> from C32b-3, for one beside a close record. **What survives:** *"positions
> are not persisted"* is true of the `Position` and untrue of the record, and
> the hold's `CRITICAL` is emitted once per boot at `site=boot`.

*A missing quote total is supplied from the order's own fills.* The
bookability ladder is `A > P > C > Q` (Decision 1), so a partial or
cost-basis-less exit spends no venue call. An unpriced whole fill is settled
once and booked from its fills' summed quote quantity. Every booking line
carries `quote_total_source`, and one `WARNING` names both figures when the
venue's total and the fills disagree. `_sold_unpriced` is gone (Decision 2): a
supply that fails at the bot's own sell defers to the resolution path, which
retains it for at most five of that symbol's bars. A negative
`cummulativeQuoteQty` is read as absent (Decision 3).

> **ANNOTATED AT M5o P163 (C10): *"so a partial or cost-basis-less exit spends no
> venue call"* IS NO LONGER TRUE OF THE COST-BASIS-LESS EXIT**, as the annotation under
> the locked bullet on the missing quote total records: it is settled once and
> recorded as a pending booking (R-OG). The paragraph is a record of M5k's close
> and stays standing. **What survives:** a partial exit spends no call, and
> `_sold_unpriced` is gone.

*Live trading is refused at every entry point* until entry-fee deduction and
base-quantity netting exist, and testnet reads only the testnet key slots. A
second `CLOSE` while one is pending is refused, and the dispatch-budget check
now counts the settlement fetch.

**What ran, and from what code, as far as the log can say.** Against the
capture `trading_bot.m5k-close-20260925T182818Z.log`, SHA-256
`3f7f551cf5c20d62e38cbe789a297f1db0d1871a99388d88e3f3f0f6db797528`, taken at
M5k's close:

- **Eight booking lines carry `fee=0E-8 fee_asset=USDT`**, a key no commit
  before `651d334` writes. The first is at `2026-09-24T10:38:02Z`, `pid=24572`,
  seven hours before `651d334` was committed, while the reflog held HEAD at
  `e511e6d`. So the fee settlement first ran from uncommitted code (`M5k-123`).
- **No run's banner says which code it loaded.** The startup banner is ASCII
  art followed by *"Starting in TESTNET mode"*; no line in the capture records a
  commit, a version or a dirty tree, and at no commit of this tree does the
  bot log one. The three fee-writing pids' banners say exactly that and
  nothing more.
- **`RefusalStage.POSITION_STALE` fired for the first time in any capture**, at
  `2026-09-24T19:25:00Z` (`M5k-124`).
- **No capture holds a `quote_total_source` line**, which every booking line
  writes from `c5dd7d5`, and none of M5k's other new events appears. So nothing
  shows M5k's code, as committed, running.
- **Every commission any capture records is `0.00000000`**: the 306 BTCUSDT
  fills of the `myTrades` capture whose SHA-256 is
  `111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970`, and the
  fee on each of the eight lines above. Booking net of fees has never
  subtracted a non-zero fee outside a test.

See `docs/RUN_LEDGER.md` §19 and `docs/NEXT_MILESTONE.md`.

> **ANNOTATED AT M5l (P64): TWO OF THE BULLETS ABOVE ARE NO LONGER TRUE, AND
> ONE CLAUSE WAS FALSE BEFORE ANY RUN.**
>
> - *"at no commit of this tree does the bot log one"* has been false since
>   `f8898de`. From that commit `main` logs `event=boot_provenance`, with the
>   commit and the dirty state, after the banner on every boot. The bullet's
>   claims about the capture stay true of that capture.
> - *"No capture holds a `quote_total_source` line … So nothing shows M5k's
>   code, as committed, running"* is false since M5l's evidence run. Pid 21520
>   ran from a deployment clone at `06089d5`. Its capture,
>   `trading_bot.m5l-evidence-run-pid21520.log` with SHA-256
>   `c1471d3c3b61a1f765b339bfc83af549c71bbb92821310f158c8b4ff85bc089f`,
>   holds three `close_booked` lines carrying `quote_total_source=venue` and
>   `fee=0E-8 fee_asset=USDT` (`M5l-053`, `docs/RUN_LEDGER.md` §23). None of
>   M5k's six other new events appears there either.
>
> **What survives:**
> - The M5k capture's own figures, and the first bullet's account of `M5k-123`.
> - *"Every commission any capture records is `0.00000000`"*: the evidence run's
>   six fills are zero too (`M5l-054`). *"Booking net of fees has never
>   subtracted a non-zero fee outside a test"* is unchanged.

**M5l is complete, in 65 numbered commits and 9 rotation commits, with 280 findings declared
across `M5l-001`-`M5l-280`, every commit but the owner's `9f364dd` carrying a block.** It
answered M5k's central fact, that nothing M5k added was shown to have run as committed and the
bot recorded nothing that could show it.

*The proof.* `main` logs `boot_provenance` on every boot and refuses `run` unless the install
is a VCS install, every installed `.py` is in pip's `RECORD` with its hash, the launch checkout
is clean and at the install's commit, and the config is tracked and inside it. The running
code's commit comes from pip's record and not from git. The runs M5l recorded were made from
deployment clones of pushed commits.

*The restart.* Every open position keeps a record in `data/state.json` at schema 2. A boot
classifies each against the venue: a position restores, a fill made while down books
ledger-only, a protection that is gone sells once, and an exit the ledger cannot book keeps a
held record with no `Position`, re-derived from the venue's fills at every boot until an operator
releases it with `scripts/release_position.py`. The owner closed P-3k's gate at P87 on the
supervised run's arms A1, A2 and A4.

*Staleness, the call cap and the feed.* A staleness bound a healthy feed cannot reach is refused
at load; the call cap is `max(max_open_positions, L + 1)`; a missing bar is detected and a
`BUY` is refused while the window spans it; a watchdog reports a silent pair, a lagging loop and
a slow handler chain and acts on nothing; the library's transient stream errors are read past.
Timer-driven reconciliation and a REST backfill are deferred.

*Accounting.* Realised is the exit's quote total less the entry's own quote total, so no
quotient reaches the ledger, and an exit whose settlement cannot be read is held after five
failed passes. `scripts/normalize_ledger_exponents.py` brought the active store's 20 figures at
exponents -24 and -10 to -8 losslessly. A booking guard that refuses a filled sell holds the
position, at both close sites.

*The run.* The last evidence is `docs/RUN_LEDGER.md` section 26: 8.356 h from a deployment clone
of `51a5f27`, six round trips each booked equal to the venue's fills by GET, the ledger chained to
the last digit, and no feed-health event. **What it did not show is the thing to keep in view:**
every commission any capture records is zero, so the fee capture is unmet, and base-quantity
netting is unbuilt. **Live trading stays blocked by exactly those two**, and
`refuse_live_trading` is unchanged. M5m's scope is not decided; see `docs/NEXT_MILESTONE.md`.

> **ANNOTATED WHEN M5m's SCOPE WAS DECIDED: *"M5m's scope is not decided"* IS NO LONGER
> TRUE.** The owner decided it: validate a strategy before anything else, ending in a
> PASS or FAIL decision gate, with N6, U9 and U10 deferred to the milestone after a PASS.
> **What survives:** the rest of this paragraph, the live block included. The scope and
> its items, S0 to S7, are in `docs/NEXT_MILESTONE.md`, which is their single home.

**M5m is complete, in 178 numbered commits and 6 rotation commits, with 787 findings declared across `M5m-001`-`M5m-787`, every
commit but the owner's merge `934eb45` carrying a block.** *M5m outcome. The shipped 1m SMA-crossover strategy loses gross and
net (S5). All six S6 candidates lose in sample. S7 is FAIL by ruling R-CV, with the reserved window unread. S4, the pre-registered
live-versus-backtest comparison on Testnet: A PASS, B FAIL (latch-caused), C PASS with 270 of 271 live entries reproduced (99.63
percent). Its four unexplained disagreements are live-feed holes of one or two bars after websocket drops (M5m-761 to M5m-772).
The backtester is confirmed as an instrument for entry reproduction and the per-trade mean. Its stop-fill model diverges from
Testnet on thin-book wicks: all 7 different exits are R-DR wide=yes. The largest live-versus-backtest divergences are the live
engine's own fail-closed protective-leg latches (U10) and feed holes (U12). Live trading stays blocked.*

*What exists.* `scripts/trade_census.py` (the census of record); `data/historical.py` and the monthly archive; a backtester that
replays stored bars through the unchanged live provider and engine with a pure fill model, an evidence door
(`evidence_eligible`) and a research-protocol guard; metrics and regime labels; the S4 tools (`s4_compare`, frozen, with E1 and E2
beside it, `s4_wick_annotate`, `s4_daily`, `s4_explore`, `store_check`, the stop runbook and the correction files P128 to P151);
and the S5 to S7 chain (`s5_report`, the sweep, the selection, the gate and the null check). **The live engine, executor,
reconciler and risk manager are unchanged since M5l**; the live path moved only in `sma` (window-only, so a tie no longer depends
on the buffer's length), a `Dispatcher` Protocol and `Settings.with_config`.

*What ran.* The S4 run, from a deployment clone of `45547f1`: T0 `2026-10-10T06:05:20Z` to a clean stop at `2026-11-01T18:12:18Z`,
11 boots, 317 order lists and 313 bookings, four latch episodes, 339 close plans (`decision=halt` 37 times), the first
`collaborator_failed` lines, one `close_sold_unbooked` and a Class E halt. The venue was flat at the stop. **What it did not
show is the thing to keep in view:** every commission in every capture is still zero, so the fee capture is unmet, and
base-quantity netting is unbuilt. **Live trading stays blocked by exactly those two**, refused at every entry point, and
`refuse_live_trading` is unchanged. The next milestone is M5n (`docs/M5N_CHARTER_DRAFT.md`); the open items are the register in
`docs/NEXT_MILESTONE.md`, and the owner's pending steps are the retirement of two backtest clones.

> **ANNOTATED AT M5n's CLOSE (P158): *"The next milestone is M5n"* AND *"the owner's pending steps are the retirement of two
> backtest clones"* ARE NO LONGER TRUE.** M5n has closed (next paragraph). The next milestone is M5o, the platform and execution
> reliability hardening milestone, whose charter comes from P159; the owner's pending steps are the retirement of three clones, the S4
> deploy clone, the S4 backtest clone and the rehearsal clone, each junction first by `cmd /c rmdir`, tabulated in
> `docs/NEXT_MILESTONE.md`. **What survives:** the rest of the paragraph above, the live block included.

**M5n is complete, in 114 numbered commits and 5 rotation commits, with 304 findings declared across `M5n-001`-`M5n-304`, every
commit carrying a block.** *M5n outcome: FAIL at N7, with no out-of-sample read. Six pre-registered volatility-scaled trend and
breakout candidates on 4h and 1d bars (R-DY), with ATR-scaled venue trailing stops (D1), were evaluated once in sample over
[2018-03-05, 2024-01-01). None passed all three gates. The nearest, C1 donchian_1d_20, had an annualised net daily Sharpe of 0.7456
and a bootstrap 5th percentile of 0.0945, but a deflated Sharpe ratio of 0.5692 against 0.95, beside a buy-and-hold Sharpe of
0.6436. Both 4h candidates were consumed by costs. The cheap-slippage sensitivity would have selected C5 and decided nothing
(R-DY).* The owner then closed M5n as FAIL at N7, paused strategy research, and opened the platform and execution reliability
hardening milestone, M5o, over the S4 backlog (U12, U10, U13) and the two live-trading blockers (fee capture and base-asset
netting); there is no Option 3, no Testnet paper run of C1.

*What exists.* `data/aggregation.py` (4h and 1d bars from the 1m store, tagged complete or incomplete, checked against the venue's
klines and against the archive series); `indicators/breakout.py`; the six candidates under `strategies/m5n/` (not in the live
registry); the D1 trail, executor and risk manager in `backtesting/` (`d1_trail.py`, `d1_executor.py`, `d1_risk.py`), which exist
**in the backtester only** and never reach a venue; the estimators in `backtesting/sharpe_stats.py` (stationary bootstrap and the
deflated Sharpe ratio); the pre-registration `docs/M5N_PREREGISTRATION.md`; the runner `scripts/n7_evaluate.py` with its N0 guard;
the N2 to N4 scripts; the worktree mutation survey; and PROTOCOL amendment 4, which binds any read of the reserved window to one
candidate once, by a runner whose own ledger refuses a second read. That runner was never built. **The existing `src/` files M5n
changed are `backtesting/engine.py` (the executor choice), `indicators/__init__.py` and `strategies/base.py` (a `declares_d1_exit`
class variable, default false); the live engine, executor, reconciler and risk manager are unchanged since M5l.**

*What ran.* Six runs on recorded data, all inside `[2017-08-17, 2024-01-01)` (the bar verification, the archive check, the entry
counts and three trade-count runs), then N7's one run at P157: 1,350 s, exit 0, result file SHA-256
`c64b98bca78f9c1bd32c4bc80390e0914eab2fb0a34e28655eaf3a42928fb679`. **No M5n candidate was read on the reserved window**, which stays
unread by every M5n family subject to R-EF's limits (S5's baseline over all of it, the M5m rehearsal and quarter scan, and, found
at this rotation, the three M5m smoke backtests of 2024-03), and no venue write was made. The cumulative trial ledger is **223
distinct configurations** evaluated in sample (S5's baseline 1, S6's sweep 216, M5n's six 6), carried forward by the owner's ruling:
any future research deflation must count it (`docs/RUN_LEDGER_M5N.md` section 112). **What it did not show is the thing to keep in
view:** every commission in every capture is still zero, so the fee capture is unmet, and base-quantity netting is unbuilt.
**Live trading stays blocked by exactly those two**, refused at every entry point, and `refuse_live_trading` is unchanged. The
next milestone is M5o; the open items are the register in `docs/NEXT_MILESTONE.md`.
