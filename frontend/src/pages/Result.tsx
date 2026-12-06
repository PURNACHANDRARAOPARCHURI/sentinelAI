import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useParams } from "react-router-dom";
import { AlertTriangle, ArrowLeft, ShieldAlert } from "lucide-react";
import { api } from "@/lib/api";
import type { TxnDetail } from "@/lib/types";
import { formatINR } from "@/lib/utils";
import {
  AgentCards,
  BreakdownBars,
  DecisionBadge,
  ExplanationStream,
  LatencyTable,
  OtpForm,
  ScoreGauge,
  ShapList,
  StatusBadge,
} from "@/components/risk";
import { Alert, Button, Card, CardContent, CardHeader, CardTitle, Skeleton } from "@/components/ui";

const TERMINAL = new Set(["COMPLETED", "FAILED", "BLOCKED"]);

export default function ResultPage() {
  const { id = "" } = useParams();
  const passed = (useLocation().state ?? undefined) as TxnDetail | undefined;
  // only use navigation state if it is a complete detail object; otherwise load it from the server
  const initial = passed?.transaction ? passed : undefined;
  const qc = useQueryClient();
  const q = useQuery({
    queryKey: ["txn", id],
    queryFn: () => api<TxnDetail>(`/v1/transactions/${id}`),
    initialData: initial,
    // poll while execution is pending (write-behind), stop once terminal / waiting on a human
    refetchInterval: (query) => {
      const st = query.state.data?.status;
      if (!st || st === "PENDING_EXECUTION") return 1000;
      // held for a bank officer: keep checking so the customer sees the approve/decline decision live
      if (st === "HELD_FOR_REVIEW") return 5000;
      return TERMINAL.has(st) || st === "AWAITING_OTP" ? false : 1000;
    },
  });
  const d = q.data;
  if (q.isLoading || !d?.transaction)
    return (
      <div className="space-y-4">
        <Skeleton className="h-40" />
        <Skeleton className="h-64" />
      </div>
    );
  if (q.error) return <Alert tone="error">Could not load this transaction.</Alert>;
  const t = d.transaction;

  return (
    <div className="space-y-5">
      <Link
        to="/check"
        className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
      >
        <ArrowLeft className="h-4 w-4" /> New transaction
      </Link>

      <Card>
        <CardContent className="grid gap-6 pt-5 md:grid-cols-[1fr_auto] md:items-center">
          <div className="space-y-3">
            <DecisionBadge decision={d.decision} large />
            <p className="text-3xl font-bold">{formatINR(t.amount)}</p>
            <p className="text-sm text-muted-foreground">
              {t.type} &middot; {t.sender_acct} &rarr; {t.receiver_acct}
              {t.location ? ` · ${t.location}` : ""}
            </p>
            <div className="flex flex-wrap items-center gap-2 text-sm">
              Execution: <StatusBadge status={d.status} />
              {d.failure_reason && <span className="text-review">({d.failure_reason})</span>}
              <span className="text-xs text-muted-foreground">
                txn {d.txn_id.slice(0, 8)} &middot; model {d.model_version}
              </span>
            </div>
            {d.degraded?.length > 0 && (
              <Alert tone="warn" className="flex items-start gap-2">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                <span>
                  Degraded mode: {d.degraded.join(", ")}. The decision was still made with the available
                  signals.
                </span>
              </Alert>
            )}
          </div>
          {d.final_score != null && (
            <div className="flex justify-center">
              <ScoreGauge score={d.final_score} />
            </div>
          )}
        </CardContent>
      </Card>

      {d.status === "HELD_FOR_REVIEW" && (
        <Alert tone="warn" data-testid="held-banner">
          This payment is on hold while the bank's fraud team reviews it. No money has left your account. You
          will get an SMS and e-mail as soon as it is approved or declined - this page updates automatically.
        </Alert>
      )}
      {d.status === "BLOCKED" && (
        <Alert tone="error">
          This payment was declined by the bank to protect your account. Contact your branch if you made it.
        </Alert>
      )}

      {d.decision === "STEP_UP" && d.status === "AWAITING_OTP" && (
        <OtpForm
          txnId={d.txn_id}
          onVerified={() =>
            qc
              .invalidateQueries({ queryKey: ["txn", id] })
              .then(() =>
                qc.setQueryData<TxnDetail>(["txn", id], (x) =>
                  x ? { ...x, status: "PENDING_EXECUTION" } : x,
                ),
              )
          }
        />
      )}
      {d.decision === "REVIEW" && (
        <Alert tone="warn" className="flex items-center gap-2">
          <ShieldAlert className="h-4 w-4" /> Held for review by our fraud team. You will be notified of the
          outcome.
        </Alert>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Why this decision</CardTitle>
        </CardHeader>
        <CardContent>
          <ExplanationStream txnId={d.txn_id} initial={d.explanation ?? null} />
        </CardContent>
      </Card>

      {d.breakdown == null ? (
        // customer view: plain-language reasons only; scores and model internals stay with bank staff
        (d.shap_top?.length > 0 || d.rules?.length > 0) && (
          <Card>
            <CardHeader>
              <CardTitle>Main reasons</CardTitle>
            </CardHeader>
            <CardContent>
              <ul className="list-disc space-y-1 pl-5 text-sm" data-testid="customer-reasons">
                {d.rules?.map((r) => <li key={`rule-${r.reason}`}>{r.reason}</li>)}
                {d.shap_top?.map((s) => <li key={`f-${s.label}`}>{s.label}</li>)}
              </ul>
            </CardContent>
          </Card>
        )
      ) : (
      <div className="grid gap-5 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Score breakdown</CardTitle>
          </CardHeader>
          <CardContent>
            <BreakdownBars b={d.breakdown} />
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Top 3 factors (SHAP)</CardTitle>
          </CardHeader>
          <CardContent>
            <ShapList items={d.shap_top ?? []} />
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>AI agents</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            {d.rules?.length > 0 && (
              <Alert tone="warn">Rules: {d.rules.map((r) => `${r.name} (${r.reason})`).join("; ")}</Alert>
            )}
            <AgentCards agents={d.agents ?? []} />
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Per-stage latency</CardTitle>
          </CardHeader>
          <CardContent>
            <LatencyTable lat={d.latency_ms ?? {}} />
          </CardContent>
        </Card>
      </div>
      )}
      <Button variant="outline" onClick={() => q.refetch()}>
        Refresh
      </Button>
    </div>
  );
}
