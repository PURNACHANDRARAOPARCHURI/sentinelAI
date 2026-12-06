import { useEffect, useState } from "react";
import { Link, NavLink, Outlet, useNavigate } from "react-router-dom";
import {
  Activity,
  BookOpen,
  Bot,
  Radio,
  UserPlus,
  Wallet,
  Gauge,
  LayoutDashboard,
  ListChecks,
  LogOut,
  Menu,
  Moon,
  ScrollText,
  Send,
  ShieldCheck,
  Sun,
  Workflow,
  X,
} from "lucide-react";
import { logout } from "@/lib/api";
import { useSession } from "@/lib/session";
import { cn } from "@/lib/utils";
import AssistantDock from "./AssistantDock";
import StaffAlerts, { ApplicationAlerts } from "./StaffAlerts";
import { Button } from "./ui";

// customers: banking only. Bank staff: monitoring / review console - staff never initiate payments.
const NAV = [
  { to: "/check", label: "Send money", icon: Send, roles: ["customer"] },
  { to: "/check", label: "Personal banking", icon: Wallet, roles: ["analyst", "admin"] },
  { to: "/dashboard", label: "Dashboard", icon: LayoutDashboard, roles: ["analyst", "admin"] },
  { to: "/live", label: "Live transactions", icon: Radio, roles: ["analyst", "admin"] },
  { to: "/queue", label: "Review Queue", icon: ListChecks, roles: ["analyst", "admin"] },
  { to: "/assistant", label: "Assistant", icon: Bot, roles: ["analyst", "admin"] },
  { to: "/applications", label: "Applications", icon: UserPlus, roles: ["admin"] },
  { to: "/monitoring", label: "Monitoring", icon: Gauge, roles: ["admin"] },
  { to: "/rules", label: "Rules", icon: BookOpen, roles: ["admin"] },
  { to: "/audit", label: "Audit Log", icon: ScrollText, roles: ["admin"] },
  { to: "/architecture", label: "Architecture", icon: Workflow, roles: ["customer", "analyst", "admin"] },
] as const;

function useTheme() {
  const [dark, setDark] = useState(() => document.documentElement.classList.contains("dark"));
  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
    try {
      localStorage.setItem("theme", dark ? "dark" : "light");
    } catch {
      /* ignore */
    }
  }, [dark]);
  return [dark, setDark] as const;
}

export function ThemeToggle() {
  const [dark, setDark] = useTheme();
  return (
    <Button variant="ghost" size="icon" aria-label="Toggle dark mode" onClick={() => setDark(!dark)}>
      {dark ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
    </Button>
  );
}

export function Brand() {
  return (
    <Link to="/" className="flex items-center gap-2 font-semibold">
      <ShieldCheck className="h-6 w-6 text-primary" />
      <span>
        Sentinel<span className="text-primary">AI</span>
      </span>
    </Link>
  );
}

export default function Layout() {
  const s = useSession();
  const nav = useNavigate();
  const [open, setOpen] = useState(false);
  const items = NAV.filter((n) => s && (n.roles as readonly string[]).includes(s.role));
  const links = (
    <nav className="flex flex-col gap-1 lg:flex-row lg:items-center">
      {items.map(({ to, label, icon: Icon }) => (
        <NavLink
          key={to + label}
          to={to}
          onClick={() => setOpen(false)}
          className={({ isActive }) =>
            cn(
              "flex items-center gap-2 rounded-md px-3 py-2 text-sm font-medium text-muted-foreground hover:bg-accent hover:text-accent-foreground",
              isActive && "bg-accent text-accent-foreground",
            )
          }
        >
          <Icon className="h-4 w-4" /> {label}
        </NavLink>
      ))}
    </nav>
  );
  return (
    <div className="min-h-screen">
      <header className="sticky top-0 z-30 border-b bg-background/90 backdrop-blur">
        <div className="container flex h-14 items-center gap-4">
          <Button
            variant="ghost"
            size="icon"
            className="lg:hidden"
            aria-label="Menu"
            onClick={() => setOpen(!open)}
          >
            {open ? <X className="h-5 w-5" /> : <Menu className="h-5 w-5" />}
          </Button>
          <Brand />
          <div className="hidden flex-1 lg:block">{links}</div>
          <div className="ml-auto flex items-center gap-1">
            {s && s.role === "admin" && <ApplicationAlerts />}
            {s && s.role !== "customer" && <StaffAlerts />}
            <span className="hidden text-sm text-muted-foreground sm:inline">
              {s?.full_name}{" "}
              <span
                className={cn(
                  "rounded px-1.5 py-0.5 text-xs",
                  s?.role === "customer" ? "bg-secondary" : "bg-primary text-primary-foreground",
                )}
              >
                {s?.role === "customer" ? "customer" : `bank staff · ${s?.role}`}
              </span>
            </span>
            <ThemeToggle />
            <Button variant="ghost" size="icon" aria-label="Sign out" onClick={() => (logout(), nav("/"))}>
              <LogOut className="h-4 w-4" />
            </Button>
          </div>
        </div>
        {open && <div className="container border-t py-2 lg:hidden">{links}</div>}
      </header>
      <main className="container py-5 sm:py-8">
        <Outlet />
      </main>
      {s && s.role !== "customer" && <AssistantDock />}
      <footer className="container flex items-center gap-2 pb-6 text-xs text-muted-foreground">
        <Activity className="h-3 w-3" /> Demo system on synthetic data - not a real bank. Amounts in INR
        (Rs.).
      </footer>
    </div>
  );
}
