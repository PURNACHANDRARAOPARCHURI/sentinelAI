import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Radio } from "lucide-react";
import { api } from "@/lib/api";
import { useSSE } from "@/lib/sse";
import type { QueueItem } from "@/lib/types";
import { formatINR, scoreColor, timeAgo } from "@/lib/utils";
import { TXN_TYPES } from "@/lib/schemas";
import { StatusBadge } from "@/components/risk";
import {
  Alert,
  Badge,
  Card,
  CardContent,
  Input,
  Label,
  Select,
  Skeleton,
  TBody,
  TD,
  TH,
  THead,
  TR,
  Table,
} from "@/components/ui";

export default function QueuePage() {
  const nav = useNavigate();
  const qc = useQueryClient();
  const [status, setStatus] = useState("open");
  const [minScore, setMinScore] = useState(0);
  const [type, setType] = useState("");
  const [live, setLive] = useState(0);
  const params = new URLSearchParams({
    status,
    min_score: String(minScore),
    ...(type ? { txn_type: type } : {}),
  });
  const q = useQuery({
    queryKey: ["queue", status, minScore, type],
    queryFn: () => api<{ items: QueueItem[] }>(`/v1/queue?${params}`),
  });
  // deep link from a staff alert / live monitor: /queue?txn=<id> opens that payment's case
  const [sp] = useSearchParams();
  const want = sp.get("txn");
  useEffect(() => {
    if (!want) return;
    const hit = q.data?.items.find((i) => i.txn_id === want);
    if (hit) nav(`/cases/${hit.case_id}`, { replace: true });
    else if (q.data) {
      // the case is persisted by the outbox a moment after the decision - retry shortly
      const t = setTimeout(() => qc.invalidateQueries({ queryKey: ["queue"] }), 1500);
      return () => clearTimeout(t);
    }
  }, [want, q.data, nav, qc]);
  useSSE("/v1/queue/stream", {
    case: () => {
      setLive((n) => n + 1);
      // the outbox persists the case shortly after the decision: refetch with a small delay
      setTimeout(() => qc.invalidateQueries({ queryKey: ["queue"] }), 1500);
    },
    labelled: () => qc.invalidateQueries({ queryKey: ["queue"] }),
  });

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-2xl font-bold">Review queue</h1>
        <Badge variant="secondary" className="gap-1">
          <Radio className="h-3 w-3 text-review" /> live {live > 0 ? `(+${live})` : ""}
        </Badge>
      </div>
      <Card>
        <CardContent className="grid gap-3 pt-4 sm:grid-cols-3 sm:pt-5">
          <div className="space-y-1">
            <Label htmlFor="st">Status</Label>
            <Select id="st" value={status} onChange={(e) => setStatus(e.target.value)}>
              <option value="open">Open</option>
              <option value="escalated">Escalated</option>
              <option value="closed">Closed</option>
              <option value="all">All</option>
            </Select>
          </div>
          <div className="space-y-1">
            <Label htmlFor="ms">Min score: {minScore.toFixed(2)}</Label>
            <Input
              id="ms"
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={minScore}
              onChange={(e) => setMinScore(Number(e.target.value))}
              className="px-0"
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor="ty">Type</Label>
            <Select id="ty" value={type} onChange={(e) => setType(e.target.value)}>
              <option value="">All types</option>
              {TXN_TYPES.map((t) => (
                <option key={t}>{t}</option>
              ))}
            </Select>
          </div>
        </CardContent>
      </Card>
      {q.error ? (
        <Alert tone="error">Queue unavailable.</Alert>
      ) : q.isLoading ? (
        <Skeleton className="h-64" />
      ) : (
        <Card>
          <Table>
            <THead>
              <TR>
                <TH>Risk</TH>
                <TH>Amount</TH>
                <TH>Type</TH>
                <TH className="hidden md:table-cell">Sender &rarr; Receiver</TH>
                <TH>Case</TH>
                <TH className="hidden sm:table-cell">Txn</TH>
                <TH>When</TH>
              </TR>
            </THead>
            <TBody>
              {q.data?.items.map((c) => (
                <TR key={c.case_id} className="cursor-pointer" onClick={() => nav(`/cases/${c.case_id}`)}>
                  <TD>
                    <span className="font-mono font-semibold" style={{ color: scoreColor(c.score) }}>
                      {c.score.toFixed(3)}
                    </span>
                  </TD>
                  <TD className="font-medium">{formatINR(c.amount)}</TD>
                  <TD>{c.type}</TD>
                  <TD className="hidden font-mono text-xs md:table-cell">
                    {c.sender_acct} &rarr; {c.receiver_acct}
                  </TD>
                  <TD>
                    <Badge variant="outline">{c.status}</Badge>
                  </TD>
                  <TD className="hidden sm:table-cell">
                    <StatusBadge status={c.txn_status} />
                  </TD>
                  <TD className="whitespace-nowrap text-xs text-muted-foreground">{timeAgo(c.ts)}</TD>
                </TR>
              ))}
              {q.data?.items.length === 0 && (
                <TR>
                  <TD colSpan={7} className="py-10 text-center text-muted-foreground">
                    Queue is empty.
                  </TD>
                </TR>
              )}
            </TBody>
          </Table>
        </Card>
      )}
    </div>
  );
}
