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
  const detail = byId("product-details");
  const detailHeading = byId("product-detail-heading");
  const detailContent = byId("product-detail-content");
  const currency = new Intl.NumberFormat("uk-UA", { style: "currency", currency: "UAH" });
  const quantity = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 3 });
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
    return contents;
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
    if (row?.offer.photo_token) detailContent.prepend(photoControl(row.offer, row));
    row?.button.setAttribute("aria-current", "true");
    return detailHeading;
  }

  function focusTarget(id) {
    const row = rows.get(id);
    if (row) return row.button;
    status.textContent = "Попередня пропозиція більше не актуальна.";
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
      status.textContent = rows.size ? "Неактуальні пропозиції прибрано."
        : searched != null ? "Результати пошуку застаріли. Щоб оновити, надішліть запит ще раз."
          : "Поки немає актуальних пропозицій у вибраних магазинах.";
      if (activeDetail != null && !rows.has(activeDetail)) select(activeDetail);
    }
    if (Number.isFinite(next)) expirationTimer = setTimeout(expire, Math.max(1, next - now));
  }

  function clear() {
    rows.clear();
    list.replaceChildren();
    stores.replaceChildren();
    delete stores.dataset.state;
    status.textContent = "";
    warning.textContent = "";
    settings.hidden = true;
    retry.hidden = true;
    more.hidden = true;
    firstPage = undefined;
    paged = false;
    cursor = null;
    clearTimeout(expirationTimer);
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
    coverage.textContent = searched == null ? localCoverage
      : "Разовий пошук у вибраних магазинах · Не повний каталог · Акаунт не потрібен";
    list.setAttribute("aria-label", searched == null ? "Відомі пропозиції" : "Результати пошуку в мережах");
  }

  function update(data, append) {
    clockOffset = Date.parse(data.observed_at) - Date.now();
    const storeState = JSON.stringify(data.stores);
    const preservePages = paged && firstPage?.storeState === storeState && data.coverage === "known";
    const oldFirst = firstPage?.keys;
    const incoming = data.offers.map(key);
    if (!append) {
      if (!preservePages) {
        cursor = data.next_cursor;
        paged = false;
      }
      firstPage = { storeState, keys: new Set(incoming) };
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
          : `Пропозицій у списку: ${rows.size}.`;
    } else {
      warning.textContent = partial ? "Не всі магазини відповіли. Це не означає, що товарів там немає." : "";
      retry.textContent = "Повторити пошук";
      retryQuery = searched.query;
      retry.hidden = !partial;
      status.textContent = `«${searched.query}»: ` + (rows.size ? `знайдено пропозицій: ${rows.size}.`
        : data.stores.length === 0 ? "немає вибраних магазинів для пошуку."
          : partial ? "серед отриманих відповідей немає збігів." : "немає збігів.");
    }
    more.hidden = cursor == null;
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
      const response = await fetch(new URL("products/search", document.baseURI), {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ query: text }),
        signal: controller.signal, cache: "no-store",
      });
      if (searchRequest?.controller !== controller) return;
      if (!response.ok) {
        if (response.status === 409) {
          clear();
          setSource({ query: text, stores: null });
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
      setSource({ query: text, stores: storeKeys(data.stores) });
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

  function storeKeys(value) {
    return JSON.stringify(value.map(store => [store.chain, store.store_id]).sort());
  }

  function disable() {
    clear();
    setSource(null);
    retryQuery = undefined;
    query.value = "";
    setEnabled(false);
  }

  async function load({ append = false } = {}) {
    if (searchRequest || (append && (request || cursor == null))) return;
    const validateSearch = searched != null;
    request?.abort();
    const controller = new AbortController();
    request = controller;
    if (!validateSearch) {
      list.setAttribute("aria-busy", "true");
      retry.hidden = true;
      more.disabled = true;
      if (!firstPage) status.textContent = "Завантажуємо локальні пропозиції…";
    }
    try {
      const url = new URL("products", document.baseURI);
      const options = { signal: controller.signal, cache: "no-store" };
      if (append) url.searchParams.set("cursor", cursor);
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
      if (validateSearch && searched.stores === storeKeys(data.stores)) return;
      if (validateSearch) {
        clear();
        setSource(null);
      }
      retryQuery = undefined;
      if (reset) paged = false;
      update(data, append && !reset);
      if (reset || validateSearch) status.textContent = "Вибрані магазини змінилися. Показуємо поточний локальний список.";
    } catch {
      if (request !== controller || controller.signal.aborted) return;
      if (validateSearch) {
        warning.textContent = "Не вдалося перевірити поточний вибір магазинів. Показуємо попередні результати пошуку.";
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
