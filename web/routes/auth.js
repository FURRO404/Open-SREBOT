// Sign-in (/auth/*) and the Turnstile check that opens /api/* for a browser.
const express = require('express');
const { config, log } = require('../lib/config');
const auth = require('../lib/auth');
const { getClientIp, requireSameOrigin, siteSessionStatus, sessionCookies, verifyTurnstileToken } = require('../lib/security');
const { resolveKnownPlayer } = require('../lib/upstream');

const router = express.Router();

router.get('/auth/me', (req, res) => {
    res.json(req.authUser ? auth.authUserResponse(req.authUser) : { signedIn: false });
});

router.post('/auth/login/start', requireSameOrigin, async (req, res) => {
    if (!req.body || req.body.acceptedTerms !== true) {
        return res.status(400).json({ error: 'You must accept the Terms of Service and Privacy Policy before signing in.' });
    }
    try {
        const session = await auth.createSignInSession();
        res.append('Set-Cookie', auth.buildPendingAuthCookie(String(session.session_id)));
        res.json({ authUrl: String(session.link_url), expiresAt: session.expires_at || null });
    } catch (err) {
        if (err instanceof auth.LlamazError && err.code === 'rate_limited') {
            log.warn('[AUTH] Sign-in create was rate limited:', err.message);
            return res.status(429).json({ error: 'A lot of people are signing in right now. Please try again in a moment.' });
        }
        // A bad key or an outage: the log says which, the visitor gets neither.
        log.error('[AUTH] Failed to create a sign-in session:', err.message);
        res.status(502).json({ error: 'Unable to start War Thunder sign in. Please try again later.' });
    }
});

// The browser calls this until the state is not `pending`. The session it
// asks about is the one in its own httpOnly cookie.
router.post('/auth/login/poll', requireSameOrigin, async (req, res) => {
    const sessionId = auth.readPendingAuthSessionId(req);
    if (!sessionId) return res.json({ state: 'idle' });

    let status;
    try {
        status = await auth.readSignInSession(sessionId);
    } catch (err) {
        if (err instanceof auth.LlamazError && err.code === 'not_found') {
            auth.clearPendingAuthCookie(res);
            return res.json({ state: 'expired' });
        }
        // The cookie stays: an outage must not abandon a sign-in. Its Max-Age
        // ends the wait if the outage outlasts the session.
        log.error('[AUTH] Failed to read a sign-in session:', err.message);
        return res.status(502).json({ error: 'Unable to check your War Thunder sign in. Please try again.' });
    }

    const state = String(status.status || '').toLowerCase();
    if (state === 'pending') return res.json({ state: 'pending' });

    auth.clearPendingAuthCookie(res);
    if (state !== 'complete') return res.json({ state: state === 'expired' ? 'expired' : 'failed' });

    const uid = Number(status.gaijin_user_id);
    if (!Number.isSafeInteger(uid) || uid <= 0) {
        log.error('[AUTH] Sign-in completed with an unusable user id:', status.gaijin_user_id);
        return res.json({ state: 'failed' });
    }

    // llamaz gives an id, no nick. A failed lookup must not block the login.
    const player = await resolveKnownPlayer(String(uid)).catch(() => ({ nick: String(uid) }));
    try {
        // Bound to this request's address, which getCurrentSession checks.
        const local = await auth.createLocalSession({
            uid: String(uid),
            nick: player.nick || String(uid),
            ip: getClientIp(req),
            linkSessionId: sessionId,
            userAgent: req.get('User-Agent') || '',
        });
        auth.setSessionCookie(res, local.token);
        res.json({ state: 'complete', ...auth.authUserResponse(local.row) });
    } catch (err) {
        log.error('[AUTH] Failed to persist a session:', err.message);
        res.status(502).json({ error: 'Unable to finish War Thunder sign in. Please try again later.' });
    }
});

// Abandon a sign-in, so a closed tab does not leave the page polling.
router.post('/auth/login/cancel', requireSameOrigin, (req, res) => {
    auth.clearPendingAuthCookie(res);
    res.json({ state: 'idle' });
});

router.post('/auth/logout', async (req, res) => {
    try {
        if (req.authUser?.uid) await auth.revokeSessionsForUid(req.authUser.uid);
        auth.clearSessionCookie(res);
        res.json({ ok: true });
    } catch (err) {
        log.error('[AUTH] Failed to log out:', err.message);
        res.status(500).json({ error: 'Unable to log out. Please try again.' });
    }
});

// ── Turnstile ───────────────────────────────────────────────────────────────

router.post('/api/turnstile/verify', async (req, res) => {
    if (!config.TURNSTILE_SECRET_KEY) return res.json({ success: true, skipped: true });
    const token = req.body?.token;
    if (!token) return res.status(400).json({ success: false, error: 'Missing token' });
    const result = await verifyTurnstileToken(token, getClientIp(req), { expectedAction: 'site-gate' });
    if (!result.success) return res.status(403).json({ success: false, error: result.error });
    res.setHeader('Set-Cookie', sessionCookies());
    res.json({ success: true });
});

// A valid Turnstile cookie renews a missing site session.
router.get('/api/turnstile/session', (req, res) => {
    const status = siteSessionStatus(req);
    if (status.canIssueSiteSession) res.setHeader('Set-Cookie', sessionCookies());
    res.json({ verified: status.verified || status.canIssueSiteSession });
});

module.exports = { router };
