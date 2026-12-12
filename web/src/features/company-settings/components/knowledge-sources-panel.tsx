import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  Loader2,
  Plus,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { useCallback, useState } from "react";
import { useTranslation } from "react-i18next";
import { FormField } from "@/components/form-field";
import { IconButton } from "@/components/icon-button";
import { Alert, AlertDescription } from "@/components/ui/alert";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useAuth } from "@/context/auth-context";
import {
  apiCreateKnowledgeSource,
  apiDeleteKnowledgeGrant,
  apiDeleteKnowledgeSource,
  apiDiscoverKnowledgeSource,
  apiListKnowledgeGrants,
  apiListKnowledgeSources,
  apiReapproveKnowledgeSourceTools,
  apiStartKnowledgeOAuth,
  apiUpdateKnowledgeSource,
  type KnowledgeGrantStatusItem,
  type KnowledgeSourceCreateInput,
  type KnowledgeSourceDiscoverResponse,
  type KnowledgeSourceItem,
} from "@/features/company-settings/api";
import { useAsyncData } from "@/hooks/use-async-data";
import { useFlash } from "@/hooks/use-flash";
import { mapApiError } from "@/lib/map-api-error";

type KnowledgeSourcesPanelProps = {
  companyId: string;
  canEdit: boolean;
  connectedSlug?: string | null;
};

type CreateFormState = {
  slug: string;
  name: string;
  endpoint_url: string;
  transport: "streamable_http" | "sse";
  usage_hint: string;
  auth_mode: "user_oauth" | "org_shared_token";
  discovery_bearer_token: string;
  oauth_client_id: string;
  oauth_client_secret: string;
  oauth_auth_endpoint: string;
  oauth_token_endpoint: string;
  oauth_scopes: string;
  shared_token: string;
  confirm_shared_scope: boolean;
};

const EMPTY_FORM: CreateFormState = {
  slug: "",
  name: "",
  endpoint_url: "",
  transport: "streamable_http",
  usage_hint: "",
  auth_mode: "user_oauth",
  discovery_bearer_token: "",
  oauth_client_id: "",
  oauth_client_secret: "",
  oauth_auth_endpoint: "",
  oauth_token_endpoint: "",
  oauth_scopes: "",
  shared_token: "",
  confirm_shared_scope: false,
};

function grantBadgeVariant(
  status: KnowledgeGrantStatusItem["status"],
): "default" | "secondary" | "destructive" | "outline" {
  if (status === "ready" || status === "org_shared") return "default";
  if (status === "expired" || status === "revoked") return "destructive";
  return "secondary";
}

function sourceBadgeVariant(
  status: KnowledgeSourceItem["status"],
): "default" | "secondary" | "destructive" | "outline" {
  if (status === "active") return "default";
  if (status === "needs_reapproval") return "destructive";
  return "secondary";
}

export function KnowledgeSourcesPanel({
  companyId,
  canEdit,
  connectedSlug,
}: KnowledgeSourcesPanelProps) {
  const { t } = useTranslation();
  const { accessToken } = useAuth();
  const [grants, setGrants] = useState<KnowledgeGrantStatusItem[]>([]);
  const [sources, setSources] = useState<KnowledgeSourceItem[]>([]);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<KnowledgeSourceItem | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const [form, setForm] = useState<CreateFormState>(EMPTY_FORM);
  const [discovery, setDiscovery] = useState<KnowledgeSourceDiscoverResponse | null>(null);
  const [selectedTools, setSelectedTools] = useState<string[]>([]);
  const [discovering, setDiscovering] = useState(false);
  const [saving, setSaving] = useState(false);
  const [flash, setFlash] = useFlash<"saved" | "reapproved" | "disconnected" | "deleted">();

  const formatError = useCallback(
    (err: unknown, fallbackKey: string) =>
      err instanceof Error ? mapApiError(err.message, t) : t(fallbackKey),
    [t],
  );

  const load = useCallback(async () => {
    const [grantRes, sourceRes] = await Promise.all([
      apiListKnowledgeGrants(accessToken, companyId),
      canEdit ? apiListKnowledgeSources(accessToken, companyId) : Promise.resolve({ items: [] }),
    ]);
    return { grants: grantRes.items ?? [], sources: sourceRes.items ?? [] };
  }, [accessToken, canEdit, companyId]);

  const { loading, error, setError, reload } = useAsyncData(
    load,
    (data) => {
      setGrants(data.grants);
      setSources(data.sources);
    },
    [load],
    {
      errorMessage: (err) => formatError(err, "settings.knowledgeSources.loadFailed"),
    },
  );

  const handleConnect = async (sourceId: string) => {
    setBusyId(sourceId);
    setError(null);
    try {
      const res = await apiStartKnowledgeOAuth(accessToken, companyId, sourceId);
      window.location.assign(res.authorization_url);
    } catch (err) {
      setError(formatError(err, "settings.knowledgeSources.actionFailed"));
      setBusyId(null);
    }
  };

  const handleDisconnect = async (sourceId: string) => {
    setBusyId(sourceId);
    setError(null);
    try {
      await apiDeleteKnowledgeGrant(accessToken, companyId, sourceId);
      setFlash("disconnected");
      await reload();
    } catch (err) {
      setError(formatError(err, "settings.knowledgeSources.actionFailed"));
    } finally {
      setBusyId(null);
    }
  };

  const handleDiscover = async () => {
    const endpoint = form.endpoint_url.trim();
    if (!endpoint) return;
    setDiscovering(true);
    setError(null);
    try {
      const res = await apiDiscoverKnowledgeSource(accessToken, companyId, {
        endpoint_url: endpoint,
        transport: form.transport,
        bearer_token: form.discovery_bearer_token.trim() || null,
      });
      setDiscovery(res);
      setSelectedTools((res.tools ?? []).map((item) => item.tool_name));
      if (res.oauth_metadata) {
        setForm((prev) => ({
          ...prev,
          oauth_auth_endpoint:
            res.oauth_metadata?.authorization_endpoint ?? prev.oauth_auth_endpoint,
          oauth_token_endpoint: res.oauth_metadata?.token_endpoint ?? prev.oauth_token_endpoint,
          oauth_scopes: res.oauth_metadata?.scopes ?? prev.oauth_scopes,
        }));
      }
    } catch (err) {
      setError(formatError(err, "settings.knowledgeSources.discoverFailed"));
    } finally {
      setDiscovering(false);
    }
  };

  const toggleTool = (toolName: string) => {
    setSelectedTools((prev) =>
      prev.includes(toolName) ? prev.filter((name) => name !== toolName) : [...prev, toolName],
    );
  };

  const handleCreate = async () => {
    setSaving(true);
    setError(null);
    try {
      const pinnedTools = (discovery?.tools ?? [])
        .filter((item) => selectedTools.includes(item.tool_name))
        .map((item) => ({
          tool_name: item.tool_name,
          pinned_schema_hash: item.schema_hash,
          pinned_input_schema: item.input_schema,
          pinned_output_schema: item.output_schema ?? null,
          enabled: true,
        }));
      const oauthMeta =
        form.auth_mode === "user_oauth"
          ? {
              issuer: discovery?.oauth_metadata?.issuer ?? null,
              authorization_endpoint: form.oauth_auth_endpoint.trim() || null,
              token_endpoint: form.oauth_token_endpoint.trim() || null,
              client_id: form.oauth_client_id.trim() || null,
              scopes: form.oauth_scopes.trim() || null,
              resource: discovery?.oauth_metadata?.resource ?? null,
            }
          : null;
      const body: KnowledgeSourceCreateInput = {
        slug: form.slug.trim(),
        name: form.name.trim(),
        endpoint_url: form.endpoint_url.trim(),
        transport: form.transport,
        usage_hint: form.usage_hint.trim(),
        auth_mode: form.auth_mode,
        oauth_metadata: oauthMeta,
        oauth_client_id: form.oauth_client_id.trim() || null,
        oauth_client_secret: form.oauth_client_secret.trim() || null,
        shared_token:
          form.auth_mode === "org_shared_token" ? form.shared_token.trim() || null : null,
        confirm_shared_scope:
          form.auth_mode === "org_shared_token" ? form.confirm_shared_scope : false,
        tools: pinnedTools,
      };
      await apiCreateKnowledgeSource(accessToken, companyId, body);
      setForm(EMPTY_FORM);
      setDiscovery(null);
      setSelectedTools([]);
      setShowCreate(false);
      setFlash("saved");
      await reload();
    } catch (err) {
      setError(formatError(err, "settings.knowledgeSources.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  const handleToggleStatus = async (src: KnowledgeSourceItem) => {
    setBusyId(src.id);
    setError(null);
    try {
      const nextStatus = src.status === "disabled" ? "active" : "disabled";
      await apiUpdateKnowledgeSource(accessToken, companyId, src.id, {
        status: nextStatus,
        confirm_shared_scope: false,
      });
      setFlash("saved");
      await reload();
    } catch (err) {
      setError(formatError(err, "settings.knowledgeSources.actionFailed"));
    } finally {
      setBusyId(null);
    }
  };

  const handleReapprove = async (src: KnowledgeSourceItem) => {
    const toolNames = (src.tools ?? []).map((item) => item.tool_name);
    if (toolNames.length === 0) return;
    setBusyId(src.id);
    setError(null);
    try {
      await apiReapproveKnowledgeSourceTools(accessToken, companyId, src.id, {
        tool_names: toolNames,
      });
      setFlash("reapproved");
      await reload();
    } catch (err) {
      setError(formatError(err, "settings.knowledgeSources.actionFailed"));
    } finally {
      setBusyId(null);
    }
  };

  const handleDeleteConfirm = async () => {
    if (!deleteTarget) return;
    const targetId = deleteTarget.id;
    setDeleteTarget(null);
    setBusyId(targetId);
    setError(null);
    try {
      await apiDeleteKnowledgeSource(accessToken, companyId, targetId);
      setFlash("deleted");
      await reload();
    } catch (err) {
      setError(formatError(err, "settings.knowledgeSources.actionFailed"));
    } finally {
      setBusyId(null);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center gap-2 py-8 text-sm text-muted-foreground">
        <Loader2 className="size-4 animate-spin" aria-hidden />
        <span>{t("common.loading")}</span>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-lg font-semibold text-foreground">
          {t("settings.knowledgeSources.title")}
        </h1>
        <p className="mt-1 text-sm text-muted-foreground">
          {t("settings.knowledgeSources.subtitle")}
        </p>
      </div>

      {connectedSlug && (
        <Alert>
          <CheckCircle2 className="size-4 text-success" aria-hidden />
          <AlertDescription>
            {t("settings.knowledgeSources.oauthConnected", { slug: connectedSlug })}
          </AlertDescription>
        </Alert>
      )}

      {flash && (
        <Alert>
          <CheckCircle2 className="size-4 text-success" aria-hidden />
          <AlertDescription>{t(`settings.knowledgeSources.flash.${flash}`)}</AlertDescription>
        </Alert>
      )}

      {error && (
        <Alert variant="destructive">
          <AlertTriangle className="size-4" aria-hidden />
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      <Card>
        <CardHeader>
          <CardTitle className="text-base">{t("settings.knowledgeSources.grants.title")}</CardTitle>
          <CardDescription>{t("settings.knowledgeSources.grants.subtitle")}</CardDescription>
        </CardHeader>
        <CardContent>
          {grants.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              {t("settings.knowledgeSources.grants.empty")}
            </p>
          ) : (
            <div className="divide-y divide-border">
              {grants.map((grant) => {
                const isBusy = busyId === grant.source_id;
                const canConnect = grant.auth_mode === "user_oauth";
                const canDisconnect =
                  grant.auth_mode === "user_oauth" &&
                  (grant.status === "ready" || grant.status === "expired");
                return (
                  <div
                    key={grant.source_id}
                    className="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0"
                  >
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium text-foreground">{grant.source_name}</span>
                        <span className="font-mono text-xs text-muted-foreground">
                          {grant.source_slug}
                        </span>
                        <Badge variant={grantBadgeVariant(grant.status)}>
                          {t(`settings.knowledgeSources.grantStatus.${grant.status}`)}
                        </Badge>
                      </div>
                    </div>
                    <div className="flex items-center gap-2">
                      {canConnect && (
                        <Button
                          size="sm"
                          variant={grant.status === "ready" ? "outline" : "default"}
                          disabled={isBusy}
                          onClick={() => handleConnect(grant.source_id)}
                        >
                          {isBusy ? (
                            <Loader2 className="size-3.5 animate-spin" aria-hidden />
                          ) : (
                            <ExternalLink className="size-3.5" aria-hidden />
                          )}
                          <span>
                            {grant.status === "ready"
                              ? t("settings.knowledgeSources.grants.reconnect")
                              : t("settings.knowledgeSources.grants.connect")}
                          </span>
                        </Button>
                      )}
                      {canDisconnect && (
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={isBusy}
                          onClick={() => handleDisconnect(grant.source_id)}
                        >
                          {t("settings.knowledgeSources.grants.disconnect")}
                        </Button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </CardContent>
      </Card>

      {canEdit && (
        <Card>
          <CardHeader className="flex flex-row items-start justify-between gap-4 space-y-0">
            <div>
              <CardTitle className="text-base">
                {t("settings.knowledgeSources.admin.title")}
              </CardTitle>
              <CardDescription>{t("settings.knowledgeSources.admin.subtitle")}</CardDescription>
            </div>
            <Button
              size="sm"
              variant={showCreate ? "outline" : "default"}
              onClick={() => setShowCreate((prev) => !prev)}
            >
              <Plus className="size-4" aria-hidden />
              <span>
                {showCreate ? t("common.cancel") : t("settings.knowledgeSources.admin.addButton")}
              </span>
            </Button>
          </CardHeader>
          <CardContent className="space-y-4">
            {showCreate && (
              <div className="space-y-4 rounded-lg border border-border bg-secondary/40 p-4">
                <div className="grid gap-4 sm:grid-cols-3">
                  <div className="sm:col-span-2">
                    <FormField
                      id="ks-endpoint-url"
                      label={t("settings.knowledgeSources.form.endpointUrl")}
                    >
                      <Input
                        id="ks-endpoint-url"
                        value={form.endpoint_url}
                        onChange={(e) => setForm({ ...form, endpoint_url: e.target.value })}
                        placeholder="https://kb.example.com/mcp"
                      />
                    </FormField>
                  </div>
                  <FormField
                    id="ks-transport"
                    label={t("settings.knowledgeSources.form.transport")}
                  >
                    <Select
                      value={form.transport}
                      onValueChange={(value) =>
                        setForm({ ...form, transport: value as "streamable_http" | "sse" })
                      }
                    >
                      <SelectTrigger id="ks-transport">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="streamable_http">Streamable HTTP</SelectItem>
                        <SelectItem value="sse">SSE</SelectItem>
                      </SelectContent>
                    </Select>
                  </FormField>
                </div>

                <div className="flex flex-wrap items-end gap-3">
                  <div className="min-w-0 flex-1">
                    <FormField
                      id="ks-discover-token"
                      label={t("settings.knowledgeSources.form.discoveryToken")}
                    >
                      <Input
                        id="ks-discover-token"
                        type="password"
                        value={form.discovery_bearer_token}
                        onChange={(e) =>
                          setForm({ ...form, discovery_bearer_token: e.target.value })
                        }
                        placeholder={t("settings.knowledgeSources.form.discoveryTokenPlaceholder")}
                      />
                    </FormField>
                  </div>
                  <Button
                    type="button"
                    variant="outline"
                    disabled={discovering || !form.endpoint_url.trim()}
                    onClick={handleDiscover}
                  >
                    {discovering ? (
                      <Loader2 className="size-4 animate-spin" aria-hidden />
                    ) : (
                      <RefreshCw className="size-4" aria-hidden />
                    )}
                    <span>{t("settings.knowledgeSources.form.discover")}</span>
                  </Button>
                </div>

                {discovery && (
                  <div className="space-y-2 rounded-md border border-border bg-card p-3">
                    {discovery.auth_required && (
                      <p className="text-xs text-destructive">
                        {t("settings.knowledgeSources.form.discoverAuthRequired")}
                      </p>
                    )}
                    <p className="text-xs font-medium text-foreground">
                      {t("settings.knowledgeSources.form.discoveredTools", {
                        count: (discovery.tools ?? []).length,
                      })}
                    </p>
                    {(discovery.tools ?? []).length > 0 && (
                      <div className="space-y-2">
                        {(discovery.tools ?? []).map((tool) => {
                          const checked = selectedTools.includes(tool.tool_name);
                          const toolInputId = `ks-tool-${tool.tool_name}`;
                          return (
                            <label
                              key={tool.tool_name}
                              htmlFor={toolInputId}
                              className="flex cursor-pointer items-start gap-2.5 rounded-md border border-border p-2 text-xs hover:bg-accent"
                            >
                              <Checkbox
                                id={toolInputId}
                                checked={checked}
                                onCheckedChange={() => toggleTool(tool.tool_name)}
                              />
                              <div className="min-w-0 flex-1">
                                <div className="flex items-center gap-2">
                                  <span className="font-mono font-medium text-foreground">
                                    {tool.tool_name}
                                  </span>
                                  <span className="font-mono text-[10px] text-muted-foreground">
                                    {tool.schema_hash.slice(0, 10)}
                                  </span>
                                </div>
                                {tool.description && (
                                  <p className="mt-0.5 text-muted-foreground">{tool.description}</p>
                                )}
                              </div>
                            </label>
                          );
                        })}
                      </div>
                    )}
                  </div>
                )}

                <div className="grid gap-4 sm:grid-cols-2">
                  <FormField id="ks-slug" label={t("settings.knowledgeSources.form.slug")}>
                    <Input
                      id="ks-slug"
                      value={form.slug}
                      onChange={(e) => setForm({ ...form, slug: e.target.value })}
                      placeholder="acme-kb"
                    />
                  </FormField>
                  <FormField id="ks-name" label={t("settings.knowledgeSources.form.name")}>
                    <Input
                      id="ks-name"
                      value={form.name}
                      onChange={(e) => setForm({ ...form, name: e.target.value })}
                      placeholder="Acme Knowledge Base"
                    />
                  </FormField>
                </div>

                <FormField id="ks-usage-hint" label={t("settings.knowledgeSources.form.usageHint")}>
                  <Textarea
                    id="ks-usage-hint"
                    rows={2}
                    value={form.usage_hint}
                    onChange={(e) => setForm({ ...form, usage_hint: e.target.value })}
                    placeholder={t("settings.knowledgeSources.form.usageHintPlaceholder")}
                  />
                </FormField>

                <FormField id="ks-auth-mode" label={t("settings.knowledgeSources.form.authMode")}>
                  <Select
                    value={form.auth_mode}
                    onValueChange={(value) =>
                      setForm({ ...form, auth_mode: value as "user_oauth" | "org_shared_token" })
                    }
                  >
                    <SelectTrigger id="ks-auth-mode">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="user_oauth">
                        {t("settings.knowledgeSources.authMode.user_oauth")}
                      </SelectItem>
                      <SelectItem value="org_shared_token">
                        {t("settings.knowledgeSources.authMode.org_shared_token")}
                      </SelectItem>
                    </SelectContent>
                  </Select>
                </FormField>

                {form.auth_mode === "user_oauth" ? (
                  <div className="grid gap-4 sm:grid-cols-2">
                    <FormField
                      id="ks-oauth-client-id"
                      label={t("settings.knowledgeSources.form.oauthClientId")}
                    >
                      <Input
                        id="ks-oauth-client-id"
                        value={form.oauth_client_id}
                        onChange={(e) => setForm({ ...form, oauth_client_id: e.target.value })}
                      />
                    </FormField>
                    <FormField
                      id="ks-oauth-client-secret"
                      label={t("settings.knowledgeSources.form.oauthClientSecret")}
                    >
                      <Input
                        id="ks-oauth-client-secret"
                        type="password"
                        value={form.oauth_client_secret}
                        onChange={(e) => setForm({ ...form, oauth_client_secret: e.target.value })}
                      />
                    </FormField>
                    <FormField
                      id="ks-oauth-auth-ep"
                      label={t("settings.knowledgeSources.form.oauthAuthEndpoint")}
                    >
                      <Input
                        id="ks-oauth-auth-ep"
                        value={form.oauth_auth_endpoint}
                        onChange={(e) => setForm({ ...form, oauth_auth_endpoint: e.target.value })}
                      />
                    </FormField>
                    <FormField
                      id="ks-oauth-token-ep"
                      label={t("settings.knowledgeSources.form.oauthTokenEndpoint")}
                    >
                      <Input
                        id="ks-oauth-token-ep"
                        value={form.oauth_token_endpoint}
                        onChange={(e) => setForm({ ...form, oauth_token_endpoint: e.target.value })}
                      />
                    </FormField>
                  </div>
                ) : (
                  <div className="space-y-3">
                    <FormField
                      id="ks-shared-token"
                      label={t("settings.knowledgeSources.form.sharedToken")}
                    >
                      <Input
                        id="ks-shared-token"
                        type="password"
                        value={form.shared_token}
                        onChange={(e) => setForm({ ...form, shared_token: e.target.value })}
                      />
                    </FormField>
                    <div className="flex items-start gap-2.5">
                      <Checkbox
                        id="ks-confirm-shared"
                        checked={form.confirm_shared_scope}
                        onCheckedChange={(checked) =>
                          setForm({ ...form, confirm_shared_scope: checked === true })
                        }
                      />
                      <Label htmlFor="ks-confirm-shared" className="text-xs leading-relaxed">
                        {t("settings.knowledgeSources.form.confirmSharedScope")}
                      </Label>
                    </div>
                  </div>
                )}

                <div className="flex justify-end gap-2">
                  <Button
                    type="button"
                    disabled={
                      saving ||
                      !form.slug.trim() ||
                      !form.name.trim() ||
                      !form.endpoint_url.trim() ||
                      !form.usage_hint.trim()
                    }
                    onClick={handleCreate}
                  >
                    {saving && <Loader2 className="size-4 animate-spin" aria-hidden />}
                    <span>{t("settings.knowledgeSources.form.save")}</span>
                  </Button>
                </div>
              </div>
            )}

            {sources.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                {t("settings.knowledgeSources.admin.empty")}
              </p>
            ) : (
              <div className="divide-y divide-border">
                {sources.map((src) => {
                  const isBusy = busyId === src.id;
                  const srcTools = src.tools ?? [];
                  const hasDrift =
                    src.status === "needs_reapproval" ||
                    srcTools.some((item) => item.status === "drift_suspended");
                  return (
                    <div key={src.id} className="space-y-2 py-4 first:pt-0 last:pb-0">
                      <div className="flex flex-wrap items-start justify-between gap-3">
                        <div className="min-w-0 space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-medium text-foreground">{src.name}</span>
                            <span className="font-mono text-xs text-muted-foreground">
                              {src.slug}
                            </span>
                            <Badge variant={sourceBadgeVariant(src.status)}>
                              {t(`settings.knowledgeSources.sourceStatus.${src.status}`)}
                            </Badge>
                            <Badge variant="outline">
                              {t(`settings.knowledgeSources.authMode.${src.auth_mode}`)}
                            </Badge>
                          </div>
                          <p className="text-xs text-muted-foreground">{src.endpoint_url}</p>
                          <p className="text-xs text-foreground">{src.usage_hint}</p>
                        </div>

                        <div className="flex flex-wrap items-center gap-2">
                          {hasDrift && (
                            <Button
                              size="sm"
                              variant="default"
                              disabled={isBusy}
                              onClick={() => handleReapprove(src)}
                            >
                              <RefreshCw className="size-3.5" aria-hidden />
                              <span>{t("settings.knowledgeSources.admin.reapprove")}</span>
                            </Button>
                          )}
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={isBusy}
                            onClick={() => handleToggleStatus(src)}
                          >
                            {src.status === "disabled"
                              ? t("settings.knowledgeSources.admin.enable")
                              : t("settings.knowledgeSources.admin.disable")}
                          </Button>
                          <IconButton
                            disabled={isBusy}
                            onClick={() => setDeleteTarget(src)}
                            aria-label={t("settings.knowledgeSources.admin.delete")}
                          >
                            <Trash2 className="size-4 text-destructive" aria-hidden />
                          </IconButton>
                        </div>
                      </div>

                      {srcTools.length > 0 && (
                        <div className="flex flex-wrap gap-1.5">
                          {srcTools.map((tool) => (
                            <Badge
                              key={tool.id}
                              variant={
                                tool.status === "drift_suspended" ? "destructive" : "secondary"
                              }
                              className="font-mono text-[11px]"
                            >
                              {tool.tool_name}
                              {tool.status === "drift_suspended"
                                ? ` · ${t("settings.knowledgeSources.toolDrifted")}`
                                : ""}
                            </Badge>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </CardContent>
        </Card>
      )}

      <AlertDialog
        open={Boolean(deleteTarget)}
        onOpenChange={(open) => !open && setDeleteTarget(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("settings.knowledgeSources.deleteDialog.title")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("settings.knowledgeSources.deleteDialog.body", {
                name: deleteTarget?.name ?? "",
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("common.cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={handleDeleteConfirm}>
              {t("settings.knowledgeSources.admin.delete")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
