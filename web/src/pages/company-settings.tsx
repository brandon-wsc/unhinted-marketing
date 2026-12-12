import { useEffect, useMemo } from "react";
import { useTranslation } from "react-i18next";
import { Link, Navigate, useSearchParams } from "react-router-dom";
import { AppShell } from "@/components/app-header";
import { ScrollRow } from "@/components/ui/scroll-row";
import { useAuth } from "@/context/auth-context";
import { ApiKeysPanel } from "@/features/company-settings/components/api-keys-panel";
import { ApprovalsPanel } from "@/features/company-settings/components/approvals-panel";
import { InstagramPanel } from "@/features/company-settings/components/instagram-panel";
import { KnowledgeSourcesPanel } from "@/features/company-settings/components/knowledge-sources-panel";
import { MembersPanel } from "@/features/company-settings/components/members-panel";
import { ProductsPanel } from "@/features/company-settings/components/products-panel";
import { SettingsNavItem } from "@/features/company-settings/components/settings-nav-item";
import { StoragePanel } from "@/features/company-settings/components/storage-panel";
import { VoiceForm } from "@/features/company-settings/components/voice-form";
import { useHorizontalOverflow } from "@/hooks/use-horizontal-overflow";

type SettingsTab =
  | "voice"
  | "products"
  | "members"
  | "knowledge-sources"
  | "approvals"
  | "models"
  | "instagram"
  | "storage";

function parseTab(raw: string | null, ksConnected: string | null): SettingsTab {
  if (raw === "api-keys") return "models";
  if (
    raw === "products" ||
    raw === "members" ||
    raw === "knowledge-sources" ||
    raw === "approvals" ||
    raw === "models" ||
    raw === "instagram" ||
    raw === "storage"
  ) {
    return raw;
  }
  if (!raw && ksConnected) return "knowledge-sources";
  return "voice";
}

function parseScope(raw: string | null): "org" | "mine" {
  return raw === "mine" ? "mine" : "org";
}

function canManageTeam(role: string | undefined): boolean {
  return role === "owner" || role === "admin";
}

export function CompanySettingsPage() {
  const { t } = useTranslation();
  const { user, loading, refreshAccessToken } = useAuth();
  const [params, setParams] = useSearchParams();
  const connectedSlug = params.get("ks_connected");
  const tab = parseTab(params.get("tab"), connectedSlug);
  const scope = parseScope(params.get("scope"));
  const org = user?.organizations[0];
  const companyId = org?.id;

  useEffect(() => {
    if (params.get("tab") !== "api-keys") return;
    const next = new URLSearchParams(params);
    next.set("tab", "models");
    setParams(next, { replace: true });
  }, [params, setParams]);

  const setTab = useMemo(
    () => (next: SettingsTab, nextScope?: "org" | "mine") => {
      const nextParams = new URLSearchParams(params);
      nextParams.set("tab", next);
      if (next === "products") {
        nextParams.set("scope", nextScope ?? scope);
      } else {
        nextParams.delete("scope");
      }
      setParams(nextParams, { replace: true });
    },
    [params, scope, setParams],
  );
  const navOverflow = useHorizontalOverflow<HTMLElement>('[aria-current="page"]');

  if (loading) {
    return (
      <AppShell mainClassName="flex items-center justify-center overflow-y-auto">
        <p className="text-muted-foreground">{t("common.loading")}</p>
      </AppShell>
    );
  }

  if (!user) return <Navigate to="/login" replace />;

  if (!companyId) {
    return (
      <AppShell mainClassName="flex items-center justify-center overflow-y-auto">
        <div className="text-center">
          <h1 className="text-lg font-semibold text-foreground">{t("settings.noCompany.title")}</h1>
          <p className="mt-1 text-sm text-muted-foreground">{t("settings.noCompany.body")}</p>
          <Link
            to="/"
            className="mt-4 inline-block rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90"
          >
            {t("settings.noCompany.back")}
          </Link>
        </div>
      </AppShell>
    );
  }

  const editor = canManageTeam(org?.role);
  const nav: SettingsTab[] = editor
    ? [
        "voice",
        "products",
        "members",
        "knowledge-sources",
        "approvals",
        "models",
        "instagram",
        "storage",
      ]
    : ["voice", "products", "members", "knowledge-sources"];
  const editorOnly =
    tab === "approvals" || tab === "models" || tab === "instagram" || tab === "storage";
  const activeTab = editorOnly && !editor ? "voice" : tab;

  return (
    <AppShell mainClassName="overflow-y-auto [scrollbar-gutter:stable]">
      <div className="mx-auto flex w-full max-w-6xl flex-col gap-6 px-4 py-6 sm:flex-row sm:gap-8 sm:px-6">
        <aside className="w-full shrink-0 sm:w-56">
          <p className="mb-3 px-3 text-[11px] font-medium tracking-wide text-muted-foreground uppercase">
            {t("settings.navLabel")}
          </p>
          <ScrollRow overflow={navOverflow} className="gap-1">
            <nav
              ref={navOverflow.ref}
              style={navOverflow.fadeStyle}
              className="flex min-w-0 flex-1 gap-1 overflow-x-auto [scrollbar-width:none] sm:flex-col sm:overflow-visible [&::-webkit-scrollbar]:hidden"
              aria-label={t("settings.title")}
            >
              {nav.map((id) => (
                <SettingsNavItem
                  key={id}
                  active={activeTab === id}
                  label={t(`settings.nav.${id}`)}
                  onClick={() => setTab(id)}
                />
              ))}
            </nav>
          </ScrollRow>
        </aside>

        <div className="min-w-0 flex-1">
          {activeTab === "voice" && <VoiceForm companyId={companyId} />}
          {activeTab === "products" && (
            <ProductsPanel
              companyId={companyId}
              scope={scope}
              onScopeChange={(next) => setTab("products", next)}
            />
          )}
          {activeTab === "members" && (
            <MembersPanel
              companyId={companyId}
              companyName={org?.name ?? ""}
              canManageTeam={editor}
              onCompanyRenamed={refreshAccessToken}
            />
          )}
          {activeTab === "knowledge-sources" && (
            <KnowledgeSourcesPanel
              companyId={companyId}
              canEdit={editor}
              connectedSlug={connectedSlug}
            />
          )}
          {activeTab === "approvals" && <ApprovalsPanel companyId={companyId} />}
          {activeTab === "models" && <ApiKeysPanel companyId={companyId} />}
          {activeTab === "instagram" && <InstagramPanel companyId={companyId} />}
          {activeTab === "storage" && <StoragePanel companyId={companyId} />}
        </div>
      </div>
    </AppShell>
  );
}
