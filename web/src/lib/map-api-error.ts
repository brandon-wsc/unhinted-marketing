import type { TFunction } from "i18next";

const API_ERROR_KEYS: Record<string, string> = {
  "Invalid email address": "errors.invalidEmail",
  "Password must be at least 8 characters": "errors.passwordTooShort",
  "Passwords do not match": "errors.passwordMismatch",
  "Email already registered": "errors.emailAlreadyRegistered",
  "Invalid email or password": "errors.invalidCredentials",
  "Current password is incorrect": "errors.currentPasswordIncorrect",
  "New password must be different from the current password": "errors.passwordUnchanged",
  "Account is disabled": "errors.accountDisabled",
  email_verification_required: "errors.emailVerificationRequired",
  "Invalid refresh token": "errors.invalidRefreshToken",
  invite_required: "errors.inviteRequired",
  setup_required: "errors.setupFailed",
  "Setup already completed": "errors.setupAlreadyCompleted",
  "This email already belongs to a member of this company": "settings.members.invite.alreadyMember",
  "A pending invite already exists for this email": "settings.members.invite.alreadyPending",
  "A pending proposal already exists for this product code": "settings.products.alreadyPending",
  "A product with this product code already exists": "settings.products.fields.skuConflict",
  image_required: "preview.error.imageRequired",
  social_account_not_connected: "preview.error.notConnected",
  media_url_no_base_url: "preview.error.mediaUrlNoBase",
  media_url_not_public: "preview.error.mediaUrlNotPublic",
  media_url_not_https: "preview.error.mediaUrlNotHttps",
  meta_oauth_not_configured: "settings.instagram.oauthNotConfigured",
  meta_oauth_mode_unavailable: "settings.instagram.oauthModeUnavailable",
  meta_oauth_key_unavailable: "settings.instagram.oauthFailed",
  meta_oauth_not_professional: "settings.instagram.oauthNotProfessional",
  meta_oauth_missing_publish: "settings.instagram.oauthMissingPublish",
  meta_oauth_csrf_mismatch: "settings.instagram.oauthCsrfMismatch",
  meta_oauth_exchange_failed: "settings.instagram.oauthFailed",
  meta_oauth_invalid_state: "settings.instagram.oauthFailed",
  meta_oauth_no_pending_connect: "settings.instagram.oauthAborted",
  meta_oauth_relay_ticket_expired: "settings.instagram.oauthRelayTicketExpired",
  access_denied: "settings.instagram.oauthAborted",
};

export function mapApiError(message: string, t: TFunction): string {
  const key = API_ERROR_KEYS[message];
  if (key) return t(key);
  const statusMatch = /^Request failed \((\d+)\)$/.exec(message);
  if (statusMatch) return t("errors.requestFailed", { status: statusMatch[1] });
  return message;
}
