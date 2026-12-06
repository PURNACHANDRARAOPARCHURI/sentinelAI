import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { Link, useNavigate } from "react-router-dom";
import { BadgeCheck, Landmark, Send, ShieldCheck } from "lucide-react";
import { api, ApiError, getSession, refreshSession } from "@/lib/api";
import { useSession } from "@/lib/session";
import { ACCOUNT_LEN, checkSchema, TXN_TYPES, type CheckForm } from "@/lib/schemas";
import type { TxnDetail } from "@/lib/types";
import { formatINR } from "@/lib/utils";
import {
  Alert,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  FieldError,
  Input,
  Label,
  Select,
  Skeleton,
} from "@/components/ui";

const TYPE_HINT: Record<string, string> = {
  UPI: "Instant, up to Rs.1 lakh per transaction",
  IMPS: "Instant, 24x7",
  NEFT: "Settles in batches",
  RTGS: "Minimum Rs.2 lakh",
  CASH_OUT: "Cash withdrawal",
  TRANSFER: "Account transfer",
  PAYMENT: "Merchant payment",
};

interface Payee {
  exists: boolean;
  account_no: string;
  active?: boolean;
  status?: string;
  holder?: string;
}

interface Me {
  accounts: string[];
  application: {
    status: string;
    account_type: string;
    submitted_at: string | null;
    reject_reason: string | null;
  } | null;
}

/** Customers can only send money once the bank has approved their account-opening application. */
export default function CheckPage() {
  const s = useSession();
  const [me, setMe] = useState<Me | null>(null);
  useEffect(() => {
    if (s?.accounts.length) return;
    let stop = false;
    const load = () =>
      api<Me>("/auth/me")
        .then(async (m) => {
          if (stop) return;
          setMe(m);
          if (m.accounts.length) await refreshSession(); // approved: put the new account into the session
        })
        .catch(() => undefined);
    load();
    const t = setInterval(load, 10_000);
    return () => {
      stop = true;
      clearInterval(t);
    };
  }, [s?.accounts.length]);
  if (s && s.accounts.length === 0) return <ApplicationStatus me={me} staff={s.role !== "customer"} />;
  return <PaymentForm />;
}

function ApplicationStatus({ me, staff = false }: { me: Me | null; staff?: boolean }) {
  const a = me?.application;
  if (!me) return <Skeleton className="mx-auto h-48 max-w-xl" />;
  if (staff && (!a || a.status === "rejected"))
    return (
      <Card className="mx-auto max-w-xl" data-testid="staff-no-account">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-xl">
            <Landmark className="h-5 w-5 text-primary" /> Personal banking
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3 text-sm">
          <p>
            You don't have a personal account yet. Employees can open one like any customer - another
            administrator approves it, and you can never review or approve your own payments.
          </p>
          {a?.status === "rejected" && (
            <Alert tone="error">Previous application not approved: {a.reject_reason}</Alert>
          )}
          <Link to="/me/open-account">
            <Button>Open a personal account</Button>
          </Link>
        </CardContent>
      </Card>
    );
  return (
    <Card className="mx-auto max-w-xl" data-testid="application-status">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-xl">
          <Landmark className="h-5 w-5 text-primary" /> Your account application
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        {!a || a.status === "pending" ? (
          <>
            <Alert tone="info">
              <b>Under review.</b> The bank is verifying your {a?.account_type ?? "savings"} account
              application. You will receive your account number by SMS and e-mail as soon as it is approved -
              this page updates automatically.
            </Alert>
            {a?.submitted_at && (
              <p className="text-muted-foreground">
                Submitted {new Date(a.submitted_at).toLocaleString("en-IN")}
              </p>
            )}
          </>
        ) : a.status === "rejected" ? (
          <Alert tone="error">
            <b>Application not approved.</b> Reason: {a.reject_reason}. Please visit your nearest branch with
            your original KYC documents.
          </Alert>
        ) : (
          <Alert tone="info">Approved - loading your account...</Alert>
        )}
      </CardContent>
    </Card>
  );
}

function PaymentForm() {
  // keep the session's account list in sync with the bank (e.g. an account renumbered or newly opened)
  useEffect(() => {
    api<Me>("/auth/me")
      .then((m) => {
        const cur = getSession()?.accounts ?? [];
        if (m.accounts.join() !== cur.join()) void refreshSession();
      })
      .catch(() => undefined);
  }, []);
  const s = useSession();
  const nav = useNavigate();
  const [err, setErr] = useState<string | null>(null);
  const f = useForm<CheckForm>({
    resolver: zodResolver(checkSchema),
    defaultValues: {
      type: "UPI",
      sender_acct: "", // typed by the user; their own accounts are offered as suggestions
      location: "Mumbai",
      device_id: "web-browser-1",
    },
  });
  const e = f.formState.errors;
  const amount = f.watch("amount");
  const type = f.watch("type");
  const receiver = f.watch("receiver_acct");
  const [payee, setPayee] = useState<Payee | null>(null);
  const [payeeBusy, setPayeeBusy] = useState(false);
  useEffect(() => {
    setPayee(null);
    if (!receiver || !/^[A-Z]{2}\d{10}$/.test(receiver)) return;
    let live = true;
    setPayeeBusy(true);
    api<Payee>(`/v1/transactions/beneficiary/${receiver}`)
      .then((p) => live && setPayee(p))
      .catch(() => live && setPayee({ exists: false, account_no: receiver }))
      .finally(() => live && setPayeeBusy(false));
    return () => {
      live = false;
    };
  }, [receiver]);
  const payeeOk = !!payee?.exists && !!payee.active;

  const onSubmit = f.handleSubmit(async (v) => {
    setErr(null);
    try {
      const body = {
        ...v,
        location: v.location || null,
        device_id: v.device_id || null,
        client_txn_id: crypto.randomUUID(),
      };
      const r = await api<TxnDetail>("/v1/transactions/check", { method: "POST", json: body });
      // the check response has no `transaction` block - add what was submitted so the result page
      // can render immediately (it then refreshes from GET /v1/transactions/{id})
      const transaction = {
        amount: body.amount,
        type: body.type,
        sender_acct: body.sender_acct,
        receiver_acct: body.receiver_acct,
        location: body.location,
        device_id: body.device_id,
      };
      nav(`/result/${r.txn_id}`, { state: { ...r, transaction } });
    } catch (x) {
      if (x instanceof ApiError && x.errors) {
        x.errors.forEach((er) =>
          f.setError(String(er.loc[er.loc.length - 1]) as keyof CheckForm, { message: er.msg }),
        );
      }
      setErr(x instanceof ApiError ? (x.detail ?? x.title) : "Cannot reach the server");
    }
  });

  return (
    <div className="mx-auto grid max-w-4xl gap-6 lg:grid-cols-[1fr_280px]">
      <Card>
        <CardHeader>
          <CardTitle className="text-xl">New transaction</CardTitle>
          <CardDescription>Every payment is risk-scored before it is executed.</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={onSubmit} className="grid gap-4 sm:grid-cols-2" noValidate>
            <div className="space-y-1.5 sm:col-span-2">
              <Label htmlFor="amount">Amount (Rs.)</Label>
              <Input
                id="amount"
                type="number"
                inputMode="decimal"
                step="0.01"
                min="0.01"
                placeholder="0.00"
                aria-invalid={!!e.amount}
                className="text-lg"
                {...f.register("amount")}
              />
              <div className="flex justify-between text-xs text-muted-foreground">
                <FieldError msg={e.amount?.message} />
                <span className="ml-auto">{amount ? formatINR(Number(amount)) : ""}</span>
              </div>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="type">Type</Label>
              <Select id="type" {...f.register("type")}>
                {TXN_TYPES.map((t) => (
                  <option key={t} value={t}>
                    {t.replace("_", " ")}
                  </option>
                ))}
              </Select>
              <p className="text-xs text-muted-foreground">{TYPE_HINT[type]}</p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="sender_acct">Sender account no.</Label>
              {/* free text; the user's own accounts are suggestions. The server only debits accounts you own. */}
              <Input
                id="sender_acct"
                list="own-accounts"
                autoCapitalize="characters"
                placeholder="e.g. SB0000000000"
                aria-invalid={!!e.sender_acct}
                {...f.register("sender_acct")}
              />
              <datalist id="own-accounts">
                {(s?.accounts ?? []).map((a) => (
                  <option key={a} value={a} />
                ))}
              </datalist>
              <FieldError msg={e.sender_acct?.message} />
            </div>
            <div className="space-y-1.5 sm:col-span-2">
              <Label htmlFor="receiver_acct">Receiver account no.</Label>
              <Input
                id="receiver_acct"
                autoCapitalize="characters"
                autoComplete="off"
                spellCheck={false}
                maxLength={ACCOUNT_LEN}
                placeholder="MR0000000001"
                className="font-mono tracking-wider"
                aria-invalid={!!e.receiver_acct}
                aria-describedby="receiver-help"
                {...f.register("receiver_acct", {
                  onChange: (ev) => {
                    ev.target.value = ev.target.value.toUpperCase().replace(/[^A-Z0-9]/g, "");
                  },
                })}
              />
              <div className="flex justify-between text-xs text-muted-foreground" id="receiver-help">
                <span>
                  Enter exactly <b>12 characters</b>: 2 letters + 10 digits
                </span>
                <span
                  className={
                    (receiver?.length ?? 0) === ACCOUNT_LEN ? "text-approve" : "text-muted-foreground"
                  }
                  data-testid="receiver-count"
                >
                  {receiver?.length ?? 0}/{ACCOUNT_LEN}
                </span>
              </div>
              <FieldError msg={e.receiver_acct?.message} />
              {payeeBusy && <p className="text-xs text-muted-foreground">Checking account...</p>}
              {payee && payee.exists && payee.active && (
                <p className="flex items-center gap-1.5 text-sm text-approve" data-testid="payee-ok">
                  <BadgeCheck className="h-4 w-4" /> Account found - holder: <b>{payee.holder}</b>
                </p>
              )}
              {payee && payee.exists && !payee.active && (
                <Alert tone="error">This account cannot receive payments ({payee.status}).</Alert>
              )}
              {payee && !payee.exists && (
                <Alert tone="error" data-testid="payee-missing">
                  No account {payee.account_no} exists at the bank. Check the number with the receiver.
                </Alert>
              )}
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="location">
                Location <span className="text-muted-foreground">(optional)</span>
              </Label>
              <Input id="location" placeholder="City" {...f.register("location")} />
              <FieldError msg={e.location?.message} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="device_id">
                Device ID <span className="text-muted-foreground">(optional)</span>
              </Label>
              <Input id="device_id" {...f.register("device_id")} />
              <FieldError msg={e.device_id?.message} />
            </div>
            {err && (
              <Alert tone="error" className="sm:col-span-2">
                {err}
              </Alert>
            )}
            <Button
              size="lg"
              className="sm:col-span-2"
              disabled={f.formState.isSubmitting || !payeeOk}
              data-testid="submit"
            >
              <Send className="h-4 w-4" /> {f.formState.isSubmitting ? "Checking..." : "Submit"}
            </Button>
          </form>
        </CardContent>
      </Card>
      <Card className="h-fit">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-sm">
            <ShieldCheck className="h-4 w-4 text-primary" />
            How it is checked
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-2 text-sm text-muted-foreground">
          <p>1. Behaviour, device, location and velocity features.</p>
          <p>2. Four ML models + anomaly detector, hard rules.</p>
          <p>3. Risky payments: four AI agents (behaviour, context, policy evidence, mule-network).</p>
          <p>4. Decision in under a second: approve, OTP, or review. The explanation streams afterwards.</p>
          <p className="pt-2 text-xs">Never share your OTP or UPI PIN. Entering a PIN always sends money.</p>
        </CardContent>
      </Card>
    </div>
  );
}
