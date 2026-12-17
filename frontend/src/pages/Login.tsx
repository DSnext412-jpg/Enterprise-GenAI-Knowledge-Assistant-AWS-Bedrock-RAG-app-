import { useState } from 'react';
import {
  completeNewPassword,
  currentUser,
  login,
  loginWithHostedUI,
  type SessionUser,
} from '../lib/auth';
import { hostedLoginEnabled } from '../config';

interface Props {
  onSignedIn: (user: SessionUser) => void;
}

export default function Login({ onSignedIn }: Props) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [changeRequired, setChangeRequired] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function finish() {
    const user = await currentUser();
    if (!user) throw new Error('Signed in but no session was found. Please try again.');
    onSignedIn(user);
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setError('');
    setBusy(true);
    try {
      const result = await login(username.trim(), password);
      if (result.status === 'new_password_required') {
        setChangeRequired(true);
        return;
      }
      await finish();
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Sign-in failed.';
      setError(message);
    } finally {
      setBusy(false);
    }
  }

  async function submitNewPassword(event: React.FormEvent) {
    event.preventDefault();
    setError('');
    if (newPassword !== confirmPassword) {
      setError('The two passwords do not match.');
      return;
    }
    setBusy(true);
    try {
      await completeNewPassword(newPassword);
      await finish();
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Could not set the new password.';
      setError(message);
    } finally {
      setBusy(false);
    }
  }

  async function hostedSignIn() {
    setError('');
    setBusy(true);
    try {
      await loginWithHostedUI();
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Could not open the hosted sign-in page.';
      setError(message);
      setBusy(false);
    }
  }

  return (
    <div className="center-screen">
      <div className="login-panel">
        <div className="login-copy">
          <span className="brand-mark large" aria-hidden="true">
            A
          </span>
          <h1>Atlas</h1>
          <p>
            Ask questions across company documentation. Every answer is grounded in retrieved passages, screened by
            guardrails, and cited.
          </p>
          <ul>
            <li>Hybrid retrieval with reciprocal rank fusion</li>
            <li>Automatic model routing by query complexity</li>
            <li>PII redaction, audit trail and quality scoring</li>
          </ul>
        </div>

        {changeRequired ? (
          <form className="card login-form" onSubmit={submitNewPassword}>
            <h2>Choose a new password</h2>
            <p className="muted small">
              This account was created with a temporary password. Set a permanent one to continue. Use at least 12
              characters with upper and lower case letters, a number and a symbol.
            </p>
            <label>
              New password
              <input
                type="password"
                autoComplete="new-password"
                value={newPassword}
                onChange={(event) => setNewPassword(event.target.value)}
                minLength={12}
                required
                autoFocus
              />
            </label>
            <label>
              Confirm new password
              <input
                type="password"
                autoComplete="new-password"
                value={confirmPassword}
                onChange={(event) => setConfirmPassword(event.target.value)}
                minLength={12}
                required
              />
            </label>

            {error && <p className="error-text">{error}</p>}

            <button type="submit" className="primary-button" disabled={busy}>
              {busy ? 'Saving...' : 'Set password and sign in'}
            </button>
          </form>
        ) : (
          <form className="card login-form" onSubmit={submit}>
            <h2>Sign in</h2>
            <label>
              Username or email
              <input
                autoFocus
                autoComplete="username"
                value={username}
                onChange={(event) => setUsername(event.target.value)}
                required
              />
            </label>
            <label>
              Password
              <input
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                required
              />
            </label>

            {error && <p className="error-text">{error}</p>}

            <button type="submit" className="primary-button" disabled={busy}>
              {busy ? 'Signing in...' : 'Sign in'}
            </button>

            {hostedLoginEnabled && (
              <button type="button" className="text-link" onClick={hostedSignIn} disabled={busy}>
                Use the hosted sign-in page instead
              </button>
            )}
            <p className="muted small">
              Accounts are created by an administrator. There is no self sign-up.
            </p>
          </form>
        )}
      </div>
    </div>
  );
}
