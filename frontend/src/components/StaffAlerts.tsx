import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { BellRing, UserPlus, X } from "lucide-react";
import { api } from "@/lib/api";
import { useSSE } from "@/lib/sse";
import { formatINR } from "@/lib/utils";

interface CaseAlert {
  txn_id: string;
  score: number;
  amount?: number;
  type?: string;
  sender?: string;
  receiver?: string;
  reason?: string | null;
  ts?: string;
}

/** Live high-risk alerts for bank staff: every payment held for review appears here the moment it is
 * decided (SSE /v1/queue/stream), with a link to approve or decline it. */
export default function StaffAlerts() {
  const [alerts, setAlerts] = useState<CaseAlert[]>([]);
  const [open, setOpen] = useState(0);
  useEffect(() => {
    const load = () =>
      api<{ items: { status: string }[] }>("/v1/queue")
        .then((q) => setOpen(q.items.filter((i) => i.status === "open").length))
        .catch(() => undefined);
    load();
    const t = setInterval(load, 30_000);
    return () => clearInterval(t);
  }, []);
  useSSE("/v1/queue/stream", {
    case: (d) => {
      const a = d as CaseAlert;
      if (!a.amount) return; // replayed persistence events without details: counted, not shown
      setAlerts((prev) => (prev.some((x) => x.txn_id === a.txn_id) ? prev : [a, ...prev].slice(0, 5)));
      setOpen((n) => n + 1);
      try {
        if (document.hidden && "Notification" in window && Notification.permission === "granted")
          new Notification("High-risk payment held", {
            body: `${formatINR(a.amount)} - risk ${a.score.toFixed(2)}`,
          });
      } catch {
        /* notifications unavailable */
      }
    },
    labelled: () => setOpen((n) => Math.max(n - 1, 0)),
  });
  const dismiss = (id: string) => setAlerts((p) => p.filter((a) => a.txn_id !== id));
  return (
    <>
      <Link
        to="/queue"
        className="relative inline-flex h-9 items-center gap-1.5 rounded-md px-2 text-sm hover:bg-accent"
        aria-label={`${open} payments waiting for review`}
        data-testid="alert-bell"
      >
        <BellRing className={open ? "h-4 w-4 text-review" : "h-4 w-4"} />
        {open > 0 && (
          <span className="rounded-full bg-review px-1.5 text-xs font-semibold text-white">{open}</span>
        )}
      </Link>
      {alerts.length > 0 && (
        <div className="fixed right-4 top-16 z-50 flex w-[min(92vw,380px)] flex-col gap-2" role="status">
          {alerts.map((a) => (
            <div
              key={a.txn_id}
              className="rounded-lg border border-review/50 bg-background p-3 shadow-lg"
              data-testid="staff-alert"
            >
              <div className="flex items-start gap-2">
                <BellRing className="mt-0.5 h-4 w-4 shrink-0 text-review" />
                <div className="min-w-0 flex-1 text-sm">
                  <p className="font-semibold">
                    High-risk payment held - {formatINR(a.amount ?? 0)} {a.type}
                  </p>
                  <p className="text-muted-foreground">
                    {a.sender} → {a.receiver} · risk {a.score.toFixed(2)}
                  </p>
                  {a.reason && <p className="truncate text-xs text-muted-foreground">{a.reason}</p>}
                  <Link
                    to={`/queue?txn=${a.txn_id}`}
                    className="mt-1 inline-block text-sm font-medium text-primary hover:underline"
                    onClick={() => dismiss(a.txn_id)}
                  >
                    Review: approve or decline →
                  </Link>
                </div>
                <button
                  aria-label="Dismiss"
                  onClick={() => dismiss(a.txn_id)}
                  className="text-muted-foreground"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </>
  );
}

interface AppAlert {
  user_id: string;
  name: string;
  account_type?: string;
  phone?: string;
  role?: string;
  employee_id?: string;
  kind?: "account" | "staff";
}

/** Admin only: a new (mobile-verified) account-opening application needs a decision. */
export function ApplicationAlerts() {
  const [items, setItems] = useState<AppAlert[]>([]);
  const [pending, setPending] = useState(0);
  useEffect(() => {
    const load = () =>
      api<{ items: unknown[] }>("/v1/applications?status=pending")
        .then((r) => setPending(r.items.length))
        .catch(() => undefined);
    load();
    const t = setInterval(load, 30_000);
    return () => clearInterval(t);
  }, []);
  useSSE("/v1/applications/stream", {
    application: (d) => {
      const a = { ...(d as AppAlert), kind: "account" as const };
      setItems((p) => (p.some((x) => x.user_id === a.user_id) ? p : [a, ...p].slice(0, 3)));
      setPending((n) => n + 1);
    },
    staff_request: (d) => {
      const a = { ...(d as AppAlert), kind: "staff" as const };
      setItems((p) => (p.some((x) => x.user_id === a.user_id) ? p : [a, ...p].slice(0, 3)));
      setPending((n) => n + 1);
    },
    decided: () => setPending((n) => Math.max(n - 1, 0)),
  });
  const dismiss = (id: string) => setItems((p) => p.filter((x) => x.user_id !== id));
  return (
    <>
      <Link
        to="/applications"
        className="relative inline-flex h-9 items-center gap-1.5 rounded-md px-2 text-sm hover:bg-accent"
        aria-label={`${pending} account applications waiting`}
        data-testid="application-bell"
      >
        <UserPlus className={pending ? "h-4 w-4 text-stepup" : "h-4 w-4"} />
        {pending > 0 && (
          <span className="rounded-full bg-stepup px-1.5 text-xs font-semibold text-white">{pending}</span>
        )}
      </Link>
      {items.length > 0 && (
        <div className="fixed left-4 top-16 z-50 flex w-[min(92vw,360px)] flex-col gap-2" role="status">
          {items.map((a) => (
            <div key={a.user_id} className="rounded-lg border border-stepup/50 bg-background p-3 shadow-lg">
              <div className="flex items-start gap-2 text-sm">
                <UserPlus className="mt-0.5 h-4 w-4 shrink-0 text-stepup" />
                <div className="flex-1">
                  <p className="font-semibold">
                    {a.kind === "staff" ? "Staff access request" : "New account application"}
                  </p>
                  <p className="text-muted-foreground">
                    {a.kind === "staff"
                      ? `${a.name} · ${a.employee_id} · wants ${a.role}`
                      : `${a.name} · ${a.account_type} · ${a.phone}`}
                  </p>
                  <Link
                    to="/applications"
                    onClick={() => dismiss(a.user_id)}
                    className="mt-1 inline-block font-medium text-primary hover:underline"
                  >
                    Review and approve →
                  </Link>
                </div>
                <button
                  aria-label="Dismiss"
                  onClick={() => dismiss(a.user_id)}
                  className="text-muted-foreground"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </>
  );
}
