/**
 * app.js — фронтенд ContextAI
 * Общается с Python через window.pywebview.api (JS-мост)
 */

"use strict";

// ── Настройка marked + highlight.js ─────────────────────────────────────────
// Ответ модели — недоверенные данные (на него влияет содержимое файлов и окон),
// поэтому сырой HTML из markdown не исполняется, а показывается как текст.
const SAFE_URL_RE = /^(https?:|mailto:|#)/i;
if (typeof marked !== "undefined") {
  marked.setOptions({ breaks: true, gfm: true });
  marked.use({
    renderer: {
      html(token) {
        return escapeHtml(token.text ?? token.raw ?? "");
      },
    },
  });
}

const FORBIDDEN_TAGS = new Set([
  "SCRIPT", "IFRAME", "OBJECT", "EMBED", "STYLE", "LINK", "META", "BASE",
  "FORM", "INPUT", "BUTTON", "TEXTAREA", "SELECT", "SVG", "MATH", "FRAME", "FRAMESET",
]);
const URL_ATTRS = new Set(["href", "src", "xlink:href", "action", "formaction", "srcset"]);

/** Вторая линия защиты: чистим DOM после marked. */
function sanitizeTree(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
  const toRemove = [];
  while (walker.nextNode()) {
    const el = walker.currentNode;
    if (FORBIDDEN_TAGS.has(el.tagName.toUpperCase())) {
      toRemove.push(el);
      continue;
    }
    for (const attr of Array.from(el.attributes)) {
      const name = attr.name.toLowerCase();
      if (name.startsWith("on") || name === "style") {
        el.removeAttribute(attr.name);
      } else if (URL_ATTRS.has(name)) {
        const value = attr.value.trim();
        // Удалённые картинки не грузим: это канал утечки данных из контекста.
        const allowed = name === "href" ? SAFE_URL_RE.test(value) : value.startsWith("data:image/");
        if (!allowed) el.removeAttribute(attr.name);
      }
    }
    if (el.tagName === "A") {
      el.setAttribute("rel", "noopener noreferrer");
      el.setAttribute("target", "_blank");
    }
  }
  toRemove.forEach(el => el.remove());
}

// ── Состояние ────────────────────────────────────────────────────────────────
const state = {
  generating: false,
  pinned: false,
  contextChips: [],       // [{id, icon, text}]
  currentResponse: "",
  currentThink: "",
  thinkExpanded: true,
  thinkStartTime: null,
  deepThinking: false,
  seeWindow: false,
  pendingConfirm: null,   // {resolve, reject}
  settings: {},
  models: [],
  animationsEnabled: true,
  quickCommands: [],
  saveable: false,
  compactHeight: null,   // высота окна до входа в режим ответа
};

// ── DOM ссылки ────────────────────────────────────────────────────────────────
const $ = id => document.getElementById(id);
const els = {
  setup: $("setup-screen"),
  main: $("main-screen"),
  setupSteps: $("setup-steps"),
  setupProgress: $("setup-progress-bar"),
  setupError: $("setup-error-msg"),
  setupRetry: $("setup-retry-btn"),

  contextChips: $("context-chips"),
  input: $("prompt-input"),
  sendBtn: $("send-btn"),
  progressBar: $("progress-bar"),
  quickCommands: $("quick-commands"),

  responseArea: $("response-area"),
  thinkBlock: $("think-block"),
  thinkLabel: $("think-label"),
  thinkToggle: $("think-toggle"),
  thinkContent: $("think-content"),
  responseText: $("response-text"),
  responseActions: $("response-actions"),
  stopBtn: $("stop-btn"),
  copyResponseBtn: $("copy-response-btn"),
  pasteResponseBtn: $("paste-response-btn"),
  replaceResponseBtn: $("replace-response-btn"),
  saveResponseBtn: $("save-response-btn"),
  newQueryBtn: $("new-query-btn"),
  responseTitle: $("response-title"),
  responseScroll: $("response-scroll"),

  confirmPanel: $("confirm-panel"),
  confirmMessage: $("confirm-message"),
  confirmOk: $("confirm-ok-btn"),
  confirmCancel: $("confirm-cancel-btn"),
  confirmAll: $("confirm-all-btn"),

  modelLabel: $("model-label"),
  speedLabel: $("speed-label"),
  thinkToggleBtn: $("think-toggle-btn"),
  screenshotBtn: $("screenshot-btn"),
  settingsBtn: $("settings-btn"),
  pinBtn: $("pin-btn"),

  settingsPanel: $("settings-panel"),
  settingsBody: $("settings-body"),
  settingsCloseBtn: $("settings-close-btn"),

  toastContainer: $("toast-container"),
};

// ── Утилиты ─────────────────────────────────────────────────────────────────
function showToast(msg, duration = 4000) {
  const t = document.createElement("div");
  t.className = "toast";
  t.textContent = msg;
  els.toastContainer.appendChild(t);
  setTimeout(() => {
    t.classList.add("out");
    if (!state.animationsEnabled) {
      t.remove();
      return;
    }
    const timer = setTimeout(() => t.remove(), 250);
    t.addEventListener("animationend", () => { clearTimeout(timer); t.remove(); }, { once: true });
  }, duration);
}

function api(method, ...args) {
  if (window.pywebview && window.pywebview.api) {
    return window.pywebview.api[method](...args);
  }
  console.warn("pywebview API не доступен:", method, args);
  return Promise.resolve(null);
}

// pywebview exposes no native blur event on window.events. Wait until the
// window has actually received focus, then debounce blur so startup/activation
// transitions do not make the popup disappear while the user is moving to it.
let windowHasBeenFocused = false;
let windowBlurTimer = null;
window.addEventListener("focus", () => {
  windowHasBeenFocused = true;
  if (windowBlurTimer !== null) {
    clearTimeout(windowBlurTimer);
    windowBlurTimer = null;
  }
});
window.addEventListener("blur", () => {
  if (!windowHasBeenFocused || windowBlurTimer !== null) return;
  windowBlurTimer = setTimeout(() => {
    windowBlurTimer = null;
    const settingsAreOpen = els.settingsPanel && !els.settingsPanel.classList.contains("hidden");
    if (!settingsAreOpen && !document.hasFocus() && window.pywebview && window.pywebview.api) {
      api("on_window_blur");
    }
  }, 700);
});

// Drag only from the dedicated header. Use screen coordinates for both the
// initial and current pointer positions; mixing clientX with screenX causes a
// first-move jump in frameless windows.
document.querySelectorAll(".window-drag-handle").forEach(handle => {
  let drag = null;
  let moveTimer = null;
  let moveInFlight = false;
  let queuedPosition = null;

  const sendQueuedPosition = () => {
    if (moveInFlight || !queuedPosition) return;
    const position = queuedPosition;
    queuedPosition = null;
    moveInFlight = true;
    Promise.resolve(api("move_window", position.x, position.y))
      .catch(error => console.warn("Не удалось переместить окно:", error))
      .finally(() => {
        moveInFlight = false;
        sendQueuedPosition();
      });
  };

  const moveWindow = () => {
    moveTimer = null;
    if (!drag || !drag.ready) return;
    queuedPosition = {
      x: Math.round(drag.windowX + drag.pointerX - drag.startPointerX),
      y: Math.round(drag.windowY + drag.pointerY - drag.startPointerY),
    };
    sendQueuedPosition();
  };

  const queueMove = () => {
    if (drag?.ready && moveTimer === null) moveTimer = setTimeout(moveWindow, 16);
  };

  const finishDrag = event => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    if (moveTimer !== null) {
      clearTimeout(moveTimer);
      moveWindow();
    }
    drag = null;
    if (handle.hasPointerCapture(event.pointerId)) handle.releasePointerCapture(event.pointerId);
  };

  handle.addEventListener("pointerdown", event => {
    if (event.button !== 0) return;
    if (event.target.closest("button, input, select, textarea, a, .chip-close")) return;
    event.preventDefault();
    api("start_drag");
  });
});

document.querySelectorAll(".window-tray-btn").forEach(button => {
  button.addEventListener("click", event => {
    event.preventDefault();
    event.stopPropagation();
    api("hide_window");
  });
});

// Frameless windows have no native resize border. Resize from the visible
// corner grip and send throttled dimensions to the Python window API.
document.querySelectorAll(".resize-grip").forEach(grip => {
  let drag = null;
  let pendingSize = null;
  let resizeTimer = null;

  const flushResize = () => {
    resizeTimer = null;
    if (!pendingSize) return;
    const { width, height } = pendingSize;
    pendingSize = null;
    api("resize_window", width, height);
  };

  grip.addEventListener("pointerdown", event => {
    if (event.button !== 0) return;
    event.preventDefault();
    api("start_resize");
  });

  grip.addEventListener("keydown", event => {
    const delta = event.shiftKey ? 64 : 24;
    const changes = { ArrowRight: [delta, 0], ArrowLeft: [-delta, 0], ArrowDown: [0, delta], ArrowUp: [0, -delta] };
    const change = changes[event.key];
    if (!change) return;
    event.preventDefault();
    api("resize_window", window.innerWidth + change[0], window.innerHeight + change[1]);
  });
});

/**
 * Рендерит markdown в container. highlight=true включает подсветку кода
 * (дорого на каждом токене, поэтому вызывается по завершении генерации).
 */
function renderMarkdownInto(container, text, highlight = false) {
  if (typeof marked === "undefined") {
    container.textContent = text || "";
    return;
  }
  const template = document.createElement("template");
  template.innerHTML = marked.parse(text || "");
  sanitizeTree(template.content);
  template.content.querySelectorAll("pre").forEach(pre => {
    const code = pre.querySelector("code");
    if (highlight && code && typeof hljs !== "undefined") {
      try { hljs.highlightElement(code); } catch (_) { /* best-effort */ }
    }
    const btn = document.createElement("button");
    btn.className = "copy-code-btn";
    btn.type = "button";
    btn.textContent = "Копировать";
    pre.style.position = "relative";
    pre.appendChild(btn);
  });
  container.replaceChildren(template.content);
}

// Делегирование: обработчик живёт на контейнере и переживает перерисовку.
document.addEventListener("click", event => {
  const btn = event.target.closest && event.target.closest(".copy-code-btn");
  if (!btn) return;
  const pre = btn.closest("pre");
  if (!pre) return;
  const code = pre.querySelector("code");
  const text = code ? code.innerText : pre.innerText.replace(/Копировать$|Скопировано!$/, "");
  navigator.clipboard.writeText(text).then(() => {
    btn.textContent = "Скопировано!";
    setTimeout(() => { btn.textContent = "Копировать"; }, 2000);
  }).catch(() => showToast("Не удалось скопировать"));
});

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// ── Экран установки ──────────────────────────────────────────────────────────
function showSetupScreen() {
  ensureWindowHeight(SETUP_MIN_HEIGHT, "setup");
  els.setup.classList.remove("hidden");
  els.main.classList.add("hidden");
  els.setup.classList.add("window-appear");
}

function showMainScreen() {
  if (!els.setup.classList.contains("hidden")) restoreWindowHeight("setup");
  els.setup.classList.add("hidden");
  els.main.classList.remove("hidden");
  els.main.classList.add("window-appear");
  els.input.focus();
}

/**
 * Вызывается из Python с состоянием установки.
 * @param {Object} setupState - {steps: [{id, label, status}], done, error}
 */
window.onSetupProgress = function(setupState) {
  if (!setupState) return;
  const steps = setupState.steps || [];

  // Плавный расчет общего прогресса с учетом % текущего шага
  let totalScore = 0;
  steps.forEach(s => {
    if (s.status === "done") totalScore += 1.0;
    else if (s.status === "running") totalScore += Math.max(0, Math.min(0.99, s.progress || 0.05));
  });
  const pct = Math.min(100, Math.round((totalScore / (steps.length || 1)) * 100));
  if (els.setupProgress) {
    els.setupProgress.style.width = `${pct}%`;
  }

  const icons = { pending: "○", running: "●", done: "✓", error: "✕" };

  steps.forEach((step, i) => {
    let row = els.setupSteps.querySelector(`[data-step-id="${step.id}"]`);
    if (!row) {
      row = document.createElement("div");
      row.className = "setup-step";
      row.setAttribute("data-step-id", step.id);
      row.style.animationDelay = `${i * 50}ms`;
      row.innerHTML = `
        <div class="step-icon ${step.status}" title="${step.status}">
          ${step.status === "running" ? "" : (icons[step.status] || "○")}
        </div>
        <span class="step-label">${escapeHtml(step.label)}</span>
      `;
      els.setupSteps.appendChild(row);
    } else {
      const icon = row.querySelector(".step-icon");
      if (icon) {
        icon.className = `step-icon ${step.status}`;
        icon.title = step.status;
        icon.textContent = step.status === "running" ? "" : (icons[step.status] || "○");
      }
      const label = row.querySelector(".step-label");
      if (label && label.textContent !== step.label) {
        label.textContent = step.label;
      }
    }
  });

  if (setupState.done) {
    if (els.setupProgress) els.setupProgress.style.width = "100%";
    if (els.setupError) els.setupError.classList.add("hidden");
    if (els.setupRetry) els.setupRetry.classList.add("hidden");
    setTimeout(showMainScreen, 600);
  } else if (setupState.error) {
    if (els.setupError) {
      els.setupError.textContent = setupState.error;
      els.setupError.classList.remove("hidden");
    }
    if (els.setupRetry) els.setupRetry.classList.remove("hidden");
    showToast(`Ошибка: ${setupState.error}`);
  } else {
    if (els.setupError) els.setupError.classList.add("hidden");
    if (els.setupRetry) els.setupRetry.classList.add("hidden");
  }
};

els.setupRetry?.addEventListener("click", () => {
  if (els.setupRetry) els.setupRetry.classList.add("hidden");
  if (els.setupError) els.setupError.classList.add("hidden");
  api("retry_setup");
});

// ── Чипы контекста ───────────────────────────────────────────────────────────
/**
 * Вызывается из Python когда контекст готов.
 */
window.onContext = function(ctx) {
  if (!ctx || ctx.type === "none") return;

  const icons = { files: "📁", text: "📝", screenshot: "🖼", window: "🪟" };
  const id = Date.now().toString();

  state.contextChips.push({ id, ctx });
  renderChips();
};

function renderChips() {
  els.contextChips.innerHTML = "";
  state.contextChips.forEach(({ id, ctx }, i) => {
    const chip = document.createElement("div");
    chip.className = "chip";
    chip.style.animationDelay = `${i * 30}ms`;
    const icon = { files: "📁", text: "📝", screenshot: "🖼", window: "🪟" }[ctx.type] || "💬";
    chip.innerHTML = `
      <span class="chip-icon">${icon}</span>
      <span class="chip-text">${escapeHtml(ctx.summary)}</span>
      <button class="chip-close" data-id="${id}" title="Убрать">✕</button>
    `;
    els.contextChips.appendChild(chip);
  });

  els.contextChips.querySelectorAll(".chip-close").forEach(btn => {
    btn.addEventListener("click", e => {
      const chipId = e.target.dataset.id;
      state.contextChips = state.contextChips.filter(c => c.id !== chipId);
      api("remove_context", chipId);
      renderChips();
    });
  });
}

// ── Поле ввода ───────────────────────────────────────────────────────────────
els.input?.addEventListener("input", () => {
  // Авто-рост поля
  els.input.style.height = "auto";
  els.input.style.height = Math.min(els.input.scrollHeight, 120) + "px";
});

els.input?.addEventListener("keydown", e => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
  if (e.key === "Escape") {
    if (state.generating) stopGeneration();
    else api("hide_window");
  }
  // / для полного списка команд
  if (e.key === "/" && document.activeElement !== els.input) {
    e.preventDefault();
    els.input.focus();
  }
});

document.addEventListener("keydown", e => {
  const active = document.activeElement;
  const typing = active && (active.matches("input, textarea, select") || active.isContentEditable);
  const settingsAreOpen = els.settingsPanel && !els.settingsPanel.classList.contains("hidden");
  if (typing || settingsAreOpen || e.ctrlKey || e.altKey || e.metaKey) return;
  const idx = state.quickCommands.findIndex(command => String(command.key || "").toLowerCase() === e.key.toLowerCase());
  if (idx >= 0 && e.key.length === 1) {
    e.preventDefault();
    triggerQuickCommand(idx);
  }
});

els.sendBtn?.addEventListener("click", sendMessage);

function sendMessage() {
  const text = els.input.value.trim();
  if (!text || state.generating) return;

  const ctxChips = state.contextChips;
  els.input.value = "";
  els.input.style.height = "auto";

  api("send_message", text, ctxChips.map(c => c.ctx));
}

function stopGeneration() {
  api("stop_generation");
  setGenerating(false);
  showToast("Генерация остановлена");
}

// ── Ответ (вызывается из Python) ──────────────────────────────────────────────

/**
 * Текст ответа без служебного блока контекста: маленькие модели иногда
 * дословно повторяют <untrusted_context>…</untrusted_context> из запроса.
 */
const CONTEXT_ECHO_RE = /<untrusted_context>[\s\S]*?(<\/untrusted_context>|$)/gi;
function visibleResponse() {
  return state.currentResponse.replace(CONTEXT_ECHO_RE, "").replace(/^\s+/, "");
}

window.onGenerationStart = function(info = {}) {
  setGenerating(true);
  state.currentResponse = "";
  state.currentThink = "";
  state.thinkStartTime = Date.now();
  state.saveable = !!info.saveable;
  enterAnswerMode();
  els.responseTitle.textContent = info.title || "";
  els.speedLabel.textContent = "";
  els.thinkBlock.classList.add("hidden");
  els.responseText.innerHTML = "";
  setResponseActionsEnabled(false);
};

window.onToken = function(token) {
  const scroller = els.responseScroll;
  // Автопрокрутка, только если пользователь не отмотал ответ вверх.
  const atBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 40;
  state.currentResponse += token;
  renderMarkdownInto(els.responseText, visibleResponse());
  if (atBottom) scroller.scrollTop = scroller.scrollHeight;
  scheduleAutoFit();
};

// ── Режим ответа и подгонка окна под текст ──────────────────────────────────
function enterAnswerMode() {
  if (!els.main.classList.contains("answer-mode")) {
    state.compactHeight = window.innerHeight;
    els.main.classList.add("answer-mode");
  }
  els.responseArea.classList.remove("hidden");
}

function exitAnswerMode() {
  if (state.generating) stopGeneration();
  els.main.classList.remove("answer-mode");
  els.responseArea.classList.add("hidden");
  els.responseText.innerHTML = "";
  state.currentResponse = "";
  state.saveable = false;
  if (state.compactHeight && window.innerHeight > state.compactHeight) {
    api("resize_window", 0, state.compactHeight);
  }
  state.compactHeight = null;
  els.input.focus();
}

function setResponseActionsEnabled(enabled) {
  [els.copyResponseBtn, els.pasteResponseBtn, els.replaceResponseBtn].forEach(btn => { if (btn) btn.disabled = !enabled; });
  els.saveResponseBtn?.classList.toggle("hidden", !(enabled && state.saveable));
}

const AUTO_FIT_MAX_SHARE = 0.85;  // не выше 85% экрана
let autoFitTimer = null;
function scheduleAutoFit() {
  if (autoFitTimer) return;
  autoFitTimer = setTimeout(() => { autoFitTimer = null; autoFitWindow(); }, 120);
}

/** Растим окно, пока ответ не помещается, — без масштабирования интерфейса. */
function autoFitWindow() {
  const scroller = els.responseScroll;
  if (!scroller || els.responseArea.classList.contains("hidden")) return;
  const overflow = scroller.scrollHeight - scroller.clientHeight;
  if (overflow <= 2) return;
  const maxHeight = Math.round((window.screen.availHeight || 900) * AUTO_FIT_MAX_SHARE);
  const target = Math.min(maxHeight, window.innerHeight + overflow + 4);
  if (target > window.innerHeight + 8) api("resize_window", 0, target);
}

els.newQueryBtn?.addEventListener("click", exitAnswerMode);

els.saveResponseBtn?.addEventListener("click", saveResponse);
function saveResponse() {
  if (!state.saveable || !state.currentResponse.trim()) return;
  Promise.resolve(api("save_response", visibleResponse())).then(res => {
    if (res && res.ok) showToast(`Сохранено: ${res.name}`);
    else showToast(res?.error || "Не удалось сохранить");
  });
}

// ── Масштаб текста ответа (Ctrl+колёсико, Ctrl+= / Ctrl+- / Ctrl+0) ─────────
// Меняем только размер текста ответа, а не масштаб всей страницы WebView.
const FONT_KEY = "contextai.responseFontSize";
let responseFontSize = Number(localStorage.getItem(FONT_KEY)) || 14;
function applyResponseFontSize(size) {
  responseFontSize = Math.max(10, Math.min(24, size));
  document.documentElement.style.setProperty("--response-font-size", `${responseFontSize}px`);
  localStorage.setItem(FONT_KEY, String(responseFontSize));
}
applyResponseFontSize(responseFontSize);
window.addEventListener("wheel", e => {
  if (!e.ctrlKey) return;
  e.preventDefault();
  applyResponseFontSize(responseFontSize + (e.deltaY < 0 ? 1 : -1));
}, { passive: false });
document.addEventListener("keydown", e => {
  if (!e.ctrlKey || e.altKey) return;
  if (e.key === "=" || e.key === "+") { e.preventDefault(); applyResponseFontSize(responseFontSize + 1); }
  else if (e.key === "-") { e.preventDefault(); applyResponseFontSize(responseFontSize - 1); }
  else if (e.key === "0") { e.preventDefault(); applyResponseFontSize(14); }
  else if (e.code === "KeyS") { e.preventDefault(); saveResponse(); }
  else if (e.shiftKey && e.code === "KeyC" && state.currentResponse) {
    e.preventDefault();
    els.copyResponseBtn?.click();
  }
});

window.onThink = function(thinkText) {
  state.currentThink += thinkText;
  els.thinkBlock.classList.remove("hidden");
  els.thinkContent.textContent = state.currentThink;
  els.thinkLabel.textContent = "Думаю…";
};

window.onGenerationDone = function(stats) {
  setGenerating(false);
  setResponseActionsEnabled(!!state.currentResponse.trim());
  renderMarkdownInto(els.responseText, visibleResponse(), true);
  scheduleAutoFit();

  // Финализируем блок рассуждений
  if (state.currentThink) {
    const secs = Math.round((Date.now() - state.thinkStartTime) / 1000);
    els.thinkLabel.textContent = `Рассуждение · ${secs} с`;
    els.thinkDot?.classList.add("hidden");
    // Сворачиваем
    collapseThink();
  }

  // Скорость
  if (stats && stats.tokens_per_sec) {
    els.speedLabel.textContent = `${stats.tokens_per_sec} ток/с`;
  }
};

window.onGenerationError = function(msg) {
  setGenerating(false);
  setResponseActionsEnabled(!!state.currentResponse.trim());
  if (!state.currentResponse.trim() && !state.currentThink) exitAnswerMode();
  showToast(msg);
};

function setGenerating(v) {
  state.generating = v;
  els.sendBtn.disabled = v;
  els.progressBar.classList.toggle("hidden", !v);
  els.stopBtn.style.display = v ? "grid" : "none";
}

// ── Think блок ───────────────────────────────────────────────────────────────
function collapseThink() {
  els.thinkContent.classList.add("collapsed");
  els.thinkToggle.classList.add("collapsed");
  state.thinkExpanded = false;
}

els.thinkHeader?.addEventListener("click", () => {
  state.thinkExpanded = !state.thinkExpanded;
  els.thinkContent.classList.toggle("collapsed", !state.thinkExpanded);
  els.thinkToggle.classList.toggle("collapsed", !state.thinkExpanded);
});

// ── Действия над ответом ─────────────────────────────────────────────────────
els.stopBtn?.addEventListener("click", stopGeneration);

els.copyResponseBtn?.addEventListener("click", () => {
  navigator.clipboard.writeText(visibleResponse());
  showToast("Скопировано");
});

els.pasteResponseBtn?.addEventListener("click", () => {
  api("paste_to_source_window", visibleResponse());
});

els.replaceResponseBtn?.addEventListener("click", () => {
  api("replace_selection", visibleResponse());
});

// ── Подтверждение ────────────────────────────────────────────────────────────
window.showConfirm = function(message, options = {}) {
  return new Promise((resolve, reject) => {
    state.pendingConfirm = { resolve, reject };
    els.confirmMessage.textContent = message;
    // «Выполнить все» — только для создания папок/файлов (без перезаписи).
    els.confirmAll?.classList.toggle("hidden", !options.allowAll);
    els.confirmPanel.classList.remove("hidden");
  });
};

els.confirmAll?.addEventListener("click", () => {
  els.confirmPanel.classList.add("hidden");
  if (state.pendingConfirm) state.pendingConfirm.resolve("all");
  state.pendingConfirm = null;
});

/** Закрыть открытый диалог подтверждения как «Отмена» (например, при остановке генерации). */
window.cancelConfirm = function() {
  els.confirmPanel.classList.add("hidden");
  if (state.pendingConfirm) state.pendingConfirm.resolve(false);
  state.pendingConfirm = null;
};

els.confirmOk?.addEventListener("click", () => {
  els.confirmPanel.classList.add("hidden");
  if (state.pendingConfirm) state.pendingConfirm.resolve(true);
  state.pendingConfirm = null;
});

els.confirmCancel?.addEventListener("click", () => {
  els.confirmPanel.classList.add("hidden");
  if (state.pendingConfirm) state.pendingConfirm.resolve(false);
  state.pendingConfirm = null;
});

// ── Нижняя строка ─────────────────────────────────────────────────────────────
els.thinkToggleBtn?.addEventListener("click", () => {
  const next = !state.deepThinking;
  api("set_deep_thinking", next).then(result => {
    if (!result?.ok) return showToast(result?.error || "Не удалось сохранить режим ответа");
    state.deepThinking = next;
    els.thinkToggleBtn.classList.toggle("active", next);
    showToast(next ? "Глубокое рассуждение включено" : "Быстрый ответ");
  }).catch(() => showToast("Не удалось сохранить режим ответа"));
});

els.screenshotBtn?.addEventListener("click", () => {
  const next = !state.seeWindow;
  api("set_see_window", next).then(result => {
    if (!result?.ok) return showToast("Не удалось сохранить настройку захвата экрана");
    state.seeWindow = next;
    els.screenshotBtn.classList.toggle("active", next);
    showToast(next ? "Захват экрана включён" : "Захват экрана выключен");
  }).catch(() => showToast("Не удалось сохранить настройку захвата экрана"));
});

els.pinBtn?.addEventListener("click", () => {
  state.pinned = !state.pinned;
  els.pinBtn.classList.toggle("active", state.pinned);
  api("set_pinned", state.pinned);
});

// ── Настройки ─────────────────────────────────────────────────────────────────
els.settingsBtn?.addEventListener("click", openSettings);
document.addEventListener("keydown", e => {
  if (e.ctrlKey && e.key === ",") {
    e.preventDefault();
    openSettings();
  }
});

els.settingsCloseBtn?.addEventListener("click", closeSettings);

function openSettings() {
  if (windowBlurTimer !== null) {
    clearTimeout(windowBlurTimer);
    windowBlurTimer = null;
  }
  els.settingsPanel.classList.remove("hidden");
  // Компактному окну настроек мало места — временно увеличиваем его.
  ensureWindowHeight(SETTINGS_MIN_HEIGHT, "settings");
  api("get_settings").then(renderSettings);
}

function closeSettings() {
  els.settingsPanel.classList.add("hidden");
  restoreWindowHeight("settings");
}

const SETTINGS_MIN_HEIGHT = 560;
const SETUP_MIN_HEIGHT = 440;
const savedHeights = {};
function ensureWindowHeight(minHeight, reason) {
  if (window.innerHeight >= minHeight) return;
  savedHeights[reason] = window.innerHeight;
  api("resize_window", 0, minHeight);
}
function restoreWindowHeight(reason) {
  const height = savedHeights[reason];
  delete savedHeights[reason];
  if (height) api("resize_window", 0, height);
}

function renderSettings(cfg) {
  if (!cfg) return;
  state.settings = cfg;
  const body = els.settingsBody;
  body.innerHTML = "";

  // ── Модель и железо ─────────────────────────────────────────────────────
  const secModel = section("Модель и железо");
  secModel.appendChild(toggleRow("Автонастройка под железо", "auto_hardware", cfg,
    "Подбирает размер контекста и параметры модели для этого компьютера."));
  secModel.appendChild(selectRow("Режим железа", "hardware_mode", [
    ["auto", "Авто"], ["eco", "Экономный"], ["max", "Максимум"], ["manual", "Вручную"],
  ], cfg));

  // Список моделей
  api("list_models").then(models => {
    state.models = models || [];
    const modelDiv = document.createElement("div");
    modelDiv.style.display = "flex";
    modelDiv.style.flexDirection = "column";
    modelDiv.style.gap = "4px";

    state.models.forEach(m => {
      const row = document.createElement("div");
      row.className = "model-list-item";
      const sizeMb = m.size ? Math.round(m.size / 1024 / 1024) : 0;
      const isActive = m.name === cfg.model;
      const caps = m.details?.families ? `(${m.details.families.join(", ")})` : "";
      row.innerHTML = `
        <span class="model-name">${escapeHtml(m.name)}${isActive ? " ✓" : ""}</span>
        <span class="model-size">${sizeMb} МБ</span>
        <span class="model-caps">${caps}</span>
        ${!isActive ? `<button class="btn-sm" data-model="${escapeHtml(m.name)}">Выбрать</button>` : ""}
        <button class="btn-sm danger" data-delete="${escapeHtml(m.name)}">Удалить</button>
      `;
      modelDiv.appendChild(row);
    });
    secModel.appendChild(modelDiv);

    // Кнопки
    const btns = document.createElement("div");
    btns.style.display = "flex";
    btns.style.gap = "8px";
    btns.style.flexWrap = "wrap";

    const pullInput = inputEl("text", "", "имя модели для загрузки");
    const pullBtn = btnSm("Скачать", "primary");
    pullBtn.addEventListener("click", () => {
      const name = pullInput.value.trim();
      if (!name) return;
      api("pull_model", name);
      showToast(`Загрузка ${name}…`);
    });
    btns.appendChild(pullInput);
    btns.appendChild(pullBtn);
    btns.appendChild(btnSm("Импорт GGUF", "", async () => {
      const selected = await api("import_gguf");
      if (selected?.status !== "selected") return;
      const file = selected.path.split(/[\\/]/).pop();
      const suggested = file.replace(/\.gguf$/i, "").replace(/[^a-zA-Z0-9._-]+/g, "-").toLowerCase();
      const name = window.prompt("Имя модели в Ollama:", suggested);
      if (name) { await api("confirm_import_gguf", selected.path, name); showToast("Импорт GGUF запущен…"); }
    }));
    secModel.appendChild(btns);

    // Делегируем клики по кнопкам модели
    modelDiv.addEventListener("click", e => {
      if (e.target.dataset.model) {
        const selectedModel = e.target.dataset.model;
        e.target.disabled = true;
        api("set_model", selectedModel).then(result => {
          if (!result?.ok) throw new Error(result?.error || "Не удалось выбрать модель");
          els.modelLabel.title = `ContextAI · ${result.model}`;
          state.settings.model = result.model;
          if (result.capabilities) window.updateModelCapabilities(result.capabilities);
          showToast(`Модель: ${result.model}`);
          openSettings();
        }).catch(error => {
          e.target.disabled = false;
          showToast(error?.message || "Не удалось выбрать модель");
        });
      }
      if (e.target.dataset.delete) {
        const modelName = e.target.dataset.delete;
        window.showConfirm(`Удалить модель «${modelName}» из Ollama?`).then(async approved => {
          if (!approved) return;
          const result = await api("delete_model", modelName);
          if (result) { showToast(`Удалена: ${modelName}`); setTimeout(openSettings, 500); }
          else showToast(`Не удалось удалить ${modelName}`);
        });
      }
    });
  });

  // Блок железа
  api("get_hardware_info").then(hw => {
    if (!hw) return;
    const box = document.createElement("div");
    box.className = "hw-info-box";
    box.innerHTML = `
      <b>GPU:</b> ${escapeHtml(hw.gpu?.name || "Нет")} ${hw.gpu?.vram_total_mb ? `(${Math.round(hw.gpu.vram_total_mb/1024)} ГБ VRAM)` : ""}<br>
      <b>ОЗУ:</b> ${Math.round(hw.ram_total_mb/1024)} ГБ (свободно: ${Math.round(hw.ram_free_mb/1024)} ГБ)<br>
      <b>Ядра:</b> ${hw.physical_cores} физ. / ${hw.logical_cores} логич.<br>
      <b>Режим сервера:</b> ${escapeHtml(cfg.server_mode || "—")}<br>
      <b>Профиль:</b> num_ctx=${cfg.profile?.num_ctx || cfg.num_ctx}, keep_alive=${cfg.profile?.keep_alive || cfg.keep_alive}<br>
      ${cfg.hw_speed ? `<b>Скорость:</b> ≈ ${cfg.hw_speed} ток/с` : ""}
    `;
    secModel.appendChild(box);

    const recalcBtn = btnSm("Перенастроить", "primary", () => {
      api("recalibrate");
      showToast("Перенастройка запущена…");
    });
    secModel.appendChild(recalcBtn);
  });

  body.appendChild(secModel);

  // ── Интеграция с Проводником ───────────────────────────────────────────
  const secExplorer = section("Проводник Windows");
  secExplorer.appendChild(toggleRow("Подменю «ContextAI» в Проводнике", "context_menu_enabled", cfg,
    "ПКМ по файлам, папке или фону папки → действие выполняется сразу. Какие команды показывать — на вкладке «Команды» (флажок ПКМ)."));
  secExplorer.appendChild(win11MenuRow());
  body.appendChild(secExplorer);

  // ── Параметры модели ─────────────────────────────────────────────────────
  if (!cfg.auto_hardware) {
    const secParams = section("Параметры генерации");

    secParams.appendChild(slider("Температура", "temperature", 0, 2, 0.05, cfg, "Уровень креативности. Ниже — строже и точнее, выше — больше случайности"));
    secParams.appendChild(slider("Размер контекста", "num_ctx", 2048, 32768, 256, cfg, "Объём памяти модели. Больше значение — длиннее история, но выше расход памяти"));
    secParams.appendChild(slider("Штраф за повторения", "repeat_penalty", 1, 2, 0.05, cfg, "Защита от зацикливания"));
    secParams.appendChild(selectRow("Время хранения модели", "keep_alive", [
      ["0", "Не удерживать"], ["2m", "2 минуты"], ["5m", "5 минут"], ["10m", "10 минут"], ["30m", "30 минут"], ["60m", "60 минут"],
    ], cfg, "Дольше — быстрее старт следующих запросов, но больше занята видеопамять."));
    secParams.appendChild(slider("top_p", "top_p", 0, 1, 0.05, cfg, "Ширина выбора слов"));
    secParams.appendChild(numInput("top_k", "top_k", cfg, "Ширина выбора слов (число)"));
    secParams.appendChild(numInput("seed", "seed", cfg, "Фиксированное число даёт повторяемые ответы (-1 = случайно)"));
    secParams.appendChild(numInput("Лимит ответа (токены)", "num_predict", cfg, "Максимальная длина ответа (-1 = без лимита)"));

    const sysProw = document.createElement("div");
    sysProw.className = "settings-row";
    sysProw.style.flexDirection = "column";
    sysProw.style.alignItems = "stretch";
    sysProw.innerHTML = `<label>Системный промпт</label>`;
    const sysTA = document.createElement("textarea");
    sysTA.className = "settings-input settings-textarea";
    sysTA.value = cfg.system_prompt || "";
    sysTA.addEventListener("change", () => api("set_setting", "system_prompt", sysTA.value));
    const sysReset = btnSm("Сбросить", "", () => {
      api("reset_system_prompt").then(v => { sysTA.value = v; });
    });
    sysProw.appendChild(sysTA);
    sysProw.appendChild(sysReset);
    secParams.appendChild(sysProw);

    body.appendChild(secParams);
  }

  // ── Поведение ────────────────────────────────────────────────────────────
  const secBehav = section("Поведение");
  secBehav.appendChild(selectRow("Тема оформления", "theme", [
    ["system", "Как в Windows"], ["light", "Светлая"], ["dark", "Тёмная"],
  ], cfg, "Тема меняется сразу и сохраняется для следующих запусков."));

  secBehav.appendChild(toggleRow("Запускать с Windows (в трее)", "autostart", cfg,
    "Окно открывается мгновенно. Модель при этом не загружается заранее."));
  secBehav.appendChild(toggleRow("Не держать модель в видеопамяти", "share_gpu", cfg,
    "Освобождать память через 5 минут простоя, чтобы не мешать другим ИИ-задачам. Модель прогревается, когда открывается окно."));
  secBehav.appendChild(toggleRow("Скрывать при потере фокуса", "hide_on_focus_loss", cfg));
  secBehav.appendChild(toggleRow("Анимации", "animations", cfg));
  secBehav.appendChild(toggleRow("Захват экрана по умолчанию", "see_window_default", cfg));
  secBehav.appendChild(toggleRow("Сохранять историю чатов", "history_enabled", cfg));

  // Горячая клавиша — только если глобальные хоткеи включены в config.json
  // (по умолчанию ContextAI вызывается из меню ПКМ и трея).
  if (cfg.hotkeys_enabled) {
    const hkRow = document.createElement("div");
    hkRow.className = "settings-row";
    hkRow.innerHTML = `<label>Горячая клавиша</label>`;
    const hkInput = inputEl("text", `${(cfg.hotkey?.modifiers || []).join("+")}+${cfg.hotkey?.key || "space"}`, "");
    const currentHotkey = hkInput.value;
    hkInput.readOnly = true;
    hkInput.addEventListener("focus", () => {
      hkInput.value = "Нажмите сочетание…";
    });
    hkInput.addEventListener("blur", () => {
      if (hkInput.value === "Нажмите сочетание…") hkInput.value = currentHotkey;
    });
    hkInput.addEventListener("keydown", e => captureHotkey(e, hkInput));
    hkRow.appendChild(hkInput);
    secBehav.appendChild(hkRow);
  }

  const clearHistoryBtn = btnSm("Очистить историю", "danger", () => {
    api("clear_history");
    showToast("История очищена");
  });
  secBehav.appendChild(clearHistoryBtn);

  secBehav.appendChild(appInfoRow());
  body.appendChild(secBehav);

  // ── Безопасность ─────────────────────────────────────────────────────────
  const secSec = section("Безопасность");
  secSec.appendChild(toggleRow("Разрешить инструменты изменения файлов", "tools_modify_enabled", cfg,
    "По умолчанию выключено. Включение позволяет перемещать и удалять файлы."));

  const wlLabel = document.createElement("label");
  wlLabel.style.fontSize = "13px";
  wlLabel.textContent = "Белый список папок (по одной на строку):";
  const wlTA = document.createElement("textarea");
  wlTA.className = "settings-input settings-textarea";
  wlTA.value = (cfg.whitelist_roots || []).join("\n");
  wlTA.addEventListener("change", () => {
    const list = wlTA.value.split("\n").map(s => s.trim()).filter(Boolean);
    api("set_setting", "whitelist_roots", list);
  });
  secSec.appendChild(wlLabel);
  secSec.appendChild(wlTA);
  body.appendChild(secSec);

  // ── Быстрые команды ──────────────────────────────────────────────────────
  const secQC = section("Быстрые команды");
  const qcTable = document.createElement("div");
  (cfg.quick_commands || []).forEach((cmd, i) => {
    const row = document.createElement("div");
    row.className = "quick-cmd-row";
    row.innerHTML = `
      <div class="quick-cmd-line">
        <input class="settings-input quick-cmd-key-input" value="${escapeHtml(cmd.key || "")}" maxlength="1" data-idx="${i}" data-field="key" title="Клавиша в окне" />
        <input class="settings-input quick-cmd-name" value="${escapeHtml(cmd.name)}" data-idx="${i}" data-field="name" title="Название" />
        <label class="quick-cmd-flag" title="Показывать в подменю ContextAI в Проводнике">
          <input type="checkbox" data-idx="${i}" data-field="menu" ${cmd.menu ? "checked" : ""}/> ПКМ
        </label>
        <select class="settings-input quick-cmd-thinking" data-idx="${i}" data-field="deep_thinking" title="Режим ответа">
          <option value="false" ${cmd.deep_thinking ? "" : "selected"}>Быстро</option>
          <option value="true" ${cmd.deep_thinking ? "selected" : ""}>Глубоко</option>
        </select>
      </div>
      <textarea class="settings-input quick-cmd-prompt" rows="2" data-idx="${i}" data-field="prompt" title="Текст запроса: {context}, {selection}, {files}, {files_content}">${escapeHtml(cmd.prompt)}</textarea>
    `;
    const actions = document.createElement("div");
    actions.className = "quick-cmd-actions";
    const up = btnSm("↑", "", () => moveQuickCommand(i, -1)); up.disabled = i === 0; up.title = "Выше";
    const down = btnSm("↓", "", () => moveQuickCommand(i, 1)); down.disabled = i === (cfg.quick_commands || []).length - 1; down.title = "Ниже";
    const remove = btnSm("×", "danger", () => removeQuickCommand(i)); remove.title = "Удалить команду";
    actions.append(up, down, remove);
    row.querySelector(".quick-cmd-line").appendChild(actions);
    qcTable.appendChild(row);
  });
  qcTable.addEventListener("change", e => {
    const { idx, field } = e.target.dataset;
    if (idx !== undefined) {
      const cmds = [...(cfg.quick_commands || [])];
      const value = field === "deep_thinking" ? e.target.value === "true"
        : field === "menu" ? e.target.checked : e.target.value;
      cmds[parseInt(idx)] = { ...cmds[parseInt(idx)], [field]: value };
      cfg.quick_commands = cmds;
      state.quickCommands = cmds;
      api("set_setting", "quick_commands", cmds);
      renderQuickCommands(cmds);
    }
  });
  secQC.appendChild(qcTable);
  secQC.appendChild(btnSm("Добавить команду", "", () => {
    const cmds = [...(cfg.quick_commands || [])];
    const used = new Set(cmds.map(command => String(command.key || "")));
    const key = Array.from({length: 9}, (_, i) => String(i + 1)).find(candidate => !used.has(candidate)) || "";
    cmds.push({ id: `cmd${Date.now()}`, name: "Новая команда", prompt: "", key, deep_thinking: false });
    cfg.quick_commands = cmds; state.quickCommands = cmds;
    api("set_setting", "quick_commands", cmds);
    renderQuickCommands(cmds);
    renderSettings(cfg);
  }));
  body.appendChild(secQC);

  // ── Расширения ───────────────────────────────────────────────────────────
  const secExt = section("Расширения");
  const libraryForm = document.createElement("div");
  libraryForm.className = "extension-form";
  const libraryPath = inputEl("text", cfg.extension_library_path || "", "Папка резервных копий скилов и MCP");
  const browseLibrary = btnSm("Выбрать папку", "", async () => {
    const selected = await api("choose_extension_library_folder");
    if (selected?.status === "selected") libraryPath.value = selected.path;
    else if (selected?.status === "error") showToast(selected.error || "Не удалось выбрать папку");
  });
  const saveLibrary = btnSm("Сохранить путь", "primary", async () => {
    const path = libraryPath.value.trim();
    if (!path) return showToast("Укажите папку с резервными копиями");
    const result = await api("set_setting", "extension_library_path", path);
    if (!result?.ok) return showToast(result?.error || "Не удалось сохранить папку");
    showToast("Папка библиотеки сохранена");
  });
  libraryForm.append(libraryPath, browseLibrary, saveLibrary);
  secExt.appendChild(libraryForm);
  const libraryHelp = document.createElement("div");
  libraryHelp.className = "settings-desc";
  libraryHelp.textContent = "После настройки можно попросить модель найти скил или MCP по имени и добавить его. Подключение MCP и установка требуют подтверждения.";
  secExt.appendChild(libraryHelp);
  secExt.appendChild(btnSm("Добавить скил (.py, .md)", "primary", async () => {
    const selected = await api("add_skill");
    if (selected?.status !== "confirm") {
      if (selected?.status === "error") showToast(selected.error);
      return;
    }
    const isMd = selected?.ext === ".md" || selected?.kind === "prompt_skill";
    const msg = isMd
      ? `Скил «${selected.name}» (.md) — инструкция системного контекста (Prompt Skill). Добавить этот скил?`
      : `Скил «${selected.name}» — Python-код, который сможет выполнять действия на компьютере. Импортировать и доверять файлу?\nSHA256: ${selected.sha256}`;
    const approved = await window.showConfirm(msg);
    if (!approved) return;
    const result = await api("confirm_skill_import", selected.path, selected.sha256, true);
    if (result?.ok) {
      if (result.kind === "prompt_skill") {
        showToast(`Инструкция «${result.name}» (.md) добавлена`);
      } else {
        showToast(`Скил добавлен: ${result.tools} инструментов`);
      }
      api("get_settings").then(renderSettings);
    }
    else showToast(result?.error || "Не удалось загрузить скил");
  }));
  const mcpForm = document.createElement("div");
  mcpForm.className = "extension-form";
  const mcpName = inputEl("text", "", "Имя сервера");
  const mcpUrl = inputEl("url", "", "HTTP URL MCP (необязательно)");
  const mcpCommand = inputEl("text", "", "Команда запуска, например npx");
  const mcpArgs = inputEl("text", "[]", 'Аргументы JSON, например ["-y","@modelcontextprotocol/server-filesystem","C:\\Users\\..."]');
  mcpForm.append(mcpName, mcpUrl, mcpCommand, mcpArgs);
  mcpForm.appendChild(btnSm("Подключить MCP", "", async () => {
    if (!mcpName.value.trim() || (!mcpUrl.value.trim() && !mcpCommand.value.trim())) return showToast("Укажите имя и команду или HTTP URL MCP-сервера");
    try { JSON.parse(mcpArgs.value || "[]"); } catch { return showToast("Аргументы должны быть корректным JSON-массивом"); }
    const target = mcpUrl.value.trim() || `локальную команду «${mcpCommand.value}»`;
    const approved = await window.showConfirm(`ContextAI подключится к ${target}. Данные инструмента будут доступны модели. Продолжить?`);
    if (!approved) return;
    await api("add_mcp_server", mcpName.value, mcpCommand.value, mcpArgs.value || "[]", mcpUrl.value.trim());
  }));
  secExt.appendChild(mcpForm);
  const extensionList = document.createElement("div");
  extensionList.className = "extension-list";
  const statusLine = document.createElement("div");
  statusLine.className = "settings-desc extension-count";
  statusLine.textContent = "Загружаю состояние инструментов…";
  secExt.appendChild(statusLine);
  const addExtensionRow = (label, kind, item, isConnected = false) => {
    const row = document.createElement("div"); row.className = "extension-item";
    const name = kind === "prompt_skill" ? item.folder : (item.name || item.file);
    const info = document.createElement("div"); info.className = "extension-item-info";
    const title = document.createElement("span"); title.textContent = label;
    const status = document.createElement("small");
    const isEnabled = item.enabled !== false;
    status.textContent = kind === "mcp" ? (isConnected ? "Подключён" : isEnabled ? "Не подключён" : "Выключен") : (isEnabled ? "Включён" : "Выключен");
    info.append(title, status);
    const actions = document.createElement("div"); actions.className = "extension-item-actions";
    const enable = btnSm(kind === "mcp" && isEnabled && !isConnected ? "Переподключить" : isEnabled && (kind !== "mcp" || isConnected) ? "Выключить" : "Включить", "", async () => {
      const result = await api("set_extension_enabled", kind, name, !isEnabled || (kind === "mcp" && isEnabled && !isConnected));
      if (!result?.ok) return showToast(result?.error || "Не удалось изменить состояние расширения");
      if (result.pending) { showToast(`Подключение ${name}…`); setTimeout(() => api("get_settings").then(renderSettings), 1200); }
      else { showToast(isEnabled ? "Расширение выключено" : "Расширение включено"); api("get_settings").then(renderSettings); }
    });
    actions.appendChild(enable);
    const remove = btnSm("Удалить", "danger", async () => {
      const result = await api("remove_extension", kind, name);
      if (result?.ok) { showToast(kind === "mcp" ? "MCP-сервер удалён" : "Скил удалён"); api("get_settings").then(renderSettings); }
      else showToast(result?.error || "Не удалось удалить расширение");
    });
    actions.appendChild(remove);
    row.append(info, actions); extensionList.appendChild(row);
  };
  (cfg.skills || []).forEach(item => addExtensionRow(`Скил · ${item.name || item.file}`, "skill", item));
  (cfg.prompt_skills || []).forEach(item => addExtensionRow(`Инструкция · ${item.name || item.folder}`, "prompt_skill", item));
  api("get_extension_status").then(status => {
    const connected = new Set(status?.connected_mcp || []);
    (cfg.mcp_servers || []).forEach(item => addExtensionRow(`MCP · ${item.name}${item.url ? " · HTTP" : " · stdio"}`, "mcp", item, connected.has(item.name)));
    statusLine.textContent = `Инструментов: ${status?.active_tools ?? 0}/${status?.tool_limit ?? 8} активно · доступно ${status?.available_tools ?? 0}`;
  }).catch(() => {
    (cfg.mcp_servers || []).forEach(item => addExtensionRow(`MCP · ${item.name}`, "mcp", item, false));
    statusLine.textContent = "Не удалось получить состояние инструментов";
  });
  if (!(cfg.skills || []).length && !(cfg.prompt_skills || []).length && !(cfg.mcp_servers || []).length) {
    const empty = document.createElement("div"); empty.className = "settings-desc"; empty.textContent = "Расширения пока не добавлены";
    extensionList.appendChild(empty);
  }
  secExt.appendChild(extensionList);
  body.appendChild(secExt);
  arrangeSettingsTabs(body);
}

// ── Хелперы для настроек ─────────────────────────────────────────────────────
const SETTINGS_TABS = [
  ["main", "Основное", ["Поведение", "Проводник Windows"]],
  ["commands", "Команды", ["Быстрые команды"]],
  ["model", "Модель", ["Модель и железо", "Параметры генерации"]],
  ["access", "Доступ", ["Безопасность"]],
  ["extensions", "Расширения", ["Расширения"]],
];

/** Разложить готовые секции настроек по вкладкам: на экране только одна тема. */
function arrangeSettingsTabs(body) {
  const sections = Array.from(body.querySelectorAll(":scope > .settings-section"));
  const bar = document.createElement("div");
  bar.className = "settings-tabs";
  bar.setAttribute("role", "tablist");
  const active = SETTINGS_TABS.some(([id]) => id === state.settingsTab) ? state.settingsTab : "main";
  SETTINGS_TABS.forEach(([id, label, titles]) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "settings-tab";
    btn.textContent = label;
    btn.setAttribute("role", "tab");
    btn.dataset.tab = id;
    bar.appendChild(btn);
    sections.forEach(sec => {
      const title = sec.querySelector(".settings-section-title")?.textContent;
      if (titles.includes(title)) sec.dataset.tab = id;
    });
  });
  const show = id => {
    state.settingsTab = id;
    bar.querySelectorAll(".settings-tab").forEach(b => b.classList.toggle("active", b.dataset.tab === id));
    sections.forEach(sec => sec.classList.toggle("hidden", (sec.dataset.tab || "main") !== id));
    body.scrollTop = 0;
  };
  bar.addEventListener("click", e => {
    const btn = e.target.closest(".settings-tab");
    if (btn) show(btn.dataset.tab);
  });
  body.prepend(bar);
  show(active);
}

function section(title) {
  const div = document.createElement("div");
  div.className = "settings-section";
  const h = document.createElement("div");
  h.className = "settings-section-title";
  h.textContent = title;
  div.appendChild(h);
  return div;
}

/** Какая копия программы запущена: версия, дата файла и путь к exe. */
function appInfoRow() {
  const row = document.createElement("div");
  row.className = "settings-desc";
  row.style.overflowWrap = "anywhere";
  row.style.userSelect = "text";
  // Старый exe не знает get_app_info — это и есть признак старой копии.
  const outdated = "Запущена старая копия программы: интерфейс новее, чем exe.";
  api("get_app_info").then(info => {
    if (!info || !info.exe) { row.textContent = outdated; return; }
    const built = info.built_ms ? new Date(info.built_ms).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" }) : "—";
    row.textContent = `ContextAI ${info.version} · файл от ${built} · ${info.exe}`;
  }).catch(() => { row.textContent = outdated; });
  return row;
}

/** Подменю в главном меню Windows 11: состояние и кнопка установки/удаления. */
function win11MenuRow() {
  const row = document.createElement("div");
  row.className = "settings-row hidden";
  const info = document.createElement("div");
  info.style.flex = "1";
  const title = document.createElement("div");
  title.style.fontSize = "13px";
  title.textContent = "Главное меню Windows 11";
  const desc = document.createElement("div");
  desc.className = "settings-desc";
  info.append(title, desc);
  let installed = false;
  const button = btnSm("", "", () => {
    const install = !installed;
    button.disabled = true;
    desc.textContent = "Подтвердите запрос администратора Windows…";
    api("win11_menu_action", install).catch(() => refresh());
  });
  row.append(info, button);

  function refresh() {
    return api("win11_menu_status").then(status => {
      if (!status || !status.supported) return;
      installed = !!status.installed;
      row.classList.remove("hidden");
      button.textContent = installed ? "Удалить" : "Установить";
      button.disabled = !!status.busy || !status.available;
      desc.textContent = !status.available
        ? "Нет файлов меню. Соберите программу через build.bat."
        : status.busy
          ? "Подтвердите запрос администратора Windows…"
          : installed
            ? "Установлено: «ContextAI ▸» на первом уровне меню ПКМ. Команды с флажком «ПКМ» обновляются сразу."
            : "Показывать «ContextAI ▸» сразу, без «Показать дополнительные параметры». Windows попросит разрешение администратора, чтобы доверять сертификату ContextAI.";
    }).catch(() => {});
  }
  window.onWin11MenuChanged = refresh;
  refresh();
  return row;
}

function toggleRow(label, key, cfg, desc) {
  const row = document.createElement("div");
  row.className = "settings-row";
  const lbl = document.createElement("div");
  lbl.style.flex = "1";
  lbl.innerHTML = `<div style="font-size:13px">${escapeHtml(label)}</div>${desc ? `<div class="settings-desc">${escapeHtml(desc)}</div>` : ""}`;

  const toggle = document.createElement("label");
  toggle.className = "toggle";
  const inp = document.createElement("input");
  inp.type = "checkbox";
  inp.checked = !!cfg[key];
  inp.addEventListener("change", () => {
    const requested = inp.checked;
    api("set_setting", key, requested).then(result => {
      if (!result?.ok) { inp.checked = !requested; showToast(result?.error || `Не удалось изменить «${label}»`); }
      else if (key === "auto_hardware") api("get_settings").then(renderSettings);
    }).catch(() => { inp.checked = !requested; showToast(`Не удалось изменить «${label}»`); });
  });
  const track = document.createElement("div");
  track.className = "toggle-track";
  const thumb = document.createElement("div");
  thumb.className = "toggle-thumb";
  toggle.append(inp, track, thumb);
  row.append(lbl, toggle);
  return row;
}

function selectRow(label, key, options, cfg, desc) {
  const row = document.createElement("div");
  row.className = "settings-row";
  const text = document.createElement("div"); text.style.flex = "1";
  text.innerHTML = `<div style="font-size:13px">${escapeHtml(label)}</div>${desc ? `<div class="settings-desc">${escapeHtml(desc)}</div>` : ""}`;
  const select = document.createElement("select");
  select.className = "settings-input settings-select";
  for (const [value, title] of options) {
    const option = document.createElement("option");
    option.value = value; option.textContent = title; select.appendChild(option);
  }
  select.value = String(cfg[key] ?? options[0]?.[0] ?? "");
  select.addEventListener("change", async () => {
    const result = await api("set_setting", key, select.value);
    if (!result?.ok) { showToast(result?.error || `Не удалось изменить «${label}»`); return; }
    if (key === "hardware_mode") api("get_settings").then(renderSettings);
    if (key === "theme") applyTheme(select.value);
  });
  row.append(text, select);
  return row;
}

function slider(label, key, min, max, step, cfg, desc) {
  const row = document.createElement("div");
  row.className = "settings-row";
  row.style.flexDirection = "column";
  row.style.alignItems = "stretch";
  row.style.gap = "4px";

  const topRow = document.createElement("div");
  topRow.style.display = "flex";
  topRow.style.justifyContent = "space-between";
  const lbl = document.createElement("span");
  lbl.style.fontSize = "13px";
  lbl.textContent = label;
  const val = document.createElement("span");
  val.style.fontSize = "12px";
  val.style.color = "var(--text-muted)";
  val.textContent = cfg[key] ?? min;
  topRow.append(lbl, val);

  const inp = document.createElement("input");
  inp.type = "range";
  inp.className = "settings-slider";
  inp.min = min; inp.max = max; inp.step = step;
  inp.value = cfg[key] ?? min;
  inp.addEventListener("input", () => {
    val.textContent = inp.value;
    api("set_setting", key, parseFloat(inp.value));
  });

  if (desc) {
    const d = document.createElement("div");
    d.className = "settings-desc";
    d.textContent = desc;
    row.append(topRow, inp, d);
  } else {
    row.append(topRow, inp);
  }
  return row;
}

function numInput(label, key, cfg, desc) {
  const row = document.createElement("div");
  row.className = "settings-row";
  row.style.flexDirection = "column";
  row.style.alignItems = "stretch";
  row.style.gap = "4px";
  const lbl = document.createElement("label");
  lbl.style.fontSize = "13px";
  lbl.textContent = label;
  const inp = document.createElement("input");
  inp.type = "number";
  inp.className = "settings-input";
  inp.value = cfg[key] ?? 0;
  inp.addEventListener("change", () => api("set_setting", key, parseFloat(inp.value)));
  if (desc) {
    const d = document.createElement("div");
    d.className = "settings-desc";
    d.textContent = desc;
    row.append(lbl, inp, d);
  } else {
    row.append(lbl, inp);
  }
  return row;
}

function inputEl(type, value, placeholder) {
  const inp = document.createElement("input");
  inp.type = type;
  inp.className = "settings-input";
  inp.value = value;
  inp.placeholder = placeholder;
  return inp;
}

function btnSm(text, cls, onClick) {
  const btn = document.createElement("button");
  btn.className = `btn-sm${cls ? " " + cls : ""}`;
  btn.textContent = text;
  if (onClick) btn.addEventListener("click", onClick);
  return btn;
}

/** Имя клавиши по физическому коду (не зависит от раскладки и Shift). */
function hotkeyKeyName(e) {
  const code = e.code || "";
  if (/^Key[A-Z]$/.test(code)) return code.slice(3).toLowerCase();
  if (/^Digit[0-9]$/.test(code)) return code.slice(5);
  return code.toLowerCase(); // space, comma, period, f1…f24, enter, …
}

function captureHotkey(e, input) {
  e.preventDefault();
  e.stopPropagation();
  if (["Control", "Alt", "Shift", "Meta"].includes(e.key)) return; // ждём основную клавишу
  if (e.key === "Escape" && input) { input.blur(); return; }
  const mods = [];
  if (e.ctrlKey) mods.push("ctrl");
  if (e.altKey) mods.push("alt");
  if (e.shiftKey) mods.push("shift");
  if (!mods.includes("ctrl") && !mods.includes("alt")) {
    showToast("Нужен модификатор Ctrl или Alt — иначе клавиша перехватится во всех программах");
    return;
  }
  const key = hotkeyKeyName(e);
  const label = `${mods.join("+")}+${key}`;
  Promise.resolve(api("set_hotkey", mods, key)).then(res => {
    if (res && res.ok === false) {
      showToast(res.error || "Не удалось установить горячую клавишу");
      return;
    }
    if (input) { input.value = label; input.blur(); }
    showToast(`Горячая клавиша: ${label}`);
  });
}

// ── Быстрые команды (рендер) ─────────────────────────────────────────────────
function renderQuickCommands(commands) {
  state.quickCommands = commands || [];
  els.quickCommands.innerHTML = "";
  (commands || []).forEach((cmd, i) => {
    const btn = document.createElement("button");
    btn.className = "quick-cmd";
    btn.style.animationDelay = `${i * 30}ms`;
    btn.innerHTML = `
      <span class="quick-cmd-key">${cmd.key || i + 1}</span>
      ${escapeHtml(cmd.name)}
      ${cmd.deep_thinking ? '<span class="quick-cmd-mode" title="Глубокое рассуждение — медленнее">🧠</span>' : ''}
    `;
    btn.addEventListener("click", () => triggerQuickCommand(i));
    els.quickCommands.appendChild(btn);
  });
}

function persistQuickCommands(commands) {
  state.quickCommands = commands;
  state.settings.quick_commands = commands;
  api("set_setting", "quick_commands", commands);
  renderQuickCommands(commands);
  renderSettings(state.settings);
}

function moveQuickCommand(index, offset) {
  const commands = [...(state.settings.quick_commands || [])];
  const nextIndex = index + offset;
  if (nextIndex < 0 || nextIndex >= commands.length) return;
  [commands[index], commands[nextIndex]] = [commands[nextIndex], commands[index]];
  persistQuickCommands(commands);
}

function removeQuickCommand(index) {
  const commands = [...(state.settings.quick_commands || [])];
  commands.splice(index, 1);
  persistQuickCommands(commands);
}

function triggerQuickCommand(idx) {
  // Persist the latest edited value before Python reads its saved command.
  // This avoids a race when clicking a command immediately after editing it.
  api("set_setting", "quick_commands", state.quickCommands)
    .then(saved => {
      if (!saved?.ok) throw new Error(saved?.error || "Не удалось сохранить быструю команду");
      return api("quick_command", idx);
    })
    .then(result => {
      if (!result?.ok) showToast(result?.error || "Не удалось запустить быструю команду");
    })
    .catch(error => showToast(error?.message || "Не удалось запустить быструю команду"));
}

// ── Инициализация ─────────────────────────────────────────────────────────────
window.addEventListener("pywebviewready", () => {
  // Запрашиваем начальное состояние
  api("get_initial_state").then(s => {
    if (!s) return;
    // Модель
    if (s.model) els.modelLabel.title = `ContextAI · ${s.model}`;
    if (s.startup_notice) showToast(s.startup_notice, 8000);
    state.deepThinking = !!s.deep_thinking;
    els.thinkToggleBtn.classList.toggle("active", state.deepThinking);
    state.seeWindow = !!s.see_window_default;
    els.screenshotBtn.classList.toggle("active", state.seeWindow);
    window.applyAnimationPreference(!!s.animations);
    applyTheme(s.theme || "system");
    // Всегда оставляем кнопку глубокого рассуждения активной для переключения пользователем
    els.thinkToggleBtn.disabled = false;
    els.thinkToggleBtn.style.opacity = "";
    els.thinkToggleBtn.title = "Глубокое рассуждение (медленнее)";
    // Быстрые команды
    renderQuickCommands(s.quick_commands);
    // Показываем нужный экран
    if (s.needs_setup) {
      showSetupScreen();
    } else {
      showMainScreen();
    }
    // Белый список по умолчанию
    if (s.whitelist_roots) {
      state.settings.whitelist_roots = s.whitelist_roots;
    }
  });
});

window.applyAnimationPreference = function(enabled) {
  state.animationsEnabled = !!enabled;
  document.documentElement.classList.toggle("animations-disabled", !enabled);
};

function applyTheme(theme) {
  const normalized = ["light", "dark"].includes(theme) ? theme : "system";
  if (normalized === "system") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", normalized);
}

window.refreshSettings = function() {
  api("get_settings").then(renderSettings);
};

window.updateModelCapabilities = function(capabilities) {
  els.thinkToggleBtn.disabled = false;
  els.thinkToggleBtn.style.opacity = "";
  els.thinkToggleBtn.title = "Переключить быстрый ответ / глубокое рассуждение";
};

// Fallback если pywebview не поднялся (прямое открытие в браузере)
if (!window.pywebview) {
  setTimeout(() => {
    if (!window.pywebview) {
      document.body.style.background = "#1c1c1e";
      showMainScreen();
      renderQuickCommands([
        { name: "Кратко опиши", key: "1" },
        { name: "Исправь ошибки", key: "2" },
        { name: "Объясни код", key: "3" },
        { name: "Переведи на русский", key: "4" },
        { name: "Что на экране?", key: "5" },
      ]);
    }
  }, 500);
}
