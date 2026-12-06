import { z } from "zod";

/** Mirrors backend/app/api/schemas.py so the form rejects what the API would reject. */
export const TXN_TYPES = ["UPI", "NEFT", "IMPS", "RTGS", "CASH_OUT", "TRANSFER", "PAYMENT"] as const;
/** Account number: 2 letters + 10 digits = 12 characters (backend app.core.contacts.ACCOUNT_RE). */
export const ACCOUNT_LEN = 12;
export const ACCOUNT_HELP = "12 characters: 2 letters + 10 digits, e.g. MR0000000001";
const acct = z
  .string()
  .trim()
  .toUpperCase()
  .regex(/^[A-Z]{2}\d{10}$/, ACCOUNT_HELP);

/** Indian mobile: 10 digits starting 6-9, optional +91 / 0 prefix, spaces or dashes allowed. */
export const isIndianMobile = (v: string) => /^(?:\+?91|0)?[6-9]\d{9}$/.test(v.replace(/[\s-]/g, ""));

export const checkSchema = z
  .object({
    amount: z.coerce
      .number({ invalid_type_error: "Enter an amount" })
      .positive("Amount must be greater than 0")
      .max(10_00_00_000, "Maximum Rs.10,00,00,000")
      .refine((v) => Math.abs(v * 100 - Math.round(v * 100)) < 1e-6, "At most 2 decimal places (paise)"),
    type: z.enum(TXN_TYPES),
    sender_acct: acct,
    receiver_acct: acct,
    location: z.string().trim().max(80).optional().or(z.literal("")),
    device_id: z
      .string()
      .trim()
      .max(80)
      .regex(/^[\w.:-]*$/, "Letters, digits, . : - _ only")
      .optional()
      .or(z.literal("")),
  })
  .refine((v) => v.sender_acct !== v.receiver_acct, {
    path: ["receiver_acct"],
    message: "Receiver must differ from sender",
  })
  .refine((v) => v.type !== "RTGS" || v.amount >= 2_00_000, {
    path: ["amount"],
    message: "RTGS minimum is Rs.2,00,000",
  });

export type CheckForm = z.infer<typeof checkSchema>;

export const loginSchema = z.object({
  identifier: z
    .string()
    .trim()
    .refine(
      (v) => z.string().email().safeParse(v).success || isIndianMobile(v),
      "Enter your e-mail or 10-digit mobile number",
    ),
  password: z.string().min(1, "Enter your password"),
});

export const INDIAN_STATES = [
  "Andhra Pradesh",
  "Arunachal Pradesh",
  "Assam",
  "Bihar",
  "Chhattisgarh",
  "Goa",
  "Gujarat",
  "Haryana",
  "Himachal Pradesh",
  "Jharkhand",
  "Karnataka",
  "Kerala",
  "Madhya Pradesh",
  "Maharashtra",
  "Manipur",
  "Meghalaya",
  "Mizoram",
  "Nagaland",
  "Odisha",
  "Punjab",
  "Rajasthan",
  "Sikkim",
  "Tamil Nadu",
  "Telangana",
  "Tripura",
  "Uttar Pradesh",
  "Uttarakhand",
  "West Bengal",
  "Andaman and Nicobar Islands",
  "Chandigarh",
  "Dadra and Nagar Haveli and Daman and Diu",
  "Delhi",
  "Jammu and Kashmir",
  "Ladakh",
  "Lakshadweep",
  "Puducherry",
] as const;

// Verhoeff check (UIDAI Aadhaar check digit) - same rule as backend app/core/kyc.py
const VD = [
  [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
  [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
  [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
  [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
  [4, 0, 1, 2, 3, 9, 5, 6, 7, 8],
  [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
  [6, 5, 9, 8, 7, 1, 0, 4, 3, 2],
  [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
  [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
  [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
];
const VP = [
  [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
  [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
  [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
  [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
  [9, 4, 5, 3, 1, 2, 6, 8, 7, 0],
  [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
  [2, 7, 9, 3, 8, 0, 6, 4, 1, 5],
  [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
];
export function aadhaarValid(raw: string) {
  const d = raw.replace(/[\s-]/g, "");
  if (!/^[2-9]\d{11}$/.test(d)) return false;
  let c = 0;
  d.split("")
    .reverse()
    .forEach((ch, i) => (c = VD[c][VP[i % 8][Number(ch)]]));
  return c === 0;
}
const ageOn = (dob: string) => {
  const b = new Date(dob);
  const t = new Date();
  return (
    t.getFullYear() - b.getFullYear() - (t < new Date(t.getFullYear(), b.getMonth(), b.getDate()) ? 1 : 0)
  );
};

/** Account-opening application (KYC) - mirrors backend RegisterIn. */
/** KYC fields shared by public account opening and a signed-in user's personal application. */
const kycFields = {
  date_of_birth: z
    .string()
    .min(1, "Enter your date of birth")
    .refine((v) => ageOn(v) >= 18, "You must be 18 or older")
    .refine((v) => ageOn(v) <= 110, "Check the date of birth"),
  gender: z.enum(["female", "male", "transgender", "prefer_not_to_say"], { message: "Select" }),
  father_name: z.string().trim().min(2, "Enter father's name").max(120),
  marital_status: z.enum(["single", "married", "divorced", "widowed"], { message: "Select" }),
  address_line1: z.string().trim().min(3, "Enter house / street").max(200),
  address_line2: z.string().trim().max(200).optional(),
  city: z.string().trim().min(2, "Enter city").max(80),
  state: z.enum(INDIAN_STATES, { message: "Select a state" }),
  pincode: z.string().regex(/^[1-9]\d{5}$/, "6-digit PIN code"),
  pan: z
    .string()
    .trim()
    .toUpperCase()
    .regex(/^[A-Z]{3}P[A-Z]\d{4}[A-Z]$/, "Individual PAN, e.g. ABCPE1234F"),
  aadhaar: z.string().trim().refine(aadhaarValid, "Enter a valid 12-digit Aadhaar number"),
  occupation: z.enum(["salaried", "self_employed", "business", "student", "homemaker", "retired", "other"], {
    message: "Select",
  }),
  annual_income: z.enum(["below_2.5L", "2.5L-5L", "5L-10L", "10L-25L", "above_25L"], { message: "Select" }),
  account_type: z.enum(["savings", "current"]),
  nominee_name: z.string().trim().max(120).optional(),
  nominee_relation: z
    .enum(["spouse", "father", "mother", "son", "daughter", "brother", "sister", "other"])
    .optional()
    .or(z.literal("")),
  consent_kyc: z.literal(true, { errorMap: () => ({ message: "Required" }) }),
  consent_terms: z.literal(true, { errorMap: () => ({ message: "Required" }) }),
};
const nomineeRule = (v: { nominee_name?: string; nominee_relation?: string }) =>
  !v.nominee_name || !!v.nominee_relation;

/** Account-opening application (KYC + login details) - mirrors backend RegisterIn. */
export const registerSchema = z
  .object({
    full_name: z.string().trim().min(2, "Enter your full name as on PAN").max(120),
    email: z.string().email("Enter a valid email"),
    phone: z.string().trim().refine(isIndianMobile, "10-digit Indian mobile number (starts with 6-9)"),
    password: z
      .string()
      .min(10, "At least 10 characters")
      .regex(/[A-Z]/, "Add an uppercase letter")
      .regex(/[0-9]/, "Add a digit"),
    confirm: z.string(),
    ...kycFields,
  })
  .refine((v) => v.password === v.confirm, { path: ["confirm"], message: "Passwords do not match" })
  .refine(nomineeRule, { path: ["nominee_relation"], message: "Select the nominee's relation" });

export type RegisterForm = z.infer<typeof registerSchema>;

/** Personal account application by a signed-in user (e.g. bank staff) - mirrors PersonalApplicationIn. */
export const personalSchema = z
  .object(kycFields)
  .refine(nomineeRule, { path: ["nominee_relation"], message: "Select the nominee's relation" });

export type PersonalForm = z.infer<typeof personalSchema>;
