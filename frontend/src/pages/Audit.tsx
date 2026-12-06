import { useState } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { Lock, Search } from "lucide-react";
import { api } from "@/lib/api";
import {
  Alert,
  Button,
  Card,
  CardContent,
  Input,
  Label,
  Skeleton,
  TBody,
  TD,
  TH,
  THead,
  TR,
  Table,
} from "@/components/ui";

interface Row {
  seq: number;
  ts: string;
  actor: string;
  action: string;
  entity: string;
  details: Record<string, unknown>;
}

export default function AuditPage() {
  const [q, setQ] = useState("");
  const [action, setAction] = useState("");
  const [applied, setApplied] = useState({ q: "", action: "" });
  const r = useInfiniteQuery({
    queryKey: ["audit", applied],
    initialPageParam: 0,
    queryFn: ({ pageParam }) => {
      const p = new URLSearchParams({ limit: "100" });
      if (applied.q) p.set("q", applied.q);
      if (applied.action) p.set("action", applied.action);
      if (pageParam) p.set("before_seq", String(pageParam));
      return api<{ items: Row[] }>(`/v1/audit?${p}`);
    },
    getNextPageParam: (last) =>
      last.items.length === 100 ? last.items[last.items.length - 1].seq : undefined,
  });
  const rows = r.data?.pages.flatMap((p) => p.items) ?? [];
  return (
    <div className="space-y-4">
      <div>
        <h1 className="flex items-center gap-2 text-2xl font-bold">
          <Lock className="h-5 w-5" />
          Audit log
        </h1>
        <p className="text-sm text-muted-foreground">
          Insert-only: UPDATE / DELETE / TRUNCATE are revoked and blocked by a database trigger.
        </p>
      </div>
      <Card>
        <CardContent className="pt-4 sm:pt-5">
          <form
            className="grid gap-3 sm:grid-cols-[1fr_200px_auto]"
            onSubmit={(e) => (e.preventDefault(), setApplied({ q, action }))}
          >
            <div className="space-y-1">
              <Label htmlFor="aq">Search entity / details</Label>
              <Input
                id="aq"
                value={q}
                maxLength={100}
                onChange={(e) => setQ(e.target.value)}
                placeholder="transaction id, rule name..."
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="aa">Action</Label>
              <Input
                id="aa"
                value={action}
                onChange={(e) => setAction(e.target.value)}
                placeholder="decision, label_fraud, rule_update..."
              />
            </div>
            <Button className="self-end">
              <Search className="h-4 w-4" />
              Search
            </Button>
          </form>
        </CardContent>
      </Card>
      {r.error ? (
        <Alert tone="error">Audit log unavailable.</Alert>
      ) : r.isLoading ? (
        <Skeleton className="h-64" />
      ) : (
        <Card>
          <Table>
            <THead>
              <TR>
                <TH>#</TH>
                <TH>Time</TH>
                <TH>Actor</TH>
                <TH>Action</TH>
                <TH>Entity</TH>
                <TH className="hidden md:table-cell">Details</TH>
              </TR>
            </THead>
            <TBody>
              {rows.map((x) => (
                <TR key={x.seq}>
                  <TD className="font-mono text-xs">{x.seq}</TD>
                  <TD className="whitespace-nowrap text-xs">{new Date(x.ts).toLocaleString("en-IN")}</TD>
                  <TD className="text-xs">{x.actor.split(":")[0]}</TD>
                  <TD className="text-xs font-medium">{x.action}</TD>
                  <TD className="max-w-[220px] truncate font-mono text-xs" title={x.entity}>
                    {x.entity}
                  </TD>
                  <TD
                    className="hidden max-w-[360px] truncate font-mono text-xs text-muted-foreground md:table-cell"
                    title={JSON.stringify(x.details)}
                  >
                    {JSON.stringify(x.details)}
                  </TD>
                </TR>
              ))}
            </TBody>
          </Table>
          {r.hasNextPage && (
            <div className="p-3 text-center">
              <Button variant="outline" onClick={() => r.fetchNextPage()} disabled={r.isFetchingNextPage}>
                Load more
              </Button>
            </div>
          )}
        </Card>
      )}
    </div>
  );
}
