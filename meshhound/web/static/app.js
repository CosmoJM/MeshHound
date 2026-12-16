// Local times, plus auto-refresh of the dashboard tiles and the chat without a page reload.
(function () {
  // Times arrive as <time data-ts="epoch"> with UTC text; show them in the viewer's own zone.
  const zone = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { return ""; } })();
  const pad = n => String(n).padStart(2, "0");
  const fmtTime = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  const setTime = (el, ts) => {
    const d = new Date(ts * 1000);
    el.dateTime = d.toISOString();
    el.textContent = fmtTime(d);
    el.title = zone ? `Your time (${zone})` : "Your time";
  };
  const localTime = ts => { const t = document.createElement("time"); setTime(t, ts); return t; };
  document.querySelectorAll("time[data-ts]").forEach(t => setTime(t, Number(t.dataset.ts)));
  // Chart tooltips (uptime bars, incident lanes): "from to to" in the viewer's zone.
  document.querySelectorAll("rect[data-ts]").forEach(r => {
    const t = r.querySelector("title"), a = Number(r.dataset.ts);
    if (t) t.textContent = `${fmtTime(new Date(a * 1000)).slice(0, 16)} to ${fmtTime(new Date((a + Number(r.dataset.span)) * 1000)).slice(0, 16)}${r.dataset.note}`;
  });
  document.querySelectorAll("[data-browser-zone]").forEach(el => { if (zone) el.textContent = ` (${zone})`; });
  const grid = document.querySelector("[data-live-dashboard]");
  if (grid) {
    setInterval(async () => {
      try {
        const r = await fetch("/api/status", { credentials: "same-origin" });
        if (!r.ok) return;
        const d = await r.json();
        for (const m of d.monitors) {
          const el = grid.querySelector(`[data-id="${m.id}"]`);
          if (!el) { location.reload(); return; }
          el.className = "tile " + m.status;
          const pill = el.querySelector("[data-status]");  // not the "critical" pill before it
          pill.className = "pill " + m.status;
          pill.textContent = m.status;
          const maint = el.querySelector("[data-maint]");
          maint.hidden = !m.maintenance;
          maint.title = m.maintenance || "";
          maint.textContent = m.maintenance === "muted" ? "muted" : "maint.";
          el.querySelector(".s").textContent = (m.last_msg || "") + (m.last_ms != null ? ` · ${Math.round(m.last_ms)} ms` : "");
          el.querySelector(".u").textContent = m.uptime24 == null ? "–" : m.uptime24 + "%";
          const bars = el.querySelector(".bars");
          const cells = Array.from({ length: 30 - m.bars.length }, () => '<i class="e"></i>')
            .concat(m.bars.map(b => b ? "<i></i>" : '<i class="f"></i>'));
          bars.innerHTML = cells.join("");
        }
        const ob = document.querySelector("[data-outage]");
        if (ob) ob.hidden = !d.outage;
      } catch (e) { /* offline: try again next tick */ }
    }, 10000);
  }
  const chat = document.querySelector("[data-chat]");
  if (chat) {
    chat.scrollTop = chat.scrollHeight;
    const conv = chat.dataset.chat;
    setInterval(async () => {
      const last = chat.dataset.last || 0;
      try {
        const r = await fetch(`/api/chat?c=${encodeURIComponent(conv)}&since=${last}`, { credentials: "same-origin" });
        if (!r.ok) return;
        const d = await r.json();
        for (const m of d.messages) {
          const div = document.createElement("div");
          div.className = "msg " + m.direction;
          const who = document.createElement("div"); who.className = "who"; who.textContent = m.sender || "";
          const txt = document.createElement("div"); txt.textContent = m.text;
          const meta = document.createElement("div"); meta.className = "meta";
          meta.append(localTime(m.ts), (m.snr != null ? ` · SNR ${m.snr}` : "") + (m.status ? ` · ${m.status}` : ""));
          div.append(who, txt, meta); chat.append(div);
          chat.dataset.last = m.id;
        }
        if (d.messages.length) chat.scrollTop = chat.scrollHeight;
      } catch (e) {}
    }, 5000);
  }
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
        b.textContent = b.dataset.copied || "Copied";
        setTimeout(() => { b.textContent = label; }, 2000);
      } else {
        window.prompt("Copy this:", b.dataset.copy);
      }
    });
  });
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
      el.hidden = el.dataset.kind !== kindSel.value);
    kindSel.addEventListener("change", show); show();
  }
})();
