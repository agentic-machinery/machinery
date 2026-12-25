"use strict";

(function initMachinery(root) {
  const API_TIMEOUT_MS = 8000;
  const REFRESH_MS = 30000;
  const OPTIONAL_WAIT_MS = 1500;
  const RETRY_LIMIT = 10;
  const THEME_KEY = "machinery-theme";
  const THEMES = {auto: "System", light: "Light", dark: "Dark"};
  const CLAUDE_ACCOUNTS = {a: "Claude a", b: "Claude b"};
  const CODEX_ACCOUNTS = {sub: "Codex a", "b-sub": "Codex b", api: "Codex API", "b-api": "Codex b API"};
  const GEMINI_POOL_LABELS = Object.freeze({
    "agy:gemini": "Gemini account a (Gemini)",
    "agy:gemini:b": "Gemini account b (Gemini)",
    "agy:claude_gpt": "Gemini account a (Claude/GPT)",
    "agy:claude_gpt:b": "Gemini account b (Claude/GPT)",
    "AGY Gemini": "Gemini account a (Gemini)",
    "AGY b Gemini": "Gemini account b (Gemini)",
    "AGY Claude/GPT": "Gemini account a (Claude/GPT)",
    "AGY b Claude/GPT": "Gemini account b (Claude/GPT)",
    AGY: "Gemini",
  });

  function displayAgent(agent) {
    if (typeof agent !== "string" || !agent) return agent ?? null;
    return agent.trim().toLowerCase() === "agy" ? "Gemini" : agent;
  }

  function poolDisplayLabel(label) {
    if (typeof label !== "string" || !label) return label ?? null;
    return Object.hasOwn(GEMINI_POOL_LABELS, label) ? GEMINI_POOL_LABELS[label] : label;
  }
  // Shared top navigation bar definition: rendered identically across all Monitor pages.
  // Server-rendered __MACHINERY_NAV__ remains as no-JS fallback inside #machinery-nav.
  const TOPBAR_GROUPS = Object.freeze([
    Object.freeze({
      key: "brief",
      label: "Brief",
      pages: Object.freeze([
        Object.freeze({url: "/machinery", label: "Brief", file: "index.html", aliases: Object.freeze(["/", "/index", "/index.html"])}),
        Object.freeze({url: "/journal", label: "Journal", file: "journal.html"}),
        Object.freeze({url: "/news", label: "News", file: "news.html"}),
        Object.freeze({url: "/retros", label: "Retros", file: "retros.html"}),
      ]),
    }),
    Object.freeze({
      key: "projects",
      label: "Projects",
      pages: Object.freeze([
        Object.freeze({url: "/projects", label: "Projects", file: "projects.html"}),
        Object.freeze({url: "/pull-requests", label: "Pull requests", file: "pull-requests.html"}),
        Object.freeze({url: "/pages", label: "Page history", file: "pages.html"}),
      ]),
    }),
    Object.freeze({
      key: "budget",
      label: "Budget",
      pages: Object.freeze([
        Object.freeze({url: "/subscriptions", label: "Budget", file: "subscriptions.html"}),
        Object.freeze({url: "/ai-accounts", label: "AI Accounts", file: "ai-accounts.html"}),
        Object.freeze({url: "/routing", label: "Routing", file: "routing.html"}),
        Object.freeze({url: "/model-stats", label: "Model statistics", file: "model-stats.html"}),
      ]),
    }),
    Object.freeze({
      key: "health",
      label: "Health",
      pages: Object.freeze([
        Object.freeze({url: "/telemetry", label: "Health", file: "telemetry.html"}),
        Object.freeze({url: "/fleet", label: "Fleet", file: "fleet.html"}),
        Object.freeze({url: "/comms", label: "Comms", file: "comms.html"}),
        Object.freeze({url: "/releases", label: "Releases", file: "releases.html"}),
      ]),
    }),
  ]);

  function normalizeTopBarPath(pathname) {
    if (typeof pathname !== "string" || !pathname) return null;
    const raw = pathname.split(/[?#]/, 1)[0];
    const trimmed = raw.length > 1 ? raw.replace(/\/+$/, "") : raw;
    const withoutHtml = trimmed.endsWith(".html") ? trimmed.slice(0, -5) : trimmed;
    for (const group of TOPBAR_GROUPS) {
      for (const page of group.pages) {
        const aliases = Array.isArray(page.aliases) ? page.aliases : [];
        if (
          trimmed === page.url
          || withoutHtml === page.url
          || trimmed === `/${page.file}`
          || aliases.includes(trimmed)
          || aliases.includes(withoutHtml)
        ) {
          return page.url;
        }
      }
    }
    return null;
  }

  function renderTopBarNav(pathname, extraProductHtml = "") {
    const activeUrl = normalizeTopBarPath(pathname);
    const groupsHtml = TOPBAR_GROUPS.map(group => {
      const groupActive = activeUrl !== null && group.pages.some(page => page.url === activeUrl);
      const links = group.pages.map((page, index) => {
        const isCurrent = page.url === activeUrl;
        const classes = [];
        if (index === 0) classes.push("nav-lead");
        if (index === 0 && groupActive && !isCurrent) classes.push("in-group");
        const attrs = [];
        if (classes.length) attrs.push(`class="${classes.join(" ")}"`);
        if (isCurrent) attrs.push('aria-current="page"');
        const attrStr = attrs.length ? ` ${attrs.join(" ")}` : "";
        const sr = isCurrent ? '<span class="visually-hidden"> (current page)</span>' : "";
        return `<a href="${escapeHtml(page.url)}"${attrStr}>${escapeHtml(page.label)}${sr}</a>`;
      }).join("");
      const groupClass = groupActive ? "nav-row nav-topbar-group is-active-group" : "nav-row nav-topbar-group";
      return `<span class="${groupClass}" data-nav-group="${escapeHtml(group.key)}">${links}</span>`;
    }).join("");
    return extraProductHtml ? `${groupsHtml}${extraProductHtml}` : groupsHtml;
  }

  function mountTopBar(doc = typeof document === "object" ? document : null, pathname = null) {
    if (!doc || typeof doc.getElementById !== "function") return null;
    const header = typeof doc.querySelector === "function"
      ? (doc.querySelector("header[data-machinery-topbar]") || doc.querySelector("header"))
      : null;
    if (header) {
      if (header.classList && typeof header.classList.add === "function") header.classList.add("machinery-topbar");
      if (typeof header.setAttribute === "function") {
        header.setAttribute("data-machinery-topbar", "");
        header.setAttribute("data-topbar-mounted", "true");
      }
    }
    const nav = doc.getElementById("machinery-nav");
    if (!nav) return header;
    let preservedProduct = "";
    if (typeof nav.querySelectorAll === "function") {
      const productLinks = [...nav.querySelectorAll("a.product")];
      if (productLinks.length) {
        preservedProduct = `<span class="nav-row nav-topbar-group nav-product-group">${
          productLinks.map(el => el.outerHTML || "").join("")
        }</span>`;
      }
    }
    const currentPath = typeof pathname === "string"
      ? pathname
      : (typeof location === "object" && location && typeof location.pathname === "string" ? location.pathname : "");
    nav.innerHTML = renderTopBarNav(currentPath, preservedProduct);
    if (typeof nav.querySelector === "function") {
      const active = nav.querySelector('a[aria-current="page"]');
      if (active && typeof active.scrollIntoView === "function") {
        try { active.scrollIntoView({inline: "nearest", block: "nearest"}); } catch {}
      }
    }
    return header;
  }

  function escapeHtml(value) {
    return String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;").replaceAll("'", "&#39;");
  }

  function safeHttpUrl(value) {
    return typeof value === "string" && /^https?:\/\//i.test(value) ? value : null;
  }

  // ---- Navigation & theme ----

  function readStoredTheme() {
    try {
      const saved = localStorage.getItem(THEME_KEY);
      return {mode: Object.hasOwn(THEMES, saved) ? saved : "auto", saved: true};
    } catch {
      return {mode: "auto", saved: false};
    }
  }

  function writeStoredTheme(mode) {
    try {
      if (mode === "auto") localStorage.removeItem(THEME_KEY);
      else localStorage.setItem(THEME_KEY, mode);
      return true;
    } catch {
      return false;
    }
  }

  function applyTheme(mode) {
    // With no override, the stylesheet follows live changes to prefers-color-scheme.
    if (mode === "auto") delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = mode;
  }

  function mountTheme(preference) {
    const control = document.getElementById("theme-toggle");
    if (!control) return;
    control.innerHTML = '<div class="theme-options" role="group" aria-label="Color theme">'
      + Object.entries(THEMES).map(([mode, label]) =>
        `<button type="button" data-mode="${mode}">${label}</button>`).join("")
      + '</div><span class="theme-memory muted" role="status"></span>';
    const buttons = control.querySelectorAll("button");
    const memory = control.querySelector(".theme-memory");
    function paint() {
      for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.mode === preference.mode));
      const notice = preference.saved ? "" : "Storage unavailable. Theme applies to this page.";
      if (memory.textContent !== notice) memory.textContent = notice;
    }
    for (const button of buttons) button.addEventListener("click", () => {
      preference.mode = button.dataset.mode;
      preference.saved = writeStoredTheme(preference.mode);
      applyTheme(preference.mode);
      paint();
    });
    paint();
  }

  function renderVersion(version, repository) {
    if (typeof version !== "string" || !/^\d+(\.\d+)*[0-9A-Za-z.+!-]*$/.test(version)) {
      return "lu-machinery version unknown";
    }
    const label = `lu-machinery ${escapeHtml(version)}`;
    if (typeof repository !== "string" || !/^[A-Za-z0-9-]{1,39}\/(?!\.\.?$)[A-Za-z0-9._-]{1,100}$/.test(repository)) {
      return label;
    }
    const changelog = `https://github.com/${repository}/blob/main/CHANGELOG.md`;
    return `<a href="${changelog}#v${encodeURIComponent(version)}" title="What changed in this release">${label}</a>`;
  }

  function loadVersion() {
    if (typeof document !== "object" || !document || !document.getElementById) return;
    const header = document.getElementById("machinery-version");
    if (!header) return;
    header.innerHTML = renderVersion(header.dataset?.version, header.dataset?.repository);
  }

  // ---- Needs the owner (#1753): shown first on every page that loads this script ----

  const OWNER_WAITS_URL = "/api/state/owner-waits/v1?view=monitor";
  let latestOwnerWaitReading = null;
  let ownerWaitsBridge = null;
  let pendingBriefOwnerWaits = null;
  const GITHUB_ISSUE_URL = /^https:\/\/github\.com\/[A-Za-z0-9-]{1,39}\/[A-Za-z0-9._-]{1,100}\/issues\/[1-9][0-9]{0,9}$/;
  const OWNER_WAIT_LINK_HOST_FS_RE = /^\/(?:home|users|volumes|private|opt|srv|tmp|var|etc|proc|root)(?:\/|$)/i;
  const OWNER_WAIT_LINK_UNSAFE_CHARS_RE = /[\s\x00-\x1f\x7f\\\u202a-\u202e\u2066-\u2069\u200e\u200f\u2028\u2029]/;
  const OWNER_WAIT_LINK_DECODED_UNSAFE_RE = /[\x00-\x1f\x7f\\\u202a-\u202e\u2066-\u2069\u200e\u200f\u2028\u2029]/;

  function safeOwnerWaitHref(value) {
    if (typeof value !== "string" || !value || value !== value.trim() || value.length > 2048) return null;
    if (OWNER_WAIT_LINK_UNSAFE_CHARS_RE.test(value)) return null;
    if (value.startsWith("/")) {
      if (value.startsWith("//")) return null;
      const pathOnly = value.split(/[?#]/, 1)[0];
      let decoded = pathOnly;
      try { decoded = decodeURIComponent(pathOnly); } catch { return null; }
      if (decoded.includes("\\") || OWNER_WAIT_LINK_DECODED_UNSAFE_RE.test(decoded)) return null;
      if (pathOnly.split("/").some(seg => seg === "." || seg === "..")) return null;
      if (decoded.split("/").some(seg => seg === "." || seg === "..")) return null;
      if (OWNER_WAIT_LINK_HOST_FS_RE.test(decoded)) return null;
      return {href: value, external: false};
    }
    if (!/^https?:\/\//i.test(value)) return null;
    try {
      const parsed = new URL(value);
      if ((parsed.protocol !== "http:" && parsed.protocol !== "https:") || !parsed.hostname) return null;
      if (parsed.username || parsed.password) return null;
      return {href: value, external: true};
    } catch {
      return null;
    }
  }

  function ownerWaitValidLinks(links) {
    if (!Array.isArray(links)) return [];
    const out = [];
    for (const entry of links) {
      if (!entry || typeof entry !== "object") continue;
      const label = typeof entry.label === "string" ? entry.label.trim() : "";
      const safe = safeOwnerWaitHref(entry.url);
      if (!label || !safe) continue;
      out.push({label, href: safe.href, external: safe.external});
    }
    return out;
  }

  function ownerWaitLinksHtml(links, itemId) {
    const valid = ownerWaitValidLinks(links);
    if (!valid.length) return "";
    const items = valid.map(link => {
      const ext = link.external ? ' target="_blank" rel="noopener noreferrer"' : "";
      return `<li data-detail-key="${escapeHtml(JSON.stringify([itemId, link.label]))}"><a class="owner-wait-link" href="${escapeHtml(link.href)}"${ext}>${escapeHtml(link.label)}</a></li>`;
    }).join("");
    return `<div class="owner-wait-links"><span class="owner-wait-links-label"><b>Open</b></span>`
      + `<ul class="owner-wait-link-list">${items}</ul></div>`;
  }

  function ownerWaitBlocks(blocks) {
    if (!blocks || typeof blocks !== "object") return "Details withheld";
    const parts = [];
    for (const id of Array.isArray(blocks.items) ? blocks.items : []) parts.push(escapeHtml(id));
    for (const ref of Array.isArray(blocks.public) ? blocks.public : []) {
      if (!ref || typeof ref !== "object") continue;
      const label = escapeHtml(`${ref.repo}#${ref.number}`);
      parts.push(typeof ref.url === "string" && GITHUB_ISSUE_URL.test(ref.url)
        ? `<a href="${escapeHtml(ref.url)}">${label}</a>` : label);
    }
    const hidden = Number.isInteger(blocks.private_count) && blocks.private_count > 0 ? blocks.private_count : 0;
    if (hidden) parts.push(`${hidden} private`);
    if (Number.isInteger(blocks.withheld_count) && blocks.withheld_count > 0) parts.push("Details withheld");
    return parts.length ? parts.join(", ") : "Details withheld";
  }

  function ownerWaitInstant(value) {
    if (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z$/.test(value)) return null;
    const time = toDate(value);
    return time && time.toISOString().slice(0, 19) === value.slice(0, 19) ? time.getTime() : null;
  }

  // Uvicorn renews the HTTP Date header on a 1-second timer, so a fresh response's as_of can land
  // a few seconds after Date. Allow bounded Date-cache lag while refusing clearly future readings
  // and using the upper bound at the expiry check so age is never understated near the bound.
  const OWNER_WAIT_DATE_SKEW_MS = 5000;

  function ownerWaitReading(reading) {
    const data = reading?.data;
    if (data?.availability === "invalid_payload") return {state: "invalid"};
    if (reading?.state === "unavailable") return {state: "unavailable"};
    const asOf = ownerWaitInstant(data?.as_of);
    // Both timestamps come from the server. HTTP Date uses whole seconds and may lag by up to OWNER_WAIT_DATE_SKEW_MS.
    const responseAt = Date.parse(reading?.dateHeader);
    if (data?.response_schema_version !== "owner_waits.v1" || data.availability !== "available"
      || asOf === null || !Number.isFinite(reading.receivedAt) || !Number.isFinite(responseAt) || asOf > responseAt + OWNER_WAIT_DATE_SKEW_MS
      || !Array.isArray(data.items) || data.total !== data.items.length
      || data.items.some(item => {
        const since = ownerWaitInstant(item?.since);
        const linksBad = item?.links !== undefined && !Array.isArray(item.links);
        return since === null || since > asOf || item.resolved_at !== null || linksBad
          || typeof item.what !== "string" || !item.what.trim() || typeof item.lane !== "string" || !item.lane.trim();
      })) return {state: "invalid"};
    // The v1 projection validates the complete list and orders it by since, then by ID.
    return {reading, asOf, responseAt, items: data.items, fingerprint: JSON.stringify(data.items)};
  }

  function ownerWaitClocks(sample, now) {
    if (!sample.reading) return {state: sample.state, sourceAge: null};
    const {reading, asOf, responseAt} = sample;
    const snapshot = panelFreshness(reading, now);
    const headerAge = parseSnapshotSeconds(headerRaw(reading, "ageHeader", "age"));
    const elapsed = snapshot.age === null ? 0 : Math.max(0, snapshot.age - headerAge);
    const sourceAge = Math.max(0, (responseAt - asOf) / 1000) + elapsed;
    const sourceAgeUpperBound = (responseAt + OWNER_WAIT_DATE_SKEW_MS - asOf) / 1000 + elapsed;
    if (snapshot.bound === null || snapshot.age === null || !Number.isFinite(sourceAge)
      || !["fresh", "stale"].includes(reading.state)) return {state: "invalid", sourceAge};
    // Use the latest server time compatible with the cached Date header so age is never understated near expiry.
    if (sourceAgeUpperBound > snapshot.bound) return {state: "source-stale", sourceAge};
    if (snapshot.state === "stale") return {state: "snapshot-stale", sourceAge};
    return {state: "fresh", sourceAge};
  }

  function renderOwnerWait(item, lead = false) {
    const tag = lead ? "h3" : "strong";
    return `<${tag}>${escapeHtml(item.what)}</${tag}><div class="owner-wait-meta" data-detail-key="wait-${escapeHtml(item.id)}">`
      + `<p><b>${escapeHtml(item.lane)}</b> is waiting · <time datetime="${escapeHtml(item.since)}" data-wait-since></time>`
      + ` <span class="muted">since ${escapeHtml(utc(item.since))}</span></p>`
      + ownerWaitLinksHtml(item.links, item.id)
      + `<p><b>Blocks</b> · ${ownerWaitBlocks(item.blocks)}</p></div>`;
  }

  function appendOwnerWaitBlocks(parent, blocks) {
    if (!blocks || typeof blocks !== "object") {
      parent.appendChild(document.createTextNode("Details withheld"));
      return;
    }
    let count = 0;
    const sep = () => {
      if (count > 0) parent.appendChild(document.createTextNode(", "));
      count += 1;
    };
    for (const id of Array.isArray(blocks.items) ? blocks.items : []) {
      sep();
      parent.appendChild(document.createTextNode(String(id ?? "")));
    }
    for (const ref of Array.isArray(blocks.public) ? blocks.public : []) {
      if (!ref || typeof ref !== "object") continue;
      sep();
      const label = `${ref.repo}#${ref.number}`;
      if (typeof ref.url === "string" && GITHUB_ISSUE_URL.test(ref.url)) {
        const a = document.createElement("a");
        a.setAttribute("href", ref.url);
        a.setAttribute("target", "_blank");
        a.setAttribute("rel", "noopener noreferrer");
        a.textContent = label;
        parent.appendChild(a);
      } else {
        parent.appendChild(document.createTextNode(label));
      }
    }
    const hidden = Number.isInteger(blocks.private_count) && blocks.private_count > 0 ? blocks.private_count : 0;
    if (hidden) {
      sep();
      parent.appendChild(document.createTextNode(`${hidden} private`));
    }
    if (Number.isInteger(blocks.withheld_count) && blocks.withheld_count > 0) {
      sep();
      parent.appendChild(document.createTextNode("Details withheld"));
    }
    if (count === 0) parent.appendChild(document.createTextNode("Details withheld"));
  }

  function buildOwnerWaitNodes(item, lead = false, includeReplyHint = false) {
    const heading = document.createElement(lead ? "h3" : "strong");
    heading.textContent = String(item.what ?? "");
    const meta = document.createElement("div");
    meta.className = "owner-wait-meta";
    meta.setAttribute("data-detail-key", `wait-${item.id}`);

    const waitLine = document.createElement("p");
    const laneEl = document.createElement("b");
    laneEl.textContent = String(item.lane ?? "");
    waitLine.appendChild(laneEl);
    waitLine.appendChild(document.createTextNode(" is waiting · "));
    const timeEl = document.createElement("time");
    timeEl.setAttribute("datetime", String(item.since ?? ""));
    timeEl.dateTime = String(item.since ?? "");
    timeEl.setAttribute("data-wait-since", "");
    waitLine.appendChild(timeEl);
    waitLine.appendChild(document.createTextNode(" "));
    const sinceSpan = document.createElement("span");
    sinceSpan.className = "muted";
    sinceSpan.textContent = `since ${utc(item.since)}`;
    waitLine.appendChild(sinceSpan);
    meta.appendChild(waitLine);

    const validLinks = ownerWaitValidLinks(item.links);
    if (validLinks.length) {
      const linksWrap = document.createElement("div");
      linksWrap.className = "owner-wait-links";
      const labelWrap = document.createElement("span");
      labelWrap.className = "owner-wait-links-label";
      const labelBold = document.createElement("b");
      labelBold.textContent = "Open";
      labelWrap.appendChild(labelBold);
      linksWrap.appendChild(labelWrap);
      const ul = document.createElement("ul");
      ul.className = "owner-wait-link-list";
      for (const link of validLinks) {
        const li = document.createElement("li");
        li.setAttribute("data-detail-key", JSON.stringify([item.id, link.label]));
        const a = document.createElement("a");
        a.className = "owner-wait-link";
        a.setAttribute("href", link.href);
        if (link.external) {
          a.setAttribute("target", "_blank");
          a.setAttribute("rel", "noopener noreferrer");
        }
        a.textContent = link.label;
        li.appendChild(a);
        ul.appendChild(li);
      }
      linksWrap.appendChild(ul);
      meta.appendChild(linksWrap);
    }

    const blocksLine = document.createElement("p");
    const blocksBold = document.createElement("b");
    blocksBold.textContent = "Blocks";
    blocksLine.appendChild(blocksBold);
    blocksLine.appendChild(document.createTextNode(" · "));
    appendOwnerWaitBlocks(blocksLine, item.blocks);
    meta.appendChild(blocksLine);

    if (includeReplyHint) {
      const hint = document.createElement("p");
      hint.className = "muted";
      hint.textContent = "Reply through the CTO.";
      meta.appendChild(hint);
    }
    return [heading, meta];
  }

  function safeBriefHref(value) {
    if (typeof value !== "string" || !value) return null;
    if (value.startsWith("/") && !value.startsWith("//")) return value;
    if (value.startsWith("#") && /^#[A-Za-z0-9_-]+$/.test(value)) return value;
    return safeHttpUrl(value);
  }

  function mountOwnerWaits(fetchImpl = fetchJson, options = {}) {
    if (typeof document !== "object" || !document || typeof document.querySelector !== "function"
      || typeof document.createElement !== "function") return null;
    const main = document.querySelector("main");
    if (!main || document.getElementById("owner-waits")) return null;
    const external = Boolean(options?.external);
    const section = document.createElement("section");
    section.id = "owner-waits";
    const home = document.body.hasAttribute("data-monitor-home");
    section.className = home ? "wide owner-waits owner-waits-home" : "wide owner-waits";
    section.setAttribute("aria-labelledby", "owner-waits-title");
    section.innerHTML = `<h2 id="owner-waits-title">${home ? "Needs your answer" : "Needs the owner"}</h2>`
      + '<div class="owner-waits-lead"></div>'
      + '<div class="owner-waits-evidence"><p class="owner-waits-state">Reading owner waits…</p>'
      + '<p class="owner-waits-age muted"></p></div>'
      + '<p class="visually-hidden" role="status"></p>'
      + (home ? '<details id="owner-waits-list" hidden><summary></summary><ol></ol></details>'
        : '<a class="owner-waits-link" href="/machinery#owner-waits-list" hidden>All owner waits</a>');
    main.insertBefore(section, main.firstChild);
    const lead = section.querySelector(".owner-waits-lead");
    const status = section.querySelector(".owner-waits-state");
    const age = section.querySelector(".owner-waits-age");
    const live = section.querySelector("[role=status]");
    const details = section.querySelector("details");
    const summary = details?.querySelector("summary");
    const list = details?.querySelector("ol");
    const link = section.querySelector(".owner-waits-link");
    if (details) details.open = location.hash === "#owner-waits-list";
    let latest = {state: "loading"};
    let confirmed = null;
    let shown = null;
    let zeroLead = null;
    let lastZeroHtml = "";
    let busy = false;
    let lastAnnouncement = "";

    function zeroLeadHtml(clocksState, count) {
      if (!home || clocksState !== "fresh" || count !== 0 || !zeroLead?.headline) return "";
      const href = safeBriefHref(zeroLead.target);
      const label = escapeHtml(zeroLead.headline);
      return `<h3 class="brief-zero-lead">${href ? `<a href="${escapeHtml(href)}">${label}</a>` : label}</h3>`;
    }

    function paint() {
      const now = Date.now();
      const clocks = ownerWaitClocks(latest, now);
      const changed = shown?.fingerprint !== confirmed?.fingerprint;
      let deferred = false;
      const selection = document.getSelection?.();
      const range = selection?.rangeCount && !selection.isCollapsed ? selection.getRangeAt(0) : null;
      const interacting = [lead, details ?? link].some(node =>
        node && (node.contains(document.activeElement) || range?.intersectsNode(node)));
      if (changed) {
        deferred = interacting;
        if (!deferred) {
          const next = confirmed.items;
          const canBuildDom = typeof lead.replaceChildren === "function"
            && typeof document.createElement === "function"
            && typeof document.createTextNode === "function";
          if (canBuildDom) {
            if (next.length) lead.replaceChildren(...buildOwnerWaitNodes(next[0], home, home));
            else lead.replaceChildren();
          } else {
            lead.innerHTML = next.length ? renderOwnerWait(next[0], home) : "";
            if (home && next.length) lead.querySelector(".owner-wait-meta").insertAdjacentHTML(
              "beforeend", '<p class="muted">Reply through the CTO.</p>');
          }
          lastZeroHtml = "";
          const listLabel = `All owner waits (${next.length})`;
          if (details) {
            details.hidden = !next.length;
            summary.textContent = listLabel;
            if (canBuildDom && typeof list.replaceChildren === "function") {
              list.replaceChildren(...next.map(item => {
                const li = document.createElement("li");
                for (const node of buildOwnerWaitNodes(item, false, false)) li.appendChild(node);
                return li;
              }));
            } else {
              list.innerHTML = next.map(item => `<li>${renderOwnerWait(item)}</li>`).join("");
            }
          } else {
            link.hidden = !next.length;
            link.textContent = listLabel;
          }
        }
      }
      if (!deferred) shown = confirmed;
      const count = shown?.items.length ?? 0;
      if (count === 0 && !interacting) {
        const nextZero = zeroLeadHtml(clocks.state, count);
        if (nextZero !== lastZeroHtml) {
          lead.innerHTML = nextZero;
          lastZeroHtml = nextZero;
        }
      }
      const message = {
        loading: "Reading owner waits…",
        fresh: count ? `${count} waiting for the owner` : "Nothing is waiting for the owner.",
        "source-stale": "Owner waits are stale. The source observation expired.",
        "snapshot-stale": "Owner waits are stale. The HTTP snapshot expired.",
        invalid: "Owner waits could not be verified.",
        unavailable: "The owner-wait feed is unavailable.",
        refused: "The current owner-wait read was refused.",
      }[clocks.state];
      const deferredNotice = "A newer reading is ready. It will appear when you leave the wait details.";
      const caption = clocks.state === "fresh" ? (deferred ? deferredNotice : message)
        : [message, count ? "Showing the last confirmed waits." : "", deferred ? deferredNotice : ""]
          .filter(Boolean).join(" ");
      if (status.textContent !== caption) status.textContent = caption;
      section.dataset.waitState = clocks.state;
      const announcement = count ? `${caption} Oldest: ${shown.items[0].what}.` : caption;
      const announcementKey = JSON.stringify([caption, shown?.fingerprint, deferred && confirmed?.fingerprint]);
      if (lastAnnouncement !== announcementKey) {
        live.textContent = live.textContent === announcement ? `${announcement} Wait details updated.` : announcement;
        lastAnnouncement = announcementKey;
      }
      const source = count && shown !== latest ? ownerWaitClocks(shown, now) : clocks;
      const sourceAge = source.sourceAge;
      const ageLabel = Number.isFinite(sourceAge)
        ? `${count && shown !== latest ? "Last confirmed source" : "Source"} observed ${sourceAge < 60
          ? `${Math.floor(sourceAge)} s old` : plainAge(sourceAge)}`
        : "Source age unknown";
      if (age.textContent !== ageLabel) age.textContent = ageLabel;
      for (const time of section.querySelectorAll("[data-wait-since]")) {
        const waitAge = span(sourceAge + (shown.asOf - Date.parse(time.dateTime)) / 1000);
        if (time.textContent !== waitAge) time.textContent = waitAge;
      }
    }

    function applyBrief(reading, leadData = null) {
      const sample = ownerWaitReading(reading);
      latest = sample.asOf < confirmed?.asOf ? {state: "invalid"} : sample;
      if (ownerWaitClocks(latest, Date.now()).state === "fresh") confirmed = latest;
      zeroLead = leadData && typeof leadData === "object" ? leadData : null;
      latestOwnerWaitReading = latest;
      paint();
    }

    function applyBriefError(error) {
      latest = {state: isRefusal(error) ? "refused" : String(error).includes(": Invalid JSON") ? "invalid" : "unavailable"};
      zeroLead = null;
      latestOwnerWaitReading = latest;
      paint();
    }

    async function load() {
      if (busy) return;
      busy = true;
      try {
        applyBrief(await fetchImpl(OWNER_WAITS_URL));
      } catch (error) {
        applyBriefError(error);
      } finally {
        busy = false;
      }
    }
    if (external) {
      ownerWaitsBridge = {applyBrief, applyBriefError, paint};
      if (pendingBriefOwnerWaits) {
        const queued = pendingBriefOwnerWaits;
        pendingBriefOwnerWaits = null;
        if (queued.error) applyBriefError(queued.error);
        else applyBrief(queued.reading, queued.lead);
      }
    } else {
      load();
      setInterval(load, REFRESH_MS);
    }
    setInterval(paint, 1000);
    return section;
  }

  function initChrome(preference) {
    mountTopBar();
    mountTheme(preference);
    loadVersion();
    const external = typeof document === "object" && Boolean(document.body?.hasAttribute?.("data-monitor-home"));
    mountOwnerWaits(fetchJson, {external});
  }

  // ---- Fetch & formatting ----

  // null: this runtime has no monotonic clock, so the caller keeps the wall-clock receipt.
  // NaN: a monotonic clock exists but did not return a finite stamp. That receipt stays
  // unknown. Dropping it would fall through to a wall clock that can jump back to fresh.
  function snapshotClockStamp() {
    const perf = typeof performance === "object" && performance ? performance : null;
    if (!perf || typeof perf.now !== "function") return null;
    const value = perf.now();
    return typeof value === "number" && Number.isFinite(value) ? value : Number.NaN;
  }

  async function fetchJson(url) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), API_TIMEOUT_MS);
    const requestedAt = Date.now();
    const requestedMono = snapshotClockStamp();
    try {
      const response = await fetch(url, {signal: controller.signal, headers: {Accept: "application/json"}});
      if (!response.ok) throw new Error(`${url}: HTTP ${response.status}`);
      // Stamp when the response arrives, not when the request starts, and not after the body is parsed.
      const receivedAt = Date.now();
      const receivedMono = snapshotClockStamp();
      let data;
      try { data = JSON.parse(await response.text()); } catch { throw new Error(`${url}: Invalid JSON`); }
      if (data === null || typeof data !== "object" || Array.isArray(data)) throw new Error(`${url}: Invalid JSON shape`);
      const headers = response.headers && typeof response.headers.get === "function" ? response.headers : null;
      // Keep the raw header. Number("") is 0, and 0 is a real age, so parsing happens in panelAgeSeconds.
      const state = headers ? headers.get("X-Snapshot-State") : null;
      return {
        data,
        ageHeader: headers ? headers.get("X-Snapshot-Age-S") : null,
        boundHeader: headers ? headers.get("X-Snapshot-Stale-After-S") : null,
        dateHeader: headers ? headers.get("Date") : null,
        state,
        snapshot: true,
        receivedAt,
        ...(receivedMono === null ? {} : {receivedMono}),
        requestedAt,
        ...(requestedMono === null ? {} : {requestedMono}),
        url,
      };
    } finally {
      clearTimeout(timer);
    }
  }

  function toDate(value) {
    if (value === null || value === undefined || value === "") return null;
    const moment = typeof value === "number" ? new Date(value < 1e11 ? value * 1000 : value) : new Date(value);
    return Number.isNaN(moment.getTime()) ? null : moment;
  }

  function utc(value) {
    const moment = toDate(value);
    return moment ? moment.toISOString().slice(0, 16).replace("T", " ") + "Z" : "—";
  }

  function span(seconds) {
    if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—";
    const s = Math.abs(Math.round(seconds));
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : m ? `${m}m` : "< 1 min";
  }

  function plainAge(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return null;
    const s = Math.floor(seconds);
    if (s < 60) return "< 1 min old";
    const m = Math.floor(s / 60);
    if (m < 60) return `${m} min old`;
    const h = Math.floor(m / 60), remM = m % 60;
    if (h < 24) return remM ? `${h} hr ${remM} min old` : `${h} hr old`;
    const d = Math.floor(h / 24), remH = h % 24;
    return remH ? `${d} d ${remH} hr old` : `${d} d old`;
  }

  function relative(value) {
    const moment = toDate(value);
    if (!moment) return "";
    const seconds = (moment.getTime() - Date.now()) / 1000;
    return seconds >= 0 ? `in ${span(seconds)}` : `${span(seconds)} ago`;
  }

  function ageSpan(value) {
    const moment = toDate(value);
    return moment ? span((Date.now() - moment.getTime()) / 1000) : null;
  }

  function validPct(value) {
    return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 100;
  }

  function pct(value) {
    return validPct(value) ? `${Math.round(value)}%` : "—";
  }

  function bar(left) {
    if (!validPct(left)) return "";
    return `<span class="bar"><span style="width:${left}%;background:var(--link)"></span></span>`;
  }

  // A cell carries its column name, so a stacked (card) layout can show it beside the value.
  // The first cell is the card's own heading, so it keeps no label.
  function labelled(cells, headers) {
    return cells.map((cell, index) => index && headers[index]
      ? cell.replace(/^<td/, `<td data-label="${escapeHtml(headers[index])}"`) : cell).join("");
  }

  function table(headers, rows, stacked = false) {
    if (!rows.length) return '<p class="muted">None.</p>';
    return `<table><thead><tr>${headers.map(h => `<th>${escapeHtml(h)}</th>`).join("")}</tr></thead><tbody>`
      + rows.map(cells => `<tr>${stacked ? labelled(cells, headers) : cells.join("")}</tr>`).join("") + "</tbody></table>";
  }

  const td = (html, cls = "") => `<td${cls ? ` class="${cls}"` : ""}>${html}</td>`;
  const text = (value, cls = "") => td(value === null || value === undefined || value === "" ? "—" : escapeHtml(value), cls);
  const unknown = reason => `<p class="muted">Unknown: ${escapeHtml(String(reason || "no reason given").replaceAll("_", " "))}.</p>`;
  const clockUtc = (moment = Date.now()) => new Date(moment).toISOString().slice(11, 19) + " UTC";

  function chip(href, count, label, cls = "", key = "") {
    const identity = key ? ` data-detail-key="${escapeHtml(key)}"` : "";
    return `<a class="chip${cls ? ` ${cls}` : ""}" href="${escapeHtml(href)}"${identity}><b>${escapeHtml(count)}</b> ${escapeHtml(label)}</a>`;
  }

  // ---- Shared domain helpers (subscriptions & PRs) ----

  function readingState(freshness, ageS, thresholdS) {
    const aged = typeof ageS === "number" && Number.isFinite(ageS) && ageS >= 0;
    const limit = typeof thresholdS === "number" && thresholdS > 0 ? thresholdS : 900;
    if (freshness === "stale_last_good") return "last_good";
    if (freshness === "stale" || ((freshness === "fresh") && aged && ageS > limit)) return "stale";
    if (freshness === "fresh") return aged ? "fresh" : "unknown";
    return freshness ? String(freshness) : "missing";
  }

  function freshnessCell(state, ageS) {
    const age = typeof ageS === "number" && Number.isFinite(ageS) ? `${span(ageS)} old` : "age unknown";
    if (state === "fresh") return text(`fresh, ${age}`, "ok");
    if (state === "last_good") return text(`Last good reading, ${age}`, "warn");
    if (state === "stale") return text(`STALE, ${age}`, "bad");
    if (state === "unknown") return text(`FRESHNESS UNKNOWN, ${age}`, "bad");
    return text(state === "missing" ? "NO READING" : state.toUpperCase(), "bad");
  }

  function pp(value) {
    return typeof value === "number" && Number.isFinite(value) ? `${Math.round(Math.abs(value))} pp` : null;
  }

  function resetsInSeconds(weekly, now = Date.now()) {
    if (!weekly || weekly.status !== "ok") return null;
    if (weekly.reset_passed === true) return 0;
    if (typeof weekly.resets_in_s === "number" && Number.isFinite(weekly.resets_in_s)) return weekly.resets_in_s;
    const moment = toDate(weekly.resets_at);
    if (!moment || moment.getTime() <= 0) return null;
    return (moment.getTime() - now) / 1000;
  }

  function taskAccountPool(task) {
    if (!task || typeof task !== "object") return null;
    if (task.claude_account) {
      return Object.hasOwn(CLAUDE_ACCOUNTS, task.claude_account) ? CLAUDE_ACCOUNTS[task.claude_account] : "Claude, other account";
    }
    if (task.codex_account) {
      return Object.hasOwn(CODEX_ACCOUNTS, task.codex_account) ? CODEX_ACCOUNTS[task.codex_account] : "Codex, other account";
    }
    if (task.agent === "agy") {
      const acctRaw = typeof task.agy_account === "string" && task.agy_account.trim() ? task.agy_account.trim() : "";
      const model = String(task.observed_model || task.model || "").toLowerCase();
      if (!acctRaw) {
        if (model.startsWith("gemini")) return "Gemini (unspecified account)";
        if (model.startsWith("claude") || model.startsWith("gpt")) return "Gemini (Claude/GPT, unspecified account)";
        return "Gemini (unspecified account)";
      }
      const acctLabel = `Gemini account ${acctRaw}`;
      if (model.startsWith("gemini")) return `${acctLabel} (Gemini)`;
      if (model.startsWith("claude") || model.startsWith("gpt")) return `${acctLabel} (Claude/GPT)`;
      return acctLabel;
    }
    if (task.agent === "cursor") return "Cursor";
    if (task.agent === "grok") return "Grok";
    if (task.agent === "opencode") return "OpenCode";
    return null;
  }

  // Both Gemini quota rows share one sign-in.
  const SIGN_IN_ACCOUNTS = new Map([
    ["AGY Gemini", "AGY"],
    ["AGY Claude/GPT", "AGY"],
    ["Gemini account a (Gemini)", "AGY"],
    ["Gemini account a (Claude/GPT)", "AGY"],
    ["AGY b Gemini", "AGY b"],
    ["AGY b Claude/GPT", "AGY b"],
    ["Gemini account b (Gemini)", "AGY b"],
    ["Gemini account b (Claude/GPT)", "AGY b"],
    ["Grok bot", "Grok"],
  ]);

  const signInAccount = account => SIGN_IN_ACCOUNTS.get(account) ?? account;

  // A login can end after the snapshot was taken.
  const signInEnded = row => (toDate(row.expires_at)?.getTime() ?? Infinity) <= Date.now();

  function signInCell(account, logins) {
    const loginAccount = signInAccount(account);
    if (!logins) return text("unknown", "muted");
    if (logins.state === "pending") return text("checking…", "muted");
    const row = (Array.isArray(logins.accounts) ? logins.accounts : []).find(item => item.account === loginAccount);
    const others = (Array.isArray(logins.servers) ? logins.servers : []).filter(item => item.account === loginAccount);
    if (!row && !others.length) return text("no sign-in reader", "muted");
    const line = (login, start) => {
      const why = login.reason_code ? ` (${String(login.reason_code).replaceAll("_", " ")})` : "";
      if (signInEnded(login)) return [`${start}SIGNED OUT · ended ${relative(login.expires_at)}`, "bad"];
      if (login.logged_in === false) return [`${start}SIGNED OUT`, "bad"];
      const expires = toDate(login.expires_at), ends = expires ? ` · ends ${relative(login.expires_at)}` : "";
      if (login.logged_in !== true) return [`${start}UNKNOWN${why}${ends}`, "bad"];
      const daysLeft = expires ? (expires.getTime() - Date.now()) / 86400000 : Infinity;
      return [`${start}signed in${why}${ends}`, daysLeft < 3 ? "bad" : daysLeft < 7 ? "warn" : "ok"];
    };
    if (!others.length) return text(...line(row, ""));
    return td([...(row ? [line(row, "main · ")] : []), ...others.map(item => line(item, `${item.server} · `))]
      .map(([value, cls]) => `<div class="${cls}">${escapeHtml(value)}</div>`).join(""));
  }

  function liveAccounts(subs) {
    return (Array.isArray(subs?.providers) ? subs.providers : [])
      .flatMap(provider => Array.isArray(provider.accounts) ? provider.accounts : []).filter(row => !row.plan?.ended);
  }

  function summarizeSubscriptions(subs, logins) {
    const accounts = liveAccounts(subs);
    let redCount = 0, amberCount = 0, greenCount = 0, runsOut = 0, unknownCount = 0;
    for (const row of accounts) {
      const headroom = row.unspent_headroom || {};
      if (row.watch_only && headroom.status !== "runs_out") continue;  // nobody can use up what it leaves
      if (headroom.status === "red") redCount += 1;
      else if (headroom.status === "amber") amberCount += 1;
      else if (headroom.status === "green") greenCount += 1;
      else if (headroom.status === "runs_out") runsOut += 1;
      else unknownCount += 1;
    }
    const signedOut = [logins?.accounts, logins?.servers].flatMap(rows => Array.isArray(rows) ? rows : [])
      .filter(row => (row.logged_in === false || signInEnded(row)) && row.account !== "Grok").length;  // no work runs on it
    return {total: accounts.length, redCount, amberCount, greenCount, runsOut, unknownCount, signedOut};
  }

  // Why an account's entry in the drain plan is not used, by the server's plan_problem code.
  const PLAN_PROBLEMS = {
    file_unreadable: "the plan file cannot be read",
    entry_unreadable: "this account's entry in the plan has a wrong or missing field",
    deadline_passed: "the plan's deadline has passed",
    other_window: "the plan is for another week",
    setting_invalid: "the plan's allowed reset difference is set wrongly",
  };

  function subscriptionChips(subs, logins, href = "/subscriptions") {
    if (!subs) return [];
    const {redCount, amberCount, runsOut, unknownCount, signedOut} = summarizeSubscriptions(subs, logins);
    const out = [];
    const unspent = redCount + amberCount;
    const noun = unspent === 1 ? "pool unspent headroom" : "pools unspent headroom";
    const extras = [];
    if (redCount) extras.push(`${redCount} urgent`);
    if (unknownCount) extras.push(`${unknownCount} unknown`);
    const suffix = extras.length ? ` (${extras.join(", ")})` : "";
    const cls = redCount ? "bad" : (amberCount || unknownCount) ? "warn" : "";
    out.push(chip(href, unspent, noun + suffix, cls, "headroom"));
    if (runsOut) {
      const roNoun = runsOut === 1 ? "account runs out before reset" : "accounts run out before reset";
      out.push(chip(href, runsOut, roNoun, "warn", "runs-out"));
    }
    if (signedOut) out.push(chip(href, signedOut, "signed out", "bad", "signed-out"));
    return out;
  }

  function ciLabel(state) {
    if (state === "success") return ["CI green", "ok"];
    if (state === "failure" || state === "error") return ["CI red", "bad"];
    if (state === "pending" || state === "expected") return ["CI running", "warn"];
    return ["no CI yet", "muted"];
  }

  function reviewLabel(state) {
    if (state === "success") return ["approved", "ok"];
    if (state === "failure" || state === "error") return ["changes / refused", "bad"];
    if (state === "pending") return ["pending", "warn"];
    return ["none", "muted"];
  }

  function prLink(repo, pr) {
    const label = `${repo}#${pr.number}`;
    const safe = safeHttpUrl(pr.url);
    return safe ? `<a href="${escapeHtml(safe)}">${escapeHtml(label)}</a>` : escapeHtml(label);
  }

  function projectDisplayName(repo, privateIndex = null) {
    if (!repo || typeof repo !== "object") return "Unknown project";
    if (repo.private) {
      if (repo.key === "infra-private") return "Private infrastructure";
      return typeof privateIndex === "number" && privateIndex > 0
        ? `Private project ${privateIndex}`
        : "Private project";
    }
    if (typeof repo.name === "string" && repo.name.trim()) return repo.name.trim();
    if (typeof repo.repository === "string" && repo.repository.trim()) {
      return repo.repository.split("/").pop();
    }
    return typeof repo.key === "string" && repo.key.trim() ? repo.key.trim() : "Unknown project";
  }

  function projectAnchorId(repo, index = 0) {
    const fallback = `repo-${index + 1}`;
    if (!repo || typeof repo !== "object") return `project-${fallback}`;
    if (repo.monitor_key) return `project-${repo.monitor_key}`;
    if (repo.private) {
      if (repo.key === "infra-private") return "project-infra-private";
      return `project-private-${index + 1}`;
    }
    const raw = (typeof repo.key === "string" && repo.key.trim())
      || (typeof repo.name === "string" && repo.name.trim())
      || (typeof repo.repository === "string" && repo.repository.trim() ? repo.repository.split("/").pop() : "")
      || fallback;
    const cleaned = String(raw).toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "");
    return `project-${cleaned || fallback}`;
  }

  function monitorCatalogNotice(monitor) {
    return monitor?.status === "configuration_error"
      ? '<p class="warn">Project configuration unavailable (' + escapeHtml(monitor.reason) + ").</p>"
      : "";
  }

  function projectAccent(project, className = "") {
    if (!/^#[\da-f]{6}$/i.test(project?.accent ?? "")) return className ? ` class="${escapeHtml(className)}"` : "";
    const classes = className ? `${className} monitor-project-accent` : "monitor-project-accent";
    return ` class="${escapeHtml(classes)}" style="--project-accent:${project.accent}"`;
  }

  function repoCoverageIncomplete(repo) {
    if (!repo || repo.status !== "ok") return true;
    const list = Array.isArray(repo.pull_requests) ? repo.pull_requests : [];
    return typeof repo.open_total !== "number" || !Number.isFinite(repo.open_total) || repo.open_total > list.length;
  }

  function repoOpenCount(repo) {
    if (!repo || repo.status !== "ok") return 0;
    const list = Array.isArray(repo.pull_requests) ? repo.pull_requests : [];
    return typeof repo.open_total === "number" && Number.isFinite(repo.open_total) && repo.open_total >= 0
      ? Math.max(repo.open_total, list.length) : list.length;
  }

  function normalizedState(value) {
    return typeof value === "string" ? value.trim().toLowerCase() : "";
  }

  function isPullRequestUrl(url) {
    return url === "/api/git/pull-requests" || (typeof url === "string" && url.startsWith("/api/git/pull-requests?"));
  }

  function prSnapshotUnavailable(readingOrData, state = null) {
    const data = readingOrData && Object.hasOwn(readingOrData, "data") ? readingOrData.data : readingOrData;
    const snapState = normalizedState(state ?? (readingOrData && Object.hasOwn(readingOrData, "state") ? readingOrData.state : null));
    if (!data || data.status !== "ok" || snapState === "unavailable") return true;
    const repos = Array.isArray(data.repositories) ? data.repositories : null;
    if (data.coverage_partial && !repos?.length) return true;
    return Boolean(repos && repos.length > 0 && !repos.some(repo => repo && repo.status === "ok"));
  }

  function prChips(prs, href = "/pull-requests", prState = null, ageS = null) {
    if (!prs) return [];
    const repos = Array.isArray(prs.repositories) ? prs.repositories : [];
    const unavailable = prState === "unavailable" || prSnapshotUnavailable(prs, prState);
    if (unavailable) return [chip(href, "?", "PRs unknown", "warn")];
    const expired = prState === "expired" || prState === true;
    const ageUnknown = prState === "unknown";
    const unbounded = prState === "unbounded";
    const open = repos.reduce((sum, repo) => sum + repoOpenCount(repo), 0);
    const queued = repos.reduce((sum, repo) => sum + (repo.status === "ok" ? (repo.pull_requests || []).filter(pr => pr.queue).length : 0), 0);
    const partial = repos.some(repo => repo.status !== "ok");
    const truncated = repos.some(repo => repo.status === "ok" && repoCoverageIncomplete(repo));
    const ageText = ageUnknown ? null : plainAge(ageS);
    const caveats = [];
    if (expired) caveats.push("stale");
    if (ageUnknown) caveats.push("age unknown");
    if (unbounded) caveats.push("freshness unknown");
    if (partial) caveats.push("a repository is unknown");
    else if (prs.coverage_partial) caveats.push("coverage incomplete");
    if (truncated) caveats.push("not all PRs listed");
    const parens = ageText ? [ageText, ...caveats] : caveats;
    const openWord = open === 1 ? "open PR" : "open PRs";
    const suffix = parens.length ? ` (${parens.join(", ")})` : "";
    return [chip(href, prs.coverage_partial && open === 0 ? "?" : open,
      `${openWord}, ${queued} queued${suffix}`, caveats.length ? "warn" : "")];
  }

  // ---- Panel age: one helper for every page ----
  //
  // A panel's age is X-Snapshot-Age-S plus the time since this response was received.
  // A missing, empty, or non-decimal header is unknown. Number("") is 0, so the raw
  // header is parsed here and an empty value never becomes a fresh zero-second age.
  // Payload timestamps (observed_at, read_at) are not an age.

  function headerRaw(reading, headerKey, parsedKey) {
    if (reading && Object.hasOwn(reading, headerKey)) return reading[headerKey];
    return reading ? reading[parsedKey] : undefined;
  }

  function parseSnapshotSeconds(raw) {
    if (typeof raw === "number") return Number.isFinite(raw) && raw >= 0 ? raw : null;
    if (typeof raw !== "string") return null;
    const text = raw.trim();
    if (!/^\d+(?:\.\d+)?$/.test(text)) return null;
    const value = Number(text);
    return Number.isFinite(value) && value >= 0 ? value : null;
  }

  function heldElapsed(reading, elapsed) {
    const prior = reading && reading._elapsedS;
    const stable = typeof prior === "number" && Number.isFinite(prior) ? Math.max(prior, elapsed) : elapsed;
    if (reading && typeof reading === "object") reading._elapsedS = stable;
    return stable;
  }

  function panelAgeSeconds(reading, now = Date.now()) {
    const headerAge = parseSnapshotSeconds(headerRaw(reading, "ageHeader", "age"));
    if (headerAge === null) return null;
    if (typeof now !== "number" || !Number.isFinite(now)) return null;
    const received = reading && reading.receivedAt;
    // A non-finite receipt is a broken clock, not "just arrived". Missing receipt stays elapsed 0
    // so a fixture that only carries the header still shows that header.
    if (typeof received === "number" && !Number.isFinite(received)) return null;
    const receivedMono = reading && reading.receivedMono;
    if (typeof receivedMono === "number") {
      if (!Number.isFinite(receivedMono)) return null;
      const monoNow = snapshotClockStamp();
      if (typeof monoNow !== "number" || !Number.isFinite(monoNow)) return null;
      return headerAge + heldElapsed(reading, Math.max(0, (monoNow - receivedMono) / 1000));
    }
    const elapsed = typeof received === "number" ? Math.max(0, (now - received) / 1000) : 0;
    return headerAge + heldElapsed(reading, elapsed);
  }

  function panelBoundSeconds(reading) {
    const bound = parseSnapshotSeconds(headerRaw(reading, "boundHeader", "bound"));
    return bound !== null && bound > 0 ? bound : null;
  }

  // Ages read "4 min old" (plainAge); a bound is a length of time, "3 min 30 s", never "210s".
  function formatSnapshotSeconds(value) {
    return plainAge(value) || "unknown";
  }

  function formatBoundSeconds(value) {
    if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return "unknown";
    const total = Math.round(value);
    const minutes = Math.floor(total / 60), rest = total % 60;
    if (!minutes) return `${rest} s`;
    return rest ? `${minutes} min ${rest} s` : `${minutes} min`;
  }

  function panelFreshness(reading, now = Date.now()) {
    const age = panelAgeSeconds(reading, now);
    const bound = panelBoundSeconds(reading);
    const snapState = normalizedState(reading && reading.state);
    const noData = !reading || reading.data == null;
    const unavailable = noData || snapState === "unavailable"
      || (isPullRequestUrl(reading && reading.url) && prSnapshotUnavailable(reading));
    if (unavailable) return {state: "unavailable", age, bound};
    if (age === null) return {state: "unknown", age: null, bound};
    if (snapState === "stale" || (bound !== null && age > bound)) return {state: "stale", age, bound};
    if (bound === null) return {state: "unknown", age, bound: null};
    return {state: "fresh", age, bound};
  }

  function prSnapshotState(reading, now = Date.now()) {
    if (!reading || !reading.data || prSnapshotUnavailable(reading)) {
      return {status: "unavailable", expired: false, unavailable: true};
    }
    const age = panelAgeSeconds(reading, now);
    const bound = panelBoundSeconds(reading);
    // Missing age and a missing bound are different. The body must not say the age is unknown
    // when the header age was measured and only the bound is unusable.
    if (age === null) return {status: "unknown", reason: "age", expired: false, unavailable: false};
    if (bound === null) return {status: "unbounded", reason: "bound", expired: false, unavailable: false};
    const expired = age > bound;
    return {status: expired ? "expired" : "fresh", expired, unavailable: false};
  }

  function prSnapshotFresh(reading, now = Date.now()) {
    return prSnapshotState(reading, now).status === "fresh";
  }

  function prSnapshotExpired(reading, now = Date.now()) {
    return prSnapshotState(reading, now).expired;
  }

  const FRESHNESS_LABELS = {
    fresh: "fresh",
    stale: "STALE",
    unknown: "freshness unknown",
    unavailable: "unavailable",
  };

  const DEFAULT_SOURCE_LABELS = ["Usage", "API balances", "Sign-in"];

  function headingAge(readings, badOnFailure, attemptedAt = null, sourceLabels = DEFAULT_SOURCE_LABELS, now = Date.now()) {
    const sources = Array.isArray(readings) ? readings : [];
    const moment = sources[0]?.receivedAt ?? attemptedAt;
    const label = sources.length ? "Fetched" : "Last attempt";
    const fetched = moment ? `${label} at ${clockUtc(moment)}` : `${label} time unknown`;
    if (!sources.length) return {text: `${fetched} · unavailable · source age unknown`, bad: Boolean(badOnFailure)};
    let bad = false, caution = false;
    const labels = sources.map((reading, index) => {
      const fresh = panelFreshness(reading, now);
      bad ||= fresh.state === "stale" || fresh.state === "unavailable";
      caution ||= fresh.state === "unknown";
      const prefix = sources.length > 1 ? `${(sourceLabels && sourceLabels[index]) || "Source"}: ` : "";
      return `${prefix}${FRESHNESS_LABELS[fresh.state]} · ${fresh.age === null ? "source age unknown" : formatSnapshotSeconds(fresh.age)}`
        + ` · bound ${formatBoundSeconds(fresh.bound)}`;
    });
    return {text: `${fetched} · ${labels.join("; ")}`, bad, caution};
  }

  function plainHeadingAge(readings, badOnFailure, sourceLabels = DEFAULT_SOURCE_LABELS, now = Date.now()) {
    const sources = Array.isArray(readings) ? readings : [];
    if (!sources.length) return {text: "Unavailable", bad: Boolean(badOnFailure), caution: false};
    let bad = false, caution = false;
    const notes = [];
    sources.forEach((reading, index) => {
      const fresh = panelFreshness(reading, now);
      if (fresh.state === "fresh") return;
      bad ||= fresh.state === "stale" || fresh.state === "unavailable";
      caution ||= fresh.state === "unknown";
      const prefix = sources.length > 1 ? `${(sourceLabels && sourceLabels[index]) || "Source"}: ` : "";
      const ageText = plainAge(fresh.age);
      if (fresh.state === "stale") {
        notes.push(`${prefix}stale${ageText ? ` (${ageText})` : ""}`);
      } else if (fresh.state === "unavailable") {
        notes.push(`${prefix}unavailable`);
      } else {
        notes.push(`${prefix}${fresh.age === null ? "age unknown" : `freshness unknown (${ageText})`}`);
      }
    });
    if (!notes.length) return {text: "", bad: false, caution: false};
    const textValue = notes.join("; ");
    return {text: textValue.charAt(0).toUpperCase() + textValue.slice(1), bad, caution};
  }

  function readingObservedAtMs(reading, age, now) {
    if (age === null || typeof now !== "number" || !Number.isFinite(now)) return null;
    const headerAge = parseSnapshotSeconds(headerRaw(reading, "ageHeader", "age"));
    const ms = headerAge !== null && reading && typeof reading.receivedAt === "number" && Number.isFinite(reading.receivedAt)
      ? reading.receivedAt - headerAge * 1000
      : now - age * 1000;
    return Number.isFinite(ms) && Math.abs(ms) <= 8.64e15 ? ms : null;
  }

  function newestAttemptMs(panels) {
    let latest = null;
    for (const panel of panels) {
      const value = panel && panel.attemptedAt;
      if (typeof value === "number" && Number.isFinite(value) && Math.abs(value) <= 8.64e15) {
        if (latest === null || value > latest) latest = value;
      }
    }
    return latest;
  }

  function pageAsOf(panels, now = Date.now()) {
    const list = Array.isArray(panels) ? panels : [];
    const failed = list.filter(panel => panel.ok === false && panel.refusal !== true);
    const loaded = list.filter(panel => panel.ok === true);
    const fallbackMs = typeof now === "number" && Number.isFinite(now) && Math.abs(now) <= 8.64e15 ? now : null;
    if (failed.length) {
      const attemptMs = newestAttemptMs(failed) ?? fallbackMs;
      const clock = attemptMs !== null ? clockUtc(attemptMs) : "time unknown";
      return {text: `Couldn't refresh, last attempt ${clock}`, retry: true, cls: "bad"};
    }
    if (!loaded.length) {
      const refused = list.filter(panel => panel.ok === false && panel.refusal === true);
      if (refused.length) {
        const attemptMs = newestAttemptMs(refused) ?? fallbackMs;
        const clock = attemptMs !== null ? clockUtc(attemptMs) : "time unknown";
        return {text: `Nothing is available in this view, ${clock}`, retry: false, cls: "muted"};
      }
      return {text: "Loading…", retry: false, cls: "muted"};
    }
    let oldestAge = null;
    let oldestObservedMs = null;
    let anyStale = false;
    let anyUnavailable = false;
    let anyAgeUnknown = false;
    let anyFreshnessUnknown = false;
    for (const panel of loaded) {
      const readings = Array.isArray(panel.readings) ? panel.readings : [];
      if (!readings.length) {
        anyAgeUnknown = true;
        continue;
      }
      for (const reading of readings) {
        const fresh = panelFreshness(reading, now);
        if (fresh.state === "stale") anyStale = true;
        else if (fresh.state === "unavailable") anyUnavailable = true;
        else if (fresh.state === "unknown") {
          if (fresh.age === null) anyAgeUnknown = true;
          else anyFreshnessUnknown = true;
        }
        if (fresh.age !== null && (oldestAge === null || fresh.age > oldestAge)) {
          oldestAge = fresh.age;
          oldestObservedMs = readingObservedAtMs(reading, fresh.age, now);
        }
      }
    }
    if (oldestAge === null || oldestObservedMs === null) {
      return {text: "As of unknown", retry: false, cls: anyUnavailable ? "bad" : "warn"};
    }
    const ageText = plainAge(oldestAge);
    const notes = ageText ? [ageText] : [];
    if (anyUnavailable) notes.push("some sources unavailable");
    else if (anyStale) notes.push("some data stale");
    else if (anyAgeUnknown) notes.push("some ages unknown");
    else if (anyFreshnessUnknown) notes.push("freshness unknown");
    const detail = notes.length ? ` (${notes.join(", ")})` : "";
    const cls = (anyStale || anyUnavailable) ? "bad" : (anyAgeUnknown || anyFreshnessUnknown) ? "warn" : "muted";
    return {text: `As of ${clockUtc(oldestObservedMs)}${detail}`, retry: false, cls};
  }

  // ---- Panel error handling, announcements & runner ----

  function isRefusal(error) {
    const message = String(error && error.message ? error.message : error);
    const status = /HTTP (\d{3})/.exec(message);
    return Boolean(status) && (status[1] === "401" || status[1] === "403");
  }

  function failureSentence(error) {
    const message = String(error && error.message ? error.message : error);
    const status = /HTTP (\d{3})/.exec(message);
    if (status) {
      const code = Number(status[1]);
      if (code === 401 || code === 403) return "This panel couldn't load: the source refused the request.";
      if (code === 404) return "This panel couldn't load: the source was not found.";
      if (code >= 500) return "This panel couldn't load: the source failed.";
      return "This panel couldn't load: the source rejected the request.";
    }
    if (/abort|timeout|timed out/i.test(message)) return "This panel couldn't load: the source did not answer in time.";
    if (/JSON/i.test(message)) return "This panel couldn't load: the source returned data this page could not read.";
    return "This panel couldn't load.";
  }

  function panelError(panel, error) {
    const name = escapeHtml(panel.label || panel.id);
    const detail = escapeHtml(error && error.message ? error.message : error);
    return `<p class="error">${failureSentence(error)}</p>`
      + `<p><button type="button" class="retry" data-retry-panel="${escapeHtml(panel.id)}" aria-label="Retry ${name}">Retry</button></p>`
      + `<details><summary>Technical detail</summary><p class="muted">${detail}</p></details>`;
  }

  function panelUnavailable() {
    return '<p class="muted">This panel isn\'t available in this view.</p>';
  }

  function announce(panel, state) {
    if (panel.state === state) return;
    panel.state = state;
    const region = document.getElementById(`${panel.id}-status`);
    if (!region) return;
    const name = panel.label || panel.id;
    region.textContent = state === "loading" ? `Loading ${name}.`
      : state === "ready" ? `${name} loaded.`
      : state === "unavailable" ? `${name} isn't available in this view.`
      : `${name} couldn't load.`;
  }

  function updatePanelAge(panel, now = Date.now()) {
    const age = document.getElementById(`${panel.id}-age`);
    if (!age) return;
    const line = headingAge(panel.readings, panel.ok === false && !panel.refusal, panel.attemptedAt, panel.sourceLabels, now);
    age.textContent = line.text;
    age.className = line.bad ? "age bad" : line.caution ? "age warn" : "age";
  }

  function showRefresh(panels) {
    const status = document.getElementById("last-refresh");
    const retry = document.getElementById("refresh-retry");
    if (!status) return;
    const realFailure = panels.some(panel => panel.ok === false && panel.refusal !== true);
    const anyLoaded = panels.some(panel => panel.ok === true);
    if (!realFailure) {
      status.textContent = anyLoaded ? `Updated ${clockUtc()} · every 30 s` : `Nothing is available in this view, ${clockUtc()}`;
      if (retry) retry.hidden = true;
      return;
    }
    status.textContent = `Couldn't refresh, last attempt ${clockUtc()}`;
    if (retry) retry.hidden = false;
  }

  const DEFAULT_OPTIONAL = new Set(["/api/git/pull-requests", "/api/state/routing-budget", "/api/runtime/logins"]);

  const ROW_KEY_ATTRS = ["data-entry-id", "data-decision-key", "data-delivery-key", "data-delivery-id", "data-thread-id", "data-disk-key", "data-fold-key", "data-subfold-key", "data-detail-key", "data-details-key"];
  const FOCUS_KEY_ATTRS = ["data-retry-panel", "data-delivery-key", "data-delivery-id", "data-open-message", "data-thread-id", "data-select-task", "data-filter-host", "data-filter-failure-stage", "data-filter-failure-code", "data-outcome", "href", "name", "aria-label"];

  function nearestRowKey(el, container) {
    let cur = el;
    while (cur && cur !== container) {
      if (typeof cur.getAttribute === "function") {
        for (const attr of ROW_KEY_ATTRS) {
          const val = cur.getAttribute(attr);
          if (val) return `${attr}=${val}`;
        }
      }
      if (cur !== el && typeof cur.id === "string" && cur.id) return `id=${cur.id}`;
      cur = cur.parentElement || null;
    }
    return "";
  }

  function detailsKeyList(container) {
    if (!container || typeof container.querySelectorAll !== "function") return [];
    const nodes = Array.from(container.querySelectorAll("details"));
    const counts = new Map();
    return nodes.map((node, index) => {
      if (node.id) return {node, key: `id:${node.id}`};
      const rowKey = nearestRowKey(node, container);
      const sum = node.querySelector?.("summary")?.textContent?.trim() || "";
      const base = rowKey
        ? `row:${rowKey}`
        : (sum ? `sum:${sum}` : `idx:${index}`);
      const seen = counts.get(base) || 0;
      counts.set(base, seen + 1);
      return {node, key: `${base}#${seen}`};
    });
  }

  function focusDescriptor(el, container) {
    if (!el || typeof el !== "object") return null;
    if (typeof el.id === "string" && el.id) return {by: "id", value: el.id};
    const tag = typeof el.tagName === "string" ? el.tagName.toLowerCase() : "";
    if (!tag) return null;
    const rowKey = nearestRowKey(el, container);
    const getAttr = typeof el.getAttribute === "function" ? name => el.getAttribute(name) : () => null;
    for (const attr of FOCUS_KEY_ATTRS) {
      const value = getAttr(attr);
      if (value) return {by: "attr", tag, rowKey, attr, value};
    }
    if (tag === "summary" && rowKey) return {by: "summary", tag, rowKey};
    const label = typeof el.textContent === "string" ? el.textContent.trim() : "";
    return label ? {by: "text", tag, rowKey, label} : null;
  }

  function sameFocusDescriptor(a, b) {
    if (!a || !b || a.by !== b.by) return false;
    if (a.by === "id") return a.value === b.value;
    if (a.tag !== b.tag || a.rowKey !== b.rowKey) return false;
    if (a.by === "summary") return true;
    if (a.by === "attr") return a.attr === b.attr && a.value === b.value;
    if (a.by === "text") return a.label === b.label;
    return false;
  }

  function focusKey(el, container) {
    const desc = focusDescriptor(el, container);
    if (!desc) return null;
    if (desc.by === "id" || !container || typeof container.querySelectorAll !== "function") return {...desc, nth: 0};
    const nodes = Array.from(container.querySelectorAll(desc.tag));
    const matches = nodes.filter(node => sameFocusDescriptor(focusDescriptor(node, container), desc));
    // A duplicate link can change position or disappear while its destination stays.
    if (desc.tag === "a" && matches.length !== 1) return null;
    return {...desc, nth: matches.indexOf(el)};
  }

  function restoreFocus(container, key) {
    if (!key || !container) return;
    let target = null;
    if (key.by === "id" && typeof document.getElementById === "function") {
      const found = document.getElementById(key.value);
      if (found && (typeof container.contains !== "function" || container.contains(found))) target = found;
    } else if (typeof container.querySelectorAll === "function") {
      const nodes = Array.from(container.querySelectorAll(key.tag));
      const matches = nodes.filter(node => sameFocusDescriptor(focusDescriptor(node, container), key));
      if (key.tag !== "a" || matches.length === 1) target = matches[key.nth];
    }
    if (target && typeof target.focus === "function") {
      try { target.focus({preventScroll: true}); } catch { target.focus(); }
    }
  }

  function replaceHtmlPreservingFocus(container, nextHtml) {
    if (!container) return;
    const active = typeof document === "object" && document ? document.activeElement : null;
    const hasFocus = Boolean(active && typeof container.contains === "function" && container.contains(active));
    if (
      hasFocus
      && container._machineryLastHtml === nextHtml
      && container._machineryRenderedHtml === container.innerHTML
    ) return;
    const key = hasFocus ? focusKey(active, container) : null;
    const prevDetails = detailsKeyList(container);
    const openDetails = prevDetails.some(item => item.node.open)
      ? new Set(prevDetails.filter(item => item.node.open).map(item => item.key))
      : null;
    container.innerHTML = nextHtml;
    container._machineryLastHtml = nextHtml;
    container._machineryRenderedHtml = container.innerHTML;
    if (openDetails) {
      for (const item of detailsKeyList(container)) {
        if (openDetails.has(item.key)) item.node.open = true;
      }
    }
    if (key) restoreFocus(container, key);
    // A removed control (or one now hidden in a closed disclosure) needs a local Tab restart.
    if (hasFocus && document.activeElement === document.body) {
      const heading = container.closest?.("section, header")?.querySelector("h1, h2");
      if (heading) {
        heading.setAttribute("tabindex", "-1");
        heading.focus();
      }
    }
  }

  function createPanelRunner(options) {
    const panels = Array.isArray(options?.panels) ? options.panels : [];
    const optionalUrls = options?.optionalUrls || DEFAULT_OPTIONAL;
    const renderChips = typeof options?.renderChips === "function" ? options.renderChips : null;
    const onAfterLoad = typeof options?.onAfterLoad === "function" ? options.onAfterLoad : null;
    const fetchImpl = typeof options?.fetchJson === "function" ? options.fetchJson : fetchJson;
    const singleAsOf = Boolean(options?.singleAsOf);
    const latest = {};
    const inFlight = new Set();

    function panelAgeLine(readings, badOnFailure, attemptedAt, sourceLabels, now = Date.now()) {
      return singleAsOf
        ? plainHeadingAge(readings, badOnFailure, sourceLabels, now)
        : headingAge(readings, badOnFailure, attemptedAt, sourceLabels, now);
    }

    function paintPanelAge(panel, now = Date.now()) {
      const age = document.getElementById(`${panel.id}-age`);
      if (!age) return;
      const line = panelAgeLine(panel.readings, panel.ok === false && !panel.refusal, panel.attemptedAt, panel.sourceLabels, now);
      age.textContent = line.text;
      age.className = line.bad ? "age bad" : line.caution ? "age warn" : "age";
    }

    function showRefreshStatus(now = Date.now()) {
      if (!singleAsOf) {
        showRefresh(panels);
        return;
      }
      const status = document.getElementById("last-refresh");
      const retry = document.getElementById("refresh-retry");
      if (!status) return;
      const info = pageAsOf(panels, now);
      status.textContent = info.text;
      status.className = info.cls;
      if (retry) retry.hidden = !info.retry;
    }

    function fetchShared(url, batch) {
      if (!batch) return fetchImpl(url);
      if (!batch.has(url)) batch.set(url, fetchImpl(url));
      return batch.get(url).then(reading => (reading && typeof reading === "object" ? {...reading} : reading));
    }

    function readSource(url, index, batch = null) {
      if (index === 0 || !optionalUrls.has(url)) return fetchShared(url, batch);
      const missing = {data: null, age: null, snapshot: false, url};
      return Promise.race([
        fetchShared(url, batch).catch(() => missing),
        new Promise(resolve => setTimeout(() => resolve(missing), OPTIONAL_WAIT_MS)),
      ]);
    }

    function updateChips() {
      if (!renderChips) return;
      const box = document.getElementById("chips");
      if (box) replaceHtmlPreservingFocus(box, renderChips(latest));
    }

    async function loadPanelWithBatch(panel, batch = null) {
      if (inFlight.has(panel.id)) return;
      inFlight.add(panel.id);
      panel.attemptedAt = Date.now();
      const content = document.getElementById(`${panel.id}-content`);
      const age = document.getElementById(`${panel.id}-age`);
      if (age && !age.textContent && !singleAsOf) age.textContent = "Loading…";
      if (panel.state !== "ready") announce(panel, "loading");
      try {
        const readings = await Promise.all(panel.urls.map((url, index) => readSource(url, index, batch)));
        const data = readings.map(reading => reading.data);
        panel.readings = readings;
        const renderNow = Date.now();
        const renderArgs = panel.withReadings ? [...data, readings, renderNow] : data;
        if (content) replaceHtmlPreservingFocus(content, panel.render(...renderArgs));
        latest[panel.id] = data[0];
        if (typeof panel.onData === "function") panel.onData(data, latest, readings, renderNow);
        if (onAfterLoad) onAfterLoad(panel, data, latest);
        const ageLine = panelAgeLine(readings, false, panel.attemptedAt, panel.sourceLabels, renderNow);
        if (age) {
          age.textContent = ageLine.text;
          age.className = ageLine.bad ? "age bad" : ageLine.caution ? "age warn" : "age";
        }
        panel.ok = true;
        panel.refusal = false;
        announce(panel, "ready");
        if (panel.retry && panel.retry(...data)) {
          panel.retries = (panel.retries || 0) + 1;
          if (panel.retries <= RETRY_LIMIT) setTimeout(() => loadPanel(panel), 3000);
        } else {
          panel.retries = 0;
        }
      } catch (error) {
        const refused = isRefusal(error);
        if (content) {
          replaceHtmlPreservingFocus(content, refused && !panel.retryOnRefusal ? panelUnavailable()
            : (typeof panel.renderError === "function" ? panel.renderError(error) : null) ?? panelError(panel, error));
        }
        const ageLine = panelAgeLine(null, !refused, panel.attemptedAt, panel.sourceLabels);
        panel.readings = null;
        if (age) {
          age.textContent = ageLine.text;
          age.className = ageLine.bad ? "age bad" : "age";
        }
        latest[panel.id] = null;
        if (typeof panel.onError === "function") panel.onError(latest);
        panel.ok = false;
        panel.refusal = refused;
        announce(panel, refused ? "unavailable" : "error");
      } finally {
        inFlight.delete(panel.id);
      }
    }

    function loadPanel(panel) {
      return loadPanelWithBatch(panel, null);
    }

    async function retryPanel(id) {
      const panel = panels.find(item => item.id === id);
      if (!panel) return;
      await loadPanel(panel);
      updateChips();
      showRefreshStatus();
    }

    async function refreshAll() {
      loadVersion();
      const batch = new Map();
      await Promise.all(panels.map(panel => loadPanelWithBatch(panel, batch)));
      updateChips();
      showRefreshStatus();
    }

    function bindEvents() {
      if (typeof document !== "object" || !document) return;
      const retryBtn = document.getElementById("refresh-retry");
      if (retryBtn && !retryBtn.dataset?.bound && typeof retryBtn.addEventListener === "function") {
        if (retryBtn.dataset) retryBtn.dataset.bound = "1";
        retryBtn.addEventListener("click", () => { refreshAll(); });
      }
      if (typeof document.addEventListener === "function" && !document._machineryRetryBound) {
        document._machineryRetryBound = true;
        document.addEventListener("click", event => {
          const target = event.target && typeof event.target.closest === "function"
            ? event.target.closest("button[data-retry-panel]") : null;
          if (target) retryPanel(target.dataset.retryPanel);
        });
      }
    }

    function start() {
      bindEvents();
      refreshAll();
      setInterval(refreshAll, REFRESH_MS);
      // This clock advances even if a refresh stalls or the network disappears. It makes no requests.
      setInterval(() => {
        const now = Date.now();
        panels.filter(panel => panel.ok !== undefined).forEach(panel => {
          paintPanelAge(panel, now);
          if (typeof panel.onTick === "function") panel.onTick(panel, latest, updateChips, now);
        });
        if (singleAsOf) showRefreshStatus(now);
      }, 1000);
    }

    return {panels, latest, loadPanel, retryPanel, refreshAll, start};
  }

  // ---- Shared full account table (#3608): used by /machinery and /subscriptions ----

  const ACCOUNT_DEFAULT_BOUND_S = 900; // not-a-parameter: fallback display bound when server omits bound_s
  const ACCOUNT_TABLE_HEADERS = Object.freeze([
    "Account",
    "Verdict",
    "Weekly left",
    "Reset",
    "Speed",
    "Agents",
    "5-hour",
    "Prepaid credit",
    "Plan end",
    "Sign-in",
    "Reading",
  ]);

  const ACCOUNT_NUM = new Intl.NumberFormat("en-US", {maximumFractionDigits: 2});
  const ACCOUNT_WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const ACCOUNT_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  const ACCOUNT_POOL_LABELS = Object.freeze({
    "claude:a": "Claude a", // not-a-parameter: UI display label lookup
    "claude:b": "Claude b", // not-a-parameter: UI display label lookup
    "codex:a": "Codex a", // not-a-parameter: UI display label lookup
    "codex:b": "Codex b", // not-a-parameter: UI display label lookup
    "agy:gemini": "Gemini account a (Gemini)", // not-a-parameter: UI display label lookup
    "agy:gemini:b": "Gemini account b (Gemini)", // not-a-parameter: UI display label lookup
    "agy:claude_gpt": "Gemini account a (Claude/GPT)", // not-a-parameter: UI display label lookup
    "agy:claude_gpt:b": "Gemini account b (Claude/GPT)", // not-a-parameter: UI display label lookup
    grok: "Grok bot", // not-a-parameter: UI display label lookup
  });

  const ACCOUNT_POOL_IDS_BY_NAME = Object.freeze({
    ...Object.fromEntries(Object.entries(ACCOUNT_POOL_LABELS).map(([id, label]) => [label, id])),
    "AGY Gemini": "agy:gemini", // not-a-parameter: legacy UI display alias
    "AGY b Gemini": "agy:gemini:b", // not-a-parameter: legacy UI display alias
    "AGY Claude/GPT": "agy:claude_gpt", // not-a-parameter: legacy UI display alias
    "AGY b Claude/GPT": "agy:claude_gpt:b", // not-a-parameter: legacy UI display alias
  });

  const ACCOUNT_REASONS = Object.freeze({
    stale_reading: "reading is stale",
    stale: "reading is stale",
    no_reading: "no reading yet",
    reset_passed: "reset passed; awaiting reading",
    reset_unknown: "reset not reported",
    too_early_in_window: "too early in window",
    recent_use_unknown: "less than 1 h measured",
    lower_bound_spend: "spend lower bound only",
    balance_unmeasured: "not measured",
    burn_rate_not_measured: "speed not measured",
    no_expiry: "no end date",
    weekly_used_up: "weekly window used up",
    session_used_up: "5-hour window used up",
    credit_used_up: "credits used up",
    conserve: "held by conserve plan",
    cto_reserve: "held for CTO reserve",
    not_reported: "not reported by provider",
    ...PLAN_PROBLEMS,
  });

  function accountVerdictMeta(verdict) {
    return {
      used_up: {symbol: "✖", label: "Used up", cls: "is-used-up", textCls: "bad", tier: 0},
      too_fast: {symbol: "▲", label: "Too fast", cls: "is-too-fast", textCls: "bad", tier: 1},
      too_slow: {symbol: "▽", label: "Too slow", cls: "is-too-slow", textCls: "warn", tier: 2},
      unknown: {symbol: "?", label: "Unknown", cls: "is-unknown", textCls: "warn", tier: 3},
      ok: {symbol: "●", label: "Ok", cls: "is-ok", textCls: "ok", tier: 4},
    }[verdict] || null;
  }

  function accountPlainReason(code) {
    if (!code) return "";
    return Object.hasOwn(ACCOUNT_REASONS, code) ? ACCOUNT_REASONS[code] : String(code).replaceAll("_", " ");
  }

  function accountReportedDate(value) {
    const moment = toDate(value);
    return moment && moment.getTime() > 0 ? moment : null;
  }

  function formatAccountTimeLeft(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0) return "";
    const totalMin = Math.max(1, Math.round(seconds / 60));
    if (totalMin >= 1440) {
      const totalHours = Math.round(seconds / 3600);
      const d = Math.floor(totalHours / 24);
      const h = totalHours % 24;
      return h ? `in ${d} d ${h} h` : `in ${d} d`;
    }
    if (totalMin >= 60) {
      const h = Math.floor(totalMin / 60);
      const m = totalMin % 60;
      return m ? `in ${h} h ${m} m` : `in ${h} h`;
    }
    return `in ${totalMin} m`;
  }

  function formatAccountDuration(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0) return "";
    const totalMin = Math.max(1, Math.round(seconds / 60));
    if (totalMin >= 1440) {
      const totalHours = Math.round(seconds / 3600);
      const d = Math.floor(totalHours / 24);
      const h = totalHours % 24;
      return h ? `${d} d ${h} h` : `${d} d`;
    }
    if (totalMin >= 60) {
      const h = Math.floor(totalMin / 60);
      const m = totalMin % 60;
      return m ? `${h} h ${m} m` : `${h} h`;
    }
    return `${totalMin} m`;
  }

  function formatAccountResetDate(iso) {
    const d = accountReportedDate(iso);
    if (!d) return "";
    const day = ACCOUNT_WEEKDAYS[d.getUTCDay()];
    const month = ACCOUNT_MONTHS[d.getUTCMonth()];
    const hh = String(d.getUTCHours()).padStart(2, "0");
    const mm = String(d.getUTCMinutes()).padStart(2, "0");
    return `${day} ${d.getUTCDate()} ${month}, ${hh}:${mm} UTC`;
  }

  function formatAccountShortDate(iso) {
    if (typeof iso === "string" && /^\d{4}-\d{2}-\d{2}$/.test(iso)) return iso;
    const d = accountReportedDate(iso);
    return d ? d.toISOString().slice(0, 10) : "";
  }

  function formatCreditBalance(value, unit) {
    if (typeof value !== "number" || !Number.isFinite(value)) return null;
    if (unit === "USD") return `$${ACCOUNT_NUM.format(value)} USD`;
    return unit ? `${ACCOUNT_NUM.format(value)} ${unit}` : ACCOUNT_NUM.format(value);
  }

  function accountDaysUntil(iso, now = Date.now()) {
    if (typeof iso === "string" && /^\d{4}-\d{2}-\d{2}$/.test(iso)) {
      const d = Date.parse(`${iso}T00:00:00Z`);
      if (Number.isFinite(d)) return Math.ceil((d - now) / 86400000);
    }
    const d = accountReportedDate(iso);
    return d ? Math.ceil((d.getTime() - now) / 86400000) : null;
  }

  function normalizeCreditEntries(creditPools, staleAfterS = ACCOUNT_DEFAULT_BOUND_S, now = Date.now(), elapsedS = 0) {
    const byAccount = new Map();
    const standalone = [];
    const list = Array.isArray(creditPools) ? creditPools : [];
    for (const pool of list) {
      if (!pool || typeof pool !== "object") continue;
      const id = String(pool.id || "");
      const account = String(pool.account || id);
      const unit = pool.unit || null;
      const leftFig = pool.left && typeof pool.left === "object" ? pool.left : null;
      const expFig = pool.expires_at && typeof pool.expires_at === "object" ? pool.expires_at : null;
      const spentFig = pool.spent && typeof pool.spent === "object" ? pool.spent : null;
      const rawAge = [leftFig?.age_s, spentFig?.age_s, expFig?.age_s].find(v => typeof v === "number" && Number.isFinite(v) && v >= 0);
      const ageS = typeof rawAge === "number" ? rawAge + Math.max(0, elapsedS || 0) : null;
      const stale = ageS !== null && staleAfterS > 0 && ageS > staleAfterS;
      const lowerBound = pool.spent_lower_bound === true || pool.spend_lower_bound === true;
      const rawBal = leftFig && typeof leftFig.value === "number" && Number.isFinite(leftFig.value) ? leftFig.value : null;
      const balance = stale || lowerBound ? null : rawBal;
      const expiresAt = expFig && typeof expFig.value === "string" ? expFig.value : null;
      const entry = {
        id,
        account,
        kind: pool.kind || "api_credit",
        unit,
        balance,
        expiresAt,
        ageS,
        stale,
        lowerBound,
        paceReason: pool.pace_reason || null,
        status: stale ? "stale" : balance !== null ? "ok" : "unknown",
        reason: stale ? "stale_reading" : lowerBound ? "lower_bound_spend" : (balance === null ? "balance_unmeasured" : null),
      };
      if (id === "gemini:a:api_credit" || id === "gemini:b:api_credit") {
        standalone.push(entry);
      } else if (id !== "openrouter:api_credit" && id !== "deepseek:api_credit") { // not-a-parameter: UI credit table excludes external API-only keys
        const key = poolDisplayLabel(account);
        if (!byAccount.has(key)) byAccount.set(key, []);
        byAccount.get(key).push(entry);
      }
    }
    return {byAccount, standalone};
  }

  function fallbackCreditPoolsFromBudget(budget, now = Date.now()) {
    if (!budget || typeof budget !== "object") return [];
    const out = [];
    const creditPools = budget.credit_pools && typeof budget.credit_pools === "object" ? budget.credit_pools : {};
    for (const [id, row] of Object.entries(creditPools)) {
      if (!row || typeof row !== "object") continue;
      const readAt = accountReportedDate(row.meter_read_at);
      const ageS = readAt ? Math.max(0, (now - readAt.getTime()) / 1000) : null;
      const lowerBound = row.spend_lower_bound === true;
      const bal = !lowerBound && typeof row.balance === "number" && Number.isFinite(row.balance) ? row.balance : null;
      out.push({
        id,
        account: row.account || id,
        unit: row.unit || "USD",
        kind: id.endsWith(":credits") ? "plan_credits" : "api_credit",
        left: {value: bal, source: id.endsWith(":credits") ? "provider" : "estimate", age_s: ageS},
        spent: {value: typeof row.usage_usd === "number" ? row.usage_usd : null, source: "estimate", age_s: ageS},
        expires_at: {value: row.target_at || null, source: "estimate", age_s: ageS},
        spend_lower_bound: lowerBound,
        pace_reason: row.pace_reason || null,
      });
    }
    const gemini = budget.gemini_api_credit && typeof budget.gemini_api_credit === "object" ? budget.gemini_api_credit : {};
    for (const acct of ["a", "b"]) {
      const row = gemini[acct];
      if (!row || typeof row !== "object") continue;
      const readAt = accountReportedDate(row.fetched_at);
      const ageS = typeof row.age_s === "number" && Number.isFinite(row.age_s) ? row.age_s
        : (readAt ? Math.max(0, (now - readAt.getTime()) / 1000) : null);
      let expiresAt = null;
      if (typeof row.valid_until === "string" && /^\d{4}-\d{2}-\d{2}$/.test(row.valid_until)) {
        const dt = new Date(`${row.valid_until}T00:00:00Z`);
        if (!Number.isNaN(dt.getTime())) {
          dt.setUTCDate(dt.getUTCDate() + 1);
          expiresAt = dt.toISOString().replace(".000Z", "Z");
        }
      }
      const valid = !expiresAt || Date.parse(expiresAt) > now;
      const bal = valid && typeof row.estimated_remaining_usd === "number" && Number.isFinite(row.estimated_remaining_usd)
        ? row.estimated_remaining_usd : null;
      out.push({
        id: `gemini:${acct}:api_credit`,
        account: `Google AI plan ${acct}`,
        unit: "USD",
        kind: "api_credit",
        left: {value: bal, source: "estimate", age_s: ageS},
        spent: {value: valid && typeof row.usage_usd === "number" ? row.usage_usd : null, source: "estimate", age_s: ageS},
        expires_at: {value: expiresAt, source: "estimate", age_s: ageS},
      });
    }
    return out;
  }

  function standaloneCreditAccountRow(entry, staleAfterS) {
    const exhausted = !entry.stale && entry.balance === 0;
    const verdict = entry.stale ? "unknown"
      : exhausted ? "used_up"
      : entry.balance === null ? "unknown"
      : entry.paceReason === "credit_expiring_unspent" ? "too_slow"
      : "unknown";
    const verdictDetail = entry.stale ? "reading is stale"
      : exhausted ? "empty now"
      : entry.balance === null ? "not measured"
      : entry.paceReason === "credit_expiring_unspent" ? "expiring unspent"
      : "speed not measured";
    const readingSt = entry.ageS === null ? "missing"
      : entry.stale ? "stale"
      : "fresh";
    return {
      kind: "credit_only",
      pool: entry.id,
      account: entry.account,
      watchOnly: false,
      reading: {status: readingSt, ageS: entry.ageS, boundS: staleAfterS, reason: entry.reason},
      verdict,
      verdictDetail,
      routingHeld: exhausted ? "credits used up" : null,
      planProblem: null,
      fullSpeed: false,
      leftPct: null,
      shouldBeLeftPct: null,
      resetsAt: entry.expiresAt,
      resetPassed: Boolean(entry.expiresAt && accountReportedDate(entry.expiresAt)?.getTime() <= Date.now()),
      runsOutAt: null,
      runsOutBeforeResetS: null,
      projectedExpirePct: null,
      burnPpPerH: null,
      needPpPerH: null,
      inFlight: null,
      fiveHour: null,
      credits: [entry],
      creditSourceMissing: false,
      plan: entry.expiresAt ? {status: "credit_expiry", ends_on: formatAccountShortDate(entry.expiresAt)} : null,
      signIn: {kind: "api_key", state: "ok", servers: []},
    };
  }

  function normalizeResetCredits(rawResetCredits, bankedResets, fresh) {
    if (!fresh) return null;
    if (rawResetCredits && typeof rawResetCredits === "object" && rawResetCredits.status === "ok"
      && typeof rawResetCredits.available_count === "number" && rawResetCredits.available_count > 0) {
      const dates = (Array.isArray(rawResetCredits.expires_at) ? rawResetCredits.expires_at : [])
        .map(v => ({raw: v, dt: accountReportedDate(v)}))
        .filter(x => x.dt)
        .sort((a, b) => a.dt.getTime() - b.dt.getTime());
      return {count: rawResetCredits.available_count, earliestExpiry: dates[0]?.raw || null};
    }
    if (bankedResets && typeof bankedResets === "object" && bankedResets.status === "ok"
      && typeof bankedResets.count === "number" && bankedResets.count > 0) {
      const dates = (Array.isArray(bankedResets.items) ? bankedResets.items : [])
        .map(item => ({raw: item?.expires_on, dt: accountReportedDate(item?.expires_on)}))
        .filter(x => x.dt)
        .sort((a, b) => a.dt.getTime() - b.dt.getTime());
      return {count: bankedResets.count, earliestExpiry: dates[0]?.raw || null};
    }
    return null;
  }

  function signInOnlyAccountRow(account, signIn, boundS) {
    return {
      kind: "sign_in_only",
      pool: "",
      account,
      watchOnly: false,
      reading: {status: "sign_in_only", ageS: null, boundS, reason: "sign_in_only"},
      verdict: "unknown",
      verdictDetail: "not read here",
      routingHeld: null,
      planProblem: null,
      fullSpeed: false,
      leftPct: null,
      shouldBeLeftPct: null,
      resetsAt: null,
      resetPassed: false,
      runsOutAt: null,
      runsOutBeforeResetS: null,
      projectedExpirePct: null,
      burnPpPerH: null,
      needPpPerH: null,
      inFlight: null,
      fiveHour: null,
      credits: [],
      creditSourceMissing: false,
      plan: null,
      signIn,
    };
  }

  function resolveRowLoginKey(account) {
    if (SIGN_IN_ACCOUNTS.has(account)) return SIGN_IN_ACCOUNTS.get(account);
    const label = poolDisplayLabel(account);
    return signInAccount(label);
  }

  function buildSignInServersFromLogins(account, logins) {
    if (!logins) return {kind: "oauth", state: "unavailable", servers: []};
    if (logins.state === "pending") return {kind: "oauth", state: "pending", servers: []};
    const key = resolveRowLoginKey(account);
    const mainRow = (Array.isArray(logins.accounts) ? logins.accounts : []).find(item => item.account === key);
    const others = (Array.isArray(logins.servers) ? logins.servers : []).filter(item => item.account === key);
    if (!mainRow && !others.length) return {kind: "oauth", state: "no_reader", servers: []};
    const servers = [];
    if (mainRow) {
      servers.push({
        server: others.length ? "main" : null,
        loggedIn: mainRow.logged_in,
        expiresAt: mainRow.expires_at || null,
        reasonCode: mainRow.reason_code || null,
      });
    }
    for (const item of others) {
      servers.push({
        server: item.server || "peer",
        loggedIn: item.logged_in,
        expiresAt: item.expires_at || null,
        reasonCode: item.reason_code || null,
      });
    }
    return {kind: "oauth", state: "ok", servers};
  }

  function buildSignInServersFromPace(signIn) {
    if (!signIn || typeof signIn !== "object") return {kind: "oauth", state: "unavailable", servers: []};
    if (signIn.reason === "pending") return {kind: "oauth", state: "pending", servers: []};
    if (signIn.reason === "unavailable" || signIn.reason === "stale_reading") {
      return {kind: "oauth", state: "unavailable", servers: []};
    }
    const peers = (Array.isArray(signIn.servers) ? signIn.servers : []).map(item => ({
      server: item.server || "peer",
      loggedIn: item.logged_in,
      expiresAt: item.expires_at || null,
      reasonCode: item.reason_code || item.reason || null,
    }));
    if (signIn.reason === "no_sign_in_reader") {
      return peers.length
        ? {kind: "oauth", state: "ok", servers: peers}
        : {kind: "oauth", state: "no_reader", servers: []};
    }
    const syntheticReasons = new Set(["signed_out", "sign_in_expired", "sign_in_expiring_soon"]);
    const main = {
      server: peers.length ? "main" : null,
      loggedIn: signIn.logged_in,
      expiresAt: signIn.expires_at || null,
      reasonCode: signIn.status === "signed_in" || syntheticReasons.has(signIn.reason) ? null : (signIn.reason || null),
    };
    return {kind: "oauth", state: "ok", servers: [main, ...peers]};
  }

  function signInSeverity(signIn, now = Date.now()) {
    if (!signIn || signIn.kind === "api_key" || signIn.state !== "ok") return 0;
    let worst = 0;
    for (const s of signIn.servers || []) {
      const exp = accountReportedDate(s.expiresAt);
      if (s.loggedIn === false || (exp && exp.getTime() <= now)) return 3;
      if (s.loggedIn !== true) worst = Math.max(worst, 2);
      else if (exp && (exp.getTime() - now) < 3 * 86400000) worst = Math.max(worst, 2);
      else if (exp && (exp.getTime() - now) < 7 * 86400000) worst = Math.max(worst, 1);
    }
    return worst;
  }

  function deriveCentralVerdict(rawVerdict, rawStatus, exhausted, readingFresh, rawPaceReason = null) {
    if (!readingFresh) return "unknown";
    if (rawVerdict && accountVerdictMeta(rawVerdict)) return rawVerdict;
    if (exhausted || rawPaceReason === "weekly_used_up" || rawPaceReason === "ran_out_before_reset") return "used_up";
    if (rawStatus === "runs_dry" || rawStatus === "runs_out" || rawPaceReason === "runs_out_before_reset") return "too_fast";
    if (rawStatus === "leaves_unused" || rawStatus === "red" || rawStatus === "amber") return "too_slow";
    if (rawStatus === "on_pace" || rawStatus === "green" || rawPaceReason === "on_pace" || rawPaceReason === "lasts_to_reset") return "ok";
    return "unknown";
  }

  function planProblemFromPool(pool) {
    if (!pool || typeof pool !== "object") return null;
    if (pool.target_reason === "plan_stale") {
      const planReset = accountReportedDate(pool.plan_window_resets_at) ? pool.plan_window_resets_at : "an unreadable window";
      const meterReset = accountReportedDate(pool.weekly_resets_at) ? pool.weekly_resets_at : "not reported";
      return `plan is for the week that resets ${planReset}, but this week resets ${meterReset}`;
    }
    return Object.hasOwn(PLAN_PROBLEMS, pool.plan_problem || "") ? PLAN_PROBLEMS[pool.plan_problem] : null;
  }

  function buildVerdictDetail(row, now = Date.now()) {
    if (row.kind === "credit_only" || row.kind === "sign_in_only") return row.verdictDetail || "";
    if (row.reading.status === "stale") return "reading is stale";
    if (row.reading.status === "missing") return accountPlainReason(row.reading.reason) || "no reading yet";
    if (row.verdict === "used_up") {
      const waitTxt = row.resetsAt ? formatAccountDuration((accountReportedDate(row.resetsAt)?.getTime() - now) / 1000) : "";
      return waitTxt ? `empty now · ${waitTxt} to reset` : "empty now";
    }
    if (row.verdict === "too_fast") {
      const runDt = accountReportedDate(row.runsOutAt);
      if (runDt && runDt.getTime() <= now) return "projected empty; awaiting reading";
      if (typeof row.runsOutBeforeResetS === "number" && Number.isFinite(row.runsOutBeforeResetS) && row.runsOutBeforeResetS > 0) {
        return `empty ${formatAccountDuration(row.runsOutBeforeResetS)} too early`;
      }
      return row.forecast || "empty too early";
    }
    if (row.verdict === "too_slow") {
      const pctVal = typeof row.projectedExpirePct === "number" && Number.isFinite(row.projectedExpirePct)
        ? Math.round(row.projectedExpirePct) : null;
      if (pctVal !== null && pctVal > 0) return `${pctVal}% lost at reset`;
      return row.forecast || "left over at reset";
    }
    if (row.verdict === "ok") {
      return row.fullSpeed ? "fine · full speed" : "fine";
    }
    return accountPlainReason(row.unknownReason) || "cannot be judged";
  }

  function accountRowSortKey(row, now = Date.now()) {
    const fresh = row.reading.status === "fresh";
    const fhBlocked = fresh && row.fiveHour?.status === "ok"
      && validPct(row.fiveHour.usedPct) && row.fiveHour.usedPct >= 99 && !row.fiveHour.resetPassed
      && (!accountReportedDate(row.fiveHour.resetsAt) || accountReportedDate(row.fiveHour.resetsAt).getTime() > now);
    const signInSev = row.watchOnly ? 0 : signInSeverity(row.signIn, now);
    const creditZero = (row.credits || []).some(c => !c.stale && c.balance === 0);
    let tier;
    let sub = 0;
    if (row.verdict === "used_up") { tier = 0; sub = 0; }
    else if (signInSev >= 3) { tier = 0; sub = 1; }
    else if (fhBlocked) { tier = 0; sub = 2; }
    else if (creditZero) { tier = 0; sub = 3; }
    else if (row.verdict === "too_fast") { tier = 1; sub = -(row.runsOutBeforeResetS || 0); }
    else if (row.verdict === "too_slow") { tier = 2; sub = -(row.projectedExpirePct || 0); }
    else if (!fresh || row.verdict === "unknown") { tier = 3; sub = row.kind === "credit_only" ? 2 : (row.reading.status === "stale" ? 0 : 1); }
    else { tier = 4; sub = row.kind === "credit_only" ? 1 : 0; }
    const resetMs = accountReportedDate(row.resetsAt)?.getTime() ?? Number.POSITIVE_INFINITY;
    return [tier, sub, resetMs, poolDisplayLabel(row.account) || ""];
  }

  function compareAccountRows(a, b, now = Date.now()) {
    const ka = accountRowSortKey(a, now);
    const kb = accountRowSortKey(b, now);
    for (let i = 0; i < 3; i += 1) {
      if (ka[i] !== kb[i]) return ka[i] < kb[i] ? -1 : 1;
    }
    return String(ka[3]).localeCompare(String(kb[3]));
  }

  function accountRowsFromBriefPace(section, reading = null, now = Date.now(), elapsedS = 0) {
    const boundS = typeof section?.bound_s === "number" && Number.isFinite(section.bound_s) && section.bound_s > 0
      ? section.bound_s : ACCOUNT_DEFAULT_BOUND_S;
    const sectionStale = section?.state === "stale"
      || (typeof section?.age_s === "number" && Number.isFinite(section.age_s) && (section.age_s + (elapsedS || 0)) > boundS);
    const hasCreditPools = Array.isArray(section?.credit_pools);
    const creditIndex = normalizeCreditEntries(section?.credit_pools, boundS, now, elapsedS);
    const accounts = Array.isArray(section?.accounts) ? section.accounts : [];
    const rows = [];
    for (const acct of accounts) {
      if (!acct || typeof acct !== "object") continue;
      const baseAge = typeof acct?.reading?.age_s === "number" && Number.isFinite(acct.reading.age_s)
        ? acct.reading.age_s + Math.max(0, elapsedS || 0) : null;
      const rawStatus = acct?.reading?.status;
      const rowStale = sectionStale || rawStatus === "stale" || (baseAge !== null && baseAge > boundS);
      const readingStatus = rowStale ? "stale"
        : (rawStatus === "fresh" && baseAge !== null) ? "fresh"
        : !acct?.reading?.read_at ? "missing" : "unknown";
      const fresh = readingStatus === "fresh";
      const label = poolDisplayLabel(acct.account || acct.pool || "Unknown");
      const usedPct = fresh && validPct(acct.used_pct) ? acct.used_pct : null;
      const leftPct = usedPct !== null ? Math.max(0, Math.min(100, 100 - usedPct)) : null;
      const targetUsed = fresh && validPct(acct.target_used_pct) ? acct.target_used_pct : null;
      const shouldBeLeftPct = targetUsed !== null ? Math.max(0, Math.min(100, 100 - targetUsed)) : null;
      const verdict = deriveCentralVerdict(acct.verdict, acct.status, acct.exhausted === true, fresh);
      const burnPpPerH = fresh && typeof acct.burn_pp_per_h === "number" && Number.isFinite(acct.burn_pp_per_h)
        ? acct.burn_pp_per_h : null;
      const rawNeed = typeof acct.required_burn_pp_per_h === "number" && Number.isFinite(acct.required_burn_pp_per_h)
        ? acct.required_burn_pp_per_h : acct.affordable_pp_per_h;
      const needPpPerH = fresh && typeof rawNeed === "number" && Number.isFinite(rawNeed) ? rawNeed : null;
      const fh = acct.five_hour && typeof acct.five_hour === "object" ? acct.five_hour : null;
      const fiveHour = !fresh
        ? {status: readingStatus, usedPct: null, leftPct: null, resetsAt: null, resetPassed: false, reason: rowStale ? "stale_reading" : acct?.reading?.reason}
        : fh
        ? {
            status: fh.status,
            usedPct: validPct(fh.used_pct) ? fh.used_pct : null,
            leftPct: validPct(fh.used_pct) ? Math.max(0, Math.min(100, 100 - fh.used_pct)) : null,
            resetsAt: fh.resets_at || null,
            resetPassed: fh.reset_passed === true,
            reason: fh.reason || null,
          }
        : null;
      let credits = creditIndex.byAccount.get(label) ? [...creditIndex.byAccount.get(label)] : [];
      if (!credits.length && acct.credits_left && acct.credits_left.status !== "none") {
        const cl = acct.credits_left;
        credits = [{
          id: `${acct.pool}:credits`,
          account: label,
          kind: "plan_credits",
          unit: cl.unit || "credits",
          balance: fresh && cl.status === "ok" && typeof cl.balance === "number" && Number.isFinite(cl.balance) ? cl.balance : null,
          expiresAt: cl.expires_at || null,
          ageS: baseAge,
          stale: rowStale,
          lowerBound: false,
          paceReason: null,
          status: rowStale ? "stale" : (fresh && cl.status === "ok" ? "ok" : "unknown"),
          reason: rowStale ? "stale_reading" : (cl.reason || null),
        }];
      }
      const planProblem = Object.hasOwn(PLAN_PROBLEMS, acct.plan_problem || "") ? PLAN_PROBLEMS[acct.plan_problem] : null;
      rows.push({
        kind: "subscription",
        pool: acct.pool || "",
        account: acct.account || acct.pool || "Unknown",
        watchOnly: acct.watch_only === true || acct.pool === "grok", // not-a-parameter: UI watch-only display flag
        reading: {
          status: readingStatus,
          ageS: baseAge,
          boundS,
          reason: rowStale ? "stale_reading" : (acct?.reading?.reason || null),
        },
        verdict,
        unknownReason: rowStale ? "stale_reading" : (acct.status_reason || acct?.reading?.reason || null),
        forecast: fresh ? (acct.forecast || null) : null,
        routingHeld: fresh && acct.routing_held_reason ? (accountPlainReason(acct.routing_held_reason) || "held") : null,
        planProblem,
        fullSpeed: fresh && acct.full_speed === true,
        leftPct,
        shouldBeLeftPct,
        resetsAt: fresh ? (acct.resets_at || null) : null,
        resetPassed: Boolean(fresh && acct.resets_at && accountReportedDate(acct.resets_at)?.getTime() <= now),
        resetCredits: normalizeResetCredits(acct.reset_credits, null, fresh),
        runsOutAt: fresh ? (acct.runs_out_at || null) : null,
        runsOutBeforeResetS: fresh && typeof acct.runs_out_before_reset_s === "number" ? acct.runs_out_before_reset_s : null,
        projectedExpirePct: fresh
          ? (typeof acct.projected_expire_pct === "number" ? acct.projected_expire_pct : acct.projected_unused_pct)
          : null,
        burnPpPerH,
        needPpPerH,
        inFlight: fresh && typeof acct.in_flight === "number" && Number.isFinite(acct.in_flight) ? acct.in_flight : null,
        fiveHour,
        credits,
        creditSourceMissing: !hasCreditPools && !credits.length,
        plan: acct.plan || null,
        signIn: buildSignInServersFromPace(acct.sign_in),
      });
    }
    for (const entry of creditIndex.standalone) {
      rows.push(standaloneCreditAccountRow(entry, boundS));
    }
    for (const item of Array.isArray(section?.other_server_sign_ins) ? section.other_server_sign_ins : []) {
      if (!item || typeof item !== "object" || typeof item.account !== "string" || !item.account) continue;
      const si = sectionStale
        ? {kind: "oauth", state: "unavailable", servers: []}
        : buildSignInServersFromPace(item.sign_in);
      rows.push(signInOnlyAccountRow(item.account, si, boundS));
    }
    rows.sort((a, b) => compareAccountRows(a, b, now));
    // ageS already includes elapsedS up to now, so the one-second tick anchors at now (not reading.receivedAt).
    return {rows, hidden: [], boundS, snapshotStale: sectionStale, receivedAt: now};
  }

  function accountRowsFromSubscriptions(subs, budget, logins, aiAccounts = null, now = Date.now(), receivedAt = now) {
    const staleAfter = typeof subs?.stale_after_s === "number" && subs.stale_after_s > 0 ? subs.stale_after_s : ACCOUNT_DEFAULT_BOUND_S;
    const snapshotStale = budget?.diagnostics?.stale === true;
    const pools = budget?.pools && typeof budget.pools === "object" ? budget.pools : null;
    const rawCreditPools = Array.isArray(aiAccounts?.credit_pools)
      ? aiAccounts.credit_pools
      : fallbackCreditPoolsFromBudget(budget, now);
    const hasCreditSource = Array.isArray(aiAccounts?.credit_pools)
      || Boolean(budget?.credit_pools || budget?.gemini_api_credit);
    const creditIndex = normalizeCreditEntries(rawCreditPools, staleAfter, now, 0);
    const rows = [];
    const hidden = [];
    const seenPools = new Set();
    const endedPools = new Set();
    const seenLogins = new Set();

    const makeSubRow = (row, poolId, pool) => {
      const rdState = readingState(row.reading?.status, row.reading?.age_s, staleAfter);
      const subFresh = rdState === "fresh";
      const poolStale = snapshotStale || pool?.stale === true;
      const fresh = subFresh && !poolStale;
      const readingStatus = rdState === "stale" ? "stale"
        : rdState === "missing" || (rdState === "unknown" && !row.reading?.read_at) ? "missing"
        : rdState === "fresh" ? (poolStale ? "stale" : "fresh")
        : "unknown";
      const weekly = subFresh ? (row.weekly || {}) : {};
      const leftPct = subFresh && weekly.status === "ok" && validPct(weekly.left_pct)
        ? weekly.left_pct
        : (subFresh && weekly.status === "ok" && validPct(weekly.used_pct) ? 100 - weekly.used_pct : null);
      const targetUsed = fresh && validPct(pool?.weekly_expected_used_pct)
        ? pool.weekly_expected_used_pct
        : (fresh && validPct(pool?.target_used_pct) ? pool.target_used_pct : null);
      const shouldBeLeftPct = targetUsed !== null ? Math.max(0, Math.min(100, 100 - targetUsed)) : null;
      const uh = fresh ? (pool?.unspent_headroom || row.unspent_headroom || {}) : {};
      const exhausted = fresh && (pool?.verdict === "used_up" || uh.reason === "weekly_used_up" || pool?.pace_reason === "weekly_used_up");
      const verdict = deriveCentralVerdict(pool?.verdict, uh.status, exhausted, fresh, pool?.pace_reason);
      const rawBurn = pool?.burn_3h_pct_per_hour ?? uh.burn_pct_per_hour ?? pool?.burn_pct_per_hour;
      const burnPpPerH = fresh && typeof rawBurn === "number" && Number.isFinite(rawBurn) ? rawBurn : null;
      const rawNeed = pool?.required_burn_weekly_pct_per_hour ?? pool?.required_burn_pct_per_hour;
      const needPpPerH = fresh && typeof rawNeed === "number" && Number.isFinite(rawNeed) ? rawNeed : null;
      const sess = subFresh ? row.session : null;
      const fiveHour = !subFresh
        ? {status: readingStatus, usedPct: null, leftPct: null, resetsAt: null, resetPassed: false, reason: readingStatus === "stale" ? "stale_reading" : row.reading?.reason_code}
        : sess
        ? {
            status: sess.status,
            usedPct: validPct(sess.used_pct) ? sess.used_pct : (validPct(sess.left_pct) ? 100 - sess.left_pct : null),
            leftPct: validPct(sess.left_pct) ? sess.left_pct : (validPct(sess.used_pct) ? 100 - sess.used_pct : null),
            resetsAt: sess.resets_at || null,
            resetPassed: sess.reset_passed === true,
            reason: sess.reason || sess.reason_code || null,
          }
        : null;
      const label = poolDisplayLabel(row.account);
      let credits = creditIndex.byAccount.get(label) ? [...creditIndex.byAccount.get(label)] : [];
      if (!credits.length && row.credits && row.credits.status !== "none") {
        credits = [{
          id: `${poolId || row.account}:credits`,
          account: label,
          kind: "plan_credits",
          unit: row.credits.unit || "credits",
          balance: subFresh && row.credits.status === "ok" && typeof row.credits.balance === "number" && Number.isFinite(row.credits.balance)
            ? row.credits.balance : null,
          expiresAt: row.credits.renews_on || null,
          ageS: typeof row.reading?.age_s === "number" ? row.reading.age_s : null,
          stale: rdState === "stale",
          lowerBound: false,
          paceReason: null,
          status: rdState === "stale" ? "stale" : (subFresh && row.credits.status === "ok" ? "ok" : "unknown"),
          reason: rdState === "stale" ? "stale_reading" : null,
        }];
      }
      const planProblem = planProblemFromPool(pool);
      const routingHeld = fresh && pool?.status === "near_cap" && verdict !== "used_up"
        ? (accountPlainReason(pool.pace_reason) || "held") : null;
      const resetsAt = subFresh && weekly.status === "ok" ? (weekly.resets_at || null) : null;
      return {
        kind: "subscription",
        pool: poolId || "",
        account: row.account,
        watchOnly: row.watch_only === true || poolId === "grok", // not-a-parameter: UI watch-only display flag
        reading: {
          status: readingStatus,
          ageS: typeof row.reading?.age_s === "number" && Number.isFinite(row.reading.age_s) ? row.reading.age_s : null,
          boundS: staleAfter,
          reason: row.reading?.reason_code || row.reading?.reason || (readingStatus === "stale" ? "stale_reading" : null),
        },
        verdict,
        unknownReason: readingStatus === "stale" ? "stale_reading" : (uh.reason || pool?.pace_reason || row.reading?.reason_code || null),
        forecast: fresh ? (uh.text || null) : null,
        routingHeld,
        planProblem,
        fullSpeed: fresh && pool?.full_speed === true,
        leftPct,
        shouldBeLeftPct,
        resetsAt,
        resetPassed: Boolean(subFresh && (weekly.reset_passed === true || (resetsAt && accountReportedDate(resetsAt)?.getTime() <= now))),
        resetCredits: normalizeResetCredits(pool?.reset_credits, row.banked_resets, fresh),
        runsOutAt: fresh ? (uh.runs_out_at || pool?.runs_out_at || null) : null,
        runsOutBeforeResetS: fresh && typeof uh.short_s === "number" ? uh.short_s : null,
        projectedExpirePct: fresh
          ? (typeof pool?.projected_expire_pct === "number" ? pool.projected_expire_pct : uh.projected_left_pct)
          : null,
        burnPpPerH,
        needPpPerH,
        inFlight: !poolStale && typeof pool?.in_flight === "number" && Number.isFinite(pool.in_flight) ? pool.in_flight : null,
        fiveHour,
        credits,
        creditSourceMissing: !hasCreditSource && !credits.length,
        plan: row.plan || null,
        signIn: buildSignInServersFromLogins(row.account, logins),
      };
    };

    for (const provider of Array.isArray(subs?.providers) ? subs.providers : []) {
      for (const row of Array.isArray(provider.accounts) ? provider.accounts : []) {
        const poolId = ACCOUNT_POOL_IDS_BY_NAME[row.account] || null;
        seenLogins.add(resolveRowLoginKey(row.account));
        if (row.plan?.ended) {
          if (poolId) endedPools.add(poolId);
          hidden.push(`${poolDisplayLabel(row.account)} (ended ${row.plan.ends_on})`);
          continue;
        }
        if (poolId) seenPools.add(poolId);
        const pool = poolId && pools ? pools[poolId] : null;
        rows.push(makeSubRow(row, poolId, pool));
      }
    }

    if (pools) {
      for (const [id, label] of Object.entries(ACCOUNT_POOL_LABELS)) {
        if (!Object.hasOwn(pools, id) || seenPools.has(id) || endedPools.has(id)) continue;
        seenLogins.add(resolveRowLoginKey(label));
        const pool = pools[id];
        const stale = snapshotStale || pool?.stale === true;
        const fresh = !stale && pool?.status !== "unknown";
        const uh = fresh ? (pool.unspent_headroom || {}) : {};
        const verdict = deriveCentralVerdict(pool?.verdict, uh.status, pool?.verdict === "used_up", fresh, pool?.pace_reason);
        const rawBurn = pool?.burn_3h_pct_per_hour ?? uh.burn_pct_per_hour ?? pool?.burn_pct_per_hour;
        const rawNeed = pool?.required_burn_weekly_pct_per_hour ?? pool?.required_burn_pct_per_hour;
        const credits = creditIndex.byAccount.get(label) ? [...creditIndex.byAccount.get(label)] : [];
        rows.push({
          kind: "subscription",
          pool: id,
          account: label,
          watchOnly: id === "grok", // not-a-parameter: UI watch-only display flag
          reading: {status: stale ? "stale" : "fresh", ageS: null, boundS: staleAfter, reason: stale ? "stale_reading" : "routing_budget_only"},
          verdict,
          unknownReason: stale ? "stale_reading" : (uh.reason || pool?.pace_reason || null),
          forecast: fresh ? (uh.text || null) : null,
          routingHeld: fresh && pool?.status === "near_cap" && verdict !== "used_up" ? (accountPlainReason(pool.pace_reason) || "held") : null,
          planProblem: planProblemFromPool(pool),
          fullSpeed: fresh && pool?.full_speed === true,
          leftPct: !stale && validPct(pool?.used_pct) ? Math.max(0, Math.min(100, 100 - pool.used_pct)) : null,
          shouldBeLeftPct: !stale && validPct(pool?.weekly_expected_used_pct)
            ? Math.max(0, Math.min(100, 100 - pool.weekly_expected_used_pct))
            : (!stale && validPct(pool?.target_used_pct) ? Math.max(0, Math.min(100, 100 - pool.target_used_pct)) : null),
          resetsAt: !stale ? (pool?.weekly_resets_at || pool?.resets_at || null) : null,
          resetPassed: Boolean(!stale && (pool?.weekly_resets_at || pool?.resets_at) && accountReportedDate(pool.weekly_resets_at || pool.resets_at)?.getTime() <= now),
          resetCredits: normalizeResetCredits(pool?.reset_credits, null, !stale),
          runsOutAt: fresh ? (uh.runs_out_at || pool?.runs_out_at || null) : null,
          runsOutBeforeResetS: fresh && typeof uh.short_s === "number" ? uh.short_s : null,
          projectedExpirePct: fresh ? (typeof pool?.projected_expire_pct === "number" ? pool.projected_expire_pct : uh.projected_left_pct) : null,
          burnPpPerH: fresh && typeof rawBurn === "number" && Number.isFinite(rawBurn) ? rawBurn : null,
          needPpPerH: fresh && typeof rawNeed === "number" && Number.isFinite(rawNeed) ? rawNeed : null,
          inFlight: !stale && typeof pool?.in_flight === "number" && Number.isFinite(pool.in_flight) ? pool.in_flight : null,
          fiveHour: !stale && pool?.session && validPct(pool.session.used_pct)
            ? {status: "ok", usedPct: pool.session.used_pct, leftPct: Math.max(0, Math.min(100, 100 - pool.session.used_pct)), resetsAt: pool.session.resets_at || null, resetPassed: false, reason: null}
            : null,
          credits,
          creditSourceMissing: !hasCreditSource && !credits.length,
          plan: null,
          signIn: buildSignInServersFromLogins(label, logins),
        });
      }
    }

    for (const entry of creditIndex.standalone) {
      rows.push(standaloneCreditAccountRow(entry, staleAfter));
    }
    const peerAccounts = [...new Set(
      (Array.isArray(logins?.servers) ? logins.servers : [])
        .map(item => item?.account)
        .filter(acct => typeof acct === "string" && acct),
    )].filter(acct => !seenLogins.has(acct));
    for (const account of peerAccounts) {
      rows.push(signInOnlyAccountRow(account, buildSignInServersFromLogins(account, logins), staleAfter));
    }
    rows.sort((a, b) => compareAccountRows(a, b, now));
    return {rows, hidden, boundS: staleAfter, snapshotStale, receivedAt};
  }

  function renderAccountVerdictCell(row, now) {
    const meta = accountVerdictMeta(row.verdict) || accountVerdictMeta("unknown");
    const detail = buildVerdictDetail(row, now);
    const parts = [
      `<span class="acct-verdict ${meta.cls}"><span aria-hidden="true">${meta.symbol}</span> ${escapeHtml(meta.label)}</span>`,
    ];
    if (detail) parts.push(`<div class="acct-sub ${row.verdict === "ok" ? "ok" : row.verdict === "unknown" ? "muted" : meta.textCls}">${escapeHtml(detail)}</div>`);
    if (row.routingHeld) parts.push(`<div class="acct-sub bad">⚠ held: ${escapeHtml(row.routingHeld)}</div>`);
    if (row.planProblem) parts.push(`<div class="acct-sub warn">plan not used: ${escapeHtml(row.planProblem)}</div>`);
    return td(parts.join(""));
  }

  function renderAccountWeeklyCell(row) {
    if (row.kind === "sign_in_only") return text("not read here", "muted");
    if (row.kind === "credit_only") return text("credit only", "muted");
    if (row.reading.status === "stale") return text("stale", "warn");
    if (row.reading.status === "missing") return text("no reading", "bad");
    if (!validPct(row.leftPct)) return text("unknown", "warn");
    const leftText = `${Math.round(row.leftPct)}% left`;
    const shouldText = validPct(row.shouldBeLeftPct) ? `should be ${Math.round(row.shouldBeLeftPct)}%` : "target unknown";
    const behind = validPct(row.shouldBeLeftPct) && row.leftPct < row.shouldBeLeftPct - 1;
    return td(`<div class="acct-main${behind ? " warn" : ""}">${bar(row.leftPct)}${escapeHtml(leftText)}</div>`
      + `<div class="acct-sub muted">${escapeHtml(shouldText)}</div>`, "num");
  }

  function renderAccountResetCell(row, now) {
    if (row.kind === "sign_in_only") return text("not read here", "muted");
    if (row.kind === "credit_only") {
      if (!row.resetsAt) return text("no end date", "muted");
      const dt = accountReportedDate(row.resetsAt);
      if (!dt) return text("unknown", "muted");
      const left = formatAccountTimeLeft((dt.getTime() - now) / 1000);
      return td(`<div class="acct-main reset-date">${escapeHtml(formatAccountShortDate(row.resetsAt))}</div>`
        + (left ? `<div class="acct-sub muted reset-in">${escapeHtml(left)}</div>` : ""));
    }
    if (row.reading.status === "stale") return text("stale", "warn");
    if (row.reading.status === "missing") return text("no reading", "bad");
    const dt = accountReportedDate(row.resetsAt);
    if (!dt) return text("not reported", "muted");
    const rc = row.resetCredits;
    const rcHtml = rc && rc.count > 0
      ? `<div class="acct-sub ok">+${rc.count} free reset${rc.count === 1 ? "" : "s"}${rc.earliestExpiry ? ` (ends ${escapeHtml(formatAccountShortDate(rc.earliestExpiry))})` : ""}</div>`
      : "";
    if (row.resetPassed || dt.getTime() <= now) {
      return td(`<div class="acct-main warn">passed · awaiting reading</div><div class="acct-sub muted">${escapeHtml(utc(row.resetsAt))}</div>${rcHtml}`);
    }
    const left = formatAccountTimeLeft((dt.getTime() - now) / 1000);
    return td(`<div class="acct-main reset-date">${escapeHtml(formatAccountResetDate(row.resetsAt))}</div>`
      + (left ? `<div class="acct-sub muted reset-in">${escapeHtml(left)}</div>` : "")
      + rcHtml);
  }

  function renderAccountSpeedCell(row) {
    if (row.kind === "sign_in_only") return text("not read here", "muted");
    if (row.kind === "credit_only") return text("not measured", "muted");
    if (row.reading.status === "stale") return text("stale", "warn");
    if (row.reading.status === "missing") return text("no reading", "bad");
    const hasBurn = typeof row.burnPpPerH === "number" && Number.isFinite(row.burnPpPerH);
    const hasNeed = typeof row.needPpPerH === "number" && Number.isFinite(row.needPpPerH);
    if (!hasBurn && !hasNeed) return text("unknown", "muted");
    const nowText = hasBurn ? `${row.burnPpPerH.toFixed(2)} pp/h` : "now unknown";
    const needText = hasNeed ? `need ${row.needPpPerH.toFixed(2)} pp/h` : "need unknown";
    return td(`<div class="acct-main${hasBurn ? "" : " muted"}">${escapeHtml(nowText)}</div>`
      + `<div class="acct-sub muted">${escapeHtml(needText)}</div>`, "num");
  }

  function renderAccountAgentsCell(row) {
    if (row.kind === "sign_in_only") return text("not read here", "muted");
    if (row.watchOnly) return text("watch only", "muted");
    if (row.kind === "credit_only") return text("—", "muted");
    if (row.reading.status === "stale") return text("stale", "warn");
    if (typeof row.inFlight === "number" && Number.isFinite(row.inFlight)) return text(String(row.inFlight), "num");
    return text("unknown", "warn");
  }

  function renderAccountFiveHourCell(row, now) {
    if (row.kind === "sign_in_only") return text("not read here", "muted");
    if (row.kind === "credit_only") return text("—", "muted");
    if (row.reading.status === "stale") return text("stale", "warn");
    if (row.reading.status === "missing") return text("no reading", "bad");
    const fh = row.fiveHour;
    if (!fh) return text("unknown", "muted");
    if (fh.status === "none") return text("none", "muted");
    if (fh.status !== "ok" && fh.reason === "not_reported") return text("not reported", "muted");
    if (fh.status !== "ok" || !validPct(fh.leftPct)) return text("unknown", "warn");
    const resetDt = accountReportedDate(fh.resetsAt);
    const passed = fh.resetPassed || (resetDt && resetDt.getTime() <= now);
    const blocked = validPct(fh.usedPct) && fh.usedPct >= 99 && !passed;
    const leftText = `${Math.round(fh.leftPct)}% left`;
    let subText = "";
    if (passed) subText = "reset passed";
    else if (resetDt) subText = `${blocked ? "free " : "resets "}${formatAccountTimeLeft((resetDt.getTime() - now) / 1000)}`;
    else subText = "reset unknown";
    return td(`<div class="acct-main${blocked ? " bad" : ""}">${blocked ? "⚠ " : ""}${escapeHtml(leftText)}</div>`
      + `<div class="acct-sub ${blocked ? "bad" : "muted"}">${escapeHtml(subText)}</div>`);
  }

  function renderAccountCreditCell(row, now) {
    if (row.kind === "sign_in_only") return text("not read here", "muted");
    const items = Array.isArray(row.credits) ? row.credits : [];
    if (!items.length) {
      return row.creditSourceMissing ? text("not measured", "warn") : text("none", "muted");
    }
    const html = items.map(c => {
      if (c.stale) return '<div class="acct-credit-item warn">⚠ stale</div>';
      const endDate = formatAccountShortDate(c.expiresAt);
      const endVerb = c.kind === "plan_credits" ? "renews" : "ends";
      const days = endDate ? accountDaysUntil(c.expiresAt, now) : null;
      const endNote = endDate
        ? `${endVerb} ${endDate}${days !== null && days >= 0 && days <= 14 ? ` (${days} d)` : ""}`
        : "no end date";
      if (c.balance === null || c.status !== "ok") {
        return `<div class="acct-credit-item"><span class="warn">not measured</span>`
          + (endDate ? `<div class="acct-sub muted">${escapeHtml(endNote)}</div>` : "")
          + "</div>";
      }
      const amt = formatCreditBalance(c.balance, c.unit);
      const cls = c.balance === 0 ? "bad" : "ok";
      return `<div class="acct-credit-item"><span class="acct-main ${cls}">${c.balance === 0 ? "⚠ " : ""}${escapeHtml(amt)}</span>`
        + `<div class="acct-sub muted">${escapeHtml(endNote)}</div></div>`;
    }).join("");
    return td(html);
  }

  function renderAccountPlanCell(row) {
    if (row.kind === "sign_in_only") return text("not read here", "muted");
    const plan = row.plan;
    if (!plan || typeof plan !== "object") return text("unknown", "muted");
    if (plan.status === "credit_expiry") {
      return plan.ends_on ? text(`ends ${plan.ends_on}`, "muted") : text("not configured", "muted");
    }
    if (plan.status !== "ok") return text("unknown", "muted");
    if (plan.cancelled) {
      if (plan.ends_on) {
        const head = plan.ended ? `ENDED ${plan.ends_on}` : `ends ${plan.ends_on}`;
        const sub = typeof plan.days_to_end === "number" ? `cancelled (${plan.days_to_end} d)` : "cancelled";
        return td(`<div class="acct-main warn">⚠ ${escapeHtml(head)}</div><div class="acct-sub warn">${escapeHtml(sub)}</div>`);
      }
      return text("cancelled, end unknown", "warn");
    }
    if (!plan.next_renewal_on) return text("not configured", "muted");
    const cls = typeof plan.days_to_renewal === "number" && plan.days_to_renewal <= 3 ? "warn" : "muted";
    const sub = typeof plan.days_to_renewal === "number" ? `in ${plan.days_to_renewal} d` : "";
    return td(`<div class="acct-main ${cls}">renews ${escapeHtml(plan.next_renewal_on)}</div>`
      + (sub ? `<div class="acct-sub ${cls}">${escapeHtml(sub)}</div>` : ""));
  }

  function renderAccountSignInCell(row, now) {
    const si = row.signIn;
    if (!si || si.state === "unavailable") return text("unknown", "warn");
    if (si.kind === "api_key") return text("API key", "muted");
    if (si.state === "pending") return text("checking…", "muted");
    if (si.state === "no_reader") return text("no reader", "muted");
    const servers = Array.isArray(si.servers) ? si.servers : [];
    if (!servers.length) return text("no reader", "muted");
    const lines = servers.map(s => {
      const prefix = s.server ? `${s.server} · ` : "";
      const exp = accountReportedDate(s.expiresAt);
      const ended = Boolean(exp && exp.getTime() <= now);
      const why = s.reasonCode ? ` (${String(s.reasonCode).replaceAll("_", " ")})` : "";
      if (ended) return [`⚠ ${prefix}SIGNED OUT · ended ${relative(s.expiresAt)}`, "bad"];
      if (s.loggedIn === false) return [`⚠ ${prefix}SIGNED OUT`, "bad"];
      const ends = exp ? ` · ${formatAccountTimeLeft((exp.getTime() - now) / 1000)}` : "";
      if (s.loggedIn !== true) return [`⚠ ${prefix}unknown${why}${ends}`, "bad"];
      const daysLeft = exp ? (exp.getTime() - now) / 86400000 : Infinity;
      const cls = daysLeft < 3 ? "bad" : daysLeft < 7 ? "warn" : "ok";
      const mark = daysLeft < 7 ? "⚠ " : "";
      return [`${mark}${prefix}signed in${why}${ends}`, cls];
    });
    return td(lines.map(([val, cls]) => `<div class="acct-signin-line ${cls}">${escapeHtml(val)}</div>`).join(""));
  }

  function renderAccountReadingCell(row, receivedAt) {
    const rd = row.reading || {};
    const ageS = typeof rd.ageS === "number" && Number.isFinite(rd.ageS) ? rd.ageS : null;
    const boundS = typeof rd.boundS === "number" && Number.isFinite(rd.boundS) ? rd.boundS : ACCOUNT_DEFAULT_BOUND_S;
    const ageText = ageS !== null ? (ageS < 60 ? `${Math.floor(ageS)} s old` : plainAge(ageS)) : "age unknown";
    const attrs = ageS !== null ? ` data-acct-age="${ageS}" data-acct-received="${receivedAt}" data-acct-bound="${boundS}"` : "";
    if (rd.reason === "sign_in_only") {
      return td('<div class="acct-main muted">sign-in only</div>');
    }
    if (rd.reason === "routing_budget_only") {
      return td('<div class="acct-main muted">routing budget only</div>');
    }
    if (rd.status === "missing") {
      const why = rd.reason ? accountPlainReason(rd.reason) : "";
      return td(`<div class="acct-main bad">⚠ NO READING</div>${why ? `<div class="acct-sub muted">${escapeHtml(why)}</div>` : ""}`);
    }
    if (rd.status === "stale") {
      return td(`<div class="acct-main bad">⚠ STALE</div><div class="acct-sub warn"><span${attrs}>${escapeHtml(ageText)}</span></div>`);
    }
    if (rd.status === "unknown") {
      return td(`<div class="acct-main warn">⚠ unknown</div><div class="acct-sub muted"><span${attrs}>${escapeHtml(ageText)}</span></div>`);
    }
    return td(`<div class="acct-main ok">fresh</div><div class="acct-sub muted"><span${attrs}>${escapeHtml(ageText)}</span></div>`);
  }

  function renderAccountTable(model, now = Date.now()) {
    const rows = Array.isArray(model?.rows) ? model.rows : [];
    if (!rows.length) return '<p class="muted">No active accounts reported.</p>';
    const receivedAt = typeof model?.receivedAt === "number" ? model.receivedAt : now;
    const head = `<thead><tr>${ACCOUNT_TABLE_HEADERS.map(h => `<th>${escapeHtml(h)}</th>`).join("")}</tr></thead>`;
    const body = rows.map(row => {
      const meta = accountVerdictMeta(row.verdict) || accountVerdictMeta("unknown");
      const label = poolDisplayLabel(row.account);
      const nameHtml = `<strong>${escapeHtml(label)}</strong>`
        + (row.watchOnly ? '<div class="acct-sub muted">watch only</div>' : "");
      const cells = [
        td(nameHtml, "acct-name"),
        renderAccountVerdictCell(row, now),
        renderAccountWeeklyCell(row),
        renderAccountResetCell(row, now),
        renderAccountSpeedCell(row),
        renderAccountAgentsCell(row),
        renderAccountFiveHourCell(row, now),
        renderAccountCreditCell(row, now),
        renderAccountPlanCell(row),
        renderAccountSignInCell(row, now),
        renderAccountReadingCell(row, receivedAt),
      ];
      return `<tr class="acct-row ${meta.cls}" data-pool="${escapeHtml(row.pool || "")}">${labelled(cells, ACCOUNT_TABLE_HEADERS)}</tr>`;
    }).join("");
    return `<div class="acct-table-wrap"><table class="acct-table">${head}<tbody>${body}</tbody></table></div>`;
  }

  function tickAccountReadingAges(now = Date.now()) {
    if (typeof document !== "object" || !document || typeof document.querySelectorAll !== "function") return;
    for (const el of document.querySelectorAll("[data-acct-age]")) {
      const base = Number(el.dataset?.acctAge);
      const received = Number(el.dataset?.acctReceived);
      const bound = Number(el.dataset?.acctBound) || ACCOUNT_DEFAULT_BOUND_S;
      if (!Number.isFinite(base) || !Number.isFinite(received)) continue;
      const total = base + Math.max(0, (now - received) / 1000);
      const next = total < 60 ? `${Math.floor(total)} s old` : plainAge(total);
      if (next && el.textContent !== next) el.textContent = next;
      if (total > bound && el.classList) el.classList.add("warn");
    }
  }

  const Machinery = {
    API_TIMEOUT_MS,
    REFRESH_MS,
    OPTIONAL_WAIT_MS,
    RETRY_LIMIT,
    FRESHNESS_LABELS,
    DEFAULT_OPTIONAL,
    escapeHtml,
    safeHttpUrl,
    safeOwnerWaitHref,
    TOPBAR_GROUPS,
    normalizeTopBarPath,
    renderTopBarNav,
    mountTopBar,
    renderVersion,
    loadVersion,
    ownerWaitReading,
    ownerWaitClocks,
    latestOwnerWaitReading: () => latestOwnerWaitReading,
    renderOwnerWait,
    buildOwnerWaitNodes,
    mountOwnerWaits,
    updateOwnerWaitsFromBrief: (reading, lead) => {
      if (ownerWaitsBridge) ownerWaitsBridge.applyBrief(reading, lead);
      else pendingBriefOwnerWaits = {reading, lead};
    },
    updateOwnerWaitsError: error => {
      if (ownerWaitsBridge) ownerWaitsBridge.applyBriefError(error);
      else pendingBriefOwnerWaits = {error};
    },
    fetchJson,
    toDate,
    utc,
    span,
    plainAge,
    relative,
    ageSpan,
    validPct,
    pct,
    bar,
    labelled,
    table,
    td,
    text,
    unknown,
    clockUtc,
    chip,
    readingState,
    freshnessCell,
    pp,
    resetsInSeconds,
    displayAgent,
    poolDisplayLabel,
    taskAccountPool,
    signInAccount,
    signInCell,
    liveAccounts,
    summarizeSubscriptions,
    subscriptionChips,
    PLAN_PROBLEMS,
    ciLabel,
    reviewLabel,
    prLink,
    projectDisplayName,
    projectAnchorId,
    monitorCatalogNotice,
    projectAccent,
    repoCoverageIncomplete,
    repoOpenCount,
    prChips,
    snapshotClockStamp,
    panelAgeSeconds,
    panelBoundSeconds,
    panelFreshness,
    prSnapshotState,
    prSnapshotFresh,
    prSnapshotExpired,
    headingAge,
    plainHeadingAge,
    pageAsOf,
    isRefusal,
    failureSentence,
    panelError,
    panelUnavailable,
    announce,
    updatePanelAge,
    showRefresh,
    replaceHtmlPreservingFocus,
    createPanelRunner,
    ACCOUNT_TABLE_HEADERS,
    formatAccountTimeLeft,
    accountRowsFromBriefPace,
    accountRowsFromSubscriptions,
    renderAccountTable,
    tickAccountReadingAges,
  };

  if (typeof root === "object" && root) root.Machinery = Machinery;
  if (typeof module !== "undefined" && module.exports) module.exports = Machinery;
  else if (typeof document === "object") {
    const preference = readStoredTheme();
    applyTheme(preference.mode);
    document.addEventListener("DOMContentLoaded", () => initChrome(preference), {once: true});
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
