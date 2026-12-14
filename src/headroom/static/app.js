// Headroom page (design §6). Plain JS, no build step, no service worker.
"use strict";

(function () {
  const THEME_KEY = "headroom.theme";
  const MODE_KEY = "headroom.mode";
  const POLL_MS = 60 * 1000;
  const TICK_MS = 30 * 1000;
  const M = 60 * 1000;
  const H = 60 * M;
  const D = 24 * H;

  const CARDS = [
    { id: "claude", title: "Claude Code", icon: "/icons/claude.svg" },
    { id: "codex", title: "Codex", icon: "/icons/openai.svg" },
    { id: "antigravity-gemini", title: "Antigravity · Gemini", icon: "/icons/antigravity.svg" },
    { id: "antigravity-3p", title: "Antigravity · Claude / GPT", icon: "/icons/antigravity.svg" },
  ];

  function stored(key, allowed) {
    try {
      const value = window.localStorage.getItem(key);
      return allowed.indexOf(value) >= 0 ? value : null;
    } catch (e) {
      return null;
    }
  }

  function store(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (e) {
      // Storage unavailable (private mode); the choice lasts for this page only.
    }
  }

  const systemLight = window.matchMedia("(prefers-color-scheme: light)");

  function currentTheme() {
    return stored(THEME_KEY, ["dark", "light"]) || (systemLight.matches ? "light" : "dark");
  }

  function applyTheme() {
    const theme = currentTheme();
    document.documentElement.setAttribute("data-theme", theme);
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", theme === "light" ? "#F3F3F1" : "#0D0E10");
    const toggle = document.getElementById("theme-toggle");
    if (toggle) {
      toggle.setAttribute(
        "aria-label",
        theme === "light" ? "Switch to dark mode" : "Switch to light mode",
      );
    }
  }

  // Apply the theme before first paint (this script is loaded synchronously in <head>).
  applyTheme();

  const state = {
    data: null, // latest /api/usage body
    loadFailed: false,
    refreshing: false,
    cooldownUntil: 0,
    mode: stored(MODE_KEY, ["left", "used"]) || "left",
  };
  let cooldownTimer = null;

  // Formatting ---------------------------------------------------------------

  function parseTime(value) {
    if (typeof value !== "string") return null;
    const ms = Date.parse(value);
    return Number.isNaN(ms) ? null : ms;
  }

  function duration(ms) {
    ms = Math.max(0, ms);
    const d = Math.floor(ms / D);
    const h = Math.floor((ms % D) / H);
    const m = Math.floor((ms % H) / M);
    if (d > 0) return d + "d " + h + "h";
    if (h > 0) return h + "h " + m + "m";
    return m + "m";
  }

  function clock(ts) {
    return new Date(ts).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }

  function dayStart(ts) {
    const x = new Date(ts);
    x.setHours(0, 0, 0, 0);
    return x.getTime();
  }

  function dayOffset(ts, now) {
    return Math.round((dayStart(ts) - dayStart(now)) / D);
  }

  function longDate(ts) {
    return new Date(ts).toLocaleDateString([], {
      weekday: "short",
      month: "short",
      day: "numeric",
    });
  }

  // "Today, 8:02 PM" / "Tomorrow, 8:02 PM" / "Mon, Dec 8, 8:02 PM"
  function upcoming(ts, now) {
    const days = dayOffset(ts, now);
    if (days === 0) return "Today, " + clock(ts);
    if (days === 1) return "Tomorrow, " + clock(ts);
    return longDate(ts) + ", " + clock(ts);
  }

  // "8:02 PM" today, otherwise "Mon, Dec 8, 8:02 PM"
  function past(ts, now) {
    return dayOffset(ts, now) === 0 ? clock(ts) : longDate(ts) + ", " + clock(ts);
  }

  function attention(left) {
    if (left < 15) return "c-crit";
    if (left <= 40) return "c-low";
    return "c-ok";
  }

  // Window view model ----------------------------------------------------------

  // kind: "none" (no data), "expired", "inactive" (resetsAt null) or "active"; renderFive
  // adds "absent" (data without a 5-hour window).
  function windowView(win, now) {
    if (!win || typeof win.usedPct !== "number") return { kind: "none" };
    const left = Math.round(100 - win.usedPct);
    const used = 100 - left;
    const shown = state.mode === "used" ? used : left;
    const view = { left: left, shown: shown, colour: attention(left) };
    if (win.resetsAt === null) {
      view.kind = "inactive";
      return view;
    }
    const resetsAt = parseTime(win.resetsAt);
    if (resetsAt === null) return { kind: "none" };
    view.resetsAt = resetsAt;
    view.kind = resetsAt <= now ? "expired" : "active";
    return view;
  }

  function setText(el, text) {
    if (el.textContent !== text) el.textContent = text;
  }

  function setColour(el, colour) {
    el.classList.remove("c-ok", "c-low", "c-crit", "c-none");
    el.classList.add(colour);
  }

  function renderValue(numEl, wordEl, fillEl, view) {
    const hasNumber = view.kind === "active" || view.kind === "inactive";
    setText(numEl, hasNumber ? view.shown + "%" : view.placeholder || "—");
    setText(wordEl, hasNumber ? (state.mode === "used" ? "used" : "left") : "");
    wordEl.hidden = !hasNumber;
    setColour(numEl, hasNumber ? view.colour : "c-none");
    setColour(fillEl, hasNumber ? view.colour : "c-none");
    fillEl.style.width = (hasNumber ? view.shown : 0) + "%";
  }

  // absent: the record has data but no 5-hour window (a plan with only a weekly limit).
  function renderFive(card, win, now, absent) {
    const box = card.querySelector(".five");
    const view = absent ? { kind: "absent", placeholder: "No 5-hour limit" } : windowView(win, now);
    const big = box.querySelector(".big");
    renderValue(big, box.querySelector(".word"), box.querySelector(".fill"), view);
    big.classList.toggle("absent", view.kind === "absent");
    const countdown = box.querySelector(".countdown");
    const line = box.querySelector(".reset-line");
    let countdownText = "";
    let lineText = "";
    if (view.kind === "active") {
      countdownText = "in " + duration(view.resetsAt - now);
      lineText = "Resets " + upcoming(view.resetsAt, now);
    } else if (view.kind === "expired") {
      lineText = "Reset " + past(view.resetsAt, now) + " · awaiting update";
    } else if (view.kind === "inactive") {
      countdownText = "No active window";
    }
    setText(countdown, countdownText);
    countdown.hidden = !countdownText;
    setText(line, lineText);
    line.hidden = !lineText;
  }

  function renderWeekly(card, win, now) {
    const box = card.querySelector(".weekly");
    const view = windowView(win, now);
    renderValue(box.querySelector(".small"), box.querySelector(".word"), box.querySelector(".fill"), view);
    const foot = box.querySelector(".weekly-foot");
    const line = foot.querySelector(".reset-line");
    const countdown = foot.querySelector(".countdown");
    let lineText = "";
    let countdownText = "";
    if (view.kind === "active") {
      lineText = "Resets " + upcoming(view.resetsAt, now);
      countdownText = "in " + duration(view.resetsAt - now);
    } else if (view.kind === "expired") {
      lineText = "Reset " + past(view.resetsAt, now) + " · awaiting update";
    } else if (view.kind === "inactive") {
      countdownText = "No active window";
    }
    setText(line, lineText);
    setText(countdown, countdownText);
    line.hidden = !lineText;
    countdown.hidden = !countdownText;
    foot.hidden = !lineText && !countdownText;
  }

  function bankedText(banked) {
    if (!banked || typeof banked.count !== "number" || banked.count < 1) return "";
    const expires = parseTime(banked.nextExpiresAt);
    let text = banked.count + (banked.count === 1 ? " reset" : " resets");
    if (expires !== null) {
      text += " · exp " + new Date(expires).toLocaleDateString([], { month: "short", day: "numeric" });
    }
    return text;
  }

  function renderCard(card, record, now) {
    const ok = record && record.ok === true;
    const fetchedAt = record ? parseTime(record.fetchedAt) : null;
    // Claude Code between sessions (design §4.3): nothing failed, so the card keeps full
    // strength and says how old its numbers are.
    const idle = !ok && record && record.error === "no recent session" && fetchedAt !== null;
    card.classList.toggle("dim", !ok && !idle);

    const stale = card.querySelector(".stale");
    if (ok) {
      stale.hidden = true;
      stale.removeAttribute("title");
    } else {
      stale.hidden = false;
      let staleText = "No data yet";
      if (idle) staleText = "Last session " + duration(now - fetchedAt) + " ago";
      else if (fetchedAt !== null) staleText = "Couldn't update · last data " + duration(now - fetchedAt) + " ago";
      setText(stale, staleText);
      // Tooltip: the record's fixed error message, nothing else.
      stale.title = record && typeof record.error === "string" ? record.error : "no data yet";
    }

    const hasData = fetchedAt !== null;
    const banked = card.querySelector(".banked");
    const bankedLine = hasData && record ? bankedText(record.bankedResets) : "";
    setText(banked, bankedLine);
    banked.hidden = !bankedLine;

    const five = hasData && record ? record.fiveHour : null;
    renderFive(card, five, now, hasData && five === null);
    renderWeekly(card, hasData && record ? record.weekly : null, now);
  }

  // Subtitle -----------------------------------------------------------------

  function subtitleText(now) {
    if (state.refreshing) return "Updating all accounts…";
    const data = state.data;
    if (!data) return state.loadFailed ? "Couldn't load usage" : "Loading…";
    const providers = Array.isArray(data.providers) ? data.providers : [];
    let latestFetched = null;
    let latestAttempted = null;
    providers.forEach(function (p) {
      const f = parseTime(p.fetchedAt);
      const a = parseTime(p.attemptedAt);
      if (f !== null && (latestFetched === null || f > latestFetched)) latestFetched = f;
      if (a !== null && (latestAttempted === null || a > latestAttempted)) latestAttempted = a;
    });
    if (latestFetched === null) return "No data yet";
    const interval = (typeof data.collectIntervalSec === "number" ? data.collectIntervalSec : 600) * 1000;
    let next;
    if (latestAttempted !== null && now > latestAttempted + 2 * interval) {
      next = "next refresh overdue";
    } else {
      const nextAt = parseTime(data.nextCollectAt);
      const minutes = nextAt === null ? 1 : Math.max(1, Math.ceil((nextAt - now) / M));
      next = "next refresh in " + minutes + " min";
    }
    return "Updated " + past(latestFetched, now) + " · " + next;
  }

  // Rendering ----------------------------------------------------------------

  let cardEls = null;

  function buildCards() {
    const container = document.getElementById("cards");
    const template = document.getElementById("card-template");
    cardEls = {};
    CARDS.forEach(function (meta) {
      const card = template.content.firstElementChild.cloneNode(true);
      card.querySelector(".tile img").src = meta.icon;
      card.querySelector(".card-title").textContent = meta.title;
      card.setAttribute("aria-label", meta.title);
      container.appendChild(card);
      cardEls[meta.id] = card;
    });
  }

  function render() {
    const now = Date.now();
    setText(document.getElementById("subtitle"), subtitleText(now));

    document.getElementById("mode-left").setAttribute("aria-pressed", String(state.mode === "left"));
    document.getElementById("mode-used").setAttribute("aria-pressed", String(state.mode === "used"));

    const refresh = document.getElementById("refresh");
    refresh.disabled = state.refreshing || now < state.cooldownUntil;
    refresh.setAttribute("aria-busy", String(state.refreshing));
    refresh.setAttribute("aria-label", state.refreshing ? "Updating" : "Refresh now");

    const byId = {};
    if (state.data && Array.isArray(state.data.providers)) {
      state.data.providers.forEach(function (p) {
        if (p && typeof p.provider === "string") byId[p.provider] = p;
      });
    }
    CARDS.forEach(function (meta) {
      const record = byId[meta.id] || (state.data ? { ok: false, error: "no data yet", fetchedAt: null } : null);
      const card = cardEls[meta.id];
      if (record) {
        renderCard(card, record, now);
      } else {
        // Before the first response: show placeholders without the failure styling.
        renderFive(card, null, now, false);
        renderWeekly(card, null, now);
        card.querySelector(".banked").hidden = true;
      }
    });
  }

  // Network ------------------------------------------------------------------

  function isUsageBody(body) {
    return body && Array.isArray(body.providers);
  }

  let loading = false;

  function loadUsage() {
    if (loading) return;
    loading = true;
    fetch("/api/usage", { cache: "no-store", headers: { Accept: "application/json" } })
      .then(function (response) {
        if (!response.ok) throw new Error("status " + response.status);
        return response.json();
      })
      .then(function (body) {
        if (!isUsageBody(body)) throw new Error("bad body");
        state.data = body;
        state.loadFailed = false;
      })
      .catch(function () {
        // Keep whatever is shown; the subtitle's overdue rule exposes a long outage.
        if (!state.data) state.loadFailed = true;
      })
      .then(function () {
        loading = false;
        render();
      });
  }

  function startCooldown(seconds) {
    state.cooldownUntil = Date.now() + seconds * 1000;
    if (cooldownTimer) clearTimeout(cooldownTimer);
    cooldownTimer = setTimeout(function () {
      cooldownTimer = null;
      render();
    }, seconds * 1000 + 50);
  }

  function refresh() {
    if (state.refreshing || Date.now() < state.cooldownUntil) return;
    state.refreshing = true;
    render();
    fetch("/api/refresh", { method: "POST", cache: "no-store", headers: { Accept: "application/json" } })
      .then(function (response) {
        return response
          .json()
          .catch(function () {
            return null;
          })
          .then(function (body) {
            if (response.ok && isUsageBody(body)) {
              state.data = body;
              state.loadFailed = false;
            } else if (response.status === 429) {
              let seconds = body && typeof body.retryAfterSec === "number" ? body.retryAfterSec : NaN;
              if (!(seconds > 0)) seconds = parseInt(response.headers.get("Retry-After") || "", 10);
              if (!(seconds > 0)) seconds = 30;
              startCooldown(seconds);
            }
            // Other errors: keep current data; the subtitle returns to normal below.
          });
      })
      .catch(function () {
        // Network error: keep current data.
      })
      .then(function () {
        state.refreshing = false;
        render();
      });
  }

  // Wiring -------------------------------------------------------------------

  function setMode(mode) {
    state.mode = mode;
    store(MODE_KEY, mode);
    render();
  }

  function start() {
    buildCards();
    applyTheme();

    document.getElementById("mode-left").addEventListener("click", function () {
      setMode("left");
    });
    document.getElementById("mode-used").addEventListener("click", function () {
      setMode("used");
    });
    document.getElementById("theme-toggle").addEventListener("click", function () {
      store(THEME_KEY, currentTheme() === "dark" ? "light" : "dark");
      applyTheme();
    });
    document.getElementById("refresh").addEventListener("click", refresh);

    // Follow the system theme until the user has chosen one.
    const onSystemChange = function () {
      if (!stored(THEME_KEY, ["dark", "light"])) applyTheme();
    };
    if (systemLight.addEventListener) systemLight.addEventListener("change", onSystemChange);

    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "visible") loadUsage();
    });

    render();
    loadUsage();
    setInterval(loadUsage, POLL_MS);
    setInterval(render, TICK_MS);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
