import { useEffect, useState, type ReactNode } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { getSession, onSession, type Session } from "./api";
import { AuthCtx, useSession } from "./session";

export function AuthProvider({ children }: { children: ReactNode }) {
  const [s, setS] = useState<Session | null>(getSession());
  useEffect(() => {
    const off = onSession(setS);
    return () => {
      off();
    };
  }, []);
  return <AuthCtx.Provider value={s}>{children}</AuthCtx.Provider>;
}

export function RequireRole({ roles, children }: { roles?: Session["role"][]; children: ReactNode }) {
  const s = useSession();
  const loc = useLocation();
  if (!s) return <Navigate to="/login" replace state={{ from: loc.pathname }} />;
  if (roles && !roles.includes(s.role))
    return (
      <div className="mx-auto max-w-md py-20 text-center">
        <h1 className="text-xl font-semibold">Not allowed</h1>
        <p className="mt-2 text-muted-foreground">This page requires the {roles.join(" / ")} role.</p>
      </div>
    );
  return <>{children}</>;
}
