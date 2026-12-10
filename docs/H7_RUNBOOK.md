# H7 runbook: a supervised Testnet run with owner-induced faults, and three owner-authorised probes

**Status: written at M5o P171 (the second prompt of that number), before any H7 run.** Nothing in it has been
run against a venue. Every command is for the OWNER to run; the executing session runs none of them, makes no
venue call, and never passes `--authorised`. The rulings it rests on are recorded in
`docs/M5O_CHARTER_DRAFT.md` section 23 (R-OI-3 and the H7 scope) and the design in `docs/RUN_LEDGER.md` section
136. **Testnet only, always:** live trading stays blocked (`CLAUDE.md`, the live-trading block) and nothing here
lifts it.

> **UPDATED AT M5o P172, BY R-OI-4 (`docs/M5O_CHARTER_DRAFT.md` section 24); WHAT IT MAKES FALSE IS CORRECTED IN
> PLACE BELOW AND LISTED HERE.** (1) The override lives in a **tracked `config.h7.yaml` launched with
> `--config`**, so **no commit to `config.yaml` is needed** and sections 3 to 5 lose the commit-C route (the tree
> allows it: `docs/RUN_LEDGER.md` section 139 part 1 cites the lines). (2) *"the executing session runs none of
> them ... and never passes `--authorised`"* is **superseded for the three probes of P172 only**: the owner's
> P172 prompt authorised the executing session to run them once, from the development tree, and their results
> are recorded in `docs/RUN_LEDGER.md` sections 140 onward; every later run is the owner's own. (3) The probes
> must **finish flat before the H7 bot's first boot** (section 6). (4) `order_placed` now carries
> `protective_quantity` (section 11, A1). (5) The deployment clone was built at P172 from the LOCAL repository
> because the prompt forbade a push; section 3 says what the owner does about that.

## 1. What H7 measures, and what it does not

H7 exists because M5o built a great deal that no venue has answered (`docs/RUN_LEDGER.md` section 135 part 7).
It has three parts, and the third is not a build item.

| Part | What | Where it is measured |
|---|---|---|
| **(A)** | A supervised Testnet run, with the owner inducing faults, on a **Testnet-only commission-rate override** so the netting paths of H4 run on a venue that charges nothing | sections 3 to 10 |
| **(B)** | Three owner-authorised Testnet probes: a standalone OCO for base the account holds (with duplicate-id and sibling-expiry behaviour); a sell, a stop and an OCO larger than the base held; a cancel-then-re-place across a restart | section 6 |
| **(C)** | **Not measurable on Testnet, deferred to the owner's OR-3 decision:** a BUY's fee taken from the base and its amount, the BNB fee mode, a quote-asset commission | section 12 |

**What the override can and cannot do.** Testnet charges commission of zero on every fill ever captured. With
`exchange.testnet_commission_rate_override: 0.001` the bot SIZES the protective legs as though a base-asset
commission of 0.1 percent would be taken: each leg rests for `floor_to_step(quantity x 0.999)`, and the
difference between what is held and what the legs cover is **persisted residue** (`entry_dust`). The venue then
takes no commission, so **held is never below the protective quantity and the settlement correction (cancel the
list, re-place at held) does not fire.** What the run exercises is the other half of H4: legs that cover less than
the position, the residue, the exit that sells held, and a stop that fills the netted quantity and leaves the rest
(U10's shape, H5's path). The correction itself is exercised only by the oversize and replace probes, and only as
placements.

## 2. Before anything: checks to run first

Each is a command whose verdict you read before the next step. **A precondition that shares a command chain
with the action it gates is not a gate** (`CLAUDE.md`, `M5f-094`), so each is its own invocation.

1. **The repository is clean and on the commit you mean to deploy.**

   ```bash
   git status --porcelain
   git rev-parse HEAD
   ```

   The first prints nothing; the second prints the SHA you will record as the run's `code_commit`.
2. **That commit's bare gate is green** (the executing session's last gates are recorded in `docs/RUN_LEDGER.md`
   section 137 for P171 and sections 140 and 144 for P172: **6510 passed, 4 skipped at `ea8f767`, the last commit
   that carries code or configuration**). Do not deploy a commit nobody gated.
3. **No bot is running.** The instance lock excludes two bots started from the SAME directory, and **no lock
   spans two clones or a clone and the development tree**, so the check is yours:

   ```powershell
   Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' } | Select-Object ProcessId, CommandLine
   ```

   It lists no `-m trading_bot run`. Run it again immediately before you read any clone's files.
4. **The Testnet keys are in `.env`**, in the Testnet slots only (`BINANCE_TESTNET_API_KEY` and
   `BINANCE_TESTNET_API_SECRET`). No live slot is read anywhere in `src/`.
5. **A recent Testnet account read shows what the account holds.**
   `python scripts/check_testnet.py --symbol BTCUSDT --candidates BTCUSDT,ETHUSDT` (it reads only) before the run
   and after each probe. Note the base balances: the boot snapshots any base you hold as
   **unmanaged** (counted toward equity, never adopted), and the base reconciliation counts it.

## 3. The deployment

**A clone pinned at an immutable pushed commit, with its own non-editable venv**, exactly as `CLAUDE.md`'s
*THE DEPLOYMENT INSTALL* steps 1 to 9 prescribe and as S4's clone was built. The refusal in `main` accepts no
other shape (`install_kind=vcs`, `code_intact=true`, `checkout_dirty=false`, `commits_agree=true`,
`config_tracked=true`). In order:

1. **The configuration is already committed**: `config.h7.yaml` is tracked at the repository root (section 4),
   so nothing of yours is needed first. **F is the commit the clone is pinned at**: the commit BEFORE the
   ledger section that records the clone (`docs/RUN_LEDGER.md` section 144 names F and the clone's path). F
   differs from `ea8f767`, the last commit that carries code or configuration, by documents only, and the docs-only
   commit G after F (the ledger's record of the build) adds nothing the clone runs. **The boot's refusal on a
   modified or untracked config is unchanged**: it accepts this file because it is tracked, not because of its
   name.
   **The "pushed" half is yours.** P172 forbade a push, so the clone was built from the LOCAL repository, and the
   doctrine's guarantee that the run's commit exists on GitHub is not met until you run `git push` for F (and G).
   Provenance does not check the push; the clone's checkout is F whether or not it has been pushed.
2. (How the clone was built at P172, and how to rebuild one.) Clone, check out F detached, give it its own venv
   inside the clone as `.venv`, and install by commit, not editable:
   `pip install "binance-trading-bot @ git+file:///<clone>@<F>"`. Under
   `F:\trading bot\deploy\<first 12 of F>`. Show that `trading_bot.__file__` resolves INSIDE the clone with the
   clone's own interpreter. ANNOTATED AT P172 C12 (section 144, `M5o-467`): `requirements.txt` pins direct
   dependencies only, so install the requirements and then the package under `-c <constraints>`, the constraints
   being the development venv's `pip freeze`; the clone built at P172 matches that freeze package for package.
3. **Copy `.env` to the clone's root by hand.** `.env` is gitignored and no clone carries it.
4. **The store.** A first H7 boot wants a fresh store, so there is none to copy: `data/state.json` is absent in a
   new clone, and the boot's orphan scan is skipped on a missing store (`boot_orphan_scan_skipped`). **If you
   prefer to carry the account's existing store**, copy it from the clone the bot last ran from, show the two
   SHA-256-equal and retire the source, per `CLAUDE.md` step 5 and the C33 schema step (the clone's
   `SCHEMA_VERSION` must be at least the file's `"schema"`; this tree's is 12).
5. Only one deployment clone runs at a time on one account, and `docs/RUN_LEDGER.md` records which.
6. **Before any evidence is read, record the run's start** in `docs/RUN_LEDGER.md`: `code_commit`,
   `config_sha256` and the UTC instant, all three from the `boot_provenance` line of the first run boot. That
   instant is **T0**.
7. Log captures and census tools read `<clone>\logs\trading_bot.log`, never the development tree's.

## 4. The configuration

The file is **`config.h7.yaml`, tracked at the repository root** (`config.yaml` is not edited). It is a copy of
`config.yaml`'s values as committed at `02665be` plus a header and one key, and tests pin the values this section
names from the file's own text (`tests/unit/test_config_h7.py`): **BTCUSDT on 1m and ETHUSDT on 5m,
`sma_crossover` 20/50, fixed fraction 0.02, a 2 percent stop and a 4 percent take-profit (an OTOCO), at most 3
open positions, `max_position_staleness_s: 180`, `dispatch_deadline_s: 9.0`, `reconcile_deadline_s: 2.3`.** S4 ran
this configuration to 313 bookings in 22 days, about 14 a day, so 60 bookings take about four days and the stop
rule's five-day floor binds first.

**The one addition, under the `exchange:` block:**

```yaml
exchange:
  name: binance
  recv_window_ms: 5000
  requests_timeout_s: 10
  rate_limit_safety: 0.9
  testnet_commission_rate_override: 0.001   # TESTNET ONLY; a fraction, so 0.1 percent
```

- `0.001` is 0.1 percent, the figure the S4 report's `fee_percent: 0.1` already uses for a taker.
- The key is **refused at boot under any mode but `testnet`** (`ConfigError`, before the store is read, the lock
  taken or any venue call made), and is logged at boot as one `WARNING` (`commission_rate_override`) carrying the
  rate and both symbols. **Read that line in the first minute of the run:** it is the proof the override is in
  force, and its absence means it is not.
- Under the override the commission-rate book makes **no** venue call and has no 24-hour alarm.
- **Leave everything else alone.** Raising the rate, adding a pair or changing a risk number changes what the run
  can be compared with (`docs/RUN_LEDGER.md` section 136, question 1).

## 5. The launch

From the clone, with the clone's own interpreter and no other (a development venv with an editable install would
run the development tree's code while looking like the pinned commit):

```powershell
Set-Location "F:\trading bot\deploy\<first 12 of F>"
& ".\.venv\Scripts\python.exe" -m trading_bot --config config.h7.yaml run --mode testnet
```

**`--config` is a GLOBAL flag and goes BEFORE `run`** (`main.py:81-88`); written after `run` it is a usage error.
A relative path resolves against the working directory, which is the clone's root, so it names the clone's own
tracked file.

Check, in the first minute, in `<clone>\logs\trading_bot.log`:

| Line | Must say |
|---|---|
| `event=boot_provenance` | `verdict=accepted`, `code_commit` equal to F, **`config_path` ending `config.h7.yaml`**, `config_tracked=true`, and a `config_sha256` you record as the run's |
| `Starting in TESTNET mode` | the mode |
| `event=commission_rate_override` | `rate=0.001`, `symbols=BTCUSDT,ETHUSDT`, level WARNING |
| `boot_*` lines | none that refuse; an empty store logs `boot_orphan_scan_skipped` once |

A refusal at boot prints its reason and exits; read it, do not work around it.

## 6. The probes (B): authorise, run, record

**Run them BEFORE the run's first boot, and finish flat** (R-OI-4 (4)): no open order and no open list from a
probe, each base asset's free and locked balance as it was before it (a residue under one lot step named). A probe
whose leg FILLS leaves a filled SELL carrying the bot's `tb1-` ids, which the next boot's orphan scan reads as an
**orphan sale** (`boot_orphan_sale`, a `CRITICAL`). A first boot with no store skips that scan. **The three
probes of this run were made at P172 on the owner's authorisation in that prompt** (`docs/RUN_LEDGER.md` sections
140 onward); the sequence below is the owner's procedure for any later run. The bot must not be running. **The probe's instance lock is the launch
directory's** (`logs/.bot.lock`, relative to where you run it), so it does NOT exclude a bot running from a
deployment clone: section 2's check 3 (no `-m trading_bot run` in the process list), run immediately before each
probe, is the only guard.

**The authorisation step, for each probe separately.** The scripts refuse to place anything without
`--authorised`, which is YOURS to type per run and is never a default. The sequence for each:

1. **Dry run first**, from the development repository root, and read the requests it prints:

   ```bash
   .venv/Scripts/python.exe scripts/probe_h7_oco.py --dry --exchange-info-root <store root> --price <BTCUSDT price> --free-base <your free BTC>
   ```

   `--exchange-info-root` is the store `scripts/download_exchange_info.py` wrote (it holds
   `_exchange_info/testnet/BTCUSDT.json` with its `.sha256`); `--price` is a recent BTCUSDT price from
   `check_testnet.py`. Nothing is read from a venue and no client is built.
2. **Write the authorisation** where the record is kept (`docs/RUN_LEDGER.md`): the probe's name, the UTC
   instant, and that you read the dry output. **The executing session does not pass `--authorised`.**
3. **Run it for real**, with `--authorised` and the same arguments but not `--dry`. It takes the launch
   directory's instance lock, connects to Testnet (the mode is a literal in the script; there is no `--mode` flag), places only what the dry
   run printed, and cancels what it placed in a `finally`.
4. **Check the account is as it was found**: `check_testnet.py` again, the open orders and lists as before, the
   base balance as before (a residue under one lot step is reported by the probe and is expected, not a defect).

| Probe | Command (real mode adds `--authorised`; drop `--dry`) | What it measures |
|---|---|---|
| `probe_h7_oco.py` | `--symbol BTCUSDT --wait-s 900` | the OCO wire; a byte-identical resubmission while live (an OTOCO's is refused `-2010 'Duplicate order sent.'`); a leg's fill and whether its sibling expires |
| `probe_h7_oversize.py` | `--symbol BTCUSDT` | a LIMIT sell, a STOP_LOSS_LIMIT sell and an OCO each ONE STEP above the free base, at prices that cannot fill or trigger: the venue's code and message for each |
| `probe_h7_replace.py` | `--phase cancel`, then later, in a NEW process, `--phase replace --state <same file>` | what the venue reports of a cancelled list after the placing process has ended, and whether the generation-2 re-place under the same entry bar time is accepted |

**Two cautions the scripts state and this repeats.** The OCO probe cannot FORCE a leg to fill: its legs sit 0.05
percent either side of the market and it waits `--wait-s`; a window with no fill reports the sibling expiry
**UNOBSERVED** and cancels, and you may run it again. And the replace probe's two phases are two processes on
purpose, because the gap between them is the restart being measured; a real run of `--phase both` is refused.

## 7. The daily check

Once a day, from the development repository root (it reads the clone's logs by copying bytes; it touches nothing
in the clone):

```bash
.venv/Scripts/python.exe scripts/h7_daily.py --clone "F:\trading bot\deploy\<first 12 of F>" --t0 <T0 as 2026-11-..T..:..:..Z>
```

It writes a freeze (the log family, hashed) and a report under `F:\trading bot\scratch\h7\<UTC date>\` and states
no verdict. Read it top to bottom:

| Section | Read it for |
|---|---|
| bot process | the last pid alive as a `run` process; the log's last line not older than a few minutes |
| boots | one `run` boot since T0 plus one per restart YOU induced; any other is a finding |
| the M5o census | whole closes and deferred bookings (the bookings), parts, dust, orphan sales (must be **0** unless a probe ran), OUTSTANDING pending records (must reach 0), the **anomalies** (must be 0) and the frozen census's own figure beside this one |
| what the run is watching | each family's count and LAST occurrence; **`orders placed` and `orders placed, netted` (the `order_placed` lines carrying `protective_quantity`) should be EQUAL while the override is in force: a placement that is not netted is a finding**; the `latches` rows, `base mismatch persistent` and `fee asset blocked` must be 0; `feed backfilled` should follow every induced network cut |
| CRITICAL lines | every one is read by a person the day it appears |
| stop rule | days against 5 and 10, bookings against 60, no verdict |

**Read the daily report against section 11's table, not against your impression.**

## 8. The fault schedule (the owner performs these)

One fault at a time, at least an hour apart, each recorded in `docs/RUN_LEDGER.md` with its UTC start and end
BEFORE the evidence is read. Do not induce a fault in the first four hours: the run needs a quiet baseline to
compare against.

| # | Fault | When | How |
|---|---|---|---|
| F1 | **A 2 to 3 minute network cut** | after the first position is open and held, on day 1 | disable the network adapter (or pull the cable) for 150 to 180 seconds, then restore it. Do not stop the bot |
| F2 | **A hard kill with a position open** | day 2, with a position open and no `CRITICAL` outstanding | `Stop-Process -Id <the run pid> -Force` (the pid is in the log and in `h7_daily`'s report); then start the bot again with the section 5 command, within a few minutes |
| F3 | **A restart during a pending settlement, IF one occurs** | when the daily report or the log shows `entry_settlement_pending`, `close_booking_pending` or `boot_booking_restored` with the record still OUTSTANDING | kill the run process as F2, restart. **You cannot schedule this**: if no pending settlement appears in the whole run, F3 is **UNMEASURED**, and the pass/fail table says so |

A fault that lands when a protective leg triggers is not a defect of the schedule; the log decides what
happened. A fault that coincides with a `CRITICAL` is a reason to stop and read, not to continue.

## 9. What each fault should produce in the log

These are what the code is written to produce. **A line absent is a finding; a line present that is not listed is
read, not assumed benign.**

| Fault | Expected, in order | Must NOT appear |
|---|---|---|
| **F1** network cut | the stream's reconnect (`stream_transient_error` and the stream's own reconnect lines); `feed_silent` (WARNING) after the silent interval, then `feed_resumed`; on the first bar after: `bars_gap_detected missing_bars=` 2 or 3 on the 1m pair and 0 or 1 on the 5m pair; **`feed_backfilled` with `mode=insert`, `bars=` the missing count and `still_missing=0`** (H6); possibly `buy_refused_bars_gap` for BUYs on the pair while the gap spans the window, ending with `bars_contiguous_again`; reconciliation passes resume | `feed_backfill_failed`; `feed_silent_critical`; `collaborator_failed`; a `CRITICAL` |
| **F2** hard kill | no `engine_stopped` (a kill writes none) and the log's last line before it; then `boot_provenance verdict=accepted`; `boot_position_restored` for each open position; `boot_positions_resolved`; **`reconciliation_pass` with `states="active=1"` on the first candle** (the protection is found resting); if a leg triggered while down, `boot_exit_booked` ledger-only | `boot_position_dropped`, `boot_orphan_sale`, `boot_symbol_blocked` for a symbol the bot holds, a `CRITICAL`, entries refused beyond the first reconciliation |
| **F3** pending settlement | `boot_position_restored` (an entry pending settlement) or `boot_booking_restored` (a sale owed to the books); then, within the retry bounds, `entry_settled_late` or a `close_booked` line carrying `booked_after_pending=True` for **the same order id** | an OUTSTANDING pending record at the run's end; `close_booking_abandoned`; `entry_settlement_abandoned` |

## 10. The stop rule

**Stop when at least 5 days AND at least 60 bookings have passed since T0, or when 10 days have passed,
whichever comes first.** A booking is a whole close or a deferred booking (parts, dust closes and orphan sales
are counted and shown and are not bookings here; the owner may rule otherwise). `h7_daily.py` states each
figure and **never says the run has ended**.

To stop: press Ctrl+C in the bot's console, which logs `engine_stopped clean_shutdown=True`. Then run
`h7_daily.py` once more (its freeze is the run's final capture), read `check_testnet.py` (the venue should be flat
or hold only what you held before), and record the capture's SHA-256, the stop instant and the figures in
`docs/RUN_LEDGER.md`. **Do not delete or edit the clone's `data/state.json` or logs.**

## 11. Pass or fail, behaviour by behaviour

A behaviour is **PASS** only when the stated observation is made and **FAIL** when the stated contrary
observation is made. Anything else is **UNMEASURED**, which is an honest answer and not a failure. Each row
names the reader of the evidence.

### (A) The run

| # | Behaviour | PASS | FAIL | UNMEASURED |
|---|---|---|---|---|
| A1 | the protective legs are netted at placement | for every position opened, **its `order_placed` line carries `protective_quantity` equal to `floor_to_step(quantity x 0.999)`** (the line's own `quantity` is the entry), `data/state.json`'s record carries the same, and the legs' `origQty` at the venue (read the file and the venue UI or `check_testnet.py`) equal it | any placement whose line omits `protective_quantity`, or a record with it null or equal to `quantity`, while the override line was in force | no position opened |
| A2 | the residue is persisted | each such record carries `entry_dust` equal to `entry_held - protective_quantity` (zero only if the step swallows it) | `entry_dust` zero or absent where the arithmetic says positive | as A1 |
| A3 | a stop-out of a netted position is booked once, whole | `exit_part_booked` for the leg's executed quantity, then the remainder sold or closed as dust (`remainder_sale_sent`, `close_booked` or `close_dust_booked`), the position gone, the census with **0** anomalies and each sale order id booked once, and the realised figures equal to the venue's own fills (compare by hand against `get_my_trades`) | a sale booked twice, a position left open after its sale, a realised figure that disagrees with the venue's fills | no stop-out occurred (take-profits fill whole legs of the netted quantity and also leave the remainder, so this needs a take-profit OR a stop) |
| A4 | the base reconciliation holds | `base_check` lines each hour; **no** `base_mismatch_persistent` (CRITICAL) | one `base_mismatch_persistent` the books do not explain | the check skipped every hour (a position always in flight) |
| A5 | F1: the feed hole is repaired | `bars_gap_detected` then `feed_backfilled` with `still_missing=0`, no `feed_backfill_failed`, the pair's window contiguous again | `feed_backfill_failed`, or a gap never closed | the cut missed every bar (a cut under about 60 seconds on 1m may) |
| A6 | F2: a hard kill restores | `boot_position_restored` per open position and `states="active=1"` on the first candle, no `CRITICAL`, the position still booked correctly at its exit | a dropped position, an orphan sale, or protection reading untrusted for more than one pass | no position open at the kill |
| A7 | F3: a pending settlement survives a restart | the same order id is OUTSTANDING before the kill and booked after, once | an OUTSTANDING pending record at the run's end, or the booking made twice | no pending settlement occurred |
| A8 | nothing new went wrong | the census has 0 anomalies and the run holds no unexplained `CRITICAL` | any other | |

### (B) The probes

Each probe's PASS is **that it ran to its end, left the account as it found it, and recorded the venue's answers
verbatim.** The answers themselves are findings; the rows below say what each answer means for the code.

| # | Behaviour | Answer | Meaning |
|---|---|---|---|
| B1 | the OCO is accepted at `POST /api/v3/orderList/oco` with the ten keys `oco_request_to_params` writes | accepted | the correction's primary path is viable |
| | | refused | the correction falls to its MARKET-sell fallback every time; the refusal text is the finding |
| B2 | a byte-identical OCO is refused while the first is live | `-2010 'Duplicate order sent.'` | OCO re-places are idempotent by the venue, as an OTOCO's |
| | | accepted | OCO lists are not deduplicated; the recovery rule for an OCO needs its own Phase 1 |
| B3 | one leg's fill expires its sibling | sibling `EXPIRED` or `CANCELED` | `M5k-080`'s observation holds for an OCO |
| | | sibling live | **a resting sell for base already sold that nothing watches**: stop and report |
| | | no leg filled | UNOBSERVED; run again |
| B4 | the oversize LIMIT sell, STOP_LOSS_LIMIT sell and OCO | each refused (the code and message recorded) | the venue refuses a leg larger than the free base at placement |
| | | any accepted | the venue accepts it and the refusal, if any, comes at the trigger: the netted-leg design needs the second measurement |
| B5 | a cancelled list is visible, and a generation-2 re-place is accepted after the placing process ended | the list reads `ALL_DONE`/cancelled by `get_all_order_lists`, its legs read terminal, and generation 2 is accepted | the boot's `RestoreAndClose` reads what the venue says |
| | | generation 2 refused | the re-place after a restart needs another path; record the text |

## 12. What the run cannot show (C), and who decides

Not measurable on Testnet, and **deferred to the owner's OR-3 decision**; nothing here claims to measure them:

1. **A BUY's commission taken from the base asset, and its amount.** Every Testnet fill charges zero.
2. **The BNB fee mode**: what a BNB-paid entry's `myTrades` carries, and the fee-asset block's detection on a
   real fill (the block is tested against scripted fills only).
3. **A quote-asset commission** and the affordability allowance's fit against a real debit.

**Live trading stays blocked by exactly these** (entry-fee deduction and base-quantity netting are unproven
against a fee-charging venue). H7 does not lift it.

## 13. After the run

Record in `docs/RUN_LEDGER.md` (an observation log: add, never edit): the run's T0, `code_commit`,
`config_sha256`, the stop instant, the final capture's SHA-256, each fault with its UTC start and end, the
probes' authorisations and verbatim answers, and each row of section 11 as PASS, FAIL or UNMEASURED with the
line or figure it rests on. **Read nothing as evidence until the run's start and every fault are recorded.**
Then retire the clone as `CLAUDE.md` step C38 prescribes (rename the directory and its `.venv`; no shell may be
inside it).

## 14. Closing record, written at P176: H7 closed INCOMPLETE (R-OK)

Appended after the run; **nothing above this section is edited.** The timeline, the final census, the three rulings and the findings are in `docs/RUN_LEDGER.md` sections 145 and 146.

- **H7 closed INCOMPLETE under R-OK.** The stop rule's "10 days elapsed" was met on paper only, and the bot made 22 of the 60 bookings. Nothing in the closing says H7 passed, and no row of section 11 is marked here.
- **F2 was not performed: a deviation under R-OJ.** The fault was suspended pending a read-only report, and R-OL item 1 keeps the suspension as recorded.
- **Two unplanned stops occurred.** Stop 1 was a power loss after the last line at 2026-11-21T02:00:00Z, with no shutdown line. Stop 2 was a SIGINT at 09:06:20Z followed by a Windows restart request (System event 1074, User32) at 09:06:28Z, and `engine_stopped` was never reached. The origin of the SIGINT is unmeasured.
- **H7b is required before M5o closes as PASS** (R-OK item 5), with the dust fix, the `h7_daily` fix, the corrected kill step below and a heartbeat line. It runs only on reliable power (a UPS or a VPS), with Windows Update paused and automatic restarts off for the run. Its scope is `docs/M5O_CHARTER_DRAFT.md` section 25, and its runbook is H8c's.

### The F2 kill step is superseded for any future run

Section 8's F2 row reads `Stop-Process -Id <the run pid> -Force`. **That step is superseded.** R-OK records that it can leave an orphaned interpreter, which is two bots on one account (finding `M5o-481`, REASONED: on Windows the venv `python.exe` is a launcher whose interpreter is a child process with a different pid, so killing one pid can leave the other alive). The step for any future run is:

1. **Find the interpreter.** It is the child of the launcher. In boot 1 the bot logged pid 3324 and the launcher, the Windows venv launcher, was pid 4052; a separate interpreter pid was never observed in a process listing, so read the listing and do not assume the logged pid is the interpreter's. The interpreter's command line carries `-m trading_bot` and `run`.
2. **Stop the interpreter:** `Stop-Process -Id <interpreter pid> -Force`.
3. **Confirm both are gone:** `Get-Process -Id <interpreter pid>,<launcher pid>`. It must report that no process was found for each. **If the launcher remains, kill it** (`Stop-Process -Id <launcher pid> -Force`) **and confirm again.**
4. **Only then relaunch** with the section 5 command. No second interpreter may exist for the account when the new one boots.

This step was written at P176 and **has not been run**: P176 started no process, so it is a procedure and not a measurement. H8c's runbook for H7b restates it with its prerequisites.
