# Pre-registration (DRAFT): same-day (intraday) NIFTY option selling

Status: DRAFT written 2026-12-09, before any intraday data exists. It becomes binding when the owner approves it and the approval date is added under "Freeze". After that date no rule, threshold, grid value or pass bar may change. No outcome has been looked at: `paper_trading/tracker/INTRADAY_QUOTE_LOG.csv` does not exist yet.

Owner rule that applies: no paper or live trading of a rule until a real-price test shows a working edge. Nothing in this document places orders.

## Question
Can a defined-risk NIFTY option position opened in the morning and closed the same day (never held overnight) earn a positive net profit per lot after real bid/ask spreads and the repo fee model?

## Why this is hard (stated up front)
- Entry and exit both pay the spread. The earlier work measured about 1.1 to 1.4 pts/unit of intraday mid-credit variation for condors and 3.2 to 3.4 for put credit spreads, larger than the half-spread. A same-day trade has to out-earn two crossings of the book plus fees.
- Time decay in one session is a fraction of the weekly decay, except on expiry day (Tuesday, 0 DTE), where decay is fastest and gamma risk is highest.
- Brokerage is Rs 20 per order, so a 4-leg condor in and out is 8 orders (Rs 160 plus GST) before STT. At 1 lot this is large against a few points of credit.

## Data (what exists, what is needed)
- Source: `scripts/log_option_quotes.py --session intraday` (new), snapshot every 5 minutes, 09:20 to 15:25 IST, weekdays, NSE option-chain bid/ask/qty. Log file `paper_trading/tracker/INTRADAY_QUOTE_LOG.csv`. Expiries logged: the nearest weekly expiry on or after today (role `near`, DTE 0 on expiry day) and the one after it (role `next`).
- Structures logged are the repo's own: IC and PCS legs from `generate_legs` at the day's VIX and DTE (DTE floored at 1 for strike selection), the ATM straddle, and plus/minus 2 strike neighbours.
- The EOD NSE archive is not used here. It has no intraday prices.
- Known gaps: no history before the first logged session; 5-minute snapshots, so stops can only be checked every 5 minutes; NSE chain data is a delayed snapshot, not a tick feed.

## Stages and gates
- Stage A, at least 20 clean sessions: report only, no rule selection. Clean = at least 60 snapshots between 09:20 and 15:25 with two-sided quotes on the structure legs. Contents: median and p90 half-spread by time of day, moneyness bucket and VIX bucket; credit path through the day for each structure (mid and natural); share of snapshots with depth at least lots x 65; how often the VIX bucket and the expiry-day / non-expiry-day mix are covered. Gate A: continue to Stage B only if natural-fill round-trip cost for the condor is below 60% of the median mid credit; otherwise record "costs too high" and stop.
- Stage B, at least 60 clean sessions including at least 8 expiry days, at least 12 sessions in each of VIX <13, 13-20 and >20 (or report the missing bucket and test only the covered ones): run the frozen grid below once. Month-block leave-one-out for selection, Holm correction over the 16 rules.
- Stage C: forward paper test of the single surviving rule, frozen before its first trade, 30 qualifying trades, loss stop of 3% of the fund. Same discipline as `docs/plans/NEXT_TASKS_EDGE_SEARCH.md` T3-final.
- If fewer sessions than required exist by 2027-12-31, report as inconclusive, not as pass.

## Frozen rule grid (16 rules, all on defined-risk structures, 1 lot for the metric)
| Axis | Values |
|---|---|
| Structure | IC (condor as built by the repo), PCS (put credit spread as built by the repo) |
| Entry snapshot | first snapshot at or after 09:30, 10:30, 11:30, 12:30 IST |
| Exit policy | X0: hold to the 15:15 snapshot. X1: exit at the first snapshot where loss >= 1.0 x entry credit (stop) or profit >= 50% of entry credit (target), else 15:15 |

- Entry day filter: every trading day with the chosen expiry listed and all legs two-sided at entry. Expiry day (0 DTE) results are reported separately and also pooled; the pooled result is the one tested.
- Fills (primary): entry sells at bid and buys at ask of the snapshot; exit buys back at ask and sells at bid of the exit snapshot. A leg with a one-sided or missing quote at entry voids the day for that rule (counted and reported, and marked at the worst-case loss in the sensitivity run). At exit, a missing quote uses the last two-sided snapshot within 15 minutes, else the day is marked at the structure's maximum loss.
- Fees: the repo `CostModel` for one round trip per leg, Rs 20 per order plus GST, STT on sell premium and on exit sells.
- Sensitivities (reported, not selecting): mid fills with 0.30x model slippage; exit slippage of one extra tick per leg.

## Pass bar for a rule (all)
1. Mean net P&L per lot per traded day > 0 at primary fills.
2. Day-cluster bootstrap 95% CI lower bound > 0 (sessions are the resampling unit).
3. Positive in at least 60% of calendar months with at least 3 traded days.
4. Month-block leave-one-out selects this rule in at least 80% of folds.
5. Holm-adjusted p < 0.10 over the 16 rules.
6. Still > 0 in the worst-case marking of voided days.
7. No single day loses more than the structure's maximum loss; a larger loss means a data or pricing bug and voids the day for review, not for exclusion.
A rule that fails any item is "no demonstrated edge".

## Multiple-testing budget
Exactly 16 rules, one run. Every other cut examined (time-of-day or VIX bucket reports, expiry-day split) is exploratory, is listed in the report, and cannot select a rule.

## Power statement
At about 60 sessions per rule, a per-day standard deviation of several thousand rupees per lot and an effect of a few hundred rupees per lot, the CI will usually include zero even when a small edge exists. A fail at Stage B is therefore "not shown", not "proved absent". Only Stage C can support adoption.

## Decision table
| Outcome | Action |
|---|---|
| Gate A fails | Record "intraday costs exceed the credit"; keep the log running for spread statistics only; stop the intraday project |
| Stage B: no rule passes | Record "no demonstrable intraday edge"; stop |
| Stage B: one rule passes | Freeze it in writing; start Stage C paper test |
| Stage C passes | Owner decides on any real capital; nothing is scaled automatically |

## Agent acceptance
Accept only after the lead re-runs the tests and the headline command, reads the diff, and checks: units stated (pts/unit vs Rs/lot), counts of voided days reported, no rule or threshold added after Stage A data was seen.

## Freeze
Owner approval date: (not yet approved). Do not edit anything above this line after approval.
