import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Pause, Play, Radio } from "lucide-react";
import { api } from "@/lib/api";
import { useSSE } from "@/lib/sse";
import { cn, formatINR } from "@/lib/utils";
import { DecisionBadge } from "@/components/risk";
import {
  Alert,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  Input,
  Label,
  Select,
} from "@/components/ui";
import type { Decision } from "@/lib/utils";

interface Row {
  txn_id: string;
  ts: string;
  sender: string;
  receiver: string;
  amount: number;
  type: string;
  decision: Decision;
  score: number;
  status: string;
}

const MAX_ROWS = 300;

/** Live transaction monitor for bank staff: every payment across all customers, as it is decided. */
export default function MonitorPage() {
  const [rows, setRows] = useState<Row[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [paused, setPaused] = useState(false);
  const [account, setAccount] = useState("");
  const [decision, setDecision] = useState("");
  const [minScore, setMinScore] = useState(0);
  const [buffer, setBuffer] = useState<Row[]>([]);

  const acct = /^[A-Z]{2}\d{10}$/.test(account) ? account : "";
  useEffect(() => {
    const qs = new URLSearchParams({ hours: "24", limit: "150", min_score: String(minScore) });
    if (acct) qs.set("account", acct);
    if (decision) qs.set("decision", decision);
    api<{ items: Row[] }>(`/v1/monitor/transactions?${qs}`)
      .then((r) => (setRows(r.items), setErr(null)))
      .catch(() => setErr("Could not load transactions"));
  }, [acct, decision, minScore]);

  useSSE("/v1/monitor/stream", {
    txn: (d) => {
      const r = d as Row;
      if (paused) setBuffer((b) => [r, ...b].slice(0, MAX_ROWS));
      else setRows((prev) => [r, ...prev.filter((x) => x.txn_id !== r.txn_id)].slice(0, MAX_ROWS));
    },
  });
  const resume = () => {
    setRows((prev) => [...buffer, ...prev].slice(0, MAX_ROWS));
    setBuffer([]);
    setPaused(false);
  };

  const shown = useMemo(
    () =>
      rows.filter(
        (r) =>
          (!acct || r.sender === acct || r.receiver === acct) &&
          (!decision || r.decision === decision) &&
          r.score >= minScore,
      ),
    [rows, acct, decision, minScore],
  );
  const stats = useMemo(() => {
    const n = shown.length;
    const held = shown.filter((r) => r.decision === "REVIEW").length;
    const otp = shown.filter((r) => r.decision === "STEP_UP").length;
    const value = shown.reduce((s, r) => s + r.amount, 0);
    return { n, held, otp, value };
  }, [shown]);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-bold">
            <Radio
              className={cn("h-5 w-5", paused ? "text-muted-foreground" : "animate-pulse text-review")}
            />{" "}
            Live transactions
          </h1>
          <p className="text-sm text-muted-foreground">
            Every customer payment as it is risk-scored. New rows appear at the top in real time.
          </p>
        </div>
        <Button variant="outline" onClick={() => (paused ? resume() : setPaused(true))}>
          {paused ? <Play className="h-4 w-4" /> : <Pause className="h-4 w-4" />}
          {paused ? `Resume (${buffer.length} new)` : "Pause feed"}
        </Button>
      </div>

      <div className="grid gap-3 sm:grid-cols-4">
        {[
          ["Payments shown", String(stats.n)],
          ["Value", formatINR(stats.value)],
          ["Held for review", String(stats.held)],
          ["OTP required", String(stats.otp)],
        ].map(([k, v]) => (
          <Card key={k}>
            <CardContent className="pt-4">
              <p className="text-xs text-muted-foreground">{k}</p>
              <p className="text-xl font-semibold">{v}</p>
            </CardContent>
          </Card>
        ))}
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Filters</CardTitle>
          <CardDescription>Track one customer by account number, or focus on risky payments.</CardDescription>
        </CardHeader>
        <CardContent className="grid gap-3 sm:grid-cols-3">
          <div className="space-y-1.5">
            <Label htmlFor="acct">Customer account (12 characters)</Label>
            <Input
              id="acct"
              maxLength={12}
              placeholder="SB0000000000"
              className="font-mono"
              value={account}
              onChange={(e) => setAccount(e.target.value.toUpperCase().replace(/[^A-Z0-9]/g, ""))}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="dec">Decision</Label>
            <Select id="dec" value={decision} onChange={(e) => setDecision(e.target.value)}>
              <option value="">All</option>
              <option value="APPROVE">Approved</option>
              <option value="STEP_UP">OTP required</option>
              <option value="REVIEW">Held for review</option>
            </Select>
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="score">Minimum risk score: {minScore.toFixed(2)}</Label>
            <input
              id="score"
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={minScore}
              onChange={(e) => setMinScore(Number(e.target.value))}
              className="w-full"
            />
          </div>
        </CardContent>
      </Card>

      {err && <Alert tone="error">{err}</Alert>}
      <Card>
        <CardContent className="overflow-x-auto p-0">
          <table className="w-full text-sm" data-testid="monitor-table">
            <thead className="border-b text-left text-xs text-muted-foreground">
              <tr>
                <th className="px-3 py-2">Time</th>
                <th className="px-3 py-2">From</th>
                <th className="px-3 py-2">To</th>
                <th className="px-3 py-2 text-right">Amount</th>
                <th className="px-3 py-2">Type</th>
                <th className="px-3 py-2">Decision</th>
                <th className="px-3 py-2 text-right">Risk</th>
                <th className="px-3 py-2">Status</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((r) => (
                <tr
                  key={r.txn_id}
                  className={cn("border-b last:border-0", r.decision === "REVIEW" && "bg-review/5")}
                >
                  <td className="whitespace-nowrap px-3 py-2 text-muted-foreground">
                    {new Date(r.ts).toLocaleTimeString("en-IN")}
                  </td>
                  <td className="px-3 py-2 font-mono text-xs">
                    <button className="hover:underline" onClick={() => setAccount(r.sender)}>
                      {r.sender}
                    </button>
                  </td>
                  <td className="px-3 py-2 font-mono text-xs">
                    <button className="hover:underline" onClick={() => setAccount(r.receiver)}>
                      {r.receiver}
                    </button>
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums">{formatINR(r.amount)}</td>
                  <td className="px-3 py-2">{r.type}</td>
                  <td className="px-3 py-2">
                    <DecisionBadge decision={r.decision} />
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums">{r.score.toFixed(2)}</td>
                  <td className="px-3 py-2 text-xs">
                    {r.decision === "REVIEW" && r.status === "HELD_FOR_REVIEW" ? (
                      <Link
                        to={`/queue?txn=${r.txn_id}`}
                        className="font-medium text-primary hover:underline"
                      >
                        Review →
                      </Link>
                    ) : (
                      r.status
                    )}
                  </td>
                </tr>
              ))}
              {shown.length === 0 && (
                <tr>
                  <td colSpan={8} className="px-3 py-8 text-center text-muted-foreground">
                    No transactions match. New payments will appear here live.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </CardContent>
      </Card>
    </div>
  );
}
