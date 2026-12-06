import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { CircleCheck, CircleX, CircleHelp, RotateCcw, Upload } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type { ModelVersion, ServiceStatus } from "@/lib/types";
import { cn, ms, pct } from "@/lib/utils";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  Skeleton,
  TBody,
  TD,
  TH,
  THead,
  TR,
  Table,
} from "@/components/ui";

interface Services {
  mode: string;
  services: ServiceStatus[];
  upstash: { used: number | null; budget: number; pct: number | null; alert: boolean; metered: boolean };
  outbox_pending: number | null;
}
interface Latency {
  stages: Record<string, { p50: number | null; p95: number | null; count: number; budget_ms: number | null }>;
  model: { version: string; heuristic: boolean };
}
interface Drift {
  available: boolean;
  detail?: string;
  computed_at?: string;
  dataset_drift?: boolean;
  share_drifted?: number;
  columns?: { column: string; drift_score: number; drift_detected: boolean; test: string }[];
}

const NAMES: Record<string, string> = {
  neon: "Neon PostgreSQL",
  qdrant: "Qdrant",
  redis: "Upstash Redis",
  llm: "LLM (llama.cpp)",
};

function ServiceCard({ s }: { s: ServiceStatus }) {
  const Icon = s.status === "up" ? CircleCheck : s.status === "down" ? CircleX : CircleHelp;
  return (
    <Card data-testid={`svc-${s.service}`}>
      <CardContent className="space-y-1 pt-4 sm:pt-5">
        <div className="flex items-center justify-between">
          <p className="font-medium">{NAMES[s.service] ?? s.service}</p>
          <Icon
            className={cn(
              "h-5 w-5",
              s.status === "up"
                ? "text-approve"
                : s.status === "down"
                  ? "text-review"
                  : "text-muted-foreground",
            )}
          />
        </div>
        <p className="text-xs text-muted-foreground">
          {s.provider} &middot; breaker {s.breaker ?? "-"}
        </p>
        <p className="font-mono text-sm">{ms(s.latency_ms)}</p>
        {s.degraded && <Badge variant="review">degraded</Badge>}
        {s.note && <p className="text-xs text-muted-foreground">{s.note}</p>}
      </CardContent>
    </Card>
  );
}

export default function MonitoringPage() {
  const qc = useQueryClient();
  const svc = useQuery({
    queryKey: ["svc"],
    queryFn: () => api<Services>("/v1/monitoring/services"),
    refetchInterval: 20000,
  });
  const lat = useQuery({
    queryKey: ["lat"],
    queryFn: () => api<Latency>("/v1/monitoring/latency"),
    refetchInterval: 10000,
  });
  const drift = useQuery({ queryKey: ["drift"], queryFn: () => api<Drift>("/v1/monitoring/drift") });
  const models = useQuery({
    queryKey: ["models"],
    queryFn: () =>
      api<{ items: ModelVersion[]; serving: { version: string; heuristic: boolean } }>("/v1/models"),
  });
  const promote = useMutation({
    mutationFn: (id: number) => api(`/v1/models/${id}/promote`, { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["models"] }),
  });
  const stages = Object.entries(lat.data?.stages ?? {})
    .filter(([k]) => !k.startsWith("agent_"))
    .map(([k, v]) => ({ stage: k, p50: v.p50 ?? 0, p95: v.p95 ?? 0, budget: v.budget_ms }));
  const up = svc.data?.upstash;

  return (
    <div className="space-y-5">
      <h1 className="text-2xl font-bold">Monitoring</h1>
      <section className="space-y-3">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">
          Service health ({svc.data?.mode ?? "..."})
        </h2>
        {svc.isLoading ? (
          <Skeleton className="h-28" />
        ) : (
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
            {svc.data?.services.map((s) => <ServiceCard key={s.service} s={s} />)}
            <Card data-testid="upstash-budget">
              <CardContent className="space-y-2 pt-4 sm:pt-5">
                <p className="font-medium">Upstash budget</p>
                {up?.metered ? (
                  <>
                    <div className="h-2 rounded bg-muted">
                      <div
                        className={cn("h-2 rounded", up.alert ? "bg-review" : "bg-primary")}
                        style={{ width: `${Math.min(100, (up.pct ?? 0) * 100)}%` }}
                      />
                    </div>
                    <p className="font-mono text-xs">
                      {(up.used ?? 0).toLocaleString("en-IN")} / {up.budget.toLocaleString("en-IN")} (
                      {pct(up.pct ?? 0)})
                    </p>
                    {up.alert && <Badge variant="review">&gt; 80% - alert sent</Badge>}
                  </>
                ) : (
                  <p className="text-xs text-muted-foreground">self-host Valkey: not metered</p>
                )}
                <p className="text-xs text-muted-foreground">
                  outbox pending: {svc.data?.outbox_pending ?? "-"}
                </p>
              </CardContent>
            </Card>
          </div>
        )}
      </section>

      <div className="grid gap-5 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Latency p50 / p95 per stage (ms)</CardTitle>
            <CardDescription>last 500 requests, this API instance</CardDescription>
          </CardHeader>
          <CardContent className="h-[300px]">
            <ResponsiveContainer>
              <BarChart data={stages} layout="vertical" margin={{ left: 20 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="hsl(var(--border))" />
                <XAxis type="number" tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }} />
                <YAxis
                  type="category"
                  dataKey="stage"
                  width={100}
                  tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }}
                />
                <Tooltip
                  contentStyle={{
                    background: "hsl(var(--card))",
                    border: "1px solid hsl(var(--border))",
                    fontSize: 12,
                  }}
                />
                <Legend wrapperStyle={{ fontSize: 12 }} />
                <Bar dataKey="p50" fill="hsl(var(--primary))" isAnimationActive={false} />
                <Bar dataKey="p95" fill="hsl(var(--stepup))" isAnimationActive={false} />
              </BarChart>
            </ResponsiveContainer>
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Data drift (Evidently)</CardTitle>
            <CardDescription>live features vs training holdout</CardDescription>
          </CardHeader>
          <CardContent>
            {!drift.data?.available ? (
              <p className="text-sm text-muted-foreground">{drift.data?.detail ?? "Loading..."}</p>
            ) : (
              <div className="space-y-2">
                <p className="text-sm">
                  Dataset drift:{" "}
                  <Badge variant={drift.data.dataset_drift ? "review" : "approve"}>
                    {drift.data.dataset_drift ? "detected" : "none"}
                  </Badge>{" "}
                  ({pct(drift.data.share_drifted ?? 0)} of columns) &middot;{" "}
                  {new Date(drift.data.computed_at!).toLocaleString("en-IN")}
                </p>
                <div className="max-h-56 overflow-y-auto">
                  <Table>
                    <THead>
                      <TR>
                        <TH>Feature</TH>
                        <TH>Score</TH>
                        <TH>Test</TH>
                      </TR>
                    </THead>
                    <TBody>
                      {drift.data.columns?.slice(0, 20).map((c) => (
                        <TR key={c.column}>
                          <TD className="font-mono text-xs">{c.column}</TD>
                          <TD className={cn("font-mono text-xs", c.drift_detected && "text-review")}>
                            {c.drift_score.toFixed(3)}
                          </TD>
                          <TD className="text-xs">{c.test}</TD>
                        </TR>
                      ))}
                    </TBody>
                  </Table>
                </div>
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Model versions</CardTitle>
          <CardDescription>
            Serving: <span className="font-mono">{models.data?.serving.version}</span>
            {models.data?.serving.heuristic && (
              <Badge variant="stepup" className="ml-2">
                heuristic fallback - run make train
              </Badge>
            )}
          </CardDescription>
        </CardHeader>
        <CardContent>
          {promote.error && (
            <Alert tone="error" className="mb-3">
              {promote.error instanceof ApiError ? (promote.error.detail ?? promote.error.title) : "Failed"}
            </Alert>
          )}
          <Table>
            <THead>
              <TR>
                <TH>Version</TH>
                <TH>Stage</TH>
                <TH>PR-AUC</TH>
                <TH>ROC-AUC</TH>
                <TH>Recall@P80</TH>
                <TH />
              </TR>
            </THead>
            <TBody>
              {models.data?.items.map((m) => {
                const fs = m.metrics as {
                  final_stack?: Record<string, number>;
                  test?: { final_stack?: Record<string, number> };
                };
                const r = fs.final_stack ?? fs.test?.final_stack ?? {};
                return (
                  <TR key={m.id}>
                    <TD className="font-mono text-xs">{m.version}</TD>
                    <TD>
                      <Badge
                        variant={
                          m.stage === "production"
                            ? "approve"
                            : m.stage === "staging"
                              ? "stepup"
                              : "secondary"
                        }
                      >
                        {m.stage}
                      </Badge>
                    </TD>
                    <TD className="font-mono">{r.pr_auc?.toFixed(3) ?? "-"}</TD>
                    <TD className="font-mono">{r.roc_auc?.toFixed(3) ?? "-"}</TD>
                    <TD className="font-mono">{r.recall_at_p80?.toFixed(3) ?? "-"}</TD>
                    <TD className="text-right">
                      {m.stage !== "production" && (
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={promote.isPending}
                          onClick={() => promote.mutate(m.id)}
                        >
                          {m.stage === "archived" ? (
                            <>
                              <RotateCcw className="h-3 w-3" /> Roll back
                            </>
                          ) : (
                            <>
                              <Upload className="h-3 w-3" /> Promote
                            </>
                          )}
                        </Button>
                      )}
                    </TD>
                  </TR>
                );
              })}
            </TBody>
          </Table>
          <p className="mt-3 text-xs text-muted-foreground">
            Metrics are from time-based held-out splits of synthetic or benchmark data. They are not evidence
            of real-world accuracy.
          </p>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Grafana</CardTitle>
          <CardDescription>Prometheus metrics + Loki logs</CardDescription>
        </CardHeader>
        <CardContent>
          <iframe
            title="Grafana overview"
            src="/grafana/d/sentinel-main/sentinelai-overview?orgId=1&kiosk&theme=light"
            className="h-[480px] w-full rounded-md border"
          />
        </CardContent>
      </Card>
    </div>
  );
}
