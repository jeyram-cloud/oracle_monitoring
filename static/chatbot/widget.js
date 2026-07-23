/* Oracle AI Assistant — floating chat widget
 *
 * Loaded by every page that includes templates/_chat_widget.html.
 * Talks to /api/chat/widget/{models,containers,ask}.
 */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const bubble   = $('chat-bubble');
  const panel    = $('chat-panel');
  const closeBtn = $('chat-close');
  const clearBtn = $('chat-clear');
  const form     = $('chat-form');
  const input    = $('chat-input');
  const log      = $('chat-log');
  const statusEl = $('chat-status');
  const modelSel = $('chat-model');
  const contSel  = $('chat-container');
  const sendBtn  = $('chat-send');

  if (!bubble || !panel) return;  // not on this page

  const STORAGE_KEY = 'oracle_chat_widget_v1';
  let history = loadHistory();

  // Auto-resize the textarea.
  input.addEventListener('input', () => {
    input.style.height = 'auto';
    input.style.height = Math.min(140, input.scrollHeight) + 'px';
  });

  // Enter to send, Shift+Enter for newline.
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      form.requestSubmit();
    }
  });

  // Open / close.
  function openPanel()  { panel.setAttribute('aria-hidden', 'false'); bubble.setAttribute('aria-expanded', 'true'); setTimeout(() => input.focus(), 50); }
  function closePanel() { panel.setAttribute('aria-hidden', 'true');  bubble.setAttribute('aria-expanded', 'false'); }
  bubble.addEventListener('click', () => panel.getAttribute('aria-hidden') === 'true' ? openPanel() : closePanel());
  closeBtn.addEventListener('click', closePanel);

  // Clear history.
  clearBtn.addEventListener('click', () => {
    history = [];
    saveHistory();
    log.innerHTML = '';
    appendBot('Hi! I can run read-only SQL against the database you pick from the dropdown above. Ask me anything about tablespaces, sessions, SQL, waits, memory, redo, undo, indexes, etc.');
  });

  // Suggestion chips.
  document.querySelectorAll('.chat-chip').forEach((c) => {
    c.addEventListener('click', () => {
      input.value = c.dataset.q || c.textContent.trim();
      input.dispatchEvent(new Event('input'));
      form.requestSubmit();
    });
  });

  // Status bar.
  function setStatus(cls, text) {
    statusEl.className = 'chat-status ' + cls;
    statusEl.querySelector('.text').textContent = text;
  }

  // Render a message.
  function appendMsg(role, payload) {
    const wrap = document.createElement('div');
    wrap.className = 'chat-msg ' + role;
    const bub = document.createElement('div');
    bub.className = 'chat-bubble ' + (role === 'user' ? 'user-bubble' : (role === 'error' ? 'error-bubble' : 'bot-bubble'));
    bub.innerHTML = payload;
    wrap.appendChild(bub);
    log.appendChild(wrap);
    log.scrollTop = log.scrollHeight;
  }

  function appendUser(text) {
    const safe = escapeHtml(text);
    history.push({ role: 'user', content: text });
    saveHistory();
    appendMsg('user', safe);
  }

  function appendBot(text) {
    const html = renderBotText(text || '');
    history.push({ role: 'assistant', content: text || '' });
    saveHistory();
    appendMsg('bot', html);
    wireCopyButtons();
  }

  function appendError(text) {
    const safe = escapeHtml(text || '');
    history.push({ role: 'assistant', content: '[error] ' + (text || '') });
    saveHistory();
    appendMsg('error', '⚠️ ' + safe);
  }

  function appendThinking() {
    const wrap = document.createElement('div');
    wrap.className = 'chat-msg bot';
    wrap.id = 'chat-typing-row';
    wrap.innerHTML = '<div class="chat-bubble bot-bubble"><div id="chat-typing"><span></span><span></span><span></span></div></div>';
    log.appendChild(wrap);
    log.scrollTop = log.scrollHeight;
  }
  function removeThinking() {
    const r = $('chat-typing-row');
    if (r) r.remove();
  }

  function renderBotText(text) {
    if (!text) return '<i style="color:var(--fg-mute,#6e7681)">(empty reply)</i>';
    // Split by fenced code blocks first; the rest is markdown-lite.
    const out = [];
    let i = 0;
    const fenceRe = /```([a-zA-Z]*)\n([\s\S]*?)```/g;
    let m;
    let last = 0;
    while ((m = fenceRe.exec(text)) !== null) {
      out.push(renderInline(text.slice(last, m.index)));
      out.push('<pre class="' + (m[1] || 'sql') + '"><button class="copy-btn" data-copy>Copy</button><code>' + highlightSql(m[2]) + '</code></pre>');
      last = m.index + m[0].length;
    }
    out.push(renderInline(text.slice(last)));
    return out.join('');
  }

  function renderInline(s) {
    return escapeHtml(s)
      .replace(/\*\*(.+?)\*\*/g, '<b>$1</b>')
      .replace(/\*(.+?)\*/g, '<i>$1</i>')
      .replace(/`([^`]+)`/g, '<span class="kv">$1</span>')
      .replace(/\n/g, '<br>');
  }

  function highlightSql(sql) {
    const KW = ['select','from','where','and','or','not','in','is','null','order','by','group','having','union','all','join','left','right','inner','outer','full','on','as','case','when','then','else','end','with','distinct','fetch','first','next','rows','only','limit','offset','desc','asc','between','like','exists','any','some','into','dual','partition','over','partition','by','tablespace','view','index','table','column','columns','function'];
    const safe = escapeHtml(sql);
    let out = safe;
    out = out.replace(/(--[^\n]*)/g, '<span class="cm">$1</span>');
    out = out.replace(/('[^']*'|"[^"]*")/g, '<span class="str">$1</span>');
    out = out.replace(/\b(\d+(\.\d+)?)\b/g, '<span class="num">$1</span>');
    out = out.replace(/\b([a-zA-Z_][a-zA-Z0-9_$#]*)\b/g, function (_m, w) {
      return KW.indexOf(w.toLowerCase()) >= 0 ? '<span class="kw">' + w + '</span>' : '<span class="ident">' + w + '</span>';
    });
    return out;
  }

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function wireCopyButtons() {
    log.querySelectorAll('button[data-copy]').forEach((b) => {
      if (b.dataset.bound) return;
      b.dataset.bound = '1';
      b.addEventListener('click', (e) => {
        e.stopPropagation();
        const code = b.parentElement.querySelector('code');
        if (!code) return;
        const text = code.textContent;
        navigator.clipboard && navigator.clipboard.writeText(text);
        const old = b.textContent;
        b.textContent = 'Copied';
        setTimeout(() => { b.textContent = old; }, 1200);
      });
    });
  }

  // Persist chat history across page reloads (NOT the same as the old chatbot's
  // per-session feature; this is just a single rolling buffer of the last 20
  // turns so the bubble's chat state survives F5).
  function loadHistory() {
    try {
      const raw = sessionStorage.getItem(STORAGE_KEY) || localStorage.getItem(STORAGE_KEY);
      if (!raw) return [];
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed.slice(-20) : [];
    } catch (_) { return []; }
  }
  function saveHistory() {
    try {
      const trimmed = history.slice(-20);
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify(trimmed));
      try { localStorage.setItem(STORAGE_KEY, JSON.stringify(trimmed)); } catch (_) {}
    } catch (_) {}
  }

  // Restore history.
  if (history.length) {
    history.forEach((m) => {
      if (m.role === 'user') appendMsg('user', escapeHtml(m.content));
      else                   appendMsg('bot',  renderBotText(m.content || ''));
    });
    wireCopyButtons();
  } else {
    appendBot('Hi! I can run read-only SQL against the database you pick from the dropdown above. Ask me anything about tablespaces, sessions, SQL, waits, memory, redo, undo, indexes, etc.');
  }

  // Load model + container dropdowns.
  function fillModels() {
    fetch('/api/chat/widget/models').then((r) => r.json()).then((j) => {
      const list = (j.models || []).map((m) => m.name);
      const def = j.default || (list[0] || 'llama3');
      modelSel.innerHTML = list.map((n) => '<option value="' + escapeHtml(n) + '"' + (n === def ? ' selected' : '') + '>' + escapeHtml(n) + '</option>').join('') || '<option>llama3</option>';
      // The container selector gets filled from /api/chat/widget/containers.
    }).catch(() => { modelSel.innerHTML = '<option>llama3</option>'; });
  }
  function fillContainers() {
    fetch('/api/chat/widget/containers').then((r) => r.json()).then((j) => {
      const list = [{ id: 'default', display_name: 'default' }].concat(j.containers || []);
      const urlParam = new URL(window.location.href).searchParams.get('container');
      const sel = urlParam || (window.__CHAT_DEFAULT_CONTAINER__ || 'default');
      contSel.innerHTML = list.map((c) => '<option value="' + escapeHtml(c.id) + '"' + (c.id === sel ? ' selected' : '') + '>' + escapeHtml(c.display_name || c.id) + '</option>').join('');
    }).catch(() => { contSel.innerHTML = '<option value="default">default</option>'; });
  }
  fillModels(); fillContainers();

  // Submit.
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const q = (input.value || '').trim();
    if (!q) return;
    appendUser(q);
    input.value = '';
    input.style.height = 'auto';
    sendBtn.disabled = true;
    setStatus('thinking', 'Thinking…');
    appendThinking();
    try {
      const r = await fetch('/api/chat/widget/ask', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          message: q,
          container: contSel.value || 'default',
          model: modelSel.value || '',
          history: history.slice(-6),
        }),
      });
      const j = await r.json();
      removeThinking();
      if (j.error) {
        appendError(j.error);
        setStatus('error', 'Error');
      } else if (j.mode === 'bind_prompt') {
        const card = renderBindCard(j);
        history.push({ role: 'assistant', content: '[bind_prompt] ' + (j.sql || '') });
        saveHistory();
        appendMsg('bot', card);
        wireBubbleBindForms();
        setStatus('ok', `Bind values needed (${(j.bind_inputs || []).length})`);
      } else if (j.mode === 'script_meta' && j.setup_run) {
        const card = renderSetupRunCard(j);
        history.push({ role: 'assistant', content: '[setup_run] ' + (j.setup_run.shortcut || '') });
        saveHistory();
        appendMsg('bot', card);
        wireBubbleSetupRunForms();
        setStatus('ok', 'Setup script ready to run');
      } else if (j.mode === 'sql' && (j.row_count || j.columns || j.sql)) {
        // Render the result card with SQL + table + analysis.
        const card = renderSqlCard(j);
        history.push({ role: 'assistant', content: '[sql] ' + (j.sql || '') });
        saveHistory();
        appendMsg('bot', card);
        wireCopyButtons();
        setStatus('ok', `Ready · ${j.row_count} row(s) · ${j.elapsed_ms || 0}ms`);
      } else {
        appendBot(j.reply || '(no answer produced)');
        setStatus('ok', 'Ready');
      }
    } catch (err) {
      removeThinking();
      appendError(String(err && err.message || err));
      setStatus('error', 'Request failed');
    } finally {
      sendBtn.disabled = false;
      input.focus();
    }
  });

  function renderSqlCard(j) {
    const sql = j.sql || '';
    const cols = j.columns || [];
    const rows = j.rows || [];
    const analysis = j.reply || '';
    const meta = [
      ['Mode', j.mode || 'sql'],
      ['Container', j.container || ''],
      ['Model', j.model || ''],
      ['Rows', String(j.row_count || 0)],
      ['Elapsed', (j.elapsed_ms || 0) + 'ms'],
    ];
    let html = '<div><b>SQL</b> (' + (sql ? sql.length + ' chars' : 'empty') + ')</div>';
    html += '<pre class="sql"><button class="copy-btn" data-copy>Copy</button><code>' + highlightSql(sql) + '</code></pre>';
    if (analysis) {
      html += '<div style="margin-top:6px"><b>Analysis</b></div>';
      html += renderBotText(analysis);
    }
    if (cols.length) {
      html += '<div style="margin-top:6px"><b>Result</b></div>';
      html += '<div class="scroll-x"><table><thead><tr>';
      cols.forEach((c) => { html += '<th>' + escapeHtml(c) + '</th>'; });
      html += '</tr></thead><tbody>';
      const cap = Math.min(rows.length, 200);
      for (let i = 0; i < cap; i++) {
        html += '<tr>';
        const r = rows[i] || [];
        cols.forEach((_c, ci) => {
          const v = r[ci];
          const isNull = (v === null || v === undefined || v === '');
          html += '<td class="' + (isNull ? 'null' : (typeof v === 'number' || (!isNaN(parseFloat(v)) && isFinite(v)) && /^-?\d/.test(String(v).trim()) ? 'num' : '')) + '">' + (isNull ? '<i>NULL</i>' : escapeHtml(String(v))) + '</td>';
        });
        html += '</tr>';
      }
      html += '</tbody></table>';
      if (rows.length > cap) {
        html += '<div class="row-meta">showing first ' + cap + ' of ' + rows.length + ' rows</div>';
      } else {
        html += '<div class="row-meta">' + rows.length + ' row(s)</div>';
      }
      html += '</div>';
    } else {
      html += '<div class="row-meta">no rows returned</div>';
    }
    html += '<div class="meta">';
    meta.forEach(([k, v]) => { html += '<span><b>' + escapeHtml(k) + ':</b> ' + escapeHtml(v) + '</span>'; });
    html += '</div>';
    return html;
  }
  function renderBindCard(j) {
    const sql = j.sql || '';
    const inputs = j.bind_inputs || [];
    const meta = [
      ['Mode', j.mode || 'bind_prompt'],
      ['Container', j.container || ''],
      ['Model', j.model || ''],
    ];
    let html = '<div style="margin-bottom:4px"><b>Bind Variables</b> &middot; '
             + inputs.length + ' needed</div>';
    html += '<div style="opacity:0.85;margin-bottom:6px">'
         + 'The generated SQL needs ' + inputs.length + ' bind variables. '
         + 'Fill in the values below and press <b>Run with binds</b>.</div>';
    if (sql) {
      html += '<div><b>SQL</b> (' + sql.length + ' chars)</div>';
      html += '<pre class="sql"><button class="copy-btn" data-copy>Copy</button><code>'
           + highlightSql(sql) + '</code></pre>';
    }
    html += '<form class="bubble-bind-form" data-bind-form="" '
         + 'data-sql="' + encodeURIComponent(sql) + '" '
         + 'data-vars="' + encodeURIComponent(JSON.stringify(inputs)) + '">';
    inputs.forEach((b) => {
      const ph = b.placeholder || ('value for ' + (b.label || b.name));
      html += '<div class="bubble-bind-row">'
           + '<label class="bubble-bind-label">'
           + escapeHtml(b.label || ('&' + b.name)) + '</label>'
           + '<input class="bubble-bind-input" type="text" name="' + escapeHtml(b.name) + '" '
           + 'placeholder="' + escapeHtml(ph) + '" autocomplete="off">'
           + '</div>';
    });
    html += '<div class="bubble-bind-actions">'
         + '<button type="submit" class="bubble-bind-run">Run with binds ▶</button>'
         + '</div></form>';
    html += '<div class="meta">';
    meta.forEach(([k, v]) => {
      html += '<span><b>' + escapeHtml(k) + ':</b> ' + escapeHtml(v) + '</span>';
    });
    html += '</div>';
    return html;
  }

  function wireBubbleBindForms() {
    document.querySelectorAll('.bubble-bind-form').forEach((form) => {
      if (form.dataset.bound === '1') return;
      form.dataset.bound = '1';
      form.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        if (form.dataset.running === '1') return;
        form.dataset.running = '1';
        const runBtn = form.querySelector('.bubble-bind-run');
        if (runBtn) {
          runBtn.disabled = true;
          runBtn.textContent = 'Running…';
        }
        const sql = form.dataset.sql ? decodeURIComponent(form.dataset.sql) : '';
        const vars = form.dataset.vars ? JSON.parse(decodeURIComponent(form.dataset.vars)) : [];
        const binds = {};
        form.querySelectorAll('.bubble-bind-input').forEach((inp) => {
          binds[inp.name] = inp.value;
        });
        const userSummary = Object.keys(binds)
          .map((k) => `${k}=${binds[k] || '(empty)'}`).join(', ');
        appendUser('Run with binds: ' + userSummary);
        setStatus('thinking', 'Running…');
        appendThinking();
        try {
          const r = await fetch('/api/chat/widget/ask', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              message: 'Run with binds: ' + userSummary,
              container: contSel.value || 'default',
              model: modelSel.value || '',
              binds: binds,
              pending_sql: sql,
              pending_vars: vars,
            }),
          });
          const j = await r.json();
          removeThinking();
          if (j.error) {
            appendError(j.error);
            setStatus('error', 'Error');
          } else if (j.mode === 'sql' && (j.row_count || j.columns || j.sql)) {
            const card = renderSqlCard(j);
            history.push({ role: 'assistant', content: '[sql] ' + (j.sql || '') });
            saveHistory();
            appendMsg('bot', card);
            wireCopyButtons();
            setStatus('ok', `Ready · ${j.row_count} row(s) · ${j.elapsed_ms || 0}ms`);
          } else {
            appendBot(j.reply || '(no answer produced)');
            setStatus('ok', 'Ready');
          }
        } catch (err) {
          removeThinking();
          appendError(String(err && err.message || err));
          setStatus('error', 'Request failed');
        } finally {
          if (runBtn) {
            runBtn.disabled = false;
            runBtn.textContent = 'Run with binds ▶';
          }
          form.dataset.running = '0';
        }
      });
    });
  }

  // Render a setup-script card with a "Run via SQL*Plus" button.  The
  // form posts to /api/chat/setup_run and streams the stdout back into
  // the bubble when it returns.
  function renderSetupRunCard(j) {
    const setup = j.setup_run || {};
    const sc = setup.shortcut || '';
    const meta = j.script_meta || {};
    let html = '<div class="card setup-card">';
    html += '<div class="card-head">' +
            '<span class="tag tag-setup">⚙️ Setup Script</span>' +
            '<span class="muted">' + escapeHtml(sc) + '</span>' +
            '</div>';
    if (j.reply) {
      html += '<div style="margin-top:6px">' + renderBotText(j.reply) + '</div>';
    }
    html += '<div style="margin-top:8px"><b>SQL*Plus will run</b></div>';
    html += '<pre class="cmd"><code>' + escapeHtml(setup.command || 'docker exec ' + (setup.docker_name || '') + ' sqlplus … @' + (setup.script_path || '').split('/').pop()) + '</code></pre>';
    html += '<form class="setup-run-form" data-setup-run ' +
            'data-shortcut="' + escapeAttr(sc) + '" ' +
            'data-container="' + escapeAttr(setup.container || '') + '">';
    html += '<label class="bind-row"><span class="bind-label">Username</span>' +
            '<input class="bind-input" name="username" value="' + escapeAttr(setup.username || 'system') + '" /></label>';
    html += '<label class="bind-row"><span class="bind-label">Password</span>' +
            '<input class="bind-input" name="password" value="' + escapeAttr(setup.password || 'Welcome123') + '" type="password" /></label>';
    html += '<label class="bind-row"><span class="bind-label">Service</span>' +
            '<input class="bind-input" name="service" value="' + escapeAttr(setup.service_name || 'FREEPDB1') + '" /></label>';
    html += '<label class="bind-row"><span class="bind-label">Timeout (s)</span>' +
            '<input class="bind-input" name="timeout" value="600" /></label>';
    html += '<div class="bind-actions">' +
            '<button type="submit" class="primary setup-run-btn">Run via SQL*Plus ▶</button>' +
            '</div>';
    html += '</form>';
    html += '<div class="setup-output" data-setup-output></div>';
    html += '</div>';
    return html;
  }

  function wireBubbleSetupRunForms() {
    document.querySelectorAll('.setup-run-form[data-setup-run]').forEach((form) => {
      if (form.dataset.wired === '1') return;
      form.dataset.wired = '1';
      const btn = form.querySelector('.setup-run-btn');
      const out = form.parentElement.querySelector('[data-setup-output]');
      form.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        if (form.dataset.running === '1') return;
        form.dataset.running = '1';
        btn.disabled = true;
        const oldText = btn.textContent;
        btn.textContent = 'Running…';
        out.innerHTML = '<div class="muted small">Running sqlplus inside the container…</div>';
        const payload = {
          shortcut: form.dataset.shortcut,
          container: form.dataset.container,
          username: form.username.value || 'system',
          password: form.password.value || '',
          service: form.service.value || 'FREEPDB1',
          timeout: parseInt(form.timeout.value, 10) || 600,
        };
        try {
          const r = await fetch('/api/chat/setup_run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
          const j = await r.json();
          if (j.error) {
            out.innerHTML = '<div class="card-head"><span class="tag tag-error">Error</span></div>' +
                            '<pre class="err"><code>' + escapeHtml(j.error) + '</code></pre>';
          } else {
            const tag = j.ok ? '<span class="tag tag-result">SQL*Plus OK</span>' : '<span class="tag tag-error">SQL*Plus FAIL</span>';
            out.innerHTML = '<div class="card-head">' + tag +
                            '<span class="muted">' + (j.elapsed_ms || 0) + 'ms · exit ' + j.exit_code + ' · ' + (j.files_copied_count || 0) + ' files</span>' +
                            '</div>' +
                            '<pre class="cmd"><code>' + escapeHtml(j.stdout || j.stderr || '(no output)') + '</code></pre>';
          }
        } catch (err) {
          out.innerHTML = '<pre class="err"><code>' + escapeHtml(String(err && err.message || err)) + '</code></pre>';
        } finally {
          form.dataset.running = '0';
          btn.disabled = false;
          btn.textContent = oldText;
        }
      });
    });
  }
})();
