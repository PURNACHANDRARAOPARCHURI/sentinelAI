import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, Trash2 } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type { Rule } from "@/lib/types";
import { TXN_TYPES } from "@/lib/schemas";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  Input,
  Label,
  Select,
  TBody,
  TD,
  TH,
  THead,
  TR,
  Table,
} from "@/components/ui";

const KINDS = [
  "receiver_blacklist",
  "sender_blacklist",
  "device_blacklist",
  "velocity",
  "amount_cap",
  "type_amount_cap",
] as const;
type Kind = (typeof KINDS)[number];

function paramsSummary(r: Rule) {
  const p = r.params as Record<string, unknown>;
  if (r.kind.endsWith("blacklist")) return `${(p.values as string[] | undefined)?.length ?? 0} entries`;
  if (r.kind === "velocity") return `> ${p.max_per_hour}/hour`;
  if (r.kind === "type_amount_cap") return `${p.type} > Rs.${Number(p.max_amount).toLocaleString("en-IN")}`;
  return `> Rs.${Number(p.max_amount).toLocaleString("en-IN")}`;
}

function buildParams(kind: Kind, value: string, type: string) {
  if (kind.endsWith("blacklist"))
    return {
      values: value
        .split(/[\s,]+/)
        .map((v) => v.trim().toUpperCase())
        .filter(Boolean),
    };
  if (kind === "velocity") return { max_per_hour: parseInt(value, 10) };
  if (kind === "type_amount_cap") return { type, max_amount: Number(value) };
  return { max_amount: Number(value) };
}

export default function RulesPage() {
  const qc = useQueryClient();
  const q = useQuery({
    queryKey: ["rules"],
    queryFn: () => api<{ items: Rule[]; cfg_version: string | null }>("/v1/rules"),
  });
  const [form, setForm] = useState({
    name: "",
    kind: "receiver_blacklist" as Kind,
    value: "",
    type: "UPI",
    action: "REVIEW",
  });
  const [editing, setEditing] = useState<{ id: number; value: string } | null>(null);
  const done = () => qc.invalidateQueries({ queryKey: ["rules"] });
  const create = useMutation({
    mutationFn: () =>
      api("/v1/rules", {
        method: "POST",
        json: {
          name: form.name,
          kind: form.kind,
          action: form.action,
          params: buildParams(form.kind, form.value, form.type),
        },
      }),
    onSuccess: () => (setForm({ ...form, name: "", value: "" }), done()),
  });
  const patch = useMutation({
    mutationFn: ({ id, body }: { id: number; body: Record<string, unknown> }) =>
      api(`/v1/rules/${id}`, { method: "PATCH", json: body }),
    onSuccess: () => (setEditing(null), done()),
  });
  const del = useMutation({
    mutationFn: (id: number) => api(`/v1/rules/${id}`, { method: "DELETE" }),
    onSuccess: done,
  });
  const err = create.error ?? patch.error ?? del.error;

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-2xl font-bold">Hard rules</h1>
        <p className="text-sm text-muted-foreground">
          Changes go to Neon, are re-published to Redis and bump <code>cfg:version</code> - every API instance
          reloads on its next transaction. Current version: {q.data?.cfg_version ?? "-"}
        </p>
      </div>
      {err && (
        <Alert tone="error">
          {err instanceof ApiError ? (err.errors?.[0]?.msg ?? err.detail ?? err.title) : "Failed"}
        </Alert>
      )}
      <Card>
        <CardHeader>
          <CardTitle>Add rule</CardTitle>
          <CardDescription>Blacklists: account numbers / device ids separated by commas.</CardDescription>
        </CardHeader>
        <CardContent>
          <form
            className="grid gap-3 sm:grid-cols-2 lg:grid-cols-6"
            onSubmit={(e) => (e.preventDefault(), create.mutate())}
          >
            <div className="space-y-1 lg:col-span-2">
              <Label htmlFor="rn">Name</Label>
              <Input
                id="rn"
                required
                pattern="[\w.-]{3,80}"
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
                placeholder="block_known_mules"
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="rk">Kind</Label>
              <Select
                id="rk"
                value={form.kind}
                onChange={(e) => setForm({ ...form, kind: e.target.value as Kind })}
              >
                {KINDS.map((k) => (
                  <option key={k}>{k}</option>
                ))}
              </Select>
            </div>
            {form.kind === "type_amount_cap" && (
              <div className="space-y-1">
                <Label htmlFor="rt">Type</Label>
                <Select
                  id="rt"
                  value={form.type}
                  onChange={(e) => setForm({ ...form, type: e.target.value })}
                >
                  {TXN_TYPES.map((t) => (
                    <option key={t}>{t}</option>
                  ))}
                </Select>
              </div>
            )}
            <div className="space-y-1">
              <Label htmlFor="rv">
                {form.kind.endsWith("blacklist")
                  ? "Values"
                  : form.kind === "velocity"
                    ? "Max per hour"
                    : "Max amount (Rs.)"}
              </Label>
              <Input
                id="rv"
                required
                value={form.value}
                onChange={(e) => setForm({ ...form, value: e.target.value })}
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="ra">Action</Label>
              <Select
                id="ra"
                value={form.action}
                onChange={(e) => setForm({ ...form, action: e.target.value })}
              >
                <option value="STEP_UP">STEP_UP</option>
                <option value="REVIEW">REVIEW</option>
              </Select>
            </div>
            <Button className="self-end" disabled={create.isPending}>
              <Plus className="h-4 w-4" />
              Add
            </Button>
          </form>
        </CardContent>
      </Card>
      <Card>
        <Table>
          <THead>
            <TR>
              <TH>Name</TH>
              <TH>Kind</TH>
              <TH>Params</TH>
              <TH>Action</TH>
              <TH>Enabled</TH>
              <TH />
            </TR>
          </THead>
          <TBody>
            {q.data?.items.map((r) => (
              <TR key={r.id}>
                <TD className="font-medium">{r.name}</TD>
                <TD className="text-xs">{r.kind}</TD>
                <TD className="text-xs">
                  {editing?.id === r.id ? (
                    <form
                      className="flex gap-1"
                      onSubmit={(e) => (
                        e.preventDefault(),
                        patch.mutate({
                          id: r.id,
                          body: {
                            params: buildParams(
                              r.kind as Kind,
                              editing.value,
                              String((r.params as { type?: string }).type ?? "UPI"),
                            ),
                          },
                        })
                      )}
                    >
                      <Input
                        className="h-8"
                        value={editing.value}
                        onChange={(e) => setEditing({ id: r.id, value: e.target.value })}
                      />
                      <Button size="sm">Save</Button>
                    </form>
                  ) : (
                    <button
                      className="underline-offset-4 hover:underline"
                      onClick={() =>
                        setEditing({
                          id: r.id,
                          value: r.kind.endsWith("blacklist")
                            ? ((r.params as { values?: string[] }).values ?? []).join(", ")
                            : String(
                                (r.params as Record<string, unknown>).max_per_hour ??
                                  (r.params as Record<string, unknown>).max_amount ??
                                  "",
                              ),
                        })
                      }
                    >
                      {paramsSummary(r)}
                    </button>
                  )}
                </TD>
                <TD>
                  <Badge variant={r.action === "REVIEW" ? "review" : "stepup"}>{r.action}</Badge>
                </TD>
                <TD>
                  <input
                    type="checkbox"
                    aria-label={`Enable ${r.name}`}
                    className="h-4 w-4 accent-[hsl(var(--primary))]"
                    checked={r.enabled}
                    onChange={(e) => patch.mutate({ id: r.id, body: { enabled: e.target.checked } })}
                  />
                </TD>
                <TD className="text-right">
                  <Button
                    size="icon"
                    variant="ghost"
                    aria-label={`Delete ${r.name}`}
                    onClick={() => confirm(`Delete rule ${r.name}?`) && del.mutate(r.id)}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                </TD>
              </TR>
            ))}
          </TBody>
        </Table>
      </Card>
    </div>
  );
}
