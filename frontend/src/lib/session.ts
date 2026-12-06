import { createContext, useContext } from "react";
import type { Session } from "./api";

export const AuthCtx = createContext<Session | null>(null);
export const useSession = () => useContext(AuthCtx);
