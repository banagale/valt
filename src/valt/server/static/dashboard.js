/* Valt Dashboard behaviour. Loaded from /static so the page needs no inline
 * script under its Content-Security-Policy. Listeners are delegated from the
 * document, so content htmx swaps in later is covered too. */
(function () {
  'use strict';

  // Copy-to-clipboard. navigator.clipboard.writeText is gated to secure
  // contexts (HTTPS or localhost). Self-hosted operators on plain HTTP LAN
  // access (e.g. http://valt.example.lan:8443) have no clipboard API, so fall
  // back to document.execCommand('copy') against the readonly input.
  function copyFallback(input, btn) {
    var wasReadonly = input.hasAttribute('readonly');
    if (wasReadonly) input.removeAttribute('readonly');
    input.select();
    try {
      var ok = document.execCommand('copy');
      btn.textContent = ok ? 'Copied!' : 'Select+Copy';
    } catch (e) {
      btn.textContent = 'Select+Copy';
    }
    if (wasReadonly) input.setAttribute('readonly', '');
  }

  function copyValue(input, btn) {
    var restore = function () { setTimeout(function () { btn.textContent = 'Copy'; }, 1500); };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(input.value).then(function () {
        btn.textContent = 'Copied!'; restore();
      }).catch(function () {
        copyFallback(input, btn); restore();
      });
    } else {
      copyFallback(input, btn); restore();
    }
  }

  // <button data-vlt-copy-target="<input id>">
  document.addEventListener('click', function (event) {
    var btn = event.target.closest('[data-vlt-copy-target]');
    if (!btn) return;
    var input = document.getElementById(btn.getAttribute('data-vlt-copy-target'));
    if (input) copyValue(input, btn);
  });

  // Clear the create-key form once its request finishes, whatever the outcome.
  document.addEventListener('htmx:afterRequest', function (event) {
    var form = event.target.closest('#vlt-create-key-form');
    if (form) form.reset();
  });
})();
