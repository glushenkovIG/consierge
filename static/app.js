(() => {
  "use strict";

  document.documentElement.classList.add("js");

  const state = {
    user: null,
    events: [],
    connectedProviders: new Set(),
    pendingAction: null,
    latestBriefing: null,
    thinkingTimer: null,
    anonymousId: null,
  };

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  const publicSite = $("#public-site");
  const appShell = $("#app-shell");
  const authDialog = $("#auth-dialog");
  const authMessage = $("#auth-message");
  const policyDialog = $("#policy-dialog");
  const toastRegion = $("#toast-region");

  function safeJson(response) {
    return response.json().catch(() => ({}));
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (options.body && !(options.body instanceof FormData)) {
      headers.set("Content-Type", "application/json");
    }

    const response = await fetch(`api/${path.replace(/^\/+/, "")}`, {
      credentials: "same-origin",
      ...options,
      headers,
    });
    const data = await safeJson(response);

    if (!response.ok) {
      const error = new Error(
        data.message || data.error || (response.status === 401 ? "Please sign in to continue." : "We could not complete that request.")
      );
      error.status = response.status;
      error.data = data;
      throw error;
    }
    return data;
  }

  function setBusy(button, busy, busyLabel = "Please wait…") {
    if (!button) return;
    if (busy) {
      button.dataset.originalLabel = button.querySelector("span")?.textContent || button.textContent;
      button.disabled = true;
      const label = button.querySelector("span");
      if (label) label.textContent = busyLabel;
      else button.textContent = busyLabel;
    } else {
      button.disabled = false;
      const label = button.querySelector("span");
      if (label && button.dataset.originalLabel) label.textContent = button.dataset.originalLabel;
      else if (button.dataset.originalLabel) button.textContent = button.dataset.originalLabel;
      delete button.dataset.originalLabel;
    }
  }

  function toast(message, type = "success", duration = 5200) {
    const item = document.createElement("div");
    item.className = `toast${type === "error" ? " toast-error" : ""}`;
    item.setAttribute("role", type === "error" ? "alert" : "status");

    const icon = document.createElement("span");
    icon.className = "toast-icon";
    icon.textContent = type === "error" ? "!" : "C";
    const copy = document.createElement("p");
    copy.textContent = message;
    const close = document.createElement("button");
    close.type = "button";
    close.setAttribute("aria-label", "Dismiss notification");
    close.textContent = "×";
    close.addEventListener("click", () => item.remove());
    item.append(icon, copy, close);
    toastRegion.append(item);

    window.setTimeout(() => {
      item.style.opacity = "0";
      item.style.transform = "translateY(8px)";
      window.setTimeout(() => item.remove(), 250);
    }, duration);
  }

  function track(event, details = {}) {
    const allowed = new Set(["page_view", "cta_clicked", "pricing_viewed", "proof_viewed"]);
    const trackedEvent = allowed.has(event) ? event : "cta_clicked";
    const trackedDetails = trackedEvent === event ? details : { action: event, ...details };
    return api("track", {
      method: "POST",
      body: JSON.stringify({ event: trackedEvent, details: trackedDetails, anonymous_id: state.anonymousId }),
    }).catch(() => {});
  }

  function extractUser(data) {
    if (!data) return null;
    if (data.user && typeof data.user === "object") return data.user;
    if (data.me && typeof data.me === "object") return data.me;
    if (data.email || data.name || data.id) return data;
    return null;
  }

  function userProviders(user) {
    const providers = new Set();
    const raw = user?.connections || user?.integrations || user?.providers || user?.connected_providers || [];
    if (Array.isArray(raw)) {
      raw.forEach((entry) => {
        const provider = typeof entry === "string" ? entry : entry?.provider || entry?.name;
        if (provider) providers.add(String(provider).toLowerCase());
      });
    } else if (raw && typeof raw === "object") {
      Object.entries(raw).forEach(([provider, value]) => {
        if (value === true || value?.connected || value?.status === "connected") providers.add(provider.toLowerCase());
      });
    }
    if (user?.google_connected) providers.add("google");
    if (user?.microsoft_connected) providers.add("microsoft");
    return providers;
  }

  function showPublic() {
    publicSite.hidden = false;
    appShell.hidden = true;
    document.body.classList.remove("account-view");
  }

  function showApp(user, { scrollTop = true } = {}) {
    state.user = user || state.user || {};
    state.connectedProviders = userProviders(state.user);
    publicSite.hidden = true;
    appShell.hidden = false;
    document.body.classList.add("account-view");
    populateUser();
    updateConnections();
    updateSetupProgress();
    if (scrollTop) window.scrollTo({ top: 0, behavior: "instant" });
    loadEvents();
    loadCalls();
    loadMetrics();
    loadLatestBriefing();
  }

  function populateUser() {
    const name = state.user?.name || state.user?.full_name || "Member";
    const email = state.user?.email || "";
    const firstName = name.trim().split(/\s+/)[0] || "there";
    const initial = firstName.charAt(0).toUpperCase() || "C";
    $$('[data-user-name]').forEach((el) => { el.textContent = name; });
    $$('[data-user-first-name]').forEach((el) => { el.textContent = firstName; });
    $$('[data-user-email]').forEach((el) => { el.textContent = email; });
    $$('[data-user-initial]').forEach((el) => { el.textContent = initial; });
    const hour = new Date().getHours();
    $("#day-part").textContent = hour < 12 ? "morning" : hour < 18 ? "afternoon" : "evening";
    if (state.user?.phone && !$("#call-phone").value) $("#call-phone").value = state.user.phone;
    $("#admin-link").hidden = !state.user?.is_admin;
    updateCallPanel();
  }

  function openAuth(mode = "register", pendingAction = null) {
    state.pendingAction = pendingAction;
    setAuthMode(mode);
    authMessage.hidden = true;
    if (!authDialog.open) authDialog.showModal();
    document.body.classList.add("modal-open");
    window.setTimeout(() => {
      const field = mode === "login" ? $("#login-email") : $("#register-name");
      field?.focus();
    }, 50);
  }

  function closeAuth() {
    if (authDialog.open) authDialog.close();
    document.body.classList.remove("modal-open");
    authMessage.hidden = true;
  }

  function setAuthMode(mode) {
    const register = mode !== "login";
    $("#register-tab").setAttribute("aria-selected", String(register));
    $("#login-tab").setAttribute("aria-selected", String(!register));
    $("#register-panel").hidden = !register;
    $("#login-panel").hidden = register;
    $("#auth-eyebrow").textContent = register ? "Private membership" : "Welcome back";
    $("#auth-title").textContent = register ? "Begin with an account." : "Return to your private desk.";
    $("#auth-subtitle").textContent = register
      ? "Your private desk and first situational briefing are moments away."
      : "Sign in to continue your Consierge relationship.";
    authMessage.hidden = true;
  }

  function showAuthError(error) {
    authMessage.textContent = error?.message || "We could not complete that request.";
    authMessage.hidden = false;
  }

  async function handleAuthSuccess(data, kind) {
    const user = extractUser(data);
    if (!user) {
      try {
        const me = await api("me");
        state.user = extractUser(me);
      } catch {
        state.user = null;
      }
    } else {
      state.user = user;
    }

    if (!state.user) throw new Error("Your account was accepted, but the session could not be opened. Please sign in.");
    const pending = state.pendingAction;
    state.pendingAction = null;
    closeAuth();
    showApp(state.user);
    toast(kind === "register" ? "Your private Consierge desk is ready." : "Welcome back to Consierge.");
    track(kind === "register" ? "account_created_client" : "signed_in_client");
    if (pending === "checkout") window.setTimeout(startCheckout, 250);
  }

  async function submitAuth(form, endpoint) {
    const button = $("button[type='submit']", form);
    const formData = new FormData(form);
    const body = Object.fromEntries(formData.entries());
    delete body.consent;
    setBusy(button, true, endpoint === "register" ? "Creating account…" : "Signing in…");
    authMessage.hidden = true;
    try {
      const data = await api(endpoint, { method: "POST", body: JSON.stringify(body) });
      form.reset();
      await handleAuthSuccess(data, endpoint);
    } catch (error) {
      showAuthError(error);
    } finally {
      setBusy(button, false);
    }
  }

  function updateConnections() {
    ["google", "microsoft"].forEach((provider) => {
      const card = $(`[data-provider="${provider}"]`);
      const status = $(`[data-connection-state="${provider}"]`);
      const connected = state.connectedProviders.has(provider);
      card?.classList.toggle("connected", connected);
      if (status) status.textContent = connected ? "Connected" : "Connect";
      if (card) card.setAttribute("aria-label", connected ? `${provider} connected` : `Connect ${provider}`);
    });
  }

  function markProviderConnected(provider) {
    if (!provider) return;
    state.connectedProviders.add(provider.toLowerCase());
    updateConnections();
    updateSetupProgress();
  }

  async function connectProvider(provider, button) {
    if (state.connectedProviders.has(provider)) {
      toast(`${provider === "google" ? "Google" : "Microsoft"} is already connected.`);
      return;
    }
    const status = $(`[data-connection-state="${provider}"]`);
    const originalStatus = status?.textContent;
    button.disabled = true;
    if (status) status.textContent = "Opening…";
    track("connection_started", { provider });
    try {
      const data = await api("connect", {
        method: "POST",
        body: JSON.stringify({ provider }),
      });
      const redirect = data.redirect_url || data.url;
      if (redirect) {
        window.location.assign(redirect);
        return;
      }
      if (data.connected || data.status === "connected") {
        markProviderConnected(provider);
        toast(`${provider === "google" ? "Google" : "Microsoft"} is connected.`);
      } else {
        toast(data.message || "The secure connection flow is being prepared. Please try again shortly.", "error");
      }
    } catch (error) {
      toast(error.message, "error", 7000);
    } finally {
      button.disabled = false;
      if (status && !state.connectedProviders.has(provider)) status.textContent = originalStatus || "Connect";
    }
  }

  function updateSetupProgress() {
    const hasConnection = state.connectedProviders.size > 0;
    const hasBriefing = Boolean(state.latestBriefing) || state.events.some((event) => {
      const type = String(event.type || event.event || event.name || "").toLowerCase();
      return type.includes("brief");
    });
    const progress = 1 + Number(hasConnection) + Number(hasBriefing);
    $("#setup-progress-label").textContent = `${progress} of 3`;
    $("#setup-progress-bar").style.width = `${(progress / 3) * 100}%`;
    const steps = $$(".setup-step");
    if (steps[1]) steps[1].classList.toggle("complete", hasConnection);
    if (steps[2]) steps[2].classList.toggle("complete", hasBriefing);
    if (progress === 3) {
      $("#onboarding-title").textContent = "Your private desk is ready.";
    }
  }

  function startThinking() {
    const steps = [
      "Understanding your request",
      "Checking current conditions",
      "Separating signals from assumptions",
      "Preparing the clearest next move",
    ];
    let index = 0;
    $("#thinking-step").textContent = steps[0];
    state.thinkingTimer = window.setInterval(() => {
      index = (index + 1) % steps.length;
      $("#thinking-step").textContent = steps[index];
    }, 1450);
  }

  function stopThinking() {
    if (state.thinkingTimer) window.clearInterval(state.thinkingTimer);
    state.thinkingTimer = null;
  }

  function formatDate(value) {
    if (!value) return "Just now";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat(undefined, {
      day: "numeric",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
    }).format(date);
  }

  function renderBriefing(briefing) {
    state.latestBriefing = briefing;
    $("#brief-result-text").textContent = briefing.text || briefing.brief || briefing.summary || "Your briefing is ready.";
    $("#brief-time").textContent = formatDate(briefing.created_at || briefing.createdAt);
    $("#brief-id").textContent = briefing.id ? `Record ${String(briefing.id).slice(0, 12)}` : "Recorded";
    const weather = $("#brief-weather");
    const weatherText = typeof briefing.weather === "string"
      ? briefing.weather
      : briefing.weather?.summary || briefing.weather?.condition || (
        briefing.weather?.available
          ? `${briefing.weather.location || "Live conditions"} · ${briefing.weather.temperature_c}°C`
          : ""
      );
    weather.textContent = weatherText;
    weather.hidden = !weatherText;
    $("#brief-result").hidden = false;
    updateSetupProgress();
  }

  async function submitBriefing(form) {
    const button = $("button[type='submit']", form);
    const location = $("#brief-location").value.trim();
    const request = $("#brief-request").value.trim();
    if (!location || !request) return;

    setBusy(button, true, "Preparing…");
    form.hidden = true;
    $("#brief-result").hidden = true;
    $("#briefing-loading").hidden = false;
    startThinking();
    track("briefing_requested_client", { location });
    try {
      const data = await api("brief", {
        method: "POST",
        body: JSON.stringify({ location, request }),
      });
      const briefing = data.briefing || data.brief || data;
      if (data.user) {
        state.user = data.user;
        populateUser();
      }
      renderBriefing(briefing);
      toast("Your situational briefing is ready and recorded.");
      loadEvents();
      loadProof();
    } catch (error) {
      toast(error.message, "error", 7000);
      form.hidden = false;
    } finally {
      stopThinking();
      $("#briefing-loading").hidden = true;
      setBusy(button, false);
    }
  }

  function speakBriefing() {
    if (!("speechSynthesis" in window)) {
      toast("Read-aloud is not available in this browser. The written briefing remains available.", "error");
      return;
    }
    const text = state.latestBriefing?.text || $("#brief-result-text").textContent;
    if (!text) return;
    window.speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.rate = 0.93;
    utterance.pitch = 0.96;
    window.speechSynthesis.speak(utterance);
    toast("Reading your briefing aloud.");
  }

  async function copyBriefing() {
    const text = state.latestBriefing?.text || $("#brief-result-text").textContent;
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      toast("Briefing copied.");
    } catch {
      toast("Copy is unavailable in this browser.", "error");
    }
  }

  function eventLabel(event) {
    const raw = String(event.type || event.event || event.name || "Account event");
    return raw.replace(/[_-]+/g, " ").replace(/\b\w/g, (char) => char.toUpperCase());
  }

  function eventContext(event) {
    if (event.context) return typeof event.context === "string" ? event.context : JSON.stringify(event.context);
    if (event.details) {
      if (typeof event.details === "string") return event.details;
      return event.details.location || event.details.provider || event.details.request || "Recorded account activity";
    }
    return event.provider || event.location || event.message || "Recorded account activity";
  }

  function renderEvents(events) {
    const list = $("#activity-list");
    list.replaceChildren();
    if (!events.length) {
      const empty = document.createElement("div");
      empty.className = "activity-empty";
      const mark = document.createElement("span");
      mark.className = "empty-mark";
      mark.textContent = "C";
      const copy = document.createElement("p");
      const title = document.createElement("strong");
      title.textContent = "No recorded activity yet";
      const sub = document.createElement("small");
      sub.textContent = "Your briefings and approved account events will appear here.";
      copy.append(title, sub);
      empty.append(mark, copy);
      list.append(empty);
      return;
    }

    events.slice(0, 20).forEach((event) => {
      const row = document.createElement("div");
      row.className = "activity-row";
      const title = document.createElement("span");
      title.textContent = eventLabel(event);
      const context = document.createElement("span");
      const rawContext = eventContext(event);
      context.textContent = rawContext.length > 110 ? `${rawContext.slice(0, 107)}…` : rawContext;
      const when = document.createElement("span");
      when.textContent = formatDate(event.created_at || event.timestamp || event.date);
      const status = document.createElement("span");
      status.className = "event-status";
      status.textContent = event.status || "Recorded";
      row.append(title, context, when, status);
      list.append(row);
    });
  }

  async function loadEvents() {
    if (!state.user) return;
    try {
      const data = await api("events");
      state.events = Array.isArray(data) ? data : data.events || data.items || [];
      renderEvents(state.events);
      updateSetupProgress();
    } catch (error) {
      if (error.status !== 401) renderEvents([]);
    }
  }

  async function loadMetrics() {
    if (!state.user) return;
    try {
      const data = await api("metrics");
      const m = data.metrics || {};
      const tiles = [
        ["Calls, 7 days", m.calls_this_week],
        ["Calls, all time", m.calls_total],
        ["Briefings", m.briefings],
        ["Active days / 30", m.active_days_30],
        ["Connected sources", m.connected_services],
        ["Access days left", m.access_days_left ?? "—"],
      ];
      const grid = $("#metrics-grid");
      grid.replaceChildren();
      tiles.forEach(([label, value]) => {
        const tile = document.createElement("div");
        tile.className = "metric-tile";
        const v = document.createElement("strong");
        v.textContent = value ?? 0;
        const l = document.createElement("small");
        l.textContent = label;
        tile.append(v, l);
        grid.append(tile);
      });
      $("#life-metrics").hidden = false;
    } catch { /* metrics are decorative */ }
  }

  async function loadCalls() {
    if (!state.user) return;
    try {
      const data = await api("calls");
      renderCalls(data);
    } catch (error) {
      if (error.status !== 401) renderCalls({ total_calls: 0, turns: [] });
    }
  }

  function renderCalls(data) {
    const panel = $("#call-history");
    const list = $("#call-history-list");
    const turns = data.turns || [];
    if (!turns.length) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    $("#call-history-count").textContent = `${data.total_calls} call${data.total_calls === 1 ? "" : "s"} on record`;
    list.replaceChildren();
    turns.slice(0, 12).forEach((turn) => {
      const row = document.createElement("div");
      row.className = "call-turn";
      const when = document.createElement("small");
      when.textContent = `${formatDate(turn.created_at)}${turn.hermes_used ? " · Hermes" : ""}`;
      row.append(when);
      if (turn.you && turn.you !== "(call opened)") {
        const you = document.createElement("p");
        you.className = "call-turn-you";
        you.textContent = `You: ${turn.you}`;
        row.append(you);
      }
      const reply = document.createElement("p");
      reply.className = "call-turn-consierge";
      reply.textContent = `Consierge: ${turn.consierge}`;
      row.append(reply);
      list.append(row);
    });
  }

  async function loadLatestBriefing() {
    if (!state.user || state.latestBriefing) return;
    try {
      const data = await api("briefing");
      if (data.briefing) renderBriefing(data.briefing);
    } catch {
      // A previous briefing is optional; the composer remains the primary view.
    }
  }

  function normalizeProof(data) {
    const proof = data?.proof || data?.totals || data?.counts || data || {};
    const firstNumber = (...values) => {
      const match = values.find((value) => typeof value === "number" || (typeof value === "string" && /^\d+$/.test(value)));
      return match === undefined ? null : Number(match);
    };
    return {
      visitors: firstNumber(proof.unique_visitors, proof.visitors),
      signups: firstNumber(proof.signups, proof.accounts, proof.accounts_created, proof.users, proof.registrations),
      activations: firstNumber(proof.activated_signups, proof.activations, proof.actions_completed),
      payments: firstNumber(proof.payments, proof.reservations, proof.paid_reservations, proof.customers),
      updatedAt: proof.updated_at || data?.updated_at || data?.generated_at,
    };
  }

  async function loadProof() {
    try {
      const data = await api("proof");
      const proof = normalizeProof(data);
      let hasValue = false;
      Object.entries(proof).forEach(([key, value]) => {
        if (key === "updatedAt") return;
        const element = $(`[data-proof="${key}"]`);
        if (element && value !== null) {
          element.textContent = new Intl.NumberFormat().format(value);
          hasValue = true;
        }
      });
      $("#proof-status").textContent = hasValue
        ? `Verified anonymized activity${proof.updatedAt ? ` · Updated ${formatDate(proof.updatedAt)}` : ""}.`
        : "No verified activity has been recorded yet.";
    } catch {
      $("#proof-status").textContent = "Verified product activity is temporarily unavailable.";
    }
  }

  async function startCheckout() {
    if (!state.user) {
      openAuth("register", "checkout");
      return;
    }
    const buttons = $$(".js-checkout");
    buttons.forEach((button) => setBusy(button, true, "Opening checkout…"));
    track("checkout_started_client", { offer: "founding_access_90_day", amount_eur: 49 });
    try {
      const data = await api("checkout", { method: "POST", body: JSON.stringify({}) });
      const redirect = data.redirect_url || data.url;
      if (redirect) {
        window.location.assign(redirect);
        return;
      }
      if (data.paid || data.status === "complete") {
        toast(data.message || "Your founding access is confirmed.", "success", 7000);
        loadEvents();
        loadProof();
        return;
      }
      const requested = data.status === "requested";
      toast(
        data.message || "Secure checkout is being prepared. Please try again shortly.",
        requested ? "success" : "error",
        7000
      );
      if (requested) loadEvents();
    } catch (error) {
      toast(error.message, "error", 7000);
    } finally {
      buttons.forEach((button) => setBusy(button, false));
    }
  }

  async function verifyCheckout(sessionId) {
    try {
      const data = await api("checkout/verify", {
        method: "POST",
        body: JSON.stringify({ session_id: sessionId }),
      });
      const paid = data.paid || data.verified || data.status === "paid" || data.status === "complete";
      toast(paid ? "Founding access confirmed. Welcome to the private beta." : (data.message || "Your payment status is being confirmed."), paid ? "success" : "error", 8000);
      if (paid) track("checkout_verified_client", { session_id: sessionId.slice(0, 12) });
      loadProof();
    } catch (error) {
      toast(error.message, "error", 7000);
    } finally {
      const url = new URL(window.location.href);
      url.searchParams.delete("session_id");
      url.searchParams.delete("checkout");
      window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
    }
  }

  function updateCallPanel() {
    const verified = Boolean(state.user?.phone_verified);
    const codeRow = $("#call-code-row");
    const hint = $("#call-verify-hint");
    const button = $("#call-form button[type='submit'] span");
    const daily = $("#daily-call-toggle");
    if (verified) {
      codeRow.hidden = true;
      hint.hidden = true;
      if (button) button.textContent = "Call me";
      if (state.user?.phone) $("#call-phone").value = state.user.phone;
      daily.hidden = false;
      const hour = state.user?.daily_call_hour_utc;
      daily.textContent = hour === null || hour === undefined
        ? "Enable the daily morning call"
        : `Daily call is on (~${String(hour).padStart(2, "0")}:00 UTC) — turn off`;
    } else {
      daily.hidden = true;
      hint.hidden = false;
      if (button) button.textContent = codeRow.hidden ? "Verify my number" : "Confirm code";
    }
  }

  async function toggleDailyCall() {
    const on = state.user?.daily_call_hour_utc !== null && state.user?.daily_call_hour_utc !== undefined;
    try {
      const data = await api("call/daily", {
        method: "POST",
        body: JSON.stringify(on ? { enabled: false } : { enabled: true, hour_utc: 7 }),
      });
      state.user.daily_call_hour_utc = on ? null : 7;
      toast(data.message || "Saved.", "success", 6000);
    } catch (error) {
      toast(error.message, "error", 7000);
    } finally {
      updateCallPanel();
    }
  }

  async function requestCall(form) {
    const phone = $("#call-phone").value.trim();
    const button = $("button[type='submit']", form);
    if (!phone) return;
    const verified = Boolean(state.user?.phone_verified);
    const codeRow = $("#call-code-row");

    if (!verified && codeRow.hidden) {
      setBusy(button, true, "Calling with your code…");
      try {
        const data = await api("phone/verify", { method: "POST", body: JSON.stringify({ phone }) });
        codeRow.hidden = false;
        $("#call-code").focus();
        toast(data.message || "Answer the verification call and enter the six-digit code.", "success", 9000);
      } catch (error) {
        toast(error.message, "error", 8000);
      } finally {
        setBusy(button, false);
        updateCallPanel();
      }
      return;
    }

    if (!verified) {
      const code = $("#call-code").value.trim();
      if (!code) { toast("Enter the six-digit code from the call.", "error"); return; }
      setBusy(button, true, "Confirming…");
      try {
        const data = await api("phone/confirm", { method: "POST", body: JSON.stringify({ code }) });
        if (data.user) state.user = data.user;
        $("#call-code").value = "";
        toast(data.message || "Your number is verified.", "success", 7000);
      } catch (error) {
        toast(error.message, "error", 8000);
      } finally {
        setBusy(button, false);
        updateCallPanel();
      }
      return;
    }

    setBusy(button, true, "Requesting call…");
    track("call_requested_client");
    try {
      const data = await api("call", { method: "POST", body: JSON.stringify({ phone }) });
      toast(data.message || (data.status === "queued" ? "Your Consierge call is queued." : "Your call request has been received."), "success", 7000);
      loadEvents();
      loadCalls();
    } catch (error) {
      toast(`${error.message} You can continue with a written briefing.`, "error", 8000);
    } finally {
      setBusy(button, false);
    }
  }

  async function joinWaitlist(form) {
    const email = $("#waitlist-email").value.trim();
    const button = $("button[type='submit']", form);
    if (!email) return;
    setBusy(button, true, "Joining…");
    try {
      await api("waitlist", { method: "POST", body: JSON.stringify({ email }) });
      form.reset();
      toast("You’re on the founding-build list. We’ll keep it concise.");
      track("cta_clicked", { action: "waitlist_joined" });
    } catch (error) {
      toast(error.message, "error", 7000);
    } finally {
      setBusy(button, false);
    }
  }

  async function logout() {
    const button = $("#logout-button");
    button.disabled = true;
    try {
      await api("logout", { method: "POST", body: JSON.stringify({}) });
    } catch {
      // Clear the client view even if the session has already expired.
    } finally {
      state.user = null;
      state.events = [];
      state.connectedProviders.clear();
      state.latestBriefing = null;
      button.disabled = false;
      showPublic();
      window.scrollTo({ top: 0, behavior: "instant" });
      toast("You have signed out of Consierge.");
    }
  }

  function policyContent(kind) {
    if (kind === "privacy") {
      return {
        title: "Privacy notice",
        html: `
          <h3>Founding-build scope</h3>
          <p>Consierge processes the account details you provide, the services you explicitly connect, and the requests you submit to deliver the private beta.</p>
          <h3>Permissioned context</h3>
          <p>Google and Microsoft authorization occurs through their respective consent flows. Connections should use the least permissions available for the experience and can be revoked at the provider.</p>
          <h3>Accountability</h3>
          <p>Product events may be recorded to provide your activity trail and anonymized aggregate proof. Do not submit credentials, payment-card numbers, or highly sensitive secrets in a briefing.</p>
          <p>This concise notice describes the buildathon beta and is not a substitute for a production privacy policy.</p>`,
      };
    }
    return {
      title: "Service terms",
      html: `
        <h3>Private beta</h3>
        <p>Consierge is an early, 90-day private beta. Outputs may be incomplete or mistaken and should be checked before travel, financial, legal, medical, security, or other consequential decisions.</p>
        <h3>Your approval remains required</h3>
        <p>The service is designed to prepare and propose—not silently authorize—consequential actions. You remain responsible for decisions and for the accuracy of information you provide.</p>
        <h3>Founding access</h3>
        <p>The founding offer is €49 one time for one private account. Final payment terms are displayed in the secure checkout before you confirm.</p>
        <p>These concise terms describe the buildathon beta and will be expanded before a production release.</p>`,
    };
  }

  function openPolicy(kind) {
    const content = policyContent(kind);
    $("#policy-title").textContent = content.title;
    $("#policy-content").innerHTML = content.html;
    if (!policyDialog.open) policyDialog.showModal();
  }

  function initReveal() {
    const items = $$(".reveal");
    if (!("IntersectionObserver" in window)) {
      items.forEach((item) => item.classList.add("is-visible"));
      return;
    }
    const observer = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add("is-visible");
          observer.unobserve(entry.target);
        }
      });
    }, { rootMargin: "0px 0px -8%", threshold: 0.08 });
    items.forEach((item) => observer.observe(item));
  }

  function initAppNavigation() {
    $$('[data-app-target]').forEach((link) => {
      link.addEventListener("click", () => {
        const target = link.dataset.appTarget;
        $$('[data-app-target]').forEach((candidate) => candidate.classList.toggle("active", candidate.dataset.appTarget === target));
      });
    });
    $$(".js-scroll-app").forEach((button) => {
      button.addEventListener("click", () => {
        $(`#${button.dataset.target}`)?.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    });
  }

  function bindEvents() {
    $$(".js-open-auth").forEach((button) => {
      button.addEventListener("click", () => {
        track("auth_opened", { mode: button.dataset.mode || "register", source: button.closest("section")?.id || "header" });
        openAuth(button.dataset.mode || "register");
      });
    });

    $("#auth-close").addEventListener("click", closeAuth);
    authDialog.addEventListener("close", () => document.body.classList.remove("modal-open"));
    authDialog.addEventListener("click", (event) => {
      if (event.target === authDialog) closeAuth();
    });
    $("#register-tab").addEventListener("click", () => setAuthMode("register"));
    $("#login-tab").addEventListener("click", () => setAuthMode("login"));

    $("#register-form").addEventListener("submit", (event) => {
      event.preventDefault();
      submitAuth(event.currentTarget, "register");
    });
    $("#login-form").addEventListener("submit", (event) => {
      event.preventDefault();
      submitAuth(event.currentTarget, "login");
    });

    $$(".password-toggle").forEach((button) => {
      button.addEventListener("click", () => {
        const input = $("input", button.parentElement);
        const show = input.type === "password";
        input.type = show ? "text" : "password";
        button.textContent = show ? "Hide" : "Show";
        button.setAttribute("aria-label", show ? "Hide password" : "Show password");
      });
    });

    $$(".inline-policy").forEach((button) => button.addEventListener("click", () => openPolicy(button.dataset.policy)));
    $$('[data-close-policy]').forEach((button) => button.addEventListener("click", () => policyDialog.close()));
    policyDialog.addEventListener("click", (event) => { if (event.target === policyDialog) policyDialog.close(); });

    $$(".connection-card").forEach((button) => {
      button.addEventListener("click", () => connectProvider(button.dataset.provider, button));
    });

    $("#briefing-form").addEventListener("submit", (event) => {
      event.preventDefault();
      submitBriefing(event.currentTarget);
    });
    $("#speak-briefing").addEventListener("click", speakBriefing);
    $("#copy-briefing").addEventListener("click", copyBriefing);
    $("#refresh-events").addEventListener("click", loadEvents);
    $("#refresh-calls").addEventListener("click", loadCalls);
    $("#daily-call-toggle").addEventListener("click", toggleDailyCall);
    $("#delete-account").addEventListener("click", async (event) => {
      const button = event.currentTarget;
      if (button.dataset.armed !== "true") {
        button.dataset.armed = "true";
        button.textContent = "Press again to permanently delete";
        window.setTimeout(() => {
          button.dataset.armed = "false";
          button.textContent = "Delete my account";
        }, 6000);
        return;
      }
      try {
        const data = await api("account/delete", { method: "POST", body: "{}" });
        toast(data.message || "Account deleted.", "success", 6000);
        state.user = null;
        window.setTimeout(() => window.location.reload(), 1200);
      } catch (error) {
        toast(error.message, "error", 7000);
      }
    });
    $("#logout-button").addEventListener("click", logout);
    $("#call-form").addEventListener("submit", (event) => {
      event.preventDefault();
      requestCall(event.currentTarget);
    });
    $("#waitlist-form").addEventListener("submit", (event) => {
      event.preventDefault();
      joinWaitlist(event.currentTarget);
    });
    $$(".js-checkout").forEach((button) => button.addEventListener("click", startCheckout));
    $("#mobile-account-button").addEventListener("click", logout);
  }

  async function restoreSession() {
    try {
      const data = await api("me");
      const user = extractUser(data);
      if (user) showApp(user, { scrollTop: false });
      else showPublic();
    } catch {
      showPublic();
    }
  }

  async function handleReturnParameters() {
    const params = new URLSearchParams(window.location.search);
    const connected = params.get("connected") || params.get("provider");
    const connectionStatus = params.get("connection") || params.get("status");
    if (connected && (!connectionStatus || ["connected", "success", "ok"].includes(connectionStatus.toLowerCase()))) {
      markProviderConnected(connected);
      toast(`${connected.charAt(0).toUpperCase()}${connected.slice(1)} connection received.`);
      const url = new URL(window.location.href);
      ["connected", "provider", "connection", "status"].forEach((key) => url.searchParams.delete(key));
      window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
    }
    const sessionId = params.get("session_id");
    if (sessionId) verifyCheckout(sessionId);
    if (params.get("checkout") === "cancelled") toast("Checkout was closed. No payment was taken.", "error");
    const login = params.get("login");
    if (login) {
      if (login === "google") toast("Signed in with Google. Welcome.", "success");
      else if (login === "google_failed") toast("Google sign-in did not complete. Please try again or use email.", "error", 7000);
      else if (login === "google_unavailable") toast("Google sign-in is being configured. Please use email for now.", "error", 7000);
      const url = new URL(window.location.href);
      url.searchParams.delete("login");
      window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
    }
  }

  async function init() {
    try {
      state.anonymousId = window.localStorage.getItem("consierge_visitor_id");
      if (!state.anonymousId) {
        state.anonymousId = window.crypto?.randomUUID?.() || `v_${Date.now()}_${Math.random().toString(36).slice(2)}`;
        window.localStorage.setItem("consierge_visitor_id", state.anonymousId);
      }
    } catch {
      state.anonymousId = `v_${Date.now()}_${Math.random().toString(36).slice(2)}`;
    }
    $("#year").textContent = new Date().getFullYear();
    bindEvents();
    initReveal();
    initAppNavigation();
    await track("page_view", { path: window.location.pathname });
    loadProof();
    await restoreSession();
    handleReturnParameters();
  }

  init();
})();
