/**
 * app.js — фронтенд ContextAI
 * Общается с Python через window.pywebview.api (JS-мост)
 */

"use strict";

// ── Настройка marked + highlight.js ─────────────────────────────────────────
if (typeof marked !== "undefined") {
  marked.setOptions({
    highlight: (code, lang) => {
      if (lang && hljs.getLanguage(lang)) {
        return hljs.highlight(code, { language: lang }).value;
      }
      return hljs.highlightAuto(code).value;
    },
    breaks: true,
    gfm: true,
  });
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
};

// ── DOM ссылки ────────────────────────────────────────────────────────────────
const $ = id => document.getElementById(id);
const els = {
  setup: $("setup-screen"),
  main: $("main-screen"),
  setupSteps: $("setup-steps"),
  setupProgress: $("setup-progress-bar"),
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

  confirmPanel: $("confirm-panel"),
  confirmMessage: $("confirm-message"),
  confirmOk: $("confirm-ok-btn"),
  confirmCancel: $("confirm-cancel-btn"),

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
    t.addEventListener("animationend", () => t.remove());
  }, duration);
}

function api(method, ...args) {
  if (window.pywebview && window.pywebview.api) {
    return window.pywebview.api[method](...args);
  }
  console.warn("pywebview API не доступен:", method, args);
  return Promise.resolve(null);
}

function renderMarkdown(text) {
  if (typeof marked === "undefined") return escapeHtml(text);
  const html = marked.parse(text || "");
  // Добавляем кнопку «Копировать» к каждому блоку кода
  const div = document.createElement("div");
  div.innerHTML = html;
  div.querySelectorAll("pre").forEach(pre => {
    const btn = document.createElement("button");
    btn.className = "copy-code-btn";
    btn.textContent = "Копировать";
    btn.onclick = () => {
      const code = pre.querySelector("code");
      navigator.clipboard.writeText(code ? code.innerText : pre.innerText);
      btn.textContent = "Скопировано!";
      setTimeout(() => { btn.textContent = "Копировать"; }, 2000);
    };
    pre.style.position = "relative";
    pre.appendChild(btn);
  });
  return div.innerHTML;
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

// ── Экран установки ──────────────────────────────────────────────────────────
function showSetupScreen() {
  els.setup.classList.remove("hidden");
  els.main.classList.add("hidden");
  els.setup.classList.add("window-appear");
}

function showMainScreen() {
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
  els.setupSteps.innerHTML = "";
  const steps = setupState.steps || [];
  const doneCount = steps.filter(s => s.status === "done").length;
  els.setupProgress.style.width = `${(doneCount / steps.length) * 100}%`;

  steps.forEach((step, i) => {
    const div = document.createElement("div");
    div.className = "setup-step";
    div.style.animationDelay = `${i * 60}ms`;

    const icons = { pending: "○", running: "●", done: "✓", error: "✕" };
    div.innerHTML = `
      <div class="step-icon ${step.status}" title="${step.status}">
        ${step.status === "running" ? "" : icons[step.status] || "○"}
      </div>
      <span class="step-label">${escapeHtml(step.label)}</span>
    `;
    els.setupSteps.appendChild(div);
  });

  if (setupState.done) {
    els.setupProgress.style.width = "100%";
    setTimeout(showMainScreen, 600);
  }
  if (setupState.error) {
    els.setupRetry.classList.remove("hidden");
    showToast(`Ошибка: ${setupState.error}`);
  }
};

els.setupRetry?.addEventListener("click", () => {
  els.setupRetry.classList.add("hidden");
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
  // Цифры 1–5 для быстрых команд
  if (!e.ctrlKey && !e.altKey && ["1","2","3","4","5"].includes(e.key) &&
      document.activeElement !== els.input) {
    const idx = parseInt(e.key) - 1;
    triggerQuickCommand(idx);
  }
  // / для полного списка команд
  if (e.key === "/" && document.activeElement !== els.input) {
    e.preventDefault();
    els.input.focus();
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

window.onGenerationStart = function() {
  setGenerating(true);
  state.currentResponse = "";
  state.currentThink = "";
  state.thinkStartTime = Date.now();
  els.responseArea.classList.remove("hidden");
  els.thinkBlock.classList.add("hidden");
  els.responseText.innerHTML = "";
  els.responseActions.style.display = "none";
};

window.onToken = function(token) {
  state.currentResponse += token;
  els.responseText.innerHTML = renderMarkdown(state.currentResponse);
  // Плавный скролл вниз
  els.responseArea.scrollTop = els.responseArea.scrollHeight;
};

window.onThink = function(thinkText) {
  state.currentThink += thinkText;
  els.thinkBlock.classList.remove("hidden");
  els.thinkContent.textContent = state.currentThink;
  els.thinkLabel.textContent = "Думаю…";
};

window.onGenerationDone = function(stats) {
  setGenerating(false);
  els.responseActions.style.display = "flex";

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
  showToast(msg);
};

function setGenerating(v) {
  state.generating = v;
  els.sendBtn.disabled = v;
  els.progressBar.classList.toggle("hidden", !v);
  els.stopBtn.style.display = v ? "" : "none";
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
  navigator.clipboard.writeText(state.currentResponse);
  showToast("Скопировано");
});

els.pasteResponseBtn?.addEventListener("click", () => {
  api("paste_to_source_window", state.currentResponse);
});

els.replaceResponseBtn?.addEventListener("click", () => {
  api("replace_selection", state.currentResponse);
});

// ── Подтверждение ────────────────────────────────────────────────────────────
window.showConfirm = function(message) {
  return new Promise((resolve, reject) => {
    state.pendingConfirm = { resolve, reject };
    els.confirmMessage.textContent = message;
    els.confirmPanel.classList.remove("hidden");
  });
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
  state.deepThinking = !state.deepThinking;
  els.thinkToggleBtn.classList.toggle("active", state.deepThinking);
  api("set_deep_thinking", state.deepThinking);
  showToast(state.deepThinking ? "Глубокое рассуждение включено" : "Быстрый ответ");
});

els.screenshotBtn?.addEventListener("click", () => {
  state.seeWindow = !state.seeWindow;
  els.screenshotBtn.classList.toggle("active", state.seeWindow);
  api("set_see_window", state.seeWindow);
  showToast(state.seeWindow ? "Захват экрана включён" : "Захват экрана выключен");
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
  els.settingsPanel.classList.remove("hidden");
  api("get_settings").then(renderSettings);
}

function closeSettings() {
  els.settingsPanel.classList.add("hidden");
}

function renderSettings(cfg) {
  if (!cfg) return;
  state.settings = cfg;
  const body = els.settingsBody;
  body.innerHTML = "";

  // ── Модель и железо ─────────────────────────────────────────────────────
  const secModel = section("Модель и железо");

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
    btns.appendChild(btnSm("Импорт GGUF", "", () => api("import_gguf")));
    secModel.appendChild(btns);

    // Делегируем клики по кнопкам модели
    modelDiv.addEventListener("click", e => {
      if (e.target.dataset.model) {
        api("set_model", e.target.dataset.model);
        showToast(`Модель: ${e.target.dataset.model}`);
        openSettings();
      }
      if (e.target.dataset.delete) {
        api("delete_model", e.target.dataset.delete);
        showToast(`Удалена: ${e.target.dataset.delete}`);
        setTimeout(openSettings, 500);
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

  // ── Параметры модели ─────────────────────────────────────────────────────
  if (!cfg.auto_hardware) {
    const secParams = section("Параметры генерации");

    secParams.appendChild(slider("Температура", "temperature", 0, 2, 0.05, cfg, "Уровень креативности. Ниже — строже и точнее, выше — больше случайности"));
    secParams.appendChild(slider("Размер контекста", "num_ctx", 2048, 32768, 256, cfg, "Объём памяти модели. Больше значение — длиннее история, но выше расход памяти"));
    secParams.appendChild(slider("Штраф за повторения", "repeat_penalty", 1, 2, 0.05, cfg, "Защита от зацикливания"));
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

  secBehav.appendChild(toggleRow("Автозапуск с Windows", "autostart", cfg));
  secBehav.appendChild(toggleRow("Скрывать при потере фокуса", "hide_on_focus_loss", cfg));
  secBehav.appendChild(toggleRow("Анимации", "animations", cfg));
  secBehav.appendChild(toggleRow("Захват экрана по умолчанию", "see_window_default", cfg));
  secBehav.appendChild(toggleRow("Сохранять историю чатов", "history_enabled", cfg));

  // Горячая клавиша
  const hkRow = document.createElement("div");
  hkRow.className = "settings-row";
  hkRow.innerHTML = `<label>Горячая клавиша</label>`;
  const hkInput = inputEl("text", `${(cfg.hotkey?.modifiers || []).join("+")}+${cfg.hotkey?.key || "space"}`, "");
  hkInput.addEventListener("focus", () => {
    hkInput.value = "Нажмите сочетание…";
    hkInput.addEventListener("keydown", captureHotkey, { once: true });
  });
  hkRow.appendChild(hkInput);
  secBehav.appendChild(hkRow);

  const clearHistoryBtn = btnSm("Очистить историю", "danger", () => {
    api("clear_history");
    showToast("История очищена");
  });
  secBehav.appendChild(clearHistoryBtn);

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
      <span class="quick-cmd-key">${cmd.key || i+1}</span>
      <input class="settings-input" style="flex:1" value="${escapeHtml(cmd.name)}" data-idx="${i}" data-field="name" />
      <input class="settings-input" style="flex:2" value="${escapeHtml(cmd.prompt)}" data-idx="${i}" data-field="prompt" />
    `;
    qcTable.appendChild(row);
  });
  qcTable.addEventListener("change", e => {
    const { idx, field } = e.target.dataset;
    if (idx !== undefined) {
      const cmds = [...(cfg.quick_commands || [])];
      cmds[parseInt(idx)] = { ...cmds[parseInt(idx)], [field]: e.target.value };
      api("set_setting", "quick_commands", cmds);
    }
  });
  secQC.appendChild(qcTable);
  body.appendChild(secQC);

  // ── Расширения ───────────────────────────────────────────────────────────
  const secExt = section("Расширения");
  secExt.appendChild(btnSm("Добавить скил (.py)", "primary", () => api("add_skill")));
  secExt.appendChild(btnSm("Добавить MCP сервер", "", () => api("add_mcp_server")));
  body.appendChild(secExt);
}

// ── Хелперы для настроек ─────────────────────────────────────────────────────
function section(title) {
  const div = document.createElement("div");
  div.className = "settings-section";
  const h = document.createElement("div");
  h.className = "settings-section-title";
  h.textContent = title;
  div.appendChild(h);
  return div;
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
  inp.addEventListener("change", () => api("set_setting", key, inp.checked));
  const track = document.createElement("div");
  track.className = "toggle-track";
  const thumb = document.createElement("div");
  thumb.className = "toggle-thumb";
  toggle.append(inp, track, thumb);
  row.append(lbl, toggle);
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

function captureHotkey(e) {
  e.preventDefault();
  const mods = [];
  if (e.ctrlKey) mods.push("ctrl");
  if (e.altKey) mods.push("alt");
  if (e.shiftKey) mods.push("shift");
  const key = e.key.toLowerCase();
  if (!["control", "alt", "shift", "meta"].includes(key)) {
    api("set_hotkey", mods, key);
    showToast(`Горячая клавиша: ${mods.join("+")}+${key}`);
  }
}

// ── Быстрые команды (рендер) ─────────────────────────────────────────────────
function renderQuickCommands(commands) {
  els.quickCommands.innerHTML = "";
  (commands || []).slice(0, 5).forEach((cmd, i) => {
    const btn = document.createElement("button");
    btn.className = "quick-cmd";
    btn.style.animationDelay = `${i * 30}ms`;
    btn.innerHTML = `
      <span class="quick-cmd-key">${cmd.key || i + 1}</span>
      ${escapeHtml(cmd.name)}
    `;
    btn.addEventListener("click", () => triggerQuickCommand(i));
    els.quickCommands.appendChild(btn);
  });
}

function triggerQuickCommand(idx) {
  api("quick_command", idx);
}

// ── Инициализация ─────────────────────────────────────────────────────────────
window.addEventListener("pywebviewready", () => {
  // Запрашиваем начальное состояние
  api("get_initial_state").then(s => {
    if (!s) return;
    // Модель
    if (s.model) els.modelLabel.textContent = s.model;
    // Анимации
    if (!s.animations) document.documentElement.style.setProperty("--dur-appear", "0ms");
    // Capabilities: заблокировать think если не поддерживается
    if (s.capabilities && !s.capabilities.thinking) {
      els.thinkToggleBtn.disabled = true;
      els.thinkToggleBtn.title = "Модель не поддерживает рассуждение";
      els.thinkToggleBtn.style.opacity = "0.4";
    }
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
