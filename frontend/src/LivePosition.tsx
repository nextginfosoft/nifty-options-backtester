import { useApi } from "./api";
import { PnlHistoryChart, PositionRange } from "./charts";
import { humanize, inr, inrShort, pct, pctSigned, tone } from "./format";
import type { PnlHistory, PositionSnapshot, PositionView, WhatIf } from "./types";
import { Card, Empty, Pill, Row } from "./ui";

/** Stop-loss on the left, profit target (or maximum profit) on the right, a marker where the trade is now. */
function Gauge({ g }: { g: PositionView["gauge"] }) {
  const lo = g.stop;
  const hi = g.target ?? g.max_profit;
  const at = (v: number) => Math.min(Math.max(((v - lo) / (hi - lo || 1)) * 100, 0), 100);
  const zero = at(0);
  const now = g.now == null ? null : at(g.now);
  const fillFrom = now == null ? zero : Math.min(zero, now);
  const fillTo = now == null ? zero : Math.max(zero, now);
  return (
    <div className="gauge" role="img" aria-label={`Profit now ${g.now == null ? "unknown" : inr(g.now)}, between a stop at ${inr(g.stop)} and ${g.target == null ? "maximum profit" : "the target"} at ${inr(hi)}`}>
      <div className="gauge-track">
        <div className={`gauge-fill ${g.now != null && g.now < 0 ? "bad" : ""}`} style={{ left: `${fillFrom}%`, width: `${fillTo - fillFrom}%` }} />
        <div className="gauge-zero" style={{ left: `${zero}%` }} />
        {now != null ? <div className="gauge-now" style={{ left: `${now}%` }} /> : null}
      </div>
      <div className="gauge-labels">
        <span className="bad">Stop {inrShort(g.stop)}</span>
        <span className="muted">0</span>
        <span className="good">{g.target == null ? "Max profit" : "Target"} {inrShort(hi)}</span>
      </div>
    </div>
  );
}

function WhatIfTable({ w }: { w: WhatIf }) {
  return (
    <div style={{ marginTop: 12 }}>
      <div className="mini-title">What if Nifty moves</div>
      <p className="note" style={{ margin: "2px 0 6px" }}>
        {w.theta_per_day != null ? `Time passing earns about ${inr(w.theta_per_day)} a day if Nifty stays near ${Math.round(w.spot).toLocaleString("en-IN")}. ` : ""}
        Profit before fees.
      </p>
      <div className="table-wrap">
        <table>
          <thead><tr><th>Nifty move</th><th className="right">Level</th><th className="right">Profit now (est.)</th><th className="right">At expiry</th></tr></thead>
          <tbody>
            {w.rows.map((r) => (
              <tr key={r.move_pct} className={r.move_pct === 0 ? "row-now" : ""}>
                <td>{r.move_pct === 0 ? "Now" : `${r.move_pct > 0 ? "+" : ""}${r.move_pct}%`}</td>
                <td className="num right">{Math.round(r.spot).toLocaleString("en-IN")}</td>
                <td className={`num right ${tone(r.pnl_now)}`}>{inr(r.pnl_now)}</td>
                <td className={`num right ${tone(r.pnl_expiry)}`}>{inr(r.pnl_expiry)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="note" style={{ marginBottom: 0 }}>{w.note}</p>
    </div>
  );
}

function History({ tradeId }: { tradeId: string }) {
  const h = useApi<PnlHistory>(`/api/auto/position/history?trade_id=${encodeURIComponent(tradeId)}`, 60000);
  const s = h.data?.stats;
  const at = (iso: string) => iso.replace("T", " ").slice(5, 16);
  return (
    <div style={{ marginTop: 12 }}>
      <div className="mini-title">Profit through the trade</div>
      {!h.data || !s ? (
        <Empty>History starts when the market is next open: one point a minute is recorded from now on.</Empty>
      ) : (
        <>
          <PnlHistoryChart points={h.data.points} />
          <p className="note" style={{ margin: 0 }}>
            Best <span className={tone(s.best.pnl)}>{inr(s.best.pnl)}</span> ({at(s.best.at)}) · worst{" "}
            <span className={tone(s.worst.pnl)}>{inr(s.worst.pnl)}</span> ({at(s.worst.at)}) · {s.count} readings over {s.days.length} day{s.days.length === 1 ? "" : "s"}.
            Profit if closed at the bid/ask, before fees.
          </p>
        </>
      )}
    </div>
  );
}

function ruleLine(v: PositionView): string {
  const r = v.nearest_rule;
  if (!r) return "Waiting for live prices to measure the exit rules.";
  if (r.kind === "profit") return `Closest rule: profit target at ${r.threshold_pct}% of the credit, ${Math.max(r.remaining_pct ?? 0, 0).toFixed(0)} points to go.`;
  return `Closest rule: stop loss at a ${Math.abs(r.threshold_pct ?? 0)}% loss of the credit, ${Math.max(r.remaining_pct ?? 0, 0).toFixed(0)} points of cushion left.`;
}

function Position({ v, snap }: { v: PositionView; snap: PositionSnapshot }) {
  const p = v.pnl;
  const hold = v.rules.find((r) => r.name === "Maximum hold");
  return (
    <div className="position">
      <div className="position-head">
        <strong>{v.trade_id}</strong>{" "}
        <span className="muted">{humanize(v.strategy)} · {v.lots} lots ({v.units.toLocaleString("en-IN")} units) · entered {v.entry_date}{v.entry_time_ist ? ` ${v.entry_time_ist}` : ""}</span>{" "}
        <Pill tone={v.dte <= 1 ? "warn" : ""}>{v.dte === 0 ? "expires today" : `${v.dte} day${v.dte === 1 ? "" : "s"} to expiry`}</Pill>
      </div>

      <div className="pos-grid">
        <div className="mini">
          <div className="label">Capital used</div>
          <div className="value num">{inr(v.capital.used)}</div>
          <div className="sub">
            {v.capital.pct_of_account == null ? "" : `${pct(v.capital.pct_of_account)} of account`}
            {snap.account ? ` · free ${inr(snap.account.capital_free)}` : ""}
          </div>
          <div className={`sub ${v.capital.source === "max_risk" ? "warn" : ""}`}>
            {v.capital.source === "zerodha"
              ? "Zerodha margin estimate for these legs"
              : `Maximum possible loss, not Zerodha margin${v.capital.note ? `. ${v.capital.note}` : ""}`}
          </div>
        </div>

        <div className="mini">
          <div className="label">Profit if closed now</div>
          {p ? (
            <>
              <div className={`value num ${tone(p.net_if_closed)}`}>{inr(p.net_if_closed)}</div>
              <div className="sub">after about {inr(p.fees_est)} fees</div>
              <div className="sub">
                {pctSigned(p.pct_of_credit)} of credit · {pctSigned(p.pct_of_margin, 2)} on capital used · {pctSigned(p.pct_of_account, 2)} of account
              </div>
            </>
          ) : (
            <>
              <div className="value">–</div>
              <div className="sub warn">{snap.quotes.reason ?? "Waiting for live prices"}</div>
            </>
          )}
        </div>

        <div className="mini">
          <div className="label">Most it can make / lose</div>
          <div className="value num"><span className="good">{inr(v.max_profit)}</span> <span className="muted">/</span> <span className="bad">{inr(-v.max_loss)}</span></div>
          <div className="sub">credit {v.entry_credit.toFixed(2)} per unit · risk about {(v.max_loss / (v.max_profit || 1)).toFixed(0)}x the credit</div>
        </div>
      </div>

      <Gauge g={v.gauge} />

      <PositionRange trade={{ legs: v.legs, entry_credit: v.entry_credit }} spot={snap.spot} />

      <History tradeId={v.trade_id} />
      {v.whatif ? <WhatIfTable w={v.whatif} /> : <p className="note">The what-if table appears when live prices are available.</p>}


      <Row k="Exit rules">{ruleLine(v)}</Row>
      <Row k="Time">
        held {v.days_held} session{v.days_held === 1 ? "" : "s"}
        {hold ? ` of ${hold.limit_sessions} allowed` : ""} · exit by 15:15 on expiry day ({v.expiry_date})
      </Row>
      {v.entry_spot != null ? (
        <Row k="At entry">Nifty {Math.round(v.entry_spot).toLocaleString("en-IN")}{v.entry_vix != null ? ` · VIX ${v.entry_vix.toFixed(1)}` : ""}</Row>
      ) : null}
    </div>
  );
}

export default function LivePosition({ snap, count, nextCheck, readOnly = false }: { snap: PositionSnapshot | null; count: number; nextCheck: string; readOnly?: boolean }) {
  return (
    <Card title={`Live position (${count})`} actions={readOnly ? undefined : <a className="button" href="#auto">Details</a>}>
      {count === 0 ? (
        <Empty>No open position. The next entry check is {nextCheck}.</Empty>
      ) : !snap ? (
        <Empty>Loading…</Empty>
      ) : (
        <>
          {snap.account ? (
            <p className="note" style={{ marginTop: 0 }}>
              Account {inr(snap.account.equity)} · capital used {inr(snap.account.capital_used)} ({pct(snap.account.pct_used)}) · free {inr(snap.account.capital_free)}
            </p>
          ) : null}
          {snap.trades.map((v) => <Position key={v.trade_id} v={v} snap={snap} />)}
        </>
      )}
    </Card>
  );
}
