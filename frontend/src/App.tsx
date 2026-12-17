import { Navigate, Route, Routes } from 'react-router-dom';
import { useEffect, useState } from 'react';
import Admin from './pages/Admin';
import Chat from './pages/Chat';
import Login from './pages/Login';
import Layout from './components/Layout';
import SetupNotice from './components/SetupNotice';
import { clearCallbackParams, currentUser, isOAuthCallback, type SessionUser } from './lib/auth';
import { isConfigured } from './config';

/**
 * On the hosted-UI callback page Amplify exchanges the authorization code in
 * the background. Give it a moment before deciding the user is not signed in,
 * then drop the single-use code from the address bar.
 */
async function resolveUser(): Promise<SessionUser | null> {
  const callback = isOAuthCallback();
  const attempts = callback ? 4 : 1;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    const found = await currentUser();
    if (found) {
      clearCallbackParams();
      return found;
    }
    if (attempt < attempts - 1) {
      await new Promise((resolve) => setTimeout(resolve, 350));
    }
  }
  if (callback) clearCallbackParams();
  return null;
}

export default function App() {
  const [user, setUser] = useState<SessionUser | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    resolveUser()
      .then((found) => {
        if (!cancelled) setUser(found);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (!isConfigured) return <SetupNotice />;

  if (loading) {
    return (
      <div className="center-screen">
        <span className="spinner" aria-label="Loading" />
      </div>
    );
  }

  if (!user) return <Login onSignedIn={setUser} />;

  return (
    <Layout user={user} onSignOut={() => setUser(null)}>
      <Routes>
        <Route path="/" element={<Chat user={user} />} />
        <Route path="/admin" element={user.isAdmin ? <Admin /> : <Navigate to="/" replace />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </Layout>
  );
}
