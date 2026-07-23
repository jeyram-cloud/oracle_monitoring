/* Oracle Database AI Assistant — full-page chat behaviour */
(function () {
  "use strict";

  const ctx = window.__CHAT_CONTEXT__ || {};
  const $ = (sel) => document.querySelector(sel);
  const messagesEl = $("#messages");
  const composerEl = $("#composer-input");
  const sendBtn = $("#send-btn");
  const stopBtn = $("#stop-btn");
  const modelPicker = $("#model-picker");
  const containerPicker = $("#container-picker");
  const historyList = $("#history-list");
  const newChatBtn = $("#new-chat-btn");
  const themeBtn = $("#theme-toggle");

  // Theme: persist in localStorage; default dark.
  const savedTheme = localStorage.getItem("chat-theme");
  if (savedTheme) document.documentElement.setAttribute("data-theme", savedTheme);
  themeBtn.addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") || "dark";
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("chat-theme", next);
  });

  // Scroll to bottom on load + whenever a message is added.
  function scrollDown() { messagesEl.scrollTop = messagesEl.scrollHeight; }
  scrollDown();

  // ---------------------------------------------------------------------
  // Models + containers
  // ---------------------------------------------------------------------
  function loadModels() {
    return fetch("/api/chat/widget/models")
      .then((r) => r.json())
      .then((j) => {
        const models = (j.models || []).map((m) => m.name || m);
        modelPicker.innerHTML = "";
        models.forEach((m) => {
          const o = document.createElement("option");
          o.value = m; o.textContent = m;
          if (m === ctx.model) o.selected = true;
          modelPicker.appendChild(o);
        });
        if (!modelPicker.value && models[0]) modelPicker.value = models[0];
      })
      .catch(() => { /* leave default */ });
  }
  loadModels();
  modelPicker.addEventListener("change", () => { ctx.model = modelPicker.value; });
  containerPicker.addEventListener("change", () => { ctx.container = containerPicker.value; });

  // ---------------------------------------------------------------------
  // Message rendering
  // ---------------------------------------------------------------------
  function escapeHtml(s) {
    return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function escapeAttr(s) {
    return String(s).replace(/&/g, "&amp;").replace(/"/g, "&quot;")
      .replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }
  function isNum(s) {
    s = String(s).trim();
    if (s.startsWith("-")) s = s.slice(1);
    return s.replace(/[.,]/g, "").length > 0 && /^[\d.,]+$/.test(s);
  }
  function renderMd(s) {
    if (!s) return "";
    let out = "";
    const fence = /```([a-zA-Z]*)\n([\s\S]*?)```/g;
    let last = 0, m;
    function inline(t) {
      t = escapeHtml(t);
      t = t.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
      t = t.replace(/\*(.+?)\*/g, "<i>$1</i>");
      t = t.replace(/`([^`]+)`/g, '<span class="ic">$1</span>');
      t = t.replace(/\n/g, "<br>");
      return t;
    }
    while ((m = fence.exec(s)) !== null) {
      out += inline(s.slice(last, m.index));
      out += `<pre class="md-code" data-lang="${escapeHtml(m[1] || "")}">` +
             `<button class="copy-btn" data-copy>Copy</button>` +
             `<code>${escapeHtml(m[2])}</code></pre>`;
      last = m.index + m[0].length;
    }
    out += inline(s.slice(last));
    return out;
  }
  function renderCard(j) {
    if (j.mode === "bind_prompt") {
        const inputs = j.bind_inputs || [];
        let html = '<div class="card bind-card">';
        html += `<div class="card-head">` +
                `<span class="tag tag-bind">Bind Variables</span>` +
                `<span class="muted">${inputs.length} needed</span>` +
                `</div>`;
        if (j.reply) html += `<div class="analysis">${renderMd(j.reply)}</div>`;
        if (j.sql) {
          html += `<div class="card-head"><span class="tag tag-sql">SQL</span>` +
                  `<span class="muted">${j.sql.length} chars</span>` +
                  `<button class="copy-btn" data-copy>Copy</button></div>` +
                  `<pre class="sql"><code>${escapeHtml(j.sql)}</code></pre>`;
        }
        if (inputs.length) {
          // Stash the cached SQL + vars on the form so the submit handler
          // can re-issue the question with binds without re-prompting the
          // LLM.
          const sql = encodeURIComponent(j.sql || "");
          const vars = encodeURIComponent(JSON.stringify(inputs));
          html += `<form class="bind-form" data-bind-form data-sql="${escapeAttr(sql)}" data-vars="${escapeAttr(vars)}">`;
          inputs.forEach((b) => {
            const name = escapeAttr(b.name || "");
            const label = escapeHtml(b.label || b.name || "");
            const hint = escapeAttr(b.placeholder || "");
            html += `<label class="bind-row">` +
                    `<span class="bind-label">${label}</span>` +
                    `<input class="bind-input" type="text" name="${name}" placeholder="${hint}" autocomplete="off" />` +
                    `</label>`;
          });
          html += `<div class="bind-actions">` +
                  `<button type="submit" class="primary bind-run">Run with binds ▶</button>` +
                  `</div>`;
          html += `</form>`;
        }
        html += "</div>";
        return html;
    }
    if (j.mode === "sql") {
      const cols = j.columns || [], rows = j.rows || [];
      let html = '<div class="card sql-card">';
      if (j.picked_script || j.shortcut) {
        const ref = j.shortcut || j.picked_script;
        const sc = j.shortcut ? j.shortcut.shortcut : null;
        const lib = ref.library || "";
        const cat = ref.category || "";
        const nm  = ref.name || "";
        const path = ref.path || "";
        const tagText = sc ? `/${sc}` : `${lib}/${cat}/${nm}.sql`;
        html += `<div class="card-head">` +
                `<span class="tag tag-script">📚 ${escapeHtml(tagText)}</span>` +
                `<span class="muted small">from curated script library</span>` +
                `</div>`;
      }
      if (j.sql) {
        html += `<div class="card-head"><span class="tag tag-sql">SQL</span>` +
                `<span class="muted">${j.sql.length} chars</span>` +
                `<button class="copy-btn" data-copy>Copy</button></div>` +
                `<pre class="sql"><code>${escapeHtml(j.sql)}</code></pre>`;
      }
      if (j.reply) {
        html += `<div class="card-head"><span class="tag tag-analysis">Analysis</span></div>` +
                `<div class="analysis">${renderMd(j.reply)}</div>`;
      }
      if (cols.length) {
        // Special-case Oracle plan output (DBMS_XPLAN.DISPLAY / DISPLAY_AWR):
        // a single column named PLAN_TABLE_OUTPUT with one chunk per row.
        // Render it as a single readable <pre> block with whitespace
        // preserved instead of a one-cell-per-row table.
        if (
          cols.length === 1 &&
          /^plan_table_output$/i.test(cols[0]) &&
          rows.length
        ) {
          const planText = rows
            .map((r) => (r && r[0] != null ? String(r[0]) : ""))
            .join("\n");
          html += `<div class="card-head">` +
                  `<span class="tag tag-result">Execution Plan</span>` +
                  `<span class="muted">${j.row_count} chunk(s) · ${j.elapsed_ms} ms</span>` +
                  `<button class="copy-btn" data-copy>Copy</button>` +
                  `</div>` +
                  `<pre class="plan-output"><code>${escapeHtml(planText)}</code></pre>`;
        } else {
          html += `<div class="card-head"><span class="tag tag-result">Result</span>` +
                  `<span class="muted">${j.row_count} row(s) · ${j.elapsed_ms} ms</span></div>` +
                  `<div class="scroll-x"><table class="result"><thead><tr>`;
          cols.forEach((c) => { html += `<th>${escapeHtml(c)}</th>`; });
          html += "</tr></thead><tbody>";
          rows.slice(0, 200).forEach((r) => {
            html += "<tr>";
            r.forEach((v) => {
              if (v === null || v === undefined || v === "") {
                html += '<td class="null"><i>NULL</i></td>';
              } else {
                const cls = isNum(v) ? ' class="num"' : "";
                html += `<td${cls}>${escapeHtml(v)}</td>`;
              }
            });
            html += "</tr>";
          });
          html += "</tbody></table></div>";
          if (rows.length > 200) html += `<div class="muted small">showing first 200 of ${rows.length} rows</div>`;
        }
      } else if (!j.error) {
        html += '<div class="muted small">no rows returned</div>';
      }
      if (j.error) {
        html += `<div class="card-head"><span class="tag tag-error">Error</span></div>` +
                `<pre class="err"><code>${escapeHtml(j.error)}</code></pre>`;
      }
      html += "</div>";
      return html;
    }
    if (j.mode === "script_meta" && j.setup_run) {
      const setup = j.setup_run;
      const sc = setup.shortcut || "";
      let html = '<div class="card setup-card">';
      html += `<div class="card-head">` +
              `<span class="tag tag-setup">⚙️ Setup Script</span>` +
              `<span class="muted">${escapeHtml("/" + sc)}</span>` +
              `</div>`;
      if (j.reply) {
        html += `<div class="analysis">${renderMd(j.reply)}</div>`;
      }
      html += `<div class="card-head">` +
              `<span class="tag tag-sql">SQL*Plus command</span>` +
              `<span class="muted">will run inside the container</span>` +
              `</div>` +
              `<pre class="cmd"><code>${escapeHtml("docker exec -w /tmp/setup_… " + setup.docker_name + " sqlplus -S " + setup.username + "/…@" + setup.service_name + " @" + (setup.script_path || "").split("/").pop())}</code></pre>`;
      html += `<form class="setup-run-form" data-setup-run ` +
              `data-shortcut="${escapeAttr(sc)}" ` +
              `data-container="${escapeAttr(setup.container || "")}">`;
      html += `<label class="bind-row"><span class="bind-label">Username</span>` +
              `<input class="bind-input" name="username" value="${escapeAttr(setup.username || "system")}" /></label>`;
      html += `<label class="bind-row"><span class="bind-label">Password</span>` +
              `<input class="bind-input" name="password" value="${escapeAttr(setup.password || "Welcome123")}" type="password" /></label>`;
      html += `<label class="bind-row"><span class="bind-label">Service</span>` +
              `<input class="bind-input" name="service" value="${escapeAttr(setup.service_name || "FREEPDB1")}" /></label>`;
      html += `<label class="bind-row"><span class="bind-label">Timeout (s)</span>` +
              `<input class="bind-input" name="timeout" value="600" /></label>`;
      html += `<div class="bind-actions">` +
              `<button type="submit" class="primary setup-run-btn">Run via SQL*Plus ▶</button>` +
              `</div>`;
      html += `</form>`;
      html += `<div class="setup-output" data-setup-output></div>`;
      html += `</div>`;
      return html;
    }
    if (j.error) {
      return `<div class="card error-card"><pre class="err"><code>${escapeHtml(j.error)}</code></pre></div>`;
    }
    return `<div class="prose">${renderMd(j.reply || "")}</div>`;
  }

  // Build a tooltip showing the full ref and on-disk path of the picked
  // script (used in the assistant card header).
  function scriptRefTooltip(j) {
    const ref = j.shortcut || j.picked_script;
    if (!ref) return null;
    return `${ref.library}/${ref.category || 'root'}/${ref.name}.sql\n${ref.path || ''}`;
  }

  function appendUser(text) {
    const wrap = document.createElement("div");
    wrap.className = "msg user";
    wrap.innerHTML = `<div class="bubble"><div class="content">${escapeHtml(text)}</div></div>`;
    messagesEl.appendChild(wrap);
    scrollDown();
  }
  function appendTyping() {
    const wrap = document.createElement("div");
    wrap.className = "msg assistant pending";
    wrap.innerHTML = `<div class="bubble"><div class="typing"><span></span><span></span><span></span></div></div>`;
    messagesEl.appendChild(wrap);
    scrollDown();
    return wrap;
  }
  function replaceTyping(node, j) {
    const bubble = node.querySelector(".bubble");
    bubble.innerHTML = renderCard(j);
    node.classList.remove("pending");
    const meta = document.createElement("div");
    meta.className = "meta";
    const mode = j.mode || "chat";
    meta.innerHTML =
      `<span class="role">assistant</span>` +
      (j.model ? `<span class="m">· ${escapeHtml(j.model)}</span>` : "") +
      (j.container ? `<span class="c">· ${escapeHtml(j.container)}</span>` : "") +
      `<span class="mode">· ${mode}</span>` +
      (j.elapsed_ms ? `<span class="t">· ${j.elapsed_ms} ms</span>` : "");
    node.appendChild(meta);
    wireCopyButtons(node);
    wireBindForms(node);
    wireSetupRunForms(node);
    scrollDown();
  }

  function wireBindForms(root) {
    (root || document).querySelectorAll("[data-bind-form]").forEach((form) => {
      if (form.dataset.bound === "1") return;
      form.dataset.bound = "1";
      const sql = form.dataset.sql ? decodeURIComponent(form.dataset.sql) : "";
      const vars = form.dataset.vars ? JSON.parse(decodeURIComponent(form.dataset.vars)) : [];
      form.addEventListener("submit", (ev) => {
        ev.preventDefault();
        if (form.dataset.running === "1") return;
        form.dataset.running = "1";
        const runBtn = form.querySelector(".bind-run");
        if (runBtn) {
          runBtn.disabled = true;
          runBtn.textContent = "Running…";
        }
        // Collect each <input> value keyed by name (which is the bind name).
        const binds = {};
        form.querySelectorAll(".bind-input").forEach((inp) => {
          binds[inp.name] = inp.value;
        });
        // Render a synthetic user-message bubble that quotes each bind.
        const userSummary = Object.keys(binds)
          .map((k) => `${k}=${binds[k] || "(empty)"}`)
          .join(", ");
        appendUser("Run with binds: " + userSummary);
        const pending = appendTyping();
        sendBtn.disabled = true;
        stopBtn.hidden = false;
        inFlight = fetch("/api/chat/ask", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            message: "Run with binds: " + userSummary,
            model: modelPicker.value || ctx.model,
            container: containerPicker.value || ctx.container || "default",
            conversation_id: ctx.conversation_id || null,
            binds: binds,
            pending_sql: sql,
            pending_vars: vars,
          }),
        })
          .then((r) => r.json())
          .then((j) => {
            replaceTyping(pending, j);
            if (!ctx.conversation_id && j.conversation_id) {
              ctx.conversation_id = j.conversation_id;
              history.replaceState(null, "", "/chat/" + j.conversation_id);
            }
            refreshHistory(ctx.conversation_id);
          })
          .catch((err) => {
            replaceTyping(pending, {
              mode: "chat",
              reply: "",
              error: String(err),
            });
          })
          .finally(() => {
            sendBtn.disabled = false;
            stopBtn.hidden = true;
            inFlight = null;
            // Re-enable the button so the user can retry if the result
            // is an error (the form is still in the DOM).
            if (runBtn) {
              runBtn.disabled = false;
              runBtn.textContent = "Run with binds ▶";
            }
            form.dataset.running = "";
          });
      });
      // Submit on Enter from any input.
      form.querySelectorAll(".bind-input").forEach((inp) => {
        inp.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            form.dispatchEvent(new Event("submit", { cancelable: true }));
          }
        });
      });
    });
  }
  wireBindForms(document);
  function wireSetupRunForms(root) {
    (root || document).querySelectorAll("[data-setup-run]").forEach((form) => {
      if (form.dataset.wired === "1") return;
      form.dataset.wired = "1";
      const runBtn = form.querySelector(".setup-run-btn");
      form.addEventListener("submit", (ev) => {
        ev.preventDefault();
        if (form.dataset.running === "1") return;
        form.dataset.running = "1";
        if (runBtn) {
          runBtn.disabled = true;
          runBtn.textContent = "Running…";
        }
        const payload = {
          shortcut: form.dataset.shortcut,
          container: form.dataset.container,
          username: form.username.value || "system",
          password: form.password.value || "",
          service: form.service.value || "FREEPDB1",
          timeout: parseInt(form.timeout.value, 10) || 600,
        };
        const out =
          form.parentElement.querySelector("[data-setup-output]") ||
          (() => {
            const d = document.createElement("div");
            d.className = "setup-output";
            d.dataset.setupOutput = "1";
            form.parentElement.appendChild(d);
            return d;
          })();
        out.innerHTML = '<div class="muted small">Running sqlplus inside the container…</div>';
        // Render a synthetic user-message bubble summarising the action.
        appendUser("Run via SQL*Plus: " + payload.shortcut);
        const pending = appendTyping();
        sendBtn.disabled = true;
        stopBtn.hidden = false;
        inFlight = fetch("/api/chat/setup_run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        })
          .then((r) => r.json())
          .then((j) => {
            // Replace the placeholder with a result card.
            const tag = j.ok
              ? '<span class="tag tag-result">SQL*Plus OK</span>'
              : '<span class="tag tag-error">SQL*Plus FAIL</span>';
            const html =
              '<div class="card sql-card">' +
              '<div class="card-head">' + tag +
              '<span class="muted">' + (j.elapsed_ms || 0) + 'ms · exit ' +
              j.exit_code + ' · ' + (j.files_copied_count || 0) + ' files</span>' +
              '</div>' +
              '<pre class="sql"><code>' + escapeHtml(j.stdout || j.stderr || "(no output)") + '</code></pre>' +
              '</div>';
            replaceTyping(pending, { mode: "sql", reply: "", columns: [], rows: [], row_count: 0, elapsed_ms: j.elapsed_ms || 0 });
            // Then patch the bubble HTML directly with the stdout card.
            const bubble = pending.querySelector(".bubble");
            if (bubble) bubble.innerHTML = html;
          })
          .catch((err) => {
            replaceTyping(pending, {
              mode: "chat",
              reply: "",
              error: String(err),
            });
          })
          .finally(() => {
            sendBtn.disabled = false;
            stopBtn.hidden = true;
            inFlight = null;
            if (runBtn) {
              runBtn.disabled = false;
              runBtn.textContent = "Run via SQL*Plus ▶";
            }
            form.dataset.running = "";
          });
      });
    });
  }
  wireSetupRunForms(document);
  function wireCopyButtons(root) {
    (root || document).querySelectorAll("[data-copy]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const pre = btn.closest("pre");
        if (!pre) return;
        const text = pre.querySelector("code") ? pre.querySelector("code").innerText : pre.innerText;
        try {
          await navigator.clipboard.writeText(text);
          const old = btn.textContent;
          btn.textContent = "Copied!";
          setTimeout(() => { btn.textContent = old; }, 1200);
        } catch (e) { /* ignore */ }
      });
    });
  }
  wireCopyButtons(document);

  // ---------------------------------------------------------------------
  // History list
  // ---------------------------------------------------------------------
  function refreshHistory(activeId) {
    return fetch("/api/chat/history").then((r) => r.json()).then((j) => {
      const list = j.conversations || [];
      historyList.innerHTML = "";
      if (!list.length) {
        const li = document.createElement("li");
        li.className = "empty";
        li.textContent = "No conversations yet. Start a new chat →";
        historyList.appendChild(li);
        return;
      }
      list.forEach((c) => {
        const li = document.createElement("li");
        li.className = "history-item" + (c.id === activeId ? " active" : "");
        li.dataset.id = c.id;
        li.innerHTML =
          `<span class="hi-title" title="${escapeHtml(c.title)}">${escapeHtml(c.title)}</span>` +
          `<span class="hi-meta">${c.message_count} msg</span>` +
          `<button class="hi-del" data-del="${c.id}" title="Delete">✕</button>`;
        historyList.appendChild(li);
      });
    });
  }

  historyList.addEventListener("click", (ev) => {
    const del = ev.target.closest("[data-del]");
    if (del) {
      ev.stopPropagation();
      const id = del.dataset.del;
      if (!confirm("Delete this conversation?")) return;
      fetch(`/api/chat/conversation/${id}`, { method: "DELETE" })
        .then(() => {
          if (ctx.conversation_id === id) {
            // We're viewing the deleted one — start a new chat.
            window.location.href = "/chat";
          } else {
            refreshHistory(ctx.conversation_id);
          }
        });
      return;
    }
    const li = ev.target.closest(".history-item");
    if (li) {
      window.location.href = "/chat/" + li.dataset.id;
    }
  });

  newChatBtn.addEventListener("click", () => {
    // Always create a new conversation row so the history list shows it.
    fetch("/api/chat/conversation", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: "New chat",
        model: modelPicker.value,
        container: containerPicker.value,
      }),
    })
      .then((r) => r.json())
      .then((j) => {
        if (j && j.id) {
          window.location.href = "/chat/" + j.id;
        } else {
          window.location.href = "/chat";
        }
      })
      .catch(() => { window.location.href = "/chat"; });
  });

  // ---------------------------------------------------------------------
  // Composer / send
  // ---------------------------------------------------------------------
  function autoResize() {
    composerEl.style.height = "auto";
    composerEl.style.height = Math.min(80, composerEl.scrollHeight) + "px";
  }
  composerEl.addEventListener("input", autoResize);
  autoResize();

  let inFlight = null;
  function send() {
    if (inFlight) return;
    const text = composerEl.value.trim();
    if (!text) return;
    const model = modelPicker.value || ctx.model;
    const container = containerPicker.value || ctx.container || "default";
    appendUser(text);
    composerEl.value = ""; autoResize();
    const pending = appendTyping();
    sendBtn.disabled = true;
    stopBtn.hidden = false;
    inFlight = fetch("/api/chat/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: text,
        model: model,
        container: container,
        conversation_id: ctx.conversation_id || null,
      }),
    })
      .then((r) => r.json())
      .then((j) => {
        replaceTyping(pending, j);
        if (!ctx.conversation_id && j.conversation_id) {
          ctx.conversation_id = j.conversation_id;
          // Update URL so the conversation is bookmarkable / refresh-safe.
          history.replaceState(null, "", "/chat/" + j.conversation_id);
        }
        refreshHistory(ctx.conversation_id);
      })
      .catch((err) => {
        replaceTyping(pending, {
          mode: "chat",
          reply: "",
          error: String(err),
        });
      })
      .finally(() => {
        sendBtn.disabled = false;
        stopBtn.hidden = true;
        inFlight = null;
      });
  }
  sendBtn.addEventListener("click", send);
  stopBtn.addEventListener("click", () => { /* placeholder for future streaming */ });
  composerEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  });

  // Suggestion chips on the welcome screen.
  document.querySelectorAll(".chip[data-q]").forEach((c) => {
    c.addEventListener("click", () => {
      composerEl.value = c.dataset.q;
      autoResize();
      composerEl.focus();
      send();
    });
  });

  refreshHistory(ctx.conversation_id);

  // -----------------------------------------------------------------
  // Shortcut browser — fetches /api/chat/shortcuts and lets the user
  // search/filter all 2,208 curated scripts.  Clicking a row inserts
  // the shortcut (with a leading "/") into the composer.  Clicking
  // again with a question pre-appends it to the message.
  // -----------------------------------------------------------------
  (function shortcutBrowser() {
    const btn = document.getElementById("shortcuts-btn");
    const pop = document.getElementById("shortcuts-pop");
    const search = document.getElementById("shortcuts-search");
    const list = document.getElementById("shortcuts-list");
    const count = document.getElementById("shortcuts-count");
    const close = document.getElementById("shortcuts-close");
    if (!btn || !pop) {
      console.warn("[shortcuts] required DOM missing", { btn: !!btn, pop: !!pop });
      return;
    }
    if (!close) {
      console.warn("[shortcuts] #shortcuts-close not found");
    }
    let ALL = [];      // flat array of {shortcut, ref, library, ...}
    let GROUPED = {};  // library -> list
    let activeLib = "all";
    let activeQ = "";

    function show() {
      pop.hidden = false;
      setTimeout(() => search.focus(), 0);
      render();
    }
    function hide() {
      pop.hidden = true;
    }
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (pop.hidden) show(); else hide();
    });
    // Close button — bind via both click and pointerdown so it works
    // regardless of any global listener that may swallow click events.
    if (close) {
      const closeHandler = (e) => {
        if (e) { e.preventDefault(); e.stopPropagation(); }
        hide();
      };
      close.addEventListener("click", closeHandler);
      close.addEventListener("pointerdown", closeHandler);
    }
    // Click outside the popover (on the dimmed backdrop) closes it.
    document.addEventListener("mousedown", (e) => {
      if (pop.hidden) return;
      if (pop.contains(e.target)) return;
      // Don't close if click is on the Shortcuts button (toggles).
      if (btn.contains(e.target)) return;
      hide();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !pop.hidden) hide();
    });

    // Library filter buttons
    pop.querySelectorAll(".filter-btn").forEach((b) => {
      b.addEventListener("click", () => {
        pop.querySelectorAll(".filter-btn").forEach((x) => x.classList.remove("active"));
        b.classList.add("active");
        activeLib = b.dataset.lib;
        render();
      });
    });

    // Live search
    let searchTimer = null;
    search.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        activeQ = search.value.trim().toLowerCase();
        render();
      }, 80);
    });

    function getFiltered() {
      let rows;
      if (activeLib === "all") {
        rows = ALL;
      } else {
        rows = GROUPED[activeLib] || [];
      }
      if (!activeQ) return rows;
      const q = activeQ;
      return rows.filter((r) =>
        r.shortcut.toLowerCase().includes(q) ||
        r.name.toLowerCase().includes(q) ||
        (r.category || "").toLowerCase().includes(q) ||
        (r.header_first_line || "").toLowerCase().includes(q)
      );
    }

    function render() {
      const rows = getFiltered();
      count.textContent = `${rows.length.toLocaleString()} of ${ALL.length.toLocaleString()} shortcuts`;
      if (!rows.length) {
        list.innerHTML = '<div class="sc-empty">No shortcuts match.</div>';
        return;
      }
      // Cap the visible list at 200 for performance.
      const slice = rows.slice(0, 200);
      const html = slice.map((r) => {
        const tip = `${r.library}/${r.category || "root"}/${r.name}.sql`;
        return (
          `<div class="sc-row" data-sc="${escapeAttr(r.shortcut)}" title="${escapeAttr(tip)}">` +
            `<span class="sc-alias">/${escapeHtml(r.shortcut)}</span>` +
            `<span class="sc-name">${escapeHtml(r.name)}</span>` +
            `<span class="sc-cat">${escapeHtml(r.category || "root")}</span>` +
            `<span class="sc-lib">${escapeHtml(r.library)}</span>` +
          `</div>`
        );
      }).join("");
      const more = rows.length > slice.length
        ? `<div class="sc-more">showing first ${slice.length} — refine your search to see more</div>` : "";
      list.innerHTML = html + more;
      // Wire clicks — two actions:
      //   • single click: insert shortcut into the composer
      //   • double click: insert shortcut AND send immediately
      list.querySelectorAll(".sc-row").forEach((el) => {
        el.addEventListener("click", () => {
          const sc = el.dataset.sc;
          const v = composerEl.value;
          composerEl.value = v.trim() ? `/${sc} ${v}` : `/${sc} `;
          autoResize();
          composerEl.focus();
          hide();
        });
        el.addEventListener("dblclick", () => {
          const sc = el.dataset.sc;
          composerEl.value = `/${sc} `;
          autoResize();
          hide();
          send();
        });
      });
    }

    // Fetch the full list once, then re-render on filter changes.
    fetch("/api/chat/shortcuts?limit=5000")
      .then((r) => r.json())
      .then((d) => {
        GROUPED = d.by_library || {};
        ALL = [];
        Object.keys(GROUPED).sort().forEach((lib) => {
          GROUPED[lib].forEach((row) => ALL.push(row));
        });
        render();
      })
      .catch((err) => {
        list.innerHTML = `<div class="sc-empty">Failed to load: ${escapeHtml(err.message || String(err))}</div>`;
      });
  })();
})();
