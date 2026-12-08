(function () {
  var siteKey = window._turnstileSiteKey
  if (!siteKey) return

  var gateOverlay = document.getElementById('siteGateOverlay')
  var gateContainer = document.getElementById('turnstileContainer')
  var gateError = document.getElementById('siteGateError')
  var gateStatus = document.getElementById('siteGateStatus')
  var widgetId = null
  var msg = gateOverlay ? gateOverlay.dataset : {}

  function loadTurnstileScript(callback) {
    var script = document.querySelector('script[data-sre-turnstile]')
    if (script) {
      if (window.turnstile && typeof window.turnstile.render === 'function') {
        callback()
        return
      }
      script.addEventListener('load', function () { pollWidget(callback) })
      return
    }
    script = document.createElement('script')
    script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js'
    script.async = true
    script.defer = true
    script.dataset.sreTurnstile = 'true'
    script.onload = function () { pollWidget(callback) }
    document.head.appendChild(script)
  }

  function pollWidget(callback) {
    if (window.turnstile && typeof window.turnstile.render === 'function') {
      callback()
      return
    }
    setTimeout(function () { pollWidget(callback) }, 150)
  }

  function renderWidget() {
    if (!gateContainer || !window.turnstile) return
    widgetId = window.turnstile.render(gateContainer, {
      sitekey: siteKey,
      theme: 'dark',
      callback: handleVerify,
      'expired-callback': function () {
        setError(msg.expired)
      },
      'error-callback': function () {
        setError(msg.loadError)
      }
    })
  }

  function handleVerify(token) {
    if (!token) return
    gateStatus.textContent = msg.verifying
    gateError.classList.add('hidden')
    fetch('/api/turnstile/verify', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ token: token })
    })
      .then(function (r) { return r.ok ? r.json() : Promise.reject() })
      .then(function (data) {
        if (data.success) {
          window.location.reload()
        } else {
          setError(msg.verifyFailed)
          resetWidget()
        }
      })
      .catch(function () {
        setError(msg.networkError)
        resetWidget()
      })
  }

  function setError(msg) {
    gateError.textContent = msg
    gateError.classList.remove('hidden')
    gateStatus.textContent = ''
  }

  function resetWidget() {
    gateStatus.textContent = ''
    if (widgetId != null && window.turnstile && window.turnstile.reset) {
      try { window.turnstile.reset(widgetId) } catch (e) {}
    }
  }

  function showGate() {
    gateOverlay.classList.remove('hidden')
    document.body.style.overflow = 'hidden'
    if (!widgetId) {
      loadTurnstileScript(renderWidget)
    }
  }

  // Check session status on page load
  fetch('/api/turnstile/session', { headers: { Accept: 'application/json' } })
    .then(function (r) { return r.ok ? r.json() : { verified: false } })
    .then(function (data) {
      if (!data.verified) {
        showGate()
      }
    })
    .catch(function () {
      showGate()
    })

  // Allow manual re-trigger
  window.addEventListener('srebot:turnstile-required', function () {
    showGate()
  })
})()