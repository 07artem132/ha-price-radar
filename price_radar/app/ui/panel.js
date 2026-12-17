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
      recipe = next;
      render(openId, saved);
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
  if (libraryRequest) {
    refreshRecipes = true;
    return;
  }
  const request = new AbortController();
  libraryRequest = request;
  savedRecipes = null;
  recipeRetry.hidden = true;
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
  libraryRequest?.abort();
  libraryRequest = null;
  refreshRecipes = false;
  savedRecipes = null;
  recipeLibrary.hidden = true;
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

async function loadRecipeSources() {
  if (sourcesRequest) return;
  const request = new AbortController();
  sourcesRequest = request;
  try {
    const response = await fetch("recipes/sources", {cache: "no-store", signal: request.signal});
    if (!response.ok) throw new Error();
    const {enabled, sources} = await response.json();
    if (request !== sourcesRequest) return;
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
  sourcesRequest?.abort();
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
const panelMain = document.getElementById("panel-main");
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
  ["plans", document.getElementById("plan-section")],
  ["packages", document.getElementById("package-section")],
  ["targets", document.getElementById("target-section")],
  ["recipe-settings", recipeSettingsSection],
]);
const priceTargets = createPriceTargetView(sections.get("targets"));
const entries = new Map();
let nextEntry = 0;
let currentEntry;
function setProductsEnabled(enabled) {
  const changed = showCart.hidden === enabled;
  showProducts.hidden = showSaved.hidden = showCart.hidden = !enabled;
  if (!enabled && productRoutes.has(currentEntry.route)) navigate("recipes", { replace: true });
  else if (enabled && changed) void cart.load();
}
const cart = createCartView({ disable: () => setProductsEnabled(false) });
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
  if (route === "products" || showProducts.hidden) products.leave();
  if (route === "saved") products[savedView].leave();
  if (route === "plans") planView.leave();
  if (route === "packages") packageHistory.leave();
  if (route === "targets") priceTargets.leave();
  if (route === "accounts") {
    accountsRequest?.abort();
    socket?.close();
  }
  if (route === "recipes") {
    sourcesRequest?.abort();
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

async function renderRoute(entry, { restore = false, initial = false, focus } = {}) {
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
  if (entry.route === "products") {
    target = products.select(entry.detail ?? null);
    if (entry.detail == null && (previous?.detail || previous?.route !== "products")) {
      const loading = products.load();
      if (restore && previous?.detail) {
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
  } else if (entry.route === "accounts") {
    void refresh();
  } else if (entry.route === "recipes") {
    void loadRecipeSources();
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
      !entry.trigger.closest("[hidden]") && entry.trigger !== document.body) {
    target = entry.trigger;
  }
  if (!initial) {
    target.focus({ preventScroll: true });
    window.scrollTo(0, restore ? entry.top : (entry.detail ? heading.offsetTop : 0));
    if (entry.detail || entry.detailOrigin) target.scrollIntoView({ block: "nearest" });
  }
}

function navigate(route, { detail, savedView, trigger, replace = false, initial = false, focus } = {}) {
  if (productRoutes.has(route) && showProducts.hidden) route = "recipes";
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
  void renderRoute(entry, { initial, focus });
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
for (const [savedView, { button }] of Object.entries(savedViews)) {
  button.addEventListener("click", () => navigate("saved", { savedView }));
}
showRecipes.addEventListener("click", () => navigate("recipes"));
showAccounts.addEventListener("click", () => navigate("accounts", { trigger: showMore }));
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
    if (route !== parentRoute && (route === "recipe-settings" || route === "accounts")) {
      navigate(route, { replace: true });
    }
    parentRoute = route;
  });
  window.parent.postMessage({type: "home-assistant/subscribe-properties"}, location.origin);
}
