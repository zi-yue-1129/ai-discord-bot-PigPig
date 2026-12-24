import { useEffect, useRef, useState, type JSX } from 'react';
import { useNavigate } from 'react-router-dom';
import { OAUTH_STATE_KEY } from '../lib/auth';

const API_BASE = (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? '';

/** Complete the browser's Discord authorization flow after checking its state. */
export default function AuthCallback(): JSX.Element {
  const navigate = useNavigate();
  const handled = useRef(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (handled.current) return;
    handled.current = true;

    const params = new URLSearchParams(window.location.search);
    const code = params.get('code');
    const state = params.get('state');
    const expectedState = localStorage.getItem(OAUTH_STATE_KEY);
    localStorage.removeItem(OAUTH_STATE_KEY);

    if (code && (!expectedState || state !== expectedState)) {
      setError('Login failed: this login was not started in this browser. Please try again.');
      setTimeout(() => navigate('/login', { replace: true }), 4000);
    } else if (code) {
      const redirectUri = `${window.location.origin}/callback`;
      // Use plain fetch without credentials to avoid CF bot-management cookie validation (403).
      // The exchange endpoint creates a new session and doesn't need existing cookies.
      fetch(`${API_BASE}/auth/discord/exchange`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code, redirect_uri: redirectUri, state }),
        signal: AbortSignal.timeout(40000),
      })
        .then(async (res) => {
          if (!res.ok) {
            const body = await res.json().catch(() => ({}));
            throw Object.assign(new Error(body.detail ?? res.statusText), { status: res.status });
          }
          return res.json();
        })
        .then((data) => {
          localStorage.setItem('access_token', data.access_token);
          localStorage.setItem('user', JSON.stringify(data.user));
          navigate('/admin', { replace: true });
        })
        .catch((err) => {
          const detail = (err as { message?: string }).message ?? 'Unknown error';
          const status = (err as { status?: number }).status ?? 'Network error';
          console.error('[AuthCallback] exchange failed', status, detail);
          setError(`Login failed (${status}): ${detail}`);
          setTimeout(() => navigate('/login', { replace: true }), 4000);
        });
    } else {
      const stored = localStorage.getItem('access_token');
      navigate(stored ? '/admin' : '/login', { replace: true });
    }
  }, [navigate]);

  if (error) {
    return (
      <div style={{
        minHeight: '100vh',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        background: 'var(--color-bg-primary)',
        flexDirection: 'column',
        gap: '1rem',
        color: 'white',
        padding: '2rem',
        textAlign: 'center',
      }}>
        <div style={{ fontSize: '3rem' }}>⚠️</div>
        <p style={{ color: '#f87171', fontWeight: 600 }}>{error}</p>
        <p style={{ opacity: 0.5, fontSize: '0.875rem' }}>Redirecting to login…</p>
      </div>
    );
  }

  return (
    <div style={{
      minHeight: '100vh',
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'center',
      background: 'var(--color-bg-primary)',
      flexDirection: 'column',
      gap: '1rem',
      color: 'white',
    }}>
      <div className="animate-pulse-glow" style={{ fontSize: '3rem' }}>🐷</div>
      <p style={{ opacity: 0.5, fontSize: '0.875rem' }}>Processing login…</p>
    </div>
  );
}
