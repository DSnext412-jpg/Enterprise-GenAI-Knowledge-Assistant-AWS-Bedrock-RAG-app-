import { Amplify } from 'aws-amplify';
import {
  confirmSignIn,
  fetchAuthSession,
  getCurrentUser,
  signIn,
  signInWithRedirect,
  signOut,
} from 'aws-amplify/auth';
import { callbackUrl, config, hostedLoginEnabled } from '../config';

export function configureAuth(): void {
  Amplify.configure({
    Auth: {
      Cognito: {
        userPoolId: config.userPoolId,
        userPoolClientId: config.userPoolClientId,
        loginWith: {
          email: true,
          username: true,
          // Amplify completes the authorization-code exchange on the callback
          // page automatically once OAuth is configured. Only add it when a
          // domain exists, otherwise Amplify would require OAuth settings.
          oauth: hostedLoginEnabled
            ? {
                domain: config.userPoolDomain,
                scopes: ['openid', 'email', 'profile'],
                redirectSignIn: [callbackUrl()],
                redirectSignOut: [window.location.origin],
                responseType: 'code',
              }
            : undefined,
        },
      },
    },
  });
}

export interface SessionUser {
  username: string;
  email: string;
  groups: string[];
  isAdmin: boolean;
}

/** The ID token is what the API Gateway Cognito authorizer validates. */
export async function getIdToken(): Promise<string> {
  const session = await fetchAuthSession();
  return session.tokens?.idToken?.toString() ?? '';
}

/** The access token is what the streaming handler validates with Cognito GetUser. */
export async function getAccessToken(): Promise<string> {
  const session = await fetchAuthSession();
  return session.tokens?.accessToken?.toString() ?? '';
}

export async function currentUser(): Promise<SessionUser | null> {
  try {
    const user = await getCurrentUser();
    const session = await fetchAuthSession();
    const payload = (session.tokens?.idToken?.payload ?? {}) as Record<string, unknown>;
    const groups = Array.isArray(payload['cognito:groups'])
      ? (payload['cognito:groups'] as string[])
      : typeof payload['cognito:groups'] === 'string'
        ? String(payload['cognito:groups']).replace(/[[\]]/g, '').split(',').map((g) => g.trim()).filter(Boolean)
        : [];
    return {
      username: user.username,
      email: typeof payload.email === 'string' ? payload.email : '',
      groups,
      isAdmin: groups.includes('admin'),
    };
  } catch {
    return null;
  }
}

export type LoginResult = { status: 'signed_in' } | { status: 'new_password_required' };

export async function login(username: string, password: string): Promise<LoginResult> {
  const result = await signIn({ username, password });
  if (result.isSignedIn) return { status: 'signed_in' };
  if (result.nextStep.signInStep === 'CONFIRM_SIGN_IN_WITH_NEW_PASSWORD_REQUIRED') {
    return { status: 'new_password_required' };
  }
  throw new Error(
    `This account needs another sign-in step (${result.nextStep.signInStep}). ` +
      'Use the hosted sign-in page below, or ask an administrator to reset the password.',
  );
}

/** Second step for accounts created with a temporary password. */
export async function completeNewPassword(newPassword: string): Promise<void> {
  const result = await confirmSignIn({ challengeResponse: newPassword });
  if (!result.isSignedIn) {
    throw new Error(
      `The new password was not accepted (${result.nextStep.signInStep}). ` +
        'Use at least 12 characters with upper and lower case letters, a number and a symbol.',
    );
  }
}

export async function loginWithHostedUI(): Promise<void> {
  // No provider argument: with only a Cognito pool configured this redirects
  // to the hosted UI. The callback page finishes the exchange.
  await signInWithRedirect();
}

export function isOAuthCallback(): boolean {
  if (window.location.pathname !== '/callback') return false;
  const params = new URLSearchParams(window.location.search);
  return params.has('code') || params.has('error') || params.has('error_description');
}

/** Remove the single-use code from the address bar after the exchange. */
export function clearCallbackParams(): void {
  if (window.location.pathname === '/callback') {
    window.history.replaceState({}, document.title, '/');
  }
}

export async function logout(): Promise<void> {
  await signOut();
}
