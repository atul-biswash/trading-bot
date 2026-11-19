R-M5P  This file is the M5p observation ledger, opened at P173 (docs/M5P_CHARTER_DRAFT.md section 5, reading R4). Its sections are numbered from 1. Every citation of a ledger section names its file: 'RUN_LEDGER_M5P section N' is section N of this file, 'RUN_LEDGER section N' is section N of docs/RUN_LEDGER.md, which keeps M5o's records. An observation log only adds: a section is annotated, never rewritten.

## 1. M5p P173: the predictions for the archive listing, the frozen universe and the download, written before any listing, volume or archive was read (P173 C2, R-T, R-DQ)

An observation log, so this section only adds. It is committed before the listing request is made, before `scripts/m5p_universe.py` exists and before any archive is downloaded, so each figure below is a prediction and not a description. P173's halts were checked first: the branch is `main`, `git status --porcelain` is empty and HEAD was `9a7339f` (P173 C1) on `1508d33`, which is pushed (`git rev-list --left-right --count @{u}...HEAD` read `0 0` before C1). No command in the plan touches the H7 clone at `F:\trading bot\deploy\97d5ba63d471`, its store or the Testnet account; every request is an unkeyed GET to the public archive (`data.binance.vision`); and nothing computes or prints a return, price change, Sharpe or P&L. The one order change from P173's list is deliberate: P173 lists the listing (step 2) before the predictions (step 3), and the predictions are written first here because a prediction made after seeing the listing is not one.

### What the owner's rule is, and the readings it needed

Charter readings R1 to R3 (`docs/M5P_CHARTER_DRAFT.md` section 5) are in force: a pair is "listed before 2019-10-01" if its first monthly 1d archive is a month at or before 2019-09; the mean daily quote volume is the 92-day sum over 92 with a missing day counted as zero, and the mean over present days is computed beside it as a sensitivity; the exclusion table is frozen against symbol names before any volume is read.

### The predictions

| | Prediction |
|---|---|
| a | **Listing filter.** The USDT-quoted spot symbols with a monthly 1d archive whose first month is at or before 2019-09, delisted ones included, number **about 60 (range 45 to 85)**. REASONED from memory of Binance's USDT market by that date; the instrument is the archive's own bucket listing, taken once. |
| b | **Exclusions that apply.** Stablecoin bases only: of USDC, TUSD, PAX, USDS, USDSB and BUSD, **about 5 (range 3 to 6)** have a USDT pair in the filtered list. **Fiat-pegged: 0. Wrapped: 0. Leveraged: 0** (the BTCUP and BTCDOWN family opened in 2020). The table is not widened to meet the prediction: a base asset outside the frozen table is included. |
| c | **The frozen top 15.** BTCUSDT is rank 1 and ETHUSDT rank 2. At least **12 of these 14** are in the top 15: BNBUSDT, XRPUSDT, EOSUSDT, LTCUSDT, TRXUSDT, BCHABCUSDT, ADAUSDT, BCHSVUSDT, ETCUSDT, XLMUSDT, LINKUSDT, NEOUSDT, ATOMUSDT, ONTUSDT. |
| d | **The sensitivity.** The top 15 by the mean over present days equals the top 15 by the 92-day mean, as a set. REASONED: the ranked pairs traded every day of the window. |
| e | **A delisting inside the universe.** BCHABCUSDT, which the venue renamed in November 2019, is **in** the top 15 and its archive **ends within the window or just after it**, so under D1's "a pair stays in the test until its data ends" it contributes a few months at most. This is a consequence of the rule as the owner wrote it and is recorded for the owner, not repaired here. |
| f | **The download.** 17 series (15 universe pairs, with BTCUSDT and ETHUSDT already among them if they rank, so **15 to 17 distinct series**), from 2019-07 to 2026-10, 88 monthly months per series at most. **Between 1,100 and 1,496 files**, the shortfall being pairs listed after 2019-07 and pairs whose archives end early. **Every file's SHA-256 equals its published `.CHECKSUM`: 100 percent**, with no retry that changes a digest. |
| g | **Gaps.** Months absent from the middle of a live series: **0**. Days absent from the first and last bar span of a series, over the months present, excluding the end of a delisted series: **0 to 10 in all**. |
| h | **No price column is read.** The universe script reads two columns of the 1d archive, `open_time` and `quote_asset_volume`, and a test with poisoned price columns passes; the download's manifest builder reads `open_time` only. |

### The prediction rule in force

A prediction that comes out wrong in either direction is recorded as a finding with its reach diagnosed; none is changed after the fact. A code or test commit passes the full bare gate, with the testnet slots blanked so that no venue call can occur, before it is made (R-DQ clause 2). No mutation survey and no parallel test run is made while the H7 bot runs.
