import { type FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link, Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { AuthLayout } from "@/components/auth-layout";
import { FormField } from "@/components/form-field";
import { PasswordBox } from "@/components/password-box";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useAuth } from "@/context/auth-context";
import { useSetup } from "@/context/setup-context";
import { useInvitePreview } from "@/features/company-settings/use-invite-preview";
import { useFieldErrors } from "@/hooks/use-field-errors";
import { apiResendVerification } from "@/lib/api";
import { inviteTokenFromPath } from "@/lib/invite-path";
import { mapApiError } from "@/lib/map-api-error";
import { getRememberedUser, patchRememberedUser } from "@/lib/remembered-user";
import { safeInternalPath } from "@/lib/safe-internal-path";
import { isValidEmail } from "@/lib/simple-email";

export function LoginPage() {
  const { t } = useTranslation();
  const { login, user, loading } = useAuth();
  const { status: setupStatus, loading: setupLoading, deploymentMode } = useSetup();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const nextPath = safeInternalPath(params.get("next")) ?? "/";
  const inviteToken = inviteTokenFromPath(nextPath);
  const { preview, status: previewStatus } = useInvitePreview(inviteToken);
  const invitePending = Boolean(inviteToken) && previewStatus === "loading";
  const inviteActive = previewStatus === "ok" && Boolean(preview);
  const registerHref =
    nextPath === "/" ? "/register" : `/register?next=${encodeURIComponent(nextPath)}`;
  const [email, setEmail] = useState(() => getRememberedUser()?.email ?? "");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [verificationRequired, setVerificationRequired] = useState(false);
  const [resending, setResending] = useState(false);
  const [resent, setResent] = useState(false);
  const { fieldErrors, clearFieldError, applyFieldErrors } = useFieldErrors();
  const [submitting, setSubmitting] = useState(false);

  // On-prem first run: no accounts exist yet — send visitors to the wizard.
  if (!setupLoading && setupStatus?.setup_required) {
    return <Navigate to="/setup" replace />;
  }

  if (!loading && user) return <Navigate to={nextPath} replace />;

  function onEmailChange(value: string) {
    setEmail(value);
    patchRememberedUser({ email: value });
  }

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (invitePending) return;
    setError("");
    setVerificationRequired(false);
    setResent(false);
    const errors: Record<string, string> = {};
    if (!email.trim()) errors.email = t("errors.emailRequired");
    else if (!isValidEmail(email)) errors.email = t("errors.invalidEmail");
    if (!password) errors.password = t("errors.passwordRequired");
    if (!applyFieldErrors(errors)) return;
    setSubmitting(true);
    try {
      await login(email, password);
      navigate(nextPath, { replace: true });
    } catch (err) {
      const message = err instanceof Error ? err.message : t("errors.loginFailed");
      setVerificationRequired(message === "email_verification_required");
      setError(mapApiError(message, t));
    } finally {
      setSubmitting(false);
    }
  }

  async function onResendVerification() {
    setResending(true);
    setResent(false);
    try {
      await apiResendVerification({ email });
      setResent(true);
    } catch (err) {
      const message = err instanceof Error ? err.message : t("errors.resendVerificationFailed");
      setError(mapApiError(message, t));
    } finally {
      setResending(false);
    }
  }

  const subtitle =
    inviteActive && preview
      ? t("auth.login.subtitleInvite", { email: preview.email, company: preview.company_name })
      : t("auth.login.subtitle");

  return (
    <AuthLayout
      title={t("auth.login.title")}
      subtitle={subtitle}
      craftSignal
      footer={
        deploymentMode === "cloud" || inviteToken ? (
          <>
            {t("auth.login.noAccount")}{" "}
            <Link to={registerHref} className="text-primary hover:underline">
              {t("auth.login.registerLink")}
            </Link>
          </>
        ) : undefined
      }
    >
      <form onSubmit={onSubmit} noValidate className="space-y-4">
        {error && (
          <Alert
            variant="destructive"
            className="border-destructive/30 bg-destructive-soft text-destructive-foreground"
          >
            <AlertDescription className="text-destructive-foreground">{error}</AlertDescription>
          </Alert>
        )}
        {verificationRequired ? (
          <div className="space-y-3">
            {resent ? (
              <Alert variant="success">
                <AlertDescription>{t("auth.login.verificationResent")}</AlertDescription>
              </Alert>
            ) : null}
            <Button
              type="button"
              variant="outline"
              onClick={onResendVerification}
              disabled={resending}
              className="w-full"
            >
              {resending
                ? t("auth.login.resendingVerification")
                : t("auth.login.resendVerification")}
            </Button>
          </div>
        ) : null}
        <FormField id="email" label={t("common.email")} error={fieldErrors.email} required>
          <Input
            id="email"
            type="email"
            value={email}
            onChange={(e) => {
              onEmailChange(e.target.value);
              clearFieldError("email");
            }}
            autoComplete="email"
            readOnly={invitePending}
            required
            aria-invalid={Boolean(fieldErrors.email)}
            aria-describedby={fieldErrors.email ? "email-error" : undefined}
          />
        </FormField>
        <PasswordBox
          id="password"
          label={t("common.password")}
          value={password}
          onChange={(v) => {
            setPassword(v);
            clearFieldError("password");
          }}
          autoComplete="current-password"
          required
          error={fieldErrors.password}
        />
        <Button type="submit" disabled={submitting || invitePending} className="w-full">
          {submitting ? t("auth.login.submitting") : t("auth.login.submit")}
        </Button>
      </form>
    </AuthLayout>
  );
}
