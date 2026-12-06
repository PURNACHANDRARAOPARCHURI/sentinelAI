import { useEffect, useRef } from "react";
import { sseUrl } from "./api";

/** Subscribe to a server-sent-events endpoint; handlers keyed by event name. Auto-reconnects (browser). */
export function useSSE(
  path: string | null,
  handlers: Record<string, (data: unknown) => void>,
  closeOn?: string,
) {
  const ref = useRef(handlers);
  ref.current = handlers;
  useEffect(() => {
    if (!path) return;
    const es = new EventSource(sseUrl(path));
    const names = Object.keys(ref.current);
    const fns = names.map((n) => {
      const fn = (e: MessageEvent) => {
        let data: unknown = e.data;
        try {
          data = JSON.parse(e.data);
        } catch {
          /* plain text */
        }
        ref.current[n]?.(data);
        if (closeOn && n === closeOn) es.close();
      };
      es.addEventListener(n, fn as EventListener);
      return fn;
    });
    return () => {
      names.forEach((n, i) => es.removeEventListener(n, fns[i] as EventListener));
      es.close();
    };
  }, [path, closeOn]);
}
