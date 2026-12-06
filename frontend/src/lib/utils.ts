import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

const inr = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 2 });
const inrCompact = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  notation: "compact",
});

/** Rs. formatting with Indian digit grouping (1,00,000). */
export const formatINR = (v: number | null | undefined, compact = false) =>
  v == null || Number.isNaN(v) ? "-" : (compact ? inrCompact : inr).format(v);

export const pct = (v: number | null | undefined, digits = 1) =>
  v == null ? "-" : `${(v * 100).toFixed(digits)}%`;

export const ms = (v: number | null | undefined) =>
  v == null ? "-" : v < 10 ? `${v.toFixed(1)} ms` : `${Math.round(v)} ms`;

export const timeAgo = (iso: string) => {
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return `${Math.round(s)}s ago`;
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return new Date(iso).toLocaleDateString("en-IN");
};

export type Decision = "APPROVE" | "STEP_UP" | "REVIEW";

export const DECISION_META: Record<Decision, { label: string; color: string; bg: string }> = {
  APPROVE: { label: "Approved", color: "text-approve", bg: "bg-approve" },
  STEP_UP: { label: "Step-up OTP", color: "text-stepup", bg: "bg-stepup" },
  REVIEW: { label: "Flagged for Review", color: "text-review", bg: "bg-review" },
};

export const scoreColor = (s: number) =>
  s < 0.3 ? "hsl(var(--approve))" : s < 0.7 ? "hsl(var(--stepup))" : "hsl(var(--review))";
