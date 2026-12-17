"use strict";

function createProductView({ openDetail, closeDetail, setEnabled }) {
  const byId = (id) => document.getElementById(id);
  const heading = byId("product-heading");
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
  const detail = byId("product-details");
  const detailHeading = byId("product-detail-heading");
  const detailContent = byId("product-detail-content");
  const currency = new Intl.NumberFormat("uk-UA", { style: "currency", currency: "UAH" });
  const quantity = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 3 });
  const percent = new Intl.NumberFormat("uk-UA", { style: "percent", maximumFractionDigits: 1 });
  const date = new Intl.DateTimeFormat("uk-UA", { dateStyle: "short", timeStyle: "short" });
  const units = { g: "г", kg: "кг", ml: "мл", l: "л", pc: "шт", pcs: "шт" };
  const scopes = { store: "Ціна цього магазину", chain: "Ціна мережі" };
  const stockLabels = {
    in_stock: "В наявності на момент спостереження",
    running_out: "Залишалося мало на момент спостереження",
    out_of_stock: "Немає в наявності на момент пошуку",
    unknown: "Наявність не підтверджено",
  };
  const rows = new Map();
  const dealLabels = { great: "Дуже вигідна ціна", good: "Вигідна ціна", fake: "Оманлива знижка" };
  const selectedChains = new Map();
  let deal = "";
  let request;
  let searchRequest;
  let searched;
  let retryQuery;
  let releasePhoto;
  let firstPage;
  let cursor = null;
  let activeDetail = null;
  let clockOffset = 0;
  let expirationTimer;
  let paged = false;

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

  function summary(offer) {
    const contents = [paragraph(currency.format(offer.price), "product-price")];
    if (offer.size_value != null && offer.size_unit) {
      contents.push(paragraph(amount(offer.size_value, offer.size_unit)));
    }
    if (offer.unit_price != null && offer.unit_price_unit) {
      contents.push(paragraph(`${currency.format(offer.unit_price)} / ${units[offer.unit_price_unit] ?? offer.unit_price_unit}`));
    }
    contents.push(paragraph([offer.store_name, scopes[offer.price_scope]].filter(Boolean).join(" · ")));
    if (stockLabels[offer.stock]) contents.push(paragraph(stockLabels[offer.stock]));
    const seen = paragraph("Спостереження: ");
    const time = document.createElement("time");
    time.dateTime = offer.seen_at;
    time.textContent = date.format(new Date(offer.seen_at));
    seen.append(time);
    contents.push(seen);
    if (offer.category) contents.push(paragraph(offer.category));
    const label = dealLabels[offer.discount?.verdict];
    if (label) contents.push(paragraph(label, "product-deal-label"));
    return contents;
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

  function photoUrl(token) {
    return new URL(`products/photo/${encodeURIComponent(token)}`, document.baseURI);
  }

  function thumbnail(offer) {
    const image = document.createElement("img");
    image.className = "product-thumbnail";
    image.alt = "";
    image.loading = "lazy";
    image.addEventListener("error", () => { image.style.visibility = "hidden"; });
    image.addEventListener("load", () => { image.style.visibility = ""; });
    image.src = photoUrl(offer.photo_token);
    return image;
  }

  function photoControl(offer, row) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "Завантажити фото";
    const message = paragraph("");
    message.setAttribute("role", "status");
    const group = document.createElement("div");
    group.append(button, message);
    const url = photoUrl(offer.photo_token);
    const image = document.createElement("img");
    image.className = "product-photo";
    image.alt = offer.title;
    let pending;
    let objectUrl;
    releasePhoto = () => {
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
        const response = await fetch(url, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
          signal: controller.signal, cache: "no-store",
        });
        if (!response.ok || response.headers.get("Content-Type") !== "image/jpeg") throw new Error();
        const jpeg = await response.blob();
        if (controller.signal.aborted) return;
        objectUrl = URL.createObjectURL(jpeg);
        image.src = objectUrl;
        group.prepend(image);
        if (row.thumbnail) row.thumbnail.src = url;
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

  function rowFor(id, offer) {
    const node = document.createElement("li");
    const title = document.createElement("h3");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = offer.title;
    button.addEventListener("click", () => openDetail(id));
    title.append(button);
    const image = offer.photo_token ? thumbnail(offer) : null;
    if (image) node.append(image);
    node.append(title, ...summary(offer));
    return { node, button, offer, thumbnail: image };
  }

  let displayedDetail;
  function select(id) {
    const row = rows.get(id);
    if (activeDetail === id && displayedDetail === row) return id == null ? heading : detailHeading;
    rows.get(activeDetail)?.button.removeAttribute("aria-current");
    releasePhoto?.();
    releasePhoto = undefined;
    activeDetail = id;
    displayedDetail = row;
    detail.hidden = id == null;
    if (id == null) {
      detailContent.replaceChildren();
      return heading;
    }
    detailHeading.textContent = row?.offer.title ?? "Пропозиція більше не актуальна";
    detailContent.replaceChildren(...(row ? summary(row.offer) : [paragraph("Поверніться до списку, щоб переглянути актуальні пропозиції.")]));
    if (row) {
      if (row.offer.photo_token) detailContent.prepend(photoControl(row.offer, row));
      const evidence = proof(row.offer);
      if (evidence) detailContent.append(evidence);
      row.button.setAttribute("aria-current", "true");
    }
    return detailHeading;
  }

  function focusTarget(id) {
    const row = rows.get(id);
    if (row && !row.node.hidden) return row.button;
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
      if (searched != null && rows.size) showSearchCount();
      else status.textContent = rows.size ? "Неактуальні пропозиції прибрано."
        : searched != null ? "Результати пошуку застаріли. Щоб оновити, надішліть запит ще раз."
          : cursor != null ? "На цій сторінці немає актуальних збігів. Перевірте далі в локальних пропозиціях."
            : "Поки немає актуальних пропозицій у вибраних магазинах.";
      if (activeDetail != null && !rows.has(activeDetail)) select(activeDetail);
    }
    if (Number.isFinite(next)) expirationTimer = setTimeout(expire, Math.max(1, next - now));
  }

  function clearPage() {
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
    if (searched == null) {
      selectedChains.clear();
      for (const store of data.stores) selectedChains.set(store.chain, store.chain_name);
    } else {
      searched.chains = new Set();
      for (const store of data.stores) {
        searched.chains.add(store.chain);
        selectedChains.set(store.chain, store.chain_name);
      }
    }
    replaceOptions(chain, selectedChains);
    replaceOptions(category, new Map(data.categories.map(value => [value, value])));
    filters.hidden = selectedChains.size === 0;
    describeFilters();
  }

  function hasFilters() {
    return Boolean(chain.value || category.value || deal || (searched != null && stock.value));
  }

  function describeFilters() {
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

  function describeStore(store) {
    if (store.status === "incomplete") return `${store.name} — пошук не завершено`;
    if (store.status === "error" || store.error) return `${store.name} — пошук недоступний або на паузі`;
    if (store.status === "empty") return `${store.name} — немає збігів`;
    return store.name;
  }

  function setSource(value) {
    searched = value;
    returnLocal.hidden = searched == null;
    stockField.hidden = searched == null;
    if (searched == null) stock.value = "";
    coverage.textContent = searched == null ? localCoverage
      : "Разовий пошук у вибраних магазинах · Не повний каталог · Акаунт не потрібен";
    list.setAttribute("aria-label", searched == null ? "Відомі пропозиції" : "Результати пошуку в мережах");
  }

  function update(data, append) {
    clockOffset = Date.parse(data.observed_at) - Date.now();
    const storeState = JSON.stringify(data.stores);
    const preservePages = paged && firstPage.context === data.filter_context &&
      firstPage.storeState === storeState && data.coverage === "known";
    const oldFirst = firstPage?.keys;
    const incoming = data.offers.map(key);
    if (!append) {
      if (!preservePages) {
        cursor = data.next_cursor;
        paged = false;
      }
      firstPage = { storeState, keys: new Set(incoming), context: data.filter_context };
      for (const [id, row] of rows) {
        if (firstPage.keys.has(id) || (preservePages && !oldFirst.has(id))) continue;
        if (row.node.contains(document.activeElement)) heading.focus();
        row.node.remove();
        rows.delete(id);
      }
    } else {
      paged = true;
      cursor = data.next_cursor;
    }
    let predecessor = null;
    for (const [index, offer] of data.offers.entries()) {
      const id = incoming[index];
      let row = rows.get(id);
      if (!row || JSON.stringify(row.offer) !== JSON.stringify(offer)) {
        const replacement = rowFor(id, offer);
        if (row) {
          const focused = row.button === document.activeElement;
          row.node.replaceWith(replacement.node);
          if (focused) replacement.button.focus({ preventScroll: true });
        }
        rows.set(id, replacement);
        row = replacement;
      }
      if (append) {
        if (!row.node.parentNode) list.append(row.node);
      } else {
        const before = predecessor ? predecessor.nextElementSibling : list.firstElementChild;
        if (before !== row.node) list.insertBefore(row.node, before);
        predecessor = row.node;
      }
    }
    if (stores.dataset.state !== storeState) {
      stores.dataset.state = storeState;
      stores.replaceChildren(...data.stores.map((store) => {
        const item = document.createElement("li");
        item.textContent = searched == null
          ? (store.error ? `${store.name} — дані недоступні` : store.name)
          : describeStore(store);
        return item;
      }));
    }
    showFacets(data);
    const partial = data.stores.some((store) => store.error || ["error", "incomplete"].includes(store.status));
    settings.hidden = searched == null ? data.coverage !== "no_stores" : data.stores.length !== 0;
    if (searched == null) {
      warning.textContent = partial ? "Частину вибраних магазинів не вдалося прочитати. Показуємо лише відомі пропозиції." : "";
      retry.textContent = "Оновити список";
      retry.hidden = data.coverage !== "no_offers";
      status.textContent = data.coverage === "no_stores"
        ? "Виберіть магазини у налаштуваннях Цінового радара в Home Assistant."
        : data.coverage === "no_offers"
          ? "Поки немає актуальних пропозицій у вибраних магазинах."
          : rows.size ? `Пропозицій у списку: ${rows.size}.` :
            cursor != null ? "На цій сторінці немає збігів. Перевірте далі в локальних пропозиціях." :
              "Серед відомих пропозицій немає збігів за фільтрами.";
    } else {
      warning.textContent = partial ? "Не всі магазини відповіли. Це не означає, що товарів там немає." : "";
      retry.textContent = "Повторити пошук";
      retryQuery = searched.query;
      retry.hidden = !partial;
      searched.partial = partial;
      searched.refreshToken = data.refresh_token;
      showSearchCount();
    }
    more.hidden = cursor == null;
    more.textContent = rows.size ? "Ще товари" : "Перевірити далі";
    expire();
    if (activeDetail != null) select(activeDetail);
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
    const controller = new AbortController();
    searchRequest = { controller, status: status.textContent };
    list.setAttribute("aria-busy", "true");
    more.disabled = true;
    status.textContent = `Шукаємо «${text}» у вибраних магазинах…`;
    try {
      const body = chain.value ? { query: text, chains: [chain.value] } : { query: text };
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
      update(data, false);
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
    setSource(null);
    filters.hidden = true;
    retryQuery = undefined;
    query.value = "";
    setEnabled(false);
  }

  async function load({ append = false, resetPage = false } = {}) {
    if (searchRequest || (append && (request || cursor == null))) return;
    const previousSearch = searched;
    const validateSearch = previousSearch != null;
    request?.abort();
    const controller = new AbortController();
    request = controller;
    if (!validateSearch) {
      if (resetPage) clearPage();
      list.setAttribute("aria-busy", "true");
      retry.hidden = true;
      more.disabled = true;
      if (!firstPage) status.textContent = "Завантажуємо локальні пропозиції…";
    }
    try {
      const url = new URL("products", document.baseURI);
      const options = { signal: controller.signal, cache: "no-store" };
      if (chain.value) url.searchParams.set("chain", chain.value);
      if (category.value) url.searchParams.set("category", category.value);
      if (deal) url.searchParams.set("deal", deal);
      if (append) url.searchParams.set("cursor", cursor);
      if (previousSearch?.refreshToken) {
        const result = await fetch(new URL("products/search/refresh", document.baseURI), {
          ...options, method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: previousSearch.refreshToken }),
        });
        if (request !== controller) return;
        if (result.ok) {
          const updated = await result.json();
          if (request !== controller) return;
          if (!updated.enabled) disable();
          else update(updated, false);
          return;
        }
        if (result.status !== 409 && result.status !== 404) throw new Error(result.status);
      }
      let response = await fetch(url, options);
      const reset = append && response.status === 409;
      if (reset) {
        url.searchParams.delete("cursor");
        response = await fetch(url, options);
      }
      if (!response.ok) throw new Error(response.status);
      const data = await response.json();
      if (request !== controller) return;
      if (!data.enabled) {
        disable();
        return;
      }
      setEnabled(true);
      if (validateSearch) {
        clear();
        setSource(null);
      }
      retryQuery = undefined;
      if (reset) paged = false;
      update(data, append && !reset);
      if (reset) status.textContent = "Вибір магазинів або налаштування змінилися. Показуємо поточний локальний список.";
      if (validateSearch) {
        status.textContent = "Попередній пошук більше не актуальний. Показуємо локальні пропозиції.";
        retryQuery = previousSearch.query;
        retry.textContent = "Повторити пошук";
        retry.hidden = query.value.trim() !== retryQuery;
      }
    } catch {
      if (request !== controller || controller.signal.aborted) return;
      if (validateSearch) {
        warning.textContent = "Не вдалося оновити оцінки й вибір магазинів. Показуємо попередні результати пошуку.";
        return;
      }
      retryQuery = undefined;
      retry.textContent = "Спробувати ще раз";
      retry.hidden = false;
      status.textContent = rows.size
        ? "Не вдалося оновити пропозиції. Показуємо раніше завантажені актуальні дані."
        : "Не вдалося завантажити локальні пропозиції.";
    } finally {
      if (request === controller) {
        request = undefined;
        list.removeAttribute("aria-busy");
        more.disabled = false;
      }
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    void search(query.value);
  });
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

  for (const select of [chain, category, stock]) select.addEventListener("change", changeFilters);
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
  byId("product-back").addEventListener("click", closeDetail);

  return {
    select, focusTarget, load,
    leave() {
      cancelSearch();
      request?.abort();
      request = undefined;
      list.removeAttribute("aria-busy");
      more.disabled = false;
      select(null);
    },
  };
}
