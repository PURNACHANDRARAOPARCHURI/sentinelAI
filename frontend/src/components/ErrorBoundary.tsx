import { Component, type ErrorInfo, type ReactNode } from "react";

interface State {
  error: Error | null;
}

/** Last line of defence: a render error shows a message instead of a blank page. */
export default class ErrorBoundary extends Component<{ children: ReactNode }, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("UI error", error, info.componentStack);
  }

  render(): ReactNode {
    if (!this.state.error) return this.props.children;
    return (
      <div className="container max-w-xl py-16">
        <div role="alert" className="rounded-lg border border-destructive/40 bg-destructive/10 p-6">
          <h1 className="text-lg font-semibold">Something went wrong on this page</h1>
          <p className="mt-2 text-sm text-muted-foreground">
            Your payment request was not lost - its status is saved on the server. Reload to try again.
          </p>
          <pre className="mt-3 overflow-auto text-xs text-muted-foreground">{this.state.error.message}</pre>
          <div className="mt-4 flex gap-2">
            <button
              type="button"
              className="rounded-md bg-primary px-3 py-1.5 text-sm text-primary-foreground"
              onClick={() => window.location.reload()}
            >
              Reload
            </button>
            <a href="/" className="rounded-md border px-3 py-1.5 text-sm">
              Home
            </a>
          </div>
        </div>
      </div>
    );
  }
}
