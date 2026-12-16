import { useState } from "react";
import { api, useApi } from "./api";
import { humanize, inr, num, pct, tone } from "./format";
import type { AutoPreview, ExitPreview, LiveTrades, Suggestion, TrackStatus } from "./types";
import { Banner, Card, Empty, ErrorText, Pill, Row } from "./ui";

const statusTone = (s: Suggestion["status"]): "good" | "bad" | "warn" | "" =>
  s === "APPROVED" ? "good" : s === "REJECTED" ? "" : s === "EXPIRED" ? "warn" : "warn";

function hhmm(iso: string): string {
  return iso.replace("T", " ").slice(11, 16);
}

function SuggestionCard({ s, busy, onApprove, onReject, note, readOnly }: { s: Suggestion; busy: boolean; onApprove: () => void; onReject: () => void; note?: string; readOnly?: boolean }) {
  const p = s.plan;
  return (
    <div>
      <Row k="Suggested">
        {humanize(p.strategy)} · {p.lots} lots ({p.units} units) · expiry {p.expiry} ({p.dte} DTE)
      </Row>
      <Row k="Net credit">{num(p.net_credit)} per unit · max profit {inr(p.max_profit_rupees)} · max loss {inr(p.max_loss_rupees)}</Row>
      {p.inputs?.spot != null ? <Row k="When">Nifty {num(p.inputs.spot)} · VIX {num(p.inputs.vix)} · suggested {hhmm(s.created_at)} IST</Row> : null}
      <div className="table-wrap">
        <table>
          <thead><tr><th>Leg</th><th>Paper fill</th><th>Bid</th><th>Ask</th></tr></thead>
          <tbody>
            {p.legs.map((l, i) => (
              <tr key={i}>
                <td>{l.action} {l.strike}{l.option_type}</td>
                <td className="num">{num(l.entry_price)}</td>
                <td className="num">{num(l.bid)}</td>
                <td className="num">{num(l.ask)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {readOnly ? (
        <p className="note">Waiting for approval until {hhmm(s.expires_at)} IST. Paper only: no order is sent to any broker.</p>
      ) : (
        <>
          <p className="note">
            Approve by {hhmm(s.expires_at)} IST. The fill is redone at the live bid and ask when you approve, and it is refused if the strikes
            change or the credit moves by more than 25%. Paper only: no order is sent to any broker.
          </p>
          {note ? <p className="note">{note}</p> : null}
          <div className="actions">
            <button className="primary" disabled={busy} onClick={onApprove}>Approve paper trade</button>
            <button disabled={busy} onClick={onReject}>Reject</button>
          </div>
        </>
      )}
    </div>
  );
}

function Track({ track, title, blurb, caution, readOnly }: { track: "weekly" | "intraday"; title: string; blurb: string; caution?: string; readOnly: boolean }) {
  const base = `/api/suggest/${track}`;
  const status = useApi<TrackStatus>(base, 15000);
  const s = status.data;
  const open = s?.open_trades ?? [];
  const live = useApi<LiveTrades>(open.length ? `/api/trades/live?journal_id=${s?.journal_id}` : null, 15000);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<string | null>(null);
  const [lots, setLots] = useState("");
  const [preview, setPreview] = useState<AutoPreview | null>(null);
  const [exitCheck, setExitCheck] = useState<ExitPreview | null>(null);

  async function act<T>(path: string, body: unknown = {}, method = "POST"): Promise<T | null> {
    setBusy(true);
    setError(null);
    try {
      const r = await api<T>(path, { method, body });
      status.reload();
      return r;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      status.reload();
      return null;
    } finally {
      setBusy(false);
    }
  }

  async function approve(id: number) {
    setResult(null);
    const r = await act<{ trade_id: string; net_credit: number; suggested_credit: number }>(`${base}/approve`, { suggestion_id: id });
    if (r) setResult(`Paper position ${r.trade_id} opened at a credit of ${num(r.net_credit)} (suggested ${num(r.suggested_credit)}).`);
  }

  async function runPreview() {
    setBusy(true);
    setError(null);
    try {
      setPreview(await api<AutoPreview>(`${base}/preview`));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function runExitCheck() {
    setBusy(true);
    setError(null);
    try {
      setExitCheck(await api<ExitPreview>(`${base}/exit-preview`));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  const j = s?.journal;
  return (
    <Card
      title={title}
      actions={s ? <Pill tone={s.enabled ? "good" : "warn"}>{s.enabled ? "Suggestions on" : "Off"}</Pill> : undefined}
    >
      <p className="note" style={{ marginTop: 0 }}>{blurb}</p>
      {caution ? <Banner tone="warn">{caution}</Banner> : null}
      <ErrorText error={error ?? status.error} />
      {result ? <Banner tone="good">{result}</Banner> : null}

      {readOnly ? null : <div className="actions">
        {s?.enabled ? (
          <button disabled={busy} onClick={() => window.confirm("Turn suggestions off? Open positions are still managed.") && void act(`${base}/disable`)}>Turn off</button>
        ) : (
          <>
            <label className="inline">
              Lots{" "}
              <input type="number" min={1} max={30} placeholder={String(s?.lots ?? "")} value={lots} onChange={(e) => setLots(e.target.value)} style={{ width: 64 }} />
            </label>
            <button className="primary" disabled={busy || !s} onClick={() => void act(`${base}/enable`, lots ? { lots: Number(lots) } : {})}>Turn on suggestions</button>
          </>
        )}
        <button disabled={busy} onClick={runPreview}>What would it suggest now?</button>
      </div>}
      {s ? (
        <p className="note">
          {Object.values(s.schedule).slice(0, 3).join(" · ")} · {s.lots} lots
          {s.journal ? ` · separate paper account of ${inr(s.journal.initial_capital)}` : ""}
        </p>
      ) : null}

      {s?.pending ? (
        <SuggestionCard s={s.pending} busy={busy} readOnly={readOnly} onApprove={() => void approve(s.pending!.id)}
                        onReject={() => void act(`${base}/reject`, { suggestion_id: s.pending!.id })} />
      ) : (
        <Empty>{s?.enabled ? "No suggestion waiting. The next one appears at the next entry check." : readOnly ? "Suggestions are switched off for this track." : "Turn suggestions on to receive them."}</Empty>
      )}

      {preview ? (
        <div style={{ marginTop: 12 }}>
          <Row k="Right now"><Pill tone={preview.decision === "ENTER" ? "good" : "warn"}>{preview.decision === "ENTER" ? "Would suggest" : "Would skip"}</Pill> {preview.message}</Row>
          {preview.blocks.length ? <p className="note">Schedule gates right now: {preview.blocks.map((b) => b.message).join("; ")}.</p> : null}
        </div>
      ) : null}

      <h3 style={{ marginTop: 16 }}>Open position</h3>
      {open.length === 0 ? <Empty>None on this track.</Empty> : open.map((t) => {
        const lv = live.data?.trades.find((x) => x.trade_id === t.trade_id);
        return (
          <div key={t.trade_id}>
            <Row k={t.trade_id}>{humanize(t.strategy)} · entered {t.entry_date} · expiry {t.expiry_date} · credit {num(t.entry_credit)}</Row>
            {lv?.ok ? (
              <Row k="Live P&L">
                <span className={`num ${tone(lv.unrealized_exit)}`}>{inr(lv.unrealized_exit)}</span> if closed now · {pct(lv.pct_credit_captured)} of credit captured
              </Row>
            ) : (
              <Row k="Live P&L"><span className="muted">{lv?.reason ?? live.data?.reason ?? "…"}</span></Row>
            )}
          </div>
        );
      })}
      {open.length && !readOnly ? (
        <>
          <div className="actions"><button disabled={busy} onClick={runExitCheck}>Check exits now</button></div>
          {exitCheck ? (
            exitCheck.ok ? exitCheck.trades.map((t) => (
              <Row key={t.trade_id} k={t.trade_id}>
                <Pill tone={t.decision === "EXIT" ? "bad" : t.decision === "HOLD" ? "good" : "warn"}>{t.decision}</Pill>{" "}
                {t.decision === "EXIT" ? `rule: ${humanize(t.reason)}` : t.decision === "HOLD" ? "no exit rule has triggered" : t.message ?? humanize(t.reason)}
              </Row>
            )) : <ErrorText error={exitCheck.reason ?? "Live quotes unavailable"} />
          ) : null}
        </>
      ) : null}

      {j ? (
        <>
          <h3 style={{ marginTop: 16 }}>This track's paper account</h3>
          <Row k="Equity">{inr(j.account_equity)} · total P&amp;L <span className={`num ${tone(j.total_pnl)}`}>{inr(j.total_pnl)}</span></Row>
          <Row k="Closed trades">{j.closed_trades} · win rate {j.win_rate_pct == null ? "n/a" : pct(j.win_rate_pct)} · drawdown {pct(j.account_dd_pct)}</Row>
        </>
      ) : null}

      <h3 style={{ marginTop: 16 }}>Recent suggestions</h3>
      {s && s.suggestions.length ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>When</th><th>Status</th><th>Trade</th><th>Credit</th><th>Note</th></tr></thead>
            <tbody>
              {s.suggestions.map((x) => (
                <tr key={x.id}>
                  <td>{x.created_at.replace("T", " ").slice(5, 16)}</td>
                  <td><Pill tone={statusTone(x.status)}>{x.status.toLowerCase()}</Pill></td>
                  <td>{x.trade_id ?? ""}</td>
                  <td className="num">{num(x.plan.net_credit)}</td>
                  <td>{x.note ?? ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <Empty>No suggestions yet.</Empty>}
      {readOnly ? null : <p className="note">Trades from this track are on the Trades tab, journal “{s?.label ?? title}”.</p>}
    </Card>
  );
}

export default function Suggest({ readOnly = false }: { readOnly?: boolean }) {
  return (
    <>
      <Banner tone="warn">
        {readOnly ? "View only. " : ""}Suggest-then-approve paper tracks. Nothing is traded until it is approved, and nothing is ever sent to a broker.
        Neither rule has a demonstrated edge yet, so treat the results as data collection.
      </Banner>
      <Track
        track="weekly"
        readOnly={readOnly}
        title="Weekly suggestions"
        blurb="The same weekly rule as the auto trader (put credit spread or iron condor by VIX), held to its exit rules, but you approve each entry. Mon and Tue, 11:05–12:55 IST."
      />
      <Track
        track="intraday"
        readOnly={readOnly}
        title="Daily intraday suggestions"
        blurb="One frozen rule from the draft test plan: an iron condor suggested from 11:30 each trading day, on the nearest expiry (expiry day included). It closes itself at a 1× credit stop, a 50% profit target, or 15:15 IST at the latest. Risk is capped at 2% of the account."
        caution="The draft plan for this rule is not approved yet, and a same-day trade has to beat two spreads and fees. Expect it to lose money more often than not until the data says otherwise."
      />
    </>
  );
}
