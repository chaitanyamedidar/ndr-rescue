/* Customer chat page. Vanilla JS, no token. Server text goes in through textContent only. */
(function () {
  'use strict';

  var POLL_MS = 3000;
  var SENDER_LABEL = { agent: '', human: 'Support team', customer: '' };

  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }
  function pad(n) { return n < 10 ? '0' + n : String(n); }
  function hhmm(iso) {
    var d = iso ? new Date(iso) : new Date();
    if (isNaN(d.getTime())) return '';
    return pad(d.getHours()) + ':' + pad(d.getMinutes());
  }

  // Conversation id: last segment of /chat/{id}.
  var segments = location.pathname.split('/').filter(Boolean);
  var convId = segments.length ? segments[segments.length - 1] : '';
  try { convId = decodeURIComponent(convId); } catch (e) { /* keep the raw segment */ }
  var idPath = encodeURIComponent(convId);

  var seen = {};            // message ids already shown
  var lastId = null;        // cursor for ?after=
  var provisional = [];     // bubbles shown before the server gave them an id
  var sending = false;
  var sendGen = 0;
  var loaded = false;
  var notFound = false;
  var blocked = false;      // opted_out or closed

  function ApiError(http, code, message) { this.http = http; this.code = code; this.message = message; }

  function request(path, opts) {
    opts = opts || {};
    var ctrl = new AbortController();
    var timer = setTimeout(function () { ctrl.abort(); }, opts.timeout || 10000);
    var init = { method: opts.method || 'GET', headers: { 'Accept': 'application/json' }, signal: ctrl.signal, cache: 'no-store' };
    if (opts.body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    return fetch(path, init).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        clearTimeout(timer);
        if (!res.ok) {
          var er = (data && data.error) || {};
          throw new ApiError(res.status, er.code || 'HTTP_' + res.status, er.message || 'Request failed.');
        }
        if (data === null || typeof data !== 'object') throw new ApiError(502, 'BAD_JSON', 'Unreadable reply.');
        return data;
      });
    }, function () {
      clearTimeout(timer);
      throw new ApiError(0, 'NETWORK', 'Could not reach the server.');
    });
  }

  function showState(text, isError) {
    var n = $('state');
    n.className = 'state' + (isError ? ' error' : '');
    n.textContent = text;
    n.hidden = !text;
  }
  var noticeKind = '';
  function showNotice(text, kind) {
    var n = $('notice');
    noticeKind = text ? (kind || 'conn') : '';
    if (n.textContent !== text) n.textContent = text;
    n.hidden = !text;
  }

  function addBubble(m, isSending) {
    var log = $('messages');
    var stick = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
    var sender = Object.prototype.hasOwnProperty.call(SENDER_LABEL, m.sender) ? m.sender : 'agent';
    var b = el('div', 'msg from-' + sender + (isSending ? ' sending' : ''));
    b.dir = 'auto';
    if (SENDER_LABEL[sender]) b.appendChild(el('span', 'msg-who', SENDER_LABEL[sender]));
    b.appendChild(el('span', 'msg-text', m.text));
    var time = el('span', 'msg-time', hhmm(m.created_at));
    b.appendChild(time);
    log.appendChild(b);
    if (stick || sender === 'customer') log.scrollTop = log.scrollHeight;
    return { el: b, time: time, sender: sender, text: String(m.text === null || m.text === undefined ? '' : m.text).trim() };
  }

  function syncComposer() {
    var box = $('box');
    var off = blocked || notFound || !loaded;
    if (box.disabled !== off) box.disabled = off;
    var sendOff = off || sending || !box.value.trim();
    if ($('send').disabled !== sendOff) $('send').disabled = sendOff;
    $('typing').hidden = !sending;
  }

  function applyStatus(status) {
    var reason = '';
    if (status === 'opted_out') reason = 'You have opted out, so this chat is closed and no more messages will be sent to you.';
    else if (status === 'closed') reason = 'This conversation is closed. You can no longer send messages here.';
    blocked = !!reason;
    var n = $('blocked');
    if (n.textContent !== reason) n.textContent = reason;
    n.hidden = !reason;
    syncComposer();
  }

  function showNotFound() {
    notFound = true;
    $('messages').replaceChildren($('state'));
    showState('This chat link is not valid or has expired. Please open the link from your latest delivery message.', true);
    showNotice('');
    $('composer').hidden = true;
    $('blocked').hidden = true;
    syncComposer();
  }

  function poll() {
    if (notFound || sending) return Promise.resolve();
    var gen = sendGen;
    var url = '/api/chat/' + idPath + '/messages' + (lastId !== null ? '?after=' + encodeURIComponent(lastId) : '');
    return request(url).then(function (data) {
      if (gen !== sendGen || sending) return;   // a send started meanwhile; the next poll catches up
      if (noticeKind === 'conn') showNotice('');
      var messages = Array.isArray(data.messages) ? data.messages : [];
      messages.forEach(function (m) {
        if (!m || m.id === undefined || m.id === null) return;
        var key = String(m.id);
        if (seen[key]) return;
        seen[key] = true;
        lastId = (typeof m.id === 'number' && typeof lastId === 'number') ? Math.max(lastId, m.id) : m.id;
        // A bubble we already showed from a send gets its server id here instead of a duplicate.
        var text = String(m.text === null || m.text === undefined ? '' : m.text).trim();
        for (var i = 0; i < provisional.length; i++) {
          if (provisional[i].sender === m.sender && provisional[i].text === text) {
            provisional[i].time.textContent = hhmm(m.created_at);
            provisional.splice(i, 1);
            return;
          }
        }
        addBubble(m, false);
      });
      // The server list is the truth: anything still provisional after a non-empty poll would be
      // a duplicate of a message it returned under different text.
      if (messages.length) {
        provisional.forEach(function (p) { p.el.remove(); });
        provisional = [];
      }
      if (!loaded) loaded = true;
      showState($('messages').querySelector('.msg') ? '' : 'No messages yet.', false);
      applyStatus(data.status);
    }, function (e) {
      if (gen !== sendGen) return;
      if (e.http === 404) { showNotFound(); return; }
      if (!loaded) showState('Could not load the chat. Trying again in a few seconds...', true);
      else showNotice('Connection lost. Reconnecting...');
    });
  }

  function makeLoop(fn, ms) {
    var timer = null, running = false, again = false;
    function tick() {
      timer = null;
      running = true;
      fn().catch(function () {}).then(function () {
        running = false;
        if (notFound) return;
        if (again) { again = false; tick(); return; }
        timer = setTimeout(tick, ms);
      });
    }
    return { kick: function () { if (running) { again = true; return; } if (timer !== null) clearTimeout(timer); tick(); } };
  }
  var loop = makeLoop(poll, POLL_MS);

  function send() {
    var box = $('box');
    var text = box.value.trim();
    if (!text || sending || blocked || notFound || !loaded) return;
    sending = true;
    sendGen++;
    showNotice('');
    showState('', false);
    var mine = addBubble({ sender: 'customer', text: text }, true);
    provisional.push(mine);
    box.value = '';
    syncComposer();
    // The reply comes only after the agent has finished acting, which can include a slow write.
    request('/api/conversations/' + idPath + '/messages', { method: 'POST', body: { text: text }, timeout: 60000 })
      .then(function (data) {
        mine.el.classList.remove('sending');
        (Array.isArray(data.messages) ? data.messages : []).forEach(function (m) {
          if (m && m.text) provisional.push(addBubble({ sender: 'agent', text: m.text }, false));
        });
      }, function (e) {
        mine.el.remove();
        provisional = provisional.filter(function (p) { return p !== mine; });
        if (e.http === 404) { showNotFound(); return; }
        if (!box.value) box.value = text;      // never lose what the customer typed
        showNotice('Your message was not sent. Check your connection and press Send again.', 'send');
      })
      .then(function () {
        sending = false;
        syncComposer();
        if (!notFound) { box.focus(); loop.kick(); }
      });
  }

  $('composer').addEventListener('submit', function (ev) { ev.preventDefault(); send(); });
  $('box').addEventListener('input', syncComposer);
  $('box').addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); send(); }
  });

  if (!convId || convId === 'chat') {
    showNotFound();
  } else {
    loop.kick();
  }
})();
