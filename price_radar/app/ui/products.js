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
  };
  const rows = new Map();
  let request;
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

  function rowFor(id, offer) {
    const node = document.createElement("li");
    const title = document.createElement("h3");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = offer.title;
    button.addEventListener("click", () => openDetail(id));
    title.append(button);
    node.append(title, ...summary(offer));
    return { node, button, offer };
  }

  function select(id) {
    rows.get(activeDetail)?.button.removeAttribute("aria-current");
    activeDetail = id;
    detail.hidden = id == null;
    if (id == null) return heading;
    const row = rows.get(id);
    detailHeading.textContent = row?.offer.title ?? "Пропозиція більше не актуальна";
    detailContent.replaceChildren(...(row ? summary(row.offer) : [paragraph("Поверніться до списку, щоб переглянути актуальні пропозиції.")]));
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
      status.textContent = rows.size ? "Неактуальні пропозиції прибрано." : "Поки немає актуальних пропозицій у вибраних магазинах.";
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
        item.textContent = store.error ? `${store.name} — дані недоступні` : store.name;
        return item;
      }));
    }
    const partial = data.stores.some((store) => store.error);
    warning.textContent = partial ? "Частину вибраних магазинів не вдалося прочитати. Показуємо лише відомі пропозиції." : "";
    settings.hidden = data.coverage !== "no_stores";
    retry.textContent = "Оновити список";
    retry.hidden = data.coverage !== "no_offers";
    status.textContent = data.coverage === "no_stores"
      ? "Виберіть магазини у налаштуваннях Цінового радара в Home Assistant."
      : data.coverage === "no_offers"
        ? "Поки немає актуальних пропозицій у вибраних магазинах."
        : `Пропозицій у списку: ${rows.size}.`;
    more.hidden = cursor == null;
    expire();
    if (activeDetail != null) select(activeDetail);
  }

  async function load({ append = false } = {}) {
    if (append && (request || cursor == null)) return;
    request?.abort();
    const controller = new AbortController();
    request = controller;
    list.setAttribute("aria-busy", "true");
    retry.hidden = true;
    more.disabled = true;
    if (!firstPage) status.textContent = "Завантажуємо локальні пропозиції…";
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
      setEnabled(data.enabled);
      if (!data.enabled) {
        clear();
        return;
      }
      if (reset) paged = false;
      update(data, append && !reset);
      if (reset) status.textContent = "Список змінився. Показуємо його з початку.";
    } catch {
      if (request !== controller || controller.signal.aborted) return;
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

  retry.addEventListener("click", () => load());
  more.addEventListener("click", () => load({ append: true }));
  byId("product-back").addEventListener("click", closeDetail);

  return {
    select, focusTarget, load,
    leave() {
      request?.abort();
      request = undefined;
      list.removeAttribute("aria-busy");
      more.disabled = false;
      select(null);
    },
  };
}
