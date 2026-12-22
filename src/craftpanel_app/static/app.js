/* CraftPanel web panel - single page app. No frameworks, no inline scripts (CSP friendly). */
(function () {
  "use strict";

  const enc = encodeURIComponent;
  const $ = (selector) => document.querySelector(selector);
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const MB = 1024 * 1024;

  const TABS = [
    ["console", "Console"],
    ["players", "Players"],
    ["mods", "Mods"],
    ["backups", "Backups"],
    ["internet", "Internet play"],
    ["settings", "Settings"],
  ];
  const STATUS_LABEL = {
    running: ["Running", "ok"],
    starting: ["Starting...", "warn"],
    stopping: ["Stopping...", "warn"],
    stopped: ["Stopped", ""],
    crashed: ["Crashed", "bad"],
  };
  const STEP_TITLES = {
    basics: "Name & version",
    software: "Server software",
    performance: "Memory & network",
    world: "World & gameplay",
    rules: "Game rules",
    mods: "Mods & plugins",
    review: "Review & install",
  };

  const state = {
    authShown: false,
    boot: null,
    servers: [],
    serversKey: "",
    online: true,
    routeScope: null,
    versions: null,
    loaderCache: {},
  };

  // ------------------------------------------------------------------ DOM helper
  // h("tag", {props}, ...children). Strings are always inserted as text (safe).
  function h(tag, props, ...children) {
    if (props instanceof Node || typeof props === "string" || typeof props === "number" || Array.isArray(props)) {
      children.unshift(props);
      props = {};
    }
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = String(value);
      else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
      else if (key === "value") node.value = String(value);
      else if (key === "checked" || key === "disabled" || key === "selected") node[key] = value === true;
      else node.setAttribute(key, value === true ? "" : String(value));
    }
    for (const child of children.flat(Infinity)) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  // ------------------------------------------------------------------ networking
  class ApiError extends Error {
    constructor(message, status, detail) {
      super(message);
      this.status = status;
      this.detail = detail || null;
    }
  }

  function setOnline(ok) {
    const banner = $("#conn-banner");
    if (ok) {
      if (!state.online) {
        state.online = true;
        banner.className = "conn-banner ok";
        banner.textContent = "Reconnected to CraftPanel.";
        setTimeout(() => {
          if (state.online) banner.className = "conn-banner hidden";
        }, 2500);
      }
      return;
    }
    state.online = false;
    banner.className = "conn-banner";
    banner.textContent = "Lost connection to CraftPanel. Retrying automatically... keep the CraftPanel terminal open.";
  }

  async function request(path, options) {
    let response;
    let text;
    try {
      response = await fetch(path, options);
      text = await response.text();
    } catch (_err) {
      setOnline(false);
      throw new ApiError("Cannot reach CraftPanel right now. Retrying automatically.", 0);
    }
    setOnline(true);
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (_err) {
        data = null;
      }
    }
    if (!response.ok) {
      if (data && data.auth_required) {
        showLogin();
      }
      const message = (data && data.error) || `Request failed (HTTP ${response.status}).`;
      throw new ApiError(message, response.status, data && data.detail);
    }
    return data;
  }

  function api(method, path, body) {
    const options = { method, cache: "no-store", headers: {} };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    return request(path, options);
  }

  // ------------------------------------------------------------------ login / first-time setup
  async function showLogin() {
    if (state.authShown) return;
    state.authShown = true;
    if (state.routeScope) state.routeScope.stop();
    const status = await api("GET", "/api/auth/status").catch(() => null);
    const setup = !status || status.setup_needed;
    $("#sidebar").replaceChildren(
      h("a", { class: "brand", href: "#/" }, h("span", { class: "brand-logo", text: "CP" }), h("span", { text: "CraftPanel" }))
    );
    const message = h("div", { class: "muted small" });
    const submit = h("button", { class: "btn primary block", type: "submit", text: setup ? "Create password and open the panel" : "Log in" });
    const password = h("input", { type: "password", placeholder: setup ? "At least 8 characters" : "Panel password", autocomplete: setup ? "new-password" : "current-password" });
    const confirmPassword = h("input", { type: "password", placeholder: "Type it again", autocomplete: "new-password" });
    const code = h("input", { type: "text", placeholder: "e.g. 3fa91c", autocomplete: "off", maxlength: "12" });
    const form = h(
      "form",
      {
        class: "card stack",
        style: "max-width:440px;margin:4vh auto",
        onsubmit: async (event) => {
          event.preventDefault();
          message.textContent = "";
          submit.disabled = true;
          try {
            if (setup) {
              if (password.value !== confirmPassword.value) throw new ApiError("The two passwords do not match.", 400);
              await api("POST", "/api/auth/setup", { code: code.value.trim(), password: password.value });
            } else {
              await api("POST", "/api/auth/login", { password: password.value });
            }
            state.authShown = false;
            toast("Welcome back.", "ok");
            await init2();
          } catch (err) {
            message.textContent = err.message;
          } finally {
            submit.disabled = false;
          }
        },
      },
      h("h2", { text: setup ? "Set up your panel" : "Log in to CraftPanel" }),
      setup
        ? h("p", { class: "muted small", text: "Enter the setup code shown in the terminal where CraftPanel is running, then choose a password. You will use this password on every device." })
        : h("p", { class: "muted small", text: "Enter the panel password to continue." }),
      setup ? field("Setup code", code) : null,
      field(setup ? "New panel password" : "Password", password),
      setup ? field("Repeat password", confirmPassword) : null,
      submit,
      message
    );
    $("#main").replaceChildren(form);
    if (setup) code.focus(); else password.focus();
  }

  async function logout() {
    try {
      await api("POST", "/api/auth/logout");
    } catch (_err) {
      /* ignore */
    }
    state.authShown = false;
    location.hash = "#/";
    showLogin();
  }

  async function refreshBoot() {
    const boot = await api("GET", "/api/bootstrap");
    state.boot = boot;
    state.servers = boot.servers;
    renderSidebar();
    return boot;
  }

  // ------------------------------------------------------------------ scopes (timers + stale view protection)
  function makeScope(parent) {
    let alive = true;
    const timers = [];
    const children = [];
    const scope = {
      isCurrent() {
        return alive && (parent ? parent.isCurrent() : true);
      },
      every(ms, fn) {
        if (!scope.isCurrent()) return;
        let running = false;
        const id = setInterval(async () => {
          if (!scope.isCurrent()) {
            clearInterval(id);
            return;
          }
          if (running) return;
          running = true;
          try {
            await fn();
          } catch (_err) {
            /* connection problems are shown by the banner; other errors are ignored here */
          } finally {
            running = false;
          }
        }, ms);
        timers.push(id);
      },
      child() {
        const c = makeScope(scope);
        children.push(c);
        return c;
      },
      stop() {
        alive = false;
        timers.forEach((id) => clearInterval(id));
        timers.length = 0;
        children.forEach((c) => c.stop());
      },
    };
    return scope;
  }

  // ------------------------------------------------------------------ small helpers
  function enc2(value) {
    return enc(String(value));
  }

  function fmtDate(iso) {
    if (!iso) return "";
    const date = new Date(iso);
    return Number.isNaN(date.getTime()) ? String(iso) : date.toLocaleString();
  }

  function fmtGb(mb) {
    return `${(mb / 1024).toFixed(1)} GB`;
  }

  function truncate(text, max) {
    const value = String(text || "");
    return value.length > max ? value.slice(0, max - 1) + "..." : value;
  }

  function toast(message, kind) {
    const root = $("#toast-root");
    const node = h("div", { class: `toast ${kind || "info"}`, text: message });
    root.append(node);
    setTimeout(() => node.remove(), kind === "bad" ? 7000 : 4500);
    while (root.childElementCount > 5) root.firstElementChild.remove();
  }

  async function busy(button, fn) {
    button.disabled = true;
    try {
      return await fn();
    } finally {
      button.disabled = false;
    }
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("Copied to the clipboard.", "ok");
    } catch (_err) {
      toast("Copy failed. Select the text and copy it manually.", "warn");
    }
  }

  function statusBadge(status) {
    const [label, kind] = STATUS_LABEL[status] || [status, ""];
    return h("span", { class: `badge ${kind}`.trim(), text: label });
  }

  function errorBlock(err, retry) {
    const offline = err instanceof ApiError && err.status === 0;
    return h(
      "div",
      { class: "stack" },
      h(
        "div",
        { class: "notice bad" },
        h("strong", { text: offline ? "CraftPanel is not reachable." : "Something went wrong." }),
        h("div", { text: err.message })
      ),
      err.detail ? h("pre", { class: "notice mono small", text: String(err.detail) }) : null,
      h("div", { class: "row" }, h("button", { class: "btn", text: "Try again", onclick: retry }))
    );
  }

  function confirmModal(options) {
    return new Promise((resolve) => {
      const root = $("#modal-root");
      let finished = false;
      const finish = (result) => {
        if (finished) return;
        finished = true;
        document.removeEventListener("keydown", onKey);
        backdrop.remove();
        resolve(result);
      };
      const onKey = (event) => {
        if (event.key === "Escape") finish(false);
      };
      const confirmBtn = h("button", {
        class: `btn ${options.danger ? "danger" : "primary"}`,
        text: options.confirmLabel || "Confirm",
        onclick: () => finish(true),
      });
      const cancelBtn = h("button", { class: "btn ghost", text: "Cancel", onclick: () => finish(false) });
      const backdrop = h(
        "div",
        { class: "modal-backdrop", onclick: (event) => { if (event.target === backdrop) finish(false); } },
        h(
          "div",
          { class: "modal", role: "dialog", "aria-modal": "true" },
          h("h2", { text: options.title }),
          h("p", { class: "muted", text: options.message }),
          h("div", { class: "actions" }, cancelBtn, confirmBtn)
        )
      );
      document.addEventListener("keydown", onKey);
      root.append(backdrop);
      confirmBtn.focus();
    });
  }

  function field(label, input, hint, wide) {
    return h(
      "div",
      { class: "field" + (wide ? " wide" : "") },
      h("label", { text: label }),
      input,
      hint ? h("span", { class: "hint", text: hint }) : null
    );
  }

  function iconOf(hit) {
    if (hit.icon_url) return h("img", { class: "icon", src: hit.icon_url, alt: "", loading: "lazy" });
    return h("div", { class: "icon-fallback", text: String(hit.title || "?").charAt(0).toUpperCase() });
  }

  // One search result row. onAction receives the button so it can show a busy state.
  function hitRow(hit, label, onAction, disabled) {
    const button = h("button", {
      class: "btn small",
      text: label,
      disabled: !!disabled,
      onclick: () => onAction(button),
    });
    const authorText = hit.author ? ` · by ${hit.author}` : "";
    return h(
      "div",
      { class: "item" },
      iconOf(hit),
      h(
        "div",
        { class: "main-text" },
        h("div", { class: "title", text: hit.title }),
        h("div", { class: "muted small", text: truncate(hit.description, 130) }),
        h("div", { class: "muted small", text: `${Number(hit.downloads || 0).toLocaleString()} downloads${authorText}` })
      ),
      button
    );
  }

  // ------------------------------------------------------------------ routing
  function parseRoute() {
    let parts;
    try {
      parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean).map(decodeURIComponent);
    } catch (_err) {
      parts = [];
    }
    if (parts[0] === "new") return { name: "new" };
    if (parts[0] === "s" && parts[1]) {
      const tab = TABS.some(([key]) => key === parts[2]) ? parts[2] : "console";
      return { name: "server", id: parts[1], tab };
    }
    return { name: "home" };
  }

  async function render() {
    if (state.routeScope) state.routeScope.stop();
    const scope = makeScope(null);
    state.routeScope = scope;
    const route = parseRoute();
    renderSidebar();
    const main = $("#main");
    main.replaceChildren(h("div", { class: "boot-screen" }, h("div", { class: "spinner" }), h("p", { text: "Loading..." })));
    let node;
    try {
      if (route.name === "server") node = await viewServer(route, scope);
      else if (route.name === "new") node = await viewWizard(scope);
      else node = await viewHome(scope);
    } catch (err) {
      node = errorBlock(err, () => render());
    }
    if (!scope.isCurrent()) return;
    main.replaceChildren(node);
    window.scrollTo(0, 0);
  }

  // ------------------------------------------------------------------ sidebar
  function renderSidebar() {
    const side = $("#sidebar");
    const route = parseRoute();
    const boot = state.boot;
    const links = state.servers.map((server) =>
      h(
        "a",
        {
          class: "server-link" + (route.name === "server" && route.id === server.id ? " active" : ""),
          href: `#/s/${enc2(server.id)}/console`,
          title: server.name,
        },
        h("span", { class: `dot ${server.status}` }),
        h("span", { class: "name", text: server.name }),
        h("span", { class: "ver", text: server.version })
      )
    );
    side.replaceChildren(
      h("a", { class: "brand", href: "#/" }, h("span", { class: "brand-logo", text: "CP" }), h("span", { text: "CraftPanel" })),
      h("a", { class: "btn primary block", href: "#/new", text: "+ New server" }),
      h("a", { class: "nav-link" + (route.name === "home" ? " active" : ""), href: "#/" }, "Home"),
      h("div", { class: "sidebar-section-title", text: "Your servers" }),
      ...(links.length ? links : [h("div", { class: "muted small", text: "No servers yet." })]),
      ...(boot
        ? [h("div", { class: "sidebar-footer" }, `Panel v${boot.version}`, h("br"), h("span", { class: "mono small", text: boot.data_dir }))]
        : [])
    );
  }

  // ------------------------------------------------------------------ home
  function serverCard(server) {
    const players = server.players && server.players.length ? `${server.players.length} player(s) online` : "No players online";
    const internet = !!(server.tunnel && server.tunnel.state === "online");
    return h(
      "a",
      { class: "card clickable", href: `#/s/${enc2(server.id)}/console` },
      h("div", { class: "card-title" }, h("span", { class: `dot ${server.status}` }), h("h3", { text: server.name })),
      h(
        "div",
        { class: "row" },
        statusBadge(server.status),
        h("span", { class: "badge", text: `${server.loader_name} ${server.version}` }),
        internet ? h("span", { class: "badge info", text: "Internet on" }) : null
      ),
      h("div", { class: "muted small", text: `Address: ${server.local_address} · ${server.ram_mb} MB RAM` }),
      h("div", { class: "muted small", text: server.running ? players : "Not running" })
    );
  }

  async function viewHome(scope) {
    const boot = await refreshBoot();
    const page = h("div", { class: "stack" });
    if (!state.servers.length) {
      page.append(
        h(
          "div",
          { class: "hero" },
          h("h1", { text: "Welcome to CraftPanel" }),
          h("p", {
            class: "muted",
            text: "Run a Minecraft server on this computer in a few clicks, invite friends, and manage mods, backups and the console from here.",
          }),
          h("a", { class: "btn primary", href: "#/new", text: "Create my first server" })
        ),
        h(
          "div",
          { class: "card" },
          h("h2", { text: "How it works" }),
          h(
            "ol",
            { class: "steps-list" },
            h("li", { text: "Pick a Minecraft version and server software (Vanilla, Paper, Fabric, Forge...)." }),
            h("li", { text: "Choose how much memory to give it and which port to use." }),
            h("li", { text: "Optionally add mods or plugins from Modrinth, or upload your own .jar files." }),
            h("li", { text: "Start it, then turn on Internet play to get an address your friends can join." })
          )
        )
      );
    } else {
      const grid = h("div", { class: "grid" });
      const drawCards = () => grid.replaceChildren(...state.servers.map(serverCard));
      drawCards();
      page.append(
        h(
          "div",
          { class: "page-head" },
          h("div", { class: "title" }, h("h1", { text: "Your servers" }), h("div", { class: "muted", text: `${state.servers.length} server(s) on this computer` })),
          h("div", { class: "spacer" }),
          h("a", { class: "btn primary", href: "#/new", text: "+ New server" })
        ),
        grid
      );
      const count = state.servers.length;
      scope.every(2500, async () => {
        if (state.servers.length !== count) {
          render();
          return;
        }
        drawCards();
      });
    }
    page.append(panelAccessCard(scope));
    page.append(
      h(
        "div",
        { class: "grid" },
        h(
          "div",
          { class: "card" },
          h("h3", { text: "This computer" }),
          h("div", { class: "stat", text: fmtGb(boot.total_memory_mb) + " RAM" }),
          h("div", { class: "muted small", text: `Suggested server memory: ${fmtGb(boot.default_ram_mb)}` })
        ),
        h(
          "div",
          { class: "card" },
          h("h3", { text: "Java" }),
          boot.java.length
            ? h("div", { class: "stack small" }, boot.java.map((item) => h("div", { text: `Java ${item.major} (${item.version})` })))
            : h("div", { class: "notice warn small", text: "No Java found yet." }),
          h("div", { class: "row" }, javaInstallButtons(boot.java))
        ),
        h(
          "div",
          { class: "card" },
          h("h3", { text: "Internet play" }),
          h("span", { class: boot.ngrok.installed ? "badge ok" : "badge warn", text: boot.ngrok.installed ? "ngrok installed" : "ngrok not installed yet" }),
          h("span", { class: boot.ngrok.configured ? "badge ok" : "badge warn", text: boot.ngrok.configured ? "authtoken saved" : "authtoken missing" }),
          h("div", { class: "muted small", text: "Set this up per server in its Internet play tab." })
        )
      )
    );
    return page;
  }

  // ------------------------------------------------------------------ game rules
  let rulesCache = null;
  async function gameRules() {
    if (!rulesCache) rulesCache = (await api("GET", "/api/meta/gamerules")).rules;
    return rulesCache;
  }

  // Edits `values` in place: {ruleId: true | false | number}.
  function rulesEditor(rules, values) {
    const groups = {};
    for (const rule of rules) (groups[rule.group] = groups[rule.group] || []).push(rule);
    return h(
      "div",
      { class: "stack" },
      Object.entries(groups).map(([group, items]) =>
        h("div", { class: "card" }, h("h3", { text: group }), h("div", { class: "stack" }, items.map((rule) => ruleRow(rule, values))))
      )
    );
  }

  function ruleRow(rule, values) {
    const current = values[rule.id] !== undefined ? values[rule.id] : rule.default;
    if (rule.type === "bool") {
      const box = h("input", {
        type: "checkbox",
        checked: current === true,
        onchange: () => {
          values[rule.id] = box.checked;
        },
      });
      return h("label", { class: "check" }, box, h("span", { text: rule.label }));
    }
    const number = h("input", {
      type: "number",
      min: "0",
      max: "2147483647",
      value: String(current),
      style: "max-width:140px",
      oninput: () => {
        const value = Number(number.value);
        if (Number.isInteger(value) && value >= 0) values[rule.id] = value;
      },
    });
    return h("div", { class: "row", style: "justify-content:space-between" }, h("span", { text: rule.label }), number);
  }

  // ------------------------------------------------------------------ Java (installed by the panel, no root needed)
  async function installJava(major, button) {
    try {
      await api("POST", "/api/java/install", { major });
      toast(`Downloading Java ${major} (about 200 MB, one time)...`, "info");
      const wait = async () => {
        const status = await api("GET", "/api/java");
        const job = status.jobs[String(major)];
        if (job && job.state === "running") { setTimeout(wait, 3000); return; }
        if (job && job.state === "failed") toast(job.error, "bad");
        else toast(`Java ${major} is ready.`, "ok");
        if (job && job.state === "done") render();
      };
      setTimeout(wait, 3000);
    } catch (err) {
      toast(err.message, "bad");
    }
  }

  function javaInstallButtons(found) {
    const missing = [21, 25].filter((major) => !found.some((item) => item.major === major));
    return missing.map((major) => h("button", { class: "btn small", text: `Install Java ${major} for me`,
      onclick: (event) => installJava(major, event.target) }));
  }

  // ------------------------------------------------------------------ panel access (phone / internet)
  function panelAccessCard(scope) {
    const body = h("div", { class: "stack" });
    const lanUrl = state.boot && state.boot.lan_url ? state.boot.lan_url : null;
    const paint = (remote) => {
      const lines = [];
      if (lanUrl) {
        lines.push(h("div", null, h("span", { class: "muted small", text: "On your phone (same Wi-Fi): " }), h("code", { class: "mono", text: lanUrl }), h("button", { class: "btn ghost small", text: "Copy", onclick: () => copyText(lanUrl) })));
      }
      if (remote.state === "on" && remote.url) {
        lines.push(h("div", { class: "notice ok stack" },
          h("div", { text: "Open the panel from anywhere (any phone or computer with internet):" }),
          h("div", { class: "row" }, h("code", { class: "mono", text: remote.url }), h("button", { class: "btn small", text: "Copy", onclick: () => copyText(remote.url) })),
          h("div", { class: "muted small", text: "This address changes each time you turn it on. Keep CraftPanel open while you use it." }),
          h("button", { class: "btn danger small", text: "Turn off outside access", onclick: async () => { await api("POST", "/api/remote/stop"); toast("Outside access is off.", "ok"); } })));
      } else if (remote.state === "starting") {
        lines.push(h("div", { class: "notice info", text: "Starting outside access... the first time it downloads a small tunnel agent (about 40 MB)." }));
      } else {
        lines.push(h("div", { class: "row" }, h("span", { class: "muted small", text: "Outside access is off." }),
          h("button", { class: "btn", text: "Turn on outside access", onclick: async () => {
            try { await api("POST", "/api/remote/start"); toast("Starting outside access...", "info"); }
            catch (err) { toast(err.message, "bad"); }
          } })));
      }
      if (remote.error) lines.push(h("div", { class: "notice bad", text: remote.error }));
      body.replaceChildren(...lines);
    };
    api("GET", "/api/remote").then((remote) => paint(remote)).catch(() => {});
    scope.every(3000, async () => paint(await api("GET", "/api/remote")));

    const oldPw = h("input", { type: "password", placeholder: "Current password", autocomplete: "current-password" });
    const newPw = h("input", { type: "password", placeholder: "New password (8+ characters)", autocomplete: "new-password" });
    const changeBtn = h("button", { class: "btn", text: "Change password", onclick: () => busy(changeBtn, async () => {
      try {
        await api("POST", "/api/auth/password", { current: oldPw.value, new: newPw.value });
        oldPw.value = ""; newPw.value = "";
        toast("Password changed. Other devices must log in again.", "ok");
      } catch (err) { toast(err.message, "bad"); }
    }) });
    return h("div", { class: "card stack" },
      h("div", { class: "row" }, h("h2", { text: "Panel access" }), h("div", { class: "spacer" }),
        h("button", { class: "btn ghost small", text: "Log out", onclick: logout })),
      body,
      h("details", null,
        h("summary", { class: "muted small", text: "Change the panel password" }),
        h("div", { class: "row", style: "margin-top:.6rem" }, oldPw, newPw, changeBtn)));
  }

  // ------------------------------------------------------------------ creation wizard
  async function viewWizard(scope) {
    const boot = state.boot || (await refreshBoot());
    const versions = state.versions || (state.versions = await api("GET", "/api/meta/versions"));
    const wiz = {
      key: "basics",
      name: "My Minecraft Server",
      version: versions.popular[0] || versions.latest,
      showAll: false,
      info: null,
      infoVersion: null,
      loader: null,
      ram: boot.default_ram_mb,
      port: boot.default_port,
      motd: "A Minecraft Server",
      maxPlayers: 20,
      onlineMode: true,
      javaOverride: "",
      javaOK: false,
      picks: [],
      query: "",
      autoStart: true,
      eula: false,
      busy: false,
      rules: {},
      props: {},
      mods: {},
    };
    wiz.rules = Object.fromEntries((await gameRules()).map((rule) => [rule.id, rule.default]));
    const worldSchema = await propertySchema();
    wiz.props = Object.fromEntries(worldSchema.map((item) => [item.key, item.default]));
    let drawToken = 0;

    const head = h("div", { class: "tabs", style: "border-bottom:none;margin:0" });
    const body = h("div", { class: "card stack" });
    const backBtn = h("button", { class: "btn ghost", text: "Back" });
    const nextBtn = h("button", { class: "btn primary", text: "Next" });
    const nav = h("div", { class: "row" }, backBtn, h("div", { class: "spacer" }), nextBtn);

    const selectedDef = () => (wiz.info && wiz.loader ? wiz.info.loaders.find((item) => item.id === wiz.loader) : null);
    const stepKeys = () => {
      const keys = ["basics", "software", "performance", "world", "rules"];
      const def = selectedDef();
      if (def && def.mod_type) keys.push("mods");
      keys.push("review");
      return keys;
    };

    async function ensureInfo() {
      if (wiz.info && wiz.infoVersion === wiz.version) return;
      let info = state.loaderCache[wiz.version];
      if (!info) {
        info = await api("GET", `/api/meta/loaders?version=${enc(wiz.version)}`);
        state.loaderCache[wiz.version] = info;
      }
      wiz.info = info;
      wiz.infoVersion = wiz.version;
      const supported = info.loaders.filter((item) => item.supported);
      if (!supported.some((item) => item.id === wiz.loader)) {
        const preferred = supported.find((item) => item.id === "paper") || supported[0];
        wiz.loader = preferred ? preferred.id : null;
      }
    }

    // ---- step: basics
    function stepBasics() {
      const nameInput = h("input", {
        type: "text",
        value: wiz.name,
        maxlength: "48",
        placeholder: "e.g. Friends Survival",
        oninput: (event) => {
          wiz.name = event.target.value;
        },
      });
      const select = h("select", {
        onchange: (event) => {
          wiz.version = event.target.value;
          wiz.info = null;
          wiz.loader = null;
          wiz.picks = [];
          wiz.javaOK = false;
          wiz.javaOverride = "";
        },
      });
      const popular = versions.popular;
      const others = wiz.showAll ? versions.releases.filter((item) => !popular.includes(item)) : [];
      const groups = [
        h(
          "optgroup",
          { label: "Recommended" },
          popular.map((item) => h("option", { value: item, selected: item === wiz.version }, item + (item === versions.latest ? " (latest)" : "")))
        ),
      ];
      if (others.length) {
        groups.push(h("optgroup", { label: "All releases" }, others.map((item) => h("option", { value: item, selected: item === wiz.version }, item))));
      }
      if (wiz.version && !popular.includes(wiz.version) && !others.includes(wiz.version)) {
        groups.push(h("optgroup", { label: "Selected" }, h("option", { value: wiz.version, selected: true }, wiz.version)));
      }
      select.append(...groups);
      select.value = wiz.version;
      return h(
        "div",
        { class: "stack" },
        h("div", { class: "form-grid" },
          field("Server name", nameInput, "Shown in this panel. Players see the MOTD instead.", true),
          field("Minecraft version", select, "Only official releases are offered (no snapshots)."),
        ),
        h(
          "label",
          { class: "check" },
          h("input", {
            type: "checkbox",
            checked: wiz.showAll,
            onchange: (event) => {
              wiz.showAll = event.target.checked;
              draw();
            },
          }),
          h("span", { text: "Show all releases, including old ones" })
        )
      );
    }

    // ---- step: software
    function loaderOption(item) {
      const selected = wiz.loader === item.id;
      const detail = item.supported ? item.detail || "" : item.reason || "Not available for this Minecraft version.";
      const classes = ["loader-option"];
      if (selected) classes.push("selected");
      if (!item.supported) classes.push("disabled");
      return h(
        "div",
        {
          class: classes.join(" "),
          role: "radio",
          "aria-checked": selected ? "true" : "false",
          tabindex: "0",
          onclick: () => {
            if (!item.supported || wiz.loader === item.id) return;
            wiz.loader = item.id;
            wiz.picks = [];
            draw();
          },
        },
        h("span", { class: "accent", style: `background:${item.accent}` }),
        h(
          "div",
          { class: "main-text", style: "flex:1;min-width:0" },
          h("div", { class: "title", text: item.name, style: "font-weight:700" }),
          h("div", { class: "muted small", text: item.tagline }),
          h("div", { class: "small", text: detail })
        ),
        h("span", { class: "badge", text: item.mod_type ? (item.kind === "plugins" ? "plugins" : "mods") : "vanilla" })
      );
    }

    function javaBox(info) {
      const java = info.java || {};
      if (java.found) {
        return h("div", { class: "notice ok small", text: `Java ${info.java_major} ready: ${java.path} (Java ${java.version})` });
      }
      const input = h("input", {
        type: "text",
        value: wiz.javaOverride,
        placeholder: "/path/to/java (or the folder that contains bin/java)",
        oninput: (event) => {
          wiz.javaOverride = event.target.value;
          wiz.javaOK = false;
        },
      });
      const check = h("button", {
        class: "btn",
        text: "Check path",
        onclick: () =>
          busy(check, async () => {
            try {
              const result = await api(
                "GET",
                `/api/meta/java?version=${enc(wiz.version)}&java_override=${enc(wiz.javaOverride.trim())}`
              );
              if (result.found) {
                wiz.javaOK = true;
                toast(`Java ${result.major} found.`, "ok");
                draw();
              } else {
                toast(`That path is not Java ${info.java_major}.`, "bad");
              }
            } catch (err) {
              toast(err.message, "bad");
            }
          }),
      });
      return h(
        "div",
        { class: "notice warn stack" },
        h("div", { text: `Java ${info.java_major} was not found on this computer.` }),
        h("div", { class: "small", text: java.hint || `Install Java ${info.java_major} and try again.` }),
        h("div", { class: "row" }, input, check),
        h("div", { class: "row" }, h("button", { class: "btn primary", text: `Download Java ${info.java_major} for me`,
          onclick: (event) => installJava(info.java_major, event.target) })),
        wiz.javaOK ? h("div", { class: "small", text: "Path accepted." }) : null
      );
    }

    async function stepSoftware() {
      await ensureInfo();
      const info = wiz.info;
      return h(
        "div",
        { class: "stack" },
        h("p", { class: "muted", text: `Minecraft ${wiz.version} needs Java ${info.java_major}.` }),
        h("div", { class: "stack" }, info.loaders.map(loaderOption)),
        info.java && !info.java.found ? javaBox(info) : null
      );
    }

    // ---- step: performance
    function stepPerformance() {
      const maxRam = Math.max(512, boot.max_ram_mb);
      const slider = h("input", { type: "range", min: "512", max: String(maxRam), step: "128", value: String(wiz.ram) });
      const ramNumber = h("input", { type: "number", min: "512", max: String(maxRam), step: "128", value: String(wiz.ram) });
      const warn = h("div", { class: "stack" });
      const updateWarn = () => {
        const limit = boot.total_memory_mb * 0.85;
        warn.replaceChildren(
          ...(wiz.ram > limit
            ? [h("div", { class: "notice warn", text: `That leaves only ${Math.max(0, boot.total_memory_mb - wiz.ram)} MB for everything else on this computer.` })]
            : [])
        );
      };
      const setRam = (value) => {
        wiz.ram = value;
        slider.value = String(Math.min(maxRam, Math.max(512, value)));
        if (document.activeElement !== ramNumber) ramNumber.value = String(value);
        updateWarn();
      };
      slider.addEventListener("input", () => setRam(Number(slider.value)));
      ramNumber.addEventListener("input", () => {
        const value = Number(ramNumber.value);
        if (Number.isFinite(value)) setRam(value);
      });
      updateWarn();

      const portInput = h("input", {
        type: "number",
        min: "1024",
        max: "65535",
        value: String(wiz.port),
        oninput: (event) => {
          wiz.port = Number(event.target.value);
        },
      });
      const findPort = h("button", {
        class: "btn",
        text: "Find a free port",
        onclick: () =>
          busy(findPort, async () => {
            try {
              const data = await api("GET", "/api/meta/port?start=25565");
              wiz.port = data.port;
              portInput.value = String(data.port);
            } catch (err) {
              toast(err.message, "bad");
            }
          }),
      });
      const motdInput = h("input", {
        type: "text",
        value: wiz.motd,
        maxlength: "120",
        oninput: (event) => {
          wiz.motd = event.target.value;
        },
      });
      const playersInput = h("input", {
        type: "number",
        min: "1",
        max: "10000",
        value: String(wiz.maxPlayers),
        oninput: (event) => {
          wiz.maxPlayers = Number(event.target.value);
        },
      });
      const onlineInput = h("input", {
        type: "checkbox",
        checked: wiz.onlineMode,
        onchange: (event) => {
          wiz.onlineMode = event.target.checked;
        },
      });

      return h(
        "div",
        { class: "stack" },
        field(
          "Memory for the server",
          h("div", { class: "stack" }, h("div", { class: "row" }, slider, ramNumber, h("span", { class: "muted", text: "MB" })), warn),
          `This computer has ${fmtGb(boot.total_memory_mb)}. 2-4 GB is plenty for a few friends.`,
          true
        ),
        h(
          "div",
          { class: "form-grid" },
          field("Port", h("div", { class: "row" }, portInput, findPort), "Friends on your home network use localhost:PORT. Internet play is set up per server later."),
          field("Max players", playersInput),
          field("MOTD (message under the server name)", motdInput, "Up to 120 characters.", true),
          h(
            "div",
            { class: "field wide" },
            h("label", { class: "check" }, onlineInput, h("span", { text: "Require genuine Minecraft accounts (online mode)" })),
            h("span", { class: "hint", text: "Keeps random people out. Turn it off only for a private test server." })
          )
        )
      );
    }

    // ---- step: mods & modpacks (only for mod/plugin loaders)
    function stepMods() {
      const def = selectedDef();
      const chips = wiz.picks.length
        ? wiz.picks.map((pick) => h("span", { class: "chip" },
            pick.kind === "modpack" ? h("span", { class: "badge info", text: "modpack" }) : null,
            pick.title,
            h("button", { type: "button", title: "Remove", text: "×", onclick: () => {
              wiz.picks = wiz.picks.filter((item) => !(item.project_id === pick.project_id && item.kind === pick.kind));
              draw();
            } })))
        : [h("span", { class: "muted small", text: "Nothing selected yet. You can also add mods later from the Mods tab." })];
      const browser = modBrowser({
        version: wiz.version, loader: wiz.loader, section: def.section, canModpack: true, serverId: null,
        actionFor: (hit) => {
          const kind = hit.project_type === "modpack" ? "modpack" : "mod";
          const chosen = wiz.picks.some((item) => item.project_id === hit.project_id && item.kind === kind);
          if (kind === "modpack" && wiz.picks.some((item) => item.kind === "modpack") && !chosen) {
            return { label: "Add", disabled: true, run: () => {} };
          }
          return { label: chosen ? "Added" : kind === "modpack" ? "Use this modpack" : "Add", disabled: chosen,
            run: () => {
              wiz.picks.push({ kind, project_id: hit.project_id, title: hit.title });
              draw();
            } };
        },
      }, wiz.mods);
      return h("div", { class: "stack" },
        h("p", { class: "muted", text: `Only ${def.name} ${def.mod_type === "plugin" ? "plugins" : "mods"} that run on a server and work with Minecraft ${wiz.version} are shown. Required dependencies are installed automatically. A modpack installs only its server files, after the server is created (one modpack at a time).` }),
        h("div", { class: "chip-row" }, chips),
        browser);
    }

    // ---- step: review
    function stepReview() {
      const def = selectedDef();
      const rows = [
        ["Name", wiz.name],
        ["Minecraft", wiz.version],
        ["Software", def ? `${def.name}${def.detail ? " · " + def.detail : ""}` : "-"],
        ["Memory", `${wiz.ram} MB`],
        ["Port", String(wiz.port)],
        ["MOTD", wiz.motd],
        ["Max players", String(wiz.maxPlayers)],
        ["Online mode", wiz.onlineMode ? "On (genuine accounts only)" : "Off (any client can join)"],
        ["Extras", wiz.picks.length ? wiz.picks.map((item) => item.title).join(", ") : "None"],
        ["Java", wiz.javaOverride.trim() || "Automatic"],
      ];
      const autoInput = h("input", {
        type: "checkbox",
        checked: wiz.autoStart,
        onchange: (event) => {
          wiz.autoStart = event.target.checked;
        },
      });
      const eulaInput = h("input", {
        type: "checkbox",
        checked: wiz.eula,
        onchange: (event) => {
          wiz.eula = event.target.checked;
        },
      });
      return h(
        "div",
        { class: "stack" },
        h("dl", { class: "kv" }, rows.flatMap(([key, value]) => [h("dt", { text: key }), h("dd", { text: value })])),
        h(
          "label",
          { class: "check" },
          autoInput,
          h("span", { text: "Start the server as soon as it is installed" })
        ),
        h(
          "label",
          { class: "check" },
          eulaInput,
          h(
            "span",
            null,
            "I agree to the Minecraft EULA (",
            h("a", { href: boot.eula_url, target: "_blank", rel: "noopener", text: "read it" }),
            "). Required to run any Minecraft server."
          )
        )
      );
    }

    const STEP_RENDER = {
      basics: async () => stepBasics(),
      software: () => stepSoftware(),
      performance: async () => stepPerformance(),
      world: async () => {
        const form = propertyForm(worldSchema, wiz.props);
        return h("div", { class: "stack" },
          h("p", { class: "muted", text: "Gameplay and world defaults. These are written to the server's settings file when it is installed. You can change them later in Settings." }),
          form.node);
      },
      rules: async () => {
        const rules = await gameRules();
        return h(
          "div",
          { class: "stack" },
          h("p", { class: "muted", text: "Game rules control things like keeping inventory on death or the day/night cycle. You can change them later in Settings." }),
          rulesEditor(rules, wiz.rules),
          h("div", {
            class: "row",
          }, h("button", { class: "btn ghost small", text: "Reset to defaults", onclick: () => { for (const rule of rules) wiz.rules[rule.id] = rule.default; draw(); } }))
        );
      },
      mods: async () => stepMods(),
      review: async () => stepReview(),
    };

    async function draw() {
      const token = ++drawToken;
      const keys = stepKeys();
      if (!keys.includes(wiz.key)) wiz.key = keys[keys.length - 1];
      const index = keys.indexOf(wiz.key);
      head.replaceChildren(
        ...keys.map((key, i) =>
          h("span", { class: "chip" + (i === index ? " active" : ""), text: `${i + 1}. ${STEP_TITLES[key]}` })
        )
      );
      backBtn.disabled = index === 0 || wiz.busy;
      nextBtn.disabled = wiz.busy;
      nextBtn.textContent = wiz.key === "review" ? "Install server" : "Next";
      body.replaceChildren(h("div", { class: "muted", text: "Loading..." }));
      let content;
      try {
        content = await STEP_RENDER[wiz.key]();
      } catch (err) {
        content = errorBlock(err, () => draw());
      }
      if (token !== drawToken || !scope.isCurrent()) return;
      body.replaceChildren(content);
    }

    async function validateStep(key) {
      if (key === "basics") {
        const name = wiz.name.trim();
        if (!name) return "Give your server a name.";
        if (name.length > 48) return "Keep the server name to 48 characters or fewer.";
        if (!wiz.version) return "Pick a Minecraft version.";
        return null;
      }
      if (key === "software") {
        const def = selectedDef();
        if (!def) return "Choose a server software first.";
        if (!def.supported) return `${def.name} is not available for Minecraft ${wiz.version}.`;
        if (wiz.info.java && !wiz.info.java.found && !wiz.javaOK) {
          return `Java ${wiz.info.java_major} is missing. Install it, or enter the path to Java and press Check path.`;
        }
        return null;
      }
      if (key === "performance") {
        if (!Number.isFinite(wiz.ram) || wiz.ram < 512 || wiz.ram > Math.max(512, boot.max_ram_mb)) {
          return `Memory must be between 512 and ${Math.max(512, boot.max_ram_mb)} MB.`;
        }
        if (!Number.isInteger(wiz.port) || wiz.port < 1024 || wiz.port > 65535) return "Port must be between 1024 and 65535.";
        if (wiz.motd.trim().length > 120) return "The MOTD must be 120 characters or fewer.";
        if (!Number.isInteger(wiz.maxPlayers) || wiz.maxPlayers < 1 || wiz.maxPlayers > 10000) {
          return "Max players must be between 1 and 10000.";
        }
        return null;
      }
      if (key === "review") {
        if (!wiz.eula) return "Please read and accept the Minecraft EULA first.";
      }
      return null;
    }

    async function install() {
      wiz.busy = true;
      backBtn.disabled = true;
      nextBtn.disabled = true;
      const log = h("div", { class: "progress-log" });
      const addLog = (text) => {
        log.append(h("div", { text }));
        log.scrollTop = log.scrollHeight;
      };
      body.replaceChildren(
        h("h2", { text: "Installing your server..." }),
        h("p", {
          class: "muted",
          text: "Downloading and setting up the server software. Forge and NeoForge can take several minutes. You can leave this page; the installation keeps going.",
        }),
        log
      );
      try {
        const payload = {
          name: wiz.name.trim(),
          version: wiz.version,
          loader: wiz.loader,
          ram_mb: wiz.ram,
          port: wiz.port,
          motd: wiz.motd.trim() || "A Minecraft Server",
          max_players: wiz.maxPlayers,
          online_mode: wiz.onlineMode,
          java_override: wiz.javaOverride.trim() || null,
          gamerules: wiz.rules,
          properties: wiz.props,
          agree_eula: true,
        };
        const created = await api("POST", "/api/servers", payload);
        let job = created.job;
        for (const line of job.lines) addLog(line.text);
        let since = job.last_seq;
        while (job.status === "running") {
          await sleep(1000);
          if (!scope.isCurrent()) return;
          try {
            job = (await api("GET", `/api/jobs/${enc(job.id)}?since=${since}`)).job;
          } catch (err) {
            if (err.status !== 0) throw err;
            continue;
          }
          for (const line of job.lines) addLog(line.text);
          since = job.last_seq;
        }
        if (!scope.isCurrent()) return;
        if (job.status === "error") throw new ApiError(job.error || "The installation failed.", 500, job.detail);

        const serverId = job.server_id;
        for (const pick of wiz.picks.filter((item) => item.kind === "modpack")) {
          addLog(`Installing the modpack ${pick.title}...`);
          try {
            const started = await api("POST", `/api/servers/${enc(serverId)}/modpack/install`, { project_id: pick.project_id });
            const finished = await watchJob(started.job, log);
            if (finished.status === "error") addLog(`Modpack not installed: ${finished.error}`);
            else for (const w of (finished.summary && finished.summary.warnings) || []) addLog(`Note: ${w}`);
          } catch (err) {
            addLog(`Could not install ${pick.title}: ${err.message}`);
          }
        }
        for (const pick of wiz.picks.filter((item) => item.kind !== "modpack")) {
          addLog(`Installing ${pick.title}...`);
          try {
            const result = await api("POST", `/api/servers/${enc(serverId)}/mods/install`, {
              project_id: pick.project_id,
              include_dependencies: true,
            });
            for (const item of result.installed) addLog(`Added ${item.title} ${item.version_number}`);
            for (const warning of result.warnings) addLog(`Note: ${warning}`);
          } catch (err) {
            addLog(`Could not install ${pick.title}: ${err.message}`);
          }
        }
        if (wiz.autoStart) {
          addLog("Starting the server...");
          try {
            await api("POST", `/api/servers/${enc(serverId)}/start`);
          } catch (err) {
            addLog(`Could not start it yet: ${err.message}`);
          }
        }
        toast("Server created! Open its Console tab to watch it start.", "ok");
        location.hash = `#/s/${enc(serverId)}/console`;
      } catch (err) {
        wiz.busy = false;
        addLog(`Stopped: ${err.message}`);
        body.append(
          h("div", { class: "notice bad stack" }, h("div", { text: err.message }), err.detail ? h("pre", { class: "mono small", text: String(err.detail) }) : null),
          h("div", {
            class: "row",
          }, h("button", { class: "btn", text: "Back to review", onclick: () => { wiz.key = "review"; draw(); } }))
        );
        backBtn.disabled = false;
        nextBtn.disabled = false;
      }
    }

    backBtn.addEventListener("click", () => {
      const keys = stepKeys();
      const index = keys.indexOf(wiz.key);
      if (index > 0) {
        wiz.key = keys[index - 1];
        draw();
      }
    });
    nextBtn.addEventListener("click", async () => {
      nextBtn.disabled = true;
      try {
        const problem = await validateStep(wiz.key);
        if (problem) {
          toast(problem, "bad");
          return;
        }
        if (wiz.key === "review") {
          await install();
          return;
        }
        const keys = stepKeys();
        const index = keys.indexOf(wiz.key);
        wiz.key = keys[index + 1];
        await draw();
      } catch (err) {
        toast(err.message, "bad");
      } finally {
        nextBtn.disabled = wiz.busy;
      }
    });

    queueMicrotask(draw);
    return h(
      "div",
      { class: "stack" },
      h(
        "div",
        { class: "page-head" },
        h("div", { class: "title" }, h("h1", { text: "Create a server" }), h("div", { class: "muted", text: "A guided setup. Nothing is installed until the last step." }))
      ),
      head,
      body,
      nav
    );
  }

  // ------------------------------------------------------------------ server page
  function buildHeader(server) {
    const dot = h("span", { class: "dot" });
    const badge = h("span", { class: "badge" });
    const players = h("span", { class: "muted small" });
    const address = h("code", { class: "mono" });
    const note = h("div", { class: "stack" });
    const startBtn = h("button", { class: "btn primary", text: "Start" });
    const stopBtn = h("button", { class: "btn", text: "Stop" });
    const restartBtn = h("button", { class: "btn", text: "Restart" });

    const act = async (button, action, doneText) => {
      await busy(button, async () => {
        try {
          await api("POST", `/api/servers/${enc2(server.id)}/${action}`);
          toast(doneText, "info");
        } catch (err) {
          toast(err.message, "bad");
        }
      });
    };
    startBtn.addEventListener("click", () => act(startBtn, "start", "Starting the server. The first start can take a minute."));
    stopBtn.addEventListener("click", () => act(stopBtn, "stop", "Stopping. The world is saved first."));
    restartBtn.addEventListener("click", () => act(restartBtn, "restart", "Restarting the server."));

    const copyBtn = h("button", { class: "btn ghost small", text: "Copy", onclick: () => copyText(address.textContent) });

    // The ngrok address changes whenever the tunnel restarts, so this row is refreshed on every poll.
    const outsideCode = h("code", { class: "mono" });
    const outsideCopy = h("button", { class: "btn ghost small", text: "Copy", onclick: () => copyText(outsideCode.textContent) });
    const outsideRow = h("div", { class: "row" }, h("span", { class: "muted small", text: "Friends outside your network (ngrok):" }), outsideCode, outsideCopy);

    const node = h(
      "div",
      { class: "stack" },
      h(
        "div",
        { class: "page-head" },
        h(
          "div",
          { class: "title" },
          h("h1", { text: server.name }),
          h("div", { class: "muted", text: `${server.loader_name} ${server.version}${server.loader_detail ? " · " + server.loader_detail : ""}` }),
          h("div", { class: "row" }, dot, badge, players)
        ),
        h("div", { class: "spacer" }),
        h("div", { class: "row" }, startBtn, stopBtn, restartBtn)
      ),
      h("div", { class: "row" }, h("span", { class: "muted small", text: "Address on this computer:" }), address, copyBtn),
      h("div", { class: "row" }, h("span", { class: "muted small", text: "Friends on your Wi-Fi / home network:" }), h("code", { class: "mono", text: server.lan_address || "not available (no network detected)" }), server.lan_address ? h("button", { class: "btn ghost small", text: "Copy", onclick: () => copyText(server.lan_address) }) : null),
      outsideRow,
      note
    );

    function apply(s) {
      const live = s.tunnel && s.tunnel.state === "online" && s.tunnel.join_address;
      outsideCode.textContent = live ? s.tunnel.join_address : "not on yet: see the Internet play tab";
      outsideCopy.classList.toggle("hidden", !live);
      dot.className = `dot ${s.status}`;
      const [label, kind] = STATUS_LABEL[s.status] || [s.status, ""];
      badge.className = `badge ${kind}`.trim();
      badge.textContent = label;
      const count = (s.players || []).length;
      players.textContent = s.running ? `${count} player(s) online` : "";
      address.textContent = s.local_address;
      const active = s.status === "starting" || s.status === "running";
      startBtn.disabled = active || s.status === "stopping";
      stopBtn.disabled = !active;
      restartBtn.disabled = !active;
      const show = s.last_error && (s.status === "crashed" || s.status === "stopped");
      note.replaceChildren(...(show ? [h("div", { class: "notice bad", text: s.last_error })] : []));
    }
    apply(server);
    return { node, apply };
  }

  function notFound() {
    return h(
      "div",
      { class: "empty" },
      h("h2", { text: "That server could not be found" }),
      h("p", { text: "It may have been deleted." }),
      h("a", { class: "btn", href: "#/", text: "Back to home" })
    );
  }

  async function viewServer(route, scope) {
    let server;
    try {
      server = (await api("GET", `/api/servers/${enc2(route.id)}`)).server;
    } catch (err) {
      if (err.status === 404) return notFound();
      throw err;
    }
    const header = buildHeader(server);
    const nav = h(
      "div",
      { class: "tabs" },
      TABS.map(([key, label]) =>
        h("a", {
          class: "tab" + (key === route.tab ? " active" : ""),
          href: `#/s/${enc2(server.id)}/${key}`,
          text: key === "mods" ? server.section : label,
        })
      )
    );

    scope.every(2000, async () => {
      try {
        const data = await api("GET", `/api/servers/${enc2(server.id)}`);
        if (!scope.isCurrent()) return;
        server = data.server;
        header.apply(server);
      } catch (err) {
        if (err.status === 404 && scope.isCurrent()) {
          toast("That server was deleted.", "warn");
          location.hash = "#/";
        }
      }
    });

    const tabScope = scope.child();
    const tabs = {
      console: tabConsole,
      players: tabPlayers,
      mods: tabMods,
      backups: tabBackups,
      internet: tabInternet,
      settings: tabSettings,
    };
    let content;
    try {
      content = await tabs[route.tab](server, tabScope);
    } catch (err) {
      content = errorBlock(err, () => render());
    }
    return h("div", { class: "stack" }, header.node, nav, content);
  }

  // ---- console
  function tabConsole(server, scope) {
    const id = enc2(server.id);
    const out = h("div", { class: "console", role: "log" });
    const input = h("input", {
      type: "text",
      placeholder: "Type a command, for example: say Hello friends",
      autocomplete: "off",
      maxlength: "2000",
      disabled: true,
    });
    const send = h("button", { class: "btn primary", text: "Send", type: "submit", disabled: true });
    const hint = h("div", { class: "muted small" });
    let since = 0;
    let first = true;

    function addLine(text) {
      let kind = "";
      if (text.startsWith("> ")) kind = "cmd";
      else if (/\/(ERROR|FATAL)\]|\bSevere\b|Exception/.test(text)) kind = "err";
      else if (/\/WARN\]|\bWARNING\b|\[CraftPanel\]/.test(text)) kind = "warn";
      out.append(h("div", { class: kind, text }));
    }

    async function pull() {
      const data = await api("GET", `/api/servers/${id}/console?since=${since}&limit=400`);
      if (!scope.isCurrent()) return;
      if (data.reset) out.replaceChildren();
      const atBottom = out.scrollHeight - out.scrollTop - out.clientHeight < 60;
      for (const line of data.lines) addLine(line.text);
      since = data.last_seq;
      while (out.childElementCount > 1500) out.firstElementChild.remove();
      if (first || atBottom) out.scrollTop = out.scrollHeight;
      first = false;
      input.disabled = !data.running;
      send.disabled = !data.running;
      hint.textContent = data.running ? "" : "Start the server to use the console.";
    }

    async function sendCommand(command) {
      const text = command.trim();
      if (!text) return;
      try {
        await api("POST", `/api/servers/${id}/command`, { command: text });
        input.value = "";
        await pull();
      } catch (err) {
        toast(err.message, "bad");
      }
    }

    const form = h(
      "form",
      {
        class: "console-input",
        onsubmit: (event) => {
          event.preventDefault();
          sendCommand(input.value);
        },
      },
      input,
      send
    );
    const quick = ["list", "save-all", "whitelist list", "help"].map((command) =>
      h("button", { class: "chip", type: "button", text: command, onclick: () => sendCommand(command) })
    );
    scope.every(1000, pull);
    pull().catch(() => {});
    return h(
      "div",
      { class: "card stack" },
      h("div", { class: "row" }, h("h2", { text: "Live console" }), h("div", { class: "spacer" }), h("span", { class: "muted small", text: "Live output, updated every second" })),
      out,
      form,
      hint,
      h("div", { class: "chip-row" }, quick)
    );
  }

  // ---- players: whitelist, banned players, banned IPs
  // The Players tab keeps itself in step with the server: it rebuilds only when something changed.
  async function tabPlayers(server, scope) {
    const holder = h("div");
    let lastKey = null;
    const build = async () => {
      const [data, fresh] = await Promise.all([
        api("GET", `/api/servers/${enc2(server.id)}/access`),
        api("GET", `/api/servers/${enc2(server.id)}`),
      ]);
      const key = JSON.stringify([data, fresh.server.players, fresh.server.status]);
      if (key === lastKey) return null;
      lastKey = key;
      return buildPlayers(server, data, fresh);
    };
    const first = await build();
    holder.replaceChildren(first);
    let pending = null;
    scope.every(3000, async () => {
      const node = await build();
      if (node) pending = node;
      // Rebuild only when the user is not typing or using a control inside this tab.
      if (pending && scope.isCurrent() && !holder.contains(document.activeElement)) {
        holder.replaceChildren(pending);
        pending = null;
      }
    });
    return holder;
  }

  function buildPlayers(server, data, fresh) {
    const id = enc2(server.id);
    const online = (fresh.server.players || []);
    const note = data.running
      ? h("div", { class: "notice info small", text: "The server is running, so changes take effect immediately." })
      : h("div", { class: "notice info small", text: "The server is stopped. Changes are saved and apply when it starts." });
    const onlineMode = data.online_mode;
    const reloadAfter = async (path, body, okText) => {
      try {
        await api("POST", `/api/servers/${id}${path}`, body);
        toast(okText, "ok");
      } catch (err) {
        toast(err.message, "bad");
      }
      render();
    };

    // whitelist
    const enabledBox = h("input", {
      type: "checkbox",
      checked: data.whitelist.enabled,
      onchange: (event) => reloadAfter("/access/whitelist", { action: event.target.checked ? "enable" : "disable" },
        event.target.checked ? "Whitelist is on." : "Whitelist is off."),
    });
    const wlName = h("input", { type: "text", placeholder: "Minecraft username", maxlength: "16", autocomplete: "off" });
    const wlAdd = h("button", {
      class: "btn primary",
      text: "Add to whitelist",
      onclick: () => {
        const name = wlName.value.trim();
        if (!name) return toast("Type a username first.", "bad");
        return busy(wlAdd, () => reloadAfter("/access/whitelist", { action: "add", name }, `${name} added to the whitelist.`));
      },
    });
    const wlRows = data.whitelist.entries.map((entry) =>
      h("div", { class: "item" },
        h("div", { class: "main-text" }, h("div", { class: "title", text: entry.name }),
          h("div", { class: "muted small mono", text: entry.uuid })),
        h("button", {
          class: "btn small danger",
          text: "Remove",
          onclick: () => reloadAfter("/access/whitelist", { action: "remove", name: entry.name }, `${entry.name} removed.`),
        })));

    // banned players
    const banName = h("input", { type: "text", placeholder: "Username", maxlength: "16", autocomplete: "off" });
    const banReason = h("input", { type: "text", placeholder: "Reason (optional)", maxlength: "200" });
    const banBtn = h("button", {
      class: "btn danger",
      text: "Ban player",
      onclick: () => {
        const name = banName.value.trim();
        if (!name) return toast("Type a username first.", "bad");
        return busy(banBtn, () => reloadAfter("/access/banned-players", { action: "ban", name, reason: banReason.value }, `${name} is banned.`));
      },
    });
    const banRows = data.banned_players.map((entry) =>
      h("div", { class: "item" },
        h("div", { class: "main-text" }, h("div", { class: "title", text: entry.name }),
          h("div", { class: "muted small", text: `${entry.reason || "No reason given"}${entry.created ? " · " + entry.created : ""}` })),
        h("button", {
          class: "btn small",
          text: "Unban",
          onclick: () => reloadAfter("/access/banned-players", { action: "pardon", name: entry.name }, `${entry.name} is unbanned.`),
        })));

    // banned IPs
    const ipInput = h("input", { type: "text", placeholder: "IP address, e.g. 203.0.113.5", autocomplete: "off" });
    const ipReason = h("input", { type: "text", placeholder: "Reason (optional)", maxlength: "200" });
    const ipBtn = h("button", {
      class: "btn danger",
      text: "Ban IP",
      onclick: () => {
        const ip = ipInput.value.trim();
        if (!ip) return toast("Type an IP address first.", "bad");
        return busy(ipBtn, () => reloadAfter("/access/banned-ips", { action: "ban", ip, reason: ipReason.value }, `${ip} is banned.`));
      },
    });
    const ipRows = data.banned_ips.map((entry) =>
      h("div", { class: "item" },
        h("div", { class: "main-text" }, h("div", { class: "title mono", text: entry.ip }),
          h("div", { class: "muted small", text: `${entry.reason || "No reason given"}${entry.created ? " · " + entry.created : ""}` })),
        h("button", {
          class: "btn small",
          text: "Unban",
          onclick: () => reloadAfter("/access/banned-ips", { action: "pardon", ip: entry.ip }, `${entry.ip} is unbanned.`),
        })));

    // online now
    const onlineRows = online.length
      ? online.map((name) =>
          h("div", { class: "item" },
            h("div", { class: "main-text", text: name }),
            data.whitelist.entries.some((e) => e.name.toLowerCase() === name.toLowerCase())
              ? h("span", { class: "badge ok", text: "whitelisted" })
              : h("button", {
                  class: "btn small",
                  text: "Whitelist",
                  onclick: () => reloadAfter("/access/whitelist", { action: "add", name }, `${name} added to the whitelist.`),
                }),
            h("button", {
              class: "btn small danger",
              text: "Ban",
              onclick: async () => {
                const ok = await confirmModal({ title: `Ban ${name}?`, message: "They will be kicked and cannot rejoin until unbanned.", confirmLabel: "Ban", danger: true });
                if (ok) reloadAfter("/access/banned-players", { action: "ban", name, reason: "" }, `${name} is banned.`);
              },
            })))
      : [h("div", { class: "muted small", text: data.running ? "Nobody is online right now." : "Start the server to see who is online." })];

    return h(
      "div",
      { class: "stack" },
      note,
      h("div", { class: "card stack" },
        h("div", { class: "row" }, h("h2", { text: "Online now" })),
        h("div", { class: "stack" }, onlineRows)),
      h("div", { class: "card stack" },
        h("div", { class: "row" },
          h("h2", { text: "Whitelist" }), h("div", { class: "spacer" }),
          h("label", { class: "check" }, enabledBox, h("span", { text: "Only whitelisted players may join" }))),
        h("p", { class: "muted small", text: onlineMode
          ? "Usernames are checked against Mojang's servers (online mode is on)."
          : "Online mode is off, so usernames are matched without a Mojang check." }),
        h("div", { class: "row" }, wlName, wlAdd),
        wlRows.length ? h("div", null, wlRows) : h("div", { class: "empty", text: "The whitelist is empty." })),
      h("div", { class: "card stack" },
        h("h2", { text: "Banned players (blacklist)" }),
        h("div", { class: "row" }, banName, banReason, banBtn),
        banRows.length ? h("div", null, banRows) : h("div", { class: "empty", text: "No banned players." })),
      h("div", { class: "card stack" },
        h("h2", { text: "Banned IP addresses" }),
        h("p", { class: "muted small", text: "Blocks every connection from that address, even for new accounts." }),
        h("div", { class: "row" }, ipInput, ipReason, ipBtn),
        ipRows.length ? h("div", null, ipRows) : h("div", { class: "empty", text: "No banned IP addresses." }))
    );
  }

  // ---- mod & modpack browser: shared by the Mods tab and the creation wizard
  const genreCache = {};
  const browserStates = {};
  function browserStateFor(key) {
    if (!browserStates[key]) browserStates[key] = {};
    return browserStates[key];
  }
  async function genreList(kind) {
    if (!genreCache[kind]) genreCache[kind] = (await api("GET", `/api/meta/categories?type=${enc(kind)}`)).categories;
    return genreCache[kind];
  }

  function sideBadge(hit) {
    if (hit.project_type === "modpack") return h("span", { class: "badge info", text: "modpack" });
    const side = hit.server_side || "unknown";
    const kind = side === "required" ? "ok" : side === "optional" ? "info" : "";
    return h("span", { class: `badge ${kind}`.trim(), text: `server: ${side}` });
  }

  // opts: { version, loader, section, canModpack, serverId (Mods tab) | null (wizard),
  //         actionFor(hit) -> {label, disabled, run(button)}, progress: element for modpack logs }
  // st: state object owned by the caller so filters survive redraws.
  function modBrowser(opts, st) {
    st = Object.assign({ kind: "mod", query: "", genres: [], serverOnly: true, anyVersion: false,
      sort: "", hits: [], total: 0, loadedFor: null }, st || {});
    const SORT_OPTIONS = [["", "Best match"], ["follows", "Most followed (popular)"], ["downloads", "Most downloads"],
      ["updated", "Recently updated"], ["newest", "Newest"]];
    const sortSelect = h("select", { style: "max-width:260px", title: "Modrinth has no star ratings; followers are the closest measure.",
      onchange: () => { st.sort = sortSelect.value; search(); } },
      SORT_OPTIONS.map(([value, label]) => h("option", { value, selected: st.sort === value, text: label })));
    sortSelect.value = st.sort;
    const sectionLower = String(opts.section || "Mods").toLowerCase();
    const results = h("div", { class: "stack" });
    const genreBox = h("div", { class: "chip-row" });
    const more = h("button", { class: "btn ghost small", text: "Show more", onclick: () => loadMore() });
    const input = h("input", { type: "text", value: st.query, maxlength: "120",
      placeholder: st.kind === "modpack" ? "Search modpacks" : `Search ${sectionLower}`,
      onkeydown: (event) => { if (event.key === "Enter") { st.query = input.value.trim(); search(); } } });
    const serverBox = h("input", { type: "checkbox", checked: st.serverOnly,
      onchange: () => { st.serverOnly = serverBox.checked; search(); } });
    const versionBox = h("input", { type: "checkbox", checked: !st.anyVersion,
      onchange: () => { st.anyVersion = !versionBox.checked; search(); } });
    const tabs = h("div", { class: "tabs", style: "margin:0;border-bottom:none" });
    const kindBtn = (kind, label) => h("button", { class: "tab" + (st.kind === kind ? " active" : ""), type: "button",
      style: "background:none;border:none;cursor:pointer", text: label,
      onclick: async () => {
        if (st.kind === kind) return;
        st.kind = kind; st.genres = []; st.hits = []; st.offset = 0;
        input.placeholder = kind === "modpack" ? "Search modpacks" : `Search ${sectionLower}`;
        paintGenres();
        await search();
        paintTabs();
      } });
    function paintTabs() {
      tabs.replaceChildren(kindBtn("mod", opts.section || "Mods"), ...(opts.canModpack ? [kindBtn("modpack", "Modpacks")] : []));
    }
    paintTabs();

    async function paintGenres() {
      try {
        const list = await genreList(st.kind);
        genreBox.replaceChildren(...list.map((name) => h("button", {
          type: "button", class: "chip" + (st.genres.includes(name) ? " active" : ""), text: name,
          onclick: () => {
            st.genres = st.genres.includes(name) ? st.genres.filter((g) => g !== name) : [...st.genres, name];
            paintGenres();
            search();
          } })));
      } catch (err) {
        genreBox.replaceChildren(h("span", { class: "muted small", text: "Genres could not be loaded right now." }));
      }
    }

    function url(offset) {
      const q = new URLSearchParams({ q: st.query, kind: st.kind, limit: "12", offset: String(offset),
        categories: st.genres.join(","), server_only: st.serverOnly ? "1" : "0", any_version: st.anyVersion ? "1" : "0",
        sort: st.sort || "" });
      if (opts.serverId) return `/api/servers/${enc(opts.serverId)}/mods/search?${q}`;
      return `/api/meta/modrinth/search?${q}&version=${enc(opts.version)}&loader=${enc(opts.loader)}`;
    }

    function row(hit) {
      const action = opts.actionFor(hit);
      const button = h("button", { class: "btn small", text: action.label, disabled: !!action.disabled,
        onclick: () => action.run(button) });
      const author = hit.author ? ` · by ${hit.author}` : "";
      return h("div", { class: "item" }, iconOf(hit),
        h("div", { class: "main-text" },
          h("div", { class: "title", text: hit.title }),
          h("div", { class: "muted small", text: truncate(hit.description, 150) }),
          h("div", { class: "row small" }, sideBadge(hit),
            h("span", { class: "muted small", text: `${Number(hit.downloads || 0).toLocaleString()} downloads${author}` }))),
        button);
    }

    async function fetchPage(offset) {
      const data = await api("GET", url(offset));
      return data;
    }

    async function search() {
      st.offset = 0;
      results.replaceChildren(h("div", { class: "muted", text: "Searching Modrinth..." }));
      try {
        const data = await fetchPage(0);
        st.hits = data.hits;
        st.total = data.total_hits;
        st.offset = data.hits.length;
        renderHits(data);
      } catch (err) {
        results.replaceChildren(h("div", { class: "notice bad", text: err.message }));
      }
    }

    async function loadMore() {
      more.disabled = true;
      try {
        const data = await fetchPage(st.offset);
        st.hits = st.hits.concat(data.hits);
        st.offset += data.hits.length;
        renderHits(Object.assign({}, data, { hits: st.hits }));
      } catch (err) {
        toast(err.message, "bad");
      } finally {
        more.disabled = false;
      }
    }

    function renderHits(data) {
      const list = data.hits.length ? data.hits.map(row) : [h("div", { class: "muted", text: st.kind === "modpack"
        ? "No modpacks match. Try fewer genres or turn off the server-side filter." : "No matches. Try other words or fewer filters." })];
      const shown = data.hits.length;
      results.replaceChildren(...list,
        shown && shown < (data.total_hits || 0) ? h("div", { class: "row" }, more) : null,
        h("div", { class: "muted small", text: `${data.total_hits || 0} result(s)` }));
    }

    // Search button and filter changes
    const searchBtn = h("button", { class: "btn", text: "Search", onclick: () => { st.query = input.value.trim(); search(); } });
    const filters = h("div", { class: "stack" },
      h("div", { class: "small muted", text: "Genres (any of the selected):" }),
      genreBox,
      h("div", { class: "row" },
        h("label", { class: "check" }, serverBox, h("span", { text: "Server side only (hides client-only mods)" })),
        h("label", { class: "check" }, versionBox, h("span", { text: `Only for Minecraft ${opts.version || "this server"}` }))));

    paintGenres();
    if (st.loadedFor !== (opts.serverId || opts.version)) {
      st.loadedFor = opts.serverId || opts.version;
      search();
    } else if (st.hits.length) {
      renderHits({ hits: st.hits, total_hits: st.total });
    } else {
      search();
    }
    const node = h("div", { class: "stack" }, tabs, h("div", { class: "row" }, input, searchBtn, h("span", { class: "muted small", text: "Sort:" }), sortSelect), filters, results,
      opts.progress || null);
    // genre and kind lists refresh when the kind changes (paintGenres is also called from kindBtn via search)
    return node;
  }

  async function installModpackFor(serverId, hit, log) {
    const ok = await confirmModal({
      title: `Install ${hit.title}?`,
      message: "Only the files this server needs are installed: client-only mods, shader packs and options are skipped. Your current mods are backed up first. The server must be stopped.",
      confirmLabel: "Install modpack",
    });
    if (!ok) return null;
    const started = await api("POST", `/api/servers/${enc(serverId)}/modpack/install`, { project_id: hit.project_id });
    return watchJob(started.job, log);
  }

  async function watchJob(job, log) {
    let since = 0;
    let current = job;
    const add = (text) => {
      if (!log) return;
      log.append(h("div", { text }));
      log.scrollTop = log.scrollHeight;
    };
    const take = (lines) => { for (const line of lines) { add(line.text); since = Math.max(since, line.seq); } };
    take(current.lines);
    while (current.status === "running") {
      await sleep(1500);
      current = (await api("GET", `/api/jobs/${enc(current.id)}?since=${since}`)).job;
      take(current.lines);
    }
    return current;
  }

  // ---- mod updates: check compatibility, fix what can be fixed, update with a backup
  function updatesCard(server, editable, modsData) {
    const id = enc2(server.id);
    const body = h("div", { class: "stack" });
    const note = h("p", { class: "muted small", text: "Checks every mod against Modrinth for newer versions, your Minecraft version and loader, and the other mods it needs. A backup is made before any change." });
    let last = null;

    const issueRow = (item, issue) => {
      const buttons = [];
      if (issue.fix === "install_dependency" && issue.project_id) {
        buttons.push(h("button", { class: "btn small", text: `Install ${issue.title}`, disabled: !editable, onclick: () => fixIt(
          { kind: "install_dependency", project_id: issue.project_id }, `Installing ${issue.title}...`) }));
      } else if (issue.fix === "upgrade_java") {
        buttons.push(h("button", { class: "btn small", text: `Use Java ${issue.major}`, disabled: !editable, onclick: async () => {
          const ok = await confirmModal({ title: `Use Java ${issue.major} for this server?`, message: `The server will use Java ${issue.major}. If it is not installed yet, CraftPanel downloads it (about 200 MB, once). Your mods are not changed.`, confirmLabel: "Use Java" });
          if (ok) fixIt({ kind: "upgrade_java", major: issue.major }, `Preparing Java ${issue.major}...`);
        } }));
      } else if (issue.fix === "upgrade_loader") {
        buttons.push(h("button", { class: "btn small", text: "Upgrade loader", disabled: !editable, onclick: async () => {
          const ok = await confirmModal({ title: "Upgrade the Fabric loader?", message: "The server launch file is replaced with the newest Fabric loader for this Minecraft version. A backup of the mods is made first.", confirmLabel: "Upgrade" });
          if (ok) fixIt({ kind: "upgrade_loader" }, "Upgrading the loader...");
        } }));
      }
      return h("div", { class: "notice warn small row", style: "justify-content:space-between" },
        h("span", { text: issue.message }), ...buttons);
    };

    const paint = (report) => {
      last = report;
      const sum = report.summary || {};
      const updatable = report.items.filter((i) => i.status === "update" && !i.issues.length);
      const parts = [];
      if (!report.items.length) {
        parts.push(h("div", { class: "empty", text: "No mods to check yet." }));
      } else {
        parts.push(h("div", { class: "row" },
          h("span", { class: "badge ok", text: `${sum.up_to_date || 0} up to date` }),
          h("span", { class: `badge ${sum.updates ? "info" : ""}`.trim(), text: `${sum.updates || 0} update(s)` }),
          h("span", { class: `badge ${sum.problems ? "warn" : ""}`.trim(), text: `${sum.problems || 0} problem(s)` }),
          sum.unknown ? h("span", { class: "badge", text: `${sum.unknown} not on Modrinth` }) : null));
        parts.push(h("table", { class: "table" },
          h("thead", null, h("tr", null, h("th", { text: "Mod" }), h("th", { text: "Version" }), h("th", { text: "Status" }))),
          h("tbody", null, report.items.map((item) => {
            const badgeText = { up_to_date: "Up to date", update: "Update available", no_version: "No version for this setup", unknown: "Not on Modrinth", custom: "Not checked" }[item.status] || item.status;
            const kind = item.status === "update" ? "info" : item.status === "up_to_date" ? "ok" : item.status === "no_version" ? "warn" : "";
            return h("tr", null,
              h("td", null, h("div", { text: item.title || item.filename }), h("div", { class: "muted small mono", text: item.filename })),
              h("td", { class: "small" }, item.status === "update" ? `${item.current_version} → ${item.latest_version}` : (item.current_version || "-")),
              h("td", null, h("span", { class: `badge ${kind}`.trim(), text: badgeText })));
          }))));
        const issues = report.items.flatMap((item) => item.issues.map((issue) => ({ item, issue })));
        if (issues.length) {
          parts.push(h("div", { class: "stack" }, h("h3", { text: "Problems" }),
            issues.map(({ item, issue }) => h("div", { class: "stack" },
              h("div", { class: "small", text: `${item.title || item.filename}:` }), issueRow(item, issue)))));
        }
      }
      parts.push(h("div", { class: "row" },
        h("button", { class: "btn primary", text: updatable.length ? `Update ${updatable.length} compatible mod(s)` : "Nothing to update",
          disabled: !editable || !updatable.length, onclick: async () => {
            const ok = await confirmModal({ title: "Update mods?", message: `${updatable.length} mod(s) will be replaced with their newest compatible versions. The current mods are backed up first (Backups tab).`, confirmLabel: "Update" });
            if (ok) runUpdate();
          } })));
      if (report.checked_at) parts.push(h("div", { class: "muted small", text: `Checked ${fmtDate(report.checked_at)}` }));
      body.replaceChildren(...parts);
    };

    async function check() {
      body.replaceChildren(h("div", { class: "muted", text: "Checking Modrinth... this takes a few seconds." }));
      try {
        paint(await api("GET", `/api/servers/${id}/mods/check`));
      } catch (err) {
        body.replaceChildren(h("div", { class: "notice bad", text: err.message }), h("button", { class: "btn", text: "Try again", onclick: check }));
      }
    }
    async function fixIt(payload, text) {
      toast(text, "info");
      try {
        const result = await api("POST", `/api/servers/${id}/mods/fix`, payload);
        toast(result.message || "Fixed.", "ok");
        if (result.backup) toast(`Backup saved: ${result.backup}`, "info");
        for (const w of result.warnings || []) toast(w, "warn");
        check();
      } catch (err) { toast(err.message, "bad"); }
    }
    async function runUpdate() {
      toast("Backing up and updating...", "info");
      try {
        const result = await api("POST", `/api/servers/${id}/mods/update`, {});
        toast(`Updated ${result.updated.length} mod(s). Backup: ${result.backup || "none needed"}`, "ok");
        for (const e of result.errors) toast(`${e.filename}: ${e.error}`, "bad");
        render();
      } catch (err) { toast(err.message, "bad"); }
    }

    const checkBtn = h("button", { class: "btn", text: "Check for updates", onclick: () => busy(checkBtn, check) });
    queueMicrotask(() => { if (modsData.entries.length) check(); });
    return h("div", { class: "card stack" },
      h("div", { class: "row" }, h("h2", { text: "Mod updates & compatibility" }), h("div", { class: "spacer" }), checkBtn),
      note, body);
  }

  // ---- mods & plugins
  async function tabMods(server, scope) {
    const id = enc2(server.id);
    const data = await api("GET", `/api/servers/${id}/mods`);
    if (!data.supported) {
      return h("div", {
        class: "notice info",
        text: "Vanilla servers run the official game and cannot load mods or plugins. To use mods, create a new server with Fabric, NeoForge or Forge (or Paper / Purpur for plugins).",
      });
    }
    const editable = data.can_edit;
    const reload = () => render();

    async function uploadFiles(files) {
      for (const file of Array.from(files)) {
        if (file.size > state.boot.max_upload_mb * MB) {
          toast(`${file.name} is larger than the ${state.boot.max_upload_mb} MB limit.`, "bad");
          continue;
        }
        try {
          await request(`/api/servers/${id}/mods/upload?filename=${enc(file.name)}`, {
            method: "PUT",
            headers: { "Content-Type": "application/octet-stream" },
            body: file,
            cache: "no-store",
          });
          toast(`Uploaded ${file.name}`, "ok");
        } catch (err) {
          toast(err.message, "bad");
        }
      }
      reload();
    }

    const picker = h("input", {
      type: "file",
      accept: ".jar",
      multiple: true,
      class: "hidden",
      onchange: (event) => {
        if (event.target.files && event.target.files.length) uploadFiles(event.target.files);
      },
    });

    const modRow = (entry) => {
      const toggle = h("input", {
        type: "checkbox",
        checked: entry.enabled,
        disabled: !editable,
        title: "Enabled",
        onchange: async (event) => {
          try {
            await api("POST", `/api/servers/${id}/mods/toggle`, { filename: entry.filename });
          } catch (err) {
            toast(err.message, "bad");
          }
          event.target.checked = entry.enabled;
          reload();
        },
      });
      const details = [
        entry.source === "modrinth" ? `From Modrinth${entry.version_number ? " " + entry.version_number : ""}` : "Uploaded",
        entry.size_human,
        entry.enabled ? null : "disabled",
      ].filter(Boolean);
      const remove = h("button", {
        class: "btn small danger",
        text: "Remove",
        disabled: !editable,
        onclick: async () => {
          const ok = await confirmModal({
            title: "Remove this file?",
            message: `${entry.filename} will be deleted from the server.`,
            confirmLabel: "Remove",
            danger: true,
          });
          if (!ok) return;
          try {
            await api("POST", `/api/servers/${id}/mods/delete`, { filename: entry.filename });
            toast("Removed.", "ok");
          } catch (err) {
            toast(err.message, "bad");
          }
          reload();
        },
      });
      return h(
        "div",
        { class: "item" },
        toggle,
        h(
          "div",
          { class: "main-text" },
          h("div", { class: "title", text: entry.title || entry.base_filename }),
          h("div", { class: "muted small", text: details.join(" · ") })
        ),
        remove
      );
    };

    const installed = h(
      "div",
      { class: "card" },
      h("h2", { text: `Installed ${data.section.toLowerCase()} (${data.entries.length})` }),
      data.entries.length
        ? data.entries.map(modRow)
        : h("div", { class: "empty", text: `Nothing installed yet. Upload a .jar file or search Modrinth below.` })
    );

    const uploadCard = h(
      "div",
      { class: "card stack" },
      h("h2", { text: "Upload your own .jar" }),
      h("p", {
        class: "muted small",
        text: `Use the .jar file from the author (max ${state.boot.max_upload_mb} MB). It must match Minecraft ${server.version} and ${server.loader_name}.`,
      }),
      h("div", { class: "row" }, h("button", { class: "btn primary", text: "Choose .jar files", disabled: !editable, onclick: () => picker.click() }), picker),
      editable ? null : h("div", { class: "notice warn", text: "Stop the server to add, remove or change mods and plugins." })
    );

    const installedIds = new Set(data.entries.map((entry) => entry.project_id).filter(Boolean));
    const progress = h("div", { class: "progress-log", style: "margin-top:.5rem" });
    const browserState = browserStateFor(server.id);
    const browser = modBrowser({
      version: server.version, loader: server.loader, section: server.section, canModpack: true, serverId: server.id,
      progress,
      actionFor: (hit) => {
        if (hit.project_type === "modpack") {
          const reinstall = !!(server.modpack && server.modpack.project_id === hit.project_id);
          return { label: reinstall ? "Reinstall modpack" : "Install modpack", disabled: !editable,
            run: async (button) => busy(button, async () => {
              progress.replaceChildren();
              try {
                const job = await installModpackFor(server.id, hit, progress);
                if (!job) return;
                if (job.status === "error") toast(job.error || "The modpack could not be installed.", "bad");
                else toast("Modpack installed.", "ok");
                const summary = job.summary;
                if (summary) for (const w of summary.warnings || []) toast(w, "warn");
              } catch (err) { toast(err.message, "bad"); }
              render();
            }) };
        }
        return { label: installedIds.has(hit.project_id) ? "Installed" : "Install",
          disabled: !editable || installedIds.has(hit.project_id),
          run: async (button) => {
            await busy(button, async () => {
              try {
                const result = await api("POST", `/api/servers/${id}/mods/install`, { project_id: hit.project_id, include_dependencies: true });
                toast(`Installed ${hit.title}${result.installed.length > 1 ? ` with ${result.installed.length - 1} dependency(ies)` : ""}.`, "ok");
                for (const warning of result.warnings) toast(warning, "warn");
              } catch (err) { toast(err.message, "bad"); }
            });
            reload();
          } };
      },
    }, browserState);
    const searchCard = h("div", { class: "card stack" },
      h("h2", { text: `Find ${server.section.toLowerCase()} and modpacks on Modrinth` }),
      h("p", { class: "muted small", text: "Server side only and this Minecraft version are on by default, so you only see things that work on this server." }),
      browser);
    const repairs = (server.auto_repairs || []).filter((entry) => entry.action === "disabled");
    const repairNotice = repairs.length
      ? h("div", { class: "notice warn stack" },
          h("div", { text: `CraftPanel turned off ${repairs.length} mod(s) that stopped the server from starting:` }),
          h("div", { class: "small", text: repairs.map((entry) => `${entry.file || entry.mod_id}: ${entry.reason}`).join(" · ") }),
          h("div", { class: "muted small", text: "They are kept as .disabled files. Enable one again from its toggle only if its problem is fixed." }))
      : null;
    return h("div", { class: "stack" }, repairNotice, updatesCard(server, editable, data), uploadCard, installed, searchCard);
  }

  // ---- backups
  async function tabBackups(server, scope) {
    void scope;
    const id = enc2(server.id);
    const data = await api("GET", `/api/servers/${id}/backups`);
    const running = !["stopped", "crashed"].includes(server.status);
    const createBtn = h("button", {
      class: "btn primary",
      text: "Create backup now",
      disabled: running,
      onclick: () =>
        busy(createBtn, async () => {
          try {
            await api("POST", `/api/servers/${id}/backups`);
            toast("Backup created.", "ok");
          } catch (err) {
            toast(err.message, "bad");
          }
          render();
        }),
    });
    const rows = data.backups.map((backup) =>
      h(
        "tr",
        null,
        h("td", { class: "mono small", text: backup.filename }),
        h("td", { text: backup.size_human }),
        h("td", { text: fmtDate(backup.created_at) }),
        h(
          "td",
          { class: "actions" },
          h("a", { class: "btn small", href: `/api/servers/${id}/backups/${enc(backup.filename)}`, download: backup.filename, text: "Download" }),
          " ",
          h("button", {
            class: "btn small danger",
            text: "Delete",
            onclick: async () => {
              const ok = await confirmModal({
                title: "Delete this backup?",
                message: `${backup.filename} will be permanently deleted.`,
                confirmLabel: "Delete",
                danger: true,
              });
              if (!ok) return;
              try {
                await api("DELETE", `/api/servers/${id}/backups/${enc(backup.filename)}`);
                toast("Backup deleted.", "ok");
              } catch (err) {
                toast(err.message, "bad");
              }
              render();
            },
          })
        )
      )
    );
    return h(
      "div",
      { class: "stack" },
      h(
        "div",
        { class: "card stack" },
        h("div", { class: "row" }, h("h2", { text: "World backups" }), h("div", { class: "spacer" }), createBtn),
        running ? h("div", { class: "notice warn", text: "Stop the server first so the world files are not changing during the backup." }) : null,
        h("p", { class: "muted small", text: "A backup is a zip of the world folder plus server.properties. Download it to keep it safe off this computer." }),
        data.backups.length
          ? h(
              "table",
              { class: "table" },
              h("thead", null, h("tr", null, h("th", { text: "File" }), h("th", { text: "Size" }), h("th", { text: "Created" }), h("th", { text: "" }))),
              h("tbody", null, rows)
            )
          : h("div", { class: "empty", text: "No backups yet." })
      )
    );
  }

  // ---- internet play with ngrok: install -> token -> start -> friends join at the address
  function codeBlock(text) {
    return h("div", { class: "row", style: "align-items:stretch;gap:.4rem" },
      h("pre", { class: "console mono small", style: "margin:0;flex:1;height:auto;padding:.5rem .7rem;white-space:pre-wrap", text }),
      h("button", { class: "btn ghost small", text: "Copy", onclick: () => copyText(text) }));
  }

  async function tabInternet(server, scope) {
    const id = enc2(server.id);
    const ng = await api("GET", "/api/ngrok");
    const boot = await refreshBoot();
    const port = server.port;
    const command = `ngrok tcp ${port}`;

    // ---- step 1: install
    const installBody = h("div", { class: "stack" });
    if (ng.installed) {
      installBody.append(h("div", { class: "notice ok", text: `ngrok is installed${ng.version ? " (" + ng.version + ")" : ""}.` }));
    } else {
      const downloadBtn = h("button", { class: "btn", text: "Download ngrok for me (no admin rights)", onclick: () => busy(downloadBtn, async () => {
        try {
          await api("POST", "/api/ngrok/download");
          toast("Downloading ngrok...", "info");
          const wait = async () => {
            const fresh = await api("GET", "/api/ngrok");
            if (fresh.installed) { toast("ngrok is ready.", "ok"); render(); return; }
            setTimeout(wait, 2000);
          };
          setTimeout(wait, 2000);
        } catch (err) { toast(err.message, "bad"); }
      }) });
      installBody.append(
        h("div", { class: "notice warn", text: "ngrok is not installed yet. Install it once, then press Check again." }),
        ...Object.values(ng.steps).map((group) => h("div", { class: "stack" },
          h("h3", { text: group.title }),
          group.commands.map((line) => codeBlock(line)))),
        h("div", { class: "row" },
          h("a", { href: ng.download_url, target: "_blank", rel: "noopener", text: "ngrok download page" }),
          h("button", { class: "btn primary", text: "Check again", onclick: () => render() }),
          downloadBtn));
    }
    const stepInstall = h("div", { class: "card stack" },
      h("h2", { text: "1. Install ngrok" }), installBody);

    // ---- step 2: account and token
    const tokenInput = h("input", { type: "password", placeholder: "Paste your ngrok authtoken", autocomplete: "off" });
    const saveToken = h("button", { class: "btn primary", text: "Save token", onclick: () => busy(saveToken, async () => {
      try {
        await api("POST", "/api/tunnel/token", { token: tokenInput.value });
        toast("Token saved on this computer.", "ok");
        render();
      } catch (err) { toast(err.message, "bad"); }
    }) });
    const removeToken = h("button", { class: "btn danger small", text: "Remove token", onclick: async () => {
      const ok = await confirmModal({ title: "Remove the ngrok token?", message: "Internet play stops working until you add a token again.", confirmLabel: "Remove", danger: true });
      if (!ok) return;
      try { await api("DELETE", "/api/tunnel/token"); render(); } catch (err) { toast(err.message, "bad"); }
    } });
    const stepAccount = h("div", { class: "card stack" },
      h("h2", { text: "2. Account and token" }),
      boot.ngrok.configured
        ? h("div", { class: "row" }, h("span", { class: "badge ok", text: "Authtoken saved on this computer" }), removeToken)
        : h("div", { class: "stack" },
            h("ol", { class: "steps-list" },
              h("li", null, "Sign up (free) at ", h("a", { href: boot.ngrok.token_url, target: "_blank", rel: "noopener", text: "ngrok" }), " and copy your authtoken."),
              h("li", null, "Minecraft needs a TCP tunnel. ngrok only allows TCP on the free plan after a payment method is added to the account. ngrok says the card is not charged: ", h("a", { href: "https://dashboard.ngrok.com/settings#id-verification", target: "_blank", rel: "noopener", text: "add it here" }), ".")),
            h("div", { class: "row" }, tokenInput, saveToken)));

    // ---- step 3: run the tunnel
    const badge = h("span", { class: "badge" });
    const addressBox = h("div", { class: "stack" });
    const errorBox = h("div", { class: "stack" });
    const logPre = h("pre", { class: "console small mono", style: "height:200px", text: "No log yet." });
    const logBox = h("details", null, h("summary", { class: "muted small", text: "ngrok agent log (for troubleshooting)" }), logPre);
    const startBtn = h("button", { class: "btn primary", text: "Turn on internet play", onclick: () => busy(startBtn, async () => {
      try {
        await api("POST", `/api/servers/${id}/tunnel/start`);
        toast("Starting the ngrok tunnel...", "info");
      } catch (err) { toast(err.message, "bad"); }
    }) });
    const stopBtn = h("button", { class: "btn danger", text: "Turn off internet play", onclick: () => busy(stopBtn, async () => {
      try {
        await api("POST", `/api/servers/${id}/tunnel/stop`);
        toast("Internet play is off.", "ok");
      } catch (err) { toast(err.message, "bad"); }
    }) });
    const paint = (tunnel, serverStatus) => {
      const map = { online: ["Online", "ok"], starting: ["Connecting...", "warn"], stopping: ["Stopping...", "warn"], failed: ["Failed", "bad"], stopped: ["Off", ""] };
      const [label, kind] = map[tunnel.state] || [tunnel.state, ""];
      badge.className = `badge ${kind}`.trim();
      badge.textContent = label;
      const active = tunnel.state === "online" || tunnel.state === "starting";
      startBtn.classList.toggle("hidden", active);
      stopBtn.classList.toggle("hidden", !active);
      startBtn.disabled = serverStatus !== "running" || !ng.installed || !boot.ngrok.configured;
      addressBox.replaceChildren(...(tunnel.state === "online" && tunnel.join_address
        ? [
            h("div", { class: "notice ok stack" },
              h("div", null, "Friends join at:"),
              h("div", { class: "row" }, h("code", { class: "mono big", text: tunnel.join_address }),
                h("button", { class: "btn small", text: "Copy", onclick: () => copyText(tunnel.join_address) })),
              h("div", { class: "muted small", text: "Friends: Multiplayer > Add Server > paste this address. On the free plan it changes each time you turn internet play on." })),
          ]
        : []));
      errorBox.replaceChildren(...(tunnel.error ? [h("div", { class: "notice bad", text: tunnel.error })] : []));
      // The log box is built once and only its text changes, so an open dropdown stays open.
      logPre.textContent = tunnel.log && tunnel.log.length ? tunnel.log.join("\n") : "No log yet.";
      const hints = [];
      if (serverStatus !== "running" && !active) hints.push("Start the server first.");
      if (!ng.installed) hints.push("Install ngrok (step 1).");
      if (!boot.ngrok.configured) hints.push("Save your authtoken (step 2).");
      hint.textContent = hints.join(" ");
    };
    const hint = h("div", { class: "muted small" });
    paint(server.tunnel, server.status);
    scope.every(2000, async () => {
      const fresh = await api("GET", `/api/servers/${id}`);
      if (scope.isCurrent()) paint(fresh.server.tunnel, fresh.server.status);
    });
    const stepRun = h("div", { class: "card stack" },
      h("div", { class: "row" }, h("h2", { text: "3. Turn on internet play" }), h("div", { class: "spacer" }), badge),
      h("p", { class: "muted small", text: "This runs the same command you would type in a terminal:" }),
      codeBlock(command),
      addressBox,
      errorBox,
      h("div", { class: "row" }, startBtn, stopBtn),
      logBox,
      hint);

    const net = await api("GET", "/api/network");
    const stepDirect = h("div", { class: "card stack" },
      h("h2", { text: "Direct connection (no tunnel)" }),
      net.public_ip
        ? h("div", { class: "row" }, h("code", { class: "mono", text: `${net.public_ip}:${port}` }),
            h("button", { class: "btn small", text: "Copy", onclick: () => copyText(`${net.public_ip}:${port}`) }))
        : h("div", { class: "muted small", text: "Could not look up your public IP right now." }),
      h("p", { class: "muted small", text: `Works only if your router forwards TCP port ${port} to this computer. Friends who can reach that address join without ngrok. The address changes if your provider changes your IP.` }));

    return h("div", { class: "stack" }, stepInstall, stepAccount, stepRun, stepDirect,
      h("div", { class: "notice info small", text: "Only TCP works for Minecraft, so the command is `ngrok tcp <port>` (not `ngrok http`). Keep CraftPanel open while friends play." }));
  }

  // ---- server.properties editor: one control per setting, generated from the server's schema
  let propertySchemaCache = null;
  async function propertySchema() {
    if (!propertySchemaCache) propertySchemaCache = (await api("GET", "/api/meta/properties")).settings;
    return propertySchemaCache;
  }

  // Edits `values` in place. Returns {node, read, apply, clearDirty}. apply() refreshes the controls
  // from the server, skipping anything the user is editing right now.
  function propertyForm(items, values, opts = {}) {
    const refs = {};
    const dirty = new Set();
    const write = (key, value) => {
      values[key] = value;
      dirty.add(key);
    };
    const groups = {};
    for (const item of items) (groups[item.group] = groups[item.group] || []).push(item);
    const node = h("div", { class: "stack" }, Object.entries(groups).map(([group, list]) =>
      h("div", { class: "card" }, h("h3", { text: group }), h("div", { class: "stack" }, list.map((item) => {
        const locked = !!(opts.worldExists && item.new_world_only);
        const current = values[item.key] !== undefined ? values[item.key] : item.default;
        let input;
        if (item.kind === "bool") {
          input = h("input", { type: "checkbox", checked: current === true, disabled: locked,
            onchange: () => write(item.key, input.checked) });
        } else if (item.kind === "int") {
          input = h("input", { type: "number", min: String(item.min), max: String(item.max), value: String(current),
            style: "max-width:160px", disabled: locked,
            oninput: () => { const v = Number(input.value); if (Number.isInteger(v)) write(item.key, v); } });
        } else if (item.kind === "enum") {
          input = h("select", { disabled: locked, onchange: () => write(item.key, input.value) },
            item.choices.map((choice) => h("option", { value: choice, selected: String(current) === choice }, choice)));
          input.value = String(current);
        } else {
          input = h("input", { type: "text", value: String(current), maxlength: String(item.max || 200), disabled: locked,
            oninput: () => write(item.key, input.value) });
        }
        refs[item.key] = input;
        const control = item.kind === "bool"
          ? h("label", { class: "check" }, input, h("span", { text: item.label }))
          : h("div", { class: "row", style: "justify-content:space-between" }, h("span", { text: item.label }), input);
        const note = item.description + (item.restart ? " Needs a restart." : "") + (locked ? " Locked: a world already exists." : "");
        return h("div", { class: "stack" }, control, h("span", { class: "hint", text: note }));
      }))))
    );
    return {
      node,
      read() {
        const out = {};
        for (const item of items) if (values[item.key] !== undefined) out[item.key] = values[item.key];
        return out;
      },
      apply(fresh, force) {
        for (const item of items) {
          const value = fresh[item.key];
          if (value === undefined || (!force && dirty.has(item.key))) continue;
          // Never change a control the user is working in (setting a select's value closes it).
          if (!force && refs[item.key] && document.activeElement === refs[item.key]) continue;
          values[item.key] = value;
          const input = refs[item.key];
          if (!input) continue;
          if (item.kind === "bool") input.checked = value === true;
          else input.value = String(value);
        }
      },
      clearDirty() {
        dirty.clear();
      },
    };
  }

  // ---- settings & game rules: always read from the server (live when running, world file when stopped)
  const SOURCE_LABEL = {
    server: ["live from server", "ok"],
    world: ["from world file", "info"],
    pending: ["pending: applies on next start", "warn"],
    default: ["default", ""],
    checking: ["checking the server...", "info"],
    unsupported: ["not in this Minecraft version", "bad"],
  };

  async function tabSettings(server, scope) {
    const id = enc2(server.id);
    const boot = state.boot;
    const ruleList = await gameRules();
    let view = await api("GET", `/api/servers/${id}/settings`);
    const maxRam = Math.max(512, boot.max_ram_mb, server.ram_mb);

    // Panel-only values (not stored in the server's files).
    const nameInput = h("input", { type: "text", value: server.name, maxlength: "48" });
    const ramRange = h("input", { type: "range", min: "512", max: String(maxRam), step: "128", value: String(server.ram_mb) });
    const ramNumber = h("input", { type: "number", min: "512", max: String(maxRam), step: "128", value: String(server.ram_mb) });
    ramRange.addEventListener("input", () => { ramNumber.value = ramRange.value; });
    ramNumber.addEventListener("input", () => { ramRange.value = ramNumber.value; });
    const javaInput = h("input", { type: "text", value: server.java_override || "", placeholder: "Leave empty for automatic Java" });

    // Server settings read from server.properties; `dirty` marks fields the user is editing.
    const dirty = new Set();
    const fields = {
      motd: h("input", { type: "text", maxlength: "120", oninput: () => dirty.add("motd") }),
      max_players: h("input", { type: "number", min: "1", max: "10000", oninput: () => dirty.add("max_players") }),
      port: h("input", { type: "number", min: "1024", max: "65535", oninput: () => dirty.add("port") }),
      online_mode: h("input", { type: "checkbox", onchange: () => dirty.add("online_mode") }),
    };
    const ruleInputs = {};
    const ruleBadges = {};
    const ruleNodes = ruleList.map((rule) => {
      const box = rule.type === "bool" ? h("input", { type: "checkbox", onchange: () => dirty.add(`rule:${rule.id}`) }) : null;
      const number = rule.type === "int" ? h("input", { type: "number", min: "0", max: "2147483647", style: "max-width:140px",
        oninput: () => dirty.add(`rule:${rule.id}`) }) : null;
      const badge = h("span", { class: "badge" });
      ruleInputs[rule.id] = box || number;
      ruleBadges[rule.id] = badge;
      const control = box
        ? h("label", { class: "check" }, box, h("span", { text: rule.label }))
        : h("div", { class: "row", style: "justify-content:space-between" }, h("span", { text: rule.label }), number);
      return { group: rule.group, node: h("div", { class: "row", style: "justify-content:space-between;align-items:flex-start" }, control, badge) };
    });
    const groups = {};
    for (const item of ruleNodes) (groups[item.group] = groups[item.group] || []).push(item.node);

    const note = h("div", { class: "notice info small" });
    const checkedAt = h("span", { class: "muted small" });
    const paintSource = (ruleId, info) => {
      const [label, kind] = SOURCE_LABEL[info.source] || [info.source, ""];
      ruleBadges[ruleId].className = `badge ${kind}`.trim();
      ruleBadges[ruleId].textContent = label;
    };
    const applyView = (fresh, force) => {
      view = fresh;
      note.textContent = fresh.running
        ? "The server is running. Values are read live from it, so changes made in the console or in the world appear here within a few seconds."
        : "The server is stopped. Values come from the world file. Changes you save here apply on the next start.";
      checkedAt.textContent = `Checked ${new Date(fresh.checked_at * 1000).toLocaleTimeString()}`;
      const busyWith = (el) => !force && document.activeElement === el;
      for (const key of ["motd", "max_players", "port"]) {
        if ((force || !dirty.has(key)) && !busyWith(fields[key])) fields[key].value = String(fresh[key]);
      }
      if ((force || !dirty.has("online_mode")) && !busyWith(fields.online_mode)) fields.online_mode.checked = fresh.online_mode;
      for (const rule of ruleList) {
        const info = fresh.gamerules[rule.id];
        if (!info) continue;
        const input = ruleInputs[rule.id];
        input.disabled = info.source === "unsupported";
        if ((force || !dirty.has(`rule:${rule.id}`)) && !busyWith(input)) {
          if (rule.type === "bool") input.checked = info.value === true;
          else input.value = String(info.value);
        }
        paintSource(rule.id, info);
      }
    };
    applyView(view, true);
    dirty.clear();

    let propData = await api("GET", `/api/servers/${id}/properties`);
    const propValues = Object.assign({}, propData.values);
    const propForm = propertyForm(propData.items, propValues, { worldExists: propData.world_exists });

    const save = h("button", { class: "btn primary", text: "Save changes" });
    save.addEventListener("click", () =>
      busy(save, async () => {
        const gamerules = {};
        for (const rule of ruleList) {
          const input = ruleInputs[rule.id];
          gamerules[rule.id] = rule.type === "bool" ? input.checked : Number(input.value);
        }
        const payload = {
          name: nameInput.value,
          motd: fields.motd.value,
          max_players: Number(fields.max_players.value),
          online_mode: fields.online_mode.checked,
          port: Number(fields.port.value),
          ram_mb: Number(ramNumber.value),
          java_override: javaInput.value.trim() || null,
          gamerules,
        };
        try {
          const result = await api("PATCH", `/api/servers/${id}`, payload);
          const propResult = await api("PATCH", `/api/servers/${id}/properties`, { values: propForm.read() });
          if (!result.changed.length && !propResult.changed.length) toast("Nothing changed.", "info");
          else toast(`Saved ${result.changed.length + propResult.changed.length} change(s).`, "ok");
          if (propResult.applied_now && propResult.applied_now.length) toast("Difficulty changed on the running server.", "ok");
          if (propResult.restart_required) toast("Restart the server to apply the gameplay changes.", "warn");
          propForm.clearDirty();
          if (result.applied_now && result.applied_now.length) toast("Game rules applied to the running server.", "ok");
          if (result.restart_required) toast("Restart the server to apply these changes.", "warn");
          dirty.clear();
          applyView(await api("GET", `/api/servers/${id}/settings`), true);
        } catch (err) {
          toast(err.message, "bad");
        }
      })
    );

    // Keep the form in step with the server.
    scope.every(4000, async () => {
      const fresh = await api("GET", `/api/servers/${id}/settings`);
      const freshProps = await api("GET", `/api/servers/${id}/properties`);
      if (!scope.isCurrent()) return;
      applyView(fresh, false);
      propForm.apply(freshProps.values, false);
    });

    const delInput = h("input", { type: "text", placeholder: server.name, autocomplete: "off" });
    const delBtn = h("button", { class: "btn danger", text: "Delete this server", disabled: true });
    delInput.addEventListener("input", () => {
      delBtn.disabled = delInput.value.trim() !== server.name;
    });
    delBtn.addEventListener("click", () =>
      busy(delBtn, async () => {
        try {
          await api("POST", `/api/servers/${id}/delete`, { confirm: server.name });
          toast("Server deleted.", "ok");
          location.hash = "#/";
        } catch (err) {
          toast(err.message, "bad");
        }
      })
    );

    return h(
      "div",
      { class: "stack" },
      h("div", { class: "card stack" },
        h("div", { class: "row" }, h("h2", { text: "Server settings" }), h("div", { class: "spacer" }), checkedAt),
        note,
        h("div", { class: "form-grid" },
          field("Name", nameInput),
          field("Max players", fields.max_players),
          field("MOTD", fields.motd, "Shown under the server name in the Minecraft server list.", true),
          field("Memory", h("div", { class: "stack" }, h("div", { class: "row" }, ramRange, ramNumber, h("span", { class: "muted", text: "MB" }))), "Applies on the next start.", true),
          field("Port", fields.port, "Stop the server before changing the port."),
          h("div", { class: "field" }, h("label", { class: "check" }, fields.online_mode, h("span", { text: "Online mode (genuine accounts only)" }))),
          field("Java path (advanced)", javaInput, "Leave empty unless you need a specific Java installation.", true))),
      h("div", { class: "card stack" },
        h("h2", { text: "Gameplay & world" }),
        h("p", { class: "muted small", text: propData.running ? "Changes are saved to server.properties. Difficulty applies immediately; most others need a restart." : "Changes are saved to server.properties and used on the next start." }),
        propForm.node),
      h("div", { class: "card stack" },
        h("h2", { text: "Game rules" }),
        h("p", { class: "muted small", text: "These are the world's own game rules. Changing them here updates the server; changing them in the console or the world shows up here." }),
        Object.entries(groups).map(([group, nodes]) => h("div", { class: "card" }, h("h3", { text: group }), h("div", { class: "stack" }, nodes)))),
      h("div", { class: "row" }, save),
      h("div", { class: "card" },
        h("h2", { text: "Details" }),
        h("dl", { class: "kv" },
          h("dt", { text: "Folder" }), h("dd", { class: "mono small", text: server.server_dir }),
          h("dt", { text: "Java in use" }), h("dd", { class: "mono small", text: server.java_path || "Starts when you start the server" }),
          h("dt", { text: "Created" }), h("dd", { text: fmtDate(server.created_at) }),
          h("dt", { text: "Software" }), h("dd", { text: `${server.loader_name} ${server.loader_version || ""}`.trim() }))),
      h("div", { class: "card stack", style: "border-color:rgba(248,113,113,0.45)" },
        h("h2", { text: "Delete server" }),
        h("p", { class: "muted small", text: "This removes the server, its world, mods and backups from this computer. If it is running it will be stopped first. Type the server name to confirm." }),
        h("div", { class: "row" }, delInput, delBtn))
    );
  }

  // ------------------------------------------------------------------ polling & start
  function startPolling() {
    const tick = async () => {
      let delay = 2500;
      if (state.authShown) {
        setTimeout(tick, delay);
        return;
      }
      try {
        const data = await api("GET", "/api/servers");
        state.servers = data.servers;
        const key = JSON.stringify(data.servers.map((s) => [s.id, s.name, s.status, s.version, s.tunnel && s.tunnel.state]));
        if (key !== state.serversKey) {
          state.serversKey = key;
          renderSidebar();
        }
      } catch (_err) {
        delay = 1500;
      }
      setTimeout(tick, delay);
    };
    setTimeout(tick, 2500);
  }

  async function init2() {
    if (!location.hash) history.replaceState(null, "", "#/");
    try {
      await refreshBoot();
    } catch (_err) {
      /* the banner explains the problem; render() below shows a retry button */
    }
    render();
  }

  async function init() {
    window.addEventListener("hashchange", () => render());
    startPolling();
    let status = null;
    try {
      status = await api("GET", "/api/auth/status");
    } catch (_err) {
      status = { logged_in: true };
    }
    if (status && !status.logged_in) {
      showLogin();
      return;
    }
    await init2();
  }

  init();
})();
