import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowDown, Database, Server } from "lucide-react";
import { api } from "@/lib/api";
import { cn, ms } from "@/lib/utils";
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, Skeleton } from "@/components/ui";

interface Step {
  step: number;
  title: string;
  dependency: string | null;
  status: "up" | "degraded";
  p50_ms: number | null;
  p95_ms: number | null;
  stages: Record<
    string,
    { p50: number | null; p95: number | null; count: number; budget_ms: number | null } | null
  >;
}

const DETAIL: Record<number, string> = {
  1: "React + TypeScript SPA served by Caddy (auto-HTTPS). zod validation before anything is sent.",
  2: "FastAPI: pydantic validation, JWT + RBAC, slowapi rate limits, RFC 7807 errors.",
  3: "One pipelined Redis call (feat:{acct}, gfeat:{acct}, cfg:version, velocity). Shared features.py for training and serving; Neon fallback.",
  4: "XGBoost + LightGBM + CatBoost (isotonic-calibrated) + ECOD anomaly, each 0-1. SHAP from XGBoost contributions.",
  5: "Cached hard rules (blacklists, velocity, caps) then stacker v1. Score < 0.3 and no rule/graph flag -> APPROVE fast path.",
  6: "LangGraph: behavioral, context, RAG (Qdrant hybrid dense+BM25, RRF) and network agents in parallel, 800 ms timeout each.",
  7: "Stacker v2 combines ML scores with (score - 0.5) x confidence for each agent; timed-out agents contribute nothing.",
  8: "PII masking (regex + Presidio), schema checks, LLM Guard, explanation-vs-evidence number grounding.",
  9: "Final score always comes from the stacker. The LLM explanation is generated afterwards and streamed over SSE.",
  10: "Thresholds chosen offline by expected cost (Rs.): approve < 0.3 <= OTP < 0.7 <= review. Audited.",
  11: "Write-behind: XADD stream:outbox, then answer. Worker persists idempotently, debits with SELECT ... FOR UPDATE, notifies.",
  12: "Neon Postgres (system of record), Qdrant (policy_chunks, case_memory), Upstash Redis (hot store).",
  13: "Prometheus/Grafana/Loki, Langfuse, Evidently drift, Ragas, insert-only audit log, retraining with promotion gates.",
};

export default function ArchitecturePage() {
  const q = useQuery({
    queryKey: ["arch"],
    queryFn: () =>
      api<{
        steps: Step[];
        total: { p50: number | null; p95: number | null } | null;
        services: { service: string; status: string; degraded: boolean }[];
      }>("/v1/architecture"),
    refetchInterval: 5000,
  });
  const [sel, setSel] = useState(6);
  if (q.isLoading) return <Skeleton className="h-[600px]" />;
  const steps = q.data?.steps ?? [];
  const cur = steps.find((s) => s.step === sel);
  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-2xl font-bold">Architecture: 13-step workflow</h1>
        <p className="text-sm text-muted-foreground">
          Live status and latency from this API instance. End-to-end p50 {ms(q.data?.total?.p50)}, p95{" "}
          {ms(q.data?.total?.p95)}. Click a step.
        </p>
      </div>
      <div className="grid gap-5 lg:grid-cols-[1fr_360px]">
        <div className="flex flex-col items-stretch">
          {steps.map((s, i) => (
            <div key={s.step} className="flex flex-col items-center">
              <button
                onClick={() => setSel(s.step)}
                className={cn(
                  "flex w-full items-center gap-3 rounded-lg border bg-card px-4 py-3 text-left transition hover:border-primary",
                  sel === s.step && "border-primary ring-2 ring-primary/30",
                  s.step === 6 && "lg:py-4",
                )}
              >
                <span
                  className={cn(
                    "flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-xs font-bold text-white",
                    s.status === "up" ? "bg-approve" : "bg-stepup",
                  )}
                >
                  {s.step}
                </span>
                <span className="flex-1 text-sm font-medium">{s.title}</span>
                {s.p50_ms != null && (
                  <span className="font-mono text-xs text-muted-foreground">{ms(s.p50_ms)}</span>
                )}
                {s.status === "degraded" && <Badge variant="stepup">degraded</Badge>}
              </button>
              {s.step === 6 && sel === 6 && (
                <div className="mt-2 grid w-full grid-cols-2 gap-2 sm:grid-cols-4">
                  {["behavioral", "context", "rag", "network"].map((a) => {
                    const st = s.stages[`agent_${a}`];
                    return (
                      <div key={a} className="rounded-md border border-dashed p-2 text-center text-xs">
                        <p className="font-medium">{a}</p>
                        <p className="font-mono text-muted-foreground">{ms(st?.p50)}</p>
                      </div>
                    );
                  })}
                </div>
              )}
              {i < steps.length - 1 && <ArrowDown className="my-1 h-4 w-4 text-muted-foreground" />}
            </div>
          ))}
        </div>
        <div className="space-y-4 lg:sticky lg:top-20 lg:h-fit">
          {cur && (
            <Card>
              <CardHeader>
                <CardTitle>
                  Step {cur.step}: {cur.title}
                </CardTitle>
                <CardDescription>{DETAIL[cur.step]}</CardDescription>
              </CardHeader>
              <CardContent className="space-y-1 text-sm">
                {Object.entries(cur.stages).map(([k, v]) => (
                  <div key={k} className="flex justify-between gap-2 font-mono text-xs">
                    <span>{k}</span>
                    <span>
                      {v
                        ? `p50 ${ms(v.p50)} / p95 ${ms(v.p95)}${v.budget_ms ? ` (budget ${v.budget_ms} ms)` : ""}`
                        : "no samples yet"}
                    </span>
                  </div>
                ))}
                {cur.dependency && (
                  <p className="pt-2 text-xs text-muted-foreground">Depends on: {cur.dependency}</p>
                )}
              </CardContent>
            </Card>
          )}
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <Database className="h-4 w-4" />
                Services
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-1">
              {q.data?.services.map((s) => (
                <div key={s.service} className="flex items-center justify-between text-sm">
                  <span className="flex items-center gap-2">
                    <Server className="h-3 w-3" />
                    {s.service}
                  </span>
                  <Badge variant={s.degraded ? "review" : s.status === "up" ? "approve" : "secondary"}>
                    {s.degraded ? "degraded" : s.status}
                  </Badge>
                </div>
              ))}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  );
}
