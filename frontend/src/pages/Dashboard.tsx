import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import {
  Area,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ComposedChart,
  Legend,
  Line,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { Radio } from "lucide-react";
import { api } from "@/lib/api";
import { useSSE } from "@/lib/sse";
import { formatINR, pct, timeAgo, type Decision } from "@/lib/utils";
import { DecisionBadge, Kpi } from "@/components/risk";
import {
  Alert,
  Card,
  CardContent,
  CardHeader,
  CardTitle,
  Select,
  Skeleton,
  TBody,
  TD,
  TH,
  THead,
  TR,
  Table,
} from "@/components/ui";

interface Summary {
  kpis: {
    transactions: number;
    volume_inr: number;
    flagged: number;
    step_up: number;
    blocked_inr: number;
    flag_rate: number;
    avg_score: number;
  };
  decisions: { name: Decision; value: number }[];
  risk_histogram: { bin: string; count: number }[];
  top_risky_accounts: { account: string; max_score: number; flagged_txns: number; amount_inr: number }[];
}
interface Series {
  points: { ts: string; volume: number; flagged: number; fraud_rate: number; amount_inr: number }[];
}
interface FeedItem {
  txn_id: string;
  ts: string;
  amount: number;
  type: string;
  decision: Decision;
  score: number;
  sender: string;
  receiver: string;
}

const PIE = { APPROVE: "hsl(var(--approve))", STEP_UP: "hsl(var(--stepup))", REVIEW: "hsl(var(--review))" };
const axis = { fontSize: 11, fill: "hsl(var(--muted-foreground))" };
const tip = {
  contentStyle: {
    background: "hsl(var(--card))",
    border: "1px solid hsl(var(--border))",
    borderRadius: 8,
    fontSize: 12,
  },
};

export default function DashboardPage() {
  const [hours, setHours] = useState(24);
  const sum = useQuery({
    queryKey: ["summary", hours],
    queryFn: () => api<Summary>(`/v1/dashboard/summary?hours=${hours}`),
    refetchInterval: 15000,
  });
  const ts = useQuery({
    queryKey: ["ts", hours],
    queryFn: () =>
      api<Series>(`/v1/dashboard/timeseries?hours=${hours}&bucket=${hours > 72 ? "day" : "hour"}`),
    refetchInterval: 30000,
  });
  const [feed, setFeed] = useState<FeedItem[]>([]);
  useSSE("/v1/dashboard/feed", { decision: (d) => setFeed((f) => [d as FeedItem, ...f].slice(0, 25)) });

  if (sum.error) return <Alert tone="error">Dashboard unavailable (database unreachable?).</Alert>;
  const k = sum.data?.kpis;
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-bold">Dashboard</h1>
        <Select
          className="w-40"
          value={hours}
          onChange={(e) => setHours(Number(e.target.value))}
          aria-label="Time window"
        >
          <option value={24}>Last 24 hours</option>
          <option value={168}>Last 7 days</option>
          <option value={720}>Last 30 days</option>
        </Select>
      </div>
      {!k ? (
        <Skeleton className="h-24" />
      ) : (
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
          <Kpi label="Transactions" value={k.transactions.toLocaleString("en-IN")} />
          <Kpi label="Volume" value={formatINR(k.volume_inr, true)} />
          <Kpi
            label="Flagged (review)"
            value={k.flagged.toLocaleString("en-IN")}
            hint={`${pct(k.flag_rate, 2)} of volume`}
          />
          <Kpi label="Step-up OTP" value={k.step_up.toLocaleString("en-IN")} />
          <Kpi
            label="Blocked"
            value={formatINR(k.blocked_inr, true)}
            hint={`avg score ${k.avg_score.toFixed(3)}`}
          />
        </div>
      )}
      <div className="grid gap-5 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>Volume vs flag rate</CardTitle>
          </CardHeader>
          <CardContent className="h-[280px]">
            <ResponsiveContainer>
              <ComposedChart
                data={(ts.data?.points ?? []).map((p) => ({
                  ...p,
                  t: new Date(p.ts).toLocaleString("en-IN", { day: "2-digit", hour: "2-digit" }),
                }))}
              >
                <CartesianGrid strokeDasharray="3 3" stroke="hsl(var(--border))" />
                <XAxis dataKey="t" tick={axis} minTickGap={24} />
                <YAxis yAxisId="v" tick={axis} />
                <YAxis yAxisId="r" orientation="right" tick={axis} tickFormatter={(v) => pct(v, 0)} />
                <Tooltip {...tip} formatter={(v: number, n: string) => (n === "flag rate" ? pct(v, 2) : v)} />
                <Legend wrapperStyle={{ fontSize: 12 }} />
                <Area
                  yAxisId="v"
                  dataKey="volume"
                  name="volume"
                  fill="hsl(var(--primary) / 0.15)"
                  stroke="hsl(var(--primary))"
                />
                <Line
                  yAxisId="r"
                  dataKey="fraud_rate"
                  name="flag rate"
                  stroke="hsl(var(--review))"
                  dot={false}
                  strokeWidth={2}
                />
              </ComposedChart>
            </ResponsiveContainer>
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Decisions</CardTitle>
          </CardHeader>
          <CardContent className="h-[280px]">
            <ResponsiveContainer>
              <PieChart>
                <Pie
                  data={sum.data?.decisions ?? []}
                  dataKey="value"
                  nameKey="name"
                  innerRadius={55}
                  outerRadius={90}
                  paddingAngle={2}
                >
                  {(sum.data?.decisions ?? []).map((d) => (
                    <Cell key={d.name} fill={PIE[d.name]} />
                  ))}
                </Pie>
                <Tooltip {...tip} />
                <Legend wrapperStyle={{ fontSize: 12 }} />
              </PieChart>
            </ResponsiveContainer>
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Risk score histogram</CardTitle>
          </CardHeader>
          <CardContent className="h-[240px]">
            <ResponsiveContainer>
              <BarChart data={sum.data?.risk_histogram ?? []}>
                <XAxis dataKey="bin" tick={{ ...axis, fontSize: 9 }} interval={1} />
                <YAxis tick={axis} scale="sqrt" />
                <Tooltip {...tip} />
                <Bar dataKey="count" isAnimationActive={false}>
                  {(sum.data?.risk_histogram ?? []).map((b, i) => (
                    <Cell key={b.bin} fill={i < 3 ? PIE.APPROVE : i < 7 ? PIE.STEP_UP : PIE.REVIEW} />
                  ))}
                </Bar>
              </BarChart>
            </ResponsiveContainer>
          </CardContent>
        </Card>
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>Top risky accounts</CardTitle>
          </CardHeader>
          <CardContent>
            <Table>
              <THead>
                <TR>
                  <TH>Account</TH>
                  <TH>Max score</TH>
                  <TH>Flagged txns</TH>
                  <TH>Amount</TH>
                </TR>
              </THead>
              <TBody>
                {(sum.data?.top_risky_accounts ?? []).map((a) => (
                  <TR key={a.account}>
                    <TD className="font-mono text-xs">{a.account}</TD>
                    <TD className="font-mono">{a.max_score.toFixed(3)}</TD>
                    <TD>{a.flagged_txns}</TD>
                    <TD>{formatINR(a.amount_inr)}</TD>
                  </TR>
                ))}
              </TBody>
            </Table>
          </CardContent>
        </Card>
      </div>
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Radio className="h-4 w-4 animate-pulse text-review" />
            Live feed
          </CardTitle>
        </CardHeader>
        <CardContent>
          {feed.length === 0 ? (
            <p className="text-sm text-muted-foreground">Waiting for new transactions...</p>
          ) : (
            <ul className="divide-y">
              {feed.map((f) => (
                <li key={f.txn_id} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2 text-sm">
                  <DecisionBadge decision={f.decision} />
                  <Link to={`/result/${f.txn_id}`} className="font-medium hover:underline">
                    {formatINR(f.amount)}
                  </Link>
                  <span className="text-muted-foreground">
                    {f.type} {f.sender} &rarr; {f.receiver}
                  </span>
                  <span className="ml-auto font-mono text-xs">
                    {f.score.toFixed(3)} &middot; {timeAgo(f.ts)}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
