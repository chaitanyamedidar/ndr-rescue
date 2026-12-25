/* Ops console. Vanilla JS, no build step.
   Rules kept throughout: server text goes in through textContent only; the token travels only in
   the X-Console-Token header; polling never rebuilds or clears the composer. */
(function () {
  'use strict';

  var POLL_MS = 3000;
  var METRICS_MS = 15000;
  var TOKEN_KEY = 'consoleToken';

  var STATUS_LABEL = {
    awaiting_reply: 'Awaiting reply', awaiting_confirm: 'Awaiting confirm', resolved: 'Resolved',
    needs_ops: 'Needs ops', human: 'Human', closed: 'Closed', opted_out: 'Opted out'
  };
  var WRITE_STATUSES = ['pending', 'done', 'rejected', 'unknown'];
  var SENDER_LABEL = { customer: 'Customer', agent: 'Bot', human: 'Desk' };
  var LANGUAGE_LABEL = { en: 'English', hinglish: 'Hinglish', hi: 'Hindi', ta: 'Tamil' };

  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }
  function setText(node, text) {
    var t = text === null || text === undefined ? '' : String(text);
    if (node.textContent !== t) node.textContent = t;
  }
  function setHidden(node, hidden) { if (node.hidden !== hidden) node.hidden = hidden; }
  function setDisabled(node, disabled) { if (node.disabled !== disabled) node.disabled = disabled; }

  // ---------- formatting ----------
  function humanize(code) {
    if (code === null || code === undefined || code === '') return '';
    var s = String(code).replace(/_/g, ' ').toLowerCase();
    return s.charAt(0).toUpperCase() + s.slice(1);
  }
  function statusLabel(s) { return STATUS_LABEL[s] || humanize(s) || 'Unknown'; }
  function setStatusBadge(node, status) {
    node.className = 'badge' + (STATUS_LABEL[status] ? ' st-' + status : '');
    setText(node, statusLabel(status));
  }
  function setWriteBadge(node, status) {
    node.className = 'badge' + (WRITE_STATUSES.indexOf(status) >= 0 ? ' ws-' + status : '');
    setText(node, 'Write: ' + humanize(status).toLowerCase());
  }
  function parseTime(iso) {
    if (!iso) return null;
    var d = new Date(iso);
    return isNaN(d.getTime()) ? null : d;
  }
  function pad(n) { return n < 10 ? '0' + n : String(n); }
  function clock(d) { return pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds()); }
  function dateTime(iso) {
    var d = parseTime(iso);
    if (!d) return '';
    return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' }) + ' ' + clock(d);
  }
  function ago(iso, nowIso) {
    var then = parseTime(iso);
    if (!then) return '';
    var now = parseTime(nowIso) || new Date();
    var s = Math.max(0, Math.round((now.getTime() - then.getTime()) / 1000));
    if (s < 60) return s + 's ago';
    if (s < 3600) return Math.floor(s / 60) + 'm ago';
    if (s < 86400) return Math.floor(s / 3600) + 'h ago';
    return Math.floor(s / 86400) + 'd ago';
  }
  function duration(seconds) {
    if (typeof seconds !== 'number' || !isFinite(seconds)) return 'n/a';
    var total = Math.round(seconds);
    var h = Math.floor(total / 3600);
    var m = Math.floor((total % 3600) / 60);
    var s = total % 60;
    return (h ? h + 'h ' : '') + m + 'm ' + s + 's';
  }
  function num(v) { return typeof v === 'number' && isFinite(v) ? String(v) : 'n/a'; }
  function keyValues(obj) {
    if (obj === null || obj === undefined) return '';
    if (typeof obj !== 'object') return String(obj);
    return Object.keys(obj).filter(function (k) { return obj[k] !== null && obj[k] !== undefined; })
      .map(function (k) {
        var v = obj[k];
        return humanize(k).toLowerCase() + ' ' + (typeof v === 'object' ? JSON.stringify(v) : v);
      }).join(', ');
  }

  // ---------- token ----------
  function getToken() {
    try { return sessionStorage.getItem(TOKEN_KEY) || memToken; } catch (e) { return memToken; }
  }
  var memToken = '';
  function storeToken(t) {
    memToken = t;
    try {
      if (t) sessionStorage.setItem(TOKEN_KEY, t); else sessionStorage.removeItem(TOKEN_KEY);
    } catch (e) { /* storage blocked: keep it in memory for this page */ }
  }
  function showTokenPanel(message) {
    setText($('token-msg'), message);
    var wasHidden = $('token-panel').hidden;
    setHidden($('token-panel'), false);
    setHidden($('signout'), true);
    // Do not pull focus away from a message the desk is typing.
    if (wasHidden && document.activeElement !== $('box')) $('token-input').focus();
  }

  // ---------- API client ----------
  function ApiError(http, code, message, status) {
    this.http = http; this.code = code; this.message = message; this.status = status;
  }
  function isConnFailure(e) { return e.http === 0 || e.http >= 500; }

  function api(path, opts) {
    opts = opts || {};
    var token = getToken();
    if (!token) {
      showTokenPanel('Enter the console token to load conversations.');
      return Promise.reject(new ApiError(401, 'NO_TOKEN', 'Enter the console token, then try again.'));
    }
    var ctrl = new AbortController();
    var timer = setTimeout(function () { ctrl.abort(); }, opts.timeout || 10000);
    var headers = { 'X-Console-Token': token, 'Accept': 'application/json' };
    var init = { method: opts.method || 'GET', headers: headers, signal: ctrl.signal, cache: 'no-store' };
    if (opts.body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    return fetch(path, init).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        clearTimeout(timer);
        if (res.status === 401) {
          if (getToken() === token) storeToken('');
          showTokenPanel('The server rejected the console token. Enter it again.');
          throw new ApiError(401, 'UNAUTHORIZED', 'Enter the console token, then try again.');
        }
        if (!res.ok) {
          var er = (data && data.error) || {};
          throw new ApiError(res.status, er.code || 'HTTP_' + res.status,
            er.message || 'The server refused the request (HTTP ' + res.status + ').', er.status);
        }
        if (data === null || typeof data !== 'object') {
          throw new ApiError(502, 'BAD_JSON', 'The server sent a reply that could not be read.');
        }
        return data;
      });
    }, function (err) {
      clearTimeout(timer);
      var timedOut = err && err.name === 'AbortError';
      throw new ApiError(0, timedOut ? 'TIMEOUT' : 'NETWORK',
        timedOut ? 'The server took too long to answer.' : 'Could not reach the server.');
    });
  }

  // ---------- connection notice ----------
  var failing = {};
  var lastOk = null;
  function renderConn() {
    var lost = Object.keys(failing).length > 0;
    if (lost) {
      setText($('conn'), 'Connection lost, last updated ' + (lastOk ? clock(lastOk) : 'never') + '. Retrying...');
    }
    setHidden($('conn'), !lost);
  }
  function pollOk(source) { delete failing[source]; lastOk = new Date(); renderConn(); }
  function pollFailed(source, e) {
    if (isConnFailure(e)) failing[source] = true; else delete failing[source];
    renderConn();
  }

  // A poll loop that never overlaps itself. kick() runs it now (or right after the current run).
  function makeLoop(fn, ms) {
    var timer = null, running = false, again = false;
    function tick() {
      timer = null;
      running = true;
      var p = getToken() ? fn() : Promise.resolve();
      p.catch(function () { /* each loader reports its own errors */ }).then(function () {
        running = false;
        if (again) { again = false; tick(); return; }
        timer = setTimeout(tick, ms);
      });
    }
    return {
      kick: function () {
        if (running) { again = true; return; }
        if (timer !== null) clearTimeout(timer);
        tick();
      }
    };
  }

  // ---------- conversation list ----------
  var filters = { status: '', reason: '', language: '', awb: '' };
  var listSeq = 0;
  var listLoaded = false;
  var rows = {};          // id -> { li, btn, parts }
  var knownReasons = {};
  var sel = null;         // the selected conversation's client state

  function hasFilters() { return !!(filters.status || filters.reason || filters.language || filters.awb); }

  function loadList() {
    var seq = ++listSeq;
    var q = new URLSearchParams();
    Object.keys(filters).forEach(function (k) { if (filters[k]) q.set(k, filters[k]); });
    var qs = q.toString();
    return api('/api/conversations' + (qs ? '?' + qs : '')).then(function (data) {
      if (seq !== listSeq) return;
      pollOk('list');
      listLoaded = true;
      renderList(data);
    }, function (e) {
      if (seq !== listSeq) return;
      pollFailed('list', e);
      if (e.http === 401) {
        if (!listLoaded) showListState('Waiting for the console token.', false);
        return;
      }
      if (!listLoaded) {
        showListState(e.message + ' Could not load conversations; trying again every 3 seconds.', true);
      } else if (!isConnFailure(e)) {
        showListState(e.message, true);
      }
    });
  }

  function showListState(text, isError) {
    var n = $('list-state');
    n.className = 'state' + (isError ? ' error' : '');
    setText(n, text);
    setHidden(n, !text);
  }

  function makeRow(id) {
    var li = el('li');
    var btn = el('button', 'row');
    btn.type = 'button';
    btn.dataset.id = id;
    var top = el('span', 'row-top');
    var parts = {
      awb: el('span', 'row-awb'), status: el('span', 'badge'), meta: el('span', 'row-meta'),
      attn: el('span', 'row-attn'), snippet: el('span', 'row-snippet'), time: el('span', 'row-time')
    };
    top.append(parts.awb, parts.status);
    btn.append(top, parts.meta, parts.attn, parts.snippet, parts.time);
    li.appendChild(btn);
    return { li: li, btn: btn, parts: parts, item: null };
  }

  function updateRow(row, item, serverTime) {
    var p = row.parts;
    row.item = item;
    setText(p.awb, item.awb);
    setStatusBadge(p.status, item.status);
    var meta = [item.brand, humanize(item.reason_code), LANGUAGE_LABEL[item.language] || item.language]
      .filter(Boolean).join(' · ');
    setText(p.meta, meta + (item.source === 'eval' ? ' · eval' : ''));
    var attn = item.attention_reason ? 'Attention: ' + humanize(item.attention_reason).toLowerCase() : '';
    if (!attn && item.last_write && (item.last_write.status === 'pending' || item.last_write.status === 'unknown')) {
      attn = 'Write ' + item.last_write.status + (item.last_write.action ? ': ' + humanize(item.last_write.action).toLowerCase() : '');
    }
    setText(p.attn, attn);
    setHidden(p.attn, !attn);
    var lm = item.last_message;
    setText(p.snippet, lm && lm.text ? (SENDER_LABEL[lm.sender] || humanize(lm.sender)) + ': ' + lm.text : 'No messages yet');
    var since = ago(item.updated_at, serverTime);
    setText(p.time, since ? 'Updated ' + since : '');
    row.btn.classList.toggle('needs-ops', item.status === 'needs_ops');
    markRow(row, item.id);
  }
  function markRow(row, id) {
    if (sel && sel.id === id) row.btn.setAttribute('aria-current', 'true');
    else row.btn.removeAttribute('aria-current');
  }

  function renderList(data) {
    var items = Array.isArray(data.items) ? data.items.slice() : [];
    // The server already sorts needs_ops first; this stable sort only guards that guarantee.
    items = items.map(function (it, i) { return { it: it, i: i }; }).sort(function (a, b) {
      var an = a.it.status === 'needs_ops' ? 0 : 1, bn = b.it.status === 'needs_ops' ? 0 : 1;
      return an - bn || a.i - b.i;
    }).map(function (x) { return x.it; });

    var list = $('conv-list');
    var wanted = [];
    var keep = {};
    items.forEach(function (item) {
      if (item.reason_code) knownReasons[item.reason_code] = true;
      var row = rows[item.id] || (rows[item.id] = makeRow(item.id));
      updateRow(row, item, data.server_time);
      keep[item.id] = true;
      wanted.push(row.li);
    });
    Object.keys(rows).forEach(function (id) { if (!keep[id]) delete rows[id]; });

    // Rows are updated in place; the DOM is reordered only when the order really changed, so a
    // click or keyboard focus on a row survives a poll.
    var same = list.children.length === wanted.length;
    for (var i = 0; same && i < wanted.length; i++) same = list.children[i] === wanted[i];
    if (!same) {
      var focused = document.activeElement && list.contains(document.activeElement) ? document.activeElement : null;
      list.replaceChildren.apply(list, wanted);
      if (focused && list.contains(focused)) focused.focus();
    }

    syncReasonOptions();
    var total = typeof data.total === 'number' ? data.total : items.length;
    setText($('list-count'), total + (total === 1 ? ' conversation' : ' conversations') +
      (items.length < total ? ' (showing ' + items.length + ')' : ''));
    var needs = typeof data.needs_ops_count === 'number' ? data.needs_ops_count : 0;
    setText($('list-needs'), needs + ' need ops');
    setHidden($('list-needs'), needs === 0);
    setHidden($('f-clear'), !hasFilters());
    if (items.length === 0) {
      showListState(hasFilters()
        ? 'No conversations match these filters. Change or clear the filters.'
        : 'No conversations yet. They appear here as soon as customers are contacted.', false);
    } else {
      showListState('', false);
    }
  }

  function syncReasonOptions() {
    var select = $('f-reason');
    var have = {};
    Array.prototype.forEach.call(select.options, function (o) { have[o.value] = true; });
    Object.keys(knownReasons).sort().forEach(function (code) {
      if (have[code]) return;
      var o = el('option', null, humanize(code));
      o.value = code;
      select.appendChild(o);
    });
  }

  function filtersChanged() {
    listSeq++;                       // drop any reply for the old filters
    setHidden($('f-clear'), !hasFilters());
    listLoop.kick();
  }

  // ---------- detail ----------
  var drafts = {};        // conversation id -> unsent text, so switching rows never loses typing

  function selectConversation(item) {
    if (sel && sel.id === item.id) return;
    if (sel) drafts[sel.id] = $('box').value;
    var previous = sel;
    sel = {
      id: item.id, awb: item.awb, source: item.source, conv: null, lastId: null, seen: {},
      loaded: false, actionSeq: 0, taking: false, releasing: false, sending: false
    };
    if (previous && rows[previous.id]) markRow(rows[previous.id], previous.id);
    if (rows[item.id]) markRow(rows[item.id], item.id);

    $('d-messages').replaceChildren();
    $('box').value = drafts[item.id] || '';
    setText($('action-error'), '');
    setHidden($('detail-body'), true);
    showDetailState('Loading conversation ' + item.awb + '...', false);
    syncComposer();
    detailLoop.kick();
    loadTimeline();
  }

  function showDetailState(text, isError) {
    var n = $('detail-state');
    n.className = 'state' + (isError ? ' error' : '');
    setText(n, text);
    setHidden(n, !text);
  }

  function loadDetail() {
    var s = sel;
    if (!s) return Promise.resolve();
    var startSeq = s.actionSeq;
    var url = '/api/conversations/' + encodeURIComponent(s.id) +
      (s.lastId !== null ? '?after=' + encodeURIComponent(s.lastId) : '');
    return api(url).then(function (data) {
      if (s !== sel) return;
      pollOk('detail');
      // A takeover, release or send ran meanwhile: this reply may carry the older status. Skip it;
      // nothing is lost because lastId has not moved.
      if (s.actionSeq !== startSeq || s.taking || s.releasing || s.sending) return;
      applyDetail(s, data);
    }, function (e) {
      if (s !== sel) return;
      pollFailed('detail', e);
      if (s.loaded || e.http === 401) return;
      if (e.http === 404) showDetailState('This conversation was not found. Pick another one from the list.', true);
      else showDetailState(e.message + ' Could not load this conversation; trying again every 3 seconds.', true);
    });
  }

  function applyDetail(s, data) {
    var conv = s.conv || {};
    Object.keys(data).forEach(function (k) { if (k !== 'messages') conv[k] = data[k]; });
    s.conv = conv;
    if (conv.awb) s.awb = conv.awb;
    if (!s.loaded) {
      s.loaded = true;
      showDetailState('', false);
      setHidden($('detail-body'), false);
    }
    renderHeader(s);
    appendMessages(s, data.messages);
    syncComposer();
  }

  function renderHeader(s) {
    var c = s.conv;
    setText($('d-awb'), c.awb || s.awb);
    setStatusBadge($('d-status'), c.status);
    $('d-chatlink').href = '/chat/' + encodeURIComponent(s.id);
    setText($('d-brand'), c.brand || 'Not given');
    setText($('d-reason'), humanize(c.reason_code) || 'Not given');
    setText($('d-language'), LANGUAGE_LABEL[c.language] || c.language || 'Not detected');
    setText($('d-name'), c.customer_name || 'Not given');
    var a = c.address;
    var addr = a && typeof a === 'object'
      ? [a.line1, a.landmark, a.city, a.pincode].filter(Boolean).join(', ') : '';
    setText($('d-address'), addr || 'Not given');
    var p = c.open_proposal;
    setText($('d-proposal'), p
      ? humanize(p.action) + (keyValues(p.payload) ? ': ' + keyValues(p.payload) : '') +
        (p.revision !== null && p.revision !== undefined ? ' (revision ' + p.revision + ')' : '')
      : 'None');
    setText($('d-next'), keyValues(c.next_attempt) || 'None');
    var w = c.last_write;
    setText($('d-write'), w ? humanize(w.action) || 'Write' : 'None');
    setHidden($('d-write-badge'), !w);
    if (w) setWriteBadge($('d-write-badge'), w.status);
    setText($('d-attn'), c.attention_reason ? humanize(c.attention_reason) : 'None');

    var human = c.status === 'human';
    var took = parseTime(c.taken_over_at);
    setText($('b-human'), 'Desk has taken over' + (took ? ' at ' + clock(took) : '') +
      '. The bot is silent until you release this conversation.');
    setHidden($('b-human'), !human);
    setHidden($('b-opted'), c.status !== 'opted_out');
    var action = w && w.action ? ' (' + humanize(w.action).toLowerCase() + ')' : '';
    setText($('b-pending'), 'A write to the TMS' + action + ' is pending. Wait for it to finish before promising the customer anything.');
    setHidden($('b-pending'), !(w && w.status === 'pending'));
    setText($('b-unknown'), 'A write to the TMS' + action + ' has an unknown result. Check the timeline and the TMS before confirming anything to the customer.');
    setHidden($('b-unknown'), !(w && w.status === 'unknown'));
  }

  function bubble(m) {
    var known = SENDER_LABEL[m.sender];
    var b = el('div', 'msg from-' + (known ? m.sender : 'agent'));
    b.dir = 'auto';
    b.append(el('span', 'msg-who', known || humanize(m.sender)), el('span', 'msg-text', m.text));
    var t = parseTime(m.created_at);
    b.appendChild(el('span', 'msg-time', t ? clock(t) : ''));
    return b;
  }

  function appendMessages(s, messages, fromSend) {
    if (!Array.isArray(messages)) return;
    var log = $('d-messages');
    var stick = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
    var added = 0;
    messages.forEach(function (m) {
      if (!m || m.id === undefined || m.id === null) return;
      var key = String(m.id);
      if (s.seen[key]) return;
      s.seen[key] = true;
      // A message returned by Send does not move the cursor: a customer message with a lower id
      // may not have been polled yet.
      if (!fromSend) s.lastId = (typeof m.id === 'number' && typeof s.lastId === 'number') ? Math.max(s.lastId, m.id) : m.id;
      log.appendChild(bubble(m));
      added++;
    });
    if (added && (stick || fromSend)) log.scrollTop = log.scrollHeight;
  }

  // Only toggles attributes on the fixed composer elements. It never touches box.value.
  function syncComposer() {
    var box = $('box'), s = sel;
    var status = s && s.conv ? s.conv.status : null;
    var human = status === 'human';
    setDisabled(box, !human);
    setDisabled($('send'), !human || !s || s.sending || !box.value.trim());
    setText($('send'), s && s.sending ? 'Sending...' : 'Send');
    setHidden($('takeover'), human);
    setDisabled($('takeover'), !status || status === 'opted_out' || s.taking);
    setText($('takeover'), s && s.taking ? 'Taking over...' : 'Take over');
    setHidden($('release'), !human);
    setDisabled($('release'), !s || s.releasing);
    setText($('release'), s && s.releasing ? 'Releasing...' : 'Release to bot');
    setText($('hint'), human
      ? 'Enter sends, Shift+Enter adds a new line.'
      : status === 'opted_out'
        ? 'The customer opted out, so this conversation cannot be taken over or messaged.'
        : 'Take over to write to the customer. The bot keeps replying until you do.');
  }

  function runAction(flag, request, onDone) {
    var s = sel;
    if (!s || !s.conv || s[flag]) return;
    s[flag] = true;
    s.actionSeq++;
    setText($('action-error'), '');
    syncComposer();
    request(s).then(function (data) {
      if (data.status) s.conv.status = data.status;
      if ('taken_over_at' in data) s.conv.taken_over_at = data.taken_over_at;
      return data;
    }).then(function (data) {
      finish();
      if (s === sel) onDone(s, data);
    }, function (e) {
      if (e.status) s.conv.status = e.status;    // the error shape carries the real status
      finish();
      if (s === sel) setText($('action-error'), e.message);
    });
    function finish() {
      s[flag] = false;
      s.actionSeq++;
      if (s === sel) { renderHeader(s); syncComposer(); }
      listLoop.kick();
    }
  }

  function takeover() {
    runAction('taking', function (s) {
      return api('/api/conversations/' + encodeURIComponent(s.id) + '/takeover', { method: 'POST', timeout: 30000 });
    }, function () { $('box').focus(); });
  }
  function release() {
    runAction('releasing', function (s) {
      return api('/api/conversations/' + encodeURIComponent(s.id) + '/release', { method: 'POST' });
    }, function () { $('takeover').focus(); });
  }
  function sendMessage() {
    var box = $('box');
    var text = box.value.trim();
    if (!text) return;
    runAction('sending', function (s) {
      return api('/api/conversations/' + encodeURIComponent(s.id) + '/agent-messages',
        { method: 'POST', body: { text: text }, timeout: 20000 }).then(function (data) {
        // Sent after the desk moved to another row: drop the saved draft so it is not sent twice.
        if (s !== sel && (drafts[s.id] || '').trim() === text) delete drafts[s.id];
        return data;
      });
    }, function (s, data) {
      // Clear only what was sent; anything typed since stays in the box.
      if (box.value.trim() === text) box.value = '';
      delete drafts[s.id];
      if (data.message) appendMessages(s, [data.message], true);
      syncComposer();
      box.focus();
    });
  }

  // ---------- timeline (on open and on Refresh only; never polled) ----------
  var tlSeq = 0;
  function showTimelineState(text, isError) {
    var n = $('tl-state');
    n.className = 'state' + (isError ? ' error' : '');
    setText(n, text);
    setHidden(n, !text);
  }
  function loadTimeline() {
    var s = sel;
    if (!s) return;
    var seq = ++tlSeq;
    var btn = $('tl-refresh');
    setDisabled(btn, true);
    setText(btn, 'Loading...');
    if (s.timelineFor !== s.awb) {
      $('tl-list').replaceChildren();
      setHidden($('tl-meta'), true);
    }
    showTimelineState('Loading timeline for ' + s.awb + '...', false);
    api('/api/shipments/' + encodeURIComponent(s.awb) + '/timeline', { timeout: 20000 }).then(function (data) {
      if (seq !== tlSeq) return;
      s.timelineFor = s.awb;
      renderTimeline(s, data);
      done();
    }, function (e) {
      if (seq !== tlSeq) return;
      showTimelineState(e.message + ' The timeline did not load' +
        (s.timelineFor === s.awb ? '; the events below are from the last successful load' : '') +
        '. Press Refresh to try again.', true);
      done();
    });
    function done() { setDisabled(btn, false); setText(btn, 'Refresh'); }
  }
  function renderTimeline(s, data) {
    var items = Array.isArray(data.items) ? data.items : [];
    var fetched = parseTime(data.tms_fetched_at);
    var meta = 'AWB ' + s.awb + ' · ' + items.length + (items.length === 1 ? ' event' : ' events') + ' · ' +
      (fetched ? 'TMS data fetched ' + dateTime(data.tms_fetched_at) : 'TMS data not fetched');
    if (s.source === 'eval') meta += ' · Eval conversation: only our own events are shown';
    setText($('tl-meta'), meta);
    setHidden($('tl-meta'), false);
    var nodes = items.map(function (ev) {
      var li = el('li', 'tl-item');
      var top = el('div', 'tl-top');
      top.appendChild(el('span', null, dateTime(ev.at) || 'Time not given'));
      var isTms = ev.source === 'tms';
      top.appendChild(el('span', 'badge ' + (isTms ? 'src-tms' : 'src-ours'), isTms ? 'TMS' : ev.source === 'ours' ? 'Ours' : humanize(ev.source)));
      if (ev.write_status) {
        var wb = el('span', 'badge');
        setWriteBadge(wb, ev.write_status);
        top.appendChild(wb);
      }
      if (ev.revision !== null && ev.revision !== undefined) top.appendChild(el('span', null, 'rev ' + ev.revision));
      li.append(top, el('div', 'tl-type', ev.type), el('div', 'tl-summary', ev.summary));
      return li;
    });
    var list = $('tl-list');
    list.replaceChildren.apply(list, nodes);
    showTimelineState(items.length ? '' : 'No events recorded for this shipment yet.', false);
  }

  // ---------- metrics ----------
  var includeEval = false;
  var metricsSeq = 0;
  var metricsLoaded = false;
  function loadMetrics() {
    var seq = ++metricsSeq;
    return api('/api/metrics?include_eval=' + (includeEval ? 'true' : 'false')).then(function (m) {
      if (seq !== metricsSeq) return;
      pollOk('metrics');
      metricsLoaded = true;
      $('metrics').classList.remove('stale');
      setText($('m-contacted'), num(m.contacted));
      setText($('m-replied'), num(m.replied));
      setText($('m-resolved'), num(m.resolved));
      setText($('m-rescued'), num(m.rescued));
      setText($('m-rescued-pct'), typeof m.rescued_pct === 'number' ? m.rescued_pct.toFixed(1) + '%' : 'n/a');
      setText($('m-median'), duration(m.median_resolve_seconds));
      setText($('m-needs-ops'), num(m.needs_ops_open));
      setText($('m-pending'), num(m.pending_writes));
      setText($('m-cost'), typeof m.cost_inr_per_rescue === 'number' ? '\u20B9' + m.cost_inr_per_rescue.toFixed(2) : 'n/a');
      $('t-needs-ops').classList.toggle('alert', m.needs_ops_open > 0);
      $('t-pending').classList.toggle('alert', m.pending_writes > 0);
      setText($('m-context'), 'n = ' + num(m.n) + ' conversations since ' + (dateTime(m.since) || 'start') +
        (includeEval ? ', eval included' : ', eval excluded') + '. Rescued means scheduled in the TMS, not delivered.');
      $('m-context').className = 'muted small';
    }, function (e) {
      if (seq !== metricsSeq) return;
      pollFailed('metrics', e);
      if (e.http === 401) return;
      $('metrics').classList.add('stale');
      setText($('m-context'), e.message + (metricsLoaded
        ? ' Metrics below are from the last successful load; retrying every 15 seconds.'
        : ' Metrics did not load; retrying every 15 seconds.'));
      $('m-context').className = 'error-text small';
    });
  }

  // ---------- wiring ----------
  var listLoop = makeLoop(loadList, POLL_MS);
  var detailLoop = makeLoop(loadDetail, POLL_MS);
  var metricsLoop = makeLoop(loadMetrics, METRICS_MS);

  $('token-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var value = $('token-input').value.trim();
    if (!value) return;
    storeToken(value);
    $('token-input').value = '';
    setHidden($('token-panel'), true);
    setHidden($('signout'), false);
    if (!listLoaded) showListState('Loading conversations...', false);
    listLoop.kick(); detailLoop.kick(); metricsLoop.kick();
    if (sel && sel.timelineFor !== sel.awb) loadTimeline();
  });
  $('signout').addEventListener('click', function () {
    storeToken('');
    showTokenPanel('Token cleared. Enter the console token to keep working.');
  });

  $('conv-list').addEventListener('click', function (ev) {
    var btn = ev.target.closest ? ev.target.closest('button.row') : null;
    if (!btn) return;
    var row = rows[btn.dataset.id];
    if (row && row.item) selectConversation(row.item);
  });

  $('filters').addEventListener('submit', function (ev) { ev.preventDefault(); });
  ['status', 'reason', 'language'].forEach(function (k) {
    $('f-' + k).addEventListener('change', function (ev) { filters[k] = ev.target.value; filtersChanged(); });
  });
  var awbTimer = null;
  $('f-awb').addEventListener('input', function (ev) {
    var value = ev.target.value.trim();
    clearTimeout(awbTimer);
    awbTimer = setTimeout(function () {
      if (filters.awb === value) return;
      filters.awb = value;
      filtersChanged();
    }, 300);
  });
  $('f-clear').addEventListener('click', function () {
    clearTimeout(awbTimer);
    filters = { status: '', reason: '', language: '', awb: '' };
    $('f-status').value = ''; $('f-reason').value = ''; $('f-language').value = ''; $('f-awb').value = '';
    filtersChanged();
  });

  $('takeover').addEventListener('click', takeover);
  $('release').addEventListener('click', release);
  $('composer').addEventListener('submit', function (ev) { ev.preventDefault(); sendMessage(); });
  $('box').addEventListener('input', syncComposer);
  $('box').addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); sendMessage(); }
  });
  $('tl-refresh').addEventListener('click', loadTimeline);
  $('m-eval').addEventListener('change', function (ev) {
    includeEval = ev.target.checked;
    metricsSeq++;
    metricsLoop.kick();
  });

  syncComposer();
  if (getToken()) {
    setHidden($('signout'), false);
  } else {
    showListState('Waiting for the console token.', false);
    setText($('m-context'), 'Waiting for the console token.');
    showTokenPanel('Enter the console token to load conversations.');
  }
  listLoop.kick(); detailLoop.kick(); metricsLoop.kick();
})();
