/*
 * EzziBook shared browser helpers.
 * Plain JavaScript, no build step: all pages load this file from /static/app.js.
 */
(function () {
  'use strict';

  var TOKEN_KEY = 'ezzibook_token';
  var ROLE_KEY = 'ezzibook_role';
  var PHONE_KEY = 'ezzibook_phone';
  var NAME_KEY = 'ezzibook_full_name';

  var memorySession = { token: '', role: '', phone: '', full_name: '' };

  function storageGet(key) {
    try {
      var value = localStorage.getItem(key);
      if (value !== null && value !== undefined) return value;
    } catch (error) {
      /* WhatsApp/mobile WebViews may block storage; fall back to memory. */
    }
    return memorySession[key] || '';
  }

  function storageSet(key, value) {
    memorySession[key] = value || '';
    try {
      localStorage.setItem(key, value || '');
    } catch (error) {
      /* Keep the in-memory session so the flow still works on this page. */
    }
  }

  function storageRemove(key) {
    memorySession[key] = '';
    try {
      localStorage.removeItem(key);
      sessionStorage.removeItem(key);
    } catch (error) {
      /* Ignore storage cleanup failures. */
    }
  }

  function getToken() {
    return storageGet(TOKEN_KEY);
  }

  function session() {
    return {
      token: getToken(),
      role: storageGet(ROLE_KEY),
      phone: storageGet(PHONE_KEY),
      full_name: storageGet(NAME_KEY),
    };
  }

  function saveSession(token, role, phone, fullName) {
    storageSet(TOKEN_KEY, token || '');
    storageSet(ROLE_KEY, role || '');
    storageSet(PHONE_KEY, phone || '');
    storageSet(NAME_KEY, fullName || '');
  }

  function clearSession() {
    [TOKEN_KEY, ROLE_KEY, PHONE_KEY, NAME_KEY].forEach(function (key) {
      storageRemove(key);
    });
  }

  var PROTECTED_PORTALS = {
    '/owner': ['owner', 'staff'],
    '/admin': ['admin'],
  };

  function portalAuthIsValid(pathname) {
    var allowedRoles = PROTECTED_PORTALS[pathname];
    if (!allowedRoles) return true;
    var token = storageGet(TOKEN_KEY);
    var role = storageGet(ROLE_KEY);
    return Boolean(token) && allowedRoles.indexOf(role) !== -1;
  }

  /* pageshow fires on normal loads and on bfcache restores (event.persisted),
   * so a Back/Forward navigation re-checks auth against the restored DOM. */
  function guardProtectedPortal() {
    if (portalAuthIsValid(window.location.pathname)) return;
    if (window.__ezbPortalGuardFired) return;
    window.__ezbPortalGuardFired = true;
    document.documentElement.style.visibility = 'hidden';
    window.location.replace(
      '/login?next=' + encodeURIComponent(window.location.pathname)
    );
  }

  window.addEventListener('pageshow', guardProtectedPortal);

  function logout() {
    clearSession();
    window.location.replace('/login');
  }

  function maskPhone(phone) {
    var value = String(phone || '');
    return value.length > 7 ? value.slice(0, 3) + '•••••' + value.slice(-4) : value;
  }

  function identityLabel(current) {
    var s = current || session();
    return s.full_name || maskPhone(s.phone || '');
  }

  function renderIdentityPill() {
    var current = session();
    var label = current.token ? identityLabel(current) : '';
    document.querySelectorAll('[data-ezb-identity]').forEach(function (node) {
      node.textContent = label;
      node.title = label;
      node.classList.toggle('hidden', !label);
    });
  }

  async function syncIdentity() {
    renderIdentityPill();
    if (!getToken()) {
      return session();
    }
    try {
      var me = await api('/auth/me');
      if (me) {
        var cached = session();
        storageSet(PHONE_KEY, me.phone || cached.phone || '');
        storageSet(ROLE_KEY, me.role || cached.role || '');
        storageSet(NAME_KEY, me.full_name || cached.full_name || '');
        renderIdentityPill();
      }
    } catch (error) {
      // api() clears an expired token; drop the stale identity with it.
      // Keep the cached identity on network errors, where the token survives.
      if (!getToken()) renderIdentityPill();
    }
    return session();
  }

  /* FastAPI 422 responses carry a list of validation errors in `detail`. */
  function formatApiError(detail) {
    if (Array.isArray(detail)) {
      return detail.map(function (item) {
        if (item && typeof item === 'object' && typeof item.msg === 'string') {
          return item.msg.replace(/^Value error,\s*/, '');
        }
        return typeof item === 'string' ? item : JSON.stringify(item);
      }).filter(Boolean).join('; ');
    }
    if (detail && typeof detail === 'object') {
      return JSON.stringify(detail);
    }
    return String(detail);
  }

  async function api(path, options) {
    var opts = options || {};
    var method = String(opts.method || 'GET').toUpperCase();
    var headers = Object.assign({}, opts.headers || {});
    if (!headers['Content-Type']) {
      headers['Content-Type'] = 'application/json';
    }
    /* Read-only signed links set `auth: false` so a stale local token can never
     * block a zero-login pass view with a redirect to /login. */
    var token = opts.auth === false ? null : getToken();
    if (token && !headers.Authorization) {
      headers.Authorization = 'Bearer ' + token;
    }

    var response = await fetch(path, Object.assign({}, opts, { headers: headers }));
    var data = null;
    try {
      data = await response.json();
    } catch (error) {
      data = null;
    }
    if (!response.ok) {
      var detail = data && data.detail !== undefined
        ? data.detail
        : 'Request failed (' + response.status + ')';
      var message = formatApiError(detail);
      if (response.status === 404) {
        message = message + ' [' + method + ' ' + path + ']';
        console.error('[EZB.api] 404 Not Found:', method, path, data);
      }
      /* An authenticated request with an expired token must not leave a stale
       * shell behind. Clear the cached identity; only protected pages bounce
       * to /login. Public booking pages stay put and continue in guest mode. */
      if (
        response.status === 401 &&
        token &&
        headers.Authorization &&
        opts.authRedirect !== false
      ) {
        clearSession();
        var pathname = window.location.pathname;
        var onPublicBookingPage = pathname === '/book' || pathname.indexOf('/book/') === 0;
        if (!onPublicBookingPage && pathname !== '/login') {
          var returnTo = pathname + window.location.search;
          window.location.replace('/login?next=' + encodeURIComponent(returnTo));
        }
      }
      var error = new Error(message);
      error.status = response.status;
      error.detail = detail;
      error.path = path;
      error.method = method;
      throw error;
    }
    return data;
  }

  /* Raw-body upload helper (image bytes, no JSON content-type). */
  async function apiUpload(path, body, contentType, method) {
    var headers = {};
    var token = getToken();
    if (token) headers.Authorization = 'Bearer ' + token;
    if (contentType) headers['Content-Type'] = contentType;
    var response = await fetch(path, {
      method: method || 'POST',
      headers: headers,
      body: body,
    });
    var data = null;
    try {
      data = await response.json();
    } catch (error) {
      data = null;
    }
    if (!response.ok) {
      var detail = data && data.detail !== undefined ? data.detail : 'Upload failed (' + response.status + ')';
      var error = new Error(formatApiError(detail));
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (char) {
      return {
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
      }[char];
    });
  }

  var COUNTRY_CODES = [
    { code: '+91', label: 'India (+91)' },
    { code: '+971', label: 'UAE (+971)' },
    { code: '+1', label: 'US / Canada (+1)' },
    { code: '+44', label: 'UK (+44)' },
    { code: '+65', label: 'Singapore (+65)' },
    { code: '+61', label: 'Australia (+61)' },
    { code: '+49', label: 'Germany (+49)' },
    { code: '+81', label: 'Japan (+81)' },
    { code: '+', label: 'Other (+)' },
  ];

  function phoneDigits(value) {
    return String(value == null ? '' : value).replace(/\D/g, '');
  }

  /* wa.me deep link for a customer; text is encoded exactly like encodeURIComponent. */
  function waMeLink(phone, message) {
    var digits = phoneDigits(phone);
    if (!digits) return '';
    return 'https://wa.me/' + digits + '?text=' + encodeURIComponent(message || '');
  }

  /* Follow-up launch URLs: WhatsApp Web on desktop, the app scheme on mobile. */
  function followupWhatsAppUrls(phone, message) {
    var digits = phoneDigits(phone);
    if (digits.length === 10) digits = '91' + digits;
    var text = encodeURIComponent(message || '');
    return {
      digits: digits,
      web: 'https://web.whatsapp.com/send?phone=' + digits + '&text=' + text,
      app: 'whatsapp://send?phone=' + digits + '&text=' + text,
    };
  }

  /* One reusable WhatsApp Web tab on desktop; hand off to the app on mobile. */
  function openFollowupWhatsApp(phone, message) {
    var urls = followupWhatsAppUrls(phone, message);
    if (!urls.digits) return false;
    if (/Android|iPhone|iPad/i.test(navigator.userAgent)) {
      window.location.href = urls.app;
      return true;
    }
    return !!window.open(urls.web, 'ezzibook_wa');
  }

  function istTime(value) {
    if (!value) return '';
    var parsed = new Date(value);
    if (isNaN(parsed.getTime())) return '';
    return parsed.toLocaleTimeString('en-IN', {
      timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: true,
    });
  }

  function matchCountryCode(digits) {
    var codes = COUNTRY_CODES
      .filter(function (item) { return item.code !== '+'; })
      .map(function (item) { return item.code.slice(1); })
      .sort(function (a, b) { return b.length - a.length; });
    for (var i = 0; i < codes.length; i += 1) {
      if (digits.indexOf(codes[i]) === 0) {
        return '+' + codes[i];
      }
    }
    return '+';
  }

  /* Split a stored E.164 (or legacy local) number into dropdown + input values. */
  function parsePhone(value) {
    var raw = String(value == null ? '' : value).trim();
    var digits = phoneDigits(raw);
    if (!digits) {
      return { code: '+91', number: '' };
    }
    if (raw.charAt(0) === '+') {
      var code = matchCountryCode(digits);
      if (code === '+') {
        return { code: '+', number: digits };
      }
      return { code: code, number: digits.slice(code.length - 1) };
    }
    if (digits.length === 12 && digits.indexOf('91') === 0) {
      return { code: '+91', number: digits.slice(2) };
    }
    if (digits.length === 11 && digits.charAt(0) === '0') {
      return { code: '+91', number: digits.slice(1) };
    }
    return { code: '+91', number: digits.charAt(0) === '0' ? digits.slice(1) : digits };
  }

  var phoneMountCounter = 0;

  /* Mount a country-code select beside a numeric phone input on any page. */
  function mountPhoneInput(host, options) {
    if (!host) {
      return null;
    }
    var opts = options || {};
    var id = opts.id || 'ezb-phone-' + (phoneMountCounter += 1);
    var parsed = parsePhone(opts.initial || '');

    host.innerHTML = [
      '<label for="' + id + '-number" class="block text-sm font-medium">' + esc(opts.label || 'Phone number') + '</label>',
      '<div class="mt-1 flex gap-2">',
      '  <select id="' + id + '-code" aria-label="Country code" class="w-[86px] flex-[0_0_86px] shrink-0 rounded-xl border border-slate-300 bg-white px-2 py-2.5 text-sm outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100">',
      COUNTRY_CODES.map(function (item) {
        return '<option value="' + item.code + '" title="' + esc(item.label) + '">' + esc(item.code) + '</option>';
      }).join(''),
      '  </select>',
      '  <input id="' + id + '-number" type="tel" inputmode="numeric" autocomplete="tel-national" placeholder="' + esc(opts.placeholder || '98765 43210') + '" class="min-w-0 flex-1 rounded-xl border border-slate-300 px-3 py-2.5 text-sm outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100">',
      '</div>',
    ].join('');

    var codeSelect = host.querySelector('select');
    var numberInput = host.querySelector('input');
    codeSelect.value = parsed.code;
    numberInput.value = parsed.number;

    function getE164() {
      var digits = phoneDigits(numberInput.value);
      if (!digits) {
        return '';
      }
      if (digits.charAt(0) === '0') {
        digits = digits.slice(1);
      }
      var code = codeSelect.value;
      if (code === '+') {
        return '+' + digits;
      }
      var codeDigits = code.slice(1);
      if (digits.indexOf(codeDigits) === 0 && digits.length > codeDigits.length) {
        digits = digits.slice(codeDigits.length);
      }
      return code + digits;
    }

    function setE164(value) {
      var next = parsePhone(value);
      codeSelect.value = next.code;
      numberInput.value = next.number;
    }

    function notify() {
      if (typeof opts.onChange === 'function') {
        opts.onChange(getE164());
      }
    }

    codeSelect.addEventListener('change', notify);
    numberInput.addEventListener('input', notify);

    return {
      getE164: getE164,
      setE164: setE164,
      focus: function () { numberInput.focus(); },
      elements: { select: codeSelect, input: numberInput },
    };
  }

  /* Prices are stored as integer paise everywhere; always display them in ₹. */
  function money(paise) {
    return '₹' + (Number(paise || 0) / 100).toFixed(2);
  }

  /* Whole-rupee prices (no paise) mirror the backend's format_rupees() helper. */
  function wholeRupees(paise) {
    return '₹' + Math.floor(Number(paise || 0) / 100);
  }

  /* Industry-neutral unit noun for a venue object or a category string, so the
   * booking page reads "Doctor / Room", "Court / Turf", "Unit", etc. instead of
   * a hardcoded sports-only "Court" label. */
  function unitNounForVenue(venueOrCategory) {
    var parts = [];
    if (venueOrCategory && typeof venueOrCategory === 'object') {
      parts.push(venueOrCategory.venue_type);
      parts.push(venueOrCategory.business_category);
      parts.push(venueOrCategory.category);
      parts.push(venueOrCategory.name);
      (Array.isArray(venueOrCategory.categories) ? venueOrCategory.categories : [])
        .forEach(function (value) { parts.push(value); });
      (Array.isArray(venueOrCategory.facilities) ? venueOrCategory.facilities : [])
        .forEach(function (facility) {
          if (facility && typeof facility === 'object') {
            parts.push(facility.category);
            parts.push(facility.sport_or_category);
            parts.push(facility.name);
          }
        });
    } else {
      parts.push(venueOrCategory);
    }
    var text = parts
      .filter(function (value) { return value != null; })
      .map(function (value) { return String(value); })
      .join(' ')
      .toLowerCase();
    var has = function (words) {
      return words.some(function (word) { return text.indexOf(word) !== -1; });
    };
    if (has(['clinic', 'dental', 'medical', 'healthcare', 'doctor', 'hospital'])) {
      return { singular: 'Doctor / Room', plural: 'Doctors / Rooms' };
    }
    if (has(['salon', 'spa', 'grooming', 'wellness', 'hair', 'beauty', 'barber'])) {
      return { singular: 'Chair / Specialist', plural: 'Chairs / Specialists' };
    }
    if (has(['studio', 'gaming', 'coaching', 'coworking', 'cowork', 'fitness', 'gym', 'yoga'])) {
      return { singular: 'Station / Room', plural: 'Stations / Rooms' };
    }
    if (has(['sport', 'turf', 'badminton', 'tennis', 'cricket', 'court'])) {
      return { singular: 'Court / Turf', plural: 'Courts / Turfs' };
    }
    return { singular: 'Unit', plural: 'Units' };
  }

  /* One payment label for the booking page, ticket page and owner dashboard. */
  function paymentLabel(booking) {
    var value = booking || {};
    var method = String(value.payment_method || '').toUpperCase();
    var paymentStatus = String(value.payment_status || '').toUpperCase();
    if (method === 'PAY_AT_VENUE') {
      return paymentStatus === 'PAID' ? 'PAID' : 'PAY AT VENUE';
    }
    if (method === 'ONLINE' && paymentStatus === 'PENDING') {
      return 'UNPAID (ONLINE)';
    }
    if (String(value.status || '').toUpperCase() === 'PAYMENT_CLAIMED') {
      return 'PAYMENT CLAIMED';
    }
    if (method === 'UPI' && paymentStatus === 'PENDING') {
      return 'UPI CLAIMED';
    }
    if (method === 'RAZORPAY' && paymentStatus === 'PAID') {
      return 'PAID';
    }
    return paymentStatus || 'PENDING';
  }

  function timeShort(value) {
    return String(value || '').slice(0, 5);
  }

  function toast(message, kind) {
    var box = document.getElementById('ezb-toast');
    if (!box) {
      box = document.createElement('div');
      box.id = 'ezb-toast';
      box.className = 'fixed bottom-4 left-4 right-auto z-[90] w-[min(22rem,calc(100vw-2.5rem))] space-y-2';
      document.body.appendChild(box);
    }
    var item = document.createElement('div');
    item.className =
      'rounded-xl px-4 py-3 text-sm font-medium text-white shadow-lg ' +
      (kind === 'success' ? 'bg-emerald-600' : 'bg-rose-600');
    item.textContent = message;
    box.appendChild(item);
    setTimeout(function () {
      item.remove();
    }, 4200);
  }

  /* Live dashboard controls: persistent sound preference and full-screen modal detection. */
  var SOUND_KEY = 'ezzibook_sound_enabled';
  var POLL_INTERVAL_MS = 15000;

  function soundEnabled() {
    return localStorage.getItem(SOUND_KEY) !== 'off';
  }

  function setSoundEnabled(enabled) {
    localStorage.setItem(SOUND_KEY, enabled ? 'on' : 'off');
  }

  function isEditingField() {
    var active = document.activeElement;
    if (!active || active === document.body) return false;
    var tag = String(active.tagName || '').toUpperCase();
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || active.isContentEditable === true;
  }

  function isModalOpen() {
    var overlays = document.querySelectorAll('[role="dialog"], [data-modal], div.fixed.inset-0');
    for (var i = 0; i < overlays.length; i += 1) {
      var overlay = overlays[i];
      if (overlay.classList.contains('hidden')) continue;
      if (overlay.getAttribute('aria-hidden') === 'true') continue;
      var style = window.getComputedStyle(overlay);
      if (style.display === 'none' || style.visibility === 'hidden') continue;
      if (style.pointerEvents === 'none' || style.opacity === '0') continue;
      var rect = overlay.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) return true;
    }
    return false;
  }

  function shouldSkipAutoRefresh() {
    return document.visibilityState !== 'visible' || isEditingField() || isModalOpen();
  }

  /* Poll while the tab is visible; never interrupt active typing or an open modal. */
  function startPolling(options) {
    var opts = options || {};
    var intervalMs = Number(opts.intervalMs) > 0 ? Number(opts.intervalMs) : POLL_INTERVAL_MS;
    var refresh = typeof opts.refresh === 'function' ? opts.refresh : null;
    var shouldSkip = typeof opts.shouldSkip === 'function' ? opts.shouldSkip : shouldSkipAutoRefresh;
    if (!refresh) return function () {};
    var busy = false;
    var timer = window.setInterval(function () {
      if (busy || shouldSkip()) return;
      busy = true;
      Promise.resolve()
        .then(refresh)
        .catch(function (error) { console.warn('[EZB.poll] refresh failed:', error); })
        .then(function () { busy = false; });
    }, intervalMs);
    return function stopPolling() { window.clearInterval(timer); };
  }

  /* One AudioContext is reused so the two-tone chime can be unlocked by a click. */
  var audioContext = null;

  function getAudioContext() {
    var ContextClass = window.AudioContext || window.webkitAudioContext;
    if (!ContextClass) return null;
    if (!audioContext || audioContext.state === 'closed') {
      try {
        audioContext = new ContextClass();
      } catch (error) {
        return null;
      }
    }
    return audioContext;
  }

  function unlockAudio() {
    var ctx = getAudioContext();
    if (ctx && ctx.state === 'suspended') {
      var resumed = ctx.resume();
      if (resumed && typeof resumed.catch === 'function') resumed.catch(function () {});
    }
    return ctx;
  }

  function playNewBookingChime() {
    if (!soundEnabled()) return;
    var ctx = unlockAudio();
    if (!ctx) return;
    try {
      var tones = [
        { frequency: 784.0, offset: 0, duration: 0.16 },    // G5
        { frequency: 1046.5, offset: 0.14, duration: 0.24 }, // C6
      ];
      var start = ctx.currentTime + 0.02;
      tones.forEach(function (tone) {
        var oscillator = ctx.createOscillator();
        var gain = ctx.createGain();
        oscillator.type = 'sine';
        oscillator.frequency.setValueAtTime(tone.frequency, start + tone.offset);
        gain.gain.setValueAtTime(0.0001, start + tone.offset);
        gain.gain.exponentialRampToValueAtTime(0.16, start + tone.offset + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, start + tone.offset + tone.duration);
        oscillator.connect(gain);
        gain.connect(ctx.destination);
        oscillator.start(start + tone.offset);
        oscillator.stop(start + tone.offset + tone.duration + 0.02);
      });
    } catch (error) {
      // Sound is a best-effort enhancement; never fail a refresh because of it.
    }
  }

  /* Dismissible green banner for newly arrived bookings. */
  function bookingAlert(message) {
    var box = document.getElementById('ezb-booking-alerts');
    if (!box) {
      box = document.createElement('div');
      box.id = 'ezb-booking-alerts';
      box.className = 'fixed left-1/2 top-20 z-[95] w-[min(30rem,calc(100vw-2rem))] -translate-x-1/2 space-y-2';
      document.body.appendChild(box);
    }
    var item = document.createElement('div');
    item.className = 'flex items-start justify-between gap-3 rounded-xl border border-emerald-200 bg-emerald-600 px-4 py-3 text-sm font-semibold text-white shadow-lg';
    var label = document.createElement('span');
    label.textContent = message;
    var dismiss = document.createElement('button');
    dismiss.type = 'button';
    dismiss.setAttribute('aria-label', 'Dismiss alert');
    dismiss.className = 'shrink-0 rounded-lg px-2 font-bold text-white/90 hover:bg-white/20';
    dismiss.textContent = '✕';
    dismiss.addEventListener('click', function () { item.remove(); });
    item.appendChild(label);
    item.appendChild(dismiss);
    box.appendChild(item);
    window.setTimeout(function () { item.remove(); }, 12000);
    return item;
  }

  /* Only same-origin, single-slash paths can be used as a post-login target. */
  function safeNextPath(value) {
    var next = String(value || '');
    if (!next || next.charAt(0) !== '/' || next.charAt(1) === '/') return '';
    if (next.indexOf('\\') !== -1 || next.indexOf('/login') === 0) return '';
    return next;
  }

  function nextAllowedForRole(role, next) {
    var normalized = String(role || '').toLowerCase();
    if (normalized === 'admin') return next === '/admin' || next.indexOf('/admin/') === 0;
    if (normalized === 'owner' || normalized === 'staff') {
      return next === '/owner' || next.indexOf('/owner/') === 0;
    }
    return next === '/' || next.indexOf('/book/') === 0 ||
      next.indexOf('/ticket/') === 0 || next === '/my-bookings' ||
      next.indexOf('/?') === 0 || next.indexOf('/availability-grid') === 0;
  }

  /* Called from login.html and from the shared auth modal: /auth/me is the
   * authority on role so Super Admin upgrades and staff accounts route right. */
  async function postLoginRedirect(fallbackRole) {
    var role = String(fallbackRole || '').toLowerCase();
    if (getToken()) {
      try {
        var me = await api('/auth/me');
        if (me && me.role) role = String(me.role).toLowerCase();
      } catch (error) {
        // A cached role is still usable when /auth/me is briefly unavailable.
      }
    }
    var params = new URLSearchParams(location.search);
    var requested = safeNextPath(params.get('next'));
    var partnerIntent = params.get('intent') === 'partner' || requested === '/owner';
    if (requested && nextAllowedForRole(role, requested)) {
      location.replace(requested);
      return;
    }
    if (role === 'admin') location.replace('/admin');
    else if (role === 'owner' || role === 'staff' || partnerIntent) location.replace('/owner');
    else location.replace('/');
  }

  function defaultRedirect(role) {
    return postLoginRedirect(role);
  }

  /* OTP + password login modal, shared by the landing page and booking page. */
  function openAuthModal(options) {
    var opts = options || {};
    var lockedRole = opts.roleLocked || null;
    var initialPhone = opts.initialPhone || '';

    var existing = document.getElementById('ezb-auth-modal');
    if (existing) {
      existing.remove();
    }

    var overlay = document.createElement('div');
    overlay.id = 'ezb-auth-modal';
    overlay.className =
      'fixed inset-0 z-[70] flex items-center justify-center overflow-y-auto bg-slate-950/70 p-4 backdrop-blur-sm';
    overlay.innerHTML = [
      '<div class="my-auto w-full max-w-md rounded-3xl bg-white p-6 text-slate-900 shadow-2xl sm:p-8">',
      '  <div class="flex items-start justify-between gap-4">',
      '    <div>',
      '      <p class="text-xs font-bold uppercase tracking-widest text-indigo-600">Secure access</p>',
      '      <h2 class="mt-1 text-2xl font-bold">Login / Register</h2>',
      '    </div>',
      '    <button type="button" data-close aria-label="Close" class="rounded-full p-2 text-slate-400 hover:bg-slate-100 hover:text-slate-700">✕</button>',
      '  </div>',
      '  <div class="mt-5 grid grid-cols-2 gap-1 rounded-xl bg-slate-100 p-1 text-sm font-semibold">',
      '    <button type="button" data-tab="otp" class="rounded-lg bg-white px-3 py-2 text-indigo-700 shadow-sm">New User (OTP)</button>',
      '    <button type="button" data-tab="password" class="rounded-lg px-3 py-2 text-slate-500">Password Login</button>',
      '  </div>',
      '  <p id="ezb-auth-error" class="mt-4 hidden rounded-xl bg-rose-50 px-3 py-2 text-sm text-rose-700"></p>',
      '  <div data-panel="otp" class="mt-5">',
      '    <form id="ezb-otp-request-form" class="space-y-4">',
      '      <div data-phone-mount="otp"></div>',
      lockedRole
        ? '      <div class="rounded-xl bg-indigo-50 px-3 py-2 text-sm text-indigo-700">Logging in as <strong>' + (lockedRole === 'owner' ? 'Owner / Staff' : 'Customer') + '</strong></div>'
        : [
            '      <fieldset>',
            '        <legend class="text-sm font-medium">I am a</legend>',
            '        <div class="mt-2 grid grid-cols-2 gap-3">',
            '          <label class="flex cursor-pointer items-center gap-2 rounded-xl border border-slate-200 px-3 py-2.5 text-sm"><input type="radio" name="ezb-role" value="owner" class="accent-indigo-600"> Owner / Staff</label>',
            '          <label class="flex cursor-pointer items-center gap-2 rounded-xl border border-slate-200 px-3 py-2.5 text-sm"><input type="radio" name="ezb-role" value="user" checked class="accent-indigo-600"> Customer</label>',
            '        </div>',
            '      </fieldset>',
          ].join(''),
      '      <p class="text-xs leading-snug text-slate-500">By continuing you agree to our <a href="/terms" target="_blank" rel="noopener" class="font-semibold text-indigo-600 underline">Terms</a> and Privacy Policy (v1.0). OTP login and booking updates only.</p>',
      '      <label id="ezb-owner-terms-wrap" class="hidden items-start gap-2 text-sm text-slate-600">',
      '        <input id="ezb-owner-terms" type="checkbox" class="mt-0.5 h-4 w-4 accent-indigo-600">',
      '        <span>I have read and agree to the <a href="/terms" target="_blank" rel="noopener" class="font-semibold text-indigo-600 underline">Venue Owner Merchant Terms</a> and Customer Booking &amp; Cancellation Terms.</span>',
      '      </label>',
      '      <button type="submit" class="w-full rounded-xl bg-indigo-600 px-4 py-3 font-semibold text-white hover:bg-indigo-700">Send OTP</button>',
      '    </form>',
      '    <div id="ezb-otp-verify-section" class="hidden space-y-4">',
      '      <div id="ezb-dev-otp" class="hidden rounded-xl border border-amber-300 bg-amber-50 px-3 py-2 text-sm font-semibold text-amber-800"></div>',
      '      <div>',
      '        <label for="ezb-otp-code" class="block text-sm font-medium">Enter 6-digit OTP</label>',
      '        <input id="ezb-otp-code" type="text" inputmode="numeric" maxlength="6" placeholder="123456" class="mt-1 w-full rounded-xl border border-slate-300 px-3 py-2.5 tracking-widest outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100">',
      '      </div>',
      '      <button type="button" data-verify class="w-full rounded-xl bg-indigo-600 px-4 py-3 font-semibold text-white hover:bg-indigo-700">Verify &amp; Continue</button>',
      '      <button type="button" data-back class="w-full rounded-xl px-4 py-2 text-sm font-medium text-slate-500 hover:bg-slate-100">← Back</button>',
      '    </div>',
      '    <div id="ezb-password-setup-section" class="hidden space-y-4">',
      '      <p class="text-sm text-slate-600">One last step — set a password and your name.</p>',
      '      <div>',
      '        <label for="ezb-setup-password" class="block text-sm font-medium">Password (min 6 characters)</label>',
      '        <input id="ezb-setup-password" type="password" minlength="6" class="mt-1 w-full rounded-xl border border-slate-300 px-3 py-2.5 outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100">',
      '      </div>',
      '      <div>',
      '        <label for="ezb-setup-name" class="block text-sm font-medium">Full name</label>',
      '        <input id="ezb-setup-name" type="text" class="mt-1 w-full rounded-xl border border-slate-300 px-3 py-2.5 outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100">',
      '      </div>',
      '      <button type="button" data-setup class="w-full rounded-xl bg-indigo-600 px-4 py-3 font-semibold text-white hover:bg-indigo-700">Save &amp; Continue</button>',
      '    </div>',
      '  </div>',
      '  <form id="ezb-password-login-form" class="mt-5 hidden space-y-4">',
      '    <div data-phone-mount="login"></div>',
      '    <div>',
      '      <label for="ezb-login-password" class="block text-sm font-medium">Password</label>',
      '      <input id="ezb-login-password" type="password" required class="mt-1 w-full rounded-xl border border-slate-300 px-3 py-2.5 outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100">',
      '    </div>',
      '    <div class="flex items-center justify-between gap-3">',
      '      <button type="submit" class="rounded-xl bg-slate-900 px-5 py-3 font-semibold text-white hover:bg-slate-800">Login</button>',
      '      <button type="button" data-forgot class="text-sm font-semibold text-indigo-600 hover:underline">Forgot Password?</button>',
      '    </div>',
      '  </form>',
      '  <div id="ezb-reset-section" class="mt-5 hidden space-y-4">',
      '    <div class="rounded-xl bg-indigo-50 px-3 py-2 text-sm text-indigo-700">Reset your password with an OTP sent to your phone.</div>',
      '    <form id="ezb-reset-request-form" class="space-y-4">',
      '      <div data-phone-mount="reset"></div>',
      '      <button type="submit" class="w-full rounded-xl bg-indigo-600 px-4 py-3 font-semibold text-white hover:bg-indigo-700">Send Reset OTP</button>',
      '      <button type="button" data-reset-back class="w-full rounded-xl px-4 py-2 text-sm font-medium text-slate-500 hover:bg-slate-100">← Back to Password Login</button>',
      '    </form>',
      '    <div id="ezb-reset-verify-section" class="hidden space-y-4">',
      '      <div id="ezb-reset-dev-otp" class="hidden rounded-xl border border-amber-300 bg-amber-50 px-3 py-2 text-sm font-semibold text-amber-800"></div>',
      '      <div>',
      '        <label for="ezb-reset-code" class="block text-sm font-medium">6-digit reset OTP</label>',
      '        <input id="ezb-reset-code" type="text" inputmode="numeric" maxlength="6" placeholder="123456" class="mt-1 w-full rounded-xl border border-slate-300 px-3 py-2.5 tracking-widest outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100">',
      '      </div>',
      '      <div>',
      '        <label for="ezb-reset-password" class="block text-sm font-medium">New password (min 6 characters)</label>',
      '        <input id="ezb-reset-password" type="password" minlength="6" class="mt-1 w-full rounded-xl border border-slate-300 px-3 py-2.5 outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100">',
      '      </div>',
      '      <button type="button" data-reset-submit class="w-full rounded-xl bg-indigo-600 px-4 py-3 font-semibold text-white hover:bg-indigo-700">Reset &amp; Login</button>',
      '      <button type="button" data-reset-verify-back class="w-full rounded-xl px-4 py-2 text-sm font-medium text-slate-500 hover:bg-slate-100">← Back</button>',
      '    </div>',
      '  </div>',
      '  <p class="mt-5 text-center text-xs text-slate-400">Your data stays yours. Delete your account any time.</p>',
      '</div>',
    ].join('');

    document.body.appendChild(overlay);

    var q = function (selector) {
      return overlay.querySelector(selector);
    };
    var errorBox = q('#ezb-auth-error');
    var otpPanel = q('[data-panel="otp"]');
    var passwordPanel = q('#ezb-password-login-form');
    var resetSection = q('#ezb-reset-section');
    var resetRequestForm = q('#ezb-reset-request-form');
    var resetVerifySection = q('#ezb-reset-verify-section');
    var requestForm = q('#ezb-otp-request-form');
    var verifySection = q('#ezb-otp-verify-section');
    var setupSection = q('#ezb-password-setup-section');
    var devBanner = q('#ezb-dev-otp');
    var codeInput = q('#ezb-otp-code');
    var ownerTermsWrap = q('#ezb-owner-terms-wrap');
    var ownerTermsInput = q('#ezb-owner-terms');

    var phoneFields = {
      otp: mountPhoneInput(q('[data-phone-mount="otp"]'), {
        id: 'ezb-otp-phone',
        initial: initialPhone,
        onChange: function (value) { handlePhoneInput('otp', value); },
      }),
      login: mountPhoneInput(q('[data-phone-mount="login"]'), {
        id: 'ezb-login-phone',
        initial: initialPhone,
        onChange: function (value) { handlePhoneInput('login', value); },
      }),
      reset: mountPhoneInput(q('[data-phone-mount="reset"]'), {
        id: 'ezb-reset-phone',
        initial: initialPhone,
        onChange: function (value) { handlePhoneInput('reset', value); },
      }),
    };

    var ctx = { phone: phoneFields.otp.getE164(), role: lockedRole || 'user', token: '' };
    var phoneCheckTimer = null;
    var lastCheckedPhone = '';
    var phoneCheckPending = false;

    function handlePhoneInput(source, value) {
      ctx.phone = value;
      Object.keys(phoneFields).forEach(function (key) {
        if (key !== source) {
          phoneFields[key].setE164(value);
        }
      });
      if (source === 'otp') {
        if (phoneCheckTimer) clearTimeout(phoneCheckTimer);
        if (!value) {
          lastCheckedPhone = '';
          return;
        }
        phoneCheckTimer = setTimeout(function () {
          checkRegisteredPhone(value);
        }, 600);
      }
    }

    function showNotice(message, tone) {
      errorBox.textContent = message;
      errorBox.className = 'mt-4 rounded-xl px-3 py-2 text-sm ' +
        (tone === 'error' ? 'bg-rose-50 text-rose-700' : 'bg-indigo-50 text-indigo-700');
    }

    function showError(message) {
      showNotice(message, 'error');
    }

    function showInfo(message) {
      showNotice(message, 'info');
    }

    function clearError() {
      errorBox.textContent = '';
      errorBox.className = 'mt-4 hidden rounded-xl px-3 py-2 text-sm';
    }

    function switchTab(tab) {
      var showOtp = tab === 'otp';
      resetSection.classList.add('hidden');
      resetRequestForm.classList.remove('hidden');
      resetVerifySection.classList.add('hidden');
      otpPanel.classList.toggle('hidden', !showOtp);
      passwordPanel.classList.toggle('hidden', showOtp);
      overlay.querySelectorAll('[data-tab]').forEach(function (button) {
        var active = button.getAttribute('data-tab') === (showOtp ? 'otp' : 'password');
        button.className = active
          ? 'rounded-lg bg-white px-3 py-2 text-indigo-700 shadow-sm'
          : 'rounded-lg px-3 py-2 text-slate-500';
      });
      clearError();
    }

    function switchToPasswordForRegistered(phone) {
      phoneFields.login.setE164(phone);
      switchTab('password');
      showInfo('Welcome back! Enter your password to continue.');
      q('#ezb-login-password').focus();
    }

    async function checkRegisteredPhone(phone) {
      if (!phone || phoneCheckPending || phone === lastCheckedPhone) return;
      if (otpPanel.classList.contains('hidden')) return;
      lastCheckedPhone = phone;
      phoneCheckPending = true;
      try {
        var status = await api('/auth/phone-status', {
          method: 'POST',
          body: JSON.stringify({ phone: phone }),
        });
        if (status && status.has_password && phoneFields.otp.getE164() === phone) {
          switchToPasswordForRegistered(phone);
        }
      } catch (error) {
        // Best-effort while typing; the OTP request still handles 409.
      } finally {
        phoneCheckPending = false;
      }
    }

    function close() {
      overlay.remove();
    }

    async function finish(token, role, phone) {
      saveSession(token, role, phone);
      try {
        await api('/users/consent', {
          method: 'POST',
          body: JSON.stringify({ privacy_policy_version: 'v1.0' }),
        });
      } catch (error) {
        // Privacy notice is passive; never block a self-initiated booking on it.
      }
      close();
      if (typeof opts.onSuccess === 'function') {
        opts.onSuccess(session());
      } else {
        defaultRedirect(role);
      }
    }

    overlay.querySelectorAll('[data-close]').forEach(function (button) {
      button.addEventListener('click', close);
    });
    overlay.addEventListener('click', function (event) {
      if (event.target === overlay) {
        close();
      }
    });

    overlay.querySelectorAll('[data-tab]').forEach(function (button) {
      button.addEventListener('click', function () {
        switchTab(button.getAttribute('data-tab'));
      });
    });

    function syncOwnerTerms() {
      var checkedRadio = overlay.querySelector('input[name="ezb-role"]:checked');
      var isOwner = lockedRole === 'owner' || (checkedRadio && checkedRadio.value === 'owner');
      ownerTermsWrap.classList.toggle('hidden', !isOwner);
      ownerTermsWrap.classList.toggle('flex', !!isOwner);
    }
    overlay.querySelectorAll('input[name="ezb-role"]').forEach(function (radio) {
      radio.addEventListener('change', syncOwnerTerms);
    });
    syncOwnerTerms();

    phoneFields.otp.elements.input.addEventListener('blur', function () {
      if (phoneCheckTimer) clearTimeout(phoneCheckTimer);
      checkRegisteredPhone(phoneFields.otp.getE164());
    });

    requestForm.addEventListener('submit', async function (event) {
      event.preventDefault();
      clearError();
      var phone = phoneFields.otp.getE164();
      var roleChecked = overlay.querySelector('input[name="ezb-role"]:checked');
      var role = lockedRole || (roleChecked && roleChecked.value) || 'user';
      if (!phone) {
        showError('Enter your phone number.');
        return;
      }
      if (role === 'owner' && !ownerTermsInput.checked) {
        showError('Please accept the Venue Owner Merchant Terms to register as an owner.');
        return;
      }
      try {
        ctx.phone = phone;
        ctx.role = role;
        var result = await api('/auth/otp/request', {
          method: 'POST',
          body: JSON.stringify({ phone: phone, role: role }),
        });
        if (result && result.otp) {
          devBanner.textContent = 'Dev OTP: ' + result.otp;
          devBanner.classList.remove('hidden');
        } else {
          devBanner.classList.add('hidden');
        }
        requestForm.classList.add('hidden');
        verifySection.classList.remove('hidden');
        codeInput.focus();
      } catch (error) {
        if (error.status === 409) {
          switchToPasswordForRegistered(phone);
          return;
        }
        showError(error.message);
      }
    });

    q('[data-back]').addEventListener('click', function () {
      clearError();
      verifySection.classList.add('hidden');
      setupSection.classList.add('hidden');
      requestForm.classList.remove('hidden');
    });

    q('[data-verify]').addEventListener('click', async function () {
      clearError();
      var code = codeInput.value.trim();
      if (!code) {
        showError('Enter the OTP.');
        return;
      }
      try {
        var result = await api('/auth/otp/verify', {
          method: 'POST',
          body: JSON.stringify({ phone: ctx.phone, code: code }),
        });
        ctx.role = result.role || ctx.role;
        if (result.requires_password_setup) {
          ctx.token = result.access_token;
          verifySection.classList.add('hidden');
          setupSection.classList.remove('hidden');
          q('#ezb-setup-password').focus();
          return;
        }
        await finish(result.access_token, ctx.role, ctx.phone);
      } catch (error) {
        showError(error.message);
      }
    });

    q('[data-setup]').addEventListener('click', async function () {
      clearError();
      try {
        await api('/auth/set-password', {
          method: 'POST',
          headers: { Authorization: 'Bearer ' + ctx.token },
          body: JSON.stringify({
            password: q('#ezb-setup-password').value,
            full_name: q('#ezb-setup-name').value.trim() || null,
          }),
        });
        await finish(ctx.token, ctx.role, ctx.phone);
      } catch (error) {
        showError(error.message);
      }
    });

    passwordPanel.addEventListener('submit', async function (event) {
      event.preventDefault();
      clearError();
      var phone = phoneFields.login.getE164();
      if (!phone) {
        showError('Enter your phone number.');
        return;
      }
      try {
        var result = await api('/auth/login', {
          method: 'POST',
          body: JSON.stringify({ phone: phone, password: q('#ezb-login-password').value }),
        });
        await finish(result.access_token, result.role, phone);
      } catch (error) {
        showError(error.message);
      }
    });

    q('[data-forgot]').addEventListener('click', function () {
      clearError();
      passwordPanel.classList.add('hidden');
      resetSection.classList.remove('hidden');
      resetRequestForm.classList.remove('hidden');
      resetVerifySection.classList.add('hidden');
      phoneFields.reset.setE164(phoneFields.login.getE164() || ctx.phone);
      phoneFields.reset.focus();
    });

    q('[data-reset-back]').addEventListener('click', function () {
      clearError();
      resetSection.classList.add('hidden');
      passwordPanel.classList.remove('hidden');
      phoneFields.login.focus();
    });

    q('[data-reset-verify-back]').addEventListener('click', function () {
      clearError();
      resetVerifySection.classList.add('hidden');
      resetRequestForm.classList.remove('hidden');
      phoneFields.reset.focus();
    });

    resetRequestForm.addEventListener('submit', async function (event) {
      event.preventDefault();
      clearError();
      var phone = phoneFields.reset.getE164();
      if (!phone) {
        showError('Enter your phone number.');
        return;
      }
      try {
        ctx.phone = phone;
        var result = await api('/auth/otp/request', {
          method: 'POST',
          body: JSON.stringify({ phone: phone, purpose: 'reset_password' }),
        });
        if (result && result.otp) {
          q('#ezb-reset-dev-otp').textContent = 'Dev OTP: ' + result.otp;
          q('#ezb-reset-dev-otp').classList.remove('hidden');
        } else {
          q('#ezb-reset-dev-otp').classList.add('hidden');
        }
        resetRequestForm.classList.add('hidden');
        resetVerifySection.classList.remove('hidden');
        q('#ezb-reset-code').focus();
      } catch (error) {
        showError(error.message);
      }
    });

    q('[data-reset-submit]').addEventListener('click', async function () {
      clearError();
      var code = q('#ezb-reset-code').value.trim();
      var newPassword = q('#ezb-reset-password').value;
      if (!code) {
        showError('Enter the reset OTP.');
        return;
      }
      if (newPassword.length < 6) {
        showError('New password must be at least 6 characters.');
        return;
      }
      try {
        var result = await api('/auth/reset-password', {
          method: 'POST',
          body: JSON.stringify({ phone: ctx.phone, code: code, new_password: newPassword }),
        });
        await finish(result.access_token, result.role, ctx.phone);
      } catch (error) {
        showError(error.message);
      }
    });

    phoneFields.otp.focus();
    return overlay;
  }

  function openRescheduleModal(booking, options) {
    var opts = options || {};
    var overlay = document.createElement('div');
    overlay.className = 'fixed inset-0 z-[75] hidden items-center justify-center bg-slate-900/50 p-4';
    overlay.innerHTML =
      '<div class="flex max-h-[85vh] w-full max-w-md flex-col overflow-hidden rounded-2xl bg-white text-slate-900 shadow-xl">' +
        '<div class="shrink-0 border-b border-slate-200 bg-slate-50 px-5 py-4">' +
          '<div class="flex items-start justify-between gap-3">' +
            '<div>' +
              '<h3 class="text-lg font-bold">Reschedule Booking</h3>' +
              '<p class="mt-0.5 text-xs text-slate-500">Same facility. We reuse the mobile number from this booking.</p>' +
            '</div>' +
            '<button data-reschedule-cancel type="button" aria-label="Close reschedule" class="rounded-full p-1.5 text-xl leading-none text-slate-400 hover:bg-slate-200 hover:text-slate-700">&times;</button>' +
          '</div>' +
          '<label class="mt-3 block text-xs font-semibold uppercase tracking-wide text-slate-500" for="ezb-reschedule-date">Date</label>' +
          '<input id="ezb-reschedule-date" type="date" class="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm">' +
        '</div>' +
        '<div class="px-5 pt-4">' +
          '<div id="ezb-reschedule-slots" class="grid grid-cols-2 gap-2" style="max-height: 52vh; overflow-y: auto;"></div>' +
        '</div>' +
        '<div id="ezb-reschedule-pay" class="mx-5 mb-4 mt-3 hidden space-y-2 rounded-xl bg-amber-50 p-3">' +
          '<p class="text-xs text-amber-800">Pay the price difference to confirm the new slot.</p>' +
          '<button data-topup-pay type="button" class="w-full rounded-lg bg-emerald-600 px-3 py-2 text-sm font-semibold text-white">Pay Difference (Mock Confirm)</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(overlay);
    overlay.classList.remove('hidden');
    overlay.classList.add('flex');
    var dateInput = overlay.querySelector('#ezb-reschedule-date');
    var slotsBox = overlay.querySelector('#ezb-reschedule-slots');
    var payBox = overlay.querySelector('#ezb-reschedule-pay');
    var topupOrderId = null;
    dateInput.value = booking.slot_date || '';
    function close() { overlay.remove(); }
    function done() {
      close();
      toast('Booking rescheduled.', 'success');
      if (typeof opts.onSuccess === 'function') opts.onSuccess(session());
    }
    async function loadSlots() {
      if (!dateInput.value) return;
      slotsBox.innerHTML = '<p class="col-span-full text-xs text-slate-500">Loading slots…</p>';
      try {
        var slots = await api('/facilities/' + booking.facility_id + '/slots?slot_date=' + encodeURIComponent(dateInput.value));
        var optionsHtml = (slots || []).filter(function (slot) {
          return slot.id !== booking.slot_id && slot.status === 'available' && !slot.is_passed;
        }).map(function (slot) {
          var unitName = slot.facility_name || booking.facility_name || 'Unit';
          var label = timeShort(slot.start_time) + ' • ' + unitName;
          return '<button data-slot-id="' + slot.id + '" type="button" class="rounded-lg border border-indigo-200 bg-indigo-50 px-2 py-2 text-left text-[11px] font-semibold leading-tight text-indigo-700 hover:bg-indigo-100">' + esc(label) + '</button>';
        }).join('');
        slotsBox.innerHTML = optionsHtml || '<p class="col-span-full text-xs text-slate-500">No available slots on this date.</p>';
      } catch (error) {
        slotsBox.innerHTML = '<p class="col-span-full text-xs text-rose-600">' + esc(error.message) + '</p>';
      }
    }
    dateInput.addEventListener('change', loadSlots);
    overlay.querySelector('[data-reschedule-cancel]').addEventListener('click', close);
    overlay.addEventListener('click', function (event) { if (event.target === overlay) close(); });
    slotsBox.addEventListener('click', async function (event) {
      var button = event.target.closest('[data-slot-id]');
      if (!button) return;
      var slotLabel = (button.textContent || '').trim();
      var reconfirm = window.confirm('Reschedule this booking to ' + (dateInput.value || 'the selected date') + ' at ' + slotLabel + '?\n\nRefunds or top-ups, if any, will be handled after this change.');
      if (!reconfirm) return;
      button.disabled = true;
      try {
        var result = await api('/bookings/' + encodeURIComponent(booking.booking_code) + '/reschedule', {
          method: 'POST',
          body: JSON.stringify({ slot_id: Number(button.dataset.slotId) }),
        });
        if (result.topup_gateway_order_id) {
          topupOrderId = result.topup_gateway_order_id;
          payBox.classList.remove('hidden');
          toast('Pay the difference to confirm the new slot.', 'success');
        } else {
          done();
        }
      } catch (error) {
        toast(error.message);
        button.disabled = false;
      }
    });
    overlay.querySelector('[data-topup-pay]').addEventListener('click', async function () {
      if (!topupOrderId) return;
      try {
        await api('/payments/mock-confirm/' + encodeURIComponent(topupOrderId), { method: 'POST' });
        done();
      } catch (error) {
        toast(error.message);
      }
    });
    loadSlots();
    return overlay;
  }

  async function updateProfileName(fullName) {
    return api('/api/v1/auth/me', {
      method: 'POST',
      body: JSON.stringify({ full_name: fullName }),
    });
  }

  function openPhoneChangeRequestModal(options) {
    var opts = options || {};
    var current = session() || {};
    var currentPhone = String(opts.currentPhone || current.phone || '').trim();
    var overlay = document.createElement('div');
    overlay.className = 'fixed inset-0 z-[70] hidden items-center justify-center bg-slate-900/40 p-4';
    overlay.innerHTML =
      '<div class="w-full max-w-md rounded-2xl bg-white p-5 shadow-xl space-y-3 text-slate-900">' +
        '<h3 class="text-lg font-bold">Request Phone Number Change</h3>' +
        '<p class="text-xs text-slate-500">Submit a request for Super Admin review. Your login phone number will not change until it is verified and approved by Super Admin.</p>' +
        '<div class="rounded-xl border border-slate-200 bg-slate-50 p-3">' +
          '<p class="text-[11px] font-bold uppercase tracking-wide text-slate-500">Current account phone (saved)</p>' +
          '<p class="mt-1 text-sm font-semibold text-slate-800">' + esc(currentPhone || '—') + '</p>' +
        '</div>' +
        '<div data-phone-mount="new-phone"></div>' +
        '<label class="block text-xs font-semibold uppercase tracking-wide text-slate-500" for="ezb-phone-change-reason">Reason (optional)</label>' +
        '<textarea id="ezb-phone-change-reason" maxlength="300" rows="2" class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm" placeholder="Why do you need this change?"></textarea>' +
        '<div class="rounded-xl border border-amber-200 bg-amber-50 p-3 space-y-2">' +
          '<p class="text-xs font-semibold text-amber-900">Important security confirmation</p>' +
          '<p class="text-[11px] leading-snug text-amber-800">Phone number change is only possible while the old/current number is active and working. If the old/current number is not active/working, the change is not possible for owner verification/security.</p>' +
          '<label class="flex items-start gap-2 text-xs text-amber-900">' +
            '<input id="ezb-phone-change-confirm" type="checkbox" class="mt-0.5 h-4 w-4 accent-amber-600">' +
            '<span>I confirm my current/old phone number is active and working. I understand this request is for Super Admin review and my login phone number will not be changed automatically.</span>' +
          '</label>' +
        '</div>' +
        '<div class="flex justify-end gap-2 pt-1">' +
          '<button data-phone-cancel type="button" class="rounded-lg border border-slate-300 px-3 py-2 text-sm font-semibold text-slate-600">Cancel</button>' +
          '<button data-phone-submit type="button" class="rounded-lg bg-amber-600 px-3 py-2 text-sm font-semibold text-white disabled:opacity-50" disabled>Submit Request</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(overlay);
    overlay.classList.remove('hidden');
    overlay.classList.add('flex');
    overlay.style.display = 'flex';

    var phoneField = mountPhoneInput(overlay.querySelector('[data-phone-mount="new-phone"]'), {
      id: 'ezb-new-phone',
      label: 'New phone number (requested)',
      placeholder: '98765 43210',
    });
    var confirmBox = overlay.querySelector('#ezb-phone-change-confirm');
    var submitBtn = overlay.querySelector('[data-phone-submit]');
    var reasonInput = overlay.querySelector('#ezb-phone-change-reason');

    function close() { overlay.remove(); }
    function syncSubmit() {
      var nextPhone = phoneField.getE164();
      var digits = phoneDigits(nextPhone);
      var sameAsCurrent = phoneDigits(currentPhone) && digits === phoneDigits(currentPhone);
      submitBtn.disabled = !(confirmBox.checked && digits.length >= 8 && !sameAsCurrent);
    }

    confirmBox.addEventListener('change', syncSubmit);
    if (phoneField.elements.input) phoneField.elements.input.addEventListener('input', syncSubmit);
    if (phoneField.elements.select) phoneField.elements.select.addEventListener('change', syncSubmit);
    syncSubmit();
    overlay.querySelector('[data-phone-cancel]').addEventListener('click', close);
    overlay.addEventListener('click', function (event) { if (event.target === overlay) close(); });

    submitBtn.addEventListener('click', async function () {
      var newPhone = phoneField.getE164();
      var newDigits = phoneDigits(newPhone);
      if (!confirmBox.checked) {
        toast('Please confirm the disclaimer before submitting.');
        return;
      }
      if (newDigits.length < 8) {
        toast('Enter the new phone number you want to request.');
        return;
      }
      if (phoneDigits(currentPhone) && newDigits === phoneDigits(currentPhone)) {
        toast('New phone number must be different from the current number.');
        return;
      }
      if (!opts.venueId) {
        toast('Create/select a venue first so the request can be sent for Super Admin review.');
        return;
      }
      submitBtn.disabled = true;
      try {
        var reason = (reasonInput.value || '').trim();
        var message = [
          'Phone number change request (owner account).',
          'Current/old phone (active & working): ' + (currentPhone || '—'),
          'Requested new phone: ' + newPhone,
          'Owner confirmed old/current number is active and working: YES',
          'Security note: Change is only possible while old/current number is active and working; otherwise not possible for owner verification/security.',
          reason ? ('Reason: ' + reason) : 'Reason: Not provided',
          'Requested from: Owner portal Profile & Settings'
        ].join('\n');
        await api('/api/v1/owner/support-tickets', {
          method: 'POST',
          body: JSON.stringify({
            venue_id: Number(opts.venueId),
            subject: 'Phone number change request',
            message: message,
          }),
        });
        close();
        toast('Phone number change request submitted for Super Admin review.', 'success');
        if (typeof opts.onSuccess === 'function') opts.onSuccess({ requested_phone: newPhone });
      } catch (error) {
        toast(error.message);
        syncSubmit();
      }
    });

    if (typeof phoneField.focus === 'function') phoneField.focus();
    return overlay;
  }

  function openEditNameModal(options) {
    var opts = options || {};
    var current = session();
    var overlay = document.createElement('div');
    overlay.className = 'fixed inset-0 z-[70] hidden items-center justify-center bg-slate-900/40 p-4';
    overlay.innerHTML =
      '<div class="w-full max-w-sm rounded-2xl bg-white p-5 shadow-xl space-y-3">' +
        '<h3 class="text-lg font-bold">Edit Name</h3>' +
        '<label class="block text-xs font-semibold uppercase tracking-wide text-slate-500" for="ezb-edit-name">Display name</label>' +
        '<input id="ezb-edit-name" maxlength="100" style="color: #0f172a; background: #ffffff;" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900" placeholder="Your name" value="' + esc(current.full_name || '') + '">' +
        '<div class="flex justify-end gap-2 pt-1">' +
          '<button data-name-cancel type="button" class="rounded-lg border border-slate-300 px-3 py-2 text-sm font-semibold text-slate-600">Cancel</button>' +
          '<button data-name-save type="button" class="rounded-lg bg-indigo-600 px-3 py-2 text-sm font-semibold text-white">Save</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(overlay);
    overlay.classList.remove('hidden');
    overlay.classList.add('flex');
    var input = overlay.querySelector('#ezb-edit-name');
    function close() {
      overlay.remove();
    }
    overlay.querySelector('[data-name-cancel]').addEventListener('click', close);
    overlay.addEventListener('click', function (event) {
      if (event.target === overlay) close();
    });
    overlay.querySelector('[data-name-save]').addEventListener('click', async function () {
      var newName = input.value.trim() || null;
      try {
        var me = (await updateProfileName(newName)) || {};
        var latest = session();
        var savedName = newName || me.full_name || me.name || '';
        saveSession(
          latest.token || current.token,
          me.role || latest.role || current.role,
          me.phone || latest.phone || current.phone,
          savedName
        );
        renderIdentityPill();
        close();
        toast('Name updated.', 'success');
        if (typeof opts.onSuccess === 'function') opts.onSuccess(session());
      } catch (error) {
        toast(error.message);
      }
    });
    input.focus();
    input.select();
    return overlay;
  }

  function _isPaidBooking(booking) {
    var amount = Number(booking && (booking.amount_paise != null ? booking.amount_paise : booking.price_paise) || 0);
    var ps = String((booking && (booking.payment_status || booking.status)) || '').toUpperCase();
    return amount > 0 && ['PAID','REFUND_DUE','PARTIAL_REFUND_DUE','REFUNDED','REFUND_DISPUTED','PAYMENT_CLAIMED'].indexOf(ps) >= 0;
  }

  function openCancelBookingModal(booking, options) {
    var opts = options || {};
    var paid = _isPaidBooking(booking);
    var defaultUpi = String((booking && (booking.customer_refund_upi || session().phone)) || '').trim();
    var overlay = document.createElement('div');
    overlay.className = 'fixed inset-0 z-[75] hidden items-center justify-center bg-slate-900/50 p-4';
    overlay.innerHTML =
      '<div class="w-full max-w-md rounded-2xl bg-white p-5 shadow-xl space-y-3 text-slate-900">' +
        '<h3 class="text-lg font-bold">Cancel Booking</h3>' +
        '<p class="text-xs text-slate-500">This will release your slot. Refunds, if applicable, are handled by the venue after confirmation.</p>' +
        '<label class="block text-xs font-semibold uppercase tracking-wide text-slate-500" for="ezb-cancel-reason">Reason</label>' +
        '<textarea id="ezb-cancel-reason" maxlength="300" rows="3" class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm" placeholder="Why are you cancelling?"></textarea>' +
        (paid
          ? '<div class="rounded-xl border border-amber-200 bg-amber-50 p-3 space-y-2">' +
              '<p class="text-xs font-semibold text-amber-900">Refund UPI ID</p>' +
              '<p class="text-[11px] text-amber-800">If a refund is due, the venue will send it to this UPI ID. Your registered mobile is prefilled as a hint.</p>' +
              '<input id="ezb-cancel-refund-upi" maxlength="100" class="w-full rounded-lg border border-amber-300 bg-white px-3 py-2 text-sm" value="' + esc(defaultUpi) + '" placeholder="name@bank or mobile@upi">' +
            '</div>'
          : '') +
        '<label class="flex items-start gap-2 rounded-xl border border-rose-200 bg-rose-50 p-3 text-xs text-rose-800">' +
          '<input id="ezb-cancel-confirm" type="checkbox" class="mt-0.5 accent-rose-600">' +
          '<span>I understand this cancellation is deliberate and I want to continue.</span>' +
        '</label>' +
        '<div class="flex justify-end gap-2 pt-1">' +
          '<button data-cancel-close type="button" class="rounded-lg border border-slate-300 px-3 py-2 text-sm font-semibold text-slate-600">Keep Booking</button>' +
          '<button data-cancel-submit type="button" class="rounded-lg bg-rose-600 px-3 py-2 text-sm font-semibold text-white disabled:opacity-50" disabled>Confirm Cancel</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(overlay);
    overlay.classList.remove('hidden');
    overlay.classList.add('flex');
    var confirmBox = overlay.querySelector('#ezb-cancel-confirm');
    var submitBtn = overlay.querySelector('[data-cancel-submit]');
    var close = function () { overlay.remove(); };
    confirmBox.addEventListener('change', function () { submitBtn.disabled = !confirmBox.checked; });
    overlay.querySelector('[data-cancel-close]').addEventListener('click', close);
    overlay.addEventListener('click', function (event) { if (event.target === overlay) close(); });
    submitBtn.addEventListener('click', async function () {
      if (!confirmBox.checked) return;
      var reason = (overlay.querySelector('#ezb-cancel-reason').value || '').trim() || 'Cancelled by customer';
      var refundUpiInput = overlay.querySelector('#ezb-cancel-refund-upi');
      var customerRefundUpi = refundUpiInput ? (refundUpiInput.value || '').trim() : '';
      submitBtn.disabled = true;
      try {
        var result = await api('/bookings/' + encodeURIComponent(booking.booking_code) + '/cancel', {
          method: 'POST',
          body: JSON.stringify({ reason: reason, customer_refund_upi: customerRefundUpi || null }),
        });
        close();
        var msg = 'Booking cancelled.';
        if (Number(result.refund_amount_paise || 0) > 0) msg = 'Booking cancelled. Refund is marked as due.';
        toast(msg, 'success');
        if (typeof opts.onSuccess === 'function') opts.onSuccess(result);
      } catch (error) {
        toast(error.message);
        submitBtn.disabled = !confirmBox.checked;
      }
    });
    return overlay;
  }

  async function raiseRefundDispute(booking, options) {
    var opts = options || {};
    var note = window.prompt('Describe the refund issue (optional):', 'Refund not received');
    if (note === null) return null;
    var payload = { note: (note || '').trim() || 'Refund not received', reason: (note || '').trim() || 'Refund not received' };
    var result = await api('/api/v1/public/bookings/' + encodeURIComponent(booking.booking_code) + '/raise-refund-dispute', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    toast('Refund follow-up submitted.', 'success');
    if (typeof opts.onSuccess === 'function') opts.onSuccess(result);
    return result;
  }

  window.EZB = {
    api: api,
    apiFetch: api,
    apiUpload: apiUpload,
    bookingAlert: bookingAlert,
    clearSession: clearSession,
    COUNTRY_CODES: COUNTRY_CODES,
    esc: esc,
    followupWhatsAppUrls: followupWhatsAppUrls,
    formatApiError: formatApiError,
    identityLabel: identityLabel,
    isEditingField: isEditingField,
    isModalOpen: isModalOpen,
    istTime: istTime,
    logout: logout,
    maskPhone: maskPhone,
    money: money,
    mountPhoneInput: mountPhoneInput,
    openAuthModal: openAuthModal,
    openCancelBookingModal: openCancelBookingModal,
    openEditNameModal: openEditNameModal,
    openFollowupWhatsApp: openFollowupWhatsApp,
    openPhoneChangeRequestModal: openPhoneChangeRequestModal,
    openRescheduleModal: openRescheduleModal,
    parsePhone: parsePhone,
    paymentLabel: paymentLabel,
    playNewBookingChime: playNewBookingChime,
    postLoginRedirect: postLoginRedirect,
    raiseRefundDispute: raiseRefundDispute,
    renderIdentityPill: renderIdentityPill,
    saveSession: saveSession,
    session: session,
    setSoundEnabled: setSoundEnabled,
    shouldSkipAutoRefresh: shouldSkipAutoRefresh,
    soundEnabled: soundEnabled,
    startPolling: startPolling,
    syncIdentity: syncIdentity,
    timeShort: timeShort,
    toast: toast,
    unitNounForVenue: unitNounForVenue,
    unlockAudio: unlockAudio,
    waMeLink: waMeLink,
    wholeRupees: wholeRupees,
  };
})();
