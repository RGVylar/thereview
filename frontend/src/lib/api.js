import { browser } from '$app/environment';
import { goto } from '$app/navigation';
import { auth } from './auth.js';

const API_BASE = '';

/** @param {string} token */
function headers(token) {
	const h = { 'Content-Type': 'application/json' };
	if (token) h['Authorization'] = `Bearer ${token}`;
	return h;
}

/**
 * @param {string} path
 * @param {object} [options]
 * @param {string} [options.method]
 * @param {any} [options.body]
 * @param {string} [options.token]
 */
export async function api(path, { method = 'GET', body, token } = {}) {
	const res = await fetch(`${API_BASE}${path}`, {
		method,
		headers: headers(token),
		body: body ? JSON.stringify(body) : undefined
	});
	// Tokens last 24h and there is no refresh: once one expires every request
	// fails, including the navbar's invite-count poll every 15s. Drop the stale
	// session and send the user to the login page instead of failing silently.
	// Only when a token was sent: a 401 from /auth/login is a wrong password,
	// and must reach the login form as such.
	if (res.status === 401 && token) {
		auth.logout();
		if (browser && !location.pathname.startsWith('/login')) goto('/login');
		throw new Error('Tu sesión ha caducado. Vuelve a entrar.');
	}
	if (!res.ok) {
		const err = await res.json().catch(() => ({ detail: res.statusText }));
		throw new Error(err.detail || 'API error');
	}
	if (res.status === 204) return null;
	return res.json();
}
