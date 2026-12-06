import { useState } from "react";
import { Link } from "react-router-dom";
import {
  ArrowLeft,
  ArrowRight,
  BadgeCheck,
  Bot,
  Building2,
  Fingerprint,
  KeyRound,
  Landmark,
  LogIn,
  Network,
  Send,
  ShieldCheck,
  Sparkles,
  UserPlus,
  UserRound,
  Zap,
} from "lucide-react";
import { Brand, ThemeToggle } from "@/components/Layout";
import { useSession } from "@/lib/session";
import { cn } from "@/lib/utils";

type Portal = null | "customer" | "staff";

function ChoiceCard({
  to,
  onClick,
  icon: Icon,
  title,
  desc,
  tone = "primary",
  testid,
}: {
  to?: string;
  onClick?: () => void;
  icon: typeof Send;
  title: string;
  desc: string;
  tone?: "primary" | "approve" | "stepup" | "review";
  testid: string;
}) {
  const ring = {
    primary: "hover:border-primary/60 hover:shadow-primary/10",
    approve: "hover:border-approve/60 hover:shadow-approve/10",
    stepup: "hover:border-stepup/60 hover:shadow-stepup/10",
    review: "hover:border-review/60 hover:shadow-review/10",
  }[tone];
  const iconBg = {
    primary: "bg-primary/10 text-primary",
    approve: "bg-approve/10 text-approve",
    stepup: "bg-stepup/10 text-stepup",
    review: "bg-review/10 text-review",
  }[tone];
  const body = (
    <div
      className={cn(
        "group flex h-full items-start gap-4 rounded-2xl border bg-card/80 p-6 text-left shadow-sm backdrop-blur transition-all hover:-translate-y-0.5 hover:shadow-xl",
        ring,
      )}
    >
      <span className={cn("rounded-xl p-3", iconBg)}>
        <Icon className="h-6 w-6" />
      </span>
      <span className="flex-1">
        <span className="flex items-center gap-2 text-lg font-semibold">
          {title}
          <ArrowRight className="h-4 w-4 opacity-0 transition-all group-hover:translate-x-1 group-hover:opacity-100" />
        </span>
        <span className="mt-1 block text-sm text-muted-foreground">{desc}</span>
      </span>
    </div>
  );
  return to ? (
    <Link to={to} data-testid={testid} className="block">
      {body}
    </Link>
  ) : (
    <button type="button" onClick={onClick} data-testid={testid} className="block w-full">
      {body}
    </button>
  );
}

const FEATURES = [
  {
    icon: Zap,
    title: "Decision in under a second",
    desc: "Every payment is scored by 4 ML models and an anomaly detector before it moves.",
  },
  {
    icon: Network,
    title: "Mule-ring detection",
    desc: "Graph analytics spot fan-in and pass-through accounts that launder stolen money.",
  },
  {
    icon: KeyRound,
    title: "OTP only to you",
    desc: "Medium-risk payments are confirmed with an OTP sent to your registered mobile or e-mail.",
  },
  {
    icon: ShieldCheck,
    title: "Human review for high risk",
    desc: "Suspicious payments are held for the bank's fraud team - no money leaves until they decide.",
  },
  {
    icon: Fingerprint,
    title: "KYC done right",
    desc: "PAN and Aadhaar are verified and never stored in full. Every account is approved by the bank.",
  },
  {
    icon: Bot,
    title: "Explained in plain language",
    desc: "AI agents and a private on-premise language model explain why a payment was stopped.",
  },
];

/** Public home: choose the customer or the bank-staff portal. */
export default function LandingPage() {
  const s = useSession();
  const [portal, setPortal] = useState<Portal>(null);
  const home = s ? (s.role === "customer" ? "/check" : "/dashboard") : null;

  return (
    <div className="relative min-h-screen overflow-hidden">
      {/* background */}
      <div className="pointer-events-none absolute inset-0 -z-10">
        <div className="absolute -top-40 left-1/2 h-[520px] w-[900px] -translate-x-1/2 rounded-full bg-primary/15 blur-3xl" />
        <div className="absolute right-[-10%] top-[30%] h-80 w-80 rounded-full bg-approve/10 blur-3xl" />
        <div className="absolute bottom-[-10%] left-[-5%] h-96 w-96 rounded-full bg-stepup/10 blur-3xl" />
        <div className="absolute inset-0 bg-[radial-gradient(hsl(var(--foreground)/0.06)_1px,transparent_1px)] [background-size:22px_22px]" />
      </div>

      <header className="container flex h-16 items-center justify-between">
        <Brand />
        <div className="flex items-center gap-2">
          {home && (
            <Link
              to={home}
              className="rounded-md px-3 py-1.5 text-sm font-medium text-primary hover:bg-accent"
            >
              Continue as {s?.full_name} →
            </Link>
          )}
          <ThemeToggle />
        </div>
      </header>

      <main className="container pb-16">
        {/* hero */}
        <section className="mx-auto max-w-3xl pt-10 text-center sm:pt-16">
          <span className="inline-flex items-center gap-1.5 rounded-full border bg-card/70 px-3 py-1 text-xs font-medium text-muted-foreground backdrop-blur">
            <Sparkles className="h-3.5 w-3.5 text-primary" /> AI fraud protection for UPI, IMPS, NEFT and RTGS
          </span>
          <h1 className="mt-5 text-4xl font-extrabold tracking-tight sm:text-6xl">
            Banking that{" "}
            <span className="bg-gradient-to-r from-primary via-sky-500 to-approve bg-clip-text text-transparent">
              stops fraud
            </span>{" "}
            before the money moves
          </h1>
          <p className="mx-auto mt-5 max-w-2xl text-base text-muted-foreground sm:text-lg">
            SentinelAI Bank checks every payment in milliseconds with machine learning, graph analytics and AI
            agents - and asks you or our fraud team only when it really matters.
          </p>
        </section>

        {/* portal chooser */}
        <section className="mx-auto mt-10 max-w-3xl" aria-live="polite">
          {portal === null && (
            <div className="grid gap-4 sm:grid-cols-2">
              <ChoiceCard
                onClick={() => setPortal("customer")}
                icon={UserRound}
                title="I'm a customer"
                desc="Open a new account or send money from your account."
                testid="portal-customer"
              />
              <ChoiceCard
                onClick={() => setPortal("staff")}
                icon={Building2}
                title="I'm bank staff"
                desc="Fraud analysts and administrators: monitoring, reviews, approvals."
                tone="review"
                testid="portal-staff"
              />
            </div>
          )}

          {portal === "customer" && (
            <div className="space-y-4">
              <button
                onClick={() => setPortal(null)}
                className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
              >
                <ArrowLeft className="h-4 w-4" /> Back
              </button>
              <div className="grid gap-4 sm:grid-cols-2">
                <ChoiceCard
                  to="/register"
                  icon={Landmark}
                  title="Open an account"
                  desc="Apply online with your PAN and Aadhaar in about 5 minutes. No login needed."
                  tone="approve"
                  testid="customer-open"
                />
                <ChoiceCard
                  to="/login?as=customer"
                  icon={Send}
                  title="Send money"
                  desc="Sign in with your mobile number or e-mail to make a payment."
                  testid="customer-send"
                />
              </div>
            </div>
          )}

          {portal === "staff" && (
            <div className="space-y-4">
              <button
                onClick={() => setPortal(null)}
                className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
              >
                <ArrowLeft className="h-4 w-4" /> Back
              </button>
              <div className="grid gap-4 sm:grid-cols-2">
                <ChoiceCard
                  to="/login?as=staff"
                  icon={LogIn}
                  title="Staff sign in"
                  desc="Analysts and administrators sign in to the fraud operations console."
                  tone="review"
                  testid="staff-signin"
                />
                <ChoiceCard
                  to="/staff/register"
                  icon={UserPlus}
                  title="Request staff access"
                  desc="New employee? Request an analyst or admin login - an existing administrator approves it."
                  tone="stepup"
                  testid="staff-request"
                />
              </div>
            </div>
          )}
        </section>

        {/* trust strip */}
        <section className="mx-auto mt-12 grid max-w-4xl grid-cols-2 gap-3 sm:grid-cols-4">
          {[
            ["< 1 s", "risk decision"],
            ["4 + 1", "ML models + anomaly"],
            ["4", "AI investigation agents"],
            ["100%", "high-risk payments human-reviewed"],
          ].map(([v, l]) => (
            <div key={l} className="rounded-xl border bg-card/70 p-4 text-center backdrop-blur">
              <p className="text-2xl font-bold text-primary">{v}</p>
              <p className="text-xs text-muted-foreground">{l}</p>
            </div>
          ))}
        </section>

        {/* features */}
        <section className="mx-auto mt-14 max-w-5xl">
          <h2 className="text-center text-2xl font-bold">How we protect every rupee</h2>
          <div className="mt-6 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {FEATURES.map(({ icon: Icon, title, desc }) => (
              <div key={title} className="rounded-2xl border bg-card/70 p-5 backdrop-blur">
                <Icon className="h-5 w-5 text-primary" />
                <p className="mt-3 font-semibold">{title}</p>
                <p className="mt-1 text-sm text-muted-foreground">{desc}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="mx-auto mt-12 max-w-3xl rounded-2xl border bg-primary/5 p-5 text-sm">
          <p className="flex items-center gap-2 font-semibold">
            <BadgeCheck className="h-4 w-4 text-approve" /> Stay safe
          </p>
          <p className="mt-1 text-muted-foreground">
            We will never call you for your OTP, UPI PIN or password. Entering your UPI PIN always{" "}
            <b>sends</b> money - you never need it to receive money.
          </p>
        </section>
      </main>

      <footer className="container border-t py-6 text-center text-xs text-muted-foreground">
        SentinelAI Bank - demonstration system on synthetic data. Not a real bank.
      </footer>
    </div>
  );
}
