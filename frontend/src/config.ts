/** Build-time configuration. Values come from `frontend/.env` (see .env.example). */

const env = import.meta.env;

function trim(value: string | undefined): string {
  return (value ?? '').trim();
}

function withTrailingSlash(url: string): string {
  if (!url) return '';
  return url.endsWith('/') ? url : `${url}/`;
}

export const config = {
  apiUrl: withTrailingSlash(trim(env.VITE_API_URL)),
  streamUrl: trim(env.VITE_STREAM_URL),
  region: trim(env.VITE_AWS_REGION) || 'us-east-1',
  userPoolId: trim(env.VITE_USER_POOL_ID),
  userPoolClientId: trim(env.VITE_USER_POOL_CLIENT_ID),
  userPoolDomain: trim(env.VITE_USER_POOL_DOMAIN),
};

export const isConfigured = Boolean(config.apiUrl && config.userPoolId && config.userPoolClientId);

/**
 * The hosted UI is optional: it needs a user pool domain. The redirect URL must
 * match a callback URL registered on the app client (the stack registers both
 * the CloudFront URL and http://localhost:5173).
 */
export const hostedLoginEnabled = Boolean(config.userPoolDomain);

export function callbackUrl(): string {
  return `${window.location.origin}/callback`;
}
