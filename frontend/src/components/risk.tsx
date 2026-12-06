import { useEffect, useState } from "react";
import { Bar, BarChart, Cell, LabelList, ResponsiveContainer, XAxis, YAxis } from "recharts";
import {
  AlertTriangle,
  BrainCircuit,
  CheckCircle2,
  Clock,
  FileSearch,
  Network,
  ShieldAlert,
  Sparkles,
  UserRound,
  KeyRound,
} from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { useSSE } from "@/lib/sse";
import type { AgentOutput, Breakdown, ShapItem } from "@/lib/types";
import { cn, DECISION_META, ms, pct, scoreColor, type Decision } from "@/lib/utils";
import { Alert, Badge, Button, Card, CardContent, CardHeader, CardTitle, Input, Skeleton } from "./ui";

export function DecisionBadge({ decision, large }: { decision: Decision; large?: boolean }) {
  const m = DECISION_META[decision];
  const Icon = decision === "APPROVE" ? CheckCircle2 : decision === "STEP_UP" ? KeyRound : ShieldAlert;
  return (
    <span
      data-testid="decision"
      data-decision={decision}
      className={cn(
        "inline-flex items-center gap-2 rounded-full font-semibold text-white",
        m.bg,
        large ? "px-4 py-2 text-base" : "px-2.5 py-0.5 text-xs",
      )}
    >
      <Icon className={large ? "h-5 w-5" : "h-3.5 w-3.5"} /> {m.label}
    </span>
  );
}

const STATUS_TONE: Record<string, "approve" | "stepup" | "review" | "secondary"> = {
  COMPLETED: "approve",
  PENDING_EXECUTION: "secondary",
  AWAITING_OTP: "stepup",
  HELD_FOR_REVIEW: "stepup",
  FAILED: "review",
  BLOCKED: "review",
};
export const StatusBadge = ({ status }: { status: string }) => (
  <Badge data-testid="status" variant={STATUS_TONE[status] ?? "secondary"}>
    {status.replace(/_/g, " ")}
  </Badge>
);

/** Semicircle gauge with the 0.3 / 0.7 decision bands. */
export function ScoreGauge({
  score,
  approveBelow = 0.3,
  reviewAt = 0.7,
}: {
  score: number;
  approveBelow?: number;
  reviewAt?: number;
}) {
  const r = 80,
    cx = 100,
    cy = 95;
  const pt = (v: number) => {
    const a = Math.PI * (1 - v);
    return [cx + r * Math.cos(a), cy - r * Math.sin(a)];
  };
  const arc = (a: number, b: number) => {
    const [x1, y1] = pt(a),
      [x2, y2] = pt(b);
    return `M ${x1} ${y1} A ${r} ${r} 0 0 1 ${x2} ${y2}`;
  };
  const [nx, ny] = pt(Math.min(Math.max(score, 0), 1));
  return (
    <svg
      viewBox="0 0 200 115"
      className="w-full max-w-[260px]"
      role="img"
      aria-label={`Risk score ${score.toFixed(2)}`}
    >
      <path
        d={arc(0, approveBelow)}
        stroke="hsl(var(--approve))"
        strokeWidth="14"
        fill="none"
        opacity={0.85}
      />
      <path
        d={arc(approveBelow, reviewAt)}
        stroke="hsl(var(--stepup))"
        strokeWidth="14"
        fill="none"
        opacity={0.85}
      />
      <path d={arc(reviewAt, 1)} stroke="hsl(var(--review))" strokeWidth="14" fill="none" opacity={0.85} />
      <line
        x1={cx}
        y1={cy}
        x2={nx}
        y2={ny}
        stroke="hsl(var(--foreground))"
        strokeWidth="3"
        strokeLinecap="round"
      />
      <circle cx={cx} cy={cy} r="5" fill="hsl(var(--foreground))" />
      <text x={cx} y={cy - 22} textAnchor="middle" className="fill-foreground text-[22px] font-bold">
        {score.toFixed(2)}
      </text>
      <text x={cx} y={cy + 16} textAnchor="middle" className="fill-muted-foreground text-[9px]">
        risk score (0-1)
      </text>
    </svg>
  );
}

const BD_LABELS: [keyof Breakdown, string][] = [
  ["ml", "ML ensemble"],
  ["anomaly", "Anomaly (ECOD)"],
  ["behavioral", "Behavioral"],
  ["context", "Context"],
  ["rag", "RAG evidence"],
  ["network", "Network"],
  ["final", "Final"],
];
export function BreakdownBars({ b }: { b: Breakdown }) {
  const data = BD_LABELS.map(([k, label]) => ({ label, v: b[k] ?? null, skipped: b[k] == null }));
  return (
    <div className="h-[260px] w-full">
      <ResponsiveContainer>
        <BarChart
          data={data.map((d) => ({ ...d, v: d.v ?? 0 }))}
          layout="vertical"
          margin={{ left: 8, right: 36 }}
        >
          <XAxis type="number" domain={[0, 1]} hide />
          <YAxis
            type="category"
            dataKey="label"
            width={112}
            tick={{ fontSize: 12, fill: "hsl(var(--muted-foreground))" }}
            axisLine={false}
            tickLine={false}
          />
          <Bar dataKey="v" radius={[0, 4, 4, 0]} barSize={16} isAnimationActive={false}>
            {data.map((d) => (
              <Cell key={d.label} fill={d.skipped ? "hsl(var(--muted))" : scoreColor(d.v ?? 0)} />
            ))}
            <LabelList
              dataKey="v"
              position="right"
              formatter={(v: number) => v.toFixed(2)}
              style={{ fontSize: 11, fill: "hsl(var(--foreground))" }}
            />
          </Bar>
        </BarChart>
      </ResponsiveContainer>
      {data.some((d) => d.skipped) && (
        <p className="text-xs text-muted-foreground">
          Grey = agent not run (fast path: score below the approve threshold).
        </p>
      )}
    </div>
  );
}

export function ShapList({ items }: { items: ShapItem[] }) {
  if (!items.length) return <p className="text-sm text-muted-foreground">No dominant factors.</p>;
  const max = Math.max(...items.map((i) => Math.abs(i.contribution)), 1e-6);
  return (
    <ol className="space-y-3">
      {items.map((s, i) => (
        <li key={s.feature} className="space-y-1">
          <div className="flex items-baseline justify-between gap-2 text-sm">
            <span>
              <span className="mr-1 text-muted-foreground">{i + 1}.</span>
              {s.label}
            </span>
            <span className={cn("font-mono text-xs", s.contribution > 0 ? "text-review" : "text-approve")}>
              {s.contribution > 0 ? "+" : ""}
              {s.contribution.toFixed(2)}
            </span>
          </div>
          <div className="h-1.5 rounded bg-muted">
            <div
              className={cn("h-1.5 rounded", s.contribution > 0 ? "bg-review" : "bg-approve")}
              style={{ width: `${(Math.abs(s.contribution) / max) * 100}%` }}
            />
          </div>
          <p className="text-xs text-muted-foreground">
            {s.feature} = {s.value}
          </p>
        </li>
      ))}
    </ol>
  );
}

const BUDGET: Record<string, number> = {
  validation_auth: 10,
  feature_fetch: 25,
  features: 5,
  ml_models: 50,
  rules: 5,
  stacker: 10,
  agents: 800,
  aggregate: 5,
  guardrails: 150,
  decision: 2,
  enqueue: 25,
};
export function LatencyTable({ lat }: { lat: Record<string, number> }) {
  const rows = Object.entries(lat).filter(
    ([k]) => k !== "total" && !k.startsWith("agent_") && k !== "seeded",
  );
  const agents = Object.entries(lat).filter(([k]) => k.startsWith("agent_"));
  return (
    <div className="space-y-2 text-sm">
      {rows.map(([k, v]) => {
        const b = BUDGET[k];
        const over = b != null && v > b;
        return (
          <div key={k} className="flex items-center gap-2">
            <span className="w-28 shrink-0 text-muted-foreground">{k.replace(/_/g, " ")}</span>
            <div className="h-1.5 flex-1 rounded bg-muted">
              <div
                className={cn("h-1.5 rounded", over ? "bg-review" : "bg-primary")}
                style={{ width: `${Math.min(100, b ? (v / b) * 100 : 10)}%` }}
              />
            </div>
            <span className={cn("w-16 text-right font-mono text-xs", over && "text-review")}>{ms(v)}</span>
          </div>
        );
      })}
      {agents.length > 0 && (
        <p className="pt-1 text-xs text-muted-foreground">
          agents (parallel): {agents.map(([k, v]) => `${k.slice(6)} ${ms(v)}`).join(" | ")}
        </p>
      )}
      <div className="flex justify-between border-t pt-2 font-medium">
        <span className="flex items-center gap-1">
          <Clock className="h-4 w-4" /> total (decision returned)
        </span>
        <span data-testid="latency-total" className="font-mono">
          {ms(lat.total)}
        </span>
      </div>
    </div>
  );
}

/** Streams the async LLM explanation (skeleton -> tokens -> final, guardrail-checked). */
export function ExplanationStream({
  txnId,
  initial,
}: {
  txnId: string;
  initial?: { text: string; source: string } | null;
}) {
  const [text, setText] = useState(initial?.text ?? "");
  const [done, setDone] = useState<{ source: string; blocked?: string[] } | null>(
    initial ? { source: initial.source } : null,
  );
  const [started, setStarted] = useState(!!initial);
  useSSE(
    initial ? null : `/v1/transactions/${txnId}/explanation/stream`,
    {
      start: () => setStarted(true),
      token: (d) => {
        setStarted(true);
        setText((t) => t + (d as { t: string }).t);
      },
      guardrail: (d) =>
        setDone((x) => ({ source: x?.source ?? "", blocked: (d as { blocked: string[] }).blocked })),
      final: (d) => {
        const f = d as { text: string; source: string; guardrail?: { reasons?: string[] } };
        setText(f.text);
        setDone({ source: f.source, blocked: f.source === "template" ? f.guardrail?.reasons : undefined });
      },
    },
    "final",
  );
  return (
    <div className="space-y-2" aria-live="polite">
      {!started && !text ? (
        <div className="space-y-2">
          <Skeleton className="h-4 w-full" />
          <Skeleton className="h-4 w-4/5" />
        </div>
      ) : (
        <p data-testid="explanation" className="leading-relaxed">
          {text}
          {!done && (
            <span className="ml-0.5 inline-block h-4 w-1.5 animate-blink bg-foreground align-middle" />
          )}
        </p>
      )}
      {done && (
        <p className="flex items-center gap-1 text-xs text-muted-foreground">
          <Sparkles className="h-3 w-3" />
          {done.source === "llm"
            ? "Generated by the local LLM, checked by guardrails (it does not decide)."
            : "Templated explanation from SHAP factors and agent reasons."}
          {done.blocked && done.blocked.length > 0 && <span> ({done.blocked.join(", ")})</span>}
        </p>
      )}
    </div>
  );
}

const AGENT_META = {
  behavioral: { title: "Behavioral", icon: UserRound },
  context: { title: "Transaction context", icon: BrainCircuit },
  rag: { title: "RAG evidence", icon: FileSearch },
  network: { title: "Network graph", icon: Network },
} as const;
export function AgentCards({ agents }: { agents: AgentOutput[] }) {
  if (!agents.length)
    return (
      <p className="text-sm text-muted-foreground">Fast path: agents were not needed for this transaction.</p>
    );
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      {agents.map((a) => {
        const M = AGENT_META[a.agent];
        return (
          <div key={a.agent} className="rounded-md border p-3" data-testid={`agent-${a.agent}`}>
            <div className="flex items-center justify-between gap-2">
              <span className="flex items-center gap-2 text-sm font-medium">
                <M.icon className="h-4 w-4 text-primary" />
                {M.title}
              </span>
              <span className="font-mono text-sm font-semibold" style={{ color: scoreColor(a.score) }}>
                {a.score.toFixed(2)}
              </span>
            </div>
            <p className="mt-1.5 text-sm">{a.reason}</p>
            <div className="mt-2 flex flex-wrap gap-x-3 text-xs text-muted-foreground">
              <span>confidence {pct(a.confidence, 0)}</span>
              <span>{ms(a.duration_ms)}</span>
              {a.timed_out && (
                <span className="flex items-center gap-1 text-stepup">
                  <AlertTriangle className="h-3 w-3" />
                  timed out (neutral)
                </span>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}

interface OtpChannel {
  channel: "sms" | "email";
  label: string;
}

/** Step-up OTP: the customer types their mobile number or e-mail; the bank checks it MATCHES the contact
 * registered for the holder of the debited account and sends the OTP there (3 mismatches lock the OTP). */
export function OtpForm({ txnId, onVerified }: { txnId: string; onVerified: () => void }) {
  const [channels, setChannels] = useState<OtpChannel[] | null>(null);
  const [contact, setContact] = useState("");
  const [sentTo, setSentTo] = useState<string | null>(null);
  const [left, setLeft] = useState(0);
  const [otp, setOtp] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    api<{ otp_channels: OtpChannel[] }>("/auth/me")
      .then((m) => setChannels(m.otp_channels))
      .catch(() => setChannels([]));
  }, []);
  useEffect(() => {
    if (left <= 0) return;
    const t = setTimeout(() => setLeft((v) => v - 1), 1000);
    return () => clearTimeout(t);
  }, [left]);
  const send = async () => {
    setErr(null);
    setBusy(true);
    try {
      const r = await api<{ sent_to: string; retry_after_s: number }>(`/v1/transactions/${txnId}/otp/send`, {
        method: "POST",
        json: { contact },
      });
      setSentTo(r.sent_to);
      setLeft(r.retry_after_s || 30);
    } catch (x) {
      setErr(x instanceof ApiError ? (x.detail ?? x.title) : "Could not send the code");
      if (x instanceof ApiError && typeof x.body?.retry_after_s === "number") setLeft(x.body.retry_after_s);
    } finally {
      setBusy(false);
    }
  };
  const verify = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    try {
      await api(`/v1/transactions/${txnId}/otp/verify`, { method: "POST", json: { otp } });
      onVerified();
    } catch (x) {
      setErr(x instanceof ApiError ? (x.detail ?? x.title) : "Verification failed");
    } finally {
      setBusy(false);
    }
  };
  return (
    <Card className="border-stepup/50">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <KeyRound className="h-4 w-4 text-stepup" /> Confirm this payment with an OTP
        </CardTitle>
        <p className="text-sm text-muted-foreground">
          This payment needs extra verification. Choose where to receive your one-time password - it can only
          be sent to the mobile number or e-mail registered on your account.
        </p>
      </CardHeader>
      <CardContent className="space-y-3">
        {channels === null ? (
          <Skeleton className="h-10" />
        ) : channels.length === 0 ? (
          <Alert tone="error">No verified contact on your profile. Please contact your branch.</Alert>
        ) : (
          <div className="space-y-2">
            <label htmlFor="otp-contact" className="text-sm font-medium">
              Enter your registered mobile number or e-mail
            </label>
            <div className="flex flex-col gap-2 sm:flex-row">
              <Input
                id="otp-contact"
                autoComplete="off"
                placeholder="98765 43210 or you@gmail.com"
                value={contact}
                onChange={(e) => setContact(e.target.value)}
                data-testid="otp-contact"
              />
              <Button
                type="button"
                onClick={send}
                disabled={busy || left > 0 || contact.trim().length < 5}
                data-testid="otp-send"
              >
                {left > 0 ? `Resend in ${left}s` : sentTo ? "Resend code" : "Send code"}
              </Button>
            </div>
            <p className="text-xs text-muted-foreground">
              It must match the contact registered for this account:{" "}
              {channels.map((c) => c.label.replace(/^(SMS|E-mail) to /, "")).join(" or ")}
            </p>
          </div>
        )}
        {sentTo && (
          <p className="text-sm text-muted-foreground">
            Code sent to <b>{sentTo}</b>. Valid for 5 minutes. Local demo: open the MailHog inbox at{" "}
            <code>http://localhost:8025</code>.
          </p>
        )}
        <form onSubmit={verify} className="flex flex-col gap-2 sm:flex-row">
          <Input
            inputMode="numeric"
            autoComplete="one-time-code"
            maxLength={6}
            placeholder="6-digit OTP"
            value={otp}
            onChange={(e) => setOtp(e.target.value.replace(/\D/g, ""))}
            disabled={!sentTo}
            data-testid="otp"
          />
          <Button disabled={busy || otp.length !== 6 || !sentTo}>Verify & pay</Button>
        </form>
        {err && <Alert tone="error">{err}</Alert>}
        <p className="text-xs text-muted-foreground">Never share an OTP. Bank staff will never ask for it.</p>
      </CardContent>
    </Card>
  );
}

export const Kpi = ({ label, value, hint }: { label: string; value: string; hint?: string }) => (
  <Card>
    <CardContent className="pt-4 sm:pt-5">
      <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">{label}</p>
      <p className="mt-1 text-2xl font-bold">{value}</p>
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
    </CardContent>
  </Card>
);
