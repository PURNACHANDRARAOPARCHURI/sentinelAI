import { lazy, Suspense } from "react";
import { Navigate, Route, Routes } from "react-router-dom";
import ErrorBoundary from "@/components/ErrorBoundary";
import Layout from "@/components/Layout";
import { RequireRole } from "@/lib/auth";
import { Skeleton } from "@/components/ui";
import { LoginPage } from "@/pages/Auth";
import RegisterPage from "@/pages/OpenAccount";
import OpenAccountPage from "@/pages/OpenAccount";
import LandingPage from "@/pages/Landing";
import CheckPage from "@/pages/Check";
import ResultPage from "@/pages/Result";

// heavier pages are code-split
const DashboardPage = lazy(() => import("@/pages/Dashboard"));
const QueuePage = lazy(() => import("@/pages/Queue"));
const CasePage = lazy(() => import("@/pages/Case"));
const MonitoringPage = lazy(() => import("@/pages/Monitoring"));
const RulesPage = lazy(() => import("@/pages/Rules"));
const ArchitecturePage = lazy(() => import("@/pages/Architecture"));
const AuditPage = lazy(() => import("@/pages/Audit"));
const MonitorPage = lazy(() => import("@/pages/Monitor"));
const AssistantPage = lazy(() => import("@/pages/Assistant"));
const ApplicationsPage = lazy(() => import("@/pages/Applications"));
const StaffRegisterPage = lazy(() => import("@/pages/StaffRegister"));

const staff = ["analyst", "admin"] as const;
const admin = ["admin"] as const;

export default function App() {
  return (
    <ErrorBoundary>
      <Suspense
        fallback={
          <div className="container py-8">
            <Skeleton className="h-64" />
          </div>
        }
      >
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/register" element={<RegisterPage />} />
          <Route path="/" element={<LandingPage />} />
          <Route path="/staff/register" element={<StaffRegisterPage />} />
          <Route
            element={
              <RequireRole>
                <Layout />
              </RequireRole>
            }
          >
            <Route
              path="/check"
              element={
                <RequireRole>
                  <CheckPage />
                </RequireRole>
              }
            />
            <Route
              path="/me/open-account"
              element={
                <RequireRole>
                  <OpenAccountPage mode="personal" />
                </RequireRole>
              }
            />
            <Route
              path="/live"
              element={
                <RequireRole roles={[...staff]}>
                  <MonitorPage />
                </RequireRole>
              }
            />
            <Route
              path="/applications"
              element={
                <RequireRole roles={["admin"]}>
                  <ApplicationsPage />
                </RequireRole>
              }
            />
            <Route
              path="/assistant"
              element={
                <RequireRole roles={[...staff]}>
                  <AssistantPage />
                </RequireRole>
              }
            />
            <Route path="/result/:id" element={<ResultPage />} />
            <Route path="/architecture" element={<ArchitecturePage />} />
            <Route
              path="/dashboard"
              element={
                <RequireRole roles={[...staff]}>
                  <DashboardPage />
                </RequireRole>
              }
            />
            <Route
              path="/queue"
              element={
                <RequireRole roles={[...staff]}>
                  <QueuePage />
                </RequireRole>
              }
            />
            <Route
              path="/cases/:id"
              element={
                <RequireRole roles={[...staff]}>
                  <CasePage />
                </RequireRole>
              }
            />
            <Route
              path="/monitoring"
              element={
                <RequireRole roles={[...admin]}>
                  <MonitoringPage />
                </RequireRole>
              }
            />
            <Route
              path="/rules"
              element={
                <RequireRole roles={[...admin]}>
                  <RulesPage />
                </RequireRole>
              }
            />
            <Route
              path="/audit"
              element={
                <RequireRole roles={[...admin]}>
                  <AuditPage />
                </RequireRole>
              }
            />
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Suspense>
    </ErrorBoundary>
  );
}
