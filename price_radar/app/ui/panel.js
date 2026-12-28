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
let accountsRequest;

function button(label, action, disabled) {
  const element = document.createElement("button");
  element.type = "button";
  element.textContent = label;
  element.disabled = disabled;
  element.addEventListener("click", action);
  return element;
}

async function refresh() {
  if (accountSection.hidden) return;
  accountsRequest?.abort();
  const request = new AbortController();
  accountsRequest = request;
  try {
    const response = await fetch("api/accounts", {cache: "no-store", signal: request.signal});
    if (!response.ok) throw new Error();
    const accounts = await response.json();
    if (request.signal.aborted) return;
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
    if (!request.signal.aborted) status.textContent = "Не вдалося завантажити акаунти.";
  } finally {
    if (accountsRequest === request) accountsRequest = undefined;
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
window.addEventListener("pageshow", event => {
  if (event.persisted) void refresh();
});

const accountSection = document.querySelector("#account-section");
const recipeSection = document.querySelector("#recipe-section");
const showAccounts = document.querySelector("#show-accounts");
const showRecipes = document.querySelector("#show-recipes");
const recipeList = document.querySelector("#recipes-list");
const recipeStatus = document.querySelector("#recipes-status");
const recipeFilter = document.querySelector("#recipes-filter");
const recipeRetry = document.querySelector("#recipes-retry");
const recipeLibrary = document.querySelector("#recipe-library");
const suggestionList = document.getElementById("recipe-suggestions-list");
const suggestionStatus = document.getElementById("recipe-suggestions-status");
const recipeSeasonal = document.getElementById("recipe-seasonal");
const recipeSeasonalOption = document.getElementById("recipe-seasonal-option");
let suggestionRequest;
let suggestionExpiry;
const recipeAvailability = document.querySelector("#recipe-availability");
const recipeSettingsAction = document.querySelector("#recipe-settings-action");
const recipeSearch = document.querySelector("#recipe-search");
const recipeQuery = document.querySelector("#recipe-query");
const recipeSources = document.querySelector("#recipe-sources");
const searchStatus = document.querySelector("#recipe-search-status");
const searchResults = document.querySelector("#recipe-results");
let searchRequest = null;
let sourcesRequest = null;
let sourceRevisions = new Map();
let savedRecipes = null;
let libraryRequest = null;
let refreshRecipes = false;
const recipePaste = document.querySelector("#recipe-paste");
const recipeUrl = document.querySelector("#recipe-url");
const recipePreview = document.querySelector("#recipe-preview");
const previewContent = document.querySelector("#recipe-preview-content");
const importStatus = document.querySelector("#recipe-import-status");
let importRequest = null;
let activePreview = null;

function recipeElement(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

function recipeButton(text, action) {
  const control = recipeElement("button", text);
  control.type = "button";
  control.addEventListener("click", action);
  return control;
}

function recipeLink(text, url) {
  const link = recipeElement("a", text);
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function recipeArt() {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "recipe-art");
  svg.setAttribute("viewBox", "0 0 160 120");
  svg.setAttribute("aria-hidden", "true");
  const plate = document.createElementNS(svg.namespaceURI, "circle");
  plate.setAttribute("cx", "80");
  plate.setAttribute("cy", "60");
  plate.setAttribute("r", "39");
  plate.setAttribute("fill", "none");
  plate.setAttribute("stroke", "currentColor");
  plate.setAttribute("stroke-width", "2");
  const cutlery = document.createElementNS(svg.namespaceURI, "path");
  cutlery.setAttribute("d", "M80 30a30 30 0 1 0 30 30 M16 34v17q0 9 8 9t8-9V34M24 34v54m112-54q-12 9-12 28h12v26m0-26V34");
  cutlery.setAttribute("fill", "none");
  cutlery.setAttribute("stroke", "currentColor");
  cutlery.setAttribute("stroke-width", "2");
  svg.append(plate, cutlery);
  return svg;
}

function recipeData(row) {
  const out = document.createDocumentFragment();
  if (row.servings !== null && row.servings !== undefined) out.append(recipeElement("p", `Порції: ${row.servings}`));
  const timeLabels = {total: "Загальний час", prep: "Підготовка", cook: "Приготування"};
  for (const {kind, seconds} of row.times ?? []) {
    const secondsLeft = Number(seconds);
    const time = secondsLeft >= 60
      ? `${Math.floor(secondsLeft / 60).toLocaleString("uk")} хв${secondsLeft % 60 ? ` ${(secondsLeft % 60).toLocaleString("uk")} с` : ""}`
      : `${secondsLeft.toLocaleString("uk", {maximumFractionDigits: 9})} с`;
    out.append(recipeElement("p", `${timeLabels[kind]}: ${time}`));
  }
  if (row.ingredients) {
    out.append(recipeElement("h5", "Складники"));
    const list = recipeElement("ol");
    for (const {raw} of row.ingredients) list.append(recipeElement("li", raw));
    out.append(list);
  }
  return out;
}

function recipeCard(row, photoPath) {
  const card = recipeElement("li");
  card.className = "recipe-card";
  const origin = recipeElement("p");
  origin.append("Джерело: ", recipeLink(row.site_name, row.source_url));
  card.append(recipeElement("h4", row.title), origin, recipeArt(), recipeData(row));
  if (row.photo_url) {
    const photo = recipeElement("p");
    photo.append(recipeLink("Відкрити фото на зовнішньому сайті", photoPath ?? `recipes/${row.id}/photo`));
    card.append(photo);
  }
  return card;
}

async function recipeResponse(path, payload, signal) {
  const options = payload === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
  };
  const response = await fetch(path, {...options, signal, cache: "no-store"});
  const data = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    if (response.status === 403 && !path.startsWith("recipes/pantry") &&
        path !== "recipes/menu-preview" && path !== "recipes/extra-servings") {
      disableRecipes();
      void loadRecipeSources();
    }
    const until = data?.until ? ` до ${new Date(data.until).toLocaleString("uk")}` : "";
    throw Object.assign(new Error(`${data?.message ?? "Не вдалося виконати дію з рецептом"}${until}.`),
      {data, status: response.status});
  }
  return data;
}

const recipeForms = new Map();
const selectedRecipes = new Set();
const recipeCombine = document.getElementById("recipe-combine");
const sharedRecipeSection = document.getElementById("recipe-shared");
const sharedRecipeSelection = document.getElementById("recipe-shared-selection");
const sharedRecipeTitle = document.getElementById("recipe-shared-title");
const recipeUnits = {
  g: "г", kg: "кг", ml: "мл", l: "л", pcs: "шт.", tsp: "ч. л.", tbsp: "ст. л.",
  cup: "скл.", clove: "зубч.", head: "гол.", bunch: "пуч.", pack: "уп.", piece: "шт.",
};
const recipeReasons = {
  no_stores: "Виберіть магазини в налаштуваннях Цінового радара",
  no_price: "Без ціни", no_product: "Не знайдено товар", unknown_stock: "Не підтверджено наявність",
  stale: "Ціни або наявність застаріли", pickup_unknown: "Невідомі умови видачі",
  shortage: "Не вистачає товару", unknown_package: "Невідоме фасування",
  unknown_home_cost: "Невідома собівартість запасу", optimization_incomplete: "Підбір не завершено",
  collection_error: "Помилка отримання цін", collection_incomplete: "Отримано не всі дані",
  unknown_quantity: "Невідома кількість", unknown_unit: "Невідома міра",
  unknown_servings: "Уточніть вихід оригіналу", unmatched: "Уточніть товарний відповідник",
  fixed_unavailable: "Не вдалося підтвердити закріплений товар кошика, магазин або кількість",
};
const recipeMoney = new Intl.NumberFormat("uk", {minimumFractionDigits: 2, maximumFractionDigits: 2});

function recipeLabel(text, input) {
  const label = recipeElement("label", text + " ");
  label.append(input);
  return label;
}

function recipeInput(type, className, value = "") {
  const input = recipeElement("input");
  input.type = type;
  input.className = className;
  input.value = value;
  return input;
}

function recipeAmount(amount, unit) {
  return amount == null ? "невідомо" : `${amount}${unit ? ` ${recipeUnits[unit] ?? unit}` : ""}`;
}

function recipeCost(cents, complete = true) {
  return cents == null ? "Без цін" : `${recipeMoney.format(cents / 100)} грн${complete ? "" : " (частково)"}`;
}

function recipePricePair(total, perServing = false) {
  const prices = recipeElement("dl");
  prices.className = "recipe-prices";
  for (const [kind, label] of [["checkout", "Чек"], ["used", "Використано"]]) {
    const line = recipeElement("div");
    const amount = total[`${kind}${perServing ? "_per_serving" : ""}_cents`];
    line.append(recipeElement("dt", perServing ? `${label} за порцію` : label),
      recipeElement("dd", recipeCost(amount, total[`${kind}_complete`])));
    prices.append(line);
  }
  return prices;
}

function recipeReasonText(reasons) {
  return reasons.map(code => recipeReasons[code] ?? "Потрібно уточнити дані складника").join(" · ");
}

function showRecipePurchases(group) {
  const section = recipeElement("div");
  if (group.fixed) {
    const {chain, store_id, product_key} = group.fixed;
    section.append(recipeElement("p", `Закріплено в кошику: ${names[chain] ?? chain} · магазин ${store_id} · SKU: ${product_key}`));
  }
  const list = recipeElement("ul");
  for (const item of group.purchases) {
    const line = recipeElement("li");
    line.append(`${item.store_name} · ${item.title} (SKU: ${item.product_key}) — купити `,
      recipeAmount(item.quantity, item.sale_unit), ` · чек ${recipeCost(item.cost_cents)}`);
    if (item.whole_count != null) line.append(` · ${item.whole_count} шт.`);
    if (item.approximate || item.reference_weight) line.append(" · приблизно");
    list.append(line);
  }
  if (list.childElementCount) section.append(list);
  if (group.shortage && group.shortage !== "0") {
    section.append(recipeElement("p", `Не вистачає: ${recipeAmount(group.shortage, group.unit)}`));
  }
  section.append(recipeElement("p", `Лишиться: ${recipeAmount(group.leftover, group.unit)}`));
  if (group.pantry_lots?.length) {
    const lots = recipeElement("ul");
    for (const lot of group.pantry_lots) {
      const text = `${pantryLabel(lot)} · використано б ${recipeAmount(lot.used, lot.unit)} · `
        + `лишилося б ${recipeAmount(lot.leftover, lot.unit)}`;
      const item = recipeElement("li", lot.recommended ? text : `${text} · без рекомендації за датою`);
      item.title = lot.id;
      lots.append(item);
    }
    section.append(recipeElement("p", "Прогноз по партіях (без списання)"), lots);
  }
  return section;
}

function renderRecipeCalculation(body, view, perServing, forms) {
  const fragment = document.createDocumentFragment();
  const groups = new Map(view.groups.map(group => [group.id, group]));
  const shared = forms.length > 1 || view.basket != null;
  if (shared) fragment.append(recipePricePair(view));
  fragment.append(recipeElement("p", `Пораховано ${view.covered} із ${view.ingredient_count}.`));
  if (view.stale && !view.reasons.includes("stale")) fragment.append(recipeElement("p", recipeReasons.stale));
  if (view.message) fragment.append(recipeElement("p", view.message));
  if (view.reasons.length) fragment.append(recipeElement("p", recipeReasonText(view.reasons)));
  if (view.reasons.includes("no_stores")) fragment.append(recipeLink("Налаштувати магазини в Home Assistant",
    "/config/integrations/integration/price_radar"));
  const shown = new Set();
  function rows(items) {
    const list = recipeElement("ul");
    for (const item of items) {
      const group = groups.get(item.group);
      const row = recipeElement("li");
      row.className = "recipe-calculated-row";
      const needed = recipeAmount(item.needed, group.unit);
      row.append(recipeElement("strong", item.raw),
        recipeElement("p", item.have ? "Вже є · купувати не потрібно" :
          `Потрібно: ${needed}${item.approximate ? " · приблизно" : ""}`));
      if (item.pantry !== "0") row.append(recipeElement("p", `Із комори: ${recipeAmount(item.pantry, group.unit)}`));
      if (item.cart_covered !== "0") row.append(recipeElement("p", `Із кошика: ${recipeAmount(item.cart_covered, group.unit)}`));
      row.append(recipePricePair(item));
      if (item.reasons.length) row.append(recipeElement("p", recipeReasonText(item.reasons)));
      if (!shared && !shown.has(group.id)) {
        shown.add(group.id);
        row.append(showRecipePurchases(group));
      }
      list.append(row);
    }
    return list;
  }
  for (const dish of view.dishes) {
    if (shared) fragment.append(recipeElement("h5", recipeForms.get(dish.id).title));
    fragment.append(recipeElement("p", `Порцій: ${dish.servings}`), recipePricePair(dish, perServing),
      rows(dish.ingredients));
  }
  if (view.basket) fragment.append(recipeElement("h5", "Локальний кошик"), recipePricePair(view.basket),
    rows(view.basket.items ?? []));
  if (shared && view.groups.length) {
    fragment.append(recipeElement("h5", "Спільні покупки й залишки"));
    for (const group of view.groups) {
      fragment.append(recipeElement("strong", group.product ?? group.query),
        recipeElement("p", `Потрібно: ${recipeAmount(group.needed, group.unit)}`), showRecipePurchases(group));
    }
  }
  if (view.stores.some(store => store.fee_cents)) {
    const fees = recipeElement("ul");
    for (const store of view.stores) {
      if (store.fee_cents) fees.append(recipeElement("li", `${store.name} · видача: ${recipeCost(store.fee_cents)}`));
    }
    fragment.append(fees);
  }
  body.replaceChildren(fragment);
}

let recipeCartBusy = false;
let uncertainRecipePlan;

function recipePlanList(rows) {
  const list = recipeElement("ul");
  for (const row of rows) list.append(recipeElement("li", row));
  return list;
}

function recipePlanShortages(view) {
  return view.groups.filter(group => group.shortage && group.shortage !== "0").map(group =>
    `${group.product ?? group.query}: ${recipeAmount(group.shortage, group.unit)}`);
}

function recipePlanChanges(before, after) {
  function lines(view) {
    return new Set([
      `Чек: ${recipeCost(view.checkout_cents, view.checkout_complete)}`,
      ...view.groups.flatMap(group => group.purchases.map(item =>
        `${item.store_name} · ${item.title} (SKU: ${item.product_key}) — ` +
        `${recipeAmount(item.quantity, item.sale_unit)} × ${recipeCost(item.price_cents)}`)),
      ...recipePlanShortages(view).map(line => `Не вистачає: ${line}`),
    ]);
  }
  const oldLines = lines(before);
  const newLines = lines(after);
  const changes = [...oldLines].filter(line => !newLines.has(line)).map(line => `Було: ${line}`);
  for (const line of newLines) if (!oldLines.has(line)) changes.push(`Стало: ${line}`);
  return changes;
}

const todoTargetStatus = {
  ready: "Сумісний Local to-do",
  unconfigured: "Список не вибрано",
  unavailable: "Інтеграція або список недоступні",
  unsupported_platform: "Це не список Local to-do",
  unsupported_features: "Список не підтримує читання пунктів або запис з описом",
};
const todoCommandStatus = {
  waiting: "Очікує Home Assistant…",
  claimed: "Home Assistant записує рядки…",
  success: "Список підтверджено.",
  partial: "Підтверджено лише частину рядків. Перед повтором звірте список.",
  error: "Не вдалося записати список. Звірте його перед новим підтвердженням.",
  cancelled: "Запис зупинено. Перевірте стан рядків.",
  expired: "Строк підтвердження минув. Звірте список перед новим підтвердженням.",
  uncertain: "Результат невідомий. Звірте список; запис не повторюється автоматично.",
};
const todoRowStatus = {
  pending: "Очікує", added: "Додано", present: "Уже є", error: "Помилка",
  cancelled: "Зупинено", expired: "Строк минув", uncertain: "Результат невідомий",
};

function describeTodoTarget(target) {
  const reason = todoTargetStatus[target?.status] ?? todoTargetStatus.unavailable;
  return `${target?.name ? `${target.name}: ` : ""}${reason}.` +
    (target?.status === "ready" ? "" : " Виберіть Local to-do в налаштуваннях інтеграції Home Assistant.");
}

function createRecipeTodo(kind, source) {
  const section = recipeElement("section");
  const status = recipeElement("p");
  status.setAttribute("role", "status");
  const detail = recipeElement("div");
  const start = recipeButton(kind === "shopping" ? "Переглянути список покупок HA" :
    "Переглянути список самовивозу HA", () => void preview(start));
  let mustCheck = false;
  section.append(start, status, detail);

  function failed(error) {
    status.textContent = error.data?.destination ? describeTodoTarget(error.data.destination) : error.message;
    if (error.data?.error === "target_changed") status.textContent += " Перегляньте список знову.";
  }

  async function preview(control) {
    control.disabled = true;
    detail.replaceChildren();
    status.textContent = "Перевіряємо призначення…";
    try {
      const draft = await recipeResponse("recipes/commands/preview", {kind, ...source});
      if (!section.isConnected) return;
      status.textContent = describeTodoTarget(draft.destination);
      const choices = new Map();
      const list = recipeElement("ul");
      const optional = new Set(draft.optional);
      for (const row of draft.rows) {
        const line = recipeElement("li");
        const choice = recipeInput("checkbox", `recipe-todo-${kind}-${row.id}`);
        choice.checked = !optional.has(row.id);
        choice.disabled = kind === "pickup";
        const label = optional.has(row.id) ? `${row.summary} (без підтвердженої покупки)` : row.summary;
        line.append(kind === "shopping" ? recipeLabel(label, choice) : recipeElement("span", label));
        if (kind === "shopping") {
          const note = row.description.split("\n").slice(0, -1).join(" · ");
          if (note) line.append(recipeElement("p", note));
        }
        choices.set(row.id, choice);
        list.append(line);
      }
      const needsCheck = draft.reconciliation_required || mustCheck;
      const checked = recipeInput("checkbox", `recipe-todo-${kind}-reconcile`);
      const confirm = recipeButton("Підтвердити додавання до HA", () => void submit());
      const update = () => { confirm.disabled = (needsCheck && !checked.checked) ||
        ![...choices.values()].some(choice => choice.checked); };
      for (const choice of choices.values()) choice.addEventListener("change", update);
      checked.addEventListener("change", update);
      detail.append(list);
      if (needsCheck) detail.append(recipeLabel("Я звірив пункти в цьому списку Home Assistant", checked));
      detail.append(confirm);
      update();
      (list.querySelector("input:not([disabled])") ?? (needsCheck ? checked : confirm)).focus();

      async function submit() {
        if (confirm.disabled) return;
        const selected = [...choices].filter(([, choice]) => choice.checked).map(([id]) => id);
        confirm.disabled = start.disabled = checked.disabled = true;
        for (const choice of choices.values()) choice.disabled = true;
        try {
          const command = await recipeResponse("recipes/commands/confirm", {
            preview_id: draft.preview_id, selected, ...(needsCheck ? {reconcile: true} : {}),
          });
          if (section.isConnected) show(command, draft);
        } catch (error) {
          mustCheck ||= !error.status || error.status >= 500 || error.data?.error === "reconciliation_required";
          if (mustCheck && (!error.status || error.status >= 500)) {
            status.textContent = "Підтвердження не отримано. Спершу звірте список у Home Assistant.";
          } else {
            failed(error);
          }
          detail.replaceChildren();
          start.disabled = false;
        }
      }
    } catch (error) {
      failed(error);
    } finally {
      control.disabled = false;
    }
  }

  function show(command, draft) {
    const running = command.status === "waiting" || command.status === "claimed";
    const reason = command.reason === "target_changed" ? " Призначення змінилося; потрібен новий перегляд." :
      command.reason === "recipient_unavailable" ? " Отримувач Home Assistant недоступний." :
      command.reason === "recipes_disabled" ? " Рецепти вимкнено." : "";
    status.textContent = `${todoCommandStatus[command.status] ?? todoCommandStatus.uncertain}${reason}`;
    const titles = new Map(draft.rows.map(row => [row.id, row.summary]));
    detail.replaceChildren(recipePlanList(command.rows.map(row =>
      `${titles.get(row.id)} — ${todoRowStatus[row.status] ?? todoRowStatus.uncertain}`)));
    if (!running) {
      mustCheck = command.status !== "success";
      start.disabled = false;
      return;
    }
    setTimeout(async () => {
      if (!section.isConnected) return;
      try {
        show(await recipeResponse(`recipes/commands/${command.id}`), draft);
      } catch {
        status.textContent = "Не вдалося прочитати результат. Звірте список у Home Assistant.";
        mustCheck = true;
        start.disabled = false;
      }
    }, 1000);
  }

  return section;
}

function createRecipePlan(view, version, chain, onStale) {
  const section = recipeElement("section");
  section.className = "recipe-plan";
  const actions = recipeElement("div");
  actions.className = "recipe-tools";
  const status = recipeElement("p");
  status.setAttribute("role", "status");
  const shortages = recipePlanShortages(view);
  const shortage = recipeInput("checkbox", "recipe-plan-shortage");
  const save = recipeButton("Підтвердити й зберегти план", () => void savePlan());
  save.disabled = shortages.length > 0;
  if (shortages.length) {
    section.append(recipeElement("p", "Не вистачає (не буде додано до покупок):"), recipePlanList(shortages));
    actions.append(recipeLabel("Погоджуюсь зберегти план лише з доступними товарами", shortage));
    shortage.addEventListener("change", () => { save.disabled = !shortage.checked; });
  }
  actions.append(save);
  section.append(recipeElement("h5", "План самовивозу"),
    recipeElement("p", "Збереження плану не змінює локальний кошик або кошик акаунта."), actions, status);

  let plan;
  let cartGroup;
  let connected;
  let saving = false;

  async function savePlan() {
    if (saving || plan || save.disabled) return;
    saving = true;
    save.disabled = shortage.disabled = true;
    status.textContent = "Зберігаємо план…";
    try {
      plan = await recipeResponse("recipes/plan", {
        version, ...(chain ? {chain} : {}), ...(shortages.length ? {allow_partial: true} : {}),
      });
    } catch (error) {
      if (error.data?.error === "recipe_changed") onStale(error);
      else status.textContent = error.message;
    } finally {
      saving = false;
      shortage.disabled = false;
      save.disabled = shortages.length > 0 && !shortage.checked;
    }
    if (!plan) return;

    actions.replaceChildren();
    status.textContent = "План самовивозу збережено.";
    const stores = plan.stores.filter(({items}) => items.length);
    const silpo = stores.filter(({store}) => store.chain === "silpo");
    const receipt = recipeElement("div");
    const identifier = recipeElement("p", "Ідентифікатор плану: ");
    identifier.append(recipeElement("code", plan.plan_id));
    receipt.append(identifier);
    for (const {store, items} of stores) {
      receipt.append(recipeElement("strong", `${store.chain_name ?? names[store.chain] ?? store.chain} · ${store.name}`),
        recipePlanList(items.map(item => `${item.title} — ${recipeAmount(item.quantity, item.sale_unit)}`)));
    }
    if (shortages.length) receipt.append(recipeElement("p", "Дефіцит залишився поза покупками:"),
      recipePlanList(shortages));
    section.insertBefore(receipt, actions);
    section.append(createRecipeTodo("pickup", {plan_id: plan.plan_id}));
    if (!silpo.length) {
      actions.append(recipeElement("p", "У плані немає товарів Сільпо. Для цих магазинів підготовка кошика акаунта недоступна."));
    } else if (silpo.length > 1) {
      actions.append(recipeElement("p", "У плані кілька магазинів Сільпо. Створіть окремий план з одним магазином Сільпо."));
    } else {
      cartGroup = silpo[0];
      connected = cartGroup.store.account === "connected";
      const otherStores = stores.filter(({store}) => store.chain !== "silpo");
      if (otherStores.length) section.insertBefore(recipeElement("p", "Поза кошиком Сільпо залишаться: " +
        otherStores.map(({store}) => `${store.chain_name ?? names[store.chain] ?? store.chain} · ${store.name}`).join(", ") + "."), actions);
      showPrepare();
    }
  }

  function showPrepare() {
    actions.replaceChildren();
    if (uncertainRecipePlan) {
      actions.append(recipeLink("Відкрити сайт Сільпо й перевірити кошик", "https://silpo.ua/"));
      if (uncertainRecipePlan !== plan.plan_id) {
        actions.append(recipeElement("p", "Попередній результат невідомий. Звірте вміст кошика перед новою дією."),
          recipeButton("Я перевірив кошик Сільпо", () => {
            uncertainRecipePlan = undefined;
            showPrepare();
          }));
      }
    } else if (!connected) {
      actions.append(recipeElement("p", "Для підготовки підключіть акаунт Сільпо."),
        recipeButton("Підключити акаунт", event => navigate("accounts", {trigger: event.currentTarget})),
        recipeButton("Перевірити підключення", async event => {
          const control = event.currentTarget;
          control.disabled = true;
          try {
            const accounts = await recipeResponse("api/accounts");
            connected = accounts.some(row => row.chain === "silpo" && row.state === "connected");
            status.textContent = connected ? "План збережено. Акаунт Сільпо підключено." :
              "План збережено. Акаунт Сільпо не підключено.";
            showPrepare();
          } catch {
            status.textContent = "Не вдалося перевірити підключення акаунта Сільпо.";
            control.disabled = false;
          }
        }));
    } else {
      actions.append(recipeElement("p", `До кошика акаунта підуть лише товари магазину Сільпо: ${cartGroup.store.name}.`),
        recipeButton("Підтвердити підготовку кошика Сільпо", () => void prepare()));
    }
  }

  async function prepare(mode) {
    if (recipeCartBusy) {
      status.textContent = "Дочекайтеся завершення підготовки кошика Сільпо.";
      return;
    }
    if (uncertainRecipePlan) {
      status.textContent = "Спершу перевірте кошик Сільпо. Не повторюйте невизначену дію.";
      showPrepare();
      return;
    }
    recipeCartBusy = true;
    actions.replaceChildren();
    status.textContent = "Готуємо кошик Сільпо…";
    try {
      const cart = await recipeResponse("recipes/cart/prepare", {
        plan_id: plan.plan_id, ...(mode ? {mode} : {}),
      });
      if (!Array.isArray(cart?.added) || !Array.isArray(cart.unavailable)) throw new Error();
      status.textContent = "Підготовку кошика Сільпо завершено.";
      if (cart.added.length) actions.append(recipeElement("p", "Додано до кошика:"), cartItems(cart.added));
      else actions.append(recipeElement("p", "Нічого не додано до кошика."));
      if (cart.unavailable.length) {
        const products = new Map(cartGroup.items.map(item => [item.product_key.slice("silpo:".length), item.title]));
        actions.append(recipeElement("p", "Недоступні позиції:"), recipePlanList(cart.unavailable.map(item =>
          `${products.get(item.product_id) ?? item.product_id} — ${item.reason}`)));
      }
      if (cart.total != null) actions.append(recipeElement("p", `Сума кошика: ${recipeMoney.format(cart.total)} грн`));
      if (cart.checkout_url) actions.append(recipeLink("Переглянути кошик на сайті Сільпо", cart.checkout_url));
    } catch (error) {
      switch (error.data?.error) {
        case "cart_not_empty":
          status.textContent = "Кошик Сільпо не порожній. Виберіть дію; поки що кошик не змінено.";
          actions.append(cartItems(error.data.items),
            recipeButton("Додати", () => void prepare("merge")),
            recipeButton("Замінити", () => void prepare("replace")),
            recipeButton("Скасувати", () => {
              actions.replaceChildren();
              status.textContent = "Підготовку скасовано. Кошик Сільпо не змінено.";
            }));
          break;
        case "recipe_changed":
        case "plan_stale":
        case "plan_not_found":
        case "account_changed":
        case "cart_confirmation_required":
          onStale(error);
          break;
        case "account_not_connected":
          connected = false;
          status.textContent = "План збережено. Підготовку зупинено: акаунт Сільпо не підключено.";
          showPrepare();
          break;
        case "multiple_pickup_stores":
          status.textContent = "Створіть окремий план з одним магазином Сільпо.";
          break;
        case "no_chain_items":
          status.textContent = "У плані немає товарів Сільпо.";
          break;
        case "no_pickup_slots":
          status.textContent = "У магазині Сільпо немає доступного часу самовивозу.";
          break;
        case "unsupported":
          status.textContent = "Підготовка кошика Сільпо недоступна.";
          break;
        default:
          uncertainRecipePlan = plan.plan_id;
          status.textContent = "Результат підготовки невідомий. Перевірте кошик Сільпо й не повторюйте цю дію.";
          showPrepare();
      }
    } finally {
      recipeCartBusy = false;
    }
  }

  function cartItems(items) {
    return recipePlanList(items.map(item => `${item.title} — ${item.quantity}`));
  }

  return section;
}

const cartChangedMessage = "Кошик змінився. Оновіть ціни, щоб враховувати нову чернетку.";

const menuPreviewUnavailable = "Перегляд доповнень вимкнено в налаштуваннях рецептів або комори.";
const menuPreviewStale = "Знімок доповнень більше не чинний. Запустіть перегляд знову.";
const menuPreviewReasons = {
  no_candidates: "Немає придатних збережених страв. Уточніть порції або перевірте відкриті партії.",
  no_eligible_lots: "Немає доступних відкритих партій із чинною датою після резерву для меню.",
  unknown_servings: "Уточніть вихід оригіналу збережених страв, щоб розглянути їх.",
  collection_incomplete: recipeReasons.collection_incomplete,
  collection_error: recipeReasons.collection_error,
  time: "Вичерпано час підбору. Результатів немає.",
  memory: "Вичерпано пам’ять підбору. Результатів немає.",
  states: "Вичерпано межу варіантів підбору. Результатів немає.",
  cancelled: "Підбір скасовано. Результатів немає.",
};

function menuPreviewBasketChanges(before, after) {
  const purchaseLine = item => `${item.store_name} · ${item.title} (${item.product_key}): `
    + `${recipeAmount(item.quantity, item.sale_unit)} · ${recipeCost(item.cost_cents)}`;
  const storeLine = store => `${store.name} · товари: ${recipeCost(store.subtotal_cents)} · `
    + `видача: ${recipeCost(store.fee_cents)}`;
  const changes = (oldRows, newRows, format) => {
    const oldLines = new Set(oldRows.map(format));
    const newLines = new Set(newRows.map(format));
    return [
      ...[...oldLines].filter(line => !newLines.has(line)).map(line => `Було: ${line}`),
      ...[...newLines].filter(line => !oldLines.has(line)).map(line => `Стало: ${line}`),
    ];
  };
  const purchases = changes(before.purchases, after.purchases, purchaseLine);
  const stores = changes(before.stores, after.stores, storeLine);
  return [
    recipeElement("p", `Видача: ${recipeCost(before.fee_cents)} → ${recipeCost(after.fee_cents)}`),
    recipeElement("p", purchases.length ? "Зміни покупок:" : "Вибрані покупки не змінилися."),
    ...(purchases.length ? [recipePlanList(purchases)] : []),
    ...(stores.length ? [recipeElement("p", "Зміни за магазинами:"), recipePlanList(stores)] : []),
  ];
}

function paintMenuPreview(out, next) {
  const result = document.createDocumentFragment();
  if (next.candidates.length) {
    const criterion = next.criterion === "unit_with_pantry"
      ? "ціна одиниці з урахуванням запасів" : "менший чек";
    result.append(recipeElement("p", `Критерій для обох кошиків: ${criterion}. Повні порівняння впорядковано за `
      + "найближчою датою використаної відкритої партії, потім за меншою зміною чека; у разі рівності порядок сталий."));
  }
  for (const item of next.candidates) {
    const card = recipeElement("article");
    card.className = "recipe-calculated-row";
    const source = recipeElement("p");
    source.append("Джерело: ", recipeLink(item.site_name, item.source_url));
    card.append(recipeElement("h6", item.title), source, recipeElement("p", `Порції: ${item.servings}`));
    if (item.earliest_date) card.append(recipeElement("p", `Найближча дата з етикетки: ${item.earliest_date}`));
    if (item.lots.length) {
      card.append(recipeElement("p", "Партії після резерву для меню:"), recipePlanList(item.lots.map(lot =>
        `${lot.product} · ${pantryLabel(lot)} · використано б ${recipeAmount(lot.used, lot.unit)} · `
        + `лишилося б ${recipeAmount(lot.leftover, lot.unit)}`)));
    }
    card.append(recipeElement("p", item.needs.length ? "Потреба в докупівлі до округлення:" : "Докуповувати не потрібно."));
    if (item.needs.length) card.append(recipePlanList(item.needs.map(need =>
      `${need.product}: ${recipeAmount(need.quantity, need.unit)}`)));
    if (item.before && item.after && item.delta_cents != null) {
      const delta = `${item.delta_cents < 0 ? "−" : item.delta_cents > 0 ? "+" : ""}`
        + recipeCost(Math.abs(item.delta_cents));
      card.append(recipeElement("p", `Повний чек: ${recipeCost(item.before.checkout_cents)} → `
        + `${recipeCost(item.after.checkout_cents)} (зміна чека: ${delta})`),
      ...menuPreviewBasketChanges(item.before, item.after));
    } else {
      card.append(recipeElement("p", "Повні чеки не можна порівняти."));
    }
    if (item.reasons.length) card.append(recipeElement("p", recipeReasonText(item.reasons)));
    result.append(card);
  }
  out.replaceChildren(result);
}

let menuPreviewPolicy = {enabled: false};

async function readMenuPreviewPolicy(signal) {
  const settings = await recipeResponse("recipes/settings", undefined, signal);
  const enabled = ["recipes_enabled", "recipe_pantry_enabled", "recipe_pantry_lots_enabled", "recipe_menu_preview_enabled"]
    .every(key => settings.effective[key]?.value === true);
  return {enabled, revision: settings.revision};
}

function updateMenuPreviewPolicy(next) {
  if (next.revision < menuPreviewPolicy.revision ||
      (next.revision === menuPreviewPolicy.revision && next.enabled === menuPreviewPolicy.enabled)) return;
  menuPreviewPolicy = next;
  forRecipeCalculations(calculation => calculation.refreshMenuPreview());
}

function createMenuPreview(mount, forms, hasMenu, getPayload, onStale, fallbackFocus) {
  const section = recipeElement("section");
  section.className = "recipe-menu-preview";
  const title = "Що додати до цього меню?";
  section.setAttribute("aria-label", title);
  const options = recipeElement("details");
  const fields = recipeElement("div");
  options.append(recipeElement("summary", "Уточнити порції збережених страв"), recipeElement("p",
    "Залиште кількість порцій порожньою, щоб не перевизначати її. Якщо вихід не зазначено, введіть вихід "
    + "оригіналу (1–24), щоб розглянути цю страву."), fields);
  const status = recipeElement("p");
  status.className = "recipe-menu-preview-status";
  status.setAttribute("role", "status");
  const out = recipeElement("div");
  out.className = "recipe-menu-preview-result";
  const preview = recipeButton("Переглянути доповнення", () => void run());
  const tools = recipeElement("div");
  tools.className = "recipe-tools";
  tools.append(preview);
  section.append(recipeElement("h5", title), recipeElement("p",
    "Порівнюємо повний чек меню та меню з однією доданою стравою. Це не ціна страви й не «Зараз вигідно». "
    + "Перегляд не змінює меню, кошик чи комору."), options, tools, status, out);
  mount.append(section);

  let request, expiry, cartRevision;
  const inputs = new Map();

  function clear(message = "", resetPortions = false) {
    clearTimeout(expiry);
    request?.abort();
    request = cartRevision = undefined;
    const restoreFocus = out.contains(document.activeElement) ||
      (resetPortions && options.contains(document.activeElement));
    out.replaceChildren();
    status.textContent = message;
    preview.removeAttribute("aria-disabled");
    out.removeAttribute("aria-busy");
    if (resetPortions) {
      options.open = false;
      fields.replaceChildren();
      inputs.clear();
    }
    if (restoreFocus) preview.focus({preventScroll: true});
  }

  function refresh(policyChanged = false) {
    const hide = !menuPreviewPolicy.enabled || !hasMenu();
    if (policyChanged || hide) {
      const restoreFocus = hide && section.contains(document.activeElement);
      clear(menuPreviewPolicy.enabled && (request || out.hasChildNodes())
        ? "Склад меню або налаштування змінилися. Запустіть перегляд знову." : "", true);
      section.hidden = hide;
      if (restoreFocus) fallbackFocus();
    } else {
      section.hidden = false;
    }
  }

  function refreshOptions() {
    if (!options.open || savedRecipes === null || fields.hasChildNodes()) return;
    const menu = new Set(forms().map(entry => entry.id));
    for (const [, , , recipe] of savedRecipes) {
      if (menu.has(recipe.id)) continue;
      const controls = recipeElement("fieldset");
      controls.className = "recipe-tools";
      controls.append(recipeElement("legend", recipe.title));
      const portion = (label, className) => {
        const input = recipeInput("number", className);
        input.min = "1";
        input.max = "24";
        input.step = "1";
        controls.append(recipeLabel(label, input));
        return input;
      };
      const servings = portion("Кількість порцій", "recipe-servings-number");
      const base = recipe.servings == null ? portion("Вихід оригіналу, порцій", "recipe-base-servings") : null;
      inputs.set(recipe.id, {servings, base});
      fields.append(controls);
    }
    if (!inputs.size) fields.append(recipeElement("p", "Поза меню немає збережених страв."));
  }

  options.addEventListener("toggle", refreshOptions);
  fields.addEventListener("input", event => {
    for (const {base, servings} of inputs.values()) {
      if (base && (event.target === base || event.target === servings)) {
        base.required = servings.value !== "";
        break;
      }
    }
    if (request || out.hasChildNodes()) clear("Порції змінено. Запустіть перегляд знову.");
  });

  function cartChanged(revision) {
    if (cartRevision != null && cartRevision < revision) clear(cartChangedMessage);
  }

  async function run() {
    if (request || section.hidden) return;
    const payload = getPayload(true, form => {
      status.textContent = `Перевірте порції (1–24): ${form.title}.`;
    });
    if (!payload) return;
    const menu = new Set(payload.recipes.map(entry => entry.id));
    const candidatePortions = {};
    for (const [id, {servings, base}] of inputs) {
      if (menu.has(id)) continue;
      if (![servings, base].every(input => !input || input.validity.valid)) {
        options.open = true;
        const invalid = [servings, base].find(input => input && !input.validity.valid);
        invalid.reportValidity();
        status.textContent = "Перевірте кількість порцій і вихід оригіналу (1–24).";
        return;
      }
      if (servings.value || base?.value) candidatePortions[id] = {
        ...(servings.value ? {servings: servings.valueAsNumber} : {}),
        ...(base?.value ? {base_servings: base.valueAsNumber} : {}),
      };
    }
    clear();
    const policy = menuPreviewPolicy;
    const controller = new AbortController();
    request = controller;
    cartRevision = payload.include_cart ? cart.revision : undefined;
    const started = Date.now();
    preview.setAttribute("aria-disabled", "true");
    out.setAttribute("aria-busy", "true");
    status.textContent = "Порівнюємо повні чеки…";
    try {
      const next = await recipeResponse("recipes/menu-preview",
        {...payload, candidate_portions: candidatePortions}, controller.signal);
      if (request !== controller || !section.isConnected || section.closest("[hidden]")) return;
      const [currentPolicy] = await Promise.all([
        readMenuPreviewPolicy(controller.signal),
        ...(next.cart_revision == null ? [] : [cart.load()]),
      ]);
      if (request !== controller || section.closest("[hidden]")) return;
      updateMenuPreviewPolicy(currentPolicy);
      if (request !== controller || policy !== menuPreviewPolicy) return;
      if (next.cart_revision != null && next.cart_revision < cart.revision) {
        clear(cartChangedMessage);
        return;
      }
      cartRevision = next.cart_revision;
      const ttl = Date.parse(next.valid_until) - Date.parse(next.observed_at) - (Date.now() - started);
      if (Number.isFinite(ttl) && ttl <= 0) {
        clear(menuPreviewStale);
        return;
      }
      const limited = next.status === "limited";
      if (!limited && next.status !== "error") paintMenuPreview(out, next);
      const scanned = `Перевірено: ${next.screened}; придатних: ${next.eligible}.`;
      const capped = !limited && next.eligible > next.screened
        ? ` Розрахунок обмежено ${next.screened} стравами.` : "";
      const explanation = menuPreviewReasons[next.reason] ?? {
        limited: "Підбір не вклався в обчислювальні межі. Результатів немає.",
        incomplete: "Не вдалося отримати всі дані для порівняння.",
        error: "Не вдалося виконати перегляд.",
        complete: next.candidates.length ? "Перегляд завершено." : menuPreviewReasons.no_candidates,
      }[next.status];
      status.textContent = `${explanation} ${scanned}${capped}`;
      if (Number.isFinite(ttl)) expiry = setTimeout(() => clear(menuPreviewStale), ttl);
    } catch (error) {
      if (request !== controller) return;
      if (error.status === 403) {
        updateMenuPreviewPolicy({...menuPreviewPolicy, enabled: false});
        onStale(menuPreviewUnavailable, false);
      } else if (error.status === 409) {
        onStale(error.message, true);
        status.textContent = error.data?.error === "calculation_required"
          ? "Спочатку розрахуйте меню із закріпленими товарами кошика." : menuPreviewStale;
      } else {
        status.textContent = error.status ? error.message : "Не вдалося виконати перегляд. Спробуйте ще раз.";
      }
    } finally {
      if (request === controller) {
        request = undefined;
        preview.removeAttribute("aria-disabled");
        out.removeAttribute("aria-busy");
      }
    }
  }

  return {clear, refresh, refreshOptions, cartChanged};
}

function createRecipeCalculation(mount, forms, buttonText) {
  mount.classList.add("recipe-calculation");
  const controls = recipeElement("div");
  controls.className = "recipe-tools";
  const notice = recipeElement("p");
  notice.className = "recipe-calculation-status";
  notice.setAttribute("role", "status");
  const result = recipeElement("div");
  result.className = "recipe-calculation-result";
  result.hidden = true;
  const resultControls = recipeElement("div");
  resultControls.className = "recipe-tools";
  const chains = recipeElement("select");
  const perServing = recipeInput("checkbox", "recipe-per-serving");
  const includeCart = recipeInput("checkbox", "recipe-include-cart");
  const body = recipeElement("div");
  const planControls = recipeElement("div");
  const calculate = recipeButton(buttonText, () => void run(!failed || !version));
  const pantry = recipeButton("Записати фактичний рух комори", () => {
    void openRecipePantry(currentView().groups);
  });
  const cartLabel = recipeLabel("Врахувати локальний кошик", includeCart);
  resultControls.append(recipeLabel("Мережа", chains), recipeLabel("За порцію (замість «Разом»)", perServing), pantry);
  const extra = recipeElement("section");
  extra.className = "recipe-extra-servings";
  extra.hidden = true;
  const dish = recipeElement("select");
  const dishLabel = recipeLabel("Страва для додаткових порцій", dish);
  const extraButton = recipeButton("Оцінити додаткові порції", () => void project());
  const extraStatus = recipeElement("p");
  extraStatus.setAttribute("role", "status");
  const limits = recipeElement("ul");
  extra.append(dishLabel, extraButton, extraStatus, limits, recipeElement("p",
    "Оцінка лише для залишку вибраних покупок. Це не новий підбір і не гарантія чека, якщо змінити меню."));
  result.append(resultControls, body, planControls, extra);
  controls.append(cartLabel, calculate);
  mount.append(controls, notice, result);

  let version, request, data, timer, dirty, chain = "";
  let failed = false;
  let extraRequest, extraTimer;
  let stalePlanView;
  const menuPreview = createMenuPreview(mount, forms, () => includeCart.checked || forms().length > 0,
    calculationPayload, (message, stale) => {
      if (stale) invalidate(message);
      else notice.textContent = message;
    }, () => (calculate.disabled ? includeCart : calculate).focus({preventScroll: true}));

  function clearProjection(message = "") {
    clearTimeout(extraTimer);
    extraRequest?.abort();
    extraRequest = undefined;
    extraButton.removeAttribute("aria-busy");
    extraStatus.textContent = message;
    limits.replaceChildren();
  }

  async function project() {
    clearProjection("Перевіряємо залишки покупок…");
    const controller = new AbortController();
    extraRequest = controller;
    extraButton.setAttribute("aria-busy", "true");
    const started = performance.now();
    try {
      const projection = await recipeResponse("recipes/extra-servings", {
        version, dish_id: dish.value, ...(chain ? {chain} : {}),
      }, controller.signal);
      if (extraRequest !== controller || !mount.isConnected) return;
      if (projection.servings === null) {
        extraStatus.textContent = projection.message;
        return;
      }
      const expired = "Дані калькуляції змінилися. Оновіть ціни.";
      const remaining = projection.valid_for_ms - (performance.now() - started);
      if (remaining <= 0) {
        clearProjection(expired);
        return;
      }
      extraStatus.textContent = `Додаткові порції: ${projection.approximate ? "≈ " : ""}${projection.servings}.`
        + (projection.approximate ? " За довідковими мірами або вагою." : "");
      limits.replaceChildren(...projection.limits.map(limit =>
        recipeElement("li", `${limit.product}: бракує ${recipeAmount(limit.shortage, limit.unit)} на наступну порцію.`)));
      extraTimer = setTimeout(() => clearProjection(expired), remaining);
    } catch (error) {
      if (extraRequest === controller) extraStatus.textContent = error.message;
    } finally {
      if (extraRequest === controller) {
        extraRequest = undefined;
        extraButton.removeAttribute("aria-busy");
      }
    }
  }

  function currentView() {
    return chain ? data.by_chain[chain] : data.combined;
  }

  function paint() {
    renderRecipeCalculation(body, currentView(), perServing.checked, forms());
  }

  function paintPlan() {
    const view = currentView();
    planControls.replaceChildren();
    if (stalePlanView?.chain === chain) {
      const changes = recipePlanChanges(stalePlanView.view, view);
      planControls.append(recipeElement("p", changes.length ?
        "Зміни після оновлення цін:" : "Позиції й суми після оновлення цін не змінилися."));
      if (changes.length) planControls.append(recipePlanList(changes));
    }
    if (view.stale || view.limit) return;
    if (view.can_list) planControls.append(createRecipeTodo("shopping", {version, ...(chain ? {chain} : {})}));
    if (!view.can_confirm) return;
    const controls = createRecipePlan(view, version, chain, error => {
      if (!planControls.contains(controls)) return;
      const previous = {chain, view};
      const message = error.data?.message?.replace(/\.$/, "") ?? "План більше не чинний";
      invalidate(`${message}. Оновіть ціни та підтвердьте новий план.`);
      stalePlanView = previous;
    });
    planControls.append(controls);
  }

  function invalidate(message, discardVersion = true) {
    clearProjection();
    clearTimeout(timer);
    request?.abort();
    request = undefined;
    data = undefined;
    const restoreFocus = result.contains(document.activeElement);
    stalePlanView = undefined;
    planControls.replaceChildren();
    if (discardVersion) version = undefined;
    failed = Boolean(message);
    dirty = false;
    result.hidden = true;
    notice.textContent = message;
    calculate.textContent = failed ? "Оновити ціни" : buttonText;
    calculate.disabled = !includeCart.checked && !forms().length;
    menuPreview.clear(message && "Склад або дані меню змінилися. Запустіть перегляд знову.", true);
    menuPreview.refresh();
    mount.removeAttribute("aria-busy");
    if (restoreFocus) calculate.focus();
  }

  function cartChanged(revision) {
    if (data?.cart_revision != null && data.cart_revision < revision) invalidate(cartChangedMessage);
    else menuPreview.cartChanged(revision);
  }

  function edited(delay = 0) {
    menuPreview.clear("Параметри меню змінено. Запустіть перегляд знову.");
    if (failed) return;
    clearProjection();
    if (request && !version) {
      dirty = true;
    } else if (version) {
      request?.abort();
      request = undefined;
      clearTimeout(timer);
      result.hidden = true;
      stalePlanView = undefined;
      planControls.replaceChildren();
      if (delay) timer = setTimeout(() => void run(false, false), delay);
      else void run(false, false);
    }
  }

  function updateChoices() {
    const options = [["", "Поєднання"], ...Object.keys(data.by_chain).map(key => [key, names[key] ?? key])];
    if (!options.some(([key]) => key === chain)) chain = "";
    chains.replaceChildren(...options.map(([key, label]) => new Option(label, key)));
    chains.value = chain;
  }

  function calculationPayload(explicit, invalid, reuseVersion = true) {
    const entries = forms();
    if (!entries.length && !includeCart.checked) return;
    const bad = entries.find(form => form.view?.valid(explicit) === false || !Number.isInteger(form.servings) ||
      (form.baseServings !== undefined && !Number.isInteger(form.baseServings)));
    if (bad) {
      invalid(bad);
      return;
    }
    const recipes = entries.map(form => {
      const payload = {id: form.id, servings: form.servings};
      if (form.baseServings !== undefined) payload.base_servings = form.baseServings;
      for (const [id, checked] of form.overrides) (payload[checked ? "have" : "need"] ??= []).push(id);
      return payload;
    });
    return {recipes, include_cart: includeCart.checked, ...(reuseVersion && version ? {version} : {})};
  }

  async function run(fresh = true, explicit = true) {
    clearProjection();
    clearTimeout(timer);
    planControls.replaceChildren();
    menuPreview.clear();
    const payload = calculationPayload(explicit, form => {
      request?.abort();
      request = undefined;
      result.hidden = true;
      notice.textContent = `Перевірте порції (1–24): ${form.title}.`;
      mount.removeAttribute("aria-busy");
      calculate.disabled = false;
    }, !fresh);
    if (!payload) return;
    if (fresh) {
      version = undefined;
      data = undefined;
    }
    menuPreview.refresh();
    request?.abort();
    const controller = new AbortController();
    request = controller;
    dirty = false;
    failed = false;
    calculate.disabled = true;
    notice.textContent = "Розраховуємо…";
    mount.setAttribute("aria-busy", "true");
    result.hidden = true;
    try {
      const next = await recipeResponse("recipes/calculate", payload, controller.signal);
      if (request !== controller || !mount.isConnected) return;
      if (next.cart_revision != null && next.cart_revision < cart.revision) {
        invalidate(cartChangedMessage);
        return;
      }
      version = next.version;
      if (dirty) {
        void run(false, false);
        return;
      }
      data = next;
      updateChoices();
      paint();
      paintPlan();
      const entries = forms();
      pantry.hidden = !entries.some(entry => entry.pantryEnabled);
      extra.hidden = !next.extra_servings_enabled || !entries.length;
      if (!extra.hidden) {
        const selected = dish.value;
        dish.replaceChildren(...entries.map(entry => new Option(entry.title, entry.id)));
        if (entries.some(entry => entry.id === selected)) dish.value = selected;
        dishLabel.hidden = entries.length === 1;
      }
      result.hidden = false;
      const view = currentView();
      notice.textContent = `Пораховано ${view.covered} із ${view.ingredient_count}.`;
      calculate.textContent = "Оновити ціни";
    } catch (error) {
      if (request !== controller) return;
      const expired = error.status === 409;
      const previous = stalePlanView;
      invalidate(error.message, expired);
      stalePlanView = previous;
      calculate.textContent = expired ? "Оновити ціни" : "Повторити розрахунок";
    } finally {
      if (request === controller) {
        request = undefined;
        calculate.disabled = false;
        mount.removeAttribute("aria-busy");
      }
    }
  }

  chains.addEventListener("change", () => { chain = chains.value; clearProjection(); paint(); paintPlan(); });
  dish.addEventListener("change", () => clearProjection());
  perServing.addEventListener("change", paint);
  includeCart.addEventListener("change", () => {
    invalidate(version || request || failed ? "Склад калькуляції змінено. Оновіть ціни." : "");
  });
  invalidate("");
  return {
    run, edited, invalidate, cartChanged,
    refreshMenuPreview: () => menuPreview.refresh(true),
    refreshMenuPreviewOptions: menuPreview.refreshOptions,
    clearMenuPreview: () => menuPreview.clear("", true),
    includesCart: () => includeCart.checked,
    runWithCart: () => { includeCart.checked = true; return run(); },
  };
}

const sharedCalculation = createRecipeCalculation(document.getElementById("recipe-shared-result"),
  () => [...selectedRecipes].map(id => recipeForms.get(id)), "Розрахувати разом");

function forRecipeCalculations(visit) {
  visit(sharedCalculation);
  for (const form of recipeForms.values()) if (form.view) visit(form.view.calculation);
}

function showRecipeSelection(changed = false) {
  const count = selectedRecipes.size;
  recipeCombine.disabled = count < 2;
  document.getElementById("recipe-selection-count").textContent = `Вибрано рецептів: ${count}`;
  sharedRecipeSelection.textContent = [...selectedRecipes].map(id => {
    const form = recipeForms.get(id);
    return `${form.title} (${Number.isInteger(form.servings) ? form.servings : "?"} порц.)`;
  }).join(" · ");
  const canShow = count >= 2 || sharedCalculation.includesCart();
  if (changed) sharedCalculation.invalidate(canShow && !sharedRecipeSection.hidden
    ? "Вибір рецептів змінено. Оновіть ціни." : "");
  if (!canShow) sharedRecipeSection.hidden = true;
}

recipeCombine.addEventListener("click", () => {
  sharedRecipeSection.hidden = false;
  sharedRecipeTitle.focus();
  void sharedCalculation.run();
});

function recipeDefaults(settings) {
  const effective = settings.effective;
  return {
    portions: effective.recipe_servings.value,
    pantryEnabled: effective.recipe_pantry_enabled.value,
    have: new Set(effective.recipe_pantry_enabled.value ? effective.recipe_have_by_default.value : []),
  };
}

function getRecipeForm(recipe, defaults) {
  const previous = recipeForms.get(recipe.id);
  if (previous) {
    previous.title = recipe.title;
    previous.defaults = defaults.have;
    previous.pantryEnabled = defaults.pantryEnabled;
    if (recipe.servings != null) previous.baseServings = undefined;
    const ids = new Set(recipe.ingredients.map(ingredient => ingredient.id));
    for (const id of previous.overrides.keys()) if (!ids.has(id)) previous.overrides.delete(id);
    return previous;
  }
  const form = {id: recipe.id, title: recipe.title, servings: defaults.portions,
    defaults: defaults.have, pantryEnabled: defaults.pantryEnabled, overrides: new Map()};
  recipeForms.set(recipe.id, form);
  return form;
}

function recipePortions(form, original, edited) {
  const fields = recipeElement("div");
  fields.className = "recipe-tools";
  const range = recipeInput("range", "recipe-servings-range", form.servings);
  const number = recipeInput("number", "recipe-servings-number", form.servings);
  const base = original == null ? recipeInput("number", "recipe-base-servings", form.baseServings) : null;
  for (const input of [range, number, ...(base ? [base] : [])]) {
    input.min = "1";
    input.max = "24";
    input.step = "1";
  }
  range.value = number.value = Number.isInteger(form.servings) ? form.servings : "";
  number.required = true;
  range.addEventListener("input", () => {
    number.value = range.value;
    form.servings = range.valueAsNumber;
    edited(120);
  });
  number.addEventListener("input", () => {
    form.servings = number.validity.valid ? number.valueAsNumber : NaN;
    if (number.validity.valid) range.value = number.value;
    edited(120);
  });
  fields.append(recipeLabel("Порції, повзунок", range), recipeLabel("Кількість порцій", number));
  if (base) {
    base.addEventListener("input", () => {
      form.baseServings = base.validity.badInput ? NaN : base.value === "" ? undefined :
        base.validity.valid ? base.valueAsNumber : NaN;
      edited(120);
    });
    fields.append(recipeLabel("Вихід оригіналу, порцій", base));
  }
  return {fields, valid: explicit => [number, ...(base ? [base] : [])].every(input =>
    explicit ? input.reportValidity() : input.validity.valid)};
}

function recipeHaveControl(ingredient, form, edited) {
  const input = recipeInput("checkbox", "recipe-have");
  input.checked = form.overrides.get(ingredient.id) ?? form.defaults.has(ingredient.product);
  input.setAttribute("aria-label", `Вже є: ${ingredient.raw}`);
  input.addEventListener("change", () => {
    form.overrides.set(ingredient.id, input.checked);
    edited();
  });
  return recipeLabel("Вже є", input);
}

function invalidateRecipeCalculations(message) {
  for (const form of recipeForms.values()) form.view?.calculation.invalidate(message);
  sharedCalculation.invalidate(!sharedRecipeSection.hidden ? message : "");
}

const recipePantry = document.getElementById("recipe-pantry");
const recipePantryOpen = document.getElementById("recipe-pantry-open");
const recipePantryTitle = document.getElementById("recipe-pantry-title");
const recipePantryStatus = document.getElementById("recipe-pantry-status");
const recipePantryStock = document.getElementById("recipe-pantry-stock");
const recipePantryForm = document.getElementById("recipe-pantry-form");
const recipePantryLines = document.getElementById("recipe-pantry-lines");
const recipePantryAdd = document.getElementById("recipe-pantry-add");
const recipePantryPreview = document.getElementById("recipe-pantry-preview");
const recipePantryConfirm = document.getElementById("recipe-pantry-confirm");
const recipePantryMovements = document.getElementById("recipe-pantry-movements");
let pantrySnapshot, pantryRequest, pantryDraft;

function pantryMoney(cents) {
  return cents == null ? "вартість невідома" : recipeCost(cents);
}

const pantryOpened = {unknown: "Стан відкриття невідомий", closed: "Не відкрито", opened: "Відкрито"};
const pantryDateKinds = {use_by: "Вжити до", best_before: "Краще спожити до"};

function pantryLabel(lot) {
  const label = lot.label_date ? `${pantryDateKinds[lot.date_kind]}: ${lot.label_date}` : "Дата невідома";
  const ref = (lot.id ?? lot.lot_id).slice(0, 8);
  return `${label} · ${pantryOpened[lot.opened]} · партія ${ref}`;
}

function pantryConfirmationId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function clearPantryPreview() {
  pantryDraft = undefined;
  recipePantryMovements.replaceChildren();
  recipePantryConfirm.hidden = true;
  recipePantryConfirm.textContent = "Підтвердити рух";
}

function setPantryBusy(busy) {
  recipePantry.setAttribute("aria-busy", String(busy));
  recipePantryOpen.disabled = busy;
  recipePantry.querySelector("#recipe-pantry-close").disabled = busy;
  recipePantryAdd.disabled = busy || recipePantryLines.childElementCount >= 100;
  recipePantryPreview.disabled = recipePantryConfirm.disabled = busy;
  for (const fieldset of recipePantryLines.children) fieldset.disabled = busy;
  for (const button of recipePantryStock.querySelectorAll("button")) button.disabled = busy;
}

const pantryRowReaders = new WeakMap();

function newPantryRow({product = "", query = "", unit = "g", id, opened, label_date, date_kind} = {}) {
  if (recipePantryLines.childElementCount >= 100) return;
  const lots = pantrySnapshot && Object.hasOwn(pantrySnapshot, "policy_revision");
  const lotId = lots ? id : undefined;
  const row = recipeElement("fieldset");
  row.append(recipeElement("legend", lotId ? `Рух партії: ${product}` : lots ? "Нова партія" : "Рух складника"));
  const fields = recipeElement("div");
  fields.className = "recipe-tools";
  const productInput = recipeInput("text", "recipe-pantry-product", product);
  const queryInput = recipeInput("text", "recipe-pantry-query", query);
  const units = recipeElement("select");
  units.className = "recipe-pantry-unit";
  units.append(...Object.entries(recipeUnits).filter(([key]) => key !== "pack" && key !== "piece")
    .map(([key, label]) => new Option(label, key)));
  units.value = unit;
  const acquired = recipeInput("text", "recipe-pantry-acquired", "0");
  const used = recipeInput("text", "recipe-pantry-used", "0");
  const cost = recipeInput("number", "recipe-pantry-cost");
  const correction = recipeInput("checkbox", "recipe-pantry-correct");
  const corrected = recipeInput("number", "recipe-pantry-corrected-cost");
  for (const input of [productInput, queryInput]) {
    input.required = true;
    input.maxLength = 200;
  }
  for (const input of [acquired, used]) {
    input.required = true;
    input.pattern = "[0-9]{1,9}([./][0-9]{1,9})?";
    input.title = "Приклад: 0, 12, 1.5 або 1/2";
    input.maxLength = 19;
  }
  for (const input of [cost, corrected]) {
    input.min = "0";
    input.max = String(Number.MAX_SAFE_INTEGER);
    input.step = "1";
  }
  const correctedLabel = recipeLabel("Нова вартість залишку, коп. (порожньо — невідомо)", corrected);
  correctedLabel.hidden = true;
  corrected.disabled = true;
  correction.addEventListener("change", () => {
    correctedLabel.hidden = corrected.disabled = !correction.checked;
  });
  const openedInput = lots ? recipeElement("select") : null;
  const dateKindInput = lots ? recipeElement("select") : null;
  const dateInput = lots ? recipeInput("date", "recipe-pantry-date", label_date ?? "") : null;
  const removeLot = lotId ? recipeInput("checkbox", "recipe-pantry-remove-lot") : null;
  if (lots) {
    openedInput.append(...Object.entries(pantryOpened).map(([value, text]) => new Option(text, value)));
    openedInput.value = opened ?? "unknown";
    dateKindInput.append(new Option("Без дати", ""),
      ...Object.entries(pantryDateKinds).map(([value, text]) => new Option(text, value)));
    dateKindInput.value = date_kind ?? "";
    dateInput.min = "0001-01-01";
    dateInput.max = "9999-12-31";
    const checkLabel = () => {
      dateInput.required = Boolean(dateKindInput.value);
      dateKindInput.setCustomValidity(dateInput.value && !dateKindInput.value ? "Укажіть тип дати." : "");
    };
    dateKindInput.addEventListener("input", checkLabel);
    dateInput.addEventListener("input", checkLabel);
    checkLabel();
  }
  if (lotId) {
    productInput.readOnly = queryInput.readOnly = true;
    units.disabled = true;
    removeLot.addEventListener("change", () => {
      used.disabled = correction.disabled = removeLot.checked;
      if (removeLot.checked) {
        used.value = "0";
        correction.checked = false;
        correctedLabel.hidden = corrected.disabled = true;
      }
    });
  }
  const remove = recipeButton("Прибрати рядок", () => {
    row.remove();
    clearPantryPreview();
    if (!recipePantryLines.childElementCount) newPantryRow();
    setPantryBusy(false);
    recipePantryAdd.focus();
  });
  fields.append(recipeLabel("Складник", productInput), recipeLabel("Товарний запит", queryInput),
    recipeLabel("Міра", units));
  if (!lotId) fields.append(recipeLabel("Фактично придбано", acquired),
    recipeLabel("Вартість надходження, коп. (порожньо — невідомо)", cost));
  fields.append(recipeLabel("Фактично використано", used),
    recipeLabel(lots ? "Виправити вартість партії" : "Виправити загальну вартість залишку", correction),
    correctedLabel);
  if (lots) fields.append(recipeLabel("Стан відкриття", openedInput), recipeLabel("Тип дати", dateKindInput),
    recipeLabel("Дата з етикетки", dateInput));
  if (removeLot) fields.append(recipeLabel("Зняти весь залишок цієї партії", removeLot));
  fields.append(remove);
  row.append(fields);
  recipePantryLines.append(row);
  const line = () => ({
    product: productInput.value.trim(), query: queryInput.value.trim(), unit: units.value,
    acquired: acquired.value, used: used.value, acquired_cost_cents: cost.value === "" ? null : cost.valueAsNumber,
    ...(correction.checked ? {corrected_cost_cents: corrected.value === "" ? null : corrected.valueAsNumber} : {}),
    ...(lots ? {lot_id: lotId ?? null, opened: openedInput.value, date_kind: dateKindInput.value || null,
      label_date: dateInput.value || null, ...(removeLot?.checked ? {remove_lot: true} : {})} : {}),
  });
  pantryRowReaders.set(row, line);
  recipePantryAdd.disabled = recipePantryLines.childElementCount >= 100;
  return lotId ? openedInput : productInput;
}

function showPantryStock(snapshot) {
  if (pantrySnapshot?.policy_revision !== snapshot.policy_revision) recipePantryLines.replaceChildren();
  pantrySnapshot = snapshot;
  const sections = new Map();
  const lots = Object.hasOwn(snapshot, "policy_revision");
  const contents = document.createDocumentFragment();
  if (lots) {
    contents.append(recipeElement("p", "Порядок за датою з етикетки не визначає безпечність їжі."));
    if (snapshot.totals.length) {
      const totals = recipeElement("ul");
      for (const {product, query, quantity, unit} of snapshot.totals) {
        totals.append(recipeElement("li", `${product} (${query}): ${recipeAmount(quantity, unit)}`));
      }
      contents.append(recipeElement("h5", "Загальний залишок"), totals);
    }
  }
  const headings = {upcoming: "Використати спершу", unknown: "Дата невідома", past: "Дата минула"};
  for (const entry of snapshot.entries) {
    const status = entry.date_status;
    if (!sections.has(status)) {
      const list = recipeElement("ul");
      sections.set(status, list);
      if (status) contents.append(recipeElement("h5", headings[status]));
      contents.append(list);
    }
    const item = recipeElement("li");
    const action = lots ? "Змінити партію" : "Записати рух";
    const edit = recipeButton(action, () => {
      if (pantryRequest) return;
      clearPantryPreview();
      const existing = lots && Array.from(recipePantryLines.children).find(
        row => pantryRowReaders.get(row)().lot_id === entry.id);
      if (existing) {
        existing.querySelector("select:not(:disabled)").focus();
        return;
      }
      removeEmptyPantryDraft();
      newPantryRow(entry)?.focus();
    });
    edit.setAttribute("aria-label", `${action}: ${entry.product} (${entry.query}, ${recipeUnits[entry.unit]})${
      lots ? ` · ${pantryLabel(entry)}` : ""}`);
    item.append(`${entry.product} (${entry.query}): ${recipeAmount(entry.quantity, entry.unit)} · ${pantryMoney(entry.cost_cents)} `);
    if (lots) {
      item.title = entry.id;
      item.append(recipeElement("p", pantryLabel(entry)));
      if (entry.reminder) item.append(recipeElement("p",
        entry.days_to_label === 0 ? "Нагадування: дата на етикетці сьогодні" : `Нагадування: днів до дати — ${entry.days_to_label}`));
    }
    item.append(edit);
    sections.get(status).append(item);
  }
  if (!snapshot.entries.length) contents.append(recipeElement("p", "Комора порожня."));
  recipePantryStock.replaceChildren(contents);
  recipePantryForm.hidden = false;
  if (!recipePantryLines.childElementCount) newPantryRow();
}

function removeEmptyPantryDraft() {
  if (recipePantryLines.childElementCount !== 1) return;
  const row = recipePantryLines.firstElementChild;
  const draft = pantryRowReaders.get(row)();
  if (!draft.product && !draft.query && draft.acquired === "0" && draft.used === "0" &&
      draft.acquired_cost_cents === null && !Object.hasOwn(draft, "corrected_cost_cents") &&
      !draft.label_date && !draft.date_kind && (!draft.opened || draft.opened === "unknown")) row.remove();
}

async function openRecipePantry(groups = []) {
  if (pantryRequest) return;
  recipePantry.hidden = false;
  recipePantryOpen.setAttribute("aria-expanded", "true");
  recipePantryTitle.focus();
  clearPantryPreview();
  setPantryBusy(true);
  const controller = new AbortController();
  pantryRequest = controller;
  recipePantryStatus.textContent = "Читаємо залишки…";
  try {
    const snapshot = await recipeResponse("recipes/pantry", undefined, controller.signal);
    if (pantryRequest !== controller) return;
    showPantryStock(snapshot);
    if (groups.length && !Object.hasOwn(snapshot, "policy_revision")) {
      const existing = new Set(Array.from(recipePantryLines.children, row => {
        const draft = pantryRowReaders.get(row)();
        return JSON.stringify([draft.product, draft.query, draft.unit]);
      }));
      for (const {product, query, unit} of groups) {
        if (!product || !query || !Object.hasOwn(recipeUnits, unit) || unit === "pack" || unit === "piece") continue;
        const key = JSON.stringify([product, query, unit]);
        if (existing.has(key)) continue;
        removeEmptyPantryDraft();
        newPantryRow({product, query, unit});
        existing.add(key);
      }
    }
    recipePantryStatus.textContent = "";
  } catch (error) {
    if (pantryRequest !== controller) return;
    recipePantryStatus.textContent = error.message;
    recipePantryForm.hidden = true;
    recipePantryStock.replaceChildren();
  } finally {
    if (pantryRequest === controller) {
      pantryRequest = undefined;
      setPantryBusy(false);
    }
  }
}

function closeRecipePantry(restoreFocus = true) {
  pantryRequest?.abort();
  pantryRequest = undefined;
  clearPantryPreview();
  setPantryBusy(false);
  recipePantry.hidden = true;
  recipePantryOpen.setAttribute("aria-expanded", "false");
  if (restoreFocus) recipePantryOpen.focus();
}

function showPantryMovements(result) {
  const lines = recipeElement("ul");
  for (const line of result.lines) {
    const preview = recipeElement("li", `${line.product} (${line.query}): ${line.before} + ${line.acquired} − ${
      line.used} = ${recipeAmount(line.after, line.unit)} · залишок: ${pantryMoney(line.cost_cents)}`);
    if (line.lot_id) {
      preview.title = line.lot_id;
      preview.append(recipeElement("p", pantryLabel(line)));
    }
    lines.append(preview);
  }
  recipePantryMovements.replaceChildren(
    recipeElement("p", "Було + придбано − використано = стало"), lines);
}

async function moveRecipePantry(action, draft) {
  setPantryBusy(true);
  const controller = new AbortController();
  pantryRequest = controller;
  try {
    const result = await recipeResponse(`recipes/pantry/${action}`, draft, controller.signal);
    if (pantryRequest !== controller) return;
    showPantryMovements(result);
    if (action === "preview") {
      pantryDraft = draft;
      recipePantryConfirm.hidden = false;
      recipePantryStatus.textContent = "Перевірте рух і підтвердьте його окремо.";
    } else {
      pantryDraft = undefined;
      recipePantryConfirm.hidden = true;
      recipePantryLines.replaceChildren();
      newPantryRow();
      invalidateRecipeCalculations("Запаси комори змінилися. Оновіть ціни.");
      void loadRecipeSuggestions();
      recipePantryStatus.textContent = "Збережено.";
      const current = await recipeResponse("recipes/pantry", undefined, controller.signal);
      if (pantryRequest === controller) showPantryStock(current);
    }
  } catch (error) {
    if (pantryRequest !== controller) return;
    if (error.status === 409) {
      clearPantryPreview();
      if (error.data?.current) showPantryStock(error.data.current);
      recipePantryStatus.textContent = `Комора змінилася. ${error.message} Перевірте залишки й перегляньте рух знову.`;
      invalidateRecipeCalculations("Запаси комори змінилися. Оновіть ціни.");
      void loadRecipeSuggestions();
    } else if (error.status === 403) {
      clearPantryPreview();
      pantrySnapshot = undefined;
      recipePantryLines.replaceChildren();
      recipePantryStock.replaceChildren();
      recipePantryForm.hidden = true;
      recipePantryStatus.textContent = `${error.message} Відкрийте комору знову.`;
      invalidateRecipeCalculations("");
    } else if (action === "confirm" && pantryDraft) {
      recipePantryStatus.textContent = `${error.message} Повторити можна лише те саме підтвердження.`;
      recipePantryConfirm.textContent = "Повторити підтвердження";
    } else if (action === "confirm") {
      recipePantryForm.hidden = true;
      recipePantryStatus.textContent = `Рух збережено, але залишки недоступні. ${error.message} Відкрийте комору знову.`;
    } else {
      recipePantryStatus.textContent = error.message;
    }
  } finally {
    if (pantryRequest === controller) {
      pantryRequest = undefined;
      setPantryBusy(false);
      if (!recipePantryConfirm.hidden) recipePantryConfirm.focus();
    }
  }
}

recipePantryOpen.addEventListener("click", () => void openRecipePantry());
document.getElementById("recipe-pantry-close").addEventListener("click", () => closeRecipePantry());
recipePantryAdd.addEventListener("click", () => {
  clearPantryPreview();
  newPantryRow()?.focus();
});
recipePantryForm.addEventListener("input", clearPantryPreview);
recipePantryForm.addEventListener("change", clearPantryPreview);
recipePantryForm.addEventListener("submit", event => {
  event.preventDefault();
  clearPantryPreview();
  const lines = Array.from(recipePantryLines.children, row => pantryRowReaders.get(row)());
  const {revision, policy_revision} = pantrySnapshot;
  void moveRecipePantry("preview", {confirmation_id: pantryConfirmationId(), revision, policy_revision, lines});
});
recipePantryConfirm.addEventListener("click", () => {
  if (pantryDraft) void moveRecipePantry("confirm", pantryDraft);
});

const recipeQuerySources = {
  automatic: "Автоматичний запит", row: "Виправлено тут",
  memory: "Запам’ятований запит", unresolved: "Потрібно уточнити товар",
};

function recipeIngredient(ingredient, recipe, update, signal, draft) {
  const {correspondence: match, id, raw} = ingredient;
  const item = recipeElement("li");
  item.append(recipeElement("span", raw));
  const editor = recipeElement("details");
  editor.dataset.ingredientId = id;
  const headline = recipeElement("summary", match.query
    ? `${recipeQuerySources[match.source]}: ${match.query}` : recipeQuerySources[match.source]);
  const form = recipeElement("fieldset");
  form.append(recipeElement("legend", `Товарний відповідник: ${raw}`));
  const label = recipeElement("label", "Товарний запит ");
  const input = recipeElement("input");
  input.type = "text";
  input.required = true;
  input.maxLength = 150;
  input.defaultValue = match.query ?? "";
  input.value = draft ?? input.defaultValue;
  label.append(input);
  const status = recipeElement("p");
  status.setAttribute("role", "status");
  const path = `recipes/${recipe.id}/ingredients/${id}`;
  const versions = {revision: recipe.revision, memory_revision: match.memory_revision};
  async function save(action) {
    if (action !== "reset" && !input.reportValidity()) return;
    form.disabled = true;
    try {
      const next = await recipeResponse(`${path}/correspondence`, {
        ...versions, action, ...(action === "reset" ? {} : {query: input.value}),
      }, signal);
      update(next, id, "Товарний відповідник оновлено.", true);
    } catch (error) {
      if (signal.aborted) return;
      if (error.data?.current) update(error.data.current, id, error.message);
      else status.textContent = error.message;
    } finally {
      form.disabled = false;
    }
  }
  form.append(label);
  if (match.choices.length) {
    const choices = recipeElement("p", "Оберіть один відповідник: ");
    for (const choice of match.choices) {
      choices.append(recipeButton(choice, () => { input.value = choice; input.focus(); }));
    }
    form.append(choices);
  }
  form.append(recipeButton("Виправити тут", () => void save("correct")));
  if (match.can_remember) form.append(recipeButton("Запам’ятати", () => void save("remember")));
  if (match.source === "memory" || match.source === "row") {
    const reset = recipeButton("Скинути…", () => {
      const confirm = recipeElement("p", match.can_remember
        ? "Скинути правку рядка та запам’ятований запит для цього продукту?"
        : "Скинути правку цього рядка?");
      confirm.append(recipeButton("Так, скинути", () => void save("reset")), recipeButton("Скасувати", () => {
        confirm.remove();
        reset.hidden = false;
        reset.focus();
      }));
      reset.hidden = true;
      reset.after(confirm);
      confirm.querySelector("button").focus();
    });
    form.append(reset);
  }
  if (match.query) {
    const alternatives = recipeElement("div");
    const find = recipeButton("Варіанти з магазинів", async () => {
      find.disabled = true;
      alternatives.textContent = "Збираємо доступні товари…";
      try {
        const result = await recipeResponse(`${path}/alternatives`, versions, signal);
        alternatives.replaceChildren();
        if (result.message) alternatives.append(recipeElement("p", result.message));
        const list = recipeElement("ul");
        for (const offer of result.offers) {
          const offerRow = recipeElement("li", `${offer.title} · ${offer.store_name} · ${
            offer.price.toLocaleString("uk", {minimumFractionDigits: 2, maximumFractionDigits: 2})} грн `);
          const explanation = recipeElement("div");
          explanation.setAttribute("role", "status");
          const compare = recipeButton("Пояснити відповідність", async () => {
            compare.disabled = true;
            explanation.textContent = "Перевіряємо товар…";
            try {
              const data = await recipeResponse("recipes/compare", {
                product_key: offer.product_key, query: match.query, chains: result.chains,
              }, signal);
              const titles = data.offers.map(item => item.title);
              explanation.textContent = titles.length
                ? `Запиту «${match.query}» відповідає: ${[...new Set(titles)].join("; ")}.`
                : "Чинну відповідність не підтверджено.";
            } catch (error) {
              if (!signal.aborted) explanation.textContent = error.message;
            } finally {
              compare.disabled = false;
            }
          });
          if (offer.title.length <= input.maxLength) {
            offerRow.append(recipeButton("Уточнити запит назвою товару", () => {
              input.value = offer.title;
              input.focus();
            }));
          }
          offerRow.append(compare, explanation);
          list.append(offerRow);
        }
        if (list.childElementCount) alternatives.append(list);
      } catch (error) {
        if (signal.aborted) return;
        if (error.data?.current) update(error.data.current, id, error.message);
        else alternatives.textContent = error.message;
      } finally {
        find.disabled = false;
      }
    });
    alternatives.setAttribute("aria-live", "polite");
    form.append(find, alternatives);
  }
  form.append(status);
  editor.append(headline, form);
  item.append(editor);
  return item;
}

async function openRecipeDetails(row, details, control) {
  control.disabled = true;
  try {
    const [initial, settings] = await Promise.all([
      recipeResponse(`recipes/${row.id}`), recipeResponse("recipes/settings"),
    ]);
    if (!details.isConnected) return;
    let recipe = initial;
    const form = getRecipeForm(recipe, recipeDefaults(settings));
    let requests = new AbortController();
    const editor = recipeElement("div");
    editor.className = "recipe-tools";
    const choice = recipeInput("checkbox", "recipe-combine-choice");
    choice.checked = selectedRecipes.has(recipe.id);
    choice.addEventListener("change", () => {
      if (choice.checked && selectedRecipes.size >= 16) {
        choice.checked = false;
        recipeStatus.textContent = "Можна об’єднати до 16 рецептів.";
        return;
      }
      if (choice.checked) selectedRecipes.add(recipe.id);
      else selectedRecipes.delete(recipe.id);
      showRecipeSelection(true);
    });
    editor.append(recipeLabel("Вибрати для об’єднання", choice));
    const prices = recipeElement("div");
    const calculation = createRecipeCalculation(prices, () => [form], "Розрахувати");
    const edited = delay => {
      calculation.edited(delay);
      if (selectedRecipes.has(form.id)) {
        showRecipeSelection();
        sharedCalculation.edited(delay);
      }
    };
    let portions = recipePortions(form, recipe.servings, edited);
    form.view = {valid: explicit => portions.valid(explicit), calculation};
    const close = () => {
      requests.abort();
      calculation.invalidate("");
      form.view = undefined;
      details.replaceChildren();
      control.hidden = false;
      control.focus();
    };
    const remove = recipeButton("Видалити рецепт…", () => {
      remove.hidden = true;
      const prompt = recipeElement("p", "Видалити цей рецепт із бібліотеки?");
      const cancel = recipeButton("Скасувати", () => {
        prompt.remove();
        remove.hidden = false;
        remove.focus();
      });
      const confirm = recipeButton("Так, видалити", async () => {
        confirm.disabled = cancel.disabled = true;
        try {
          await recipeResponse(`recipes/${recipe.id}/delete`, {revision: recipe.revision, confirm: true});
          requests.abort();
          await loadRecipes();
          recipeStatus.textContent = "Рецепт видалено.";
        } catch (error) {
          if (error.data?.current) {
            requests.abort();
            calculation.invalidate("");
            details.replaceChildren();
            await openRecipeDetails(row, details, control);
          } else {
            confirm.disabled = cancel.disabled = false;
          }
          recipeStatus.textContent = error.message;
        }
      });
      prompt.append(confirm, cancel);
      details.append(prompt);
      cancel.focus();
    });
    const title = recipeElement("h5", "Складники");
    const ingredients = recipeElement("ol");
    function render(openId, saved) {
      const previous = new Map(Array.from(ingredients.querySelectorAll("details[data-ingredient-id]"),
        editor => [editor.dataset.ingredientId, editor]));
      const focused = document.activeElement?.closest("details[data-ingredient-id]")?.dataset.ingredientId;
      let focus;
      ingredients.replaceChildren(...recipe.ingredients.map(ingredient => {
        const prior = previous.get(ingredient.id);
        const input = prior?.querySelector("input");
        const keepDraft = !(saved && ingredient.id === openId) && input && input.value !== input.defaultValue;
        const item = recipeIngredient(ingredient, recipe, update, requests.signal, keepDraft ? input.value : undefined);
        const have = recipeHaveControl(ingredient, form, edited);
        have.className = "recipe-have-label";
        item.querySelector("span").after(have);
        const editor = item.querySelector("details");
        editor.open = prior?.open || ingredient.id === openId;
        if (ingredient.id === openId && (!focused || focused === openId)) focus = editor.querySelector("summary");
        else if (ingredient.id === focused) focus = editor.querySelector("input");
        return item;
      }));
      focus?.focus();
    }
    function update(next, openId, message, saved = false) {
      if (!details.isConnected) return;
      requests.abort();
      requests = new AbortController();
      const original = recipe.servings;
      recipe = next;
      getRecipeForm(recipe, {have: form.defaults, pantryEnabled: form.pantryEnabled});
      if (recipe.servings !== original) {
        const nextPortions = recipePortions(form, recipe.servings, edited);
        portions.fields.replaceWith(nextPortions.fields);
        portions = nextPortions;
      }
      render(openId, saved);
      invalidateRecipeCalculations("Товарний відповідник змінився. Оновіть ціни.");
      void loadRecipeSuggestions();
      recipeStatus.textContent = message;
    }
    render();
    details.replaceChildren(editor, portions.fields, prices, title, ingredients, remove, recipeButton("Закрити деталі", close));
    control.hidden = true;
    choice.focus();
  } catch (error) {
    recipeStatus.textContent = error.message;
  } finally {
    control.disabled = false;
  }
}

function closeRecipePreview() {
  importRequest?.abort();
  importRequest = null;
  activePreview = null;
  previewContent.replaceChildren();
  recipePreview.hidden = true;
  recipePaste.removeAttribute("aria-busy");
  importStatus.textContent = "";
}

function showImportChoices(panel, preview, dish, data, message) {
  panel.replaceChildren();
  const heading = recipeElement("p", message);
  heading.setAttribute("role", "status");
  panel.append(heading);
  for (const row of data.candidates ?? (data.current ? [data.current] : [])) {
    const choice = recipeElement("div");
    choice.append(recipeElement("p", `Збережений запис: ${row.title} (ревізія ${row.revision})`),
      recipeData(row),
      recipeButton("Оновити цей запис", event =>
        void saveRecipe(preview, dish, panel, event.currentTarget, {mode: "update", id: row.id, revision: row.revision})));
    panel.append(choice);
  }
  if (data.separate) panel.append(recipeButton("Зберегти окремо", event =>
    void saveRecipe(preview, dish, panel, event.currentTarget, {mode: "separate"})));
}

async function saveRecipe(preview, dish, panel, control, decision = {}) {
  if (activePreview !== preview || panel.dataset.saving) return;
  panel.dataset.saving = "true";
  control.disabled = true;
  try {
    const row = await recipeResponse("recipes/import/confirm", {
      preview_id: preview.preview_id, dish_key: dish.dish_key, ...decision,
    });
    if (activePreview !== preview) return;
    panel.textContent = `Збережено: ${row.title}.`;
    void loadRecipes();
  } catch (error) {
    if (activePreview !== preview) return;
    if (error.data?.candidates || error.data?.current) {
      showImportChoices(panel, preview, dish, error.data, error.message);
    } else {
      importStatus.textContent = error.message;
      void loadRecipeSources();
    }
  } finally {
    delete panel.dataset.saving;
    control.disabled = false;
  }
}

async function openRecipePreview(url, source = null) {
  closeRecipePreview();
  const controller = new AbortController();
  importRequest = controller;
  recipePaste.setAttribute("aria-busy", "true");
  importStatus.textContent = "Завантаження вибраної сторінки…";
  try {
    const preview = await recipeResponse("recipes/import", {url}, controller.signal);
    if (importRequest !== controller) return;
    activePreview = preview;
    const list = recipeElement("ul");
    list.className = "recipe-choices";
    for (const dish of preview.dishes) {
      const card = recipeCard({...dish, site_name: preview.site_name, source_url: preview.source_url},
        `recipes/import/${preview.preview_id}/${encodeURIComponent(dish.dish_key)}/photo`);
      const panel = recipeElement("div");
      panel.append(recipeButton("Зберегти цю страву", event =>
        void saveRecipe(preview, dish, panel, event.currentTarget)));
      card.append(panel);
      list.append(card);
    }
    previewContent.append(list);
    recipePreview.hidden = false;
    document.querySelector("#recipe-preview-title").scrollIntoView({block: "nearest"});
    importStatus.textContent = preview.issues.length ? preview.issues.join(". ") : "Виберіть страву для збереження.";
  } catch (error) {
    if (importRequest === controller) {
      importStatus.textContent = error.message;
      if (!source) void loadRecipeSources();
    }
  } finally {
    if (importRequest === controller) {
      importRequest = null;
      recipePaste.removeAttribute("aria-busy");
    }
  }
}

function clearRecipeSuggestions(message = "") {
  clearTimeout(suggestionExpiry);
  suggestionList.replaceChildren();
  suggestionStatus.textContent = message;
  for (const [, , badge] of savedRecipes ?? []) badge.hidden = true;
}

async function loadRecipeSuggestions() {
  if (recipeLibrary.hidden || savedRecipes === null) return;
  suggestionRequest?.abort();
  const controller = new AbortController();
  suggestionRequest = controller;
  clearRecipeSuggestions("Підбираємо з відомих цін…");
  const started = performance.now();
  try {
    const params = recipeSeasonal.checked ? "?seasonal=true" : "";
    const data = await recipeResponse(`recipes/suggestions${params}`, undefined, controller.signal);
    if (suggestionRequest !== controller || recipeLibrary.hidden || savedRecipes === null) return;
    recipeSeasonalOption.hidden = !data.seasonal_available;
    if (!data.seasonal_available) recipeSeasonal.checked = false;
    const ttl = data.valid_for_seconds === null ? null : data.valid_for_seconds * 1000 - (performance.now() - started);
    if (ttl !== null && ttl <= 0) {
      clearRecipeSuggestions("Строк актуальності порад сплив. Оновіть їх.");
      return;
    }
    const badges = new Set(data.badges);
    for (const [, , badge, recipe] of savedRecipes) badge.hidden = !badges.has(recipe.id);
    const money = value => `${recipeMoney.format(value)} грн`;
    for (const row of data.suggestions) {
      const item = recipeElement("li");
      const source = recipeElement("p");
      source.append("Джерело: ", recipeLink(row.source.name, row.source.url));
      item.append(recipeElement("h5", row.title), source,
        recipeElement("p", `${row.servings} порц. · Чек ${money(row.checkout_uah)} (${money(row.checkout_per_serving_uah)} за порцію) · Використано ${money(row.used_uah)} (${money(row.used_per_serving_uah)} за порцію)`),
        recipeElement("p", `Магазини: ${row.stores.map(store => store.name).join(", ")}`),
        recipeElement("p", `Вигода: ${row.deals.map(deal => `${deal.ingredient} — ${deal.verdict === "great" ? "дуже вигідно" : "вигідно"}`).join(", ")}`));
      if (row.seasonal?.length) item.append(recipeElement("p", `Сезонна знахідка: ${row.seasonal.join(", ")}`));
      suggestionList.append(item);
    }
    suggestionStatus.textContent = data.reason ?? (data.truncated ? "Показано частину порад." : "");
    if (ttl !== null) suggestionExpiry = setTimeout(() => {
      clearRecipeSuggestions("Строк актуальності порад сплив. Оновіть їх.");
    }, ttl);
  } catch {
    if (suggestionRequest === controller) clearRecipeSuggestions("Не вдалося отримати поради. Спробуйте оновити їх.");
  } finally {
    if (suggestionRequest === controller) suggestionRequest = undefined;
  }
}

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
  if (libraryRequest) {
    refreshRecipes = true;
    return;
  }
  const request = new AbortController();
  libraryRequest = request;
  suggestionRequest?.abort();
  suggestionRequest = undefined;
  clearRecipeSuggestions();
  sharedCalculation.clearMenuPreview();
  savedRecipes = null;
  recipeRetry.hidden = true;
  for (const form of recipeForms.values()) {
    form.view?.calculation.invalidate("");
    form.view = undefined;
  }
  recipeList.replaceChildren();
  recipeStatus.textContent = "Завантаження…";
  try {
    const response = await fetch("recipes", {cache: "no-store", signal: request.signal});
    if (request !== libraryRequest) return;
    if (response.status === 403) {
      disableRecipes();
      return;
    }
    if (!response.ok) throw new Error();
    const rows = await response.json();
    if (request !== libraryRequest || recipeLibrary.hidden) return;
    const ids = new Set(rows.map(row => row.id));
    let changed = false;
    for (const id of recipeForms.keys()) {
      if (ids.has(id)) continue;
      recipeForms.delete(id);
      changed = selectedRecipes.delete(id) || changed;
    }
    if (changed) showRecipeSelection(true);
    savedRecipes = rows.map(row => {
      const item = recipeCard(row);
      const badge = recipeElement("strong", "Зараз вигідно");
      badge.hidden = true;
      item.querySelector("h4").after(badge);
      const details = recipeElement("div");
      const control = recipeButton("Деталі", () => void openRecipeDetails(row, details, control));
      item.append(control, details);
      recipeList.append(item);
      return [item, `${row.title}\n${row.site_name}`.toLocaleLowerCase("uk"), badge, row];
    });
    sharedCalculation.refreshMenuPreviewOptions();
    filterRecipes();
    void loadRecipeSuggestions();
  } catch {
    if (request !== libraryRequest) return;
    recipeStatus.textContent = "Не вдалося прочитати збережені рецепти.";
    recipeRetry.hidden = false;
  } finally {
    if (request === libraryRequest) {
      libraryRequest = null;
      if (refreshRecipes) {
        refreshRecipes = false;
        if (!recipeLibrary.hidden) void loadRecipes();
      }
    }
  }
}

function clearSearch() {
  searchRequest?.controller.abort();
  searchRequest = null;
  recipeSearch.removeAttribute("aria-busy");
  searchStatus.textContent = "";
  searchResults.replaceChildren();
}

function hideRecipeLibrary() {
  suggestionRequest?.abort();
  suggestionRequest = undefined;
  clearRecipeSuggestions();
  recipeSeasonal.checked = false;
  recipeSeasonalOption.hidden = true;
  libraryRequest?.abort();
  libraryRequest = null;
  refreshRecipes = false;
  savedRecipes = null;
  recipeLibrary.hidden = true;
  invalidateRecipeCalculations("");
  for (const form of recipeForms.values()) form.view = undefined;
  sharedRecipeSection.hidden = true;
  closeRecipePantry(false);
  recipeList.replaceChildren();
}

function disableRecipes() {
  recipeAvailability.textContent = "Рецепти вимкнено";
  recipeSettingsAction.hidden = false;
  hideRecipeLibrary();
  recipeSearch.hidden = true;
  recipePaste.hidden = true;
  recipeUrl.value = "";
  closeRecipePreview();
  recipeQuery.value = "";
  recipeSources.querySelectorAll("label").forEach(label => label.remove());
  sourceRevisions.clear();
  clearSearch();
}

function selectedRecipeSources() {
  return [...recipeSources.querySelectorAll("input:checked")].map(input => input.value);
}

function loadRecipeSources() {
  if (sourcesRequest) return sourcesRequest.promise;
  const request = {controller: new AbortController()};
  sourcesRequest = request;
  request.promise = fetchRecipeSources(request);
  return request.promise;
}

async function fetchRecipeSources(request) {
  try {
    const signal = request.controller.signal;
    const [response, policy] = await Promise.all([
      fetch("recipes/sources", {cache: "no-store", signal}),
      readMenuPreviewPolicy(signal).catch(() => null),
    ]);
    if (!response.ok) throw new Error();
    const {enabled, sources} = await response.json();
    if (request !== sourcesRequest) return;
    updateMenuPreviewPolicy(policy ?? {...menuPreviewPolicy, enabled: false});
    if (!enabled) {
      disableRecipes();
      return;
    }
    recipeLibrary.hidden = false;
    const active = sources.filter(source => source.enabled);
    const revisions = new Map(active.map(site => [site.source, site.revision]));
    const policyChanged = host => sourceRevisions.get(host) !== revisions.get(host);
    if (savedRecipes === null || revisions.size !== sourceRevisions.size || active.some(site => policyChanged(site.source))) {
      void loadRecipes();
    }
    if (activePreview && policyChanged(activePreview.source)) closeRecipePreview();
    if (active.length === 0 || searchRequest?.sources.some(policyChanged) ||
        [...searchResults.children].some(group => policyChanged(group.dataset.source))) {
      clearSearch();
    }
    sourceRevisions = revisions;
    const labels = recipeSources.querySelectorAll("label");
    if (labels.length !== active.length || active.some(({source, name}, index) =>
      labels[index].firstChild.value !== source || labels[index].textContent !== ` ${name} (${source})`)) {
      const selected = new Set(selectedRecipeSources());
      labels.forEach(label => label.remove());
      for (const {source, name} of active) {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.value = source;
        input.checked = selected.has(source);
        label.append(input, ` ${name} (${source})`);
        recipeSources.append(label);
      }
    }
    recipeSearch.hidden = recipePaste.hidden = active.length === 0;
    recipeSettingsAction.hidden = !recipeSearch.hidden;
    recipeAvailability.textContent = active.length ? "" : sources.length ? "Увімкніть сайт" : "Додайте сайт";
    return true;
  } catch {
    if (request === sourcesRequest) recipeAvailability.textContent = "Не вдалося прочитати налаштування сайтів.";
  } finally {
    if (request === sourcesRequest) sourcesRequest = null;
  }
}

function renderSearchResults(sources) {
  for (const source of sources) {
    const group = document.createElement("section");
    group.dataset.source = source.source;
    const heading = document.createElement("h4");
    heading.textContent = `${source.name} (${source.source})`;
    group.append(heading);
    let message;
    if (source.message) {
      message = document.createElement("p");
      message.textContent = source.message;
      if (source.until) {
        const date = new Date(source.until).toLocaleString("uk");
        message.append(source.status === "deferred" ? ` (${date})` : ` до ${date}`);
      }
      group.append(message);
    }
    if (source.read_at) {
      const date = document.createElement("p");
      date.textContent = `${source.stale ? "Попередні дані від" : "Карту прочитано"} ${new Date(source.read_at).toLocaleString("uk")}.`;
      group.append(date);
    }
    if (source.status === "deferred") {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "Скасувати";
      const feedback = document.createElement("span");
      feedback.setAttribute("role", "status");
      button.addEventListener("click", async () => {
        button.disabled = true;
        feedback.textContent = "";
        try {
          const response = await fetch("recipes/sitemap/cancel", {
            method: "POST", headers: {"Content-Type": "application/json"}, cache: "no-store",
            body: JSON.stringify({source: source.source, job_id: source.job_id}),
          });
          if (!response.ok) throw new Error();
          const {cancelled} = await response.json();
          button.remove();
          message?.remove();
          feedback.textContent = cancelled ? "Оновлення скасовано." : "Оновлення вже завершилося або було скасовано.";
        } catch {
          feedback.textContent = "Не вдалося скасувати оновлення.";
          button.disabled = false;
        }
      });
      group.append(button, feedback);
    }
    const list = document.createElement("ul");
    for (const {title, url} of source.results) {
      const item = document.createElement("li");
      const link = document.createElement("a");
      link.href = url;
      link.target = "_blank";
      link.rel = "noreferrer";
      link.textContent = title;
      item.append(link, recipeButton("Переглянути рецепт", () => void openRecipePreview(url, source.source)));
      list.append(item);
    }
    if (list.childElementCount) group.append(list);
    searchResults.append(group);
  }
}

recipeSearch.addEventListener("submit", async event => {
  event.preventDefault();
  if (recipeSearch.hidden) return;
  const query = recipeQuery.value.trim();
  const sources = selectedRecipeSources();
  if (!query || sources.length === 0) {
    searchStatus.textContent = query ? "Виберіть сайти для пошуку." : "Уведіть пошукову фразу.";
    return;
  }
  clearSearch();
  const request = {controller: new AbortController(), sources};
  searchRequest = request;
  searchStatus.textContent = "Пошук…";
  recipeSearch.setAttribute("aria-busy", "true");
  try {
    const response = await fetch("recipes/search", {
      method: "POST", headers: {"Content-Type": "application/json"}, cache: "no-store",
      body: JSON.stringify({query, sources}), signal: request.controller.signal,
    });
    if (request !== searchRequest) return;
    if (response.status === 403) {
      disableRecipes();
      void loadRecipeSources();
      return;
    }
    if (response.status === 400) {
      searchStatus.textContent = "Перевірте пошукову фразу й вибрані сайти.";
      void loadRecipeSources();
      return;
    }
    if (!response.ok) throw new Error();
    const results = (await response.json()).sources;
    if (request !== searchRequest) return;
    renderSearchResults(results);
    searchStatus.textContent = results.every(source => source.status === "empty") ? "Змініть запит" :
      results.some(source => source.results.length) ? "Пошук завершено." : "Немає результатів із вибраних сайтів.";
  } catch {
    if (request === searchRequest) searchStatus.textContent = "Не вдалося виконати пошук.";
  } finally {
    if (request === searchRequest) {
      searchRequest = null;
      recipeSearch.removeAttribute("aria-busy");
    }
  }
});

const recipeSettingsSection = document.querySelector("#recipe-settings");
const recipeSettingsTitle = document.querySelector("#recipe-settings-title");
const recipeSettingsForm = document.querySelector("#recipe-settings-form");
const recipeSettingsOpen = document.querySelector("#recipe-settings-open");
const recipeSettingsBack = document.querySelector("#recipe-settings-back");
const recipeSettingsStatus = document.querySelector("#recipe-settings-status");
const recipeTodoSettings = recipeElement("div");
recipeSettingsStatus.after(recipeTodoSettings);
const recipeSettingsError = document.querySelector("#recipe-settings-error");
const recipeSettingsReload = document.querySelector("#recipe-settings-reload");
const recipeSettingsSave = document.querySelector("#recipe-settings-save");
const recipeSettingsReset = document.querySelector("#recipe-settings-reset");
const recipeBuiltinSites = document.querySelector("#recipe-setting-builtins");
const recipeCustomSites = document.querySelector("#recipe-setting-custom-sites");
const recipeSettingsSchema = 1;
const recipeSettingsFields = new Map();
let recipeSettingsRequest = null;
let recipeSettingsSnapshot = null;
let recipeSettingsSaving = false;
let recipeSettingsStale = false;

for (const group of recipeSettingsForm.querySelectorAll("[data-recipe-setting]")) {
  const key = group.dataset.recipeSetting;
  const control = group.querySelector("[data-value]") ?? recipeCustomSites;
  const inherit = document.createElement("input");
  inherit.type = "checkbox";
  inherit.id = `${control.id}-inherit`;
  const label = document.createElement("label");
  label.append(inherit, " Успадковувати");
  const source = document.createElement("span");
  const mode = document.createElement("p");
  mode.append(label, source);
  group.append(mode);
  const field = {group, control, inherit, source, dirty: false};
  recipeSettingsFields.set(key, field);
  group.addEventListener("input", event => {
    if (!event.target.matches("input, select, textarea")) return;
    if (event.target !== inherit) inherit.checked = false;
    control.removeAttribute("aria-invalid");
    field.dirty = true;
    recipeSettingsStatus.textContent = "Є незбережені зміни.";
  });
}

function showRecipeBuiltinSites(builtins, sites) {
  const configured = new Map(sites.map(site => [site.host, site]));
  for (const {host, name} of builtins) {
    const site = configured.get(host);
    const added = document.createElement("input");
    added.type = "checkbox";
    added.dataset.builtinHost = host;
    added.checked = site !== undefined;
    const enabled = document.createElement("input");
    enabled.type = "checkbox";
    enabled.dataset.builtinEnabled = host;
    enabled.checked = site?.enabled !== false;
    enabled.disabled = !added.checked;
    const addLabel = document.createElement("label");
    addLabel.append(added, ` Додати ${name} (${host})`);
    const enabledLabel = document.createElement("label");
    enabledLabel.append(enabled, " Увімкнено");
    enabled.setAttribute("aria-label", `Увімкнено: ${name} (${host})`);
    const row = document.createElement("li");
    row.append(addLabel, " — ", enabledLabel);
    added.addEventListener("input", () => { enabled.disabled = !added.checked; });
    recipeBuiltinSites.append(row);
    configured.delete(host);
  }
  recipeCustomSites.value = JSON.stringify([...configured.values()], null, 2);
}

function renderRecipeSettings(snapshot) {
  if (snapshot.schema_version !== recipeSettingsSchema) throw new Error("unsupported_policy_schema");
  document.querySelector("#recipe-setting-known-chains").textContent = snapshot.chains.join(", ");
  document.querySelector("#recipe-setting-measure-version").textContent = snapshot.catalogs.measures;
  document.querySelector("#recipe-setting-weights-version").textContent = snapshot.catalogs.produce_weights;
  recipeBuiltinSites.replaceChildren();
  for (const [key, field] of recipeSettingsFields) {
    const {value, source} = snapshot.effective[key];
    field.dirty = false;
    field.inherit.checked = !Object.hasOwn(snapshot.values, key);
    field.source.textContent = field.inherit.checked
      ? (source === "addon" ? " — зараз діє значення додатка" : " — зараз діє типове значення")
      : " — зараз діє власне значення";
    field.control.removeAttribute("aria-invalid");
    if (key === "recipe_sites") showRecipeBuiltinSites(snapshot.builtins, value);
    else if (field.control.type === "checkbox") field.control.checked = value;
    else if (field.control.dataset.json) field.control.value = JSON.stringify(value, null, 2);
    else field.control.value = value;
  }
  recipeSettingsSnapshot = snapshot;
}

const recipeSettingsErrors = {
  invalid_json: "Некоректний запит налаштувань.",
  invalid_policy: "Некоректний запит налаштувань.",
  unsupported_policy_schema: "Версія налаштувань не підтримується. Оновіть сторінку.",
  invalid_policy_revision: "Некоректна версія даних. Відкрийте налаштування знову.",
  unknown_policy_field: "Це поле не підтримується.",
  invalid_policy_value: "Значення неприпустиме. Перевірте тип і допустимі межі.",
  invalid_recipe_sites: "Перевірте формат профілів, унікальність хостів і псевдонімів та ліміт у 16 сайтів.",
  invalid_recipe_chains: "Укажіть список відомих кодів мереж без повторів.",
  invalid_recipe_criterion: "Виберіть доступний критерій.",
  invalid_recipe_pantry: "Перевірте список канонічних назв складників.",
  invalid_recipe_measures: "Перевірте групи, ключі та значення мір.",
  invalid_recipe_produce_weights: "Перевірте назви складників і значення маси.",
};

function setRecipeSettingsError(message, field) {
  const label = field?.group.querySelector("legend").textContent;
  recipeSettingsError.textContent = label ? `${label}: ${message}` : message;
  if (field) {
    field.control.setAttribute("aria-invalid", "true");
    field.control.focus();
  }
}

async function loadRecipeSettings(notice = "", restoreFocus = null) {
  recipeSettingsRequest?.abort();
  const request = new AbortController();
  recipeSettingsRequest = request;
  recipeSettingsSnapshot = null;
  recipeSettingsStale = false;
  lockRecipeSettings(false);
  recipeSettingsForm.hidden = true;
  recipeSettingsReload.hidden = true;
  recipeTodoSettings.replaceChildren();
  recipeSettingsError.textContent = "";
  recipeSettingsStatus.textContent = notice ? `${notice} Оновлення…` : "Завантаження налаштувань…";
  recipeSettingsSection.setAttribute("aria-busy", "true");
  try {
    const response = await fetch("recipes/settings", {mode: "same-origin", cache: "no-store", signal: request.signal});
    if (!response.ok) throw new Error();
    const snapshot = await response.json();
    if (request !== recipeSettingsRequest) return;
    renderRecipeSettings(snapshot);
    recipeSettingsForm.hidden = false;
    void loadTodoSettings(request.signal);
    if (restoreFocus && document.activeElement === document.body) restoreFocus.focus();
  } catch (error) {
    if (request !== recipeSettingsRequest) return;
    const message = error.message === "unsupported_policy_schema" ? recipeSettingsErrors.unsupported_policy_schema
      : "Не вдалося прочитати налаштування рецептів.";
    setRecipeSettingsError(message);
    recipeSettingsReload.hidden = false;
    if (restoreFocus && document.activeElement === document.body) recipeSettingsReload.focus();
  } finally {
    if (request === recipeSettingsRequest) {
      recipeSettingsRequest = null;
      recipeSettingsSection.removeAttribute("aria-busy");
      recipeSettingsStatus.textContent = notice;
    }
  }
}

async function loadTodoSettings(signal) {
  let targets;
  try {
    targets = await recipeResponse("recipes/commands", undefined, signal);
  } catch {
    if (signal.aborted) return;
  }
  if (signal.aborted) return;
  recipeTodoSettings.replaceChildren(recipePlanList([
    `Список покупок HA: ${describeTodoTarget(targets?.shopping)}`,
    `Список самовивозу HA: ${describeTodoTarget(targets?.pickup)}`,
  ]));
}

function readSettingJson(control, kind, nullable = false) {
  let parsed;
  try {
    parsed = JSON.parse(control.value);
  } catch {
    throw new Error("Некоректний JSON. Перевірте лапки, коми та дужки.");
  }
  if (nullable && parsed === null) return parsed;
  if (kind === "array" ? !Array.isArray(parsed) : parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error(kind === "array" ? "Потрібен масив JSON у квадратних дужках." : "Потрібен об’єкт JSON у фігурних дужках.");
  }
  return parsed;
}

function readRecipeSetting(key, control) {
  if (key === "recipe_sites") {
    const custom = readSettingJson(control, "array");
    const sites = [];
    const builtins = new Set();
    for (const added of recipeBuiltinSites.querySelectorAll("[data-builtin-host]")) {
      const host = added.dataset.builtinHost;
      builtins.add(host);
      if (added.checked) sites.push({host, enabled: added.closest("li").querySelector("[data-builtin-enabled]").checked});
    }
    if (custom.some(site => builtins.has(site?.host))) {
      throw new Error("Готові профілі додаються прапорцями, а не через JSON.");
    }
    return sites.concat(custom);
  }
  if (control.dataset.json) return readSettingJson(control, control.dataset.json, key === "recipe_chains");
  if (control.type === "checkbox") return control.checked;
  if (control.type === "number") {
    if (!control.validity.valid) throw new Error(`Укажіть ціле число від ${control.min} до ${control.max}.`);
    return control.valueAsNumber;
  }
  return control.value;
}

function refreshRecipePane() {
  sourcesRequest?.controller.abort();
  sourcesRequest = null;
  hideRecipeLibrary();
  clearSearch();
  closeRecipePreview();
  recipeSearch.hidden = recipePaste.hidden = true;
  recipeSettingsAction.hidden = true;
  recipeAvailability.textContent = "Оновлення…";
  void loadRecipeSources();
}

function lockRecipeSettings(locked) {
  recipeSettingsSaving = locked;
  for (const {group} of recipeSettingsFields.values()) group.disabled = locked;
  recipeSettingsSave.disabled = locked || recipeSettingsStale;
  recipeSettingsReset.disabled = locked || recipeSettingsStale;
  recipeSettingsForm.setAttribute("aria-busy", String(locked));
}

async function saveRecipeSettings(values, reset, trigger) {
  const {revision} = recipeSettingsSnapshot;
  lockRecipeSettings(true);
  recipeSettingsStatus.textContent = reset ? "Скидання…" : "Збереження…";
  recipeSettingsError.textContent = "";
  let notice = "";
  let fieldError;
  let requestError;
  try {
    const response = await fetch("recipes/settings", {
      method: "POST", mode: "same-origin", headers: {"Content-Type": "application/json"}, cache: "no-store",
      body: JSON.stringify(reset ? {schema_version: recipeSettingsSchema, revision, values, reset: true}
        : {schema_version: recipeSettingsSchema, revision, values}),
    });
    if (response.status === 409) {
      recipeSettingsStale = true;
      refreshRecipePane();
    } else if (response.ok) {
      notice = reset ? "Налаштування скинуто." : "Налаштування збережено.";
      refreshRecipePane();
    } else {
      const result = await response.json();
      fieldError = recipeSettingsFields.get(result.field);
      if (Object.hasOwn(recipeSettingsErrors, result.error)) requestError = recipeSettingsErrors[result.error];
      else if (fieldError && result.error === `invalid_${result.field}`) requestError = recipeSettingsErrors.invalid_policy_value;
      else throw new Error();
    }
  } catch {
    requestError = "Не вдалося зберегти налаштування рецептів. Спробуйте ще раз.";
  } finally {
    lockRecipeSettings(false);
  }
  if (recipeSettingsSection.hidden) return;
  recipeSettingsStatus.textContent = "";
  if (notice) {
    await loadRecipeSettings(notice, trigger);
  } else if (recipeSettingsStale) {
    setRecipeSettingsError("Налаштування вже змінено в іншому місці. Ваші правки не збережено. Завантажте актуальні значення, перш ніж продовжити.");
    recipeSettingsReload.hidden = false;
    recipeSettingsReload.focus();
  } else {
    setRecipeSettingsError(requestError, fieldError);
    if (!fieldError && document.activeElement === document.body) trigger.focus();
  }
}

recipeSettingsOpen.addEventListener("click", event => navigate("recipe-settings", { trigger: event.currentTarget }));
recipeSettingsAction.addEventListener("click", event => navigate("recipe-settings", { trigger: event.currentTarget }));
recipeSettingsBack.addEventListener("click", () => backTo("recipes", recipeSettingsOpen));
recipeSettingsReload.addEventListener("click", () => {
  if (recipeSettingsStale && !window.confirm("Завантажити актуальні налаштування й відкинути незбережені правки?")) return;
  recipeSettingsTitle.focus();
  void loadRecipeSettings();
});
recipeSettingsForm.addEventListener("submit", event => {
  event.preventDefault();
  if (!recipeSettingsSnapshot || recipeSettingsSaving || recipeSettingsStale) return;
  const values = {};
  const previous = recipeSettingsSnapshot.values;
  recipeSettingsError.textContent = "";
  for (const [key, field] of recipeSettingsFields) {
    if (!field.dirty) continue;
    if (field.inherit.checked) {
      if (Object.hasOwn(previous, key)) values[key] = null;
    } else {
      try {
        const value = readRecipeSetting(key, field.control);
        if (value === null ? Object.hasOwn(previous, key) : JSON.stringify(previous[key]) !== JSON.stringify(value)) {
          values[key] = value;
        }
      } catch (error) {
        setRecipeSettingsError(error.message, field);
        return;
      }
    }
  }
  if (Object.keys(values).length) void saveRecipeSettings(values, false, recipeSettingsSave);
  else recipeSettingsStatus.textContent = "Немає змін для збереження.";
});
recipeSettingsReset.addEventListener("click", () => {
  if (!recipeSettingsSnapshot || recipeSettingsSaving || recipeSettingsStale) return;
  if (window.confirm("Скинути всі налаштування рецептів і відкинути незбережені правки? Бібліотека й запаси залишаться.")) {
    void saveRecipeSettings({}, true, recipeSettingsReset);
  }
});
recipeFilter.addEventListener("input", filterRecipes);
recipeRetry.addEventListener("click", () => void loadRecipes());
recipeSeasonal.addEventListener("change", () => void loadRecipeSuggestions());
document.getElementById("recipe-suggestions-refresh").addEventListener("click", () => void loadRecipeSuggestions());
window.addEventListener("focus", () => {
  if (!recipeSection.hidden) {
    void loadRecipeSources();
    void loadRecipeSuggestions();
  }
});
recipePaste.addEventListener("submit", event => {
  event.preventDefault();
  if (!recipePaste.hidden) void openRecipePreview(recipeUrl.value.trim());
});
document.querySelector("#recipe-preview-close").addEventListener("click", closeRecipePreview);
window.addEventListener("pagehide", () => {
  forRecipeCalculations(calculation => calculation.clearMenuPreview());
  clearSearch();
  closeRecipePreview();
});
const panelMain = document.getElementById("panel-main");
const publicCatalog = document.body.classList.contains("public-catalog");
const showProducts = document.getElementById("show-products");
const showSaved = document.getElementById("show-saved");
const showCart = document.getElementById("show-cart");
const savedViews = {
  bookmarks: { button: document.getElementById("show-bookmarks"), view: document.getElementById("bookmarks-view") },
  watches: { button: document.getElementById("show-watches"), view: document.getElementById("watches-view") },
};
const productRoutes = new Set(["products", "saved", "cart"]);
const showMore = document.getElementById("show-more");
const moreOptions = document.getElementById("more-options");
const sections = new Map([
  ["products", document.getElementById("product-section")],
  ["saved", document.getElementById("saved-section")],
  ["cart", document.getElementById("cart-section")],
  ["recipes", recipeSection],
  ["accounts", accountSection],
  ["receipts", document.getElementById("receipt-section")],
  ["plans", document.getElementById("plan-section")],
  ["packages", document.getElementById("package-section")],
  ["targets", document.getElementById("target-section")],
  ["recipe-settings", recipeSettingsSection],
]);
const priceTargets = createPriceTargetView(sections.get("targets"));
let receiptView;
const entries = new Map();
let nextEntry = 0;
let currentEntry;
function setProductsEnabled(enabled) {
  if (publicCatalog) return;
  const changed = showCart.hidden === enabled;
  showProducts.hidden = showSaved.hidden = showCart.hidden = !enabled;
  if (!enabled && productRoutes.has(currentEntry.route)) navigate("recipes", { replace: true });
  else if (enabled && changed) void cart.load();
}
const cartCalculate = document.getElementById("cart-calculate");
const cart = createCartView({
  disable: () => setProductsEnabled(false),
  findProduct: () => navigate("products"),
  returnToCart: () => navigate("cart", { replace: true, focus: document.querySelector("#cart-online-comparison > summary") }),
  onRevision: revision => {
    sharedCalculation.cartChanged(revision);
    for (const form of recipeForms.values()) form.view?.calculation.cartChanged(revision);
  },
});
const products = createProductView({
  openDetail: detail => navigate("products", { detail }),
  closeDetail: () => backTo("products"),
  setEnabled: setProductsEnabled,
  cart,
});

function setMore(open) {
  moreOptions.hidden = !open;
  showMore.setAttribute("aria-expanded", String(open));
}

function remember(entry, trigger = document.activeElement) {
  entry.top = window.scrollY;
  entry.trigger = trigger;
}

function leave({ route, savedView }) {
  if (route === "products" || showProducts.hidden) {
    products.leave();
    cart.leaveMatching();
  }
  if (route === "saved") products[savedView].leave();
  if (route === "plans") planView.leave();
  if (route === "packages") packageHistory.leave();
  if (route === "targets") priceTargets.leave();
  if (route === "receipts") receiptView.leave();
  if (route === "accounts") {
    accountsRequest?.abort();
    socket?.close();
  }
  if (route === "recipes") {
    forRecipeCalculations(calculation => calculation.clearMenuPreview());
    sourcesRequest?.controller.abort();
    sourcesRequest = null;
    libraryRequest?.abort();
    libraryRequest = null;
    refreshRecipes = false;
    searchRequest?.controller.abort();
    searchRequest = null;
    recipeSearch.removeAttribute("aria-busy");
    if (importRequest) closeRecipePreview();
  }
  if (route === "recipe-settings") {
    recipeSettingsRequest?.abort();
    recipeSettingsRequest = null;
    recipeSettingsSection.removeAttribute("aria-busy");
  }
}

async function renderRoute(entry, { restore = false, initial = false, focus, calculateCart = false } = {}) {
  const previous = currentEntry;
  currentEntry = entry;
  if (previous && (previous.route !== entry.route || previous.savedView !== entry.savedView)) leave(previous);
  setMore(false);
  for (const [route, section] of sections) section.hidden = route !== entry.route;
  for (const button of [showProducts, showSaved, showRecipes, showCart]) {
    if (entry.route === button.dataset.route || (button === showRecipes && entry.route === "recipe-settings")) {
      button.setAttribute("aria-current", "page");
    } else {
      button.removeAttribute("aria-current");
    }
  }

  const section = sections.get(entry.route);
  const heading = section.querySelector("h2");
  let target = focus ?? heading;
  let recipeSourcesLoading;
  if (entry.route === "products") {
    target = products.select(entry.detail ?? null);
    if (entry.detail == null && (previous?.detail || previous?.route !== "products")) {
      const returning = restore && previous?.detail != null;
      const loading = products.load({ reorder: returning });
      if (returning) {
        await loading;
        if (currentEntry !== entry) return;
      }
    }
    if (restore && entry.detail == null && entry.detailOrigin != null) target = products.focusTarget(entry.detailOrigin);
  } else if (entry.route === "saved") {
    for (const [name, { button, view }] of Object.entries(savedViews)) {
      view.hidden = name !== entry.savedView;
      if (view.hidden) button.removeAttribute("aria-current");
      else button.setAttribute("aria-current", "page");
    }
    const { view } = savedViews[entry.savedView];
    target = view.querySelector("h2");
    const loading = products[entry.savedView].load();
    if (restore) {
      await loading;
      if (currentEntry !== entry) return;
      const key = entry.trigger?.closest(".bookmark-row")?.dataset.productKey;
      const watchId = entry.trigger?.closest(".watch-row")?.dataset.watchId;
      if (key != null) target = view.querySelector(`[data-product-key="${CSS.escape(key)}"] .bookmark-remove`) ?? target;
      else if (watchId != null) target = view.querySelector(`[data-watch-id="${CSS.escape(watchId)}"] .watch-remove`) ?? target;
    }
  } else if (entry.route === "cart") {
    const loading = cart.load();
    if (restore) {
      await loading;
      if (currentEntry !== entry) return;
    }
  } else if (entry.route === "receipts") {
    receiptView ??= createReceiptView(section, navigate);
    receiptView.enter();
  } else if (entry.route === "accounts") {
    void refresh();
  } else if (entry.route === "recipes") {
    recipeSourcesLoading = loadRecipeSources();
  } else if (entry.route === "plans") {
    planView.enter();
  } else if (entry.route === "packages") {
    packageHistory.enter();
  } else if (entry.route === "targets") {
    priceTargets.enter(previous == null ? new URLSearchParams(location.search) : null);
  } else if (!recipeSettingsSaving) {
    void loadRecipeSettings();
  }

  if (restore && entry.detailOrigin == null && entry.trigger?.isConnected &&
      !entry.trigger.closest("[hidden]") && !entry.trigger.disabled && entry.trigger !== document.body) {
    target = entry.trigger;
  }
  if (!initial) {
    target.focus({ preventScroll: true });
    window.scrollTo(0, restore ? entry.top : (entry.detail ? heading.offsetTop : 0));
    if (entry.detail || entry.detailOrigin) target.scrollIntoView({ block: "nearest" });
  }
  if (calculateCart && await recipeSourcesLoading && currentEntry === entry) {
    sharedRecipeSection.hidden = false;
    if (document.activeElement === heading) sharedRecipeTitle.focus();
    void sharedCalculation.runWithCart();
  }
}

function navigate(route, { detail, savedView, trigger, replace = false, initial = false, focus, calculateCart = false } = {}) {
  if (publicCatalog) route = "products";
  else if (productRoutes.has(route) && showProducts.hidden) route = "recipes";
  savedView = route === "saved" ? (savedView ?? "bookmarks") : undefined;
  if (!replace && currentEntry?.route === route && currentEntry.detail === detail && currentEntry.savedView === savedView) return;
  if (currentEntry && !replace) {
    remember(currentEntry, trigger);
    currentEntry.detailOrigin = detail;
  }
  const previous = replace ? currentEntry?.parent : currentEntry?.id;
  const entry = { id: ++nextEntry, route, detail, savedView, parent: previous, top: 0 };
  if (replace && currentEntry) entries.delete(currentEntry.id);
  entries.set(entry.id, entry);
  history[replace ? "replaceState" : "pushState"](
    { panelEntry: entry.id }, "", `${location.pathname}${location.search}#${savedView === "watches" ? "watches" : route}`,
  );
  void renderRoute(entry, { initial, focus, calculateCart });
}

function backTo(route, focus) {
  const parent = entries.get(currentEntry.parent);
  if (parent?.route === route) history.back();
  else navigate(route, { replace: true, focus });
}

function navigateFromHash(initial = false) {
  const route = location.hash.slice(1);
  if (route === "watches") navigate("saved", { savedView: "watches", replace: true });
  else {
    const fallback = new URLSearchParams(location.search).get("tab") === "targets" ? "targets" : "products";
    navigate(sections.has(route) ? route : fallback, { replace: true, initial });
  }
}

history.scrollRestoration = "manual";
window.addEventListener("popstate", event => {
  const entry = entries.get(event.state?.panelEntry);
  if (!entry) {
    navigateFromHash();
    return;
  }
  remember(currentEntry);
  if (productRoutes.has(entry.route) && showProducts.hidden) navigate("recipes", { replace: true });
  else void renderRoute(entry, { restore: true });
});
showProducts.addEventListener("click", () => navigate("products"));
showSaved.addEventListener("click", () => navigate("saved"));
showCart.addEventListener("click", () => navigate("cart"));
cartCalculate.addEventListener("click", () => navigate("recipes", { trigger: cartCalculate, calculateCart: true }));
for (const [savedView, { button }] of Object.entries(savedViews)) {
  button.addEventListener("click", () => navigate("saved", { savedView }));
}
showRecipes.addEventListener("click", () => navigate("recipes"));
showAccounts.addEventListener("click", () => navigate("accounts", { trigger: showMore }));
document.getElementById("show-receipts").addEventListener("click", () => navigate("receipts", { trigger: showMore }));
document.getElementById("account-receipts").addEventListener("click", event => {
  navigate("receipts", { trigger: event.currentTarget });
});
document.getElementById("show-plans").addEventListener("click", () => navigate("plans", { trigger: showMore }));
document.getElementById("show-packages").addEventListener("click", () => navigate("packages", { trigger: showMore }));
document.getElementById("show-targets").addEventListener("click", () => navigate("targets", { trigger: showMore }));
showMore.addEventListener("click", () => setMore(moreOptions.hidden));
document.addEventListener("pointerdown", event => {
  if (!moreOptions.hidden && !showMore.parentElement.contains(event.target)) setMore(false);
});
showMore.parentElement.addEventListener("keydown", event => {
  if (event.key === "Escape" && !moreOptions.hidden) {
    setMore(false);
    showMore.focus();
  }
});
document.getElementById("skip-panel").addEventListener("click", event => {
  event.preventDefault();
  panelMain.focus();
});
document.addEventListener("catalog-review-decided", ({ detail }) => {
  if (detail.decision === "approve" && currentEntry.route === "products") void products.load();
});
window.addEventListener("focus", () => {
  if (currentEntry.route === "products" || showProducts.hidden) void products.load();
  else if (currentEntry.route === "saved") void products[currentEntry.savedView].load();
  if (!showCart.hidden) void cart.load();
});
navigateFromHash(!location.hash);
void cart.load();
if (window.parent !== window) {
  let parentRoute;
  window.addEventListener("message", event => {
    if (event.source !== window.parent || event.origin !== location.origin ||
        event.data?.type !== "home-assistant/properties") return;
    const route = event.data.route?.path?.slice(1);
    if (route !== parentRoute && (route === "recipe-settings" || route === "accounts" || route === "receipts")) {
      navigate(route, { replace: true });
    }
    parentRoute = route;
  });
  window.parent.postMessage({type: "home-assistant/subscribe-properties"}, location.origin);
}
