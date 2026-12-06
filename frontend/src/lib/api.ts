/** Typed fetch client: JWT access token + single-flight refresh, RFC 7807 problem errors. */
export const API_BASE = (import.meta.env.VITE_API_BASE as string | undefined) ?? "/api";

export interface Session {
  access_token: string;
  refresh_token: string;
  role: "customer" | "analyst" | "admin";
  accounts: string[];
  full_name: string;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public title: string,
    public detail?: string,
    public errors?: { loc: (string | number)[]; msg: string }[],
    public body?: Record<string, unknown>,
  ) {
    super(detail ? `${title}: ${detail}` : title);
  }
}

const KEY = "sentinel.session";
let session: Session | null = null;
try {
  session = JSON.parse(sessionStorage.getItem(KEY) ?? "null");
} catch {
  session = null;
}
const listeners = new Set<(s: Session | null) => void>();

export const getSession = () => session;
export function setSession(s: Session | null) {
  session = s;
  try {
    if (s) sessionStorage.setItem(KEY, JSON.stringify(s));
    else sessionStorage.removeItem(KEY);
  } catch {
    /* private mode */
  }
  listeners.forEach((l) => l(s));
}
export const onSession = (l: (s: Session | null) => void) => {
  listeners.add(l);
  return () => listeners.delete(l);
};

let refreshing: Promise<boolean> | null = null;
async function refresh(): Promise<boolean> {
  if (!session) return false;
  refreshing ??= fetch(`${API_BASE}/auth/refresh`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ refresh_token: session.refresh_token }),
  })
    .then(async (r) => {
      if (!r.ok) {
        setSession(null);
        return false;
      }
      setSession(await r.json());
      return true;
    })
    .catch(() => false)
    .finally(() => {
      refreshing = null;
    });
  return refreshing;
}

async function toError(r: Response): Promise<ApiError> {
  try {
    const p = await r.json();
    return new ApiError(
      r.status,
      p.title ?? r.statusText,
      typeof p.detail === "string" ? p.detail : undefined,
      p.errors,
      p,
    );
  } catch {
    return new ApiError(r.status, r.statusText || "Request failed");
  }
}

export async function api<T>(
  path: string,
  init: RequestInit & { json?: unknown } = {},
  retry = true,
): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.json !== undefined) headers.set("Content-Type", "application/json");
  if (session) headers.set("Authorization", `Bearer ${session.access_token}`);
  const r = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers,
    body: init.json !== undefined ? JSON.stringify(init.json) : init.body,
  });
  if (r.status === 401 && retry && session && (await refresh())) return api<T>(path, init, false);
  if (!r.ok) throw await toError(r);
  if (r.status === 204) return undefined as T;
  return r.json() as Promise<T>;
}

/** EventSource cannot send headers: the API accepts ?access_token= on SSE routes only. */
export function sseUrl(path: string) {
  const u = new URL(`${API_BASE}${path}`, window.location.origin);
  if (session) u.searchParams.set("access_token", session.access_token);
  return u.toString();
}

/** Phone verification challenge returned by /auth/register (and by /auth/login for unverified mobiles). */
export interface Verification {
  verification_required: boolean;
  challenge_id: string;
  sent_to: string;
  retry_after_s: number;
  message?: string;
}

/** identifier = e-mail OR mobile number (any common Indian format). */
export const login = (identifier: string, password: string) =>
  api<Session>("/auth/login", { method: "POST", json: { identifier, password } }).then(
    (s) => (setSession(s), s),
  );
/** Account-opening application: login + PENDING KYC application (the bank account is opened on approval). */
export const register = (application: Record<string, unknown>) =>
  api<Verification>("/auth/register", { method: "POST", json: application });
/** Re-issue tokens (e.g. after an application is approved, so the new account is in the session). */
export const refreshSession = () => refresh();
export const verifyPhone = (challenge_id: string, otp: string) =>
  api<Session>("/auth/register/verify", { method: "POST", json: { challenge_id, otp } }).then(
    (s) => (setSession(s), s),
  );
export const resendPhoneOtp = (challenge_id: string) =>
  api<Verification>("/auth/register/resend", { method: "POST", json: { challenge_id } });
export const logout = () => setSession(null);
