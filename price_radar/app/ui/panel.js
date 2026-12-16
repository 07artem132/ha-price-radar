"use strict";

const list = document.querySelector("#accounts");
const status = document.querySelector("#status");
const browser = document.querySelector("#browser");
const canvas = document.querySelector("#screen");
const keyboard = document.querySelector("#keyboard");
const context = canvas.getContext("2d");
const names = {silpo: "Сільпо", atb: "АТБ", varus: "Varus"};
const states = {connected: "Підключено", needs_login: "Не підключено", expired: "Потрібен повторний вхід", error: "Помилка"};
const messages = {
  connected: "Вхід успішний.",
  idle: "Сесію входу завершено через бездіяльність.",
  logout_first: "Спершу вийдіть з поточного акаунта.",
  error: "Не вдалося завершити вхід. Спробуйте ще раз.",
};
const keys = new Set();
let socket = null;
let ready = false;
let pending = false;

function button(label, action, disabled) {
  const element = document.createElement("button");
  element.type = "button";
  element.textContent = label;
  element.disabled = disabled;
  element.addEventListener("click", action);
  return element;
}

async function refresh() {
  try {
    const response = await fetch("api/accounts", {cache: "no-store"});
    if (!response.ok) throw new Error();
    const accounts = await response.json();
    list.replaceChildren(...accounts.map(account => {
      const row = document.createElement("li");
      const {chain, state, label, login_supported: supported} = account;
      const busy = socket !== null || pending;
      const logoutFirst = supported && chain === "silpo" && (state === "connected" || state === "error");
      row.textContent = `${names[chain]}: ${states[state]}${label ? ` (${label})` : ""}`;
      row.append(button("Увійти", () => login(chain), busy || !supported || logoutFirst));
      row.append(button("Вийти", () => logout(chain), busy || state === "needs_login"));
      if (!supported) row.append(" — Вхід ще не підтримується");
      else if (logoutFirst) row.append(` — ${messages.logout_first}`);
      return row;
    }));
  } catch {
    status.textContent = "Не вдалося завантажити акаунти.";
  }
}

function disableActions() {
  for (const element of list.querySelectorAll("button")) element.disabled = true;
}

async function logout(chain) {
  if (socket || pending) return;
  pending = true;
  disableActions();
  try {
    const response = await fetch(`api/accounts/${chain}`, {method: "DELETE"});
    if (!response.ok) throw new Error();
    status.textContent = "Ви вийшли з акаунта.";
  } catch {
    status.textContent = "Не вдалося вийти з акаунта.";
  } finally {
    pending = false;
    await refresh();
  }
}

function login(chain) {
  if (socket || pending) return;
  const url = new URL(`api/accounts/${chain}/login`, document.baseURI);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const current = socket = new WebSocket(url);
  let latestFrame = 0;
  disableActions();
  browser.hidden = false;
  status.textContent = "Відкриваємо сторінку входу…";
  current.addEventListener("message", async ({data}) => {
    const sequence = ++latestFrame;
    if (typeof data === "string") {
      status.textContent = messages[JSON.parse(data).status] ?? messages.error;
      return;
    }
    try {
      const frame = await createImageBitmap(data);
      if (current === socket && sequence === latestFrame) {
        if (canvas.width !== frame.width) canvas.width = frame.width;
        if (canvas.height !== frame.height) canvas.height = frame.height;
        context.drawImage(frame, 0, 0);
        if (!ready) status.textContent = "";
        ready = true;
      }
      frame.close();
    } catch {
      if (current === socket && sequence === latestFrame) {
        status.textContent = "Не вдалося показати сторінку входу.";
        current.close();
      }
    }
  });
  current.addEventListener("error", () => {
    status.textContent = "Не вдалося відкрити вхід. Можливо, інша сесія вже триває.";
  });
  current.addEventListener("close", () => {
    socket = null;
    ready = false;
    keys.clear();
    keyboard.value = "";
    context.clearRect(0, 0, canvas.width, canvas.height);
    browser.hidden = true;
    if (!status.textContent) status.textContent = "Сесію входу закрито.";
    void refresh();
  });
}

function send(event) {
  if (ready && socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify([event]));
}

function position(event) {
  const bounds = canvas.getBoundingClientRect();
  return {
    x: (event.clientX - bounds.left) * canvas.width / bounds.width,
    y: (event.clientY - bounds.top) * canvas.height / bounds.height,
  };
}

function modifiers(event) {
  return [event.shiftKey && "shift", event.ctrlKey && "ctrl", event.altKey && "alt",
    event.metaKey && "meta"].filter(Boolean);
}

for (const [pointer, action] of [["pointerdown", "down"], ["pointerup", "up"],
  ["pointercancel", "up"], ["pointermove", "move"]]) {
  canvas.addEventListener(pointer, event => {
    if (pointer === "pointerdown") {
      event.preventDefault();
      keyboard.focus({preventScroll: true});
      canvas.setPointerCapture(event.pointerId);
    }
    const button = ["left", "middle", "right"][event.button];
    if (action !== "move" && !button) return;
    send({type: "mouse", action, ...position(event), button,
      clicks: event.detail || 1, mods: modifiers(event)});
  });
}
canvas.addEventListener("contextmenu", event => event.preventDefault());
canvas.addEventListener("focus", () => keyboard.focus({preventScroll: true}));
canvas.addEventListener("wheel", event => {
  event.preventDefault();
  const scale = event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? canvas.height : 1;
  send({type: "wheel", ...position(event), dx: event.deltaX * scale, dy: event.deltaY * scale,
    precise: event.deltaMode === 0, mods: modifiers(event)});
}, {passive: false});

keyboard.addEventListener("keydown", event => {
  if (event.isComposing || event.key === "Dead" || event.key === "Process") return;
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "v") return;
  if ([...event.key].length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) return;
  event.preventDefault();
  keys.add(event.code);
  send({type: "key", action: "down", key: event.key, code: event.code, mods: modifiers(event)});
});
keyboard.addEventListener("keyup", event => {
  if (!keys.delete(event.code)) return;
  event.preventDefault();
  send({type: "key", action: "up", key: event.key, code: event.code, mods: modifiers(event)});
});
function text(event) {
  if (event.isComposing) return;
  if (keyboard.value) send({type: "text", text: keyboard.value});
  keyboard.value = "";
}
keyboard.addEventListener("input", text);
keyboard.addEventListener("compositionend", text);

document.querySelector("#cancel").addEventListener("click", () => {
  status.textContent = "Сесію входу закрито.";
  socket?.close();
});
window.addEventListener("pagehide", () => socket?.close());
window.addEventListener("pageshow", () => void refresh());

const accountSection = document.querySelector("#account-section");
const recipeSection = document.querySelector("#recipe-section");
const showAccounts = document.querySelector("#show-accounts");
const showRecipes = document.querySelector("#show-recipes");
const recipeList = document.querySelector("#recipes-list");
const recipeStatus = document.querySelector("#recipes-status");
const recipeFilter = document.querySelector("#recipes-filter");
const recipeRetry = document.querySelector("#recipes-retry");
let savedRecipes = null;
let loadingRecipes = false;

function filterRecipes() {
  if (savedRecipes === null) return;
  const query = recipeFilter.value.trim().toLocaleLowerCase("uk");
  let matched = false;
  for (const [item, text] of savedRecipes) {
    item.hidden = !text.includes(query);
    matched ||= !item.hidden;
  }
  recipeStatus.textContent = savedRecipes.length === 0 ? "Збережених рецептів ще немає."
    : matched ? "" : "Нічого не знайдено. Змініть запит.";
}

async function loadRecipes() {
  if (loadingRecipes) return;
  loadingRecipes = true;
  savedRecipes = null;
  recipeRetry.hidden = true;
  recipeList.replaceChildren();
  recipeStatus.textContent = "Завантаження…";
  try {
    const response = await fetch("recipes", {cache: "no-store"});
    if (!response.ok) throw new Error();
    const rows = await response.json();
    savedRecipes = rows.map(({title, site_name, source_url}) => {
      const item = document.createElement("li");
      const source = document.createElement("a");
      source.href = source_url;
      source.target = "_blank";
      source.rel = "noreferrer";
      source.textContent = site_name;
      item.append(`${title} — `, source);
      recipeList.append(item);
      return [item, `${title}\n${site_name}`.toLocaleLowerCase("uk")];
    });
    filterRecipes();
  } catch {
    recipeStatus.textContent = "Не вдалося прочитати збережені рецепти.";
    recipeRetry.hidden = false;
  } finally {
    loadingRecipes = false;
  }
}

function selectRecipes(selected) {
  accountSection.hidden = selected;
  recipeSection.hidden = !selected;
  showAccounts.setAttribute("aria-pressed", String(!selected));
  showRecipes.setAttribute("aria-pressed", String(selected));
  if (selected && savedRecipes === null) void loadRecipes();
}

showAccounts.addEventListener("click", () => selectRecipes(false));
showRecipes.addEventListener("click", () => selectRecipes(true));
recipeFilter.addEventListener("input", filterRecipes);
recipeRetry.addEventListener("click", () => void loadRecipes());
