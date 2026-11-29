/**
 * Sutawane Classes - Shared Anti-Bot CAPTCHA Controller
 * Coordinates stateless challenge fetching, refresh, stale-token rotation,
 * CSRF token extraction, and inline validation across all open forms.
 */
(function (window, document) {
  'use strict';

  var CHALLENGE_ENDPOINT = '/api/captcha/challenge/';
  var STALE_AFTER_MS = 12 * 60 * 1000; // Refresh automatically after 12 min (server TTL is 15 min)

  function getWidget(widgetOrId) {
    if (!widgetOrId) return null;
    if (typeof widgetOrId === 'string') {
      return document.getElementById(widgetOrId);
    }
    return widgetOrId;
  }

  function getCookie(name) {
    if (!document.cookie) return '';
    var cookies = document.cookie.split(';');
    for (var i = 0; i < cookies.length; i++) {
      var part = cookies[i].trim();
      if (part.indexOf(name + '=') === 0) {
        return decodeURIComponent(part.slice(name.length + 1));
      }
    }
    return '';
  }

  function getCsrfToken(formEl) {
    if (formEl) {
      var localInput = formEl.querySelector('input[name="csrfmiddlewaretoken"]');
      if (localInput && localInput.value) return localInput.value;
    }
    var cookieToken = getCookie('csrftoken');
    if (cookieToken) return cookieToken;
    var anyInput = document.querySelector('input[name="csrfmiddlewaretoken"]');
    return anyInput ? anyInput.value : '';
  }

  function clearError(widgetOrId) {
    var widget = getWidget(widgetOrId);
    if (!widget) return;
    widget.classList.remove('is-error');
    var errEl = widget.querySelector('[data-captcha-error]');
    if (errEl) {
      errEl.textContent = '';
      errEl.style.color = '';
      errEl.style.display = 'none';
    }
  }

  function showError(widgetOrId, message) {
    var widget = getWidget(widgetOrId);
    if (!widget) return;
    widget.classList.add('is-error');
    var errEl = widget.querySelector('[data-captcha-error]');
    if (errEl) {
      errEl.style.color = '';
      errEl.textContent = message || 'Please solve the security puzzle correctly.';
      errEl.style.display = 'block';
    }
    var answerInput = widget.querySelector('[data-captcha-answer]');
    if (answerInput) {
      answerInput.focus();
    }
  }

  function applyChallenge(widgetOrId, challenge, clearAnswer) {
    var widget = getWidget(widgetOrId);
    if (!widget || !challenge) return;

    var tokenEl = widget.querySelector('[data-captcha-token]');
    var imgEl = widget.querySelector('[data-captcha-img]');
    var loadingEl = widget.querySelector('[data-captcha-loading]');
    var answerEl = widget.querySelector('[data-captcha-answer]');

    if (tokenEl && challenge.token) {
      tokenEl.value = challenge.token;
      tokenEl.defaultValue = challenge.token;
    }
    if (imgEl && challenge.image_data_url) {
      imgEl.src = challenge.image_data_url;
      imgEl.style.display = 'block';
    }
    if (loadingEl) {
      loadingEl.style.display = 'none';
    }
    if (clearAnswer !== false && answerEl) {
      answerEl.value = '';
    }
    widget.dataset.loadedAt = String(Date.now());
  }

  function refresh(widgetOrId, preserveError) {
    var widget = getWidget(widgetOrId);
    if (!widget) return Promise.resolve(null);

    var scope = widget.getAttribute('data-captcha-scope') || 'public_inquiry';
    var refreshBtn = widget.querySelector('[data-captcha-refresh]');
    var imgEl = widget.querySelector('[data-captcha-img]');
    var loadingEl = widget.querySelector('[data-captcha-loading]');

    if (!preserveError) {
      clearError(widget);
    }
    if (refreshBtn) {
      refreshBtn.classList.add('is-spinning');
    }
    if (imgEl && !imgEl.getAttribute('src')) {
      imgEl.style.display = 'none';
      if (loadingEl) loadingEl.style.display = 'flex';
    }

    var url = CHALLENGE_ENDPOINT + '?scope=' + encodeURIComponent(scope) + '&_t=' + Date.now();
    return fetch(url, {
      method: 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: {
        'Accept': 'application/json',
        'X-Requested-With': 'XMLHttpRequest'
      }
    })
      .then(function (res) {
        return res.json().then(function (data) {
          return { ok: res.ok, data: data };
        });
      })
      .then(function (result) {
        if (result.ok && result.data && result.data.success && result.data.captcha) {
          applyChallenge(widget, result.data.captcha, true);
          return result.data.captcha;
        }
        var msg = (result.data && result.data.error) || 'Could not load security puzzle. Click refresh.';
        showError(widget, msg);
        return null;
      })
      .catch(function () {
        showError(widget, 'Unable to load security check. Please click refresh.');
        return null;
      })
      .finally(function () {
        if (refreshBtn) {
          refreshBtn.classList.remove('is-spinning');
        }
      });
  }

  function ensureLoaded(widgetOrId) {
    var widget = getWidget(widgetOrId);
    if (!widget) return Promise.resolve(null);

    var tokenEl = widget.querySelector('[data-captcha-token]');
    var loadedAtRaw = widget.dataset.loadedAt;
    var hasToken = Boolean(tokenEl && tokenEl.value);
    var isStale = false;

    if (loadedAtRaw && loadedAtRaw !== 'initial') {
      var ts = parseInt(loadedAtRaw, 10);
      if (!isNaN(ts) && (Date.now() - ts) > STALE_AFTER_MS) {
        isStale = true;
      }
    }

    if (!hasToken || isStale) {
      return refresh(widget);
    }
    return Promise.resolve({ token: tokenEl.value });
  }

  function getPayload(widgetOrId) {
    var widget = getWidget(widgetOrId);
    if (!widget) {
      return {
        valid: false,
        error: 'Security check widget not found.',
        captcha_token: '',
        captcha_answer: '',
        website_hp: ''
      };
    }

    var tokenEl = widget.querySelector('[data-captcha-token]');
    var answerEl = widget.querySelector('[data-captcha-answer]');
    var hpEl = widget.querySelector('input[name="website_hp"]');

    var token = tokenEl ? tokenEl.value.trim() : '';
    var answer = answerEl ? answerEl.value.trim() : '';
    var hp = hpEl ? hpEl.value : '';

    if (!token) {
      showError(widget, 'Security puzzle is loading. Please try again in a moment.');
      refresh(widget, true);
      return { valid: false, error: 'Security puzzle not ready.', captcha_token: '', captcha_answer: answer, website_hp: hp };
    }
    if (!answer) {
      showError(widget, 'Please enter the answer to the math puzzle.');
      return { valid: false, error: 'Please solve the math security check.', captcha_token: token, captcha_answer: '', website_hp: hp };
    }

    clearError(widget);
    return {
      valid: true,
      error: '',
      captcha_token: token,
      captcha_answer: answer,
      website_hp: hp
    };
  }

  function bindWidget(widget) {
    if (!widget || widget.dataset.captchaBound === 'true') return;
    widget.dataset.captchaBound = 'true';

    if (widget.dataset.loadedAt === 'initial') {
      widget.dataset.loadedAt = String(Date.now());
    }

    var refreshBtn = widget.querySelector('[data-captcha-refresh]');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', function () {
        refresh(widget);
        var answerEl = widget.querySelector('[data-captcha-answer]');
        if (answerEl) answerEl.focus();
      });
    }

    var answerEl = widget.querySelector('[data-captcha-answer]');
    if (answerEl) {
      answerEl.addEventListener('input', function () {
        this.value = this.value.replace(/[^0-9-]/g, '');
        if (this.value.trim()) {
          clearError(widget);
        }
      });
    }

    if (widget.getAttribute('data-autoload') !== 'false') {
      ensureLoaded(widget);
    }

    if (widget.getAttribute('data-native-submit') === 'true') {
      var parentForm = widget.closest('form');
      if (parentForm && parentForm.dataset.captchaSubmitBound !== 'true') {
        parentForm.dataset.captchaSubmitBound = 'true';
        parentForm.addEventListener('submit', function (e) {
          var payload = getPayload(widget);
          if (!payload.valid) {
            e.preventDefault();
            e.stopPropagation();
          }
        }, true);
      }
    }
  }

  function initAll() {
    var widgets = document.querySelectorAll('[data-captcha-widget="true"]');
    for (var i = 0; i < widgets.length; i++) {
      bindWidget(widgets[i]);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initAll);
  } else {
    initAll();
  }

  window.addEventListener('pageshow', function (event) {
    if (event.persisted) {
      var widgets = document.querySelectorAll('[data-captcha-widget="true"]');
      for (var i = 0; i < widgets.length; i++) {
        var w = widgets[i];
        var tokenEl = w.querySelector('[data-captcha-token]');
        if (tokenEl && tokenEl.value) {
          refresh(w, true);
        }
      }
    }
  });

  function submitPublicInquiry(options) {
    var formEl = options && options.formEl;
    var widgetId = options && options.widgetId;
    var inquiryPayload = (options && options.inquiryPayload) || {};
    var waUrl = options && options.waUrl;
    var onSuccess = options && options.onSuccess;

    if (!formEl || !widgetId) return Promise.resolve(false);
    if (formEl.dataset.scSubmitting === 'true') return Promise.resolve(false);

    var captcha = getPayload(widgetId);
    if (!captcha.valid) {
      return Promise.resolve(false);
    }

    var submitBtn = formEl.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    formEl.dataset.scSubmitting = 'true';

    var bodyPayload = Object.assign({}, inquiryPayload, {
      captcha_token: captcha.captcha_token,
      captcha_answer: captcha.captcha_answer,
      website_hp: captcha.website_hp
    });

    return fetch('/api/public/inquiry/', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCsrfToken(formEl),
        'X-Requested-With': 'XMLHttpRequest'
      },
      body: JSON.stringify(bodyPayload)
    })
      .then(function (res) {
        return res.json().then(function (data) {
          return { ok: res.ok, status: res.status, data: data || {} };
        });
      })
      .then(function (result) {
        var data = result.data || {};
        if (data.captcha) {
          applyChallenge(widgetId, data.captcha, true);
        }

        if (!result.ok || !data.success) {
          showError(widgetId, data.error || 'Verification failed. Please solve the new puzzle and try again.');
          return false;
        }

        clearError(widgetId);
        var popupBlocked = false;
        if (waUrl) {
          var waWin = window.open(waUrl, '_blank');
          if (!waWin) {
            popupBlocked = true;
          }
        }
        if (typeof onSuccess === 'function') {
          onSuccess(data, { popupBlocked: popupBlocked, waUrl: waUrl, widgetId: widgetId });
        }
        if (popupBlocked && waUrl) {
          var widget = getWidget(widgetId);
          var errEl = widget ? widget.querySelector('[data-captcha-error]') : null;
          if (errEl) {
            errEl.style.display = 'block';
            errEl.style.color = '#047857';
            errEl.innerHTML = '';
            var msgNode = document.createTextNode('Inquiry saved! ');
            var link = document.createElement('a');
            link.href = waUrl;
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
            link.textContent = 'Tap here to open WhatsApp →';
            link.style.fontWeight = '800';
            link.style.textDecoration = 'underline';
            link.style.color = '#047857';
            errEl.appendChild(msgNode);
            errEl.appendChild(link);
          }
        }
        return true;
      })
      .catch(function () {
        showError(widgetId, 'Network error while verifying submission. Please try again.');
        return false;
      })
      .finally(function () {
        formEl.dataset.scSubmitting = 'false';
        if (submitBtn) submitBtn.disabled = false;
      });
  }

  window.SutawaneCaptcha = {
    initAll: initAll,
    refresh: refresh,
    ensureLoaded: ensureLoaded,
    applyChallenge: applyChallenge,
    getPayload: getPayload,
    showError: showError,
    clearError: clearError,
    getCsrfToken: getCsrfToken,
    submitPublicInquiry: submitPublicInquiry
  };
})(window, document);
