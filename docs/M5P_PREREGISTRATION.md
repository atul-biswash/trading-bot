# M5p pre-registration

1. **Unit.** Each candidate (D3) is one portfolio over the D1 universe (14 effective pairs, R-PA). It yields one daily time-weighted net return series in USDT, annualised over 365 days. In sample: [2020-01-01, 2024-01-01), first rebalance Monday 2020-01-06.

2. **Costs.** D9: 0.10 percent fee and 0.10 percent slippage per side decide every verdict. Sensitivities, reported and never deciding: slippage 0.25 percent; fee 0.075 percent.

3. **In-sample gates.** A candidate passes if all hold: (a) invested in at least 52 rebalance weeks; (b) the stationary-bootstrap 5th percentile of its annualised net daily Sharpe is above 0 (expected block length 20 days, 10,000 resamples, seed 20261121); (c) its deflated Sharpe ratio exceeds 0.95, with N = the cumulative trial ledger total plus 4 and V = the sample variance of the daily Sharpes of every trial with one in the repository (M5n's six and M5p's four), daily skew and non-excess kurtosis as at M5n; (d) its annualised net daily Sharpe exceeds the D4 benchmark's over the same span.

4. **Selection.** The passing candidate with the highest in-sample annualised net daily Sharpe; ties by more invested weeks, then smaller k. If none passes, M5p records FAIL and [2024-01-01, 2026-10-01) stays unread by M5p.

5. **Out of sample.** One read of the selected candidate over [2024-01-01, 2026-10-01), D7 to D12 and R-PA applying. CONFIRMED if the bootstrap 2.5th percentile of its annualised net daily Sharpe is above 0 and its Sharpe exceeds the benchmark's over the same span; otherwise NOT CONFIRMED. The report carries R-EF's and R-PA's disclosures.

6. **Power.** 2.75 years confirms only an annualised Sharpe of about 1.2 or more at t of about 2; a real but modest edge can be NOT CONFIRMED.

7. **Forward test, only after CONFIRMED.** A shadow run reading public mainnet daily klines keylessly, deciding weekly in real time and simulating fills by D7 to D12, for at least 3 months. PASS if its equity tracks a re-run backtest of the same period within 0.5 percent of equity at every weekly mark. It halts early if its drawdown exceeds the in-sample maximum drawdown. It tests implementation fidelity, not the edge.

8. **Real money** only after CONFIRMED and a forward PASS, and the owner's legal check, starting at the D10 capital. Nothing here is financial advice.

9. **Context, never a criterion:** the equal-weight buy-and-hold of the 14-pair universe.

10. **Fixed items:** D1 to D12, R-PA, R-PB. Any change after this file's commit is an amendment in a new file and makes affected results exploratory.
