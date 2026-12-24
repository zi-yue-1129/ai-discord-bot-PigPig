/** Discord OAuth2 helpers */

const API_BASE = (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? '';

// localStorage, not sessionStorage: on phones Discord may return in a different tab.
export const OAUTH_STATE_KEY = 'oauth_state';

/** Start a Discord login and remember the server's one-time state in this browser. */
export async function loginWithDiscord(): Promise<void> {
  const origin = window.location.origin;
  const res = await fetch(`${API_BASE}/auth/discord/authorize-url?origin=${encodeURIComponent(origin)}`, {
    signal: AbortSignal.timeout(10000),
    cache: 'no-store',
  });
  if (!res.ok) throw new Error(`Discord login could not start (${res.status})`);
  const { url } = await res.json() as { url: string };
  const target = new URL(url);
  const state = target.searchParams.get('state');
  if (!state) throw new Error('Discord login did not provide an OAuth state');
  // AuthCallback checks this state before sending it back to the API.
  localStorage.setItem(OAUTH_STATE_KEY, state);
  window.location.href = target.toString();
}

export function logout(): void {
  fetch(`${API_BASE}/auth/logout`, { method: 'POST', credentials: 'include' }).catch(() => {});
  localStorage.removeItem('access_token');
  localStorage.removeItem('user');
  window.location.href = '/login';
}

export interface User {
  id: string;
  username: string;
  avatar: string;
  role: 'owner' | 'admin' | 'user';
  guild_ids: string[];
  admin_guild_ids?: string[];
}

export function getStoredUser(): User | null {
  const raw = localStorage.getItem('user');
  if (!raw) return null;
  try {
    return JSON.parse(raw) as User;
  } catch {
    return null;
  }
}

export function getAvatarUrl(user: User): string {
  if (!user.avatar) return `https://cdn.discordapp.com/embed/avatars/${parseInt(user.id) % 5}.png`;
  return `https://cdn.discordapp.com/avatars/${user.id}/${user.avatar}.png`;
}
