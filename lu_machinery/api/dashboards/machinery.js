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

  function windowLeft(window) {
    if (!window || window.status === "none") return text("none", "muted");
    if (window.status !== "ok" || !validPct(window.left_pct)) return text("unknown", "muted");
    return td(`${bar(window.left_pct)}${escapeHtml(pct(window.left_pct))}`, "num");
  }

  function resetsInSeconds(weekly, now = Date.now()) {
    if (!weekly || weekly.status !== "ok") return null;
    if (weekly.reset_passed === true) return 0;
    if (typeof weekly.resets_in_s === "number" && Number.isFinite(weekly.resets_in_s)) return weekly.resets_in_s;
    const moment = toDate(weekly.resets_at);
    if (!moment || moment.getTime() <= 0) return null;
    return (moment.getTime() - now) / 1000;
  }

  // The server's one forecast for the pool: its own sentence, coloured by its status.
  function formatHeadroomCell(info) {
    const sentence = info?.text || "no forecast";
    if (info?.status === "runs_out") return text(sentence, "warn");
    const pill = {red: ["RED", "bad"], amber: ["AMBER", "warn"], green: ["GREEN", "ok"]}[info?.status];
    if (!pill) return text(sentence, "muted");
    return td(`<span class="headroom-pill">${pill[0]}</span>${escapeHtml(sentence)}`, pill[1]);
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

  function readingCell(reading, staleAfter) {
    const state = readingState(reading?.status, reading?.age_s, staleAfter);
    if (state === "missing" || state === "unknown" && !reading?.read_at) {
      return text(`NO READING${reading?.reason_code ? ` (${String(reading.reason_code).replaceAll("_", " ")})` : ""}`, "bad");
    }
    return freshnessCell(state, reading?.age_s);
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
    windowLeft,
    resetsInSeconds,
    formatHeadroomCell,
    displayAgent,
    poolDisplayLabel,
    taskAccountPool,
    readingCell,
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
  };

  if (typeof root === "object" && root) root.Machinery = Machinery;
  if (typeof module !== "undefined" && module.exports) module.exports = Machinery;
  else if (typeof document === "object") {
    const preference = readStoredTheme();
    applyTheme(preference.mode);
    document.addEventListener("DOMContentLoaded", () => initChrome(preference), {once: true});
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
