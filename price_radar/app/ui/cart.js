"use strict";

function createCartView({ disable, onRevision, findProduct, returnToCart }) {
  const byId = id => document.getElementById(id);
  const heading = byId("cart-heading");
  const list = byId("cart-lines");
  const tab = byId("show-cart");
  const count = byId("cart-count");
  const status = byId("cart-status");
  const refresh = byId("cart-refresh");
  const calculate = byId("cart-calculate");
  const retry = byId("cart-retry-change");
  const empty = byId("cart-empty");
  const removedDraft = byId("cart-removed-draft");
  const needForm = byId("cart-need-form");
  const needQuery = byId("cart-need-query");
  const needQuantity = byId("cart-need-quantity");
  const needUnit = byId("cart-need-unit");
  const online = createOnlineBasket({ scope: "cart", onStale: load });
  byId("cart-online").append(online.node);
  const rows = new Map();
  const detached = new Map();
  const matches = new Map();
  let matching;
  const units = { piece: "шт.", pack: "уп.", pcs: "шт.", g: "г", kg: "кг", ml: "мл", l: "л" };
  const saleUnits = { piece: "piece", packaged: "pack", weighted: "kg" };
  let revision;
  let reading;
  let readAbort;
  let writing = false;
  let uncertain;

  function element(tag, text = "") {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  }

  function button(text, className, type = "button") {
    const node = element("button", text);
    node.type = type;
    node.className = className;
    return node;
  }

  function quantityField(unit) {
    const input = document.createElement("input");
    input.type = "text";
    input.inputMode = unit === "piece" || unit === "pack" ? "numeric" : "decimal";
    input.maxLength = 64;
    input.required = true;
    return input;
  }

  function quantityOf(input, output) {
    const amount = input.value.trim().replace(",", ".");
    const integer = input.inputMode === "numeric";
    const format = integer ? /^\d+$/ : /^\d+(?:\.\d+)?$/;
    if (amount.length <= input.maxLength && format.test(amount) && /[1-9]/.test(amount)) {
      input.removeAttribute("aria-invalid");
      return amount;
    }
    output.textContent = integer ? "Введіть додатну цілу кількість." : "Введіть додатну кількість.";
    input.setAttribute("aria-invalid", "true");
    input.focus();
  }

  function namedField(input, name) {
    const label = element("label", name);
    label.append(input);
    return label;
  }

  function newRow(line) {
    const node = element("li");
    node.className = "cart-row";
    node.dataset.lineId = line.id;
    const title = element("h3");
    const summary = element("p");
    const coverage = element("p");
    const input = quantityField(line.unit);
    input.className = "cart-quantity";
    const update = button("Зберегти кількість", "cart-update", "submit");
    const remove = button("Вилучити", "cart-remove");
    input.setAttribute("aria-label", `Кількість: ${line.title}`);
    update.setAttribute("aria-label", `Зберегти кількість: ${line.title}`);
    remove.setAttribute("aria-label", `Вилучити: ${line.title}`);
    const form = element("form");
    form.className = "cart-fields";
    form.autocomplete = "off";
    form.append(namedField(input, "Кількість"), update, remove);
    node.append(title, summary, coverage, form);
    const row = { node, title, summary, coverage, input, dirty: false };
    if (line.kind === "need") {
      const match = button("Зіставити в Товарах", "cart-match");
      const clearMatch = button("Скасувати зіставлення", "cart-match-clear");
      clearMatch.hidden = true;
      const matched = element("p");
      row.match = match;
      row.clearMatch = clearMatch;
      row.matched = matched;
      match.addEventListener("click", () => {
        matching = { id: line.id, title: row.title.textContent, revision };
        findProduct();
      });
      clearMatch.addEventListener("click", () => {
        matches.delete(line.id);
        updateMatches();
        match.focus();
      });
      match.setAttribute("aria-label", `Зіставити в Товарах: ${line.title}`);
      node.append(matched, match, clearMatch);
    }
    input.addEventListener("input", () => { row.dirty = input.value !== input.defaultValue; });
    form.addEventListener("submit", event => {
      event.preventDefault();
      const quantity = quantityOf(input, status);
      if (quantity == null) return;
      const entered = input.value;
      void mutate({ action: "update", line_id: line.id, quantity }, update, status, "Кількість збережено.", () => {
        if (input.value === entered) {
          input.value = input.defaultValue;
          row.dirty = false;
        }
      });
    });
    remove.addEventListener("click", () => {
      void mutate({ action: "remove", line_id: line.id }, remove, status, "Рядок вилучено.", () => {
        detached.delete(line.id);
        showDetached();
      });
    });
    return row;
  }

  function showDetached() {
    removedDraft.hidden = detached.size === 0;
    removedDraft.textContent = detached.size ? "Рядки вже вилучено. Незбережена кількість: " +
      Array.from(detached.values(), ({ title, amount }) => `${title} — ${amount}`).join("; ") : "";
  }

  function updateMatches() {
    for (const [id, row] of rows) {
      if (!row.match) continue;
      const selection = matches.get(id);
      row.matched.textContent = selection ? `Для розрахунку: ${selection.title}` : "Для розрахунку оберіть точний товар для цієї потреби.";
      row.clearMatch.hidden = !selection;
    }
    online.setMatches([...matches.values()].map(({ item_id, product }) => ({ item_id, product })));
  }

  function show(draft) {
    if (revision != null && draft.cart_revision < revision) return;
    const changed = revision !== draft.cart_revision;
    revision = draft.cart_revision;
    if (changed) {
      matching = undefined;
      matches.clear();
    }
    calculate.disabled = draft.lines.length === 0;
    count.textContent = draft.lines.length;
    count.hidden = false;
    tab.setAttribute("aria-label", `Кошик · рядків: ${draft.lines.length}`);
    const current = new Set();
    for (const line of draft.lines) {
      current.add(line.id);
      let row = rows.get(line.id);
      if (!row) {
        row = newRow(line);
        rows.set(line.id, row);
        const draft = detached.get(line.id);
        row.dirty = draft != null;
        row.input.value = draft?.amount ?? line.quantity;
        detached.delete(line.id);
        list.append(row.node);
      } else if (!row.dirty) {
        row.input.value = line.quantity;
      }
      row.input.defaultValue = line.quantity;
      row.title.textContent = line.title;
      row.summary.textContent = [line.kind === "sku" ? `Магазин: ${line.store_id}` : "Потреба",
        `${line.quantity} ${units[line.unit] ?? line.unit}`].join(" · ");
      row.coverage.hidden = line.kind !== "sku" || line.available;
      row.coverage.textContent = row.coverage.hidden ? "" : "Намір покупки. Актуальна пропозиція не підтверджена.";
    }
    for (const [id, row] of rows) {
      if (current.has(id)) continue;
      if (row.dirty) {
        detached.set(id, { title: row.title.textContent, amount: row.input.value });
      }
      const focused = row.node.contains(document.activeElement);
      const next = row.node.nextElementSibling?.querySelector(".cart-quantity");
      row.node.remove();
      rows.delete(id);
      if (focused) (next ?? heading).focus();
    }
    showDetached();
    empty.hidden = draft.lines.length !== 0;
    online.update(revision, draft.lines);
    if (changed) {
      updateMatches();
      onRevision(revision);
    }
  }

  function load() {
    if (!reading && !writing) {
      readAbort = new AbortController();
      reading = read(readAbort.signal);
    }
    return reading;
  }

  async function read(signal) {
    const first = revision == null;
    if (first && !uncertain) status.textContent = "Завантажуємо кошик…";
    list.setAttribute("aria-busy", "true");
    try {
      const response = await fetch("products/cart", { cache: "no-store", signal });
      if (signal.aborted) return;
      if (response.status === 403) return disable();
      if (!response.ok) throw new Error("cart read");
      const draft = await response.json();
      if (signal.aborted) return;
      show(draft);
      if (document.activeElement === refresh) heading.focus();
      refresh.hidden = true;
      if (!writing && !uncertain && (first || status.textContent === "Не вдалося оновити кошик.")) status.textContent = "";
    } catch {
      if (signal.aborted) return;
      if (!writing && !uncertain) status.textContent = "Не вдалося оновити кошик.";
      refresh.hidden = false;
    } finally {
      readAbort = undefined;
      reading = undefined;
      list.removeAttribute("aria-busy");
    }
  }

  function mutationId() {
    // getRandomValues works even when HA uses plain HTTP on the local network.
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  function announce(output, message) {
    status.textContent = message;
    if (output !== status && output.isConnected) output.textContent = message;
  }

  async function send(attempt, control, output) {
    control.setAttribute("aria-disabled", "true");
    announce(output, "Зберігаємо кошик…");
    try {
      // Наявність може змінитися без нової ревізії: пізній GET не має перекрити POST.
      readAbort?.abort();
      const response = await fetch("products/cart", { method: "POST", cache: "no-store",
        headers: { "Content-Type": "application/json" }, body: attempt.body });
      if (response.status >= 500) throw new Error("cart write");
      const conflict = response.status === 409;
      if (response.ok || conflict) {
        const draft = await response.json();
        show(draft);
        if (!conflict) attempt.done();
      }
      uncertain = undefined;
      if (response.status === 403) disable();
      else if (conflict) announce(output, "Кошик змінився в іншій вкладці. Перевірте нові рядки й повторіть дію.");
      else if (!response.ok) announce(output, attempt.sku ? "Не вдалося підтвердити товар або кількість. Перевірте пропозицію."
        : "Не вдалося зберегти зміну. Перевірте дані.");
      else announce(output, attempt.success);
      if (document.activeElement === retry) heading.focus();
    } catch {
      uncertain = attempt;
      announce(output, "Не вдалося підтвердити зміну. Повторіть ту саму дію, щоб не додати рядок двічі.");
    } finally {
      writing = false;
      retry.hidden = !uncertain;
      control.removeAttribute("aria-disabled");
    }
  }

  async function mutate(change, control, output, success, done) {
    if (writing) return;
    if (revision == null) {
      await load();
      if (revision == null) return announce(output, "Не вдалося прочитати кошик. Спробуйте ще раз.");
      if (writing) return;
    }
    const key = JSON.stringify(change);
    if (uncertain && uncertain.key !== key) {
      return announce(output, "Спочатку повторіть непідтверджену дію у кошику.");
    }
    writing = true;
    await send(uncertain ?? { key, body: JSON.stringify({ mutation_id: mutationId(), expected_revision: revision, ...change }),
      sku: change.kind === "sku", success, done }, control, output);
  }

  needForm.addEventListener("submit", event => {
    event.preventDefault();
    const query = needQuery.value.trim();
    if (!query) {
      status.textContent = "Введіть назву потреби.";
      needQuery.focus();
      return;
    }
    const quantity = quantityOf(needQuantity, status);
    if (quantity == null) return;
    const entered = needQuantity.value;
    const unit = needUnit.value;
    void mutate({ action: "add", kind: "need", query, quantity, unit }, byId("cart-add-need"), status, "Потребу додано.", () => {
      if (needQuery.value.trim() === query && needQuantity.value === entered && needUnit.value === unit) needForm.reset();
    });
  });
  refresh.addEventListener("click", load);
  retry.addEventListener("click", () => {
    if (!uncertain || writing) return;
    writing = true;
    void send(uncertain, retry, status);
  });

  function productControl(offer, searchToken, draft) {
    const group = element("div");
    const unit = saleUnits[offer.sale_kind];
    if (!unit || !["in_stock", "running_out"].includes(offer.stock)) {
      group.textContent = "Для кошика потрібні підтверджена наявність та одиниця продажу.";
      return group;
    }
    if (matching) {
      const choice = matching;
      const match = button(`Підтвердити збіг для «${choice.title}»`, "cart-match-confirm");
      const cancel = button("Повернутися без зіставлення", "cart-match-cancel");
      match.id = "cart-match-confirm";
      group.append(element("p", "Підтвердьте, що це саме потрібна модель, варіант і фасування."), match, cancel);
      match.addEventListener("click", () => {
        if (matching === choice && revision === choice.revision) {
          matches.set(choice.id, { item_id: choice.id, title: offer.title,
            product: { chain: offer.chain, store_id: offer.store_id, product_key: offer.product_key, search_token: searchToken } });
          updateMatches();
        }
        matching = undefined;
        online.node.open = true;
        returnToCart();
      });
      cancel.addEventListener("click", () => { matching = undefined; returnToCart(); });
    }
    const form = element("form");
    form.className = "cart-fields";
    form.autocomplete = "off";
    const input = quantityField(unit);
    input.id = "cart-product-quantity";
    draft.input = input;
    if (draft.unit === unit) input.value = draft.value;
    input.addEventListener("input", () => {
      draft.unit = unit;
      draft.value = input.value;
    });
    const add = button("Додати до кошика", "cart-add", "submit");
    add.id = "cart-add-product";
    const feedback = element("p");
    feedback.setAttribute("role", "status");
    if (draft.value && draft.unit !== unit) {
      feedback.textContent = `Одиниця продажу змінилася. Попередній ввід: ${draft.value} ${units[draft.unit]}.`;
    }
    form.append(namedField(input, `Кількість для кошика (${units[unit]})`), add);
    group.append(form, feedback);
    form.addEventListener("submit", event => {
      event.preventDefault();
      const quantity = quantityOf(input, feedback);
      if (quantity == null) return;
      const entered = input.value;
      void mutate({ action: "add", kind: "sku", chain: offer.chain, store_id: offer.store_id,
        product_key: offer.product_key, quantity, unit, search_token: searchToken }, add, feedback, "Товар додано до кошика.", () => {
        if (draft.unit === unit && draft.value === entered) {
          draft.value = "";
          if (draft.input.value === entered) draft.input.value = "";
        }
      });
    });
    return group;
  }

  document.addEventListener("catalog-scope-changed", () => { matches.clear(); updateMatches(); online.clearOnline(); });
  return { load, productControl, leaveMatching() { matching = undefined; }, get revision() { return revision; } };
}
