// ---- phone formats: country code -> [national-number pattern, X = digit]; unknown codes fall back to generic E.164 (7-15 digits)
const PHONE_FORMATS = {
  '1': 'XXX XXX XXXX', '7': 'XXX XXX XX XX', '20': 'XX XXXX XXXX', '27': 'XX XXX XXXX', '30': 'XXX XXX XXXX',
  '31': 'X XXXX XXXX', '32': 'XXX XX XX XX', '33': 'X XX XX XX XX', '34': 'XXX XXX XXX', '36': 'XX XXX XXXX',
  '39': 'XXX XXX XXXX', '40': 'XXX XXX XXX', '41': 'XX XXX XX XX', '43': 'XXX XXXXXXX', '44': 'XXXX XXXXXX',
  '45': 'XX XX XX XX', '46': 'XX XXX XX XX', '47': 'XXX XX XXX', '48': 'XXX XXX XXX', '49': 'XXX XXXXXXXX',
  '51': 'XXX XXX XXX', '52': 'XX XXXX XXXX', '53': 'X XXX XXXX', '54': 'XX XXXX XXXX', '55': 'XX XXXXX XXXX',
  '56': 'X XXXX XXXX', '57': 'XXX XXX XXXX', '58': 'XXX XXX XXXX', '60': 'XX XXXX XXXX', '61': 'XXX XXX XXX',
  '62': 'XXX XXXX XXXX', '63': 'XXX XXX XXXX', '64': 'XX XXX XXXX', '65': 'XXXX XXXX', '66': 'XX XXX XXXX',
  '81': 'XX XXXX XXXX', '82': 'XX XXXX XXXX', '84': 'XX XXXX XXXX', '86': 'XXX XXXX XXXX', '90': 'XXX XXX XX XX',
  '91': 'XXXXX XXXXX', '92': 'XXX XXXXXXX', '93': 'XX XXX XXXX', '94': 'XX XXX XXXX', '95': 'XX XXX XXXX',
  '98': 'XXX XXX XXXX', '212': 'XX XXX XXXX', '213': 'XXX XX XX XX', '216': 'XX XXX XXX', '234': 'XXX XXX XXXX',
  '254': 'XXX XXXXXX', '351': 'XXX XXX XXX', '352': 'XXX XXX XXX', '353': 'XX XXX XXXX', '358': 'XX XXX XXXX',
  '370': 'XXX XXXXX', '371': 'XX XXX XXX', '372': 'XXXX XXXX', '373': 'XX XXX XXX', '374': 'XX XXX XXX',
  '375': 'XX XXX XX XX', '380': 'XX XXX XX XX', '381': 'XX XXX XXXX', '420': 'XXX XXX XXX', '421': 'XXX XXX XXX',
  '971': 'XX XXX XXXX', '972': 'XX XXX XXXX', '994': 'XX XXX XX XX', '995': 'XXX XX XX XX', '996': 'XXX XXX XXX',
  '998': 'XX XXX XX XX', '992': 'XX XXX XXXX', '993': 'XX XXXXXX', '966': 'XX XXX XXXX', '962': 'X XXXX XXXX',
};
function phoneSplit(d) {            // digits -> {cc, fmt|null}
  for (let n = 1; n <= 3; n++) { const cc = d.slice(0, n); if (PHONE_FORMATS[cc]) return { cc, fmt: PHONE_FORMATS[cc] }; }
  return { cc: d.slice(0, 3), fmt: null };
}
function phoneFormat(raw) {         // pretty-print digits as the user types
  const d = raw.replace(/\D/g, '').slice(0, 15);
  if (!d) return '';
  const { cc, fmt } = phoneSplit(d);
  const rest = d.slice(cc.length);
  if (!fmt) return '+' + cc + (rest ? ' ' + rest.replace(/(\d{3})(?=\d)/g, '$1 ') : '');
  let out = '', k = 0;
  for (const ch of fmt) { if (k >= rest.length) break; if (ch === 'X') out += rest[k++]; else out += ch; }
  out = out.trim() + rest.slice(k);
  return '+' + cc + (out ? ' ' + out : '');
}
function phoneValid(raw) {
  const d = raw.replace(/\D/g, '');
  if (d.length < 7 || d.length > 15) return false;
  const { cc, fmt } = phoneSplit(d);
  return fmt ? d.length - cc.length === (fmt.match(/X/g) || []).length : true;
}
(() => {
  'use strict';
  const $ = (s, r = document) => r.querySelector(s);
  const csrf = () => ($('meta[name=csrf]') || {}).content || '';

  async function post(url, data) {
    const body = new URLSearchParams(data);
    let res;
    try {
      res = await fetch(url, {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'X-CSRF-Token': csrf(), 'Accept': 'application/json' },
        body,
      });
    } catch (e) { return { ok: false, error: 'Network error. Please try again.' }; }
    let j = {};
    try { j = await res.json(); } catch (e) { /* not json */ }
    if (!res.ok && !j.error) j.error = 'Something went wrong (' + res.status + ').';
    return j;
  }

  function show(box, text, kind) {
    if (!box) return;
    box.className = 'msg show ' + (kind || 'err');
    box.textContent = text;
  }
  const hide = (box) => { if (box) box.className = 'msg'; };
  function busy(btn, on) { if (btn) { btn.disabled = !!on; } }
  const formData = (form) => Object.fromEntries(new FormData(form).entries());

  // ---- copy buttons
  document.addEventListener('click', (e) => {
    const b = e.target.closest('[data-copy]');
    if (!b) return;
    const el = $(b.dataset.copy);
    if (!el) return;
    const done = () => { const t = b.textContent; b.textContent = 'Copied'; setTimeout(() => (b.textContent = t), 1200); };
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(el.value).then(done);
    else { el.select(); try { document.execCommand('copy'); done(); } catch (_) { /* ignore */ } }
  });

  // ---- login
  const phoneForm = $('#phone-form');
  if (phoneForm) {
    const ph = $('#phone');
    ph.addEventListener('input', () => { const v = ph.value.replace(/\D/g, ''); ph.value = v ? phoneFormat(v) : (ph.value.startsWith('+') ? '+' : ''); });
    const codeForm = $('#code-form'), pwForm = $('#pw-form'), msg = $('#login-msg'), lead = $('#login-lead');
    let hash = '', phone = '';
    phoneForm.addEventListener('submit', async (e) => {
      e.preventDefault(); hide(msg);
      phone = $('#phone').value.trim();
      if (!phoneValid(phone)) return show(msg, 'Please enter a valid phone number in international format.');
      const btn = phoneForm.querySelector('button'); busy(btn, true);
      const r = await post('/auth/send_password', { phone });
      busy(btn, false);
      if (!r.random_hash) return show(msg, r.error || 'Could not send the code.');
      hash = r.random_hash;
      phoneForm.classList.add('hidden');
      lead.textContent = phone;
      codeForm.classList.remove('hidden'); $('#code').focus();
    });
    function showPassword(hint) {          // 2FA account: the cloud password step
      codeForm.classList.add('hidden'); pwForm.classList.remove('hidden');
      const h = $('#pw-hint'); h.textContent = hint ? 'Hint: ' + hint : ''; h.classList.toggle('hidden', !hint);
      $('#pw').value = ''; $('#pw').focus();
    }
    const back = () => {
      codeForm.classList.add('hidden'); pwForm.classList.add('hidden'); phoneForm.classList.remove('hidden'); hide(msg);
      lead.textContent = 'Please enter your phone number in international format.'; $('#code').value = ''; $('#pw').value = '';
    };
    $('#back-btn').addEventListener('click', back);
    $('#pw-back-btn').addEventListener('click', back);
    pwForm.addEventListener('submit', async (e) => {
      e.preventDefault(); hide(msg);
      const password = $('#pw').value;
      if (!password) return show(msg, 'Please enter your password.');
      const btn = pwForm.querySelector('button[type=submit]'); busy(btn, true);
      const r = await post('/auth/check_password', { phone, random_hash: hash, password, remember: $('#remember-pw').checked ? '1' : '' });
      if (r.ok) { location.href = r.redirect || '/apps'; return; }
      busy(btn, false);
      if (r.restart) { back(); return show(msg, r.error); }
      show(msg, r.error || 'Login failed.'); $('#pw').select();
    });
    codeForm.addEventListener('submit', async (e) => {
      e.preventDefault(); hide(msg);
      const code = $('#code').value.trim();
      if (!code) return show(msg, 'Please enter the confirmation code.');
      const btn = codeForm.querySelector('button[type=submit]'); busy(btn, true);
      const r = await post('/auth/login', { phone, random_hash: hash, password: code, remember: $('#remember').checked ? '1' : '' });
      if (r.ok) { location.href = r.redirect || '/apps'; return; }
      busy(btn, false);
      if (r.need_password) { hash = r.random_hash; $('#remember-pw').checked = $('#remember').checked; return showPassword(r.hint || ''); }
      show(msg, r.error || 'Login failed.');
      if (r.restart) { $('#back-btn').click(); show(msg, r.error); }
    });
  }

  // ---- create / save application
  function appForm(form, url, okText) {
    if (!form) return;
    const msg = $('#app-msg');
    form.addEventListener('submit', async (e) => {
      e.preventDefault(); hide(msg);
      const btn = form.querySelector('button[type=submit]'); busy(btn, true);
      const r = await post(url, formData(form));
      busy(btn, false);
      if (!r.ok) return show(msg, r.error || 'Could not save.');
      if (r.reload) location.reload(); else show(msg, okText, 'ok');
    });
  }
  appForm($('#app-create'), '/apps/create', 'Created.');
  appForm($('#app-save'), '/apps/save', 'Changes saved.');

  // ---- delete account
  const delForm = $('#del-form');
  if (delForm) {
    const confirmForm = $('#del-confirm'), msg = $('#del-msg');
    let hash = '', reason = '';
    delForm.addEventListener('submit', async (e) => {
      e.preventDefault(); hide(msg);
      reason = $('#reason').value;
      const btn = delForm.querySelector('button'); busy(btn, true);
      const r = await post('/delete/send_code', {});
      busy(btn, false);
      if (!r.random_hash) return show(msg, r.error || 'Could not send the code.');
      hash = r.random_hash;
      delForm.classList.add('hidden'); confirmForm.classList.remove('hidden'); $('#del-code').focus();
    });
    $('#del-cancel').addEventListener('click', () => {
      confirmForm.classList.add('hidden'); delForm.classList.remove('hidden'); hide(msg); $('#del-code').value = '';
    });
    confirmForm.addEventListener('submit', async (e) => {
      e.preventDefault(); hide(msg);
      const code = $('#del-code').value.trim();
      if (!/^[A-Za-z0-9_-]{11}$/.test(code)) return show(msg, 'Enter the 11-character code from the app.');
      if (!confirm('Delete your account permanently? This cannot be undone.')) return;
      const btn = confirmForm.querySelector('button[type=submit]'); busy(btn, true);
      const r = await post('/delete/confirm', { random_hash: hash, password: code, reason });
      if (r.ok) { location.href = r.redirect || '/auth?deleted=1'; return; }
      busy(btn, false);
      show(msg, r.error || 'Could not delete the account.');
    });
  }
})();
