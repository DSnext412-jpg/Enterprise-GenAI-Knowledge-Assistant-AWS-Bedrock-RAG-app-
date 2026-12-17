import { NavLink, useNavigate } from 'react-router-dom';
import type { ReactNode } from 'react';
import { logout, type SessionUser } from '../lib/auth';

interface Props {
  user: SessionUser;
  onSignOut: () => void;
  children: ReactNode;
}

export default function Layout({ user, onSignOut, children }: Props) {
  const navigate = useNavigate();

  async function handleSignOut() {
    await logout();
    onSignOut();
    navigate('/');
  }

  return (
    <div className="app-shell">
      <header className="app-header">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            A
          </span>
          <div>
            <h1>Atlas</h1>
            <p>Enterprise knowledge assistant</p>
          </div>
        </div>

        <nav className="main-nav">
          <NavLink to="/" end className={({ isActive }) => (isActive ? 'active' : '')}>
            Ask
          </NavLink>
          {user.isAdmin && (
            <NavLink to="/admin" className={({ isActive }) => (isActive ? 'active' : '')}>
              Governance
            </NavLink>
          )}
        </nav>

        <div className="account">
          <span className="account-email" title={user.username}>
            {user.email || user.username}
          </span>
          <span className={user.isAdmin ? 'badge badge-admin' : 'badge'}>{user.isAdmin ? 'admin' : 'employee'}</span>
          <button type="button" className="ghost-button" onClick={handleSignOut}>
            Sign out
          </button>
        </div>
      </header>

      <main className="app-main">{children}</main>
    </div>
  );
}
