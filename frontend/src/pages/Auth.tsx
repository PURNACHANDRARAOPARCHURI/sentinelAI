import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { Smartphone } from "lucide-react";
import type { z } from "zod";
import { ApiError, login, logout, resendPhoneOtp, verifyPhone, type Verification } from "@/lib/api";
import { loginSchema } from "@/lib/schemas";
import { Brand, ThemeToggle } from "@/components/Layout";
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
} from "@/components/ui";

const landing = (role: string) => (role === "customer" ? "/check" : "/dashboard");

export function Shell({ title, desc, children }: { title: string; desc: string; children: React.ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col">
      <div className="container flex h-14 items-center justify-between">
        <Brand />
        <ThemeToggle />
      </div>
      <div className="flex flex-1 items-start justify-center px-4 pt-8 sm:items-center sm:pt-0">
        <Card className="w-full max-w-sm">
          <CardHeader>
            <CardTitle className="text-xl">{title}</CardTitle>
            <CardDescription>{desc}</CardDescription>
          </CardHeader>
          <CardContent>{children}</CardContent>
        </Card>
      </div>
    </div>
  );
}

/** Seconds left until a resend is allowed. */
function useCountdown(initial: number) {
  const [left, setLeft] = useState(initial);
  useEffect(() => {
    if (left <= 0) return;
    const t = setTimeout(() => setLeft((v) => v - 1), 1000);
    return () => clearTimeout(t);
  }, [left]);
  return [left, setLeft] as const;
}

/** Step 2 of signup (and of login for an unverified mobile): enter the SMS code. */
export function PhoneVerify({
  challenge,
  onDone,
  onPending,
}: {
  challenge: Verification;
  onDone: (role: string) => void;
  onPending?: () => void;
}) {
  const [otp, setOtp] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [info, setInfo] = useState(challenge.message ?? null);
  const [busy, setBusy] = useState(false);
  const [left, setLeft] = useCountdown(challenge.retry_after_s || 30);
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr(null);
    setBusy(true);
    try {
      const s = await verifyPhone(challenge.challenge_id, otp);
      onDone(s.role);
    } catch (x) {
      if (x instanceof ApiError && x.body?.type === "/problems/pending-approval" && onPending) {
        onPending();
        return;
      }
      setErr(x instanceof ApiError ? (x.detail ?? x.title) : "Verification failed");
    } finally {
      setBusy(false);
    }
  };
  const resend = async () => {
    setErr(null);
    try {
      const r = await resendPhoneOtp(challenge.challenge_id);
      setInfo(r.message ?? "A new code was sent");
      setLeft(r.retry_after_s || 30);
    } catch (x) {
      setErr(x instanceof ApiError ? (x.detail ?? x.title) : "Could not resend");
    }
  };
  return (
    <form onSubmit={submit} className="space-y-4" noValidate>
      <Alert tone="info">
        <span className="inline-flex items-center gap-1.5">
          <Smartphone className="h-4 w-4" /> Code sent by SMS to <b>{challenge.sent_to}</b>
        </span>
      </Alert>
      {info && <p className="text-xs text-muted-foreground">{info}</p>}
      <div className="space-y-1.5">
        <Label htmlFor="otp">6-digit code</Label>
        <Input
          id="otp"
          inputMode="numeric"
          autoComplete="one-time-code"
          maxLength={6}
          value={otp}
          onChange={(e) => setOtp(e.target.value.replace(/\D/g, ""))}
          data-testid="phone-otp"
        />
      </div>
      {err && <Alert tone="error">{err}</Alert>}
      <Button className="w-full" disabled={busy || otp.length !== 6}>
        {busy ? "Verifying..." : "Verify mobile number"}
      </Button>
      <Button type="button" variant="ghost" className="w-full" disabled={left > 0} onClick={resend}>
        {left > 0 ? `Resend code in ${left}s` : "Resend code"}
      </Button>
      <p className="rounded-md bg-muted p-2 text-xs text-muted-foreground">
        Local demo: SMS messages are delivered to the MailHog inbox at <code>http://localhost:8025</code>.
        Never share an OTP - bank staff will never ask for it.
      </p>
    </form>
  );
}

export function LoginPage() {
  const nav = useNavigate();
  const [sp] = useSearchParams();
  const portal = sp.get("as") === "staff" ? "staff" : sp.get("as") === "customer" ? "customer" : null;
  const loc = useLocation() as { state?: { from?: string } };
  const [err, setErr] = useState<string | null>(null);
  const [challenge, setChallenge] = useState<Verification | null>(null);
  const f = useForm<z.infer<typeof loginSchema>>({ resolver: zodResolver(loginSchema) });
  const go = (role: string) => nav(loc.state?.from ?? landing(role), { replace: true });
  const onSubmit = f.handleSubmit(async (v) => {
    setErr(null);
    try {
      const s = await login(v.identifier, v.password);
      // each portal is for its own users: a customer cannot enter the staff console and vice versa
      if (portal === "staff" && s.role === "customer") {
        logout();
        setErr("This is the bank-staff portal. Customers please use 'Send money' on the home page.");
        return;
      }
      if (portal === "customer" && s.role !== "customer") {
        // employees can bank with us too - but only on their OWN personal account
        if (s.accounts.length > 0) {
          nav("/check", { replace: true });
          return;
        }
        nav("/me/open-account", { replace: true });
        return;
      }
      go(s.role);
    } catch (e) {
      if (e instanceof ApiError && e.status === 403 && e.body?.challenge_id) {
        setChallenge({
          verification_required: true,
          challenge_id: String(e.body.challenge_id),
          sent_to: String(e.body.sent_to ?? "your mobile"),
          retry_after_s: Number(e.body.retry_after_s ?? 30),
          message: "Your mobile number is not verified yet.",
        });
        return;
      }
      setErr(
        e instanceof ApiError ? (e.detail ? `${e.title}: ${e.detail}` : e.title) : "Cannot reach the server",
      );
    }
  });
  if (challenge)
    return (
      <Shell title="Verify your mobile" desc="One more step before you can sign in.">
        <PhoneVerify challenge={challenge} onDone={go} />
      </Shell>
    );
  return (
    <Shell
      title={
        portal === "staff"
          ? "Bank staff sign in"
          : portal === "customer"
            ? "Sign in to send money"
            : "Sign in"
      }
      desc={
        portal === "staff"
          ? "Fraud operations console for analysts and administrators."
          : "Multi-layer AI fraud protection for your payments."
      }
    >
      <form onSubmit={onSubmit} className="space-y-4" noValidate>
        <div className="space-y-1.5">
          <Label htmlFor="identifier">Email or mobile number</Label>
          <Input
            id="identifier"
            autoComplete="username"
            placeholder="you@gmail.com or 98765 43210"
            aria-invalid={!!f.formState.errors.identifier}
            {...f.register("identifier")}
          />
          <FieldError msg={f.formState.errors.identifier?.message} />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="password">Password</Label>
          <Input id="password" type="password" autoComplete="current-password" {...f.register("password")} />
          <FieldError msg={f.formState.errors.password?.message} />
        </div>
        {err && <Alert tone="error">{err}</Alert>}
        <Button className="w-full" disabled={f.formState.isSubmitting}>
          {f.formState.isSubmitting ? "Signing in..." : "Sign in"}
        </Button>
        <p className="text-center text-sm text-muted-foreground">
          {portal === "staff" ? (
            <>
              New employee?{" "}
              <Link className="text-primary underline-offset-4 hover:underline" to="/staff/register">
                Request staff access
              </Link>
            </>
          ) : (
            <>
              New customer?{" "}
              <Link className="text-primary underline-offset-4 hover:underline" to="/register">
                Open an account
              </Link>
            </>
          )}
          {" · "}
          <Link className="text-muted-foreground hover:underline" to="/">
            Home
          </Link>
        </p>
        <div className="rounded-md bg-muted p-2 text-xs text-muted-foreground">
          <p>
            Demo customer: <code>customer@sentinel.demo</code> or mobile <code>9876500001</code>
          </p>
          <p>
            Bank staff: <code>analyst@sentinel.demo</code> / <code>admin@sentinel.demo</code> - password{" "}
            <code>Sentinel@123</code>
          </p>
        </div>
      </form>
    </Shell>
  );
}
