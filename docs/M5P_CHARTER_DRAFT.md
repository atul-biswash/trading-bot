# M5p charter: cross-sectional momentum research on a frozen universe of Binance USDT spot pairs

**STATUS: DRAFT.** Written at P173, 2026-11-20, with `main` at `1508d33`, while the H7 bot runs from its own clone. Nothing in this file is a ruling except the text in sections 1 and 2, which the owner stated; sections 3 and 4 record the owner's design choices D1 to D6 as P173 gave them, and section 5 lists the readings the executing session had to make, each marked as the owner's to overrule. Nothing here has been run on a return.

Marks used below follow the repository's: MEASURED (observed in this tree or a capture), REASONED (derived, not observed), DOCUMENTED (rests on a stated source), UNMEASURED (named so that nobody infers it).

## 1. The owner's goal and capital, verbatim

> "profit is my main goal" (the owner, 2026-11-14)

> Capital: 30,000 BDT, plus 10,000 BDT a month.

## 2. What this milestone is

M5p is a research milestone that asks one question before any money moves: does a simple cross-sectional momentum rule, long-only on Binance spot, beat the cheapest alternative (holding BTC and ETH) on a fixed, pre-registered, cost-aware test? Its output is a PASS or FAIL decision gate, as M5m's and M5n's were. A PASS leads only to a forward paper test on Testnet (D6), never straight to real money.

## 3. The owner's design choices, verbatim from P173

> D1 Universe: Binance USDT spot pairs listed before 2019-10-01, excluding stablecoins, fiat-pegged, wrapped and leveraged tokens; the top 15 by mean daily quote volume over 2019-10-01 to 2020-01-01. Fixed by this rule before any return is read; a pair stays in the test until its data ends.

> D2 Family: cross-sectional momentum, long-only spot. Weekly, hold the top k pairs by trailing return in equal weight; hold USDT whenever BTCUSDT's weekly close is below its 20-week simple average.

> D3 Candidates: k in {3, 5} by lookback in {2, 4} weeks; four in all, standard values, no search.

> D4 Benchmark: 50/50 BTCUSDT and ETHUSDT buy-and-hold with the same monthly deposits. A candidate must beat it on annualised net daily Sharpe in sample and out of sample.

> D5 Gates: costs of 0.10 percent per side plus slippage (value fixed in the pre-registration); stationary-bootstrap lower bound above 0; deflated Sharpe ratio above 0.95 with N counting the cumulative trial ledger (milestone/M5n PHASE_HISTORY) plus M5p's four.

> D6 Evidence: in sample [2020-01-01, 2024-01-01); one historical out-of-sample read of the selected candidate over [2024-01-01, 2026-10-01), unread by any M5p family; then a forward paper test of at least 3 months on Testnet before any real money, which also needs the owner's legal check.

## 4. Honest expectations

- **A FAIL is more likely than a pass.** M5m's shipped strategy and all six S6 candidates lost in sample, and M5n's six trend and breakout candidates all failed (the nearest had a deflated Sharpe ratio of 0.5692 against the 0.95 bar). Two things in this design are new: a cross-section (many pairs, so many more opportunities) and a market-regime filter (cash when BTC is weak). Neither is a reason to expect a pass.
- **Momentum has long drawdowns.** A rule that holds the strongest recent performers can be down for a long stretch when leadership rotates, and a long-only spot rule cannot profit from a falling market; it can only sit in USDT.
- **Costs are real on small capital.** 0.10 percent per side plus slippage, on a weekly rebalance of up to k pairs, is a measurable drag; the pre-registration fixes the slippage value.
- **The number of tests matters.** D5's deflation counts the cumulative trial ledger: **223 distinct configurations** from M5m and M5n (`docs/RUN_LEDGER_M5N.md` section 112, as CLAUDE.md's M5n paragraph records it) plus M5p's four, which is **N = 227**. REASONED from those two figures; the ledger section is the authority.
- **Nothing here is financial advice.** This is a research design for the owner's own decision. Trading can lose all of the capital, and a backtest, even a clean one, is not a forecast.

## 5. Readings made by the executing session (each is the owner's to overrule)

R1. **"Listed before 2019-10-01"** is read as: the pair's first monthly 1d archive on `data.binance.vision` is a month at or before 2019-09. The first stored bar's open time is the pair's listing date for this milestone. A delisted pair counts where its archives exist. REASONED: the archive begins at a pair's first trading day.

R2. **"Mean daily quote volume over 2019-10-01 to 2020-01-01"** is read as the sum of the quote-asset volume over the 92 calendar days of that window divided by 92, where a day with no bar counts as zero. So a pair that did not trade through the window ranks lower, and none is excluded for a partial window. The alternative reading, the mean over the days that have a bar, is computed beside it as a sensitivity and reported as whether the top 15 differ; the rule's own output is the 92-day reading. Volumes only; no price column is read.

R3. **The exclusions** (stablecoins, fiat-pegged, wrapped, leveraged tokens) are frozen as a table of base assets and one pattern in `scripts/m5p_universe.py`, reviewed against the candidate symbol names only, before any volume is read. A base asset not in the table is included.

R4. **Ledger.** M5p's observation records go to `docs/RUN_LEDGER_M5P.md`, which this milestone opens, with its own numbering from section 1; every citation of a ledger section names its file (the same arrangement R-EG made for M5n). `docs/RUN_LEDGER.md` continues to take M5o's records. Findings use the namespace `M5p-NNN` from `M5p-001`.

R5. **The out-of-sample window is "unread by any M5p family"**, which is what D6 says. It is not unread by every family in the repository: M5m's S5 baseline and M5n's scans touched BTCUSDT and ETHUSDT over parts of 2024 onward (`docs/M5N_CHARTER_DRAFT.md` and `docs/RUN_LEDGER_M5N.md` record which). That matters for D4's benchmark, which is made of exactly those two pairs. UNMEASURED here: how much of the benchmark's out-of-sample path those earlier reads covered. The pre-registration must state it.

> **ANNOTATED AT P174 (C1): R-PA (4) RULES THE DISCLOSURE.** *"Earlier families read BTCUSDT and ETHUSDT from 2024 on; buy-and-hold is a fixed benchmark, not a fitted strategy, and the out-of-sample report states this."* R4 above is confirmed by R-PA (5): `docs/RUN_LEDGER_M5P.md` is M5p's own ledger. **What survives:** the UNMEASURED extent of those earlier reads, which the ruling does not measure.

R6. **Data.** The 1d monthly archives are downloaded for the universe and for BTCUSDT and ETHUSDT from 2019-07-01 (so a 20-week average exists at 2020-01-01) to the latest complete month, each file verified against its published `.CHECKSUM`. The download covers months after 2026-09; D6's out-of-sample window ends at 2026-10-01, so later bars are stored and unread.

## 6. Recorded at P173 C8: the universe is frozen, and what it needs from the owner

D1 was applied at P173 under readings R1 to R3. The frozen universe is, by rank of mean daily quote volume over 2019-10-01 to 2020-01-01: BTCUSDT, ETHUSDT, BNBUSDT, XRPUSDT, EOSUSDT, BCHABCUSDT, LTCUSDT, TRXUSDT, LINKUSDT, MATICUSDT, VETUSDT, ADAUSDT, ETCUSDT, ONTUSDT, NEOUSDT (`docs/research/m5p/UNIVERSE.json`; `docs/RUN_LEDGER_M5P.md` section 3 holds the table and the evidence, and section 4 the 1d research store, 15 pairs, 1,195 files, no gaps). No return was read. Three consequences of the rule as written are the owner's to rule on before the pre-registration: BCHABCUSDT's archive ends 2019-11, before the in-sample window, so the effective universe is 14 (`M5p-020`); MATICUSDT and EOSUSDT end inside the out-of-sample window and D2 does not say what a held pair does when its data ends; and the 15th slot is a 0.19 percent margin (`M5p-021`). Nothing was changed to avoid them.

> **ANNOTATED AT P174 (C1): ALL THREE ARE RULED, BY R-PA (1), (2) AND (3), recorded verbatim in section 8.** BCHABCUSDT stays and the effective universe is 14; a pair whose data ends while held is sold at its last daily close less slippage and leaves the ranking; NEOUSDT stays at rank 15. **What survives:** the paragraph above as the record of what P173 found and left unchanged.

## 7. What is not decided here

The slippage value, the exact definitions of the weekly rebalance instant, the trailing-return window and the 20-week average, the treatment of the monthly deposits in the Sharpe calculation and the paper-test protocol belong to the pre-registration, which is written before any return is computed. The owner's legal check before real money (D6) is the owner's and is not something this repository can perform.

> **ANNOTATED AT P174 (C1): D7 TO D12, RECORDED VERBATIM IN SECTION 8, SETTLE MOST OF THE FIRST SENTENCE.** D7 fixes the weekly rebalance instant, the trailing-return window and the trend filter's average; D9 fixes the slippage value at 0.10 percent per side, with 0.25 percent as a sensitivity only; D10 fixes the capital, the deposits, the rate and time-weighted returns; R-PA (2) says what a held pair does when its data ends. **What survives:** the paper-test protocol, the owner's legal check, and the pre-registration as the document that fixes the remaining readings before any return is computed. The same annotation applies to D5's *"(value fixed in the pre-registration)"* for slippage, which D9 now fixes.

> **ANNOTATED AT P175 (C2): THE PRE-REGISTRATION IS COMMITTED, AND IT SETTLES THE REST OF THE FIRST SENTENCE EXCEPT WHAT SECTION 11 LISTS.** `docs/M5P_PREREGISTRATION.md` landed at `7b72130`, SHA-256 `2243332c8d15f64f62a1e5e5d63dcddfe2ff48d23c8b1430b8a94bf3e6c48403`, and fixes the in-sample window, the gates, the selection, the out-of-sample read, the sensitivities and the forward test's shape. **What survives:** the owner's legal check; the forward test's exact tooling, which is a later milestone's; and the readings section 11 records where the pre-registration is silent.

## 8. The owner's rulings and design choices of P174, verbatim

> R-PA  (1) BCHABCUSDT stays in the universe under D1; its data ends before the in-sample window, so the effective universe is 14. (2) A pair whose data ends while held is sold at its last daily close less slippage, and leaves the ranking. (3) NEOUSDT stays at rank 15 (D1 applied as written). (4) Disclosure: earlier families read BTCUSDT and ETHUSDT from 2024 on; buy-and-hold is a fixed benchmark, not a fitted strategy, and the out-of-sample report states this. (5) docs/RUN_LEDGER_M5P.md is M5p's own ledger. (6) Gates run one at a time.

> D7 Timing: the weekly decision at the Sunday daily close (00:00 UTC Monday); fills at Monday's daily open plus slippage; momentum is the close-to-close return over the lookback ending at that close; the trend filter compares BTCUSDT's Sunday close with the 20-week simple average of Sunday closes.

> D8 Rebalance fully to equal weight among the top k weekly; skip any order below the venue's minimum notional or lot step.

> D9 Costs: 0.10 percent fee and 0.10 percent slippage per side; 0.25 percent slippage reported as a sensitivity only.

> D10 Capital: 30,000 BDT at start and 10,000 BDT on the first day of each month, at a fixed 122 BDT per USDT; time-weighted returns.

> D11 A pair is ranked only once it has the full lookback of data.

> D12 No per-position stops; risk is diversification plus the trend filter.

R-PA (6) is the reading P173 took and P174 confirms: a gate is run one at a time, and no mutation survey of more than one spec is run at a time while the H7 bot runs.

## 9. Readings the executing session made at P174, where D7 to D12 and R-PA leave a rule open (each is the owner's to overrule)

The simulator and the momentum family are written to these rules, and `docs/RUN_LEDGER_M5P.md` section 6 works each fixture's outcome from them before any code exists.

> **ANNOTATED AT P174 RESUME (C1): THE HEADING'S *"each is the owner's to overrule"* IS NO LONGER OPEN. R-PB (section 10) RATIFIES E1 TO E11.** **What survives:** the readings as the rules the code follows, and R-PB's two additions: the decision-day offset is to be pinned by a fixture whose prices move within the week, and the BDT conversion rounds toward zero, pinned by an amount where rounding to nearest and rounding down differ.

- **E1 Calendar.** A decision day is a Sunday; the fill day is the next Monday. The decision reads only bars dated before the fill day, and the simulator hands the policy a view that raises on any later date.
- **E2 Rankable.** A pair is ranked at a decision only if it has a bar on the decision day, a bar exactly `lookback` weeks earlier (D11) and a bar on the fill day. Its momentum is `close(decision) / close(base) - 1`. Fewer than the full lookback of data, or no bar to fill at, means not ranked.
- **E3 Selection.** The top k by momentum, highest first. **A tie is broken by symbol, ascending in plain string order** (`AAAUSDT` before `BBBUSDT`). If fewer than k pairs are rankable, the rankable ones are held and the remaining slots stay in USDT; each held pair is sized at 1/k of equity, so the weight is not raised to fill the gap.
- **E4 Trend filter.** On a decision day the filter is the BTCUSDT Sunday close against the simple average of its last 20 Sunday closes, the current one included. A close equal to the average is not below it, so the strategy holds pairs. Fewer than 20 Sunday closes, or a missing one, makes the filter undefined, and **undefined means USDT**. The window is a parameter so a fixture can use a short one; the candidates use 20.
- **E5 Rebalance (D8).** At the fill day's open the equity is cash plus every holding valued at that open. Each selected pair's target is equity / k at that open. Sells are made first, in symbol order, and buys then follow in rank order. A sell that reduces a holding is rounded down to the lot step, and a sell to zero sells the whole holding. A buy is rounded down to the lot step and then capped by the cash left, rounded down again. An order whose rounded quantity is zero, or whose notional (quantity times the fill price, before the fee) is below the minimum notional, is skipped and recorded with its reason; the position then stays as it is.
- **E6 Costs (D9).** A buy fills at the open times (1 + slippage) and pays a fee of fee times the notional in USDT on top; a sell fills at the open times (1 - slippage) and the fee comes off the proceeds. The fee is taken in the quote asset; a base-asset fee, which the venue charges on a BUY, is not modelled, and the live block's base-quantity netting is not touched by this backtest.
- **E7 Data end (R-PA 2).** A pair whose last bar is before the dataset's last day is sold, if held, at its last bar's close times (1 - slippage), with the fee, whatever the minimum notional; that day's equity is after the sale. A pair whose last bar is the dataset's last day has not ended, it is at the horizon.
- **E8 Deposits and returns (D10).** A deposit is credited at the start of its day, before that day's fills. A day's time-weighted return is `equity_end / (equity_end_previous + deposit) - 1`, equity being cash plus holdings at the close; the first day's previous equity is zero. The cumulative return is the product of one plus each day, less one. Cash earns nothing.
- **E9 Deposit amounts (D10).** 30,000 BDT and 10,000 BDT at 122 BDT per USDT, each rounded down to eight places: 245.90163934 and 81.96721311 USDT. The initial deposit is on the start day; a monthly deposit is on the first day of every month after the start day, so a run that starts on the first of a month deposits once that day.
- **E10 The benchmark (D4).** Half of each deposit goes to BTCUSDT and half to ETHUSDT at that day's open, with the same costs and rules, on the day of the deposit; nothing is ever sold.
- **E11 No stops (D12).** There is no per-position exit other than the weekly rebalance and the data-end sale.

## 10. The owner's ruling R-PB, verbatim, recorded at the P174 resume

> R-PB  Readings E1 to E11 are ratified. The decision-day offset must be pinned by a fixture whose prices move within the week, so that deciding on any day other than the Sunday close changes the result; D7's timing is the look-ahead guard. BDT conversion rounds toward zero, pinned by a deposit amount where rounding to nearest and rounding down differ.

## 11. Readings the executing session makes at P175, where the pre-registration is silent (each is the owner's to overrule, and each is made before the runner exists)

The pre-registration is verbatim from the owner and is not edited by these readings. The runner, `scripts/m5p_evaluate.py`, is written to the pre-registration and to these readings, and `docs/RUN_LEDGER_M5P.md` section 12 records them with the predictions.

- **R-PC1 Invested week (gate a).** A rebalance week is a Monday from 2020-01-06 to the last Monday of the span, 208 of them in sample. It is *invested* if, after that Monday's fills, at least one pair is held. The holdings are replayed from the simulator's fills, so a position carried unchanged through a Monday counts.
- **R-PC2 The return series.** Every calendar day of the span, 2020-01-01 to 2023-12-31, 1,461 days, from the simulator's daily time-weighted returns (E8), a day in USDT being a zero. Converted from `Decimal` to `float` at one named function. The Sharpe is `sharpe_stats.sharpe`: mean over the sample standard deviation (`ddof` 1), no risk-free rate, annualised by the square root of 365.
- **R-PC3 N and V are decoupled in the deflated Sharpe ratio.** `sharpe_stats.deflated_sharpe` requires as many Sharpe ratios as trials, and the pre-registration asks for N = 227 with V taken from ten. The runner takes the expected maximum `SR0` from `sharpe_stats._expected_maximum_sharpe(srs, n)` and applies `deflated_sharpe`'s own closing expression; `sharpe_stats.py` is not edited, and a test pins the result equal to `deflated_sharpe` wherever `n` equals the number of Sharpe ratios. The module's private name is used for that reason and no other.
- **R-PC4 The six M5n daily Sharpe ratios** are the `sharpe_daily` fields of M5n's result file `data/n7/n7_result_P157.json`, SHA-256 `c64b98bca78f9c1bd32c4bc80390e0914eab2fb0a34e28655eaf3a42928fb679` (gitignored, local), embedded as constants to ten places, and a test pins each against `docs/research/LOG.md` Entry 8's annualised four-place figure. They were measured over `[2018-03-05, 2024-01-01)` on BTCUSDT and ETHUSDT, a different span and universe from M5p's; V pools them as the pre-registration says.
- **R-PC5 The bootstrap** is `stationary_bootstrap_bounds` with `p` of 1/20, 10,000 resamples and seed 20261121; gate (b) reads its `p5`.
- **R-PC6 The benchmark** is D4 and E10 through the same simulator, with the same deposits and the same costs as the candidate it is compared with, so a sensitivity compares like with like. Gate (d) is strict: a Sharpe equal to the benchmark's fails.
- **R-PC7 Selection.** A tie is exact equality of the annualised Sharpe. The order is the higher Sharpe, then more invested weeks, then the smaller k; a tie that survives all three (the same k, so different lookbacks) is INDETERMINATE and the run exits 1, as M5n's did.
- **R-PC8 A candidate with no variance** (every return zero, so it never held a pair) has no Sharpe and the run records no verdict and refuses, as M5n's did. It is not repaired.
- **R-PC9 The sensitivities** re-run all four candidates and the benchmark at slippage 0.25 percent and at fee 0.075 percent, judge each with the same code (V recomputed from that run's own four), and report which gates would flip. They are never read by the outcome.
- **R-PC10 The venue's rules** (lot step and minimum notional per pair, D8) are an input the pre-registration does not name. The runner reads `docs/research/m5p/RULES.json`, which **does not exist yet**; its SHA-256 must be recorded below like every other frozen file, so a run waits for the owner to say where the rules come from. UNMEASURED: how the venue's rules today compare with its rules in 2020.
- **R-PC11 The frozen set is wider than the two files P175 names**, because the verdict is a function of every file below, and a change to any of them after the pre-registration would change it without the pre-registration's text moving: the pre-registration, the runner, `sharpe_stats.py`, `ranking.py`, `rebalance.py`, `candidates.py`, the archive manifest `docs/research/m5p/MANIFEST_1d.jsonl` and `RULES.json`. The runner's guard refuses unless each has exactly one digest line below and its bytes in the working tree hash to it.
- **R-PC12 The data.** The runner opens only the zips the manifest lists, for months from 2019-07 to the month before 2024-01, checks each against the manifest's SHA-256 and row count before parsing, and parses `open_time`, `open` and `close` only. It refuses a span, a month or a row inside `[2024-01-01, 2026-10-01)` before any file is opened for it, and there is no flag, environment variable or configuration key that overrides it.

## 12. Frozen digests, read by the runner's guard from the charter at `HEAD`

A line below is read only if it is, whole, `M5P frozen digest <path> <sha256>`. The runner refuses unless each of the eight paths of R-PC11 has exactly one such line and the file hashes to it. A line is added as its file is frozen; none is edited, and a re-freeze is an amendment recorded beside this section.

M5P frozen digest docs/M5P_PREREGISTRATION.md 2243332c8d15f64f62a1e5e5d63dcddfe2ff48d23c8b1430b8a94bf3e6c48403
M5P frozen digest scripts/m5p_evaluate.py c86e0098a7f091f0c525aaeb238affb95345448d379df64d8f116bdde8bf27a4
M5P frozen digest src/trading_bot/backtesting/sharpe_stats.py 2b55991c0207fc2938e6f03b33e0b9cfec3754d486af7002d5adee4ee88dda82
M5P frozen digest src/trading_bot/backtesting/m5p/ranking.py 1b74af0e8e64b0862ab7907659b6f7b978178e8876a9cb2ac7bf752619ad548a
M5P frozen digest src/trading_bot/backtesting/m5p/rebalance.py afa7640af139dd655db3b784f1392ca3dac5a0829f1b7b94ca6afdad8cea76ae
M5P frozen digest src/trading_bot/backtesting/m5p/candidates.py f8ce479e0bd78babceb02d369530e1e341578a104bb13959a7df220706f4849d
M5P frozen digest docs/research/m5p/MANIFEST_1d.jsonl 005e4acaa384f5670e92e57338df2797e8b3f5fe24239a057b2d38d664be7603
M5P frozen digest docs/research/m5p/RULES.json c1ce440d70b66221ed5a0f49b4b6451c9f94437d54c5553f72544df6baa90a21

Recorded at P175 C5: the runner at `da19739` (its blob hashes to the digest above), the estimator module (equal to M5n's frozen digest, unedited), the three M5p modules and the archive manifest. **`docs/research/m5p/RULES.json` has no line and no file**: R-PC10 makes it the owner's to supply, and until its digest line is recorded here the runner's guard refuses every run with `digest_line_missing` for that path. A line is the owner's to add, and adding it is the last step before the one in-sample run.

## 13. Closing: M5p is CLOSED, FAIL at the in-sample stage, recorded at P180 (R-PG)

**STATUS: CLOSED, FAIL.** Sections 1 to 12 above are left as written and are the record of their own dates; this section annotates and does not edit them. The one in-sample run was made at HEAD `4498ac5` and its result committed at `65a5860` (`docs/research/m5p/RESULT_IN_SAMPLE.json`, SHA-256 `c469d306dc04d6e5ee67929e66be190bafa3ae6c32f4fccbbc371f8b9cb502b5`): outcome FAIL, no candidate selected, every candidate failing gate (c) only. The owner's R-PG accepts it, and the window `[2024-01-01, 2026-10-01)` stays unread by M5p. The closing record is `docs/RUN_LEDGER_M5P.md` section 21, which quotes R-PG and R-PH verbatim; the trial ledger carried forward is 227.

**The three statements `M5p-084` named as false, each quoted with its correction.** The runner is frozen and the pre-registration is fixed, so none of the three is edited in place.

1. **Section 11, R-PC10:** *"The runner reads `docs/research/m5p/RULES.json`, which **does not exist yet**"*. **It exists.** `docs/research/m5p/RULES.json` was committed at `8b48c44` under R-PD, SHA-256 `c1ce440d70b66221ed5a0f49b4b6451c9f94437d54c5553f72544df6baa90a21`, and the guard accepted the eight paths before the run.
2. **The paragraph after section 12's digest lines:** *"`docs/research/m5p/RULES.json` has no line and no file"*. **Eight digest lines are recorded**, the eighth being that file's, committed at `8b48c44`; the paragraph is the record of P175's state.
3. **The runner's docstring**, `scripts/m5p_evaluate.py`: *"which does not exist until the owner supplies it"*. **Stale, and left unedited because the runner is frozen** by its digest; the guard would refuse an edited tree.

**Two further statements this closing makes stale, annotated and not edited.** (a) The STATUS line at the head of this file, *"STATUS: DRAFT."* with *"Nothing here has been run on a return"*: the in-sample run was made and its result is committed. (b) Section 2's *"A PASS leads only to a forward paper test on Testnet (D6), never straight to real money."*: the pre-registration, which fixes the stages, places one out-of-sample read of the selected candidate between an in-sample PASS and any forward test (its items 4, 5 and 7), and R-PF 5 rules that the pre-registration governs over this section (`M5p-089`). An in-sample PASS authorises nothing by itself.

**What survives.** D1 to D12, R-PA, R-PB, readings E1 to E11 and R-PC1 to R-PC12 as the rules the run followed. R-PG 2: no gate, threshold, pool or candidate is revisited after the result, and any change to the deflation method applies only to a future family, by a charter written before that family's data is touched. R-PH: strategy research is paused and no new research family is chartered before the owner decides again, after H7b and the owner's legal check; the live-trading block stays armed.

