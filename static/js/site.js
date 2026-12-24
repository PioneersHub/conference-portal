/*
 * Page behavior that used to sit in inline scripts and in on* attributes.
 *
 * The Content-Security-Policy allows no inline script except a few with the nonce in full pages,
 * and a nonce cannot cover an on* attribute or a script inside an HTMX fragment (the fragment's
 * nonce is not the page's). So everything here is attached once, by event delegation on the
 * document, which also keeps it working after HTMX swaps markup in.
 */
(function () {
  'use strict';

  // ── Forms that submit themselves ────────────────────────────────────────────────────────────
  // data-autosubmit submits the control's form on change. data-autosubmit="request" goes through
  // requestSubmit, so validation and HTMX see it; plain data-autosubmit is a normal submit.
  document.addEventListener('change', function (event) {
    var control = event.target.closest && event.target.closest('[data-autosubmit]');
    if (!control || !control.form) { return; }
    if (control.dataset.autosubmit === 'request' && control.form.requestSubmit) {
      control.form.requestSubmit();
    } else {
      control.form.submit();
    }
  });

  // ── Buttons on the error pages ──────────────────────────────────────────────────────────────
  document.addEventListener('click', function (event) {
    var button = event.target.closest && event.target.closest('[data-action]');
    if (!button) { return; }
    if (button.dataset.action === 'history-back') {
      globalThis.history.back();
    } else if (button.dataset.action === 'reload') {
      globalThis.location.reload();
    }
  });

  // ── Rating widget ───────────────────────────────────────────────────────────────────────────
  // Hovering a star previews that score: it and the stars before it light up.
  function paintStars(group, upTo) {
    group.querySelectorAll('button').forEach(function (button, index) {
      var star = button.querySelector('svg');
      if (!star) { return; }
      var lit = index <= upTo;
      star.style.color = lit ? '#facc15' : '';
      star.style.transform = lit ? 'scale(1.25)' : '';
    });
  }

  document.addEventListener('mouseover', function (event) {
    var button = event.target.closest && event.target.closest('#star-buttons button');
    if (!button) { return; }
    var group = button.closest('#star-buttons');
    paintStars(group, Array.prototype.indexOf.call(group.querySelectorAll('button'), button));
  });

  document.addEventListener('mouseout', function (event) {
    var group = event.target.closest && event.target.closest('#star-buttons');
    if (group && !group.contains(event.relatedTarget)) { paintStars(group, -1); }
  });

  // "Edit" opens the comment form; "Close" hides it again and restores the saved comment.
  document.addEventListener('click', function (event) {
    var selector = '[data-rating-edit], [data-rating-cancel]';
    var button = event.target.closest && event.target.closest(selector);
    if (!button) { return; }
    var widget = button.closest('#rating-widget');
    if (!widget) { return; }
    var preview = widget.querySelector('.comment-preview');
    var edit = widget.querySelector('.edit-btn');
    var form = widget.querySelector('.comment-form');
    var opening = button.hasAttribute('data-rating-edit');
    if (preview) { preview.hidden = opening; }
    if (edit) { edit.hidden = opening; }
    if (form) { form.hidden = !opening; }
    if (!opening) {
      var textarea = widget.querySelector('textarea[data-saved]');
      if (textarea) {
        textarea.value = textarea.dataset.saved;
        // Setting value fires no input event, so the counter below kept the discarded draft's count.
        textarea.dispatchEvent(new Event('input', { bubbles: true }));
      }
    }
  });

  // The comment counter. The template is the translated "{n} / 2000 characters" with a
  // placeholder, so the live count reads the same as the one rendered on the server.
  document.addEventListener('input', function (event) {
    var field = event.target;
    if (!field.dataset || !field.dataset.counterTemplate) { return; }
    var counter = field.nextElementSibling;
    if (counter) {
      var count = String(field.value.length);
      counter.textContent = field.dataset.counterTemplate.replace('__N__', count);
    }
  });

  // ── Q&A ─────────────────────────────────────────────────────────────────────────────────────
  // A browser may restore a draft into the question box after a reload; start empty instead, so
  // the same question is not sent twice by accident.
  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('textarea[data-clear-on-load]').forEach(function (field) {
      field.value = '';
    });
  });

  // The success fragment marks the form it belongs to; reset it so the next question starts blank.
  document.body.addEventListener('htmx:after:swap', function () {
    document.querySelectorAll('[data-reset-form]').forEach(function (marker) {
      var form = document.getElementById(marker.dataset.resetForm);
      if (form) { form.reset(); }
      marker.removeAttribute('data-reset-form');
    });
  });

  // A Turnstile token is single-use, so after any submit, accepted or rejected, the widget has to
  // be reset or the next question fails with "timeout-or-duplicate". A no-op without the captcha.
  document.body.addEventListener('htmx:after:request', function (event) {
    if (event.target.id === 'question-form' && globalThis.turnstile) {
      globalThis.turnstile.reset('#qa-turnstile');
    }
  });

  // ── Sign-in form ────────────────────────────────────────────────────────────────────────────
  // The Turnstile check takes a second or two. Someone faster than that would get an error for
  // nothing they did wrong, so hold the form and send it once the token is there. Without
  // Cloudflare's script (blocked, or offline) no token will come: send the form after ten seconds
  // all the same, and the server answers with an explanation. With the script, the widget may be
  // waiting for a click or show an error of its own: give the button back after half a minute.
  function turnstileToken(form) {
    var field = form.querySelector('[name="cf-turnstile-response"]');
    return field ? field.value : '';
  }

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.hasAttribute('data-wait-for-turnstile') || turnstileToken(form)) { return; }
    event.preventDefault();
    var button = form.querySelector('button[type="submit"]');
    var notice = form.querySelector('[data-turnstile-waiting]');
    if (button.disabled) { return; }
    button.disabled = true;
    notice.hidden = false;
    var startedAt = Date.now();
    var timer = setInterval(function () {
      var waited = Date.now() - startedAt;
      var ready = turnstileToken(form) || (!globalThis.turnstile && waited > 10000);
      if (!ready && waited < 30000) { return; }
      clearInterval(timer);
      button.disabled = false;
      notice.hidden = true;
      if (ready) { form.submit(); }
    }, 200);
  });

  // The Back button can restore the page with its spent token, which works only once.
  globalThis.addEventListener('pageshow', function (event) {
    var widget = document.querySelector('[data-wait-for-turnstile] .cf-turnstile');
    if (event.persisted && widget && globalThis.turnstile) { globalThis.turnstile.reset(widget); }
  });

  // ── HTMX CSRF token ─────────────────────────────────────────────────────────────────────────
  // Attach Django's CSRF token to every unsafe HTMX request (POST, PUT, PATCH, DELETE) from the
  // hidden #csrf-form rendered in base.html, so individual controls do not need to repeat
  // hx-headers='{"X-CSRFToken": "..."}'. Safe methods stay header-free, and so does a request to
  // another origin: the token is this site's secret and must never be handed to a third party.
  function isSameOrigin(action) {
    try {
      return new URL(action || '', globalThis.location.href).origin === globalThis.location.origin;
    } catch (error) {
      console.debug('Not attaching the CSRF token to an unparsable URL', action, error);
      return false;
    }
  }

  document.body.addEventListener('htmx:config:request', function (event) {
    var request = event.detail && event.detail.ctx && event.detail.ctx.request;
    if (!request) { return; }
    var method = String(request.method || 'GET').toUpperCase();
    if (method === 'GET' || method === 'HEAD' || method === 'OPTIONS' || method === 'TRACE') {
      return;
    }
    if (!isSameOrigin(request.action)) { return; }
    var tokenInput = document.querySelector('#csrf-form input[name="csrfmiddlewaretoken"]');
    if (tokenInput && tokenInput.value && !request.headers['X-CSRFToken']) {
      request.headers['X-CSRFToken'] = tokenInput.value;
    }
  });

  // ── HTMX error fragments ────────────────────────────────────────────────────────────────────
  // htmx 4 swaps the body of every response, a 4xx or 5xx one too. Only swap an error that carries
  // a fragment meant for the page. Keyed on the header rather than on the status code: otherwise
  // every htmx control would swap whatever an error returned (Django's full 404 page into a
  // bookmark button, the CSRF failure page into the rating widget). Only views that send this
  // header built a body worth showing, and they send HX-Retarget/HX-Reswap/HX-Reselect with it.
  // Any error status counts, because a view may report its own failure as a 500 (a rating that
  // could not be saved), and that message has to show up too.
  document.body.addEventListener('htmx:before:swap', function (event) {
    var response = event.detail.ctx.response;
    var hasErrorFragment = response.headers.get('HX-Error-Fragment');
    if (response.status >= 400 && !hasErrorFragment) {
      event.preventDefault();
    }
  });

  // ── Conference Wi-Fi offline & HTMX error toast ─────────────────────────────────────────────
  // On congested conference Wi-Fi, fetch errors (htmx:error) and unexpected 4xx/5xx responses
  // (htmx:response:error without HX-Error-Fragment) would otherwise fail silently or leave
  // dashboard cards stuck on "Loading...". Surface a dismissible toast with a Retry action.
  (function () {
    var toast = document.getElementById('network-toast');
    var messageEl = document.getElementById('network-toast-message');
    var retryBtn = document.getElementById('network-toast-retry');
    var dismissBtn = document.getElementById('network-toast-dismiss');
    if (!toast || !messageEl || !retryBtn || !dismissBtn) { return; }

    var lastFailedElement = null;

    function showToast(message, failedElement) {
      messageEl.textContent = message;
      lastFailedElement = failedElement || null;
      retryBtn.hidden = !lastFailedElement;
      toast.hidden = false;
    }

    function hideToast() {
      toast.hidden = true;
      lastFailedElement = null;
      retryBtn.hidden = true;
    }

    dismissBtn.addEventListener('click', hideToast);

    retryBtn.addEventListener('click', function () {
      var target = lastFailedElement;
      hideToast();
      if (!target || !document.body.contains(target)) { return; }
      var triggerAttr = target.getAttribute('hx-trigger') || '';
      if (triggerAttr.indexOf('poll-now') !== -1 && globalThis.htmx) {
        globalThis.htmx.trigger(target, 'poll-now');
      } else if (target.tagName === 'FORM') {
        if (typeof target.requestSubmit === 'function') {
          target.requestSubmit();
        } else if (globalThis.htmx) {
          globalThis.htmx.trigger(target, 'submit');
        }
      } else if (
        target.tagName === 'SELECT'
        || target.tagName === 'INPUT'
        || target.tagName === 'TEXTAREA'
      ) {
        target.dispatchEvent(new Event('change', { bubbles: true }));
      } else if (typeof target.click === 'function') {
        target.click();
      }
    });

    globalThis.addEventListener('offline', function () {
      showToast(toast.dataset.offlineMessage || 'Offline', null);
    });

    globalThis.addEventListener('online', function () {
      hideToast();
      if (!globalThis.htmx) { return; }
      document.querySelectorAll('[data-poll-when-visible]').forEach(function (element) {
        globalThis.htmx.trigger(element, 'poll-now');
      });
    });

    document.body.addEventListener('htmx:error', function (event) {
      var msg = navigator.onLine === false
        ? (toast.dataset.offlineMessage || 'Offline')
        : (toast.dataset.errorMessage || 'Connection error');
      showToast(msg, event.target);
    });

    document.body.addEventListener('htmx:response:error', function (event) {
      var response = event.detail && event.detail.ctx && event.detail.ctx.response;
      if (response && response.headers.get('HX-Error-Fragment')) { return; }
      showToast(toast.dataset.errorMessage || 'Connection error', event.target);
    });

    document.body.addEventListener('htmx:after:request', function (event) {
      var response = event.detail && event.detail.ctx && event.detail.ctx.response;
      if (response && response.status < 400 && !toast.hidden && navigator.onLine !== false) {
        hideToast();
      }
    });
  })();

  // ── Clash banner ────────────────────────────────────────────────────────────────────────────
  // Every tap on a bookmark or "Attend" button brings the banner along. Leave the one on the
  // page alone when it says the same, or screen readers would read the whole warning again after
  // each bookmark, and when the answer is older than the one shown: two quick taps on different
  // talks can be answered in the wrong order.
  var lastTap = 0;
  var shownTap = 0;
  document.body.addEventListener('htmx:before:request', function (event) {
    if (event.detail && event.detail.ctx) { event.detail.ctx.tapNumber = ++lastTap; }
  });
  document.body.addEventListener('htmx:before:swap', function (event) {
    var detail = event.detail || {};
    if (!detail.tasks || !detail.ctx) { return; }
    var index = detail.tasks.findIndex(function (task) {
      return task.type === 'oob' && task.target.id === 'clash-banner';
    });
    if (index === -1) { return; }
    var task = detail.tasks[index];
    var text = function (node) { return node.textContent.replace(/\s+/g, ' ').trim(); };
    var outdated = detail.ctx.tapNumber < shownTap;
    if (!outdated) { shownTap = detail.ctx.tapNumber; }
    if (outdated || text(task.fragment) === text(task.target)) { detail.tasks.splice(index, 1); }
  });

  // ── Clash badges ────────────────────────────────────────────────────────────────────────────
  // A tap on "Attend" can start or end a clash with another card on the page. The answer
  // replaces the banner, which lists the talks that clash; the badges of all cards follow it.
  // Not htmx:after:swap: that fires on the tapped button, which the swap has just removed from the
  // page, so it never reaches the body. This one fires on what was swapped, the banner included.
  document.body.addEventListener('htmx:after:settle', function () {
    var banner = document.getElementById('clash-banner');
    if (!banner) { return; }
    var list = banner.querySelector('[data-clash-ids]');
    var ids = list ? list.dataset.clashIds.trim().split(' ') : [];
    document.querySelectorAll('[data-clash-badge]').forEach(function (badge) {
      badge.hidden = ids.indexOf(badge.dataset.clashBadge) === -1;
    });
  });

  // ── Polls in hidden tabs and active inline forms ────────────────────────────────────────────
  // A list left open in a background tab refreshed itself every few minutes for nobody. An element
  // marked data-poll-when-visible skips its poll while the tab is hidden, and polls once (its
  // poll-now trigger) when the tab is shown again, so a returning reader never waits out a whole
  // interval with stale live badges. Elements marked data-poll-pause-while-editing also skip
  // their poll while an inline edit form, open details panel, or focused text input is inside
  // them so a periodic outerMorph never wipes unsaved edits or answers. A typed text in a closed
  // panel counts too: the morph would keep it, but change the question above it unnoticed.
  function hasActiveInlineForm(container) {
    if (!container.querySelector) { return false; }
    if (container.querySelector('form[data-editing-form], details[open]')) {
      return true;
    }
    var hasDraft = Array.from(container.querySelectorAll('textarea')).some(function (field) {
      return field.value.trim() !== field.defaultValue.trim();
    });
    if (hasDraft) { return true; }
    var active = document.activeElement;
    return Boolean(
      active &&
        container.contains(active) &&
        (active.tagName === 'TEXTAREA' || active.tagName === 'INPUT')
    );
  }
  document.body.addEventListener('htmx:before:request', function (event) {
    var source = event.target;
    if (!source || !source.hasAttribute) { return; }
    if (document.hidden && source.hasAttribute('data-poll-when-visible')) {
      source.dataset.pollSkipped = 'true';
      event.preventDefault();
      return;
    }
    if (source.hasAttribute('data-poll-pause-while-editing') && hasActiveInlineForm(source)) {
      event.preventDefault();
    }
  });
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { return; }
    document.querySelectorAll('[data-poll-skipped]').forEach(function (element) {
      delete element.dataset.pollSkipped;
      globalThis.htmx.trigger(element, 'poll-now');
    });
  });

  // ── Filter panels ───────────────────────────────────────────────────────────────────────────
  // Marked up closed, which is right on a phone: six open dropdowns push the results off the
  // screen. From md up there is room for them in a row, so open them there.
  if (globalThis.matchMedia('(min-width: 48rem)').matches) {
    document.querySelectorAll('details[data-filters]').forEach(function (panel) {
      panel.open = true;
    });
  }

  // ── Theme toggle ────────────────────────────────────────────────────────────────────────────
  // The class is set before first paint by the small script with the nonce in the page head.
  // Reading or writing localStorage throws where storage is blocked (Safari with cookies blocked,
  // some private modes), so both are guarded: the theme still applies, only the memory of it is
  // lost.
  (function () {
    var toggle = document.getElementById('theme-toggle');
    var iconLight = document.getElementById('theme-icon-light');
    var iconDark = document.getElementById('theme-icon-dark');
    var html = document.documentElement;
    if (!toggle || !iconLight || !iconDark) { return; }

    function storedTheme() {
      try { return localStorage.getItem('theme'); } catch (err) { return null; }
    }

    function storeTheme(value) {
      try { localStorage.setItem('theme', value); } catch (err) { /* storage unavailable */ }
    }

    function updateIcons() {
      var isDark = html.classList.contains('dark');
      iconLight.classList.toggle('hidden', !isDark);
      iconDark.classList.toggle('hidden', isDark);
    }

    updateIcons();

    toggle.addEventListener('click', function () {
      html.classList.add('theme-transition');
      html.classList.toggle('dark');
      storeTheme(html.classList.contains('dark') ? 'dark' : 'light');
      updateIcons();
      setTimeout(function () { html.classList.remove('theme-transition'); }, 300);
    });

    // Follow the system theme while no explicit choice is stored.
    var systemDark = globalThis.matchMedia('(prefers-color-scheme: dark)');
    systemDark.addEventListener('change', function (event) {
      if (!storedTheme()) {
        html.classList.toggle('dark', event.matches);
        updateIcons();
      }
    });
  })();

  // ── Staffing grid ───────────────────────────────────────────────────────────────────────────
  // Highlight every cell of a block while any of its talks is hovered.
  function setBlockHover(block, on) {
    if (!block) { return; }
    var safeBlock = globalThis.CSS && globalThis.CSS.escape ? globalThis.CSS.escape(block) : block;
    document.querySelectorAll('.chair-cell[data-block="' + safeBlock + '"]').forEach(function (cell) {
      cell.classList.toggle('chair-block-hover', on);
    });
  }

  document.addEventListener('mouseover', function (event) {
    var cell = event.target.closest && event.target.closest('.chair-cell[data-block]');
    if (cell) { setBlockHover(cell.getAttribute('data-block'), true); }
  });

  document.addEventListener('mouseout', function (event) {
    var cell = event.target.closest && event.target.closest('.chair-cell[data-block]');
    if (cell) { setBlockHover(cell.getAttribute('data-block'), false); }
  });

  // ── Web Share / copy-link button ────────────────────────────────────────────────────────────
  var shareLabelTimers = new WeakMap();
  document.addEventListener('click', function (event) {
    var btn = event.target.closest && event.target.closest('[data-share-url]');
    if (!btn) { return; }
    var url = btn.getAttribute('data-share-url') || globalThis.location.href;
    var title = btn.getAttribute('data-share-title') || document.title;
    if (navigator.share) {
      navigator.share({ title: title, url: url }).catch(function () {});
      return;
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      var label = btn.querySelector('[data-share-label]');
      var copied = btn.getAttribute('data-copied-label') || 'Copied!';
      navigator.clipboard.writeText(url).then(function () {
        if (!label) { return; }
        // Remember the label only once: a second click while it still says "Copied!" would take
        // that for the original and leave it there for good.
        if (!label.dataset.originalLabel) { label.dataset.originalLabel = label.textContent; }
        label.textContent = copied;
        // Start the two seconds again, or the first click's timer would cut the second one short.
        clearTimeout(shareLabelTimers.get(label));
        shareLabelTimers.set(label, setTimeout(function () {
          label.textContent = label.dataset.originalLabel;
        }, 2000));
      }).catch(function () {});
    }
  });

  // ── Dismissible event announcements ─────────────────────────────────────────────────────────
  (function () {
    var STORAGE_KEY = 'dismissed-announcements';

    function loadDismissed() {
      try {
        var raw = localStorage.getItem(STORAGE_KEY);
        var parsed = raw ? JSON.parse(raw) : [];
        return Array.isArray(parsed) ? parsed.map(String) : [];
      } catch (err) {
        return [];
      }
    }

    function saveDismissed(ids) {
      try { localStorage.setItem(STORAGE_KEY, JSON.stringify(ids)); } catch (err) { /* ignore */ }
    }

    var dismissed = loadDismissed();
    if (dismissed.length) {
      document.querySelectorAll('[data-announcement-id]').forEach(function (el) {
        if (dismissed.indexOf(el.getAttribute('data-announcement-id')) !== -1) {
          el.hidden = true;
        }
      });
    }

    document.addEventListener('click', function (event) {
      var btn = event.target.closest && event.target.closest('[data-dismiss-announcement]');
      if (!btn) { return; }
      var id = btn.getAttribute('data-dismiss-announcement');
      var banner = btn.closest('[data-announcement-id]');
      if (banner) { banner.hidden = true; }
      if (id && dismissed.indexOf(id) === -1) {
        dismissed.push(id);
        saveDismissed(dismissed);
      }
    });
  })();

  // ── Offline schedule Service Worker registration ────────────────────────────────────────────
  if ('serviceWorker' in navigator) {
    globalThis.addEventListener('load', function () {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function () {});
    });
  }
})();
