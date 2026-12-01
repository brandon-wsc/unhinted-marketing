import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { AuthLayout } from "@/components/auth-layout";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useAuth } from "@/context/auth-context";
import { useToast } from "@/context/toast-context";
import { apiResendVerification, isTokenResponse } from "@/lib/api";
import { mapApiError } from "@/lib/map-api-error";
import { consumePostVerificationNext } from "@/lib/pending-verification";
import { safeInternalPath } from "@/lib/safe-internal-path";

type VerifyState = "verifying" | "invalid" | "expired" | "already_verified";

export function VerifyEmailPage() {
  const { t } = useTranslation();
  const { token } = useParams<{ token: string }>();
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const { verifyEmail, user } = useAuth();
  const { showError } = useToast();
  const [state, setState] = useState<VerifyState>("verifying");
  const [resending, setResending] = useState(false);
  const [resent, setResent] = useState(false);
  const startedTokenRef = useRef<string | null>(null);
  const requestSeqRef = useRef(0);
  const nextParam = params.get("next");

  useEffect(() => {
    if (!token) {
      setState("invalid");
      return;
    }
    if (startedTokenRef.current === token) return;
    startedTokenRef.current = token;
    const requestSeq = ++requestSeqRef.current;
    setState("verifying");
    setResent(false);

    void verifyEmail(token)
      .then((result) => {
        if (requestSeqRef.current !== requestSeq) return;
        if (isTokenResponse(result)) {
          const queryNext = safeInternalPath(nextParam);
          const storedNext = consumePostVerificationNext();
          navigate(queryNext ?? storedNext ?? "/", { replace: true });
        } else {
          setState("already_verified");
        }
      })
      .catch((err: unknown) => {
        if (requestSeqRef.current !== requestSeq) return;
        const message = err instanceof Error ? err.message : "";
        setState(message === "verification_token_expired" ? "expired" : "invalid");
      });
  }, [token, verifyEmail, navigate, nextParam]);

  async function onResend() {
    if (!token) return;
    setResending(true);
    setResent(false);
    try {
      await apiResendVerification({ token });
      setResent(true);
    } catch (err) {
      const message = err instanceof Error ? err.message : t("errors.resendVerificationFailed");
      showError(mapApiError(message, t));
    } finally {
      setResending(false);
    }
  }

  const loginHref = nextParam ? `/login?next=${encodeURIComponent(nextParam)}` : "/login";

  return (
    <AuthLayout title={t("auth.verifyEmail.title")} subtitle={t("auth.verifyEmail.subtitle")}>
      {state === "verifying" ? (
        <div className="flex items-center justify-center gap-3 py-8 text-sm text-muted-foreground">
          <Spinner />
          {t("auth.verifyEmail.verifying")}
        </div>
      ) : null}

      {state === "invalid" ? (
        <div className="space-y-4">
          <Alert variant="destructive">
            <AlertTitle>{t("auth.verifyEmail.invalidTitle")}</AlertTitle>
            <AlertDescription>{t("auth.verifyEmail.invalidBody")}</AlertDescription>
          </Alert>
          <Button asChild className="w-full">
            <Link to={loginHref}>{t("auth.verifyEmail.signIn")}</Link>
          </Button>
        </div>
      ) : null}

      {state === "expired" ? (
        <div className="space-y-4">
          <Alert variant="destructive">
            <AlertTitle>{t("auth.verifyEmail.expiredTitle")}</AlertTitle>
            <AlertDescription>{t("auth.verifyEmail.expiredBody")}</AlertDescription>
          </Alert>
          {resent ? (
            <Alert variant="success">
              <AlertTitle>{t("auth.verifyEmail.resentTitle")}</AlertTitle>
              <AlertDescription>{t("auth.verifyEmail.resentBody")}</AlertDescription>
            </Alert>
          ) : null}
          <Button type="button" onClick={onResend} disabled={resending} className="w-full">
            {resending ? t("auth.verifyEmail.resending") : t("auth.verifyEmail.resend")}
          </Button>
        </div>
      ) : null}

      {state === "already_verified" ? (
        <div className="space-y-4">
          <Alert variant="info">
            <AlertTitle>{t("auth.verifyEmail.alreadyTitle")}</AlertTitle>
            <AlertDescription>{t("auth.verifyEmail.alreadyBody")}</AlertDescription>
          </Alert>
          <Button asChild className="w-full">
            <Link to={user ? "/" : loginHref}>
              {user ? t("auth.verifyEmail.goDashboard") : t("auth.verifyEmail.signIn")}
            </Link>
          </Button>
        </div>
      ) : null}
    </AuthLayout>
  );
}
