(function() {
    var modal = document.getElementById('authModal');
    if (!modal) return;

    var loginButtons = Array.prototype.slice.call(document.querySelectorAll('[data-auth-login]'));
    var logoutButtons = Array.prototype.slice.call(document.querySelectorAll('[data-auth-logout]'));
    var playerLinks = Array.prototype.slice.call(document.querySelectorAll('[data-auth-player-link]'));
    var nickTargets = Array.prototype.slice.call(document.querySelectorAll('[data-auth-nick]'));
    var closeBtn = modal.querySelector('[data-auth-close]');
    var cancelBtn = modal.querySelector('[data-auth-cancel]');
    var continueBtn = modal.querySelector('[data-auth-continue]');
    var continueLabel = modal.querySelector('[data-auth-button-label]');
    var spinner = modal.querySelector('[data-auth-button-spinner]');
    var checkbox = modal.querySelector('[data-auth-terms-checkbox]');
    var agreement = modal.querySelector('[data-auth-agreement]');
    var waiting = modal.querySelector('[data-auth-waiting]');
    var errorBox = modal.querySelector('[data-auth-error]');
    var directLink = modal.querySelector('[data-auth-direct-link]');
    var modalMessage = modal.querySelector('[data-auth-modal-message]');

    var POLL_INTERVAL_MS = 2000;
    // Sessions last about 15 minutes; used only when the server sends no usable
    // expiresAt, so that a bad timestamp never means "poll forever".
    var FALLBACK_WINDOW_MS = 15 * 60 * 1000;
    var pollTimer = null;
    var pollGeneration = 0;
    var loginActive = false;

    function t(key, fallback) {
        if (typeof window.__t === 'function') {
            var val = window.__t(key);
            if (val && val !== key) return val;
        }
        return fallback || key;
    }

    function setHidden(el, hidden) {
        if (!el) return;
        el.classList.toggle('hidden', hidden);
        if (el === modal) {
            el.classList.toggle('flex', !hidden);
        }
    }

    function showError(message) {
        if (!errorBox) return;
        errorBox.textContent = message;
        setHidden(errorBox, false);
    }

    function clearError() {
        if (!errorBox) return;
        errorBox.textContent = '';
        setHidden(errorBox, true);
    }

    function setBusy(isBusy) {
        if (continueBtn) continueBtn.disabled = isBusy;
        if (spinner) setHidden(spinner, !isBusy);
    }

    function setAgreementState() {
        clearError();
        if (modalMessage) modalMessage.textContent = t('auth.modalDesc', 'Sign in with your War Thunder account.');
        if (agreement) setHidden(agreement, false);
        if (waiting) setHidden(waiting, true);
        if (directLink) {
            directLink.href = '#';
            setHidden(directLink, true);
        }
        if (continueLabel) continueLabel.textContent = t('auth.continue', 'Continue');
        setBusy(false);
        if (checkbox) checkbox.checked = false;
    }

    function setWaitingState(authUrl) {
        clearError();
        if (modalMessage) modalMessage.textContent = t('auth.waitingTitle', 'Waiting for authorization');
        if (agreement) setHidden(agreement, true);
        if (waiting) setHidden(waiting, false);
        if (directLink && authUrl) {
            directLink.href = authUrl;
            setHidden(directLink, false);
        }
        if (continueLabel) continueLabel.textContent = t('auth.waitingButton', 'Waiting');
        setBusy(true);
    }

    function openModal() {
        setAgreementState();
        setHidden(modal, false);
    }

    function closeModal() {
        abandonLogin();
        setHidden(modal, true);
        setBusy(false);
    }

    function stopPolling() {
        // Bumping the generation makes any request already in flight ignore its
        // own result, so a slow poll cannot resurrect a loop we just stopped.
        pollGeneration += 1;
        loginActive = false;
        if (pollTimer) {
            clearTimeout(pollTimer);
            pollTimer = null;
        }
    }

    function cancelPendingSession() {
        // The pending session id lives in an httpOnly cookie, so only the server
        // can drop it. Best effort: if this never lands the session just expires.
        try {
            fetch('/auth/login/cancel', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Accept': 'application/json' }
            }).catch(function(err) {
                console.warn('[AUTH] Unable to cancel sign in:', err);
            });
        } catch (err) {
            console.warn('[AUTH] Unable to cancel sign in:', err);
        }
    }

    function abandonLogin() {
        // Closing the modal on a finished or never-started login has nothing to
        // abandon, and must not fire a cancel that would clear a fresh session.
        if (!loginActive) return;
        stopPolling();
        cancelPendingSession();
    }

    function setSignedIn(user) {
        loginButtons.forEach(function(btn) { setHidden(btn, true); });
        logoutButtons.forEach(function(btn) { setHidden(btn, false); });
        playerLinks.forEach(function(link) {
            link.href = link.getAttribute('data-auth-href') || user.playerUrl || ('/players/' + encodeURIComponent(user.uid));
            setHidden(link, false);
        });
        nickTargets.forEach(function(target) {
            target.textContent = user.nick || user.uid || '';
        });
    }

    function setSignedOut() {
        loginButtons.forEach(function(btn) { setHidden(btn, false); });
        logoutButtons.forEach(function(btn) { setHidden(btn, true); });
        playerLinks.forEach(function(link) {
            link.href = '#';
            setHidden(link, true);
        });
        nickTargets.forEach(function(target) {
            target.textContent = '';
        });
    }

    async function readJson(response) {
        var text = await response.text();
        try {
            return text ? JSON.parse(text) : {};
        } catch {
            return { error: text };
        }
    }

    async function refreshAuthState() {
        try {
            var response = await fetch('/auth/me', {
                method: 'GET',
                credentials: 'same-origin',
                cache: 'no-cache',
                headers: { 'Accept': 'application/json' }
            });
            if (!response.ok) return;
            var data = await response.json();
            if (data && data.signedIn) setSignedIn(data);
            else setSignedOut();
        } catch (err) {
            console.warn('[AUTH] Unable to refresh auth state:', err);
        }
    }

    function failLogin(message) {
        stopPolling();
        setBusy(false);
        if (continueLabel) continueLabel.textContent = t('auth.retry', 'Retry');
        showError(message || t('auth.authFailed', 'Authorization failed.'));
    }

    function deadlineFrom(expiresAt) {
        var parsed = expiresAt ? Date.parse(expiresAt) : NaN;
        if (isNaN(parsed)) return Date.now() + FALLBACK_WINDOW_MS;
        return parsed;
    }

    function schedulePoll(generation, deadline) {
        // Chained timeout rather than an interval: a slow response must delay the
        // next poll, never let a second one stack up behind it.
        pollTimer = setTimeout(function() {
            pollTimer = null;
            pollLogin(generation, deadline);
        }, POLL_INTERVAL_MS);
    }

    async function requestLoginState() {
        var response = await fetch('/auth/login/poll', {
            method: 'POST',
            credentials: 'same-origin',
            cache: 'no-cache',
            headers: { 'Accept': 'application/json' }
        });
        var data = await readJson(response);
        if (!response.ok) {
            throw new Error(data.error || ('poll returned ' + response.status));
        }
        return data || {};
    }

    async function pollLogin(generation, deadline) {
        if (generation !== pollGeneration) return;
        if (Date.now() >= deadline) {
            failLogin(t('auth.expired', 'The sign-in link expired. Please try again.'));
            return;
        }

        var data;
        try {
            data = await requestLoginState();
        } catch (err) {
            // A 502 or a dropped connection is transient - an upstream blip must
            // not strand someone mid sign-in, so only the deadline ends this loop.
            console.warn('[AUTH] Sign-in poll failed, retrying:', err);
            if (generation === pollGeneration) schedulePoll(generation, deadline);
            return;
        }
        if (generation !== pollGeneration) return;

        if (data.state === 'complete') {
            stopPolling();
            setSignedIn(data);
            closeModal();
            // A page can ask to come back to itself after sign-in.
            window.location.href = document.body.getAttribute('data-auth-return') || '/';
            return;
        }
        if (data.state === 'expired') {
            failLogin(t('auth.expired', 'The sign-in link expired. Please try again.'));
            return;
        }
        if (data.state === 'failed') {
            failLogin(t('auth.authFailed', 'Authorization failed.'));
            return;
        }
        if (data.state === 'idle') {
            // The pending session is gone, so there is nothing left to wait for.
            // Back to the agreement so the user can start a fresh one.
            stopPolling();
            setAgreementState();
            showError(t('auth.sessionLost', 'The sign-in session is no longer active. Please start again.'));
            return;
        }
        // 'pending', or anything we do not recognise: keep waiting.
        schedulePoll(generation, deadline);
    }

    async function startLogin() {
        if (!checkbox || !checkbox.checked) {
            showError(t('auth.mustAgree', 'Please confirm you have read and agree to the Terms & Privacy Policy.'));
            return;
        }

        // Never leave a previous loop running alongside this one.
        stopPolling();
        var generation = pollGeneration;
        // Marked in progress before the request goes out, so closing the modal
        // mid-start is noticed below rather than starting a loop on a closed modal.
        loginActive = true;

        var authWindow = window.open('about:blank', '_blank');
        setWaitingState('');

        var startData;
        try {
            var startResponse = await fetch('/auth/login/start', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Accept': 'application/json',
                    'Content-Type': 'application/json'
                },
                body: JSON.stringify({ acceptedTerms: true })
            });
            startData = await readJson(startResponse);
            if (!startResponse.ok) {
                // 400 and 429 carry a specific reason - show that, not the generic line.
                throw new Error(startData.error || t('auth.startFailed', 'Unable to start sign in.'));
            }
        } catch (err) {
            if (authWindow && !authWindow.closed) authWindow.close();
            failLogin(err.message || t('auth.startFailed', 'Unable to start sign in.'));
            return;
        }

        if (generation !== pollGeneration) {
            // The modal was closed while the start request was in flight, so a
            // session now exists that nobody is waiting on. Cancel it here rather
            // than on close: the cookie was not set yet when the modal was shut.
            if (authWindow && !authWindow.closed) authWindow.close();
            cancelPendingSession();
            return;
        }

        setWaitingState(startData.authUrl);
        if (authWindow && !authWindow.closed) {
            authWindow.opener = null;
            authWindow.location.href = startData.authUrl;
        } else if (directLink) {
            showError(t('auth.popupBlocked', 'Your browser blocked the sign-in tab. Open the authorization link below.'));
        }

        schedulePoll(generation, deadlineFrom(startData.expiresAt));
    }

    async function logout() {
        logoutButtons.forEach(function(btn) { btn.disabled = true; });
        try {
            await fetch('/auth/logout', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Accept': 'application/json' }
            });
        } catch (err) {
            console.warn('[AUTH] Logout failed:', err);
        } finally {
            logoutButtons.forEach(function(btn) { btn.disabled = false; });
            setSignedOut();
            window.location.href = '/';
        }
    }

    loginButtons.forEach(function(btn) {
        btn.addEventListener('click', openModal);
    });
    logoutButtons.forEach(function(btn) {
        btn.addEventListener('click', logout);
    });
    if (continueBtn) continueBtn.addEventListener('click', startLogin);
    if (closeBtn) closeBtn.addEventListener('click', closeModal);
    if (cancelBtn) cancelBtn.addEventListener('click', closeModal);
    if (checkbox) checkbox.addEventListener('change', clearError);
    modal.addEventListener('click', function(event) {
        if (event.target === modal) closeModal();
    });
    document.addEventListener('keydown', function(event) {
        if (event.key === 'Escape' && !modal.classList.contains('hidden')) closeModal();
    });

    window.addEventListener('pagehide', function() {
        // A tab closed mid sign-in would otherwise leave the session pending for
        // its full lifetime; a beacon still goes out while the page is unloading.
        if (!loginActive) return;
        if (navigator.sendBeacon) navigator.sendBeacon('/auth/login/cancel');
    });

    document.addEventListener('visibilitychange', function() {
        if (document.visibilityState === 'visible') refreshAuthState();
    });
    window.addEventListener('focus', refreshAuthState);

    refreshAuthState();
})();
