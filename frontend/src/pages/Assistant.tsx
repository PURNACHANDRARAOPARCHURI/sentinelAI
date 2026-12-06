import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Bot, Lock, Send, User } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { formatINR } from "@/lib/utils";
import { Alert, Badge, Button, Card, CardContent, Input } from "@/components/ui";

interface Customer {
  customer: {
    name: string;
    email: string | null;
    phone: string | null;
    phone_verified: boolean;
    active: boolean;
    customer_since: string | null;
  };
  accounts: { account_no: string; balance_rs: number; status: string; blacklisted: boolean }[];
  risk_30d?: {
    transactions: number;
    total_rs: number;
    avg_score: number;
    max_score: number;
    by_decision: Record<string, number>;
    by_status: Record<string, number>;
    risky_payees: { account_no: string; mule_score: number; hops_to_blacklist: number | null }[];
  };
  recent_transactions?: {
    txn_id: string;
    ts: string;
    amount_rs: number;
    type: string;
    to: string;
    decision: string;
    score: number;
    status: string;
  }[];
  cases?: {
    case_id: string;
    status: string;
    priority: number;
    amount_rs: number;
    to: string;
    txn_status: string;
  }[];
  logins?: { ts: string; action: string; via?: string }[];
  kyc?: Record<string, string | null>;
  usage?: {
    devices: { device: string; payments: number }[];
    locations: { location: string; payments: number }[];
  };
  alerts?: { subject: string; at: string | null }[];
}

interface Reply {
  answer: string;
  exact_summary?: string;
  source: string;
  matches: number;
  customers: Customer[];
  help: string | null;
}

interface Msg {
  role: "staff" | "bot";
  text: string;
  reply?: Reply;
}

const EXAMPLES = [
  "show customer SB0000000000",
  "recent transactions of 9876500001",
  "risk summary for asha",
  "logins of customer@sentinel.demo",
  "how many payments were held today",
];

function CustomerCard({ c }: { c: Customer }) {
  const r = c.risk_30d;
  return (
    <div className="space-y-3 rounded-lg border p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold">{c.customer.name}</span>
        <Badge variant={c.customer.phone_verified ? "approve" : "stepup"}>
          {c.customer.phone_verified ? "mobile verified" : "mobile not verified"}
        </Badge>
        {!c.customer.active && <Badge variant="review">inactive</Badge>}
        {(c.customer as { staff_member?: string }).staff_member && (
          <Badge variant="secondary">
            bank staff ({(c.customer as { staff_member?: string }).staff_member})
          </Badge>
        )}
      </div>
      <p className="text-muted-foreground">
        {c.customer.email} · {c.customer.phone || "no mobile"} · customer since{" "}
        {c.customer.customer_since ?? "-"}
      </p>
      <div className="flex flex-wrap gap-2">
        {c.accounts.map((a) => (
          <span key={a.account_no} className="rounded border px-2 py-1 font-mono text-xs">
            {a.account_no} · {formatINR(a.balance_rs)} · {a.status}
            {a.blacklisted ? " · BLACKLISTED" : ""}
          </span>
        ))}
      </div>
      {r && (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {[
            ["Payments (30d)", String(r.transactions)],
            ["Value (30d)", formatINR(r.total_rs)],
            ["Max risk", r.max_score.toFixed(2)],
            ["Held / blocked", `${r.by_status.HELD_FOR_REVIEW ?? 0} / ${r.by_status.BLOCKED ?? 0}`],
          ].map(([k, v]) => (
            <div key={k} className="rounded bg-muted p-2">
              <p className="text-xs text-muted-foreground">{k}</p>
              <p className="font-semibold">{v}</p>
            </div>
          ))}
        </div>
      )}
      {c.kyc && (
        <dl className="grid grid-cols-1 gap-x-4 gap-y-1 rounded bg-muted p-2 text-xs sm:grid-cols-2">
          {Object.entries(c.kyc)
            .filter(([, v]) => v)
            .map(([k, v]) => (
              <div key={k} className="flex gap-2">
                <dt className="w-32 shrink-0 text-muted-foreground">{k.replace(/_/g, " ")}</dt>
                <dd className="break-words">{v}</dd>
              </div>
            ))}
        </dl>
      )}
      {c.usage && (c.usage.devices.length > 0 || c.usage.locations.length > 0) && (
        <p className="text-xs text-muted-foreground">
          Devices: {c.usage.devices.map((d) => `${d.device} (${d.payments})`).join(", ") || "-"} · Locations:{" "}
          {c.usage.locations.map((l) => `${l.location} (${l.payments})`).join(", ") || "-"}
        </p>
      )}
      {c.alerts && c.alerts.length > 0 && (
        <p className="text-xs text-muted-foreground">
          Alerts sent: {c.alerts.map((a) => a.subject).join(" · ")}
        </p>
      )}
      {r && r.risky_payees.length > 0 && (
        <Alert tone="warn">
          Paid high-risk accounts:{" "}
          {r.risky_payees.map((p) => `${p.account_no} (mule ${p.mule_score})`).join(", ")}
        </Alert>
      )}
      {c.recent_transactions && c.recent_transactions.length > 0 && (
        <table className="w-full text-xs">
          <thead className="text-left text-muted-foreground">
            <tr>
              <th className="py-1">Time</th>
              <th>To</th>
              <th className="text-right">Amount</th>
              <th>Decision</th>
              <th className="text-right">Risk</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody>
            {c.recent_transactions.map((t) => (
              <tr key={t.txn_id} className="border-t">
                <td className="py-1">{new Date(t.ts).toLocaleString("en-IN")}</td>
                <td className="font-mono">{t.to}</td>
                <td className="text-right">{formatINR(t.amount_rs)}</td>
                <td>{t.decision}</td>
                <td className="text-right">{t.score.toFixed(2)}</td>
                <td>{t.status}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {c.cases && c.cases.length > 0 && (
        <div className="flex flex-wrap gap-2 text-xs">
          {c.cases.map((k) => (
            <Link
              key={k.case_id}
              to={`/cases/${k.case_id}`}
              className="rounded border px-2 py-1 hover:bg-accent"
            >
              Case {k.status} · {formatINR(k.amount_rs)} → {k.to} · {k.txn_status}
            </Link>
          ))}
        </div>
      )}
      {c.logins && c.logins.length > 0 && (
        <p className="text-xs text-muted-foreground">
          Recent access:{" "}
          {c.logins
            .map((l) => `${new Date(l.ts).toLocaleString("en-IN")} ${l.action}${l.via ? ` (${l.via})` : ""}`)
            .join(" · ")}
        </p>
      )}
    </div>
  );
}

/** Internal staff assistant: look up a customer thoroughly. Read-only, audited, on-premise model only. */
const PROVIDER_NAME: Record<string, string> = { gemini: "Google Gemini", grok: "Grok", remote: "cloud AI" };
const SOURCE_LABEL = (src: string) =>
  src in PROVIDER_NAME
    ? `AI summary by ${PROVIDER_NAME[src]} - de-identified facts only (Presidio-protected)`
    : src.startsWith("template:egress_blocked")
      ? "AI summary withheld: privacy gate blocked the request - exact summary shown"
      : src.startsWith("template:")
        ? "AI summary unavailable - exact summary shown"
        : "Exact summary from bank records";

export default function AssistantPage({ compact = false }: { compact?: boolean }) {
  const [useCloudAi, setUseCloudAi] = useState(false);
  const [msgs, setMsgs] = useState<Msg[]>([
    {
      role: "bot",
      text: "Hello. Ask me about a customer by account number, mobile, e-mail, transaction id or name.",
    },
  ]);
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => end.current?.scrollIntoView({ behavior: "smooth" }), [msgs]);
  const ask = async (text: string) => {
    if (!text.trim()) return;
    setMsgs((m) => [...m, { role: "staff", text }]);
    setQ("");
    setBusy(true);
    try {
      const r = await api<Reply>("/v1/assistant/query", {
        method: "POST",
        json: { message: text, use_llm: useCloudAi },
      });
      setMsgs((m) => [...m, { role: "bot", text: r.help ? `${r.answer}` : r.answer, reply: r }]);
    } catch (x) {
      setMsgs((m) => [
        ...m,
        { role: "bot", text: x instanceof ApiError ? (x.detail ?? x.title) : "Request failed" },
      ]);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className={compact ? "space-y-3" : "mx-auto max-w-4xl space-y-4"}>
      <div className={compact ? "hidden" : ""}>
        <h1 className="flex items-center gap-2 text-2xl font-bold">
          <Bot className="h-6 w-6 text-primary" /> Staff assistant
        </h1>
        <p className="flex items-center gap-1.5 text-sm text-muted-foreground">
          <Lock className="h-3.5 w-3.5" /> Internal use only. Read-only lookups; every query is recorded in
          the audit log. Customer data stays on the bank's servers (local model only).
        </p>
      </div>
      <Card>
        <CardContent
          className={`space-y-3 overflow-y-auto pt-5 ${compact ? "max-h-[50vh]" : "max-h-[60vh]"}`}
          data-testid="assistant-log"
        >
          {msgs.map((m, i) => (
            <div key={i} className={m.role === "staff" ? "flex justify-end" : "flex"}>
              <div
                className={
                  m.role === "staff"
                    ? "max-w-[80%] rounded-lg bg-primary px-3 py-2 text-sm text-primary-foreground"
                    : "w-full max-w-full space-y-2"
                }
              >
                {m.role === "bot" ? (
                  <>
                    <p className="flex items-start gap-2 text-sm">
                      <Bot className="mt-0.5 h-4 w-4 shrink-0 text-primary" />
                      <span>{m.text}</span>
                    </p>
                    {m.reply?.customers.map((c, j) => <CustomerCard key={j} c={c} />)}
                    {m.reply && (
                      <p className="text-xs text-muted-foreground">
                        {m.reply.matches} match(es) · {SOURCE_LABEL(m.reply.source)}
                      </p>
                    )}
                    {m.reply?.exact_summary && m.reply.exact_summary !== m.text && (
                      <p className="rounded bg-muted p-2 text-xs">
                        <b>Exact (bank records):</b> {m.reply.exact_summary}
                      </p>
                    )}
                  </>
                ) : (
                  <span className="inline-flex items-center gap-1.5">
                    <User className="h-3.5 w-3.5" /> {m.text}
                  </span>
                )}
              </div>
            </div>
          ))}
          {busy && <p className="text-sm text-muted-foreground">Looking up...</p>}
          <div ref={end} />
        </CardContent>
      </Card>
      <div className="flex flex-wrap gap-2">
        {EXAMPLES.map((e) => (
          <button
            key={e}
            className="rounded-full border px-3 py-1 text-xs hover:bg-accent"
            onClick={() => ask(e)}
          >
            {e}
          </button>
        ))}
      </div>
      <label className="flex items-start gap-2 text-xs text-muted-foreground">
        <input
          type="checkbox"
          className="mt-0.5"
          checked={useCloudAi}
          onChange={(e) => setUseCloudAi(e.target.checked)}
          data-testid="use-cloud-ai"
        />
        <span>
          Add an AI summary from the cloud AI (Google Gemini). Only de-identified facts leave the bank (no names, account numbers,
          contacts, PAN/Aadhaar or exact amounts); everything is scrubbed by Microsoft Presidio first and the
          request is refused if anything identifying remains.
        </span>
      </label>
      <form
        className="flex gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          void ask(q);
        }}
      >
        <Input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          maxLength={500}
          placeholder="e.g. show customer SB0000000000"
          aria-label="Ask the assistant"
          data-testid="assistant-input"
        />
        <Button disabled={busy || q.trim().length < 2}>
          <Send className="h-4 w-4" /> Ask
        </Button>
      </form>
    </div>
  );
}
