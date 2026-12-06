import { useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { Link } from "react-router-dom";
import { Clock, ShieldAlert } from "lucide-react";
import { z } from "zod";
import { api, ApiError, type Verification } from "@/lib/api";
import { isIndianMobile } from "@/lib/schemas";
import { PhoneVerify, Shell } from "@/pages/Auth";
import { Alert, Button, FieldError, Input, Label, Select, Textarea } from "@/components/ui";

const schema = z
  .object({
    full_name: z.string().trim().min(2, "Enter your full name").max(120),
    employee_id: z
      .string()
      .trim()
      .toUpperCase()
      .regex(/^[A-Z0-9-]{4,20}$/, "4-20 letters, digits or '-', e.g. EMP-10234"),
    email: z.string().email("Enter your work e-mail"),
    phone: z.string().trim().refine(isIndianMobile, "10-digit Indian mobile number"),
    requested_role: z.enum(["analyst", "admin"], { message: "Choose a role" }),
    justification: z.string().trim().min(10, "Tell the approver why you need this access").max(300),
    password: z
      .string()
      .min(12, "At least 12 characters for staff accounts")
      .regex(/[A-Z]/, "Add an uppercase letter")
      .regex(/[0-9]/, "Add a digit")
      .regex(/[^A-Za-z0-9]/, "Add a symbol"),
    confirm: z.string(),
  })
  .refine((v) => v.password === v.confirm, { path: ["confirm"], message: "Passwords do not match" });
type Form = z.infer<typeof schema>;

/** Request bank-staff access. The login stays pending until an EXISTING administrator approves it. */
export default function StaffRegisterPage() {
  const [err, setErr] = useState<string | null>(null);
  const [challenge, setChallenge] = useState<Verification | null>(null);
  const [submitted, setSubmitted] = useState(false);
  const f = useForm<Form>({ resolver: zodResolver(schema), defaultValues: { requested_role: "analyst" } });
  const e = f.formState.errors;
  const onSubmit = f.handleSubmit(async (v) => {
    setErr(null);
    const { confirm: _c, ...body } = v;
    void _c;
    try {
      setChallenge(await api<Verification>("/auth/staff/register", { method: "POST", json: body }));
    } catch (x) {
      setErr(x instanceof ApiError ? (x.detail ?? x.title) : "Cannot reach the server");
    }
  });

  if (submitted)
    return (
      <Shell title="Request submitted" desc="Your mobile number is verified.">
        <div className="space-y-4 text-sm">
          <Alert tone="info">
            <span className="flex items-start gap-2">
              <Clock className="mt-0.5 h-4 w-4 shrink-0" />
              An existing administrator must approve your staff access. You will get an SMS and e-mail with
              the decision, then you can sign in with your work e-mail or mobile.
            </span>
          </Alert>
          <Link to="/" className="text-primary hover:underline">
            Back to home
          </Link>
        </div>
      </Shell>
    );
  if (challenge)
    return (
      <Shell title="Verify your mobile" desc="Then your request goes to an administrator for approval.">
        <PhoneVerify
          challenge={challenge}
          onDone={() => setSubmitted(true)}
          onPending={() => setSubmitted(true)}
        />
      </Shell>
    );

  const input = (
    name: keyof Form,
    label: string,
    props: React.InputHTMLAttributes<HTMLInputElement> = {},
  ) => (
    <div className="space-y-1.5">
      <Label htmlFor={name}>{label}</Label>
      <Input id={name} aria-invalid={!!e[name]} {...props} {...f.register(name)} />
      <FieldError msg={e[name]?.message} />
    </div>
  );
  return (
    <Shell
      title="Request staff access"
      desc="For bank employees only. Every request is reviewed and audited."
    >
      <form onSubmit={onSubmit} className="space-y-4" noValidate>
        <Alert tone="warn">
          <span className="flex items-start gap-2">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
            Staff and admin rights are never granted automatically - an existing administrator approves each
            request.
          </span>
        </Alert>
        {input("full_name", "Full name", { autoComplete: "name" })}
        {input("employee_id", "Employee ID", { placeholder: "EMP-10234", className: "uppercase" })}
        {input("email", "Work e-mail", { type: "email", autoComplete: "email" })}
        {input("phone", "Mobile number", { inputMode: "tel", placeholder: "98765 43210" })}
        <div className="space-y-1.5">
          <Label htmlFor="requested_role">Role needed</Label>
          <Select id="requested_role" {...f.register("requested_role")}>
            <option value="analyst">Fraud analyst - review queue, monitoring, assistant</option>
            <option value="admin">Administrator - also approvals, rules, audit</option>
          </Select>
          <FieldError msg={e.requested_role?.message} />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="justification">Why do you need this access?</Label>
          <Textarea id="justification" maxLength={300} {...f.register("justification")} />
          <FieldError msg={e.justification?.message} />
        </div>
        {input("password", "Password", { type: "password", autoComplete: "new-password" })}
        {input("confirm", "Confirm password", { type: "password", autoComplete: "new-password" })}
        {err && <Alert tone="error">{err}</Alert>}
        <Button className="w-full" disabled={f.formState.isSubmitting} data-testid="submit-staff-request">
          {f.formState.isSubmitting ? "Submitting..." : "Submit request"}
        </Button>
        <p className="text-center text-sm text-muted-foreground">
          Already approved?{" "}
          <Link className="text-primary hover:underline" to="/login?as=staff">
            Staff sign in
          </Link>
        </p>
      </form>
    </Shell>
  );
}
