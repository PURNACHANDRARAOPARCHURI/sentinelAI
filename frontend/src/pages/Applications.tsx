import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Landmark, XCircle } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { useSSE } from "@/lib/sse";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardHeader,
  CardTitle,
  Select,
  Skeleton,
} from "@/components/ui";

interface Application {
  user_id: string;
  status: "pending" | "approved" | "rejected";
  submitted_at: string | null;
  full_name: string;
  email: string;
  phone: string;
  phone_verified: boolean;
  account_type: string;
  date_of_birth: string | null;
  gender: string | null;
  father_name: string | null;
  marital_status: string | null;
  address: string;
  occupation: string | null;
  annual_income: string | null;
  pan: string | null;
  aadhaar: string | null;
  nominee: string | null;
  reject_reason: string | null;
  reviewed_at: string | null;
}

const ROWS: [keyof Application, string][] = [
  ["date_of_birth", "Date of birth"],
  ["gender", "Gender"],
  ["father_name", "Father's name"],
  ["marital_status", "Marital status"],
  ["email", "E-mail"],
  ["phone", "Mobile"],
  ["address", "Address"],
  ["pan", "PAN"],
  ["aadhaar", "Aadhaar"],
  ["occupation", "Occupation"],
  ["annual_income", "Annual income"],
  ["nominee", "Nominee"],
];

function ApplicationCard({ a }: { a: Application }) {
  const qc = useQueryClient();
  const [reason, setReason] = useState("");
  const decide = useMutation({
    mutationFn: (decision: "approve" | "reject") =>
      api<{ status: string; account_no: string | null }>(`/v1/applications/${a.user_id}/decision`, {
        method: "POST",
        json: { decision, reason: decision === "reject" ? reason : null },
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["applications"] }),
  });
  const pending = a.status === "pending";
  return (
    <Card data-testid="application">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2 text-base">
          {a.full_name}
          <Badge
            variant={a.status === "approved" ? "approve" : a.status === "rejected" ? "review" : "stepup"}
          >
            {a.status}
          </Badge>
          <span className="text-sm font-normal text-muted-foreground">
            {a.account_type} account · submitted{" "}
            {a.submitted_at ? new Date(a.submitted_at).toLocaleString("en-IN") : "-"}
          </span>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
          {ROWS.map(([k, label]) => (
            <div key={k} className="flex gap-2">
              <dt className="w-32 shrink-0 text-muted-foreground">{label}</dt>
              <dd className="break-words">{String(a[k] ?? "-")}</dd>
            </div>
          ))}
        </dl>
        {!a.phone_verified && <Alert tone="warn">Mobile number not verified yet - cannot be approved.</Alert>}
        {a.reject_reason && <Alert tone="error">Rejected: {a.reject_reason}</Alert>}
        {pending && (
          <div className="space-y-2">
            <Select value={reason} onChange={(e) => setReason(e.target.value)} aria-label="Rejection reason">
              <option value="">Rejection reason (required to reject)...</option>
              <option value="KYC details could not be verified">KYC details could not be verified</option>
              <option value="Address proof mismatch">Address proof mismatch</option>
              <option value="PAN name does not match application">PAN name does not match application</option>
              <option value="Duplicate customer record">Duplicate customer record</option>
              <option value="Customer did not meet eligibility criteria">
                Did not meet eligibility criteria
              </option>
            </Select>
            <div className="flex flex-wrap gap-2">
              <Button
                variant="approve"
                disabled={decide.isPending || !a.phone_verified}
                onClick={() =>
                  window.confirm(`Approve and open a ${a.account_type} account for ${a.full_name}?`) &&
                  decide.mutate("approve")
                }
                data-testid="approve-application"
              >
                <CheckCircle2 className="h-4 w-4" /> Approve & open account
              </Button>
              <Button
                variant="destructive"
                disabled={decide.isPending || !reason}
                onClick={() =>
                  window.confirm(`Reject ${a.full_name}'s application?`) && decide.mutate("reject")
                }
                data-testid="reject-application"
              >
                <XCircle className="h-4 w-4" /> Reject
              </Button>
            </div>
          </div>
        )}
        {decide.data && (
          <Alert>
            {decide.data.account_no
              ? `Account ${decide.data.account_no} opened. The customer was notified by SMS and e-mail.`
              : "Application rejected. The customer was notified by SMS and e-mail."}
          </Alert>
        )}
        {decide.error && (
          <Alert tone="error">
            {decide.error instanceof ApiError ? (decide.error.detail ?? decide.error.title) : "Failed"}
          </Alert>
        )}
      </CardContent>
    </Card>
  );
}

/** Admin: account-opening applications. An account exists only after an admin approves it. */
export default function ApplicationsPage() {
  const [tab, setTab] = useState<"accounts" | "staff">("accounts");
  return (
    <div className="space-y-5">
      <div className="flex gap-2" role="tablist">
        {(
          [
            ["accounts", "Customer account applications"],
            ["staff", "Staff access requests"],
          ] as const
        ).map(([k, label]) => (
          <Button
            key={k}
            role="tab"
            aria-selected={tab === k}
            variant={tab === k ? "default" : "outline"}
            onClick={() => setTab(k)}
          >
            {label}
          </Button>
        ))}
      </div>
      {tab === "accounts" ? <CustomerApplications /> : <StaffRequests />}
    </div>
  );
}

function CustomerApplications() {
  const qc = useQueryClient();
  const [status, setStatus] = useState("pending");
  const q = useQuery({
    queryKey: ["applications", status],
    queryFn: () => api<{ items: Application[] }>(`/v1/applications?status=${status}`),
  });
  useSSE("/v1/applications/stream", {
    application: () => qc.invalidateQueries({ queryKey: ["applications"] }),
    decided: () => qc.invalidateQueries({ queryKey: ["applications"] }),
  });
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-bold">
            <Landmark className="h-6 w-6 text-primary" /> Account applications
          </h1>
          <p className="text-sm text-muted-foreground">
            Verify each applicant's KYC. The bank account is created only when you approve. Every decision is
            audited.
          </p>
        </div>
        <Select
          value={status}
          onChange={(e) => setStatus(e.target.value)}
          className="w-40"
          aria-label="Status"
        >
          <option value="pending">Pending</option>
          <option value="approved">Approved</option>
          <option value="rejected">Rejected</option>
          <option value="all">All</option>
        </Select>
      </div>
      {q.isLoading && <Skeleton className="h-64" />}
      {q.error && <Alert tone="error">Could not load applications.</Alert>}
      {q.data?.items.length === 0 && (
        <Card>
          <CardContent className="py-10 text-center text-muted-foreground">
            No {status} applications.
          </CardContent>
        </Card>
      )}
      {q.data?.items.map((a) => <ApplicationCard key={a.user_id} a={a} />)}
    </div>
  );
}

interface StaffRequest {
  user_id: string;
  full_name: string;
  employee_id: string | null;
  email: string;
  phone: string;
  phone_verified: boolean;
  requested_role: string;
  status: string;
  note: string | null;
  requested_at: string | null;
}

/** Admin: staff access requests (analyst / admin). Approving grants the role; nobody can approve themselves. */
export function StaffRequests() {
  const qc = useQueryClient();
  const [status, setStatus] = useState("pending");
  const [reason, setReason] = useState<Record<string, string>>({});
  const q = useQuery({
    queryKey: ["staff-requests", status],
    queryFn: () => api<{ items: StaffRequest[] }>(`/v1/staff-requests?status=${status}`),
  });
  useSSE("/v1/applications/stream", {
    staff_request: () => qc.invalidateQueries({ queryKey: ["staff-requests"] }),
    decided: () => qc.invalidateQueries({ queryKey: ["staff-requests"] }),
  });
  const decide = useMutation({
    mutationFn: ({ id, decision }: { id: string; decision: "approve" | "reject" }) =>
      api(`/v1/staff-requests/${id}/decision`, {
        method: "POST",
        json: { decision, reason: decision === "reject" ? reason[id] : null },
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["staff-requests"] }),
  });
  return (
    <div className="space-y-4">
      <div className="flex justify-end">
        <Select
          value={status}
          onChange={(e) => setStatus(e.target.value)}
          className="w-40"
          aria-label="Status"
        >
          <option value="pending">Pending</option>
          <option value="approved">Approved</option>
          <option value="rejected">Rejected</option>
          <option value="all">All</option>
        </Select>
      </div>
      {q.data?.items.length === 0 && (
        <Card>
          <CardContent className="py-10 text-center text-muted-foreground">
            No {status} staff requests.
          </CardContent>
        </Card>
      )}
      {q.data?.items.map((r) => (
        <Card key={r.user_id} data-testid="staff-request">
          <CardContent className="space-y-3 pt-5 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold">{r.full_name}</span>
              <Badge variant={r.requested_role === "admin" ? "review" : "stepup"}>
                wants {r.requested_role}
              </Badge>
              <Badge
                variant={
                  r.status === "approved" ? "approve" : r.status === "rejected" ? "review" : "secondary"
                }
              >
                {r.status}
              </Badge>
            </div>
            <p className="text-muted-foreground">
              {r.employee_id} · {r.email} · {r.phone}{" "}
              {r.phone_verified ? "(verified)" : "(mobile not verified)"}
            </p>
            {r.note && <p>“{r.note}”</p>}
            {r.status === "pending" && (
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  variant="approve"
                  disabled={decide.isPending || !r.phone_verified}
                  onClick={() =>
                    window.confirm(`Grant ${r.requested_role} access to ${r.full_name}?`) &&
                    decide.mutate({ id: r.user_id, decision: "approve" })
                  }
                >
                  <CheckCircle2 className="h-4 w-4" /> Approve access
                </Button>
                <input
                  className="h-10 flex-1 rounded-md border bg-background px-3"
                  placeholder="Reason to reject"
                  value={reason[r.user_id] ?? ""}
                  onChange={(e) => setReason((m) => ({ ...m, [r.user_id]: e.target.value }))}
                />
                <Button
                  variant="destructive"
                  disabled={decide.isPending || !(reason[r.user_id] ?? "").trim()}
                  onClick={() => decide.mutate({ id: r.user_id, decision: "reject" })}
                >
                  <XCircle className="h-4 w-4" /> Reject
                </Button>
              </div>
            )}
          </CardContent>
        </Card>
      ))}
      {decide.error && (
        <Alert tone="error">
          {decide.error instanceof ApiError ? (decide.error.detail ?? decide.error.title) : "Failed"}
        </Alert>
      )}
    </div>
  );
}
