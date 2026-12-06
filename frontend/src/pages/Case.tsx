import { lazy, Suspense, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import type { ElementDefinition } from "cytoscape";
import { ArrowLeft, CheckCircle2, ExternalLink, Flag, ShieldX } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type { PolicySnippet, SimilarCase, TxnDetail } from "@/lib/types";
import { formatINR } from "@/lib/utils";
import {
  AgentCards,
  BreakdownBars,
  DecisionBadge,
  ExplanationStream,
  ScoreGauge,
  ShapList,
  StatusBadge,
} from "@/components/risk";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardHeader,
  CardTitle,
  Label,
  Skeleton,
  Textarea,
} from "@/components/ui";

const NetworkGraph = lazy(() => import("@/components/NetworkGraph")); // cytoscape only loads on this page

interface CaseDetail {
  case_id: string;
  status: string;
  priority: number;
  labels: { label: string; comment: string | null; created_at: string }[];
  transaction: TxnDetail;
  policy_evidence: PolicySnippet[];
  similar_cases: SimilarCase[];
}

export default function CasePage() {
  const { id = "" } = useParams();
  const qc = useQueryClient();
  const [comment, setComment] = useState("");
  const c = useQuery({ queryKey: ["case", id], queryFn: () => api<CaseDetail>(`/v1/cases/${id}`) });
  const txnId = c.data?.transaction?.txn_id;
  const g = useQuery({
    queryKey: ["net", txnId],
    enabled: !!txnId,
    queryFn: () => api<{ elements: ElementDefinition[] }>(`/v1/transactions/${txnId}/network`),
  });
  const label = useMutation({
    mutationFn: (l: "fraud" | "legit" | "escalate") =>
      api<{ txn_status: string; case_memory: string }>(`/v1/cases/${id}/label`, {
        method: "POST",
        json: { label: l, comment: comment || null },
      }),
    onSuccess: () => {
      setComment("");
      qc.invalidateQueries({ queryKey: ["case", id] });
      qc.invalidateQueries({ queryKey: ["queue"] });
    },
  });

  if (c.isLoading)
    return (
      <div className="space-y-4">
        <Skeleton className="h-40" />
        <Skeleton className="h-96" />
      </div>
    );
  if (c.error || !c.data) return <Alert tone="error">Case not found.</Alert>;
  const { transaction: d } = c.data;
  const t = d.transaction;
  const closed = c.data.status === "closed";

  return (
    <div className="space-y-5">
      <Link
        to="/queue"
        className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
      >
        <ArrowLeft className="h-4 w-4" /> Queue
      </Link>
      <Card>
        <CardContent className="grid gap-5 pt-5 md:grid-cols-[1fr_auto]">
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              <DecisionBadge decision={d.decision} /> <Badge variant="outline">case {c.data.status}</Badge>{" "}
              <StatusBadge status={d.status} />
            </div>
            <p className="text-3xl font-bold">{formatINR(t.amount)}</p>
            <p className="font-mono text-sm">
              {t.sender_acct} &rarr; {t.receiver_acct}
            </p>
            <p className="text-sm text-muted-foreground">
              {t.type} &middot; {new Date(d.ts).toLocaleString("en-IN")} {t.location ? `· ${t.location}` : ""}{" "}
              {t.device_id ? `· device ${t.device_id}` : ""}
            </p>
            {d.degraded?.length > 0 && (
              <Alert tone="warn">Decided in degraded mode: {d.degraded.join(", ")}</Alert>
            )}
          </div>
          {d.final_score != null && <ScoreGauge score={d.final_score} />}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Analyst decision</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {c.data.labels.length > 0 && (
            <ul className="space-y-1 text-sm">
              {c.data.labels.map((l, i) => (
                <li key={i}>
                  <Badge
                    variant={l.label === "fraud" ? "review" : l.label === "legit" ? "approve" : "stepup"}
                  >
                    {l.label}
                  </Badge>{" "}
                  <span className="text-muted-foreground">
                    {new Date(l.created_at).toLocaleString("en-IN")}
                  </span>{" "}
                  {l.comment}
                </li>
              ))}
            </ul>
          )}
          <div className="space-y-1.5">
            <Label htmlFor="comment">Comment</Label>
            <Textarea
              id="comment"
              value={comment}
              maxLength={2000}
              onChange={(e) => setComment(e.target.value)}
              placeholder="Evidence, customer call outcome, linked accounts..."
              disabled={closed}
            />
          </div>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="approve"
              disabled={closed || label.isPending}
              onClick={() =>
                window.confirm("Approve and release this payment? The money will be sent to the receiver.") &&
                label.mutate("legit")
              }
              data-testid="approve-payment"
            >
              <CheckCircle2 className="h-4 w-4" /> Approve payment
            </Button>
            <Button
              variant="destructive"
              disabled={closed || label.isPending}
              onClick={() =>
                window.confirm(
                  "Decline this payment as fraud? It will be blocked and the customer notified.",
                ) && label.mutate("fraud")
              }
              data-testid="confirm-fraud"
            >
              <ShieldX className="h-4 w-4" /> Decline payment (fraud)
            </Button>
            <Button
              variant="outline"
              disabled={closed || label.isPending}
              onClick={() => label.mutate("escalate")}
            >
              <Flag className="h-4 w-4" /> Escalate
            </Button>
          </div>
          {label.data && (
            <Alert>
              Decision recorded in the audit log. Payment status: {label.data.txn_status ?? "unchanged"}. The
              customer has been notified by SMS and e-mail.
            </Alert>
          )}
          {label.error && (
            <Alert tone="error">{label.error instanceof ApiError ? label.error.title : "Failed"}</Alert>
          )}
        </CardContent>
      </Card>

      <div className="grid gap-5 lg:grid-cols-2">
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>Network (2-hop)</CardTitle>
          </CardHeader>
          <CardContent>
            {g.isLoading ? (
              <Skeleton className="h-[380px]" />
            ) : g.error ? (
              <Alert tone="error">Graph unavailable.</Alert>
            ) : (
              <Suspense fallback={<Skeleton className="h-[380px]" />}>
                <NetworkGraph elements={g.data?.elements ?? []} />
              </Suspense>
            )}
          </CardContent>
        </Card>
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>Agent outputs</CardTitle>
          </CardHeader>
          <CardContent>
            <AgentCards agents={d.agents ?? []} />
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Score breakdown</CardTitle>
          </CardHeader>
          <CardContent>
            {d.breakdown ? (
              <BreakdownBars b={d.breakdown} />
            ) : (
              <p className="text-sm text-muted-foreground">No score breakdown recorded for this case.</p>
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>SHAP top factors</CardTitle>
          </CardHeader>
          <CardContent>
            <ShapList items={d.shap_top ?? []} />
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Retrieved policy evidence</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            {c.data.policy_evidence.length === 0 && (
              <p className="text-sm text-muted-foreground">
                No policy evidence (agent skipped or Qdrant unavailable).
              </p>
            )}
            {c.data.policy_evidence.map((p, i) => (
              <div key={i} className="rounded-md border p-3 text-sm">
                <div className="flex items-start justify-between gap-2">
                  <p className="font-medium">
                    {p.source}: {p.section}
                  </p>
                  {p.red_flag && <Badge variant="review">red flag</Badge>}
                </div>
                <p className="mt-1 text-muted-foreground">{p.text}</p>
                {p.url && (
                  <a
                    href={p.url}
                    target="_blank"
                    rel="noreferrer noopener"
                    className="mt-1 inline-flex items-center gap-1 text-xs text-primary hover:underline"
                  >
                    source <ExternalLink className="h-3 w-3" />
                  </a>
                )}
              </div>
            ))}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Similar past cases</CardTitle>
          </CardHeader>
          <CardContent className="space-y-2">
            {c.data.similar_cases.length === 0 && (
              <p className="text-sm text-muted-foreground">No similar cases in case memory yet.</p>
            )}
            {c.data.similar_cases.map((s, i) => (
              <div key={i} className="flex items-start gap-2 rounded-md border p-2 text-sm">
                <Badge variant={s.label === "fraud" ? "review" : "approve"}>{s.label}</Badge>
                <div className="flex-1">
                  <p>{s.summary}</p>
                  <p className="text-xs text-muted-foreground">
                    {s.typology} &middot; {s.amount_band}
                  </p>
                </div>
                <span className="font-mono text-xs">{s.similarity.toFixed(2)}</span>
              </div>
            ))}
          </CardContent>
        </Card>
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>LLM explanation</CardTitle>
          </CardHeader>
          <CardContent>
            <ExplanationStream txnId={d.txn_id} initial={d.explanation ?? null} />
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
