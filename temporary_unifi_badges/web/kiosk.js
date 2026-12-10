class BadgeKiosk {
  constructor(root) {
    this.root = root;
    this.inactivity = 120;
    this.activeScan = null;
    for (const event of ["pointerdown", "keydown"]) {
      window.addEventListener(event, () => this.idle(), {passive:true});
    }
    window.addEventListener("online", () => { if (!this.activeScan) this.boot(); });
  }

  async api(path, body, timeout = 20000) {
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), timeout);
    try {
      const response = await fetch("./api/" + path, {
        method: body ? "POST" : "GET",
        headers: body ? {"Content-Type":"application/json",
          ...(this.settings?.csrf ? {"X-Kiosk-CSRF":this.settings.csrf} : {})} : undefined,
        body: body ? JSON.stringify(body) : undefined,
        signal: abort.signal,
      });
      const raw = await response.text();
      let data;
      if (raw.trim()) {
        try { data = JSON.parse(raw); } catch { /* Proxy or server may return HTML. */ }
      }
      if (!response.ok) {
        const message = typeof data?.message === "string" ? data.message :
          "Kiosk request failed (HTTP " + response.status + "). Reload the kiosk and check the add-on log.";
        throw Object.assign(new Error(message), {status:response.status});
      }
      if (!data || typeof data !== "object" || Array.isArray(data)) {
        throw new Error("Kiosk returned " + (raw.trim() ? "an invalid" : "an empty") +
          " response (HTTP " + response.status + "). Check badge status and the add-on log.");
      }
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  idle() {
    clearTimeout(this.idleTimer);
    this.idleTimer = setTimeout(() => { if (!this.activeScan) this.home(); }, this.inactivity * 1000);
  }

  async boot() {
    try {
      this.settings = await this.api("settings");
      this.inactivity = this.settings.inactivity;
      this.home();
    } catch (error) {
      if (error.status === 401) {
        this.pair();
      } else {
        const main = this.screen("Kiosk unavailable");
        this.button(main, "Retry", () => this.boot());
        setTimeout(() => { if (main.isConnected) this.boot(); }, 5000);
      }
    }
  }

  pair() {
    const main = this.screen("Pair this tablet");
    const label = this.text(main, "label", "4-digit pairing PIN");
    const input = document.createElement("input");
    input.type = "password";
    input.inputMode = "numeric";
    input.maxLength = 4;
    input.autocomplete = "off";
    input.addEventListener("input", () => { input.value = input.value.replace(/[^0-9]/g, "").slice(0, 4); });
    label.append(input);
    const status = this.text(main, "p", "");
    status.setAttribute("role", "status");
    const submit = this.button(main, "Pair", async () => {
      if (!/^[0-9]{4}$/.test(input.value)) {
        status.textContent = "Enter a 4-digit PIN.";
        return;
      }
      submit.disabled = true;
      try {
        await this.api("pair", {pin:input.value});
        input.value = "";
        this.boot();
      } catch (error) {
        status.textContent = error.status ? error.message : "Connection lost. Try again.";
        submit.disabled = false;
      }
    });
  }

  screen(title, kind) {
    const main = document.createElement("main");
    if (kind === "contractor") main.classList.add("contractor-flow");
    const logo = document.createElement("img");
    logo.className = "brand";
    logo.alt = "Technetics Group";
    logo.src = "./assets/technetics-logo-original.png";
    this.root.replaceChildren(main, logo);
    if (title) this.text(main, "h1", title);
    return main;
  }

  text(parent, tag, value) {
    const node = document.createElement(tag);
    node.textContent = value;
    parent.append(node);
    return node;
  }

  button(parent, text, action) {
    const node = this.text(parent, "button", text);
    node.type = "button";
    node.onclick = action;
    return node;
  }


  home() {
    this.idle();
    const main = this.screen();
    main.className = "home-screen";
    const buttons = this.text(main, "div", "");
    buttons.className = "grid home";
    for (const [label, kind] of [["Visitor", "visitor"], ["Contractor", "contractor"]]) {
      const button = this.button(buttons, label, () => this.badges(label, kind));
      button.className = kind;
      const icon = document.createElement("span");
      icon.className = "badge-icon";
      icon.setAttribute("aria-hidden", "true");
      button.prepend(icon);
    }
  }

  async badges(label, kind) {
    const main = this.screen("Choose a " + label.toLowerCase() + " badge", kind);
    const status = this.text(main, "p", "Loading badges…");
    status.setAttribute("role", "status");
    const buttons = this.text(main, "div", "");
    buttons.className = "badge-grid";
    const footer = this.text(main, "footer", "");
    this.button(footer, "Back", () => this.home());
    let displayed;
    const refresh = async () => {
      if (!main.isConnected) return;
      let nextRefresh = 8000;
      try {
        const {badges, today, refreshing} = await this.api("badges/" + kind);
        if (!main.isConnected) return;
        const unknown = badges.some(badge => !badge.pending && !badge.duplicate &&
          !["ACTIVE", "DEACTIVATED"].includes(badge.status));
        const checking = refreshing && (unknown || !badges.length);
        if (checking) nextRefresh = 2000;
        status.textContent = checking ? "Checking badge status…" :
          !badges.length ? "No badges available yet." : unknown ? "Some badge statuses are unavailable." : "";
        const snapshot = JSON.stringify([today, badges, checking]);
        if (displayed !== snapshot) {
          displayed = snapshot;
          buttons.replaceChildren();
          for (const badge of badges) {
            const [text, style] = badge.duplicate ? ["Duplicate", "pending"] : badge.pending
              ? ["Pending deactivation", "pending"] : badge.status === "ACTIVE"
              ? ["Active", "active"] : badge.status === "DEACTIVATED" ? ["Inactive", "inactive"]
              : [checking ? "Checking…" : "Unknown", "unknown"];
            const button = this.button(buttons, badge.name.split(/\s+/).pop(),
              () => this.calendar(label, kind, badge, today));
            button.className = style;
            button.disabled = checking && style === "unknown";
            this.text(button, "small", text);
          }
        }
      } catch (error) {
        if (!main.isConnected) return;
        if (error.status === 401) return this.pair();
        status.textContent = "Could not refresh badge statuses. Retrying…";
      }
      setTimeout(refresh, nextRefresh);
    };
    await refresh();
  }

  calendar(label, kind, badge, today) {
    const main = this.screen(badge.name, kind);
    const active = badge.status === "ACTIVE";
    const back = () => this.badges(label, kind);
    const returnToCalendar = () => this.calendar(label, kind, badge, today);
    if (!this.settings.can_manage) {
      const canTest = this.settings.reader_check && badge.name === this.settings.pilot_badge;
      this.text(main, "p", canTest
        ? "Pilot setup: scan your employee badge to check the reader. Issuance is paused."
        : "Badge changes are paused here.");
      const actions = this.text(main, "footer", "");
      if (canTest) {
        this.button(actions, "Test reader",
          () => this.scan("reader_check", kind, badge, null, returnToCalendar));
      }
      this.button(actions, "Back", back);
      return;
    }
    if (badge.pending || badge.duplicate || !["ACTIVE", "DEACTIVATED"].includes(badge.status)) {
      this.text(main, "p", badge.pending ? "Deactivation pending." :
        badge.duplicate ? "Duplicate badge number." : "Badge status unavailable.");
      this.button(main, "Back", back);
      return;
    }
    if (active) this.text(main, "p", badge.last_day
      ? "Active through " + badge.last_day + "." : "Active · No expiration set.");
    const month = this.text(main, "div", "");
    month.className = "month";
    const prev = this.button(month, "‹", () => move(-1));
    prev.setAttribute("aria-label", "Previous month");
    const heading = this.text(month, "strong", "");
    const next = this.button(month, "›", () => move(1));
    next.setAttribute("aria-label", "Next month");
    const grid = this.text(main, "div", "");
    grid.className = "days";
    const field = this.text(main, "label", "Last valid day");
    const input = document.createElement("input");
    input.type = "date";
    input.min = today;
    input.value = badge.last_day && badge.last_day >= today ? badge.last_day : today;
    input.required = true;
    field.append(input);
    const actions = this.text(main, "footer", "");
    this.button(actions, "Back", back);
    this.button(actions, active ? "Update expiration" : "Activate", () => {
      if (input.reportValidity()) this.scan(active ? "extend" : "activate", kind, badge, input.value, returnToCalendar);
    });
    if (active) this.button(actions, "Deactivate now",
      () => this.scan("deactivate", kind, badge, null, returnToCalendar));

    let shown = new Date(input.value.slice(0, 7) + "-01T12:00:00");
    function move(offset) {
      shown.setMonth(shown.getMonth() + offset);
      draw();
    }
    const draw = () => {
      heading.textContent = shown.toLocaleDateString(undefined, {month:"long", year:"numeric"});
      prev.disabled = shown.getFullYear() * 12 + shown.getMonth() <=
        Number(today.slice(0,4)) * 12 + Number(today.slice(5,7)) - 1;
      grid.replaceChildren();
      for (const name of ["Sun","Mon","Tue","Wed","Thu","Fri","Sat"]) this.text(grid, "span", name);
      for (let i = 0; i < shown.getDay(); i++) this.text(grid, "span", "");
      const year = shown.getFullYear(), monthNumber = shown.getMonth() + 1;
      const days = new Date(year, monthNumber, 0).getDate();
      for (let day = 1; day <= days; day++) {
        const iso = [year, String(monthNumber).padStart(2,"0"), String(day).padStart(2,"0")].join("-");
        const button = this.button(grid, String(day), () => { input.value = iso; draw(); });
        button.disabled = iso < today;
        button.setAttribute("aria-pressed", String(iso === input.value));
        button.setAttribute("aria-label", iso);
      }
    };
    input.onchange = () => {
      if (input.validity.valid) shown = new Date(input.value.slice(0, 7) + "-01T12:00:00");
      draw();
    };
    draw();
  }

  async scan(action, kind, badge, lastDay, back, activationToken) {
    if (this.activeScan) return;
    const marker = {};
    this.activeScan = marker;
    const retry = () => this.scan(action, kind, badge, lastDay, back, activationToken);
    const verifying = action === "verify";
    const main = this.screen(verifying ? badge.name : "Badge authorization", kind);
    const prompt = this.text(main, "p", "Preparing reader…");
    prompt.setAttribute("role", "status");
    try {
      let tx = await this.api("transaction", {action, kind, id:badge.id, last_day:lastDay, activation_token:activationToken});
      const path = "transaction/" + tx.token;
      // Access publishes scan timestamps at whole-second precision on some versions.
      await new Promise(resolve => setTimeout(resolve, tx.prompt_delay_ms));
      if (!verifying) main.querySelector("h1").textContent = "Scan Your Employee Badge";
      if (verifying) {
        prompt.textContent = "Scan Badge to Test";
      } else if (action === "reader_check") {
        prompt.textContent = "Reader test only. Badge access stays as it is.";
      } else {
        prompt.replaceChildren();
        this.text(prompt, "span", badge.name).className = "scan-badge-name";
      }
      if (tx.state === "waiting") main.classList.add("awaiting-scan");
      const actions = this.text(main, "footer", "");
      const cancel = this.button(actions, "Cancel", async () => {
        cancel.disabled = true;
        try {
          const cancelled = await this.api(path + "/cancel", {});
          if (this.activeScan === marker && cancelled.state === "failed") {
            this.activeScan = null;
            back();
          }
        } catch {
          cancel.disabled = false;
        }
      });
      let bypass;
      if (["activate", "deactivate"].includes(action) && this.settings.test_bypass) {
        bypass = this.button(actions, "Bypass for test", async () => {
          bypass.disabled = true;
          try {
            await this.api(path + "/test-bypass", {});
          } catch (error) {
            if (main.isConnected) {
              prompt.textContent = error.message || "Test bypass could not be started.";
              bypass.disabled = false;
            }
          }
        });
        bypass.className = "test-bypass";
      }
      while (this.activeScan === marker && ["waiting","processing"].includes(tx.state)) {
        if (tx.state === "processing") {
          main.classList.remove("awaiting-scan");
          prompt.textContent = tx.scan_received ? "Badge detected · validating…" : "Checking UniFi…";
          cancel.disabled = true;
          if (bypass) bypass.disabled = true;
        }
        tx = await this.api(path + "?state=" + tx.state);
      }
      if (this.activeScan !== marker) return;
      this.activeScan = null;
      if (tx.state === "denied") {
        this.result(kind, "Authorization failed", tx.message, [["Retry", retry], ["Back", back]], true);
        return;
      }
      if (tx.state !== "success") throw new Error(tx.message);
      const labels = {activate:"Badge Activated", extend:"Expiration Updated",
        deactivate:"Badge Deactivated", verify:"Badge Verified",
        reader_check:"The reader recognized your NFC scan."};
      this.result(kind, tx.name, labels[action], action === "activate"
        ? [["Test", () => this.scan("verify", kind, badge, null, activated, tx.token)],
           ["Done", () => this.home()]]
        : [["Done", () => this.home()]]);
      const kiosk = this;
      function activated() {
        kiosk.result(kind, tx.name, labels.activate, [
          ["Test", () => kiosk.scan("verify", kind, badge, null, activated, tx.token)],
          ["Done", () => kiosk.home()],
        ]);
      }
    } catch (error) {
      if (this.activeScan && this.activeScan !== marker) return;
      this.activeScan = null;
      const detail = error instanceof TypeError || error.name === "AbortError"
        ? "Connection lost. Check badge status." : error.message;
      this.result(kind, action === "reader_check" ? "Reader test" : badge.name,
        detail || "Could not confirm.", verifying || action === "reader_check"
        ? [["Retry", retry], ["Back", back]] : [["Back", back], ["Done", () => this.home()]], true);
    }
  }

  result(kind, name, label, buttons, failed = false) {
    const main = this.screen("", kind);
    main.classList.add("result");
    const mark = this.text(main, "p", failed ? "×" : "✓");
    mark.className = failed ? "mark failed" : "mark";
    mark.setAttribute("aria-hidden", "true");
    this.text(main, "h1", name);
    const status = this.text(main, "p", label);
    status.setAttribute("role", "status");
    if (label === "Badge Activated" || label === "Badge Deactivated") {
      status.className = "confirmation-label";
    }
    const actions = this.text(main, "footer", "");
    for (const [text, action] of buttons) this.button(actions, text, action);
    this.idle();
  }
}

new BadgeKiosk(document.querySelector("#kiosk")).boot();
