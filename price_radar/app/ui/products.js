"use strict";

function createProductThumbnails(photos, list, selector) {
  function photoUrl(token) {
    return new URL(`products/photo/${encodeURIComponent(token)}`, document.baseURI);
  }

  function enrichmentUrl(offer, photo = false) {
    const request = new URL("products/enrichment", document.baseURI);
    request.search = new URLSearchParams({
      chain: offer.chain, store_id: offer.store_id, product_key: offer.product_key, card_version: offer.card_version,
    });
    if (photo) request.pathname += "/photo";
    return request;
  }

  async function loadPhoto(url, signal, cached = false) {
    const response = await fetch(url, cached ? { signal, cache: "no-store" } : {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
      signal, cache: "no-store",
    });
    if (!response.ok || response.headers.get("Content-Type") !== "image/jpeg") throw new Error();
    return await response.blob();
  }

  const visiblePhotos = new Set();
  const loadingPhotos = new Map();
  const observer = new IntersectionObserver(entries => {
    for (const entry of entries) {
      const image = entry.target.querySelector("img");
      if (!image) continue;
      if (entry.isIntersecting && entry.target.isConnected) visiblePhotos.add(image);
      else visiblePhotos.delete(image);
    }
    fillPhotos();
  });

  function fillPhotos() {
    if (!photos.checked) return;
    for (const image of visiblePhotos) {
      if (loadingPhotos.size >= 2) break;
      if (!image.isConnected || !image.complete || image.naturalWidth || image.dataset.attempted || image.dataset.cached) continue;
      const controller = new AbortController();
      loadingPhotos.set(image, controller);
      image.dataset.attempted = "true";
      loadPhoto(image.src, controller.signal).then(blob => {
        if (controller.signal.aborted || !image.isConnected) return;
        const url = URL.createObjectURL(blob);
        const release = () => URL.revokeObjectURL(url);
        image.addEventListener("load", release, { once: true });
        image.addEventListener("error", release, { once: true });
        image.src = url;
      }).catch(() => {
        if (!controller.signal.aborted) image.classList.remove("ready");
      }).finally(() => {
        loadingPhotos.delete(image);
        fillPhotos();
      });
    }
  }

  function reset() {
    observer.disconnect();
    visiblePhotos.clear();
  }

  function forget(row) {
    observer.unobserve(row);
    const image = row.querySelector("img");
    visiblePhotos.delete(image);
    loadingPhotos.get(image)?.abort();
  }

  function observe(row) {
    if (photos.checked) observer.observe(row);
  }

  function stopPhotos() {
    for (const [image, controller] of loadingPhotos) {
      controller.abort();
      delete image.dataset.attempted;
    }
    reset();
  }

  photos.addEventListener("change", () => {
    if (!photos.checked) stopPhotos();
    else {
      for (const image of list.querySelectorAll("img.product-thumbnail")) {
        delete image.dataset.attempted;
        observe(image.closest(selector));
      }
    }
  });

  function thumbnail(offer) {
    const image = document.createElement("img");
    image.className = "product-thumbnail";
    image.alt = "";
    image.loading = "lazy";
    image.addEventListener("error", () => {
      image.classList.remove("ready");
      if (image.dataset.cached && offer.photo_token) {
        delete image.dataset.cached;
        image.src = photoUrl(offer.photo_token);
        return;
      }
      fillPhotos();
    });
    image.addEventListener("load", () => image.classList.add("ready"));
    if (offer.catalog_photo) image.dataset.cached = "true";
    image.src = offer.catalog_photo ? enrichmentUrl(offer, true) : photoUrl(offer.photo_token);
    return image;
  }

  return { thumbnail, observe, reset, forget, stopPhotos, photoUrl, enrichmentUrl, loadPhoto };
}

function createProductView({ openDetail, closeDetail, setEnabled, cart }) {
  const publicOnly = document.body.classList.contains("public-catalog");
  const byId = (id) => document.getElementById(id);
  const heading = byId("product-heading");
  const bootstrapStatus = byId("product-bootstrap-status");
  const bootstrapRefresh = byId("product-bootstrap-refresh");
  const bootstrapReasons = {
    no_archive: "Джерело архіву не налаштовано.",
    repository_unavailable: "Сховище архіву недоступне.",
    no_selected_chains: "Не вибрано мережі.",
    empty_scope: "Немає вибраних категорій для збору.",
    taxonomy_incompatible: "Довідник архіву несумісний.",
    user_paused: "Імпорт призупинено користувачем.",
    storage_unknown: "Невідомий доступний обсяг сховища.",
    storage_insufficient: "Недостатньо місця у сховищі.",
    staging_disk_full: "Недостатньо місця для підготовки пакета.",
    selection_changed: "Вибір магазинів або категорій змінився.",
    invalid_signature: "Не вдалося перевірити підпис пакета.",
  };
  const bootstrapStates = {
    waiting: "Очікування архіву.", ready: "Архів готовий до імпорту.",
    importing: "Імпортуємо архів.", complete: "Імпорт архіву завершено.",
    paused: "Імпорт призупинено.", error: "Імпорт архіву не виконано.",
  };
  let bootstrapRequest;
  let bootstrapTimer;
  let appliedArchive;
  const bootstrapBytes = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 1 });

  async function loadBootstrap() {
    clearTimeout(bootstrapTimer);
    bootstrapRequest?.abort();
    const controller = bootstrapRequest = new AbortController();
    bootstrapStatus.setAttribute("aria-busy", "true");
    try {
      const response = await fetch("products/bootstrap", { signal: controller.signal, cache: "no-store" });
      if (!response.ok) throw new Error(response.status);
      const state = await response.json();
      if (bootstrapRequest !== controller) return;
      const applied = state.received_periods ?? [];
      const available = state.available_periods ?? [];
      bootstrapStatus.textContent = [
        bootstrapStates[state.state] ?? "Стан імпорту невідомий.",
        bootstrapReasons[state.reason],
        applied.length ? `Отримано місяців: ${applied.length}.` : "",
        available.length ? `Доступний період: ${available[0]} — ${available.at(-1)}.` : "",
        state.download_bytes > 0
          ? `Отримано ${bootstrapBytes.format(state.received_bytes / 1048576)} із ${
            bootstrapBytes.format(state.download_bytes / 1048576)} МіБ.`
          : "",
      ].filter(Boolean).join(" ");
      const revision = state.applied_revision ?? null;
      const archiveChanged = appliedArchive !== undefined && appliedArchive !== revision;
      appliedArchive = revision;
      if (archiveChanged && !searched && !searchRequest) void load({ resetPage: true });
      if (state.state === "importing" || state.state === "ready") {
        bootstrapTimer = setTimeout(loadBootstrap, 5000);
      }
    } catch {
      if (bootstrapRequest === controller) bootstrapStatus.textContent = "Стан імпорту наразі недоступний.";
    } finally {
      if (bootstrapRequest === controller) {
        bootstrapRequest = undefined;
        bootstrapStatus.removeAttribute("aria-busy");
      }
    }
  }

  bootstrapRefresh.addEventListener("click", loadBootstrap);
  const list = byId("product-list");
  const status = byId("product-status");
  const warning = byId("product-warning");
  const stores = byId("product-stores");
  const settings = byId("product-settings");
  const retry = byId("product-retry");
  const more = byId("product-more");
  const coverage = byId("product-coverage");
  const localCoverage = coverage.textContent;
  const form = byId("product-search");
  const query = byId("product-query");
  const returnLocal = byId("product-return-local");
  const filters = byId("product-filters");
  const filterToggle = byId("product-filter-toggle");
  const chain = byId("product-chain");
  const category = byId("product-category");
  const stock = byId("product-stock");
  const stockField = byId("product-stock-field");
  const dealButtons = filters.querySelectorAll("[data-deal]");
  const mode = byId("product-mode");
  const attributePanel = byId("product-attribute-filters");
  const attributes = byId("product-attributes");
  const categoryAction = byId("product-category-action");
  const ignored = byId("product-ignored");
  const ignoredList = byId("product-ignored-list");
  const ignoreSearch = byId("product-ignore-search");
  const ignoreChoice = byId("product-ignore-choice");
  const ignoreAction = byId("product-ignore-action");
  const ignoreStatus = byId("product-ignore-status");
  const hiddenToggle = byId("product-show-hidden");
  let localText = "";
  let localFacets;
  let localItems = new Map();
  let categories = new Map();
  let filterDescriptions;
  const attributeReaders = new Map();
  let savingCategory = false;
  let ignoredState;
  let categoryActionState;
  let viewActive = false;
  const detail = byId("product-details");
  const detailHeading = byId("product-detail-heading");
  const detailContent = byId("product-detail-content");
  const currency = new Intl.NumberFormat("uk-UA", { style: "currency", currency: "UAH" });
  const quantity = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 3 });
  const percent = new Intl.NumberFormat("uk-UA", { style: "percent", maximumFractionDigits: 1 });
  const date = new Intl.DateTimeFormat("uk-UA", { dateStyle: "short", timeStyle: "short" });
  const units = { g: "г", kg: "кг", ml: "мл", l: "л", pc: "шт", pcs: "шт" };
  const scopes = { store: "Ціна цього магазину", chain: "Ціна мережі" };
  const catalogSources = { offers: "Спостереження", watch: "Спостереження", catalog: "Каталог", archive: "Архівна картка" };
  const catalogStates = {
    archive: "Чинну ціну не підтверджено", not_found: "Товар не знайдено",
    out_of_stock: "Немає в наявності", unknown_stock: "Наявність не підтверджено",
    missing_price: "Немає підтвердженої ціни", promotion_ended: "Акція завершилася",
    stale_price: "Ціна застаріла",
  };
  const stockLabels = {
    in_stock: "В наявності на момент спостереження",
    running_out: "Залишалося мало на момент спостереження",
    out_of_stock: "Немає в наявності на момент пошуку",
    unknown: "Наявність не підтверджено",
  };
  let rows = new Map();
  const photos = byId("product-photos");
  const rating = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 2, minimumFractionDigits: 1 });
  const dealLabels = { great: "Дуже вигідна ціна", good: "Вигідна ціна", fake: "Оманлива знижка" };
  const selectedChains = new Map();
  let deal = "";
  let request;
  let searchRequest;
  let searched;
  let retryQuery;
  let releasePhoto;
  let releaseDetails;
  let reviewRequest;
  const externalReviews = new Map();
  let releaseBookmark;
  let releaseWatch;
  let firstPage;
  let cursor = null;
  let activeDetail = null;
  let clockOffset = 0;
  let expirationTimer;
  let paged = false;

  const bookmarkWrites = new Set();
  const productWatchWrites = new Set();

  const priorityPanel = byId("product-priorities");
  const priorityOrder = byId("product-order");
  const priorityFields = byId("product-weights");
  const priorityStatus = byId("product-priority-status");
  const { criteria } = productPriorities;
  const priorityLabels = {
    price: ["Ціна", "Немає спільної підтвердженої ціни за одиницю"],
    composition: ["Моя оцінка складу з етикетки", "Немає вашої оцінки складу з етикетки"],
    public: ["Публічна оцінка", "Немає публічної оцінки з кількістю голосів"],
    experience: ["Власний досвід", "Немає вашої оцінки досвіду"],
  };
  const weightInputs = criteria.map(id => byId(`priority-${id}`));
  const weightOutputs = criteria.map(id => priorityFields.querySelector(`output[for="priority-${id}"]`));
  const legacyNotice = byId("product-legacy-priorities");
  const importButton = byId("product-import-priorities");
  let priorities;
  const scoreFormat = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 1 });
  let enabledCriteria = [];
  let pendingProfile;
  let savingProfile = false;

  async function loadPriorities() {
    try {
      priorities = await productPriorities.load();
      const { profile } = priorities;
      priorityOrder.value = profile?.order ?? "default";
      for (const [i, input] of weightInputs.entries()) input.value = profile?.weights[criteria[i]] ?? 25;
      legacyNotice.hidden = !productPriorities.legacyKeys().length;
      priorityOrder.disabled = false;
      setPriorityControls();
      renderIgnored();
    } catch {
      priorities = null;
      priorityOrder.disabled = true;
      priorityOrder.value = "default";
      legacyNotice.hidden = true;
      setPriorityControls("Не вдалося завантажити профіль Home Assistant. Оновіть сторінку.");
    }
  }

  function setPriorityControls(message = "") {
    priorityFields.hidden = priorityOrder.value !== "priorities";
    enabledCriteria = [];
    for (const [i, input] of weightInputs.entries()) {
      weightOutputs[i].value = input.value;
      if (!priorityFields.hidden && input.valueAsNumber > 0) {
        enabledCriteria.push({ id: criteria[i], weight: input.valueAsNumber });
      }
    }
    const empty = !priorityFields.hidden && !enabledCriteria.length;
    priorityStatus.textContent = [
      empty ? "Усі ваги дорівнюють нулю. Показано звичайний порядок." : "",
      message,
    ].filter(Boolean).join(" ");
  }

  async function updatePriorities() {
    pendingProfile = {
      order: priorityOrder.value,
      weights: Object.fromEntries(criteria.map((id, i) => [id, weightInputs[i].valueAsNumber])),
    };
    setPriorityControls("Зберігаємо…");
    if (searched) renderCards();
    if (savingProfile) return;
    savingProfile = true;
    importButton.disabled = true;
    let saved = false;
    while (pendingProfile) {
      const profile = pendingProfile;
      pendingProfile = null;
      try {
        await productPriorities.save(priorities.scope, { profile });
        priorities.profile = profile;
        saved = true;
        if (!pendingProfile) setPriorityControls("Збережено.");
      } catch {
        if (!pendingProfile) {
          priorityOrder.value = priorities.profile?.order ?? "default";
          for (const [i, input] of weightInputs.entries()) input.value = priorities.profile?.weights[criteria[i]] ?? 25;
          setPriorityControls("Не вдалося зберегти зміни. Змініть вагу або порядок ще раз.");
          if (searched) renderCards();
        }
      }
    }
    savingProfile = false;
    importButton.disabled = false;
    if (saved && viewActive && !searched && !searchRequest) void load({ reorder: true });
  }

  importButton.addEventListener("click", async () => {
    importButton.disabled = priorityOrder.disabled = priorityFields.disabled = true;
    try {
      await productPriorities.importLegacy(priorities.scope);
      await loadPriorities();
      if (priorities) setPriorityControls("Перенесено. Наявні записи акаунта залишено без змін.");
      if (searched) renderCards();
      else if (viewActive && !searchRequest) void load();
    } catch {
      setPriorityControls("Не вдалося перенести дані. Перевірте вхід у Home Assistant і спробуйте ще раз.");
    } finally {
      priorityOrder.disabled = !priorities;
      importButton.disabled = priorityFields.disabled = false;
    }
  });

  priorityOrder.addEventListener("change", updatePriorities);
  priorityFields.addEventListener("input", updatePriorities);

  function personalControl({ variant_key, group_key }) {
    if (!priorities) return paragraph("Особисті оцінки недоступні. Оновіть сторінку Home Assistant.");
    const key = variant_key ?? group_key;
    const entry = priorities.entries[key];
    const section = document.createElement("details");
    section.id = "product-personal";
    const label = document.createElement("summary");
    label.textContent = "Мій досвід і склад";
    const form = document.createElement("form");
    function field(control, id, title) {
      const label = document.createElement("label");
      control.id = id;
      label.append(title, control);
      form.append(label);
      return control;
    }
    function scale(id, title, value) {
      const select = field(document.createElement("select"), id, title);
      select.add(new Option("Без оцінки", ""));
      for (let i = 1; i <= 5; i++) select.add(new Option(`${i} / 5`, i));
      select.value = value ?? "";
      return select;
    }
    const experience = scale("product-experience", "Власний досвід", entry?.experience);
    const ingredients = field(document.createElement("textarea"), "product-ingredients", "Склад з етикетки");
    ingredients.rows = 3;
    ingredients.maxLength = 1000;
    ingredients.value = entry?.ingredients ?? "";
    const composition = scale("product-composition", "Оцінка складу з етикетки", entry?.composition);
    const save = document.createElement("button");
    save.type = "submit";
    save.id = "product-save-personal";
    save.textContent = "Зберегти мій запис";
    const message = paragraph("");
    message.id = "product-personal-status";
    message.setAttribute("role", "status");
    form.append(save, message);
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const record = {
        experience: Number(experience.value) || null,
        ingredients: ingredients.value.trim(),
        composition: Number(composition.value) || null,
      };
      if (record.composition != null && !record.ingredients) {
        message.textContent = "Запишіть склад з етикетки, щоб зберегти його оцінку.";
        ingredients.focus();
        return;
      }
      const value = record.experience || record.ingredients ? record : null;
      save.disabled = experience.disabled = composition.disabled = ingredients.disabled = true;
      message.textContent = "Зберігаємо…";
      try {
        await productPriorities.save(priorities.scope, { key, entry: value });
      } catch {
        message.textContent = "Не вдалося зберегти запис. Перевірте вхід у Home Assistant і спробуйте ще раз.";
        return;
      } finally {
        save.disabled = experience.disabled = composition.disabled = ingredients.disabled = false;
      }
      if (value) priorities.entries[key] = value;
      else delete priorities.entries[key];
      message.textContent = "Збережено.";
      if (searched && enabledCriteria.length) renderCards();
      else if (!searched && viewActive && !searchRequest) void load({ reorder: true });
    });
    section.append(label, paragraph(
      "Оцініть саме цей варіант. Власний досвід — після використання; склад — за вашими уподобаннями, не висновок про безпечність. Запишіть лише дані з етикетки, без особистих даних.",
    ), form);
    return section;
  }

  function key(offer) {
    return JSON.stringify([offer.chain, offer.store_id, offer.product_key]);
  }

  function paragraph(text, className = "product-meta") {
    const node = document.createElement("p");
    node.className = className;
    node.textContent = text;
    return node;
  }

  function amount(value, unit) {
    return `${quantity.format(value)} ${units[unit] ?? unit}`;
  }

  function priceText(offer) {
    return offer.price != null ? currency.format(offer.price)
      : offer.reference_price != null ? `Довідково: ${currency.format(offer.reference_price)}` : "Немає чинної ціни";
  }

  function summary(offer) {
    const contents = [paragraph(priceText(offer), "product-price")];
    if (offer.size_value != null && offer.size_unit) {
      contents.push(paragraph(amount(offer.size_value, offer.size_unit)));
    }
    if (offer.unit_price != null && offer.unit_price_unit) {
      contents.push(paragraph(`${currency.format(offer.unit_price)} / ${units[offer.unit_price_unit] ?? offer.unit_price_unit}`));
    }
    contents.push(paragraph([offer.store_name, scopes[offer.price_scope], catalogSources[offer.source]].filter(Boolean).join(" · ")));
    const state = catalogStates[offer.catalog_status] ?? stockLabels[offer.stock];
    if (state) contents.push(paragraph(state));
    const seen = paragraph("Спостереження: ");
    const time = document.createElement("time");
    time.dateTime = offer.seen_at;
    time.textContent = date.format(new Date(offer.seen_at));
    seen.append(time);
    contents.push(seen);
    if (offer.category) contents.push(paragraph(offer.category));
    const label = dealLabels[offer.verdict ?? offer.discount?.verdict];
    if (label) contents.push(paragraph(label, "product-deal-label"));
    return contents;
  }

  async function bookmarkRequest(method, productKey, signal) {
    const url = new URL("products/bookmarks", document.baseURI);
    const options = { method, signal, cache: "no-store" };
    if (method === "GET") {
      if (bookmarkWrites.size) await Promise.allSettled(bookmarkWrites);
      if (productKey != null) url.searchParams.set("product_key", productKey);
    } else {
      options.headers = { "Content-Type": "application/json" };
      options.body = JSON.stringify({ product_key: productKey });
    }
    const response = await fetch(url, options);
    if (!response.ok) throw new Error("bookmarks", { cause: response.status });
    return await response.json();
  }

  async function writeBookmark(productKey, saved) {
    const write = bookmarkRequest(saved ? "POST" : "DELETE", productKey);
    bookmarkWrites.add(write);
    try {
      return await write;
    } finally {
      bookmarkWrites.delete(write);
    }
  }

  function bookmarkControl(productKey) {
    const group = document.createElement("div");
    const button = document.createElement("button");
    const star = document.createElement("span");
    const message = paragraph("Перевіряємо обране…");
    const retry = document.createElement("button");
    const controller = new AbortController();
    let saved;
    let busy;
    button.id = "bookmark-button";
    button.type = retry.type = "button";
    star.setAttribute("aria-hidden", "true");
    star.textContent = "☆";
    button.append(star, " Обране");
    message.id = "bookmark-status";
    message.setAttribute("role", "status");
    retry.hidden = true;
    retry.textContent = "Повторити читання обраного";
    button.setAttribute("aria-describedby", message.id);
    group.append(button, message, retry);

    function setBusy(value) {
      busy = value;
      if (value || saved == null) button.setAttribute("aria-disabled", "true");
      else button.removeAttribute("aria-disabled");
    }

    async function update(next) {
      setBusy(true);
      message.textContent = next == null ? "Перевіряємо обране…"
        : next ? "Додаємо товар в обране…" : "Вилучаємо товар з обраного…";
      try {
        const data = next == null
          ? await bookmarkRequest("GET", productKey, controller.signal)
          : await writeBookmark(productKey, next);
        if (controller.signal.aborted) return;
        saved = data.saved;
        star.textContent = saved ? "★" : "☆";
        button.setAttribute("aria-pressed", String(saved));
        button.title = saved ? "Вилучити з обраного" : "Додати в обране";
        message.textContent = saved ? "В обраному." : next == null ? "Не додано в обране." : "Вилучено з обраного.";
        setBusy(false);
        if (document.activeElement === retry) button.focus();
        retry.hidden = true;
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error.cause === 403) {
          disable();
          return;
        }
        message.textContent = next == null ? "Не вдалося перевірити обране."
          : error.cause === 404 ? "Товар більше не відомий панелі."
            : next ? "Не вдалося додати товар в обране." : "Не вдалося вилучити товар з обраного.";
        retry.hidden = next != null;
        setBusy(false);
      }
    }

    button.addEventListener("click", () => {
      if (!busy && saved != null) void update(!saved);
    });
    retry.addEventListener("click", () => {
      if (!busy) void update();
    });
    void update();
    return { group, release: () => controller.abort() };
  }

  function createBookmarksView() {
    const heading = byId("saved-heading");
    const status = byId("bookmarks-status");
    const list = byId("bookmarks-list");
    const retry = byId("bookmarks-retry");
    const empty = "В обраному ще немає товарів.";
    let controller;
    let expires;

    function render(bookmarks, observedAt) {
      let nextExpiry = Infinity;
      const offset = Date.parse(observedAt) - Date.now();
      const priced = [];
      const now = Date.now() + offset;
      const previous = document.activeElement?.closest(".bookmark-row")?.dataset.productKey;
      let target;
      const items = document.createDocumentFragment();
      for (const bookmark of bookmarks) {
        const item = document.createElement("li");
        const title = document.createElement("h3");
        const offers = document.createElement("ul");
        const unavailable = paragraph("Немає актуальної пропозиції у вибраних магазинах.");
        const remove = document.createElement("button");
        item.className = "bookmark-row";
        item.dataset.productKey = bookmark.product_key;
        title.textContent = bookmark.title;
        offers.className = "bookmark-offers";
        offers.setAttribute("role", "list");
        offers.setAttribute("aria-label", "Актуальні пропозиції у вибраних магазинах");
        remove.className = "bookmark-remove";
        remove.type = "button";
        remove.textContent = "Вилучити з обраного";
        remove.setAttribute("aria-label", `Вилучити з обраного: ${bookmark.title}`);
        if (previous === bookmark.product_key) target = remove;
        for (const offer of bookmark.offers) {
          const expiresAt = liveUntil(offer);
          if (expiresAt <= now) continue;
          const price = document.createElement("li");
          price.append(...summary(offer));
          offers.append(price);
          priced.push({ price, expiresAt, offers, unavailable });
          nextExpiry = Math.min(nextExpiry, expiresAt);
        }
        unavailable.hidden = offers.childElementCount !== 0;
        offers.hidden = !unavailable.hidden;
        remove.addEventListener("click", async () => {
          if (remove.hasAttribute("aria-disabled")) return;
          cancelLoad();
          remove.setAttribute("aria-disabled", "true");
          status.textContent = "Вилучаємо товар з обраного…";
          try {
            await writeBookmark(bookmark.product_key, false);
            if (!item.isConnected) return;
            const focused = document.activeElement === remove;
            const neighbor = item.nextElementSibling ?? item.previousElementSibling;
            item.remove();
            status.textContent = list.childElementCount ? "Товар вилучено з обраного." : empty;
            if (focused) (neighbor?.querySelector(".bookmark-remove") ?? heading).focus();
          } catch (error) {
            if (!item.isConnected) return;
            if (error.cause === 403) disable();
            else {
              status.textContent = "Не вдалося вилучити товар з обраного. Спробуйте ще раз.";
              remove.removeAttribute("aria-disabled");
            }
          }
        });
        item.append(title, offers, unavailable, remove);
        items.append(item);
      }
      list.replaceChildren(items);
      if (previous != null) (target ?? heading).focus({ preventScroll: true });
      status.textContent = bookmarks.length ? `Товарів в обраному: ${bookmarks.length}.` : empty;

      function expireOffers() {
        const now = Date.now() + offset;
        nextExpiry = Infinity;
        let remaining = 0;
        for (const entry of priced) {
          const { price, expiresAt, offers, unavailable } = entry;
          if (!price.isConnected || expiresAt <= now) {
            price.remove();
            if (!offers.childElementCount) {
              offers.hidden = true;
              unavailable.hidden = false;
            }
          } else {
            priced[remaining++] = entry;
            nextExpiry = Math.min(nextExpiry, expiresAt);
          }
        }
        priced.length = remaining;
        schedule();
      }

      function schedule() {
        if (Number.isFinite(nextExpiry)) expires = setTimeout(expireOffers, Math.max(1, nextExpiry - Date.now() - offset));
      }

      clearTimeout(expires);
      schedule();
    }

    function cancelLoad() {
      controller?.abort();
      controller = undefined;
      list.removeAttribute("aria-busy");
    }

    async function load() {
      if (controller || (bookmarkWrites.size && list.childElementCount)) return;
      const loading = new AbortController();
      controller = loading;
      status.textContent = "Завантажуємо обране…";
      list.setAttribute("aria-busy", "true");
      try {
        const data = await bookmarkRequest("GET", null, loading.signal);
        if (loading.signal.aborted) return;
        setEnabled(true);
        if (document.activeElement === retry) heading.focus();
        retry.hidden = true;
        render(data.bookmarks, data.observed_at);
      } catch (error) {
        if (loading.signal.aborted) return;
        if (error.cause === 403) disable();
        else {
          if (list.contains(document.activeElement)) heading.focus();
          list.replaceChildren();
          clearTimeout(expires);
          status.textContent = "Не вдалося завантажити обране.";
          retry.hidden = false;
        }
      } finally {
        if (controller === loading) {
          controller = undefined;
          list.removeAttribute("aria-busy");
        }
      }
    }

    retry.addEventListener("click", () => void load());
    return {
      load,
      leave() {
        cancelLoad();
        clearTimeout(expires);
        list.replaceChildren();
        retry.hidden = true;
        status.textContent = "";
      },
    };
  }

  async function watchRequest(method, path = "", payload, signal) {
    const options = { method, signal, cache: "no-store" };
    if (payload != null) {
      options.headers = { "Content-Type": "application/json" };
      options.body = JSON.stringify(payload);
    }
    const response = await fetch(`products/watches${path}`, options);
    if (!response.ok) throw new Error("watch", { cause: response.status });
    if (response.status !== 204) return await response.json();
  }

  function watchProductControl(productKey) {
    const group = document.createElement("div");
    const action = document.createElement("button");
    const status = paragraph("");
    let released = false;
    action.id = "watch-product-button";
    action.type = "button";
    action.textContent = "Стежити за товаром";
    status.setAttribute("role", "status");
    group.append(action, status);
    action.addEventListener("click", async () => {
      if (action.hasAttribute("aria-disabled")) return;
      action.setAttribute("aria-disabled", "true");
      status.textContent = "Додаємо стеження…";
      try {
        const write = watchRequest("POST", "", { kind: "product", product_key: productKey });
        productWatchWrites.add(write);
        try {
          await write;
        } finally {
          productWatchWrites.delete(write);
        }
        if (!released) status.textContent = "Стеження активне. Ціни не оновлювалися.";
      } catch (error) {
        if (released) return;
        if (error.cause === 403) disable();
        else {
          status.textContent = error.cause === 404 ? "Товар більше не відомий панелі." : "Не вдалося додати стеження.";
          action.removeAttribute("aria-disabled");
        }
      }
    });
    return { group, release: () => { released = true; } };
  }

  function createWatchesView() {
    const heading = byId("watches-heading");
    const form = byId("watch-need-form");
    const query = byId("watch-query");
    const add = byId("watch-add-need");
    const status = byId("watch-status");
    const list = byId("watches-list");
    const retry = byId("watches-retry");
    const dialog = byId("watch-confirm");
    const dialogTitle = byId("watch-confirm-title");
    const dialogStatus = byId("watch-confirm-status");
    const cancel = byId("watch-confirm-cancel");
    const confirm = byId("watch-confirm-remove");
    const sources = { manual: "Ручне", todo: "Зі списку HA", receipt: "З чека" };
    let dismissal;
    let reading;
    let pending;
    let active = false;
    let priceTimer;

    function cancelRead() {
      reading?.abort();
      reading = undefined;
      list.removeAttribute("aria-busy");
    }

    function button(text) {
      const control = document.createElement("button");
      control.type = "button";
      control.textContent = text;
      return control;
    }

    function render(watches, observedAt) {
      clearTimeout(priceTimer);
      const rows = document.createDocumentFragment();
      const prices = [];
      const localTime = Date.now();
      const serverTime = Date.parse(observedAt);
      const focusKey = document.activeElement?.closest(".watch-row")?.dataset.watchId;
      let focus;
      for (const watch of watches) {
        const row = document.createElement("li");
        const title = document.createElement("h3");
        row.className = "watch-row";
        row.dataset.watchId = watch.id;
        title.textContent = watch.title;
        row.append(title, paragraph([watch.kind === "need" ? "Потреба" : "Товар",
          ...watch.sources.map(source => sources[source])].filter(Boolean).join(" · ")));
        const unavailable = paragraph("Немає актуальної ціни у вибраних магазинах.");
        const expiry = watch.offer == null ? 0 : localTime + liveUntil(watch.offer) - serverTime;
        if (expiry > Date.now()) {
          const price = document.createElement("div");
          if (watch.kind === "need") price.append(paragraph(`Відповідник: ${watch.offer.title}`));
          price.append(...summary(watch.offer));
          row.append(price);
          unavailable.hidden = true;
          prices.push({ price, expiry, unavailable });
        }
        row.append(unavailable);

        if (watch.alternatives.length) {
          const alternatives = document.createElement("ul");
          alternatives.className = "watch-alternatives";
          alternatives.setAttribute("aria-label", "Відповідники");
          for (const alternative of watch.alternatives) {
            const item = document.createElement("li");
            const reject = button("Відхилити відповідник");
            reject.setAttribute("aria-label", `Відхилити відповідник: ${alternative.title}`);
            reject.addEventListener("click", () => void mutate(reject, "POST", `/${watch.id}/reject`,
              { product_key: alternative.product_key }, "Відповідник відхилено."));
            item.append(paragraph(alternative.title), reject);
            alternatives.append(item);
          }
          row.append(alternatives);
        }

        const remove = button("Припинити стеження");
        remove.className = "watch-remove";
        remove.addEventListener("click", () => {
          if (pending) return;
          cancelRead();
          dismissal = watch.id;
          dialogTitle.textContent = `Припинити стеження: ${watch.title}?`;
          dialogStatus.textContent = "";
          dialog.showModal();
        });
        row.append(remove);
        if (focusKey === String(watch.id)) focus = remove;
        rows.append(row);
      }
      list.replaceChildren(rows);
      if (focusKey != null) (focus ?? heading).focus({ preventScroll: true });

      prices.sort((left, right) => right.expiry - left.expiry);
      function expire() {
        const now = Date.now();
        while (prices.length && prices.at(-1).expiry <= now) {
          const { price, unavailable } = prices.pop();
          price.remove();
          unavailable.hidden = false;
        }
        if (prices.length) priceTimer = setTimeout(expire, Math.max(0, prices.at(-1).expiry - now));
      }
      expire();
    }

    async function load(message = "") {
      active = true;
      if (reading || pending || dialog.open) return;
      const request = new AbortController();
      reading = request;
      list.setAttribute("aria-busy", "true");
      status.textContent = message || "Завантажуємо стеження…";
      try {
        if (productWatchWrites.size) await Promise.allSettled(productWatchWrites);
        if (request.signal.aborted) return;
        const result = await watchRequest("GET", "", undefined, request.signal);
        if (request.signal.aborted) return;
        setEnabled(true);
        if (document.activeElement === retry) heading.focus();
        retry.hidden = true;
        render(result.watches, result.observed_at);
        status.textContent = [message,
          result.watches.length ? "" : "Активного стеження ще немає."].filter(Boolean).join(" ");
      } catch (error) {
        if (request.signal.aborted) return;
        if (error.cause === 403) disable();
        else {
          status.textContent = [message, "Не вдалося завантажити стеження."].filter(Boolean).join(" ");
          retry.hidden = false;
        }
      } finally {
        if (reading === request) cancelRead();
      }
    }

    async function mutate(control, method, path, payload, message) {
      if (pending) return;
      cancelRead();
      const messageTarget = dialog.open ? dialogStatus : status;
      messageTarget.textContent = "Зберігаємо зміну стеження…";
      control.setAttribute("aria-disabled", "true");
      pending = watchRequest(method, path, payload);
      let failure;
      try {
        await pending;
        if (control === add && query.value.trim() === payload.query) query.value = "";
      } catch (error) {
        failure = error;
      } finally {
        pending = undefined;
        control.removeAttribute("aria-disabled");
      }
      if (!active) return;
      if (failure?.cause === 403) disable();
      else if (failure) {
        messageTarget.textContent = failure.cause === 400 ? "Перевірте введені дані."
          : failure.cause === 404 ? "Цього стеження або відповідника вже немає."
            : "Не вдалося зберегти зміну стеження. Спробуйте ще раз.";
        if (!list.childElementCount || failure.cause === 404) retry.hidden = false;
      } else {
        if (dialog.open) dialog.close();
        await load(message);
      }
    }

    cancel.addEventListener("click", () => {
      if (!pending) dialog.close();
    });
    dialog.addEventListener("cancel", event => {
      if (pending) event.preventDefault();
    });
    confirm.addEventListener("click", () => void mutate(confirm, "DELETE", `/${dismissal}`, {}, "Стеження припинено."));
    form.addEventListener("submit", event => {
      event.preventDefault();
      const text = query.value.trim();
      if (text) void mutate(add, "POST", "", { kind: "need", query: text }, "Стеження за потребою додано.");
      else status.textContent = "Введіть назву потреби.";
    });
    retry.addEventListener("click", () => void load("Оновлюємо список."));
    return {
      load,
      leave() {
        active = false;
        if (dialog.open) dialog.close();
        cancelRead();
        clearTimeout(priceTimer);
        list.replaceChildren();
        retry.hidden = true;
        status.textContent = "";
      },
    };
  }

  function proof(offer) {
    const evaluation = offer.discount;
    if (evaluation == null) return null;
    const section = document.createElement("section");
    section.className = "product-proof";
    const title = document.createElement("h4");
    title.textContent = "Оцінка знижки";
    const showPercent = value => value == null ? "не визначено" : percent.format(value / 100);
    section.append(title, paragraph("Джерело оцінки: публічні ціни."),
      paragraph(`Реальна: ${showPercent(evaluation.real_discount)} · Заявлена: ${showPercent(evaluation.claimed_discount)}`),
      paragraph(`Днів спостереження: ${evaluation.history_days} · Поріг вигоди: ${showPercent(evaluation.min_real_discount)}`));
    if (evaluation.reasons.length) {
      const reasons = document.createElement("ul");
      for (const reason of evaluation.reasons) {
        const item = document.createElement("li");
        item.textContent = reason;
        reasons.append(item);
      }
      section.append(reasons);
    }
    return section;
  }

  const thumbnails = createProductThumbnails(photos, list, ".product-variant");
  const { thumbnail, stopPhotos, photoUrl, enrichmentUrl, loadPhoto } = thumbnails;

  function photoControl(offer, row, cachedUrl) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = cachedUrl ? "Переглянути кешоване фото" : "Завантажити фото";
    const message = paragraph("");
    message.setAttribute("role", "status");
    const group = document.createElement("div");
    group.append(button, message);
    const url = cachedUrl ?? photoUrl(offer.photo_token);
    const image = document.createElement("img");
    image.className = "product-photo";
    image.alt = offer.title;
    let pending;
    let objectUrl;
    const previous = releasePhoto;
    releasePhoto = () => {
      previous?.();
      pending?.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
    button.addEventListener("click", async () => {
      if (pending) return;
      const controller = new AbortController();
      pending = controller;
      button.setAttribute("aria-disabled", "true");
      message.textContent = "Завантажуємо фото…";
      try {
        const jpeg = await loadPhoto(url, controller.signal, Boolean(cachedUrl));
        if (controller.signal.aborted) return;
        objectUrl = URL.createObjectURL(jpeg);
        image.src = objectUrl;
        group.prepend(image);
        if (!cachedUrl && row.thumbnail) row.thumbnail.src = url;
        if (document.activeElement === button) detailHeading.focus({ preventScroll: true });
        button.hidden = true;
        message.textContent = "Фото завантажено.";
      } catch {
        if (!controller.signal.aborted) message.textContent = "Фото недоступне. Ціна та наявність залишаються в деталях.";
      } finally {
        pending = undefined;
        button.removeAttribute("aria-disabled");
      }
    });
    return group;
  }

  async function detailData(action, offer, signal, days) {
    const input = { chain: offer.chain, store_id: offer.store_id, product_key: offer.product_key };
    const url = new URL(`products/${action}`, document.baseURI);
    const options = { signal, cache: "no-store" };
    if (days == null) {
      options.method = "POST";
      options.headers = { "Content-Type": "application/json" };
      options.body = JSON.stringify(input);
    } else url.search = new URLSearchParams({ ...input, days });
    const response = await fetch(url, options);
    if (!response.ok) {
      const messages = {
        409: "Вибрані магазини змінилися. Поверніться до актуального списку.",
        403: "Товари вимкнено в налаштуваннях.",
        404: "Цей товар більше не відомий панелі.",
      };
      throw new Error("product_detail", { cause: messages[response.status] });
    }
    return await response.json();
  }

  function comparisonRows(rows) {
    const labels = { source: "Вибраний товар", exact: "Точний EAN", similar: "Можлива заміна · Інший товар" };
    function comparisonList() {
      const list = document.createElement("ul");
      list.className = "product-comparison-rows";
      list.setAttribute("role", "list");
      return list;
    }
    const exact = comparisonList();
    const alternatives = rows.some(row => row.match === "similar") ? comparisonList() : null;
    for (const row of rows) {
      const item = document.createElement("li");
      const store = document.createElement("strong");
      store.textContent = row.store_name;
      item.append(store);
      if (row.status === "error") item.append(paragraph("Не вдалося перевірити магазин."));
      else if (row.status === "no_match") item.append(paragraph("Збіг не знайдено."));
      else {
        const offer = row.offer;
        item.append(paragraph(labels[row.match]), paragraph(offer.title),
          paragraph(offer.price == null ? "Ціну не підтверджено" : currency.format(offer.price), "product-price"));
        item.append(paragraph(offer.size_value == null || !offer.size_unit
          ? "Фасування не визначено" : amount(offer.size_value, offer.size_unit)));
        if (offer.unit_price != null && offer.unit_price_unit) {
          item.append(paragraph(`${currency.format(offer.unit_price)} / ${units[offer.unit_price_unit] ?? offer.unit_price_unit}`));
        }
        if (row.cheapest && !alternatives) item.append(paragraph("Найнижча підтверджена ціна за одиницю", "product-deal-label"));
        else if (!row.comparable) item.append(paragraph("Не враховано у порівнянні цін за одиницю."));
        item.append(paragraph(`Публічне джерело · ${scopes[offer.price_scope]}`),
          paragraph(stockLabels[offer.stock] ?? stockLabels.unknown));
        const observation = paragraph("Спостереження: ");
        const time = document.createElement("time");
        time.dateTime = offer.seen_at;
        time.textContent = date.format(new Date(offer.seen_at));
        observation.append(time);
        item.append(observation);
      }
      (row.match === "similar" ? alternatives : exact).append(item);
    }
    if (!alternatives) return exact;
    const result = document.createDocumentFragment();
    const exactHeading = document.createElement("h4");
    exactHeading.textContent = "Вибраний товар, точні збіги та відповіді магазинів";
    const substitutesHeading = document.createElement("h4");
    substitutesHeading.textContent = "Можливі заміни";
    result.append(exactHeading, exact, substitutesHeading, alternatives);
    return result;
  }

  const dayMs = 86_400_000;
  const dayFormat = new Intl.DateTimeFormat("uk-UA", { dateStyle: "medium", timeZone: "UTC" });

  function historyChart({ points, from_day: from, reference_from_day: referenceFrom, to_day: to, reference = [] }) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.classList.add("product-history-chart");
    svg.setAttribute("viewBox", "0 0 320 120");
    svg.setAttribute("aria-hidden", "true");
    const start = Date.parse(referenceFrom ?? from);
    const span = Math.max(dayMs, Date.parse(to) - start);
    const columns = 304;
    const selected = [];
    let low = Infinity;
    let high = -Infinity;
    let column = -1;
    let first, last, minimum, maximum;
    function flush() {
      if (first) {
        const ordered = [...new Set([first, last, minimum, maximum])].sort((a, b) => a.at - b.at);
        selected.push(...ordered);
      }
    }
    for (const { day, price } of points) {
      low = Math.min(low, price);
      high = Math.max(high, price);
      const at = Date.parse(day);
      const x = (at - start) * columns / span;
      if (span <= columns * dayMs) {
        selected.push({ at, x, price });
        continue;
      }
      const point = { at, x, price };
      const bucket = Math.floor(x);
      if (bucket === column) {
        last = point;
        if (price < minimum.price) minimum = point;
        if (price > maximum.price) maximum = point;
      } else {
        flush();
        column = bucket;
        first = last = minimum = maximum = point;
      }
    }
    flush();
    for (const row of reference) {
      for (const { price } of row.points) {
        low = Math.min(low, price);
        high = Math.max(high, price);
      }
    }
    function drawSeries(values, style) {
      let previous;
      for (const { at, x: offset, price } of values) {
        const x = 8 + offset;
        const y = high === low ? 60 : 112 - (price - low) * 104 / (high - low);
        if (previous && at - previous.at === dayMs) {
          const line = document.createElementNS(svg.namespaceURI, "line");
          line.setAttribute("x1", previous.x);
          line.setAttribute("y1", previous.y);
          line.setAttribute("x2", x);
          line.setAttribute("y2", y);
          if (style) line.classList.add(style);
          svg.append(line);
        }
        const point = document.createElementNS(svg.namespaceURI, "circle");
        point.setAttribute("cx", x);
        point.setAttribute("cy", y);
        point.setAttribute("r", style ? 1 : 3);
        if (style) point.classList.add(style);
        svg.append(point);
        previous = { at, x, y };
      }
    }
    reference.forEach((row, index) => drawSeries(row.points.map(({ day, price }) => {
      const at = Date.parse(day);
      return { at, price, x: (at - start) * columns / span };
    }), `history-reference-${index}`));
    drawSeries(selected);
    const figure = document.createElement("figure");
    const range = document.createElement("figcaption");
    range.textContent = low === high ? `${reference.length ? "Шкала цін" : "Ціна"}: ${currency.format(low)}` :
      `Межі шкали цін: ${currency.format(low)} — ${currency.format(high)}`;
    if (reference.length) {
      const legend = document.createElement("ul");
      legend.setAttribute("aria-label", "Довідкові ряди графіка");
      for (const row of reference) {
        const item = document.createElement("li");
        if (row.source_url) {
          const link = document.createElement("a");
          link.href = row.source_url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.textContent = row.label;
          item.append(link);
        } else {
          item.textContent = row.label;
        }
        if (row.via_match) item.append(" · за штрихкодом відповідника");
        const last = row.points[row.points.length - 1];
        item.append(` · днів із ціною: ${row.points.length} · остання точка ${last.day}: ${currency.format(last.price)}`);
        legend.append(item);
      }
      range.append(legend);
    }
    figure.append(svg, range);
    return figure;
  }

  function historyRows(data) {
    const from = Date.parse(data.from_day);
    const to = Date.parse(data.to_day);
    const span = (to - from) / dayMs + 1;
    const coverage = paragraph(`${dayFormat.format(from)} — ${dayFormat.format(to)} · ${data.store_name} · ${scopes[data.price_scope]}.`);
    const limit = data.retained_days == null ? "без обмеження строку" : `до ${data.retained_days} днів`;
    const retention = paragraph(`Зберігання: ${limit}. Джерело: локальні спостереження публічної ціни упаковки.`);
    if (!data.points.length) {
      const result = [coverage, retention, paragraph("За цей період немає спостережень; ціну не можна відновити.")];
      if (data.reference?.length) result.push(historyChart(data));
      return result;
    }
    const gaps = paragraph(`Днів із ціною: ${data.points.length} з ${span}. Прогалини не заповнюються.`);
    const intro = [coverage, retention, gaps];
    if (data.summary.ref_price != null) {
      intro.push(paragraph(`Звична ціна за наявними спостереженнями до сьогодні (до 90 днів): ${currency.format(data.summary.ref_price)}.`));
    }
    const table = document.createElement("table");
    table.className = "product-history-table";
    table.createCaption().textContent = data.days === "all" ? "Спостереження за весь час" : `Спостереження за ${data.days} днів`;
    const header = table.createTHead().insertRow();
    const hasArchive = data.points.some(point => point.origin === "B");
    if (hasArchive) {
      retention.textContent = `Зберігання: ${limit}. Локальні та архівні спостереження не підтверджують чинну ціну.`;
    }
    for (const label of hasArchive ? ["Дата", "Ціна упаковки", "Походження"] : ["Дата", "Ціна упаковки"]) {
      const cell = document.createElement("th");
      cell.scope = "col";
      cell.textContent = label;
      header.append(cell);
    }
    const body = table.createTBody();
    const pageSize = 90;
    const total = data.points.length;
    const renderPage = (start, end) => {
      body.replaceChildren();
      for (let i = start; i < end; i++) {
        const { day, price, origin, archive_source: source } = data.points[i];
        const row = body.insertRow();
        const time = document.createElement("time");
        time.dateTime = day;
        time.textContent = dayFormat.format(Date.parse(day));
        row.insertCell().append(time);
        row.insertCell().textContent = currency.format(price);
        if (hasArchive) {
          row.insertCell().textContent = origin === "B"
            ? source ? `Архів публічних цін · ${source}` : "Архів публічних цін"
            : "Локальне спостереження";
        }
      }
    };
    const result = [...intro, historyChart(data), table];
    renderPage(0, Math.min(total, pageSize));
    if (total > pageSize) {
      let start = 0;
      const controls = document.createElement("div");
      controls.setAttribute("role", "group");
      controls.setAttribute("aria-label", "Сторінки історії цін");
      const range = paragraph(`1–${pageSize} з ${total}`);
      range.setAttribute("role", "status");
      const previous = document.createElement("button");
      previous.type = "button";
      previous.textContent = "Попередня сторінка";
      previous.disabled = true;
      const next = document.createElement("button");
      next.type = "button";
      next.textContent = "Наступна сторінка";
      function changePage(direction) {
        start += direction * pageSize;
        const end = Math.min(total, start + pageSize);
        renderPage(start, end);
        range.textContent = `${start + 1}–${end} з ${total}`;
        previous.disabled = start === 0;
        next.disabled = end === total;
      }
      previous.addEventListener("click", () => changePage(-1));
      next.addEventListener("click", () => changePage(1));
      controls.append(range, previous, next);
      result.push(controls);
    }
    return result;
  }

  function detailActions(offer) {
    const container = document.createElement("div");
    container.className = "product-detail-actions";
    function action(name, label, render) {
      const section = document.createElement("section");
      const button = document.createElement("button");
      button.type = "button";
      button.id = name === "history" ? "product-history-toggle" : "product-compare-button";
      button.textContent = label;
      const body = document.createElement("div");
      body.id = name === "history" ? "product-history" : "product-compare-results";
      const message = paragraph("");
      message.setAttribute("role", "status");
      const result = document.createElement("div");
      button.setAttribute("aria-controls", body.id);
      body.hidden = true;
      body.append(message, result);
      section.append(button, body);
      container.append(section);
      let pending;
      async function read(days) {
        pending?.abort();
        const controller = new AbortController();
        pending = controller;
        body.hidden = false;
        button.setAttribute("aria-busy", "true");
        result.replaceChildren();
        message.textContent = name === "history" ? "Читаємо локальну історію…" : "Перевіряємо у вибраних магазинах…";
        try {
          const data = await detailData(name, offer, controller.signal, days);
          if (controller.signal.aborted) return;
          if (name === "compare") {
            const failures = data.rows.filter(row => row.status === "error").length;
            message.textContent = failures === data.rows.length ? "Не вдалося перевірити вибрані магазини."
              : failures ? "Не всі магазини відповіли. Показано доступні дані." : "Порівняння завершено.";
          } else {
            message.textContent = data.points.length ? "Історію завантажено." : "Спостережень немає.";
          }
          result.replaceChildren(...render(data));
        } catch (error) {
          if (!controller.signal.aborted) {
            message.textContent = error.cause ?? (name === "history"
              ? "Локальна історія недоступна. Спробуйте ще раз."
              : "Порівняння недоступне. Спробуйте ще раз.");
          }
        } finally {
          if (pending === controller) {
            pending = undefined;
            button.removeAttribute("aria-busy");
          }
        }
      }
      function cancel() {
        pending?.abort();
        pending = undefined;
        button.removeAttribute("aria-busy");
      }
      if (name === "history") {
        button.setAttribute("aria-expanded", "false");
        const field = document.createElement("label");
        const days = document.createElement("select");
        days.id = "product-history-days";
        for (const n of [14, 30, 90]) days.add(new Option(`${n} днів`, n));
        days.add(new Option("Уся історія", "all"));
        field.append("Період", days);
        body.prepend(field);
        days.addEventListener("change", () => read(days.value));
        button.addEventListener("click", () => {
          if (!body.hidden) {
            cancel();
            body.hidden = true;
            button.setAttribute("aria-expanded", "false");
          } else {
            button.setAttribute("aria-expanded", "true");
            read(days.value);
          }
        });
      } else button.addEventListener("click", () => { if (!pending) read(); });
      return cancel;
    }
    const archive = offer.source === "archive";
    const cancelCompare = publicOnly || archive ? null : action("compare", "Порівняти в магазинах", data => [comparisonRows(data.rows)]);
    const cancelHistory = action("history", "Історія ціни", historyRows);
    const unit = ({ piece: "шт.", packaged: "уп.", weighted: "кг" })[offer.sale_kind];
    const online = unit && !publicOnly && !archive ? createOnlineBasket({
      scope: "product", unit, title: offer.title,
      item: { chain: offer.chain, store_id: offer.store_id, product_key: offer.product_key, search_token: searched?.refreshToken },
    }) : null;
    if (online) {
      container.append(online.node);
      document.addEventListener("catalog-scope-changed", online.clearOnline);
    }
    releaseDetails = () => {
      cancelCompare?.();
      cancelHistory();
      if (online) {
        document.removeEventListener("catalog-scope-changed", online.clearOnline);
        online.release();
      }
    };
    return container;
  }

  function rowFor(id, offer) {
    const node = document.createElement("div");
    node.className = "product-offer";
    const button = document.createElement("button");
    button.type = "button";
    button.addEventListener("click", () => openDetail(id));
    button.setAttribute("aria-label", `${offer.title} · ${offer.store_name} · ${priceText(offer)}`);
    return { node, button, offer, thumbnail: null };
  }

  function reviewLine(review) {
    const line = paragraph(`${rating.format(review.mean)} / 5 · Голосів: ${quantity.format(review.count)} · ${review.source}`, "product-rating");
    line.title = `Оцінки покупців станом на ${date.format(new Date(review.observed_at))}`;
    return line;
  }

  function catalogEnrichment(row) {
    const offer = row.offer;
    const controller = new AbortController();
    const request = enrichmentUrl(offer);
    const section = document.createElement("section");
    section.hidden = true;
    const labels = { ingredients: "Склад", allergens: "Заявлені алергени", photo: "Фото", rating: "Оцінки покупців" };
    const allergens = new Map(Object.entries({
      "en:celery": "селера", "en:crustaceans": "ракоподібні", "en:eggs": "яйця", "en:fish": "риба",
      "en:gluten": "глютен", "en:lupin": "люпин", "en:milk": "молоко", "en:molluscs": "молюски",
      "en:mustard": "гірчиця", "en:nuts": "горіхи", "en:peanuts": "арахіс", "en:sesame-seeds": "кунжут",
      "en:soybeans": "соя", "en:sulphur-dioxide-and-sulphites": "діоксид сірки та сульфіти",
    }));
    const evidenceDate = evidence => date.format(new Date(evidence.source_updated_at ?? evidence.observed_at));
    fetch(request, { signal: controller.signal, cache: "no-store" }).then(async response => {
      if (!response.ok) return;
      const { fields, price_checks = [] } = await response.json();
      if (controller.signal.aborted) return;
      const comparable = price_checks.filter(check => offer.catalog_status === "live" &&
        offer.price != null && Number(check.catalog_price) === Number(offer.price));
      if (comparable.length) {
        const heading = document.createElement("h3");
        heading.textContent = "Звірка ціни";
        section.append(heading);
        for (const check of comparable) {
          const link = document.createElement("a");
          link.href = check.url;
          link.textContent = check.source === "minfin" ? "Мінфін" : "Pereplata";
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          const line = paragraph(check.agrees ? "Ціни збігаються. " : "Ціни різняться. ");
          line.append(link, ` · ${check.day}: ${currency.format(check.price)}. Довідково.`);
          section.append(line);
        }
      }
      for (const [key, label] of Object.entries(labels)) {
        const field = fields[key];
        if ((key === "rating" && offer.review) || (!field && key !== "ingredients" && key !== "allergens")) continue;
        const title = document.createElement("h3");
        title.textContent = label;
        section.append(title);
        if (field?.state === "conflict") section.append(paragraph("Джерела не узгоджуються. Перевірте упаковку."));
        if (!field) section.append(paragraph("Немає підтверджених даних."));
        for (const evidence of field?.evidence ?? []) {
          if (key === "rating") section.append(reviewLine({ ...evidence.value, ...evidence }));
          else if (key === "photo") {
            const photo = new URL(request);
            photo.pathname += "/photo";
            section.append(photoControl(offer, row, photo));
          } else {
            const value = key === "allergens" ? evidence.value.map(tag => allergens.get(tag) ?? tag).join(", ") : evidence.value;
            section.append(paragraph(value));
          }
          const provenance = paragraph("");
          const reference = document.createElement("a");
          const source = new URL(evidence.url);
          reference.href = source.href;
          reference.textContent = evidence.attribution ?? evidence.source;
          reference.target = "_blank";
          reference.rel = "noopener noreferrer";
          provenance.append(source.protocol === "https:" ? reference : reference.textContent, ` · ${evidenceDate(evidence)}`,
            evidence.license ? ` · ${evidence.license}` : "");
          section.append(provenance);
        }
      }
      section.hidden = !section.childNodes.length;
    }).catch(() => {
      // Довідкові дані не блокують решту картки.
    });
    return { section, release: () => controller.abort() };
  }

  function externalRating(offer) {
    const section = document.createElement("section");
    const button = document.createElement("button");
    button.id = "product-listex";
    button.type = "button";
    button.textContent = "Перевірити рейтинг у Listex";
    const message = document.createElement("div");
    message.className = "product-meta";
    message.textContent = "До Listex буде надіслано лише штрихкод товару.";
    message.setAttribute("role", "status");
    const { chain, store_id, product_key, group_key } = offer;
    const current = externalReviews.get(group_key);
    if (current) message.replaceChildren(reviewLine(current));
    section.append(button, message);
    button.addEventListener("click", async () => {
      if (reviewRequest) return;
      const controller = new AbortController();
      reviewRequest = controller;
      button.setAttribute("aria-busy", "true");
      message.textContent = "Перевіряємо штрихкод у Listex…";
      try {
        const response = await fetch(new URL("products/reviews", document.baseURI), {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ chain, store_id, product_key, group_key, search_token: searched?.refreshToken }),
          signal: controller.signal, cache: "no-store",
        });
        if (controller.signal.aborted) return;
        if (response.status === 404 || response.status === 409) {
          message.textContent = "Не вдалося підтвердити товар. Оновіть пропозиції.";
          return;
        }
        if (!response.ok) throw new Error();
        const { review } = await response.json();
        if (controller.signal.aborted) return;
        if (review) {
          externalReviews.set(group_key, review);
          message.replaceChildren(reviewLine(review));
        } else {
          externalReviews.delete(group_key);
          message.textContent = "У Listex немає підтвердженої оцінки за цим штрихкодом.";
        }
        renderCards();
      } catch {
        if (!controller.signal.aborted) message.textContent = "Listex недоступний. Спробуйте пізніше.";
      } finally {
        if (reviewRequest === controller) reviewRequest = undefined;
        button.removeAttribute("aria-busy");
      }
    });
    return section;
  }

  function variantReviews(offers) {
    const reviews = new Map();
    const external = externalReviews.get(offers[0].offer.group_key);
    if (external) reviews.set(external.source, external);
    for (const { offer: { review } } of offers) {
      if (review && (!reviews.has(review.source) || review.observed_at > reviews.get(review.source).observed_at)) {
        reviews.set(review.source, review);
      }
    }
    return reviews;
  }

  function priorityPrices(offers, now) {
    const prices = [];
    for (const { offer } of offers) {
      const amount = Number(offer.unit_price);
      if (Number.isFinite(amount) && amount > 0 && ["kg", "l", "pcs"].includes(offer.unit_price_unit) &&
          ["in_stock", "running_out"].includes(offer.stock) &&
          Date.parse(offer.seen_at) <= now && now < liveUntil(offer)) {
        prices.push({ amount, unit: offer.unit_price_unit, store: offer.store_name });
      }
    }
    return prices;
  }

  function priorityFact(id, value) {
    if (id === "price") return `${currency.format(value.amount)} / ${units[value.unit] ?? value.unit} · ${value.store}`;
    if (id === "public") return `${rating.format(value.mean)}/5 · Голосів: ${quantity.format(value.count)} · ${value.source}`;
    return `${value}/5`;
  }

  function priorityExplanation(candidate, ranking) {
    const evidence = document.createElement("ul");
    evidence.className = "product-priority-evidence";
    for (const { id, weight } of enabledCriteria) {
      const [label, missing] = priorityLabels[id];
      const line = document.createElement("li");
      const signal = candidate.signals[id];
      if (!signal) line.textContent = missing;
      else if (candidate.score == null || !ranking.shared.some(criterion => criterion.id === id)) {
        line.textContent = `${label}: ${priorityFact(id, signal.value)} · Поза спільним розрахунком`;
      } else {
        const part = weight / ranking.total;
        line.textContent = `${label}: ${priorityFact(id, signal.value)} · Вага: ${percent.format(part)} · Внесок: ${
          scoreFormat.format(part * signal.points)}`;
      }
      evidence.append(line);
    }
    return [paragraph(candidate.score == null ? "Без місця в рейтингу" : `За пріоритетами: ${
      scoreFormat.format(candidate.score)} / 100`, "product-rating"), evidence];
  }

  function variantCard({ offers, reviews, explanation }, grouped) {
    const variant = document.createElement("article");
    variant.className = "product-variant";
    const lead = offers[0].offer;
    const title = document.createElement("h3");
    const imageRow = offers.find(row => row.offer.catalog_photo) ?? offers.find(row => row.offer.photo_token);
    if (imageRow) {
      imageRow.thumbnail ??= thumbnail(imageRow.offer);
      thumbnails.observe(variant);
    }
    for (const [index, { node, button, offer }] of offers.entries()) {
      node.replaceChildren();
      if (!index) {
        if (imageRow) node.append(imageRow.thumbnail);
        button.textContent = grouped && lead.brand ? lead.brand : lead.title;
        button.removeAttribute("aria-label");
        title.append(button);
        node.append(title);
        if (!grouped && lead.size_value != null && lead.size_unit) {
          node.append(paragraph(amount(lead.size_value, lead.size_unit), "product-pack"));
        }
        for (const review of reviews.values()) node.append(reviewLine(review));
        if (offers.length > 1 && !searched) {
          node.append(paragraph("Той самий товар · Ціни у різних магазинах"));
        }
        if (grouped && !reviews.size) node.append(paragraph("Немає даних про оцінки", "product-rating"));
        if (explanation) node.append(...explanation);
      }
      const line = document.createElement("div");
      line.className = "product-store-price";
      if (index) {
        button.textContent = offer.store_name;
        button.setAttribute("aria-label", `${offer.title} · ${offer.store_name}`);
        line.append(button);
      } else line.append(paragraph(offer.store_name, "product-store"));
      line.append(paragraph(priceText(offer), "product-price"));
      node.append(line);
      const info = [];
      if (offer.unit_price != null && offer.unit_price_unit) {
        info.push(`${currency.format(offer.unit_price)} / ${units[offer.unit_price_unit] ?? offer.unit_price_unit}`);
      }
      info.push(scopes[offer.price_scope], catalogSources[offer.source]);
      if (info.some(Boolean)) node.append(paragraph(info.filter(Boolean).join(" · ")));
      const state = catalogStates[offer.catalog_status] ?? stockLabels[offer.stock]?.replace(/ на момент (спостереження|пошуку)$/, "");
      const stock = paragraph(state ? `${state} · ` : "");
      const time = document.createElement("time");
      time.dateTime = offer.seen_at;
      time.textContent = date.format(new Date(offer.seen_at));
      stock.append(time);
      node.append(stock);
      const label = dealLabels[offer.verdict ?? offer.discount?.verdict];
      if (label) node.append(paragraph(label, "product-deal-label"));
      variant.append(node);
    }
    return variant;
  }

  function renderCards() {
    if (!searched) {
      renderCatalogCards();
      return;
    }
    const focused = list.contains(document.activeElement) ? document.activeElement : null;
    const products = new Map();
    thumbnails.reset();
    for (const row of rows.values()) {
      if (row.node.hidden) continue;
      const key = row.offer.group_key;
      let offers = products.get(key);
      if (!offers) products.set(key, offers = []);
      offers.push(row);
    }
    const families = new Map();
    for (const offers of products.values()) {
      const { family_key } = offers[0].offer;
      let variants = families.get(family_key);
      if (!variants) families.set(family_key, variants = []);
      variants.push(offers);
    }
    const cards = document.createDocumentFragment();
    const now = Date.now() + clockOffset;
    for (const family of families.values()) {
      let variants = family.map(offers => ({ offers, reviews: variantReviews(offers) }));
      const card = document.createElement("li");
      const first = family[0][0].offer;
      const grouped = variants.length > 1 && !!first.family_title;
      if (grouped) {
        card.className = "product-family";
        const heading = document.createElement("h3");
        heading.textContent = first.family_title;
        card.append(heading);
        if (enabledCriteria.length) {
          const hasPrice = enabledCriteria.some(({ id }) => id === "price");
          const hasPersonal = enabledCriteria.some(({ id }) => id === "experience" || id === "composition");
          const ranking = productPriorities.rank(variants.map(({ offers, reviews }) => ({
            prices: hasPrice ? priorityPrices(offers, now) : null,
            reviews: reviews.values(),
            personal: hasPersonal ? priorities.entries[offers[0].offer.group_key] : null,
          })), enabledCriteria);
          const notice = ranking.shared.length
            ? `Порівняно ${ranking.known} з ${variants.length} варіантів: ${
              ranking.shared.map(({ id }) => priorityLabels[id][0]).join(", ")}. Враховано лише спільні дані.`
            : "Недостатньо спільних даних для рейтингу. Показано звичайний порядок.";
          card.append(paragraph(notice, "product-priority-context"));
          variants = ranking.ordered.map(candidate => ({
            ...variants[candidate.index], explanation: priorityExplanation(candidate, ranking),
          }));
        }
      }
      for (const variant of variants) {
        variant.offers.sort((a, b) => Number(a.offer.price) - Number(b.offer.price));
        card.append(variantCard(variant, grouped));
      }
      cards.append(card);
    }
    list.replaceChildren(cards);
    photos.parentElement.hidden = !list.querySelector("img");
    if (focused?.isConnected) focused.focus({ preventScroll: true });
  }

  let displayedDetail;
  let cartDraft;
  let releaseEnrichment;
  function select(id) {
    const row = rows.get(id);
    if (activeDetail === id && displayedDetail === row) return id == null ? heading : detailHeading;
    rows.get(activeDetail)?.button.removeAttribute("aria-current");
    releasePhoto?.();
    releasePhoto = undefined;
    reviewRequest?.abort();
    reviewRequest = undefined;
    releaseDetails?.();
    releaseDetails = undefined;
    releaseEnrichment?.();
    releaseEnrichment = undefined;
    releaseBookmark?.();
    releaseBookmark = undefined;
    releaseWatch?.();
    releaseWatch = undefined;
    const sameDetail = activeDetail === id;
    if (!sameDetail) cartDraft = {};
    activeDetail = id;
    displayedDetail = row;
    detail.hidden = id == null;
    if (id == null) {
      detailContent.replaceChildren();
      return heading;
    }
    const returnDetailFocus = detailContent.contains(document.activeElement);
    const focusedId = returnDetailFocus && sameDetail ? document.activeElement.id : "";
    detailHeading.textContent = row?.offer.title ?? "Пропозиція більше не актуальна";
    detailContent.replaceChildren(...(row ? summary(row.offer) : [paragraph("Поверніться до списку, щоб переглянути актуальні пропозиції.")]));
    if (row) {
      const actions = categoryActions(row.offer.category_keys ?? []);
      if (actions.childElementCount) detailContent.append(actions);
      if (row.offer.review) detailContent.append(reviewLine(row.offer.review));
      if (row.offer.catalog_enrichment && row.offer.card_version) {
        const { section, release } = catalogEnrichment(row);
        detailContent.append(section);
        releaseEnrichment = release;
      }
      if (priorities) detailContent.append(personalControl(row.offer));
      if (!publicOnly && row.offer.source !== "archive") {
        if (row.offer.photo_token && !row.offer.catalog_photo) detailContent.prepend(photoControl(row.offer, row));
        if (row.offer.group_key?.startsWith("gtin:")) detailContent.append(externalRating(row.offer));
        const bookmark = bookmarkControl(row.offer.product_key);
        detailContent.append(bookmark.group);
        releaseBookmark = bookmark.release;
        const watch = watchProductControl(row.offer.product_key);
        detailContent.append(watch.group);
        releaseWatch = watch.release;
        if (row.offer.price != null) detailContent.append(cart.productControl(row.offer, searched?.refreshToken, cartDraft));
      }
      const evidence = proof(row.offer);
      if (evidence) detailContent.append(evidence);
      detailContent.append(detailActions(row.offer));
      row.button.setAttribute("aria-current", "true");
    }
    if (returnDetailFocus) {
      const cartControl = ["cart-product-quantity", "cart-add-product"].includes(focusedId)
        ? document.getElementById(focusedId) : null;
      (cartControl ?? detailHeading).focus({ preventScroll: true });
    }
    return detailHeading;
  }

  function focusTarget(id) {
    const row = rows.get(id);
    if (row && row.button.isConnected && !row.node.hidden) return row.button;
    status.textContent = "Попередню пропозицію більше не показано у результатах.";
    return heading;
  }

  function liveUntil(offer) {
    const seenLimit = Date.parse(offer.seen_at) + 86_400_000;
    return offer.valid_until == null ? seenLimit : Math.min(seenLimit, Date.parse(offer.valid_until));
  }

  function expire() {
    clearTimeout(expirationTimer);
    const now = Date.now() + clockOffset;
    let next = Infinity;
    let removed = false;
    for (const [id, row] of rows) {
      const until = liveUntil(row.offer);
      if (now >= until) {
        const focused = row.node.contains(document.activeElement);
        row.node.remove();
        rows.delete(id);
        if (focused) heading.focus();
        removed = true;
      } else {
        next = Math.min(next, until);
      }
    }
    if (removed) {
      if (rows.size) showSearchCount();
      else {
        renderCards();
        status.textContent = "Результати пошуку застаріли. Щоб оновити, надішліть запит ще раз.";
      }
      if (activeDetail != null && !rows.has(activeDetail)) select(activeDetail);
    }
    if (Number.isFinite(next)) expirationTimer = setTimeout(expire, Math.max(1, next - now));
  }

  function clearPage() {
    if (list.contains(document.activeElement) || document.activeElement === more) heading.focus({ preventScroll: true });
    stopPhotos();
    localItems.clear();
    photos.parentElement.hidden = true;
    rows.clear();
    list.replaceChildren();
    more.hidden = true;
    firstPage = undefined;
    paged = false;
    cursor = null;
    clearTimeout(expirationTimer);
  }

  function clear() {
    clearPage();
    stores.replaceChildren();
    delete stores.dataset.state;
    status.textContent = "";
    warning.textContent = "";
    settings.hidden = true;
    retry.hidden = true;
  }

  function replaceOptions(select, choices) {
    const selection = select.value;
    const retained = selection && !choices.has(selection) ? select.selectedOptions[0].textContent : null;
    const options = select.options;
    if (options.length === choices.size + (retained == null ? 1 : 2) &&
        Array.prototype.every.call(options, (option, i) =>
          i === 0 || (choices.get(option.value) ?? (option.value === selection ? retained : null)) === option.textContent)) return;
    select.length = 1;
    for (const [value, label] of choices) select.add(new Option(label, value));
    if (retained != null) select.add(new Option(retained, selection));
    select.value = selection;
  }

  function showFacets(data) {
    searched.chains = new Set();
    for (const store of data.stores) {
      searched.chains.add(store.chain);
      selectedChains.set(store.chain, store.chain_name);
    }
    replaceOptions(chain, selectedChains);
    replaceOptions(category, new Map(data.categories.map(value => [value, value])));
    filters.hidden = selectedChains.size === 0;
    priorityPanel.hidden = !priorities && publicOnly;
    describeFilters();
  }

  function hasFilters() {
    return Boolean(chain.value || category.value || deal || stock.value ||
      (!searched && (mode.value !== "catalog" || attributeValues().length)));
  }

  function describeFilters() {
    for (const button of stores.querySelectorAll("button")) {
      const selected = button.value === chain.value;
      if (button.getAttribute("aria-pressed") === String(selected)) continue;
      button.setAttribute("aria-pressed", String(selected));
      if (selected && stores.scrollWidth > stores.clientWidth) {
        stores.scrollLeft = button.offsetLeft - (stores.clientWidth - button.offsetWidth) / 2;
      }
    }
    filterToggle.textContent = hasFilters() ? "Фільтри (увімкнено)" : "Фільтри";
  }

  function showSearchMatches() {
    let visible = 0;
    const network = chain.value;
    const group = category.value;
    const availability = stock.value;
    for (const { node, offer } of rows.values()) {
      const verdict = offer.discount?.verdict;
      const available = offer.stock === "running_out" ? "in_stock" : offer.stock;
      node.hidden = Boolean(
        (network && offer.chain !== network) || (group && offer.category !== group) ||
        (availability && available !== availability) ||
        (deal === "good" && verdict !== "good" && verdict !== "great") || (deal === "fake" && verdict !== "fake")
      );
      if (!node.hidden) visible += 1;
    }
    renderCards();
    return visible;
  }

  function showSearchCount() {
    const visible = showSearchMatches();
    status.textContent = `«${searched.query}»: ` + (
      visible ? `знайдено пропозицій: ${visible}.` :
      chain.value && !searched.chains.has(chain.value) ? "у цій мережі ще не шукали. Надішліть запит для неї." :
      searched.chains.size === 0 ? "немає вибраних магазинів для пошуку." :
      hasFilters() ? "серед отриманих відповідей немає збігів за фільтрами." :
      searched.partial ? "серед отриманих відповідей немає збігів." : "немає збігів."
    );
  }

  function showStoreFilters(entries, state) {
    if (stores.dataset.state === state) return;
    stores.dataset.state = state;
    const items = document.createDocumentFragment();
    function add(value, label) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.value = value;
      button.textContent = label;
      button.setAttribute("aria-controls", "product-list");
      if (!value) {
        const suffix = document.createElement("span");
        suffix.textContent = " магазини";
        button.append(suffix);
        button.setAttribute("aria-label", "Усі магазини");
      }
      button.addEventListener("click", chooseStore);
      item.append(button);
      items.append(item);
    }
    if (entries.length) add("", "Усі");
    for (const store of entries) add(store.chain, describeStore(store));
    stores.replaceChildren(items);
  }
  function chooseStore(event) {
    const { value } = event.currentTarget;
    if (!value && !chain.value) return;
    // HA вибирає по одному магазину мережі. Один фільтр і для кнопок, і для поля «Мережа».
    chain.value = chain.value === value ? "" : value;
    changeFilters();
  }

  function describeStore(store) {
    if (searched == null) return store.error ? `${store.name} — дані недоступні` : store.name;
    if (store.status === "incomplete") return `${store.name} — пошук не завершено`;
    if (store.status === "error" || store.error) return `${store.name} — пошук недоступний або на паузі`;
    if (store.status === "empty") return `${store.name} — немає збігів`;
    return store.name;
  }

  function setSource(value) {
    if (value && !searched) {
      localFacets = { chain: chain.value, category: category.value, stock: stock.value, deal };
      category.value = "";
      stock.value = "";
      deal = "";
      for (const option of dealButtons) option.setAttribute("aria-pressed", String(!option.dataset.deal));
    }
    if (!value && searched && localFacets) {
      replaceOptions(chain, selectedChains);
      chain.value = localFacets.chain;
      replaceOptions(category, categoryOptions());
      category.value = localFacets.category;
      stock.value = localFacets.stock;
      deal = localFacets.deal;
      for (const option of dealButtons) option.setAttribute("aria-pressed", String(option.dataset.deal === deal));
    }
    searched = value;
    returnLocal.hidden = !searched;
    stockField.hidden = false;
    byId("product-mode-field").hidden = Boolean(searched);
    attributePanel.hidden = Boolean(searched) || !attributes.childElementCount;
    renderIgnored();
    coverage.textContent = searched == null ? localCoverage
      : "Разовий пошук у вибраних магазинах · Не повний каталог · Акаунт не потрібен";
    list.setAttribute("aria-label", searched == null ? "Відомі пропозиції" : "Результати пошуку в мережах");
  }

  function updateSearch(data) {
    clockOffset = Date.parse(data.observed_at) - Date.now();
    const incoming = new Map();
    const focused = document.activeElement;
    let restore;
    for (const offer of data.offers) {
      const id = key(offer);
      let row = rows.get(id);
      if (!row || JSON.stringify(row.offer) !== JSON.stringify(offer)) {
        const replacement = rowFor(id, offer);
        if (row?.button === focused) restore = replacement.button;
        row = replacement;
      }
      incoming.set(id, row);
    }
    rows = incoming;
    showStoreFilters(data.stores, JSON.stringify(data.stores));
    showFacets(data);
    settings.hidden = data.stores.length !== 0;
    searched.partial = data.stores.some(store => store.error || ["error", "incomplete"].includes(store.status));
    searched.refreshToken = data.refresh_token;
    warning.textContent = searched.partial ? "Не всі магазини відповіли. Це не означає, що товарів там немає." : "";
    retry.textContent = "Повторити пошук";
    retryQuery = searched.query;
    retry.hidden = !searched.partial;
    showSearchCount();
    if (restore?.isConnected) restore.focus({ preventScroll: true });
    else if (focused.matches?.("#product-list button") && !focused.isConnected) heading.focus({ preventScroll: true });
    expire();
    if (activeDetail != null) select(activeDetail);
  }

  function categoryOptions() {
    return new Map([...categories.values()].map(item => [item.key, item.title]));
  }

  function categoryActions(keys) {
    const section = document.createElement("div");
    if (!priorities) return section;
    const hidden = priorities.hidden_categories ?? [];
    for (const key of keys) {
      const category = categories.get(key);
      if (!category || hidden.includes(key)) continue;
      const panel = document.createElement("details");
      const label = document.createElement("summary");
      label.textContent = `Ігнорувати категорію «${category.title}»`;
      const pending = new Set([key]);
      for (const parent of pending) {
        for (const item of categories.values()) if (item.parent === parent) pending.add(item.key);
      }
      const affected = Array.from(pending, key => categories.get(key).title).slice(1);
      const confirm = document.createElement("button");
      confirm.type = "button";
      confirm.textContent = "Підтвердити ігнорування";
      confirm.disabled = savingCategory;
      const feedback = paragraph("");
      feedback.setAttribute("role", "status");
      confirm.addEventListener("click", () => void changeIgnored(key, true, confirm, feedback));
      panel.append(label, paragraph(affected.length ? `Також буде приховано підкатегорії: ${affected.join(", ")}.`
        : "Вкладених категорій немає."), confirm, feedback);
      section.append(panel);
    }
    return section;
  }

  function updateIgnoreChoice() {
    const selected = ignoreChoice.value;
    const text = ignoreSearch.value.trim().toLocaleLowerCase("uk-UA");
    const hidden = priorities?.hidden_categories ?? [];
    ignoreChoice.replaceChildren(new Option("Виберіть категорію", ""));
    for (const { key, title } of categories.values()) {
      if (!hidden.includes(key) && title.toLocaleLowerCase("uk-UA").includes(text)) ignoreChoice.add(new Option(title, key));
    }
    if ([...ignoreChoice.options].some(option => option.value === selected)) ignoreChoice.value = selected;
    ignoreChoice.disabled = ignoreChoice.options.length < 2;
    ignoreAction.replaceChildren(categoryActions([ignoreChoice.value]));
  }

  function renderIgnored() {
    ignored.hidden = !priorities;
    const ignoredKeys = priorities?.hidden_categories ?? [];
    const state = JSON.stringify([priorities?.scope, ignoredKeys, [...categories.values()]]);
    if (!priorities) hiddenToggle.checked = false;
    if (ignoredState === state) {
      renderCategoryAction();
      return;
    }
    ignoredState = state;
    ignoredList.replaceChildren();
    for (const key of ignoredKeys) {
      const title = categories.get(key)?.title ?? key;
      const item = document.createElement("li");
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = `Повернути «${title}»`;
      remove.disabled = savingCategory;
      remove.addEventListener("click", () => void changeIgnored(key, false, remove, ignoreStatus));
      item.append(remove);
      ignoredList.append(item);
    }
    if (!ignoredKeys.length) ignoredList.append(Object.assign(document.createElement("li"), { textContent: "Немає ігнорованих категорій." }));
    updateIgnoreChoice();
    renderCategoryAction();
  }

  function renderCategoryAction() {
    const state = JSON.stringify([ignoredState, searched != null, category.value]);
    if (categoryActionState === state) return;
    categoryActionState = state;
    categoryAction.replaceChildren(...(searched ? [] : [categoryActions([category.value])]));
  }

  async function changeIgnored(categoryKey, hidden, control, feedback) {
    if (savingCategory) return;
    savingCategory = control.disabled = true;
    feedback.textContent = "Зберігаємо…";
    try {
      await productPriorities.save(priorities.scope, { category: categoryKey, hidden });
      const values = new Set(priorities.hidden_categories ?? []);
      if (hidden) values.add(categoryKey);
      else values.delete(categoryKey);
      priorities.hidden_categories = [...values];
    } catch {
      feedback.textContent = "Не вдалося змінити винятки. Перевірте вхід у Home Assistant і спробуйте ще раз.";
      return;
    } finally {
      savingCategory = control.disabled = false;
    }
    ignoreStatus.textContent = hidden ? "Категорію додано до винятків." : "Категорію повернено.";
    renderIgnored();
    if (!viewActive) return;
    if (activeDetail != null) closeDetail();
    if (!control.isConnected) {
      if (ignored.open) ignoreSearch.focus();
      else if (filterToggle.getClientRects().length) filterToggle.focus();
      else category.focus();
    }
    await load({ resetPage: !searched });
  }

  function attributeValues() {
    const chosen = [];
    for (const read of attributeReaders.values()) chosen.push(...read());
    return chosen;
  }

  function showAttributes(fields) {
    const next = JSON.stringify(fields);
    if (filterDescriptions === next) return;
    const previous = new Map();
    for (const filter of attributeValues()) {
      const values = previous.get(filter.key);
      if (values) values.push(filter);
      else previous.set(filter.key, [filter]);
    }
    filterDescriptions = next;
    attributeReaders.clear();
    attributes.replaceChildren();
    const labels = { eq: "Дорівнює", gte: "Не менше ніж", lte: "Не більше ніж", contains: "Містить" };
    const unitsByField = { ...units, days: "днів", percent: "%" };
    const bases = { product: "у продукті", dry_matter: "у сухій речовині" };
    const kinds = new Set(["boolean", "integer", "decimal", "enum", "enum_set", "text"]);
    for (const field of fields) {
      if (!kinds.has(field.type)) continue;
      const operators = field.operators.filter(op => Object.hasOwn(labels, op));
      if (!operators.length) continue;
      const item = document.createElement("li");
      const group = document.createElement("fieldset");
      const legend = document.createElement("legend");
      legend.textContent = [field.title, unitsByField[field.unit] ?? field.unit, bases[field.basis] ?? field.basis]
        .filter(Boolean).join(" · ");
      group.append(legend);
      const operator = document.createElement("select");
      for (const op of operators) operator.add(new Option(labels[op], op));
      const range = operators.includes("gte") && operators.includes("lte");
      if (range) operator.add(new Option("Від і до", "range"));
      const old = previous.get(field.key);
      if (old?.length === 2 && range) operator.value = "range";
      else if (old && operators.includes(old[0].op)) operator.value = old[0].op;
      if (operators.length > 1) {
        const label = document.createElement("label");
        label.append("Умова", operator);
        group.append(label);
      }
      const choice = ["boolean", "enum", "enum_set"].includes(field.type);
      const value = document.createElement(choice ? "select" : "input");
      if (choice) {
        value.multiple = field.type === "enum_set";
        if (!value.multiple) value.add(new Option("Не уточнювати", ""));
        const choices = field.type === "boolean" ? { true: "Так", false: "Ні" } : field.choices;
        for (const [key, title] of Object.entries(choices)) value.add(new Option(title, key));
      } else if (field.type === "text") {
        value.type = "text";
        value.maxLength = field.max_length;
      } else {
        value.type = "number";
        value.step = field.step ?? (field.type === "integer" ? "1" : "any");
        if (field.minimum != null) value.min = field.minimum;
        if (field.maximum != null) value.max = field.maximum;
      }
      if (old && value.multiple && Array.isArray(old[0].value)) {
        for (const option of value.options) option.selected = old[0].value.includes(option.value);
      } else if (old && !value.multiple) {
        value.value = String(old[0].value);
      }
      const valueLabel = document.createElement("label");
      const valueText = document.createTextNode(value.multiple ? "Значення (можна вибрати кілька)" : "Значення");
      valueLabel.append(valueText, value);
      group.append(valueLabel);
      const upper = range ? value.cloneNode() : null;
      const upperLabel = upper && document.createElement("label");
      if (upper) {
        upper.value = old?.find(filter => filter.op === "lte")?.value ?? "";
        upperLabel.append("До", upper);
        group.append(upperLabel);
      }
      function showRange() {
        if (!upper) return;
        upperLabel.hidden = operator.value !== "range";
        valueText.textContent = upperLabel.hidden ? "Значення" : "Від";
      }
      showRange();
      item.append(group);
      attributes.append(item);
      attributeReaders.set(field.key, () => {
        if (operator.value === "range") {
          return [["gte", value], ["lte", upper]].filter(([, input]) => input.value && input.validity.valid)
            .map(([op, input]) => ({ key: field.key, op, value: input.value }));
        }
        const selected = value.multiple ? Array.from(value.selectedOptions, option => option.value) : value.value.trim();
        if (!selected.length || !value.validity.valid) return [];
        return [{ key: field.key, op: operator.value, value: field.type === "boolean" ? selected === "true" : selected }];
      });
      for (const control of upper ? [operator, value, upper] : [operator, value]) {
        control.addEventListener("change", () => {
          showRange();
          if (value.reportValidity() && (!upper || upperLabel.hidden || upper.reportValidity())) changeFilters();
        });
      }
    }
    attributePanel.hidden = Boolean(searched) || !attributeReaders.size;
  }

  function renderCatalogCards() {
    const focused = list.contains(document.activeElement) ? document.activeElement : null;
    thumbnails.reset();
    const cards = document.createDocumentFragment();
    let card;
    let family;
    for (const item of localItems.values()) {
      const ranking = item.ranking;
      if (!card || family !== item.family_key) {
        family = item.family_key;
        card = document.createElement("li");
        if (item.ranking.total > 1) {
          card.className = "product-family";
          const title = document.createElement("h3");
          const titleOfFamily = item.offers[0].offer.family_title;
          title.textContent = titleOfFamily ? `Рідня · ${titleOfFamily}` : "Споріднені варіанти";
          card.append(title);
          if (enabledCriteria.length) {
            card.append(paragraph(ranking.weight_total
              ? `Порівняно ${ranking.known} з ${ranking.total} варіантів. Враховано лише спільні дані.`
              : "Недостатньо спільних даних для рейтингу. Показано звичайний порядок.", "product-priority-context"));
          }
        }
        cards.append(card);
      }
      let explanation;
      if (enabledCriteria.length && ranking.total > 1) {
        const evidence = document.createElement("ul");
        evidence.className = "product-priority-evidence";
        for (const { id } of enabledCriteria) {
          const [label, missing] = priorityLabels[id];
          const weight = ranking.shared_weights[id];
          const signal = ranking.signals[id];
          const line = document.createElement("li");
          if (!signal) line.textContent = missing;
          else {
            const store = item.offers.find(({ offer }) => offer.chain === signal.chain && offer.store_id === signal.store_id);
            const value = id === "price" ? { ...signal, store: store?.offer.store_name ?? signal.chain } : signal.value;
            line.textContent = `${label}: ${priorityFact(id, value)} · ${weight && ranking.score != null
              ? `Вага: ${percent.format(weight / ranking.weight_total)}` : "Поза спільним розрахунком"}`;
          }
          evidence.append(line);
        }
        explanation = [paragraph(ranking.score == null ? "Без місця в рейтингу"
          : `За пріоритетами: ${scoreFormat.format(ranking.score)} / 100`, "product-rating"), evidence];
      }
      const comparable = item.offers.filter(({ offer }) => offer.catalog_status === "live" && offer.price != null);
      const first = comparable[0]?.offer;
      if (first && comparable.some(({ offer }) => offer.chain !== first.chain || offer.scope_id !== first.scope_id)) {
        card.append(variantCard({ offers: comparable, reviews: variantReviews(comparable), explanation }, false));
        for (const row of item.offers) {
          if (row.offer.catalog_status !== "live" || row.offer.price == null) {
            card.append(variantCard({ offers: [row], reviews: variantReviews([row]) }, false));
          }
        }
      } else {
        for (const [index, row] of item.offers.entries()) {
          card.append(variantCard({ offers: [row], reviews: variantReviews([row]), explanation: index ? null : explanation }, false));
        }
      }
    }
    list.replaceChildren(cards);
    photos.parentElement.hidden = !list.querySelector("img");
    if (focused?.isConnected) focused.focus({ preventScroll: true });
  }

  function updateCatalog(page, append, query) {
    const storeByKey = new Map(page.stores.map(store => [JSON.stringify([store.chain, store.store_id]), store]));
    selectedChains.clear();
    for (const store of page.stores) selectedChains.set(store.chain, store.chain_name);
    categories = new Map(page.categories.map(item => [item.key, item]));
    replaceOptions(chain, selectedChains);
    replaceOptions(category, categoryOptions());
    showAttributes(page.filter_descriptions);
    filters.hidden = false;
    stockField.hidden = false;
    priorityPanel.hidden = !priorities && publicOnly;
    const storeState = JSON.stringify(page.stores);
    showStoreFilters(page.stores, storeState);
    describeFilters();
    renderIgnored();
    const preservePages = paged && firstPage?.context === page.filter_context && firstPage.storeState === storeState &&
      (!firstPage.validUntil || Date.parse(page.observed_at) < Date.parse(firstPage.validUntil));
    const previousRows = rows;
    const focused = document.activeElement;
    let restore;
    if (!append && !preservePages) {
      rows = new Map();
      localItems = new Map();
      paged = false;
    }
    for (const item of page.items) {
      const offers = [];
      for (const row of item.offers) {
        const { card } = row;
        const offer = { ...card, ...row, variant_key: item.variant_key, family_key: item.family_key,
          store_name: storeByKey.get(JSON.stringify([row.chain, row.store_id]))?.name ??
            `${selectedChains.get(row.chain) ?? row.chain} · ${row.store_id}`,
          seen_at: row.observed_at, stock: row.status === "live" ? row.reported_stock : row.stock,
          category: row.category_keys.map(key => categories.get(key)?.title).filter(Boolean).join(" · "),
          catalog_status: row.status };
        const id = key(offer);
        let view = previousRows.get(id);
        if (!view || JSON.stringify(view.offer) !== JSON.stringify(offer)) {
          const replacement = rowFor(id, offer);
          if (view?.button === focused) restore = replacement.button;
          view = replacement;
        }
        rows.set(id, view);
        offers.push(view);
      }
      if (offers.length) localItems.set(item.variant_key, { ...item, offers });
    }
    if (!append) firstPage = { context: page.filter_context, storeState, validUntil: page.valid_until, query };
    else paged = true;
    if (append || !preservePages) cursor = page.next_cursor;
    settings.hidden = page.stores.length > 0;
    retry.hidden = page.total !== 0;
    retry.textContent = "Оновити список";
    status.textContent = page.total ? `Товарів: ${page.total}. Пропозицій: ${page.offer_total}.`
      : !page.stores.length ? "Виберіть магазини у налаштуваннях Цінового радара в Home Assistant."
      : localText || hasFilters() ? "Серед відомих пропозицій немає збігів." : "Поки немає актуальних пропозицій у вибраних магазинах.";
    more.hidden = cursor == null;
    more.textContent = "Ще товари";
    renderCatalogCards();
    if (restore?.isConnected) restore.focus({ preventScroll: true });
    else if (focused.matches?.("#product-list button") && !focused.isConnected) heading.focus({ preventScroll: true });
    clearTimeout(expirationTimer);
    if (page.valid_until) {
      const delay = Date.parse(page.valid_until) - Date.parse(page.observed_at);
      expirationTimer = setTimeout(() => {
        if (viewActive && !searched && !searchRequest) void load({ resetPage: true });
      }, Math.min(2_147_483_647, Math.max(1, delay)));
    }
    if (activeDetail != null) select(activeDetail);
  }

  function catalogRequest() {
    return {
      version: 1, mode: mode.value === "catalog" && localText ? "search" : mode.value, text: localText,
      chain: chain.value || null, category: category.value || null, stock: stock.value || null,
      deal: deal || "all", filters: attributeValues(), show_hidden: hiddenToggle.checked, include_archive: true,
    };
  }

  function cancelSearch() {
    if (!searchRequest) return;
    searchRequest.controller.abort();
    status.textContent = searchRequest.status;
    searchRequest = undefined;
    list.removeAttribute("aria-busy");
    more.disabled = false;
  }

  async function search(value) {
    const text = value.trim();
    cancelSearch();
    if (!text || [...text].length > 150 || /\p{C}|\p{Zl}|\p{Zp}/u.test(text)) {
      status.textContent = "Введіть від 1 до 150 друкованих символів.";
      query.focus();
      return;
    }
    if (activeDetail != null) closeDetail();
    request?.abort();
    request = undefined;
    list.inert = false;
    const controller = new AbortController();
    searchRequest = { controller, status: status.textContent };
    list.setAttribute("aria-busy", "true");
    more.disabled = true;
    status.textContent = `Шукаємо «${text}» у вибраних магазинах…`;
    try {
      const body = { query: text, ...(chain.value ? { chains: [chain.value] } : {}),
        ...(hiddenToggle.checked ? { show_hidden: true } : {}) };
      const response = await fetch(new URL("products/search", document.baseURI), {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
        signal: controller.signal, cache: "no-store",
      });
      if (searchRequest?.controller !== controller) return;
      if (!response.ok) {
        if (response.status === 409) {
          clear();
          setSource({ query: text });
          status.textContent = "Вибрані магазини змінилися. Надішліть запит ще раз.";
          retryQuery = text;
          retry.textContent = "Повторити пошук";
          retry.hidden = false;
          return;
        }
        throw new Error(response.status);
      }
      const data = await response.json();
      if (searchRequest?.controller !== controller) return;
      if (!data.enabled) {
        disable();
        return;
      }
      clear();
      setSource({ query: text });
      updateSearch(data);
    } catch {
      if (searchRequest?.controller !== controller || controller.signal.aborted) return;
      retryQuery = text;
      retry.textContent = "Повторити пошук";
      retry.hidden = false;
      status.textContent = "Не вдалося виконати пошук." +
        (rows.size ? " Показуємо попередні пропозиції." : "");
    } finally {
      if (searchRequest?.controller === controller) {
        searchRequest = undefined;
        list.removeAttribute("aria-busy");
        more.disabled = false;
      }
    }
  }

  function disable() {
    clear();
    externalReviews.clear();
    setSource(null);
    filters.hidden = true;
    priorityPanel.hidden = true;
    retryQuery = undefined;
    query.value = localText = "";
    hiddenToggle.checked = false;
    setEnabled(false);
  }

  async function load({ append = false, resetPage = false, reorder = false } = {}) {
    if (!viewActive) {
      viewActive = true;
      void loadBootstrap();
    }
    if (searchRequest || (searched && !searched.refreshToken) || (append && (request || cursor == null))) return;
    const previousSearch = searched;
    const focusWasOnMore = document.activeElement === more;
    request?.abort();
    const controller = new AbortController();
    request = controller;
    if (!previousSearch) {
      if (resetPage) clearPage();
      list.setAttribute("aria-busy", "true");
      retry.hidden = true;
      more.disabled = true;
      if (!firstPage) status.textContent = "Завантажуємо локальні пропозиції…";
      else if (reorder) {
        // Після оцінювання сусідній варіант може зайняти місце вибраного до відновлення фокуса.
        list.inert = true;
        status.textContent = "Оновлюємо список товарів…";
      }
    }
    const options = {
      method: "POST", headers: { "Content-Type": "application/json" }, signal: controller.signal, cache: "no-store",
    };
    try {
      if (previousSearch?.refreshToken) {
        const result = await fetch("products/search/refresh", {
          ...options, body: JSON.stringify({ token: previousSearch.refreshToken,
            show_hidden: hiddenToggle.checked }),
        });
        if (request !== controller) return;
        if (result.ok) {
          const updated = await result.json();
          if (request !== controller) return;
          if (!updated.enabled) disable();
          else updateSearch(updated);
          return;
        }
        if (result.status !== 409 && result.status !== 404) throw new Error(result.status);
      }
      if (previousSearch) {
        clear();
        setSource(null);
      }
      const data = append ? { ...firstPage.query, cursor } : catalogRequest();
      const read = () => fetch("products/catalog/query", { ...options, body: JSON.stringify(data) });
      let response = await read();
      if (request !== controller) return;
      let reset = false;
      let resetFilters = false;
      if (append && response.status === 409 && (await response.json()).error === "selection_changed") {
        if (request !== controller) return;
        delete data.cursor;
        if (focusWasOnMore && (document.activeElement === document.body || document.activeElement === more)) heading.focus();
        clearPage();
        status.textContent = "Вибірка змінилася. Завантажуємо першу сторінку за тими самими умовами…";
        reset = true;
        response = await read();
      }
      if (request !== controller) return;
      if (response.status === 400) {
        const problem = await response.json();
        if (request !== controller) return;
        if (problem.error === "unknown_catalog_category" || (data.filters.length &&
            ["unknown_catalog_filter", "invalid_catalog_operator", "invalid_catalog_filter_value"].includes(problem.error))) {
          if (problem.error === "unknown_catalog_category") {
            category.value = "";
            data.category = null;
          }
          data.filters = [];
          showAttributes([]);
          delete data.cursor;
          clearPage();
          resetFilters = true;
          response = await read();
        }
      }
      if (response.status === 403) {
        if (request === controller) disable();
        return;
      }
      if (!response.ok) throw new Error(response.status);
      const page = await response.json();
      if (request !== controller) return;
      if (!page.enabled) {
        disable();
        return;
      }
      if (priorities === undefined || reset) await loadPriorities();
      if (request !== controller) return;
      setEnabled(true);
      retryQuery = undefined;
      warning.textContent = resetFilters ? "Описи категорії змінилися. Прибрано недоступні уточнення."
        : reset ? "Вибірка змінилася. Показано першу сторінку за тими самими умовами." : "";
      const appended = append && !reset && !resetFilters;
      const next = appended && focusWasOnMore && (document.activeElement === document.body || document.activeElement === more)
        ? page.items[0]?.offers[0] : null;
      updateCatalog(page, appended, data);
      if (next) (rows.get(key(next))?.button ?? heading).focus();
      if (previousSearch) {
        status.textContent = "Попередній пошук більше не актуальний. Показуємо локальні пропозиції.";
        retryQuery = previousSearch.query;
        retry.textContent = "Повторити пошук";
        retry.hidden = query.value.trim() !== retryQuery;
      }
    } catch {
      if (request !== controller || controller.signal.aborted) return;
      if (searched) {
        warning.textContent = "Не вдалося оновити результати пошуку. Показуємо попередні результати.";
        return;
      }
      retryQuery = undefined;
      retry.textContent = "Спробувати ще раз";
      retry.hidden = false;
      status.textContent = rows.size
        ? "Не вдалося оновити пропозиції. Показуємо раніше завантажені дані."
        : "Не вдалося завантажити локальні пропозиції.";
    } finally {
      if (request === controller) {
        request = undefined;
        list.inert = false;
        list.removeAttribute("aria-busy");
        more.disabled = false;
      }
    }
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    const text = query.value.trim();
    if (/\p{C}|\p{Zl}|\p{Zp}/u.test(text)) {
      status.textContent = "Введіть друковані символи.";
      return;
    }
    localText = text;
    cancelSearch();
    if (searched) {
      clear();
      setSource(null);
    }
    if (activeDetail != null) closeDetail();
    void load({ resetPage: true });
  });
  byId("product-search-submit").addEventListener("click", () => void search(query.value));
  ignoreSearch.addEventListener("input", updateIgnoreChoice);
  ignoreChoice.addEventListener("change", () => ignoreAction.replaceChildren(categoryActions([ignoreChoice.value])));
  hiddenToggle.addEventListener("change", () => void load({ resetPage: true }));
  query.addEventListener("input", () => {
    if (retryQuery != null && retryQuery !== query.value.trim()) retry.hidden = true;
    if (searchRequest) {
      cancelSearch();
      if (!firstPage && searched == null) {
        status.textContent = "Пошук скасовано. Можна надіслати новий запит або оновити локальний список.";
        retryQuery = undefined;
        retry.textContent = "Оновити список";
        retry.hidden = false;
      }
    }
  });
  returnLocal.addEventListener("click", () => {
    cancelSearch();
    clear();
    setSource(null);
    query.value = localText;
    query.focus();
    if (activeDetail != null) closeDetail();
    void load();
  });
  filterToggle.addEventListener("click", () => {
    filterToggle.setAttribute("aria-expanded", String(filterToggle.getAttribute("aria-expanded") !== "true"));
  });

  function changeFilters() {
    describeFilters();
    if (activeDetail != null) closeDetail();
    if (searched != null) {
      if (!searchRequest && searched.chains) showSearchCount();
    } else if (!searchRequest) {
      void load({ resetPage: true });
    }
  }

  for (const select of [chain, stock, mode]) select.addEventListener("change", changeFilters);
  category.addEventListener("change", () => {
    if (!searched) {
      showAttributes([]);
      renderCategoryAction();
    }
    changeFilters();
  });
  for (const button of dealButtons) {
    button.addEventListener("click", () => {
      if (deal === button.dataset.deal) return;
      deal = button.dataset.deal;
      for (const option of dealButtons) option.setAttribute("aria-pressed", String(option === button));
      changeFilters();
    });
  }
  retry.addEventListener("click", () => retryQuery == null ? load() : search(retryQuery));
  more.addEventListener("click", () => load({ append: true }));
  document.addEventListener("catalog-scope-changed", () => {
    if (viewActive && !searched && !searchRequest) void load({ resetPage: true });
  });
  byId("product-back").addEventListener("click", closeDetail);

  return {
    select, focusTarget, load, bookmarks: createBookmarksView(), watches: createWatchesView(),
    leave() {
      viewActive = false;
      if (hiddenToggle.checked) {
        hiddenToggle.checked = false;
        clearPage();
      }
      cancelSearch();
      request?.abort();
      request = undefined;
      list.inert = false;
      list.removeAttribute("aria-busy");
      more.disabled = false;
      clearTimeout(expirationTimer);
      clearTimeout(bootstrapTimer);
      bootstrapRequest?.abort();
      bootstrapRequest = undefined;
      bootstrapStatus.removeAttribute("aria-busy");
      stopPhotos();
      select(null);
    },
  };
}
