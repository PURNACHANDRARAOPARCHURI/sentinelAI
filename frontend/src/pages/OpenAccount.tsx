import { useState } from "react";
import { useForm, type FieldPath } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { Link, useNavigate } from "react-router-dom";
import { Landmark, Lock } from "lucide-react";
import { ApiError, register as submitApplication, type Verification } from "@/lib/api";
import { INDIAN_STATES, personalSchema, registerSchema, type RegisterForm } from "@/lib/schemas";
import { api } from "@/lib/api";
import { Brand, ThemeToggle } from "@/components/Layout";
import { PhoneVerify, Shell } from "@/pages/Auth";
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
} from "@/components/ui";

type Opt = readonly (readonly [string, string])[];
const GENDER: Opt = [
  ["female", "Female"],
  ["male", "Male"],
  ["transgender", "Transgender"],
  ["prefer_not_to_say", "Prefer not to say"],
];
const MARITAL: Opt = [
  ["single", "Single"],
  ["married", "Married"],
  ["divorced", "Divorced"],
  ["widowed", "Widowed"],
];
const OCCUPATION: Opt = [
  ["salaried", "Salaried"],
  ["self_employed", "Self-employed professional"],
  ["business", "Business"],
  ["student", "Student"],
  ["homemaker", "Homemaker"],
  ["retired", "Retired"],
  ["other", "Other"],
];
const INCOME: Opt = [
  ["below_2.5L", "Below Rs.2.5 lakh"],
  ["2.5L-5L", "Rs.2.5 - 5 lakh"],
  ["5L-10L", "Rs.5 - 10 lakh"],
  ["10L-25L", "Rs.10 - 25 lakh"],
  ["above_25L", "Above Rs.25 lakh"],
];
const RELATION: Opt = [
  ["spouse", "Spouse"],
  ["father", "Father"],
  ["mother", "Mother"],
  ["son", "Son"],
  ["daughter", "Daughter"],
  ["brother", "Brother"],
  ["sister", "Sister"],
  ["other", "Other"],
];

function Section({ title, desc, children }: { title: string; desc?: string; children: React.ReactNode }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">{title}</CardTitle>
        {desc && <CardDescription>{desc}</CardDescription>}
      </CardHeader>
      <CardContent className="grid gap-4 sm:grid-cols-2">{children}</CardContent>
    </Card>
  );
}

/** Account-opening application (KYC). Submitted -> mobile OTP -> PENDING until a bank admin approves it. */
export default function OpenAccountPage({ mode = "public" }: { mode?: "public" | "personal" }) {
  const personal = mode === "personal";
  const nav = useNavigate();
  const [err, setErr] = useState<string | null>(null);
  const [challenge, setChallenge] = useState<Verification | null>(null);
  const [done, setDone] = useState(false);
  const f = useForm<RegisterForm>({
    // personal mode (signed-in staff): name, e-mail, mobile and password come from the existing login
    resolver: zodResolver(personal ? (personalSchema as unknown as typeof registerSchema) : registerSchema),
    defaultValues: { account_type: "savings", nominee_relation: "" },
  });
  const e = f.formState.errors;

  const field = (
    name: FieldPath<RegisterForm>,
    label: string,
    props: React.InputHTMLAttributes<HTMLInputElement> = {},
    hint?: string,
    wide = false,
  ) => (
    <div className={wide ? "space-y-1.5 sm:col-span-2" : "space-y-1.5"}>
      <Label htmlFor={name}>{label}</Label>
      <Input id={name} aria-invalid={!!e[name as keyof typeof e]} {...props} {...f.register(name)} />
      {hint && !e[name as keyof typeof e] && <p className="text-xs text-muted-foreground">{hint}</p>}
      <FieldError msg={e[name as keyof typeof e]?.message as string | undefined} />
    </div>
  );
  const select = (name: FieldPath<RegisterForm>, label: string, opts: Opt, placeholder = "Select") => (
    <div className="space-y-1.5">
      <Label htmlFor={name}>{label}</Label>
      <Select id={name} defaultValue="" aria-invalid={!!e[name as keyof typeof e]} {...f.register(name)}>
        <option value="" disabled={name !== "nominee_relation"}>
          {placeholder}
        </option>
        {opts.map(([v, l]) => (
          <option key={v} value={v}>
            {l}
          </option>
        ))}
      </Select>
      <FieldError msg={e[name as keyof typeof e]?.message as string | undefined} />
    </div>
  );

  const onSubmit = f.handleSubmit(async (v) => {
    setErr(null);
    const { confirm: _c, nominee_relation, nominee_name, address_line2, ...rest } = v;
    void _c;
    try {
      if (personal) {
        const {
          full_name: _n,
          email: _e,
          phone: _p,
          password: _pw,
          ...kyc
        } = rest as Record<string, unknown>;
        void _n;
        void _e;
        void _p;
        void _pw;
        await api("/auth/me/account-application", {
          method: "POST",
          json: {
            ...kyc,
            aadhaar: v.aadhaar.replace(/[\s-]/g, ""),
            address_line2: address_line2 || null,
            nominee_name: nominee_name || null,
            nominee_relation: nominee_relation || null,
          },
        });
        setDone(true);
        return;
      }
      setChallenge(
        await submitApplication({
          ...rest,
          aadhaar: v.aadhaar.replace(/[\s-]/g, ""),
          address_line2: address_line2 || null,
          nominee_name: nominee_name || null,
          nominee_relation: nominee_relation || null,
        }),
      );
      window.scrollTo({ top: 0 });
    } catch (x) {
      if (x instanceof ApiError && x.errors) {
        x.errors.forEach((er) =>
          f.setError(String(er.loc[er.loc.length - 1]) as FieldPath<RegisterForm>, { message: er.msg }),
        );
      }
      setErr(x instanceof ApiError ? (x.detail ?? x.title) : "Cannot reach the server");
    }
  });

  if (done)
    return (
      <Card className="mx-auto max-w-xl" data-testid="personal-submitted">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-xl">
            <Landmark className="h-5 w-5 text-primary" /> Application submitted
          </CardTitle>
          <CardDescription>
            Another administrator will review your personal account application - you cannot approve your own.
            You will get an SMS and e-mail with your account number once it is approved.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <Button onClick={() => nav("/check")}>Go to personal banking</Button>
        </CardContent>
      </Card>
    );
  if (challenge)
    return (
      <Shell
        title="Verify your mobile"
        desc="Verify your mobile number to submit the application to the bank for approval."
      >
        <PhoneVerify challenge={challenge} onDone={() => nav("/check", { replace: true })} />
      </Shell>
    );

  return (
    <div className={personal ? "" : "min-h-screen"}>
      {!personal && (
        <div className="container flex h-14 items-center justify-between">
          <Brand />
          <ThemeToggle />
        </div>
      )}
      <div className={personal ? "mx-auto max-w-3xl space-y-5" : "container max-w-3xl space-y-5 pb-12"}>
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-bold">
            <Landmark className="h-6 w-6 text-primary" />{" "}
            {personal ? "Open a personal account" : "Open a bank account"}
          </h1>
          <p className="text-sm text-muted-foreground">
            Fill in your details exactly as on your PAN and Aadhaar. Your application is reviewed by the bank;
            your account number is sent by SMS and e-mail once it is approved.
          </p>
        </div>
        <form onSubmit={onSubmit} className="space-y-5" noValidate>
          <Section title="1. Personal details">
            {!personal &&
              field("full_name", "Full name (as on PAN)", { autoComplete: "name" }, undefined, true)}
            {field("date_of_birth", "Date of birth", { type: "date" }, "You must be 18 or older")}
            {select("gender", "Gender", GENDER)}
            {field("father_name", "Father's name")}
            {select("marital_status", "Marital status", MARITAL)}
          </Section>

          {!personal && (
            <Section
              title="2. Contact"
              desc="Your mobile is verified by OTP and used to sign in and approve payments."
            >
              {field("email", "E-mail", { type: "email", autoComplete: "email" })}
              {field("phone", "Mobile number", {
                inputMode: "tel",
                placeholder: "98765 43210",
                autoComplete: "tel",
              })}
            </Section>
          )}

          <Section title="3. Address (as on Aadhaar)">
            {field(
              "address_line1",
              "House no. / building / street",
              { autoComplete: "address-line1" },
              undefined,
              true,
            )}
            {field(
              "address_line2",
              "Area / landmark (optional)",
              { autoComplete: "address-line2" },
              undefined,
              true,
            )}
            {field("city", "City / town", { autoComplete: "address-level2" })}
            <div className="space-y-1.5">
              <Label htmlFor="state">State / UT</Label>
              <Select id="state" defaultValue="" aria-invalid={!!e.state} {...f.register("state")}>
                <option value="" disabled>
                  Select
                </option>
                {INDIAN_STATES.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </Select>
              <FieldError msg={e.state?.message} />
            </div>
            {field("pincode", "PIN code", {
              inputMode: "numeric",
              maxLength: 6,
              autoComplete: "postal-code",
            })}
          </Section>

          <Section
            title="4. KYC documents"
            desc="Only the last 4 characters are stored and shown to bank staff; the full numbers are never stored."
          >
            {field(
              "pan",
              "PAN",
              {
                maxLength: 10,
                autoCapitalize: "characters",
                className: "font-mono uppercase",
                placeholder: "ABCPE1234F",
              },
              "10 characters: 5 letters, 4 digits, 1 letter",
            )}
            {field(
              "aadhaar",
              "Aadhaar number",
              { inputMode: "numeric", maxLength: 14, className: "font-mono", placeholder: "1234 5678 9012" },
              "12 digits",
            )}
          </Section>

          <Section title="5. Account & profile">
            <div className="space-y-1.5">
              <Label htmlFor="account_type">Account type</Label>
              <Select id="account_type" {...f.register("account_type")}>
                <option value="savings">Savings account</option>
                <option value="current">Current account</option>
              </Select>
            </div>
            {select("occupation", "Occupation", OCCUPATION)}
            {select("annual_income", "Annual income", INCOME)}
          </Section>

          <Section title="6. Nominee (recommended)">
            {field("nominee_name", "Nominee name (optional)")}
            {select("nominee_relation", "Relation to you", RELATION, "None")}
          </Section>

          {!personal && (
            <Section title="7. Set your login password">
              {field(
                "password",
                "Password",
                { type: "password", autoComplete: "new-password" },
                "10+ characters, an uppercase letter and a digit",
              )}
              {field("confirm", "Confirm password", { type: "password", autoComplete: "new-password" })}
            </Section>
          )}

          <Card>
            <CardContent className="space-y-3 pt-5 text-sm">
              <label className="flex items-start gap-2">
                <input type="checkbox" className="mt-1" {...f.register("consent_kyc")} />
                <span>
                  I confirm the details above are true and consent to the bank verifying my KYC (PAN /
                  Aadhaar).
                  <FieldError msg={e.consent_kyc?.message} />
                </span>
              </label>
              <label className="flex items-start gap-2">
                <input type="checkbox" className="mt-1" {...f.register("consent_terms")} />
                <span>
                  I accept the account terms and conditions and agree to receive OTPs and alerts by SMS and
                  e-mail.
                  <FieldError msg={e.consent_terms?.message} />
                </span>
              </label>
              <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
                <Lock className="h-3.5 w-3.5" /> Demo bank on synthetic data. Do not enter your real PAN or
                Aadhaar.
              </p>
            </CardContent>
          </Card>

          {err && <Alert tone="error">{err}</Alert>}
          {Object.keys(e).length > 0 && <Alert tone="warn">Please correct the highlighted fields.</Alert>}
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center">
            <Button size="lg" disabled={f.formState.isSubmitting} data-testid="submit-application">
              {f.formState.isSubmitting ? "Submitting..." : "Submit application"}
            </Button>
            {!personal && (
              <p className="text-sm text-muted-foreground">
                Already a customer?{" "}
                <Link className="text-primary hover:underline" to="/login">
                  Sign in
                </Link>
              </p>
            )}
          </div>
        </form>
      </div>
    </div>
  );
}
