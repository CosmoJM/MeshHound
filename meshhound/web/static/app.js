// Local times, plus auto-refresh of the dashboard tiles and the chat without a page reload.
(function () {
  // Served under a sub-path behind a proxy (e.g. /meshhound), every URL starts with ROOT; it's "" at the site root.
  const ROOT = document.documentElement.dataset.root || "";
  const store = {
    get: k => { try { return localStorage.getItem("mh." + k); } catch (e) { return null; } },
    set: (k, v) => { try { localStorage.setItem("mh." + k, v); } catch (e) { /* private mode */ } },
  };
  // Anything the script moves on screen jumps instead of gliding when the viewer asks for less motion.
  const motion = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : { matches: false };
  const glide = () => (motion.matches ? "auto" : "smooth");
  // Words this script writes come from the page, in the page's language (T-317): base.html renders them as JSON.
  const TEXT = (() => { try { return JSON.parse(document.getElementById("mh-text").textContent); } catch (e) { return {}; } })();
  const t = (key, vals) => String(TEXT[key] ?? key).replace(/\{(\w+)\}/g, (m, k) => (vals && k in vals ? vals[k] : m));
  const word = code => (TEXT.states || {})[code] ?? code;  // a stored state code (up, down, sent) as a word
  // Times arrive as <time data-ts="epoch"> with UTC text; show them in the viewer's own zone.
  const zone = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { return ""; } })();
  const pad = n => String(n).padStart(2, "0");
  const fmtTime = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  const setTime = (el, ts) => {
    const d = new Date(ts * 1000);
    el.dateTime = d.toISOString();
    el.textContent = fmtTime(d);
    el.title = zone ? t("yourTimeIn", { zone }) : t("yourTime");
  };
  const localTime = ts => { const t = document.createElement("time"); setTime(t, ts); return t; };
  document.querySelectorAll("time[data-ts]").forEach(el => setTime(el, Number(el.dataset.ts)));
  // Chart tooltips (uptime bars, incident lanes): "from to to" in the viewer's zone.
  document.querySelectorAll("rect[data-ts]").forEach(r => {
    const title = r.querySelector("title"), a = Number(r.dataset.ts);
    if (title) title.textContent = t("fromTo", { start: fmtTime(new Date(a * 1000)).slice(0, 16), end: fmtTime(new Date((a + Number(r.dataset.span)) * 1000)).slice(0, 16) }) + r.dataset.note;
  });
  document.querySelectorAll("[data-browser-zone]").forEach(el => { if (zone) el.textContent = ` (${zone})`; });
  // Dashboard (T-310): search, sort, only problems, compact, remembered group state; admins also arrange and select.
  const dash = document.querySelector(".dash");
  let applyDash = () => {};
  if (dash) {
    const $ = s => document.querySelector(s);
    const q = $("[data-dash-q]"), sort = $("[data-dash-sort]"), probs = $("[data-dash-problems]"), compact = $("[data-dash-compact]");
    const tools = [q, sort, probs.parentElement, compact.parentElement, ...document.querySelectorAll("[data-dash-mode]")];
    tools.forEach(el => { el.hidden = false; });
    dash.classList.add("js");
    const tiles = () => [...dash.querySelectorAll(".tile")];
    const status = tile => tile.querySelector("[data-status]").dataset.status;  // the code; the pill shows its word
    const RANK = { down: 0, pending: 1, up: 2, paused: 3 };
    const by = {
      custom: (a, b) => a.dataset.pos - b.dataset.pos,
      name: (a, b) => a.dataset.name.localeCompare(b.dataset.name) || by.custom(a, b),
      status: (a, b) => (RANK[status(a)] ?? 2) - (RANK[status(b)] ?? 2) || by.custom(a, b),
      change: (a, b) => b.dataset.since - a.dataset.since || by.custom(a, b),
    };
    sort.value = store.get("sort") || "custom";
    if (!by[sort.value]) sort.value = "custom";
    probs.checked = store.get("problems") === "1";
    compact.checked = store.get("compact") === "1";
    const groups = [...dash.querySelectorAll("details.group")];
    const restoreGroups = () => groups.forEach(g => { g.open = store.get("group." + g.dataset.group) !== "closed"; });
    // saved on a click, so opening groups for a search below isn't remembered
    groups.forEach(g => g.querySelector("summary").addEventListener("click", () =>
      store.set("group." + g.dataset.group, g.open ? "closed" : "open")));
    restoreGroups();
    applyDash = () => {
      dash.classList.toggle("compact", compact.checked);
      const words = q.value.toLowerCase().split(/\s+/).filter(Boolean);
      for (const grid of dash.querySelectorAll(".grid")) [...grid.children].sort(by[sort.value]).forEach(tile => grid.append(tile));
      let shown = 0;
      for (const tile of tiles()) {
        const s = status(tile);
        tile.hidden = (probs.checked && s !== "down" && s !== "pending") || !words.every(w => tile.dataset.search.includes(w));
        shown += !tile.hidden;
      }
      for (const g of groups) {
        const ts = [...g.querySelectorAll(".tile")], n = {};
        g.hidden = ts.every(tile => tile.hidden);
        ts.forEach(tile => { const s = status(tile); n[s] = (n[s] || 0) + 1; });
        const keys = Object.keys(RANK).filter(k => n[k]).concat(Object.keys(n).filter(k => !(k in RANK)).sort());
        g.querySelector("[data-counts]").textContent = keys.map(k => t("count", { n: n[k], state: word(k) })).join(", ");
      }
      dash.querySelector("[data-dash-none]").hidden = shown > 0;
    };
    q.addEventListener("input", () => { if (q.value.trim()) groups.forEach(g => { g.open = true; }); else restoreGroups(); applyDash(); });
    sort.addEventListener("change", () => { store.set("sort", sort.value); applyDash(); });
    probs.addEventListener("change", () => { store.set("problems", probs.checked ? "1" : "0"); applyDash(); });
    compact.addEventListener("change", () => { store.set("compact", compact.checked ? "1" : "0"); applyDash(); });
    // Arrange and Select modes (admins): one at a time.
    const modes = [...document.querySelectorAll("[data-dash-mode]")];
    modes.forEach(b => b.addEventListener("click", () => {
      const on = !dash.classList.contains(b.dataset.dashMode);
      modes.forEach(o => { dash.classList.remove(o.dataset.dashMode); o.setAttribute("aria-pressed", "false"); });
      dash.classList.toggle(b.dataset.dashMode, on);
      b.setAttribute("aria-pressed", String(on));
      const arranging = dash.classList.contains("arranging");
      if (arranging) { q.value = ""; probs.checked = false; sort.value = "custom"; groups.forEach(g => { g.open = true; }); }
      [q, sort, probs].forEach(c => { c.disabled = arranging; });
      tiles().forEach(tile => { tile.draggable = arranging; });
      applyDash();
    }));
    // Escape leaves Arrange or Select, like pressing its button again, and puts the focus back on that button.
    document.addEventListener("keydown", e => {
      const on = modes.find(b => b.getAttribute("aria-pressed") === "true");
      if (e.key !== "Escape" || !on || e.defaultPrevented) return;
      on.click();
      on.focus();
    });
    let saveTimer;
    const saveOrder = () => {
      tiles().forEach((tile, i) => { tile.dataset.pos = i; });
      clearTimeout(saveTimer);
      saveTimer = setTimeout(async () => {
        const body = new FormData(), out = dash.querySelector("[data-dash-saved]");
        body.set("csrf", dash.dataset.csrf);
        body.set("ids", tiles().map(tile => tile.dataset.id).join(","));
        let ok = false;
        try { ok = (await fetch(ROOT + "/monitors/order", { method: "POST", body, credentials: "same-origin" })).ok; } catch (e) { ok = false; }
        out.textContent = ok ? t("saved") : t("orderFailed");
      }, 400);
    };
    dash.addEventListener("click", e => {
      const tile = e.target.closest(".tile");
      if (!tile) return;
      const mv = e.target.closest("[data-move]");
      if (mv) {
        const d = Number(mv.dataset.move), other = d < 0 ? tile.previousElementSibling : tile.nextElementSibling;
        if (other) {
          if (d < 0) other.before(tile); else other.after(tile);
          mv.focus({ preventScroll: true });
          tile.scrollIntoView({ block: "nearest", behavior: glide() });
          saveOrder();
        }
      } else if (dash.classList.contains("selecting") && !e.target.matches(".pick")) {
        e.preventDefault();
        const c = tile.querySelector(".pick");
        c.checked = !c.checked;
      } else if (dash.classList.contains("arranging")) {
        e.preventDefault();
      }
    });
    // Drag and drop on desktop, inside one group; the arrows above do the same on phones and from the keyboard.
    let dragged = null;
    dash.addEventListener("dragstart", e => {
      dragged = dash.classList.contains("arranging") ? e.target.closest(".tile") : null;
      if (!dragged) return;
      dragged.dataset.dragging = "";
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", dragged.dataset.id);
    });
    dash.addEventListener("dragover", e => {
      const tile = e.target.closest && e.target.closest(".tile");
      if (!dragged || !tile || tile.parentElement !== dragged.parentElement) return;
      e.preventDefault();
      if (tile === dragged) return;
      const list = [...tile.parentElement.children];
      if (list.indexOf(dragged) < list.indexOf(tile)) tile.after(dragged); else tile.before(dragged);
    });
    dash.addEventListener("drop", e => { if (dragged) e.preventDefault(); });
    dash.addEventListener("dragend", () => {
      if (!dragged) return;
      delete dragged.dataset.dragging;
      dragged = null;
      saveOrder();
    });
    applyDash();
  }
  // "Last updated ... ago" while the server can't be reached (T-315); the tiles keep their last data meanwhile.
  const ago = ms => { const m = Math.floor(ms / 60000); return m < 1 ? t("agoNow") : m === 1 ? t("agoMinute") : m < 120 ? t("agoMinutes", { n: m }) : t("agoHours", { n: Math.floor(m / 60) }); };
  const staleNote = document.querySelector("[data-stale]");
  let lastGood = Date.now();
  const stale = down => {
    const text = down ? t("stale", { ago: ago(Date.now() - lastGood) }) : "";
    if (staleNote && staleNote.textContent !== text) staleNote.textContent = text;  // role=status: said only when it changes
  };
  const grid = document.querySelector("[data-live-dashboard]");
  if (grid) {
    setInterval(async () => {
      let r;
      try { r = await fetch(ROOT + "/api/status", { credentials: "same-origin" }); } catch (e) { r = null; }
      if (!r || r.status >= 500) { stale(true); return; }
      try {
        if (!r.ok) return;
        const d = await r.json();
        lastGood = Date.now();
        stale(false);
        for (const m of d.monitors) {
          const el = grid.querySelector(`[data-id="${m.id}"]`);
          if (!el) { location.reload(); return; }
          el.className = "tile " + m.status;
          el.dataset.since = m.since || 0;
          const pill = el.querySelector("[data-status]");  // not the "critical" pill before it
          pill.className = "pill " + m.status;
          pill.dataset.status = m.status;
          pill.textContent = word(m.status);
          const maint = el.querySelector("[data-maint]");
          maint.hidden = !m.maintenance;
          maint.title = word(m.maintenance || "");
          maint.textContent = m.maintenance === "muted" ? t("muted") : t("maint");
          el.querySelector(".s").textContent = (m.last_msg || "") + (m.last_ms != null ? ` · ${Math.round(m.last_ms)} ms` : "");
          el.querySelector(".u").textContent = m.uptime24 == null ? "–" : m.uptime24 + "%";
          const bars = el.querySelector(".bars");
          const cells = Array.from({ length: 30 - m.bars.length }, () => '<i class="e"></i>')
            .concat(m.bars.map(b => b ? "<i></i>" : '<i class="f"></i>'));
          bars.innerHTML = cells.join("");
        }
        applyDash();
        const ob = document.querySelector("[data-outage]");
        if (ob) ob.hidden = !d.outage;
      } catch (e) { /* a broken answer: try again next tick */ }
    }, 10000);
  }
  const chat = document.querySelector("[data-chat]");
  if (chat) {
    chat.scrollTop = chat.scrollHeight;
    const conv = chat.dataset.chat;
    setInterval(async () => {
      const last = chat.dataset.last || 0;
      try {
        const r = await fetch(`${ROOT}/api/chat?c=${encodeURIComponent(conv)}&since=${last}`, { credentials: "same-origin" });
        if (!r.ok) return;
        const d = await r.json();
        for (const m of d.messages) {
          const div = document.createElement("div");
          div.className = "msg " + m.direction;
          const who = document.createElement("div"); who.className = "who"; who.textContent = m.sender || "";
          const txt = document.createElement("div"); txt.textContent = m.text;
          const meta = document.createElement("div"); meta.className = "meta";
          meta.append(localTime(m.ts), (m.snr != null ? " · " + t("snr", { snr: m.snr }) : "") + (m.status ? " · " + word(m.status) : ""));
          div.append(who, txt, meta); chat.append(div);
          chat.dataset.last = m.id;
        }
        if (d.messages.length) chat.scrollTo({ top: chat.scrollHeight, behavior: glide() });
      } catch (e) {}
    }, 5000);
  }
  // Installable app and offline page (T-315). The service worker needs https or localhost.
  if ("serviceWorker" in navigator && window.isSecureContext) navigator.serviceWorker.register(ROOT + "/sw.js", { scope: ROOT + "/" }).catch(() => {});
  const forget = () => { if (window.caches) caches.delete("mh-status").catch(() => {}); };  // the last status is one account's
  document.querySelectorAll('form[action$="/logout"]').forEach(f => f.addEventListener("submit", forget));
  if (location.pathname === ROOT + "/login") forget();
  const offer = document.querySelector("[data-install]");
  let installing = null;
  window.addEventListener("beforeinstallprompt", e => {
    e.preventDefault();
    if (!offer || store.get("install") === "no") return;
    installing = e;
    offer.hidden = false;
  });
  if (offer) {
    offer.querySelector("[data-install-go]").addEventListener("click", async () => {
      offer.hidden = true;
      if (installing) { installing.prompt(); await installing.userChoice; installing = null; }
    });
    offer.querySelector("[data-install-no]").addEventListener("click", () => { offer.hidden = true; store.set("install", "no"); });
  }
  const offline = document.querySelector("[data-offline]");
  if (offline && window.caches) (async () => {
    const r = await caches.match(ROOT + "/api/status").catch(() => null);
    if (!r) return;
    const d = await r.json(), list = offline.querySelector("[data-offline-list]"), when = Date.parse(r.headers.get("date"));
    offline.querySelector("[data-offline-when]").textContent = t("lastKnown", { ago: when ? ago(Date.now() - when) : t("earlier") });
    for (const m of d.monitors) {
      const li = document.createElement("li"), pill = document.createElement("span");
      pill.className = "pill " + m.status; pill.textContent = word(m.status);
      li.append(m.name + " ", pill); list.append(li);
    }
    offline.querySelector("[data-offline-last]").hidden = false;
  })();
  // Browser notifications on the Account page (T-315).
  const push = document.querySelector("[data-push]");
  if (push) (async () => {
    const say = text => { push.querySelector("[data-push-state]").textContent = text; };
    const on = push.querySelector("[data-push-on]"), off = push.querySelector("[data-push-off]");
    const ios = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    push.querySelector("[data-ios-hint]").hidden = !ios || navigator.standalone === true;
    if (!window.isSecureContext) return say(t("pushNoHttps"));
    if (!("serviceWorker" in navigator && "PushManager" in window && "Notification" in window))
      return say(ios ? t("pushHomeScreen") : t("pushUnsupported"));
    if (!push.dataset.key) return say(t("pushNoKey"));
    say(t("checking"));
    const reg = await navigator.serviceWorker.ready;
    const show = sub => { on.hidden = !!sub; off.hidden = !sub; say(sub ? t("pushOn") : t("pushOff")); };
    const tell = async (sub, what) => {
      const body = new FormData(), j = sub.toJSON();
      body.set("csrf", push.dataset.csrf); body.set("do", what); body.set("endpoint", j.endpoint);
      if (j.keys) { body.set("p256dh", j.keys.p256dh); body.set("auth", j.keys.auth); }
      return (await fetch(ROOT + "/account/push", { method: "POST", body, credentials: "same-origin" })).json();
    };
    show(await reg.pushManager.getSubscription());
    on.addEventListener("click", async () => {
      try {
        if (await Notification.requestPermission() !== "granted") return say(t("pushBlocked"));
        const key = Uint8Array.from(atob(push.dataset.key.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));
        const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
        const r = await tell(sub, "subscribe");
        if (!r.ok) { await sub.unsubscribe(); return say(r.msg); }
        show(sub);
      } catch (e) { say(t("pushFailed", { why: e.message })); }
    });
    off.addEventListener("click", async () => {
      const sub = await reg.pushManager.getSubscription();
      if (sub) { await tell(sub, "unsubscribe").catch(() => {}); await sub.unsubscribe(); }
      show(null);
    });
  })();
  // Copy buttons. navigator.clipboard needs https (or localhost); plain http on a LAN uses the old way.
  const copyText = async text => {
    if (navigator.clipboard && window.isSecureContext) {
      try { await navigator.clipboard.writeText(text); return true; } catch (e) { /* fall through */ }
    }
    const ta = document.createElement("textarea");
    ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.append(ta); ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    ta.remove();
    return ok;
  };
  document.querySelectorAll("button[data-copy]").forEach(b => {
    const label = b.textContent;
    b.addEventListener("click", async () => {
      if (await copyText(b.dataset.copy)) {
        b.textContent = b.dataset.copied || t("copied");
        setTimeout(() => { b.textContent = label; }, 2000);
      } else {
        window.prompt(t("copyThis"), b.dataset.copy);
      }
    });
  });
  // A table wider than the screen scrolls sideways inside its .table-wrap. While it does, the wrapper is a named,
  // focusable region, so it can be scrolled from the keyboard too.
  const wraps = [...document.querySelectorAll(".table-wrap")];
  const heading = w => {
    const cap = w.querySelector("caption");
    if (cap && cap.textContent.trim()) return cap.textContent.trim();
    for (let e = w.closest(".card") || w; e; e = e.previousElementSibling) {
      if (/^H[1-3]$/.test(e.tagName)) return e.textContent.trim();
    }
    return t("table");
  };
  const markScrollers = () => wraps.forEach(w => {
    if (w.scrollWidth > w.clientWidth + 1) {
      if (w.hasAttribute("tabindex")) return;
      w.tabIndex = 0;
      w.setAttribute("role", "region");
      w.setAttribute("aria-label", t("scrolls", { name: heading(w) }));
    } else if (w.hasAttribute("tabindex") && w !== document.activeElement) {
      ["tabindex", "role", "aria-label"].forEach(a => w.removeAttribute(a));
    }
  });
  if (wraps.length) {
    markScrollers();
    let resized;
    window.addEventListener("resize", () => { clearTimeout(resized); resized = setTimeout(markScrollers, 200); });
  }
  document.querySelectorAll("form[data-confirm]").forEach(f =>
    f.addEventListener("submit", e => { if (!confirm(f.dataset.confirm)) e.preventDefault(); }));
  const typeSel = document.querySelector("select[data-retype]");
  if (typeSel) {
    // Every type's fields are on the page; show the chosen group and disable the rest so they
    // are not submitted. Values typed in a group stay put, and shared fields (like host) carry over.
    const groups = [...document.querySelectorAll("[data-type-fields]")];
    let current = typeSel.value;
    typeSel.addEventListener("change", () => {
      const from = groups.find(g => g.dataset.typeFields === current);
      const to = groups.find(g => g.dataset.typeFields === typeSel.value);
      if (!to) return;
      if (from && from !== to) to.querySelectorAll("input[name]:not([type=checkbox])").forEach(el => {
        const prev = from.querySelector(`input[name="${el.name}"]`);
        if (prev && prev.value.trim() && el.value === el.defaultValue) el.value = prev.value;
      });
      groups.forEach(g => { const on = g === to; g.hidden = !on; g.disabled = !on; });
      current = typeSel.value;
      const u = new URL(location.href);
      if (u.pathname.endsWith("/new")) { u.searchParams.set("type", current); history.replaceState(null, "", u); }
    });
  }
  const radioSel = document.querySelector("select[data-radio-type]");
  if (radioSel) {
    const show = () => document.querySelectorAll("[data-for]").forEach(el =>
      el.hidden = !el.dataset.for.split(" ").includes(radioSel.value));
    radioSel.addEventListener("change", show); show();
  }
  const kindSel = document.querySelector("select[data-target-kind]");
  if (kindSel) {
    const show = () => document.querySelectorAll("[data-kind]").forEach(el =>
      el.hidden = !el.dataset.kind.split(" ").includes(kindSel.value));
    kindSel.addEventListener("change", show); show();
  }
  // message template preview (T-312): rendered on the server with sample alerts; nothing is saved or sent
  document.querySelectorAll("[data-preview]").forEach(btn => btn.addEventListener("click", async () => {
    const out = btn.parentElement.querySelector("[data-preview-out]");
    try {
      const r = await (await fetch(ROOT + "/targets/preview", { method: "POST", body: new FormData(btn.form), credentials: "same-origin" })).json();
      const size = r.mesh ? "\n\n" + t("bytes", { n: r.bytes, limit: r.limit }) + (r.bytes > r.limit ? " " + t("cut") : "") : "";
      out.textContent = r.error ? t("error", { why: r.error }) : (r.title ? r.title + "\n\n" : "") + r.body + size;
    } catch (e) { out.textContent = t("previewFailed"); }
  }));
})();
