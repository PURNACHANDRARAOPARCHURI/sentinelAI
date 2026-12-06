import { lazy, Suspense, useState } from "react";
import { useLocation } from "react-router-dom";
import { Bot, X } from "lucide-react";
import { Skeleton } from "./ui";

const AssistantPage = lazy(() => import("@/pages/Assistant"));

/** Floating internal assistant for bank staff, available on every console page. */
export default function AssistantDock() {
  const [open, setOpen] = useState(false);
  const loc = useLocation();
  if (loc.pathname === "/assistant") return null; // the full page is already open
  return (
    <>
      {open && (
        <div
          className="fixed inset-x-2 bottom-20 z-50 max-h-[80vh] overflow-y-auto rounded-2xl border bg-background p-4 shadow-2xl sm:inset-x-auto sm:right-4 sm:w-[440px]"
          role="dialog"
          aria-label="Staff assistant"
          data-testid="assistant-dock"
        >
          <div className="mb-2 flex items-center justify-between">
            <p className="flex items-center gap-2 font-semibold">
              <Bot className="h-4 w-4 text-primary" /> Staff assistant
            </p>
            <button aria-label="Close assistant" onClick={() => setOpen(false)}>
              <X className="h-4 w-4" />
            </button>
          </div>
          <Suspense fallback={<Skeleton className="h-40" />}>
            <AssistantPage compact />
          </Suspense>
        </div>
      )}
      <button
        onClick={() => setOpen((o) => !o)}
        className="fixed bottom-4 right-4 z-50 inline-flex items-center gap-2 rounded-full bg-primary px-4 py-3 text-sm font-medium text-primary-foreground shadow-lg hover:bg-primary/90"
        aria-expanded={open}
        data-testid="assistant-dock-button"
      >
        <Bot className="h-5 w-5" /> {open ? "Close" : "Ask about a customer"}
      </button>
    </>
  );
}
