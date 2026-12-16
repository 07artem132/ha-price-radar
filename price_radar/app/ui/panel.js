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
const recipeLibrary = document.querySelector("#recipe-library");
const recipeAvailability = document.querySelector("#recipe-availability");
const recipeSearch = document.querySelector("#recipe-search");
const recipeQuery = document.querySelector("#recipe-query");
const recipeSources = document.querySelector("#recipe-sources");
const searchStatus = document.querySelector("#recipe-search-status");
const searchResults = document.querySelector("#recipe-results");
let searchRequest = null;
let loadingSources = false;
let sourceRevisions = new Map();
let savedRecipes = null;
let loadingRecipes = false;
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
    if (response.status === 403) {
      disableRecipes();
      void loadRecipeSources();
    }
    const until = data?.until ? ` до ${new Date(data.until).toLocaleString("uk")}` : "";
    throw Object.assign(new Error(`${data?.message ?? "Не вдалося виконати дію з рецептом"}${until}.`), {data});
  }
  return data;
}

const recipeQuerySources = {
  automatic: "Автоматичний запит", row: "Виправлено тут",
  memory: "Запам’ятований запит", unresolved: "Потрібно уточнити товар",
};

function recipeIngredient(ingredient, recipe, update, signal) {
  const {correspondence: match, id, raw} = ingredient;
  const item = recipeElement("li");
  item.append(recipeElement("span", raw));
  const editor = recipeElement("details");
  const headline = recipeElement("summary", match.query
    ? `${recipeQuerySources[match.source]}: ${match.query}` : recipeQuerySources[match.source]);
  const form = recipeElement("fieldset");
  form.append(recipeElement("legend", `Товарний відповідник: ${raw}`));
  const label = recipeElement("label", "Товарний запит ");
  const input = recipeElement("input");
  input.type = "text";
  input.required = true;
  input.maxLength = 150;
  input.value = match.query ?? "";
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
      update(next, id, "Товарний відповідник оновлено.");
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
    let recipe = await recipeResponse(`recipes/${row.id}`);
    let requests = new AbortController();
    const close = () => {
      requests.abort();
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
    function render(openId) {
      let opened;
      ingredients.replaceChildren(...recipe.ingredients.map(ingredient => {
        const item = recipeIngredient(ingredient, recipe, update, requests.signal);
        if (ingredient.id === openId) {
          opened = item.querySelector("details");
          opened.open = true;
        }
        return item;
      }));
      opened?.querySelector("summary").focus();
    }
    function update(next, openId, message) {
      if (!details.isConnected) return;
      requests.abort();
      requests = new AbortController();
      recipe = next;
      render(openId);
      recipeStatus.textContent = message;
    }
    render();
    details.replaceChildren(title, ingredients, remove, recipeButton("Закрити деталі", close));
    control.hidden = true;
    remove.focus();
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
  if (loadingRecipes) {
    refreshRecipes = true;
    return;
  }
  loadingRecipes = true;
  savedRecipes = null;
  recipeRetry.hidden = true;
  recipeList.replaceChildren();
  recipeStatus.textContent = "Завантаження…";
  try {
    const response = await fetch("recipes", {cache: "no-store"});
    if (response.status === 403) {
      disableRecipes();
      return;
    }
    if (!response.ok) throw new Error();
    const rows = await response.json();
    if (recipeLibrary.hidden) return;
    savedRecipes = rows.map(row => {
      const item = recipeCard(row);
      const details = recipeElement("div");
      const control = recipeButton("Деталі", () => void openRecipeDetails(row, details, control));
      item.append(control, details);
      recipeList.append(item);
      return [item, `${row.title}\n${row.site_name}`.toLocaleLowerCase("uk")];
    });
    filterRecipes();
  } catch {
    recipeStatus.textContent = "Не вдалося прочитати збережені рецепти.";
    recipeRetry.hidden = false;
  } finally {
    loadingRecipes = false;
    if (refreshRecipes) {
      refreshRecipes = false;
      if (!recipeLibrary.hidden) void loadRecipes();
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

function disableRecipes() {
  recipeAvailability.textContent = "Рецепти вимкнено";
  recipeLibrary.hidden = true;
  recipeSearch.hidden = true;
  recipePaste.hidden = true;
  recipeUrl.value = "";
  closeRecipePreview();
  recipeQuery.value = "";
  recipeSources.querySelectorAll("label").forEach(label => label.remove());
  sourceRevisions.clear();
  savedRecipes = null;
  recipeList.replaceChildren();
  clearSearch();
}

function selectedRecipeSources() {
  return [...recipeSources.querySelectorAll("input:checked")].map(input => input.value);
}

async function loadRecipeSources() {
  if (loadingSources) return;
  loadingSources = true;
  try {
    const response = await fetch("recipes/sources", {cache: "no-store"});
    if (!response.ok) throw new Error();
    const {enabled, sources} = await response.json();
    if (!enabled) {
      disableRecipes();
      return;
    }
    recipeLibrary.hidden = false;
    const selected = new Set(selectedRecipeSources());
    const active = sources.filter(source => source.enabled);
    const revisions = new Map(active.map(site => [site.source, site.revision]));
    const policyChanged = host => sourceRevisions.get(host) !== revisions.get(host);
    if (savedRecipes === null || revisions.size !== sourceRevisions.size || active.some(site => policyChanged(site.source))) {
      void loadRecipes();
    }
    if (activePreview && policyChanged(activePreview.source)) closeRecipePreview();
    sourceRevisions = revisions;
    recipeSources.querySelectorAll("label").forEach(label => label.remove());
    for (const {source, name} of active) {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = source;
      input.checked = selected.has(source);
      label.append(input, ` ${name} (${source})`);
      recipeSources.append(label);
    }
    recipeSearch.hidden = recipePaste.hidden = active.length === 0;
    recipeAvailability.textContent = active.length ? "" : sources.length ? "Увімкніть сайт" : "Додайте сайт";
    if (active.length === 0 || searchRequest?.sources.some(host => !revisions.has(host)) ||
        [...searchResults.children].some(group => !revisions.has(group.dataset.source))) {
      clearSearch();
    }
  } catch {
    recipeAvailability.textContent = "Не вдалося прочитати налаштування сайтів.";
  } finally {
    loadingSources = false;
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

function selectRecipes(selected) {
  accountSection.hidden = selected;
  recipeSection.hidden = !selected;
  showAccounts.setAttribute("aria-pressed", String(!selected));
  showRecipes.setAttribute("aria-pressed", String(selected));
  if (selected) void loadRecipeSources();
}

showAccounts.addEventListener("click", () => selectRecipes(false));
showRecipes.addEventListener("click", () => selectRecipes(true));
recipeFilter.addEventListener("input", filterRecipes);
recipeRetry.addEventListener("click", () => void loadRecipes());
window.addEventListener("focus", () => {
  if (!recipeSection.hidden) void loadRecipeSources();
});
recipePaste.addEventListener("submit", event => {
  event.preventDefault();
  if (!recipePaste.hidden) void openRecipePreview(recipeUrl.value.trim());
});
document.querySelector("#recipe-preview-close").addEventListener("click", closeRecipePreview);
window.addEventListener("pagehide", () => {
  clearSearch();
  closeRecipePreview();
});
