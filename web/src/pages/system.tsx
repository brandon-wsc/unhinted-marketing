import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { Link, Navigate, useSearchParams } from "react-router-dom";
import { AppShell } from "@/components/app-header";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useAuth } from "@/context/auth-context";
import { InstancePanel } from "@/features/admin/components/instance-panel";
import { LlmCallRecords } from "@/features/admin/components/llm-call-records";
import { NodeStepsPanel } from "@/features/admin/components/node-steps";
import { ResearchPanel } from "@/features/admin/components/research-panel";
import { SessionTracePanel } from "@/features/admin/components/session-trace";
import { StoragePanel } from "@/features/admin/components/storage-panel";
import { isAdmin, isSuperAdmin } from "@/lib/platform-level";

type SystemTab = "llm" | "steps" | "trace" | "research" | "instance" | "storage";

const TAB_SCROLL_CLASS = "min-h-0 flex-1 overflow-y-auto [scrollbar-gutter:stable]";

function parseTab(raw: string | null): SystemTab {
  if (
    raw === "steps" ||
    raw === "trace" ||
    raw === "research" ||
    raw === "instance" ||
    raw === "storage"
  ) {
    return raw;
  }
  return "llm";
}

export function SystemPage() {
  const { t } = useTranslation();
  const { user, loading } = useAuth();
  const [params, setParams] = useSearchParams();
  const tab = parseTab(params.get("tab"));
  const turnId = params.get("turn") ?? "";
  const sessionId = params.get("session") ?? "";

  const setTab = useMemo(
    () => (next: SystemTab, extras?: { turn?: string; session?: string }) => {
      const nextParams = new URLSearchParams(params);
      nextParams.set("tab", next);
      if (extras?.turn !== undefined) {
        if (extras.turn) nextParams.set("turn", extras.turn);
        else nextParams.delete("turn");
      }
      if (extras?.session !== undefined) {
        if (extras.session) nextParams.set("session", extras.session);
        else nextParams.delete("session");
      }
      setParams(nextParams, { replace: true });
    },
    [params, setParams],
  );

  if (loading) {
    return (
      <AppShell mainClassName="flex items-center justify-center overflow-y-auto">
        <p className="text-muted-foreground">{t("common.loading")}</p>
      </AppShell>
    );
  }

  if (!user) return <Navigate to="/login" replace />;

  if (!isAdmin(user.platform_level)) {
    return (
      <AppShell mainClassName="flex items-center justify-center overflow-y-auto">
        <div className="text-center">
          <h1 className="text-lg font-semibold text-foreground">{t("system.forbidden.title")}</h1>
          <p className="mt-1 text-sm text-muted-foreground">{t("system.forbidden.body")}</p>
          <Link
            to="/"
            className="mt-4 inline-block rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90"
          >
            {t("system.forbidden.back")}
          </Link>
        </div>
      </AppShell>
    );
  }

  const superAdmin = isSuperAdmin(user.platform_level);
  const activeTab = tab === "storage" && !superAdmin ? "llm" : tab;

  return (
    <AppShell mainClassName="overflow-hidden">
      <div className="mx-auto flex h-full w-full max-w-7xl flex-col px-4 py-6 sm:px-6">
        <h1 className="mb-4 shrink-0 text-lg font-semibold text-foreground">{t("system.title")}</h1>
        <Tabs
          value={activeTab}
          onValueChange={(value) => setTab(parseTab(value))}
          className="flex min-h-0 flex-1 flex-col"
        >
          <TabsList className="shrink-0 self-start">
            <TabsTrigger value="llm">{t("admin.tabs.llm")}</TabsTrigger>
            <TabsTrigger value="steps">{t("admin.tabs.steps")}</TabsTrigger>
            <TabsTrigger value="research">{t("admin.tabs.research")}</TabsTrigger>
            <TabsTrigger value="trace">{t("admin.tabs.trace")}</TabsTrigger>
            <TabsTrigger value="instance">{t("admin.tabs.instance")}</TabsTrigger>
            {superAdmin && <TabsTrigger value="storage">{t("admin.tabs.storage")}</TabsTrigger>}
          </TabsList>
          <TabsContent value="llm" className={TAB_SCROLL_CLASS}>
            <LlmCallRecords
              onOpenTurn={(id) => setTab("steps", { turn: id })}
              onOpenSession={(id) => setTab("trace", { session: id })}
              onOpenResearch={(id) => setTab("research", { session: id })}
            />
          </TabsContent>
          <TabsContent value="steps" className={TAB_SCROLL_CLASS}>
            <NodeStepsPanel
              initialTurnId={turnId}
              onOpenSession={(id) => setTab("trace", { session: id })}
            />
          </TabsContent>
          <TabsContent value="research" className={TAB_SCROLL_CLASS}>
            <ResearchPanel
              initialSessionId={sessionId}
              onOpenTurn={(id) => setTab("steps", { turn: id })}
            />
          </TabsContent>
          <TabsContent value="trace" className={TAB_SCROLL_CLASS}>
            <SessionTracePanel
              initialSessionId={sessionId}
              onOpenTurn={(id) => setTab("steps", { turn: id })}
              onOpenResearch={(id) => setTab("research", { session: id })}
            />
          </TabsContent>
          <TabsContent value="instance" className={TAB_SCROLL_CLASS}>
            <InstancePanel />
          </TabsContent>
          {superAdmin && (
            <TabsContent value="storage" className={TAB_SCROLL_CLASS}>
              <StoragePanel />
            </TabsContent>
          )}
        </Tabs>
      </div>
    </AppShell>
  );
}
