(() => {
  'use strict';
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const csrf = () => ($('meta[name=csrf]') || {}).content || '';
  const fmt = n => String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, '\u202f');

  async function post(url, data) {
    let res;
    try {
      res = await fetch(url, { method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'X-CSRF-Token': csrf(), 'Accept': 'application/json' },
        body: new URLSearchParams(data) });
    } catch (e) { return { error: 'Network error. Please try again.' }; }
    let j = {};
    try { j = await res.json(); } catch (e) { /* not json */ }
    if (!res.ok && !j.error) j.error = 'Something went wrong (' + res.status + ').';
    return j;
  }
  function show(box, kind, text) {
    if (!box) return;
    box.className = 'msg ' + kind + ' show';
    box.textContent = text;
  }
  function nextUrl() {
    const n = new URLSearchParams(location.search).get('next') || '/';
    return n.startsWith('/') && !n.startsWith('//') ? n : '/';
  }

  // ---- generic ajax forms
  $$('form.ajax').forEach(form => {
    let forceAction = null;
    form.addEventListener('submit', async ev => {
      ev.preventDefault();
      const msg = $('.msg', form);
      const q = form.dataset.confirm;
      if (q && !forceAction && !confirm(q.replace(/&quot;/g, '"'))) return;
      if (forceAction && !confirm('Remove this username from where it is now?')) { forceAction = null; return; }
      const btns = $$('button', form);
      btns.forEach(b => b.disabled = true);
      const data = new FormData(form);
      const obj = {};
      for (const [k, v] of data.entries()) obj[k] = v;
      if (forceAction) obj.action = forceAction;
      forceAction = null;
      const j = await post(form.dataset.api, obj);
      btns.forEach(b => b.disabled = false);
      if (j.error) {
        show(msg, 'err', j.error);
        if (j.redirect) location.href = j.redirect + '?next=' + encodeURIComponent(location.pathname);
        return;
      }
      if (form.dataset.result === 'code' && j.code) {
        const box = $('#codebox');
        if (box) { box.textContent = j.code; box.classList.remove('hidden'); }
        show(msg, 'ok', 'Enter this code in the app. It is valid for about ' + Math.max(1, Math.round((j.ttl || 60) / 60)) + ' min.');
        return;
      }
      if (j.redirect) { location.href = j.redirect; return; }
      if (j.reload) { location.reload(); return; }
      show(msg, 'ok', 'Done.');
    });
    const un = $('[data-unassign]', form);
    if (un) un.addEventListener('click', () => { forceAction = 'unassign'; form.requestSubmit(); });
  });

  // ---- gift price (with upgrade)
  $$('form[data-base]').forEach(form => {
    const base = +form.dataset.base || 0, up = +form.dataset.up || 0;
    const out = $('[data-total]', form), box = $('input[name=upgrade]', form);
    if (!out || !box) return;
    const star = '<span class="star">\u2605</span>';
    const upd = () => { out.innerHTML = '<span class="price">' + fmt(base + (box.checked ? up : 0)) + star + '</span>'; };
    box.addEventListener('change', upd);
  });

  // ---- ads form: price + visible fields
  $$('form[data-p-all]').forEach(form => {
    const pAll = +form.dataset.pAll, pOne = +form.dataset.pOne, pPeer = +form.dataset.pPeer;
    const total = $('[data-total]', form), days = $('select[name=days]', form), chan = $('#ad-channel-f');
    const val = n => (($(`input[name=${n}]:checked`, form)) || {}).value;
    const upd = () => {
      const kind = val('kind');
      $$('[data-for]', form).forEach(el => el.classList.toggle('hidden', el.dataset.for !== kind));
      if (chan) chan.classList.toggle('hidden', !(kind === 'message' && val('audience') === 'one'));
      const per = kind === 'peer' ? pPeer : (val('audience') === 'one' ? pOne : pAll);
      if (total) total.textContent = fmt(per * (+days.value || 0));
    };
    form.addEventListener('change', upd);
    upd();
  });

  // ---- login (phone -> code -> optional cloud password)
  const phoneForm = $('#phone-form');
  if (phoneForm) {
    const codeForm = $('#code-form'), pwForm = $('#pw-form'), msg = $('#login-msg'), lead = $('#login-lead');
    let state = { phone: '', hash: '' };
    const step = which => {
      phoneForm.classList.toggle('hidden', which !== 'phone');
      codeForm.classList.toggle('hidden', which !== 'code');
      pwForm.classList.toggle('hidden', which !== 'pw');
      lead.classList.toggle('hidden', which !== 'phone');
      msg.className = 'msg';
      const f = which === 'phone' ? $('#phone') : which === 'code' ? $('#code') : $('#pw');
      if (f) f.focus();
    };
    const fail = j => { show(msg, 'err', j.error || 'Error'); if (j.restart) step('phone'); };
    const done = j => { location.href = nextUrl(); };
    const phone = $('#phone');
    phone.addEventListener('input', () => {
      const d = phone.value.replace(/\D/g, '').slice(0, 15);
      phone.value = d ? '+' + d : '';
    });
    phoneForm.addEventListener('submit', async ev => {
      ev.preventDefault();
      const d = phone.value.replace(/\D/g, '');
      if (d.length < 7 || d.length > 15) { show(msg, 'err', 'Enter a valid phone number in international format.'); return; }
      const b = $('button', phoneForm); b.disabled = true;
      const j = await post('/auth/send_password', { phone: d });
      b.disabled = false;
      if (j.error) return fail(j);
      state = { phone: d, hash: j.random_hash };
      step('code');
    });
    codeForm.addEventListener('submit', async ev => {
      ev.preventDefault();
      const b = $('button[type=submit]', codeForm); b.disabled = true;
      const j = await post('/auth/login', { phone: state.phone, random_hash: state.hash, password: $('#code').value.trim(),
        remember: $('#remember').checked ? '1' : '' });
      b.disabled = false;
      if (j.error) return fail(j);
      if (j.need_password) {
        state.hash = j.random_hash;
        const h = $('#pw-hint');
        if (j.hint) { h.textContent = 'Hint: ' + j.hint; h.classList.remove('hidden'); } else h.classList.add('hidden');
        return step('pw');
      }
      done(j);
    });
    pwForm.addEventListener('submit', async ev => {
      ev.preventDefault();
      const b = $('button[type=submit]', pwForm); b.disabled = true;
      const j = await post('/auth/check_password', { phone: state.phone, random_hash: state.hash, password: $('#pw').value,
        remember: $('#remember-pw').checked ? '1' : '' });
      b.disabled = false;
      if (j.error) return fail(j);
      done(j);
    });
    $('#back-btn').addEventListener('click', () => step('phone'));
    $('#pw-back-btn').addEventListener('click', () => step('phone'));
  }

  // ---- .tgs gifts: render the real Lottie animation
  $$('.gart[data-size]').forEach(e => { e.style.width = e.style.height = e.dataset.size + 'px'; });
  const arts = $$('.gart[data-tgs]');
  if (arts.length && window.lottie) {
    const play = el => {
      if (el.dataset.on) return; el.dataset.on = '1';
      fetch(el.dataset.tgs).then(r => r.ok ? r.json() : Promise.reject()).then(d => {
        Array.from(el.children).forEach(c => c.remove());
        const box = document.createElement('div'); box.style.cssText = 'width:100%;height:100%';
        el.appendChild(box);
        const a = lottie.loadAnimation({ container: box, renderer: 'svg', loop: true, autoplay: false, animationData: d });
        if ('IntersectionObserver' in window) { new IntersectionObserver(es => es.forEach(e => e.isIntersecting ? a.play() : a.pause()), { rootMargin: '50px' }).observe(el); } else a.play();
      }).catch(() => {});
    };
    if ('IntersectionObserver' in window) {
      const io = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting) { play(e.target); io.unobserve(e.target); } }), { rootMargin: '200px' });
      arts.forEach(a => io.observe(a));
    } else arts.forEach(play);
  }
})();
