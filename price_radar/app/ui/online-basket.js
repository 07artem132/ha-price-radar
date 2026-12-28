"use strict";

function onlineOfferLink(url, text) {
  const link = document.createElement("a");
  if (typeof url === "string" && url.startsWith("https://")) {
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = text;
  } else link.textContent = "Публічне посилання не підтверджено.";
  return link;
}

function onlineSellerLabel(source, sellerId) {
  return source === "rozetka" ? sellerId.replace(/^shop:([a-z0-9]+(?:[-_][a-z0-9]+)*)$/, "$1") : sellerId;
}

function createOnlineBasket({ scope, item, unit, title: productTitle, onStale }) {
  const modes = { local: "Поруч", online: "Онлайн", mixed: "Разом" };
  const units = { piece: "шт.", kg: "кг", l: "л" };
  const sources = { maudau: "MAUDAU", prom: "Prom", epicentr_online: "Епіцентр онлайн", rozetka: "Rozetka" };
  const currency = new Intl.NumberFormat("uk-UA", { style: "currency", currency: "UAH" });
  // Старі WebView знають лише сумісний IANA-псевдонім київського часу.
  const time = new Intl.DateTimeFormat("uk-UA", { dateStyle: "short", timeStyle: "short", timeZone: "Europe/Kiev" });
  const money = cents => currency.format(Number(cents) / 100);
  const stamp = value => time.format(new Date(value));
  let context, pending, expiration, catalogueRequest, catalogueCursor;
  let localMatches = [];
  const onlineMatches = new Map();
  const quotes = new Map();
  const catalogue = new Map();
  function element(tag, text = "") {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  }
  function field(name, text, type, { options, maxlength, inputmode, value, id = `${scope}-online-${name}` } = {}) {
    const label = element("label", text);
    const input = element(options ? "select" : "input");
    input.name = name;
    input.id = id;
    if (options) for (const [key, title] of Object.entries(options)) input.add(new Option(title, key));
    else {
      input.type = type;
      if (maxlength) input.maxLength = maxlength;
      if (inputmode) input.inputMode = inputmode;
      if (value) input.value = value;
    }
    label.append(input);
    return label;
  }
  function button(text, id) {
    const control = element("button", text);
    if (id) control.id = id;
    control.type = "submit";
    return control;
  }
  const node = element("details");
  node.id = `${scope}-online-comparison`;
  node.className = "online-panel";
  const body = element("div");
  const form = element("form");
  form.className = "cart-fields";
  form.autocomplete = "off";
  if (item) {
    form.append(field("quantity", `Кількість (${unit})`, "text", { maxlength: 64, inputmode: unit === "кг" ? "decimal" : "numeric", value: "1" }));
    form.elements.quantity.required = true;
  }
  form.append(
    field("destination", "Населений пункт (без адреси)", "text", { maxlength: 100 }),
    field("method", "Спосіб отримання", null, { options: { "": "Не вибрано", branch: "Відділення", locker: "Поштомат", courier: "Кур’єр", pickup: "Самовивіз" } }),
    field("payment", "Спосіб оплати", null, { options: { "": "Не вибрано", prepaid: "Передплата", cod: "Післяплата" } }),
    field("receive_by", "Отримати до (місцевий час)", "datetime-local"),
  );
  const run = button("Порівняти повну вартість", `${scope}-online-submit`);
  run.disabled = !item;
  form.append(run);
  const status = element("p");
  status.id = `${scope}-online-status`;
  status.setAttribute("role", "status");
  const result = element("div");
  result.id = `${scope}-online-result`;
  const picker = element("details");
  picker.className = "online-panel";
  picker.id = `${scope}-online-picker`;
  picker.hidden = !item;
  const matchForm = element("form");
  matchForm.className = "cart-fields";
  matchForm.autocomplete = "off";
  const matchStatus = element("p");
  matchStatus.setAttribute("role", "status");
  const matchList = element("ul");
  matchList.className = "online-list";
  const matchFields = element("fieldset");
  matchFields.disabled = true;
  const line = field("line", "Позиція", null, { options: { "": "Виберіть позицію" } });
  const listing = field("listing", "Онлайн-пропозиція", null, { options: { "": "Виберіть пропозицію" } });
  const evidence = element("p");
  const verified = field("verified", "В оголошенні звірено: новий товар, повний комплект", "checkbox");
  const stock = field("stock", "Підтверджений залишок, продажних одиниць", "text", { inputmode: "decimal", maxlength: 20 });
  const until = field("valid_until", "Підтвердження діє до (місцевий час)", "datetime-local");
  const addMatch = button("Підтвердити точний збіг", `${scope}-online-match`);
  const reloadCatalogue = element("button", "Оновити пропозиції");
  const moreCatalogue = element("button", "Показати ще пропозиції");
  reloadCatalogue.type = moreCatalogue.type = "button";
  moreCatalogue.hidden = true;
  matchFields.className = "cart-fields";
  matchFields.append(element("legend", "Зіставлення пропозиції"), line, listing, evidence, verified, stock, until, addMatch);
  matchForm.append(matchFields);
  const pickerBody = element("div");
  pickerBody.append(element("p", "Вибирайте лише ту саму модель, варіант і фасування. Стан, комплект і залишок можна підтвердити вручну лише якщо їх звірено у продавця."),
    reloadCatalogue, moreCatalogue, matchStatus, matchForm, matchList);
  picker.append(element("summary", "Зіставити точну онлайн-пропозицію"), pickerBody);
  const summary = element("summary", "Поруч чи онлайн: повна вартість");
  node.append(summary, body);
  body.append(element("p", item ? "Ті самі кількість і товар у всіх варіантах."
    : "Розрахунок за збереженими рядками локального кошика. Спочатку збережіть потрібні кількості."),
    element("p", "Для перевірки доставки вкажіть населений пункт, отримання й оплату. Це розрахунок, а не замовлення."), picker, form, status, result);
  if (!item) status.textContent = "Додайте позиції до локального кошика.";

  function invalidate(message = "") {
    pending?.abort();
    pending = undefined;
    clearTimeout(expiration);
    result.removeAttribute("aria-busy");
    result.replaceChildren();
    status.textContent = message;
  }

  function resetMatchEvidence() {
    const fields = matchForm.elements;
    fields.verified.checked = false;
    fields.stock.value = fields.valid_until.value = "";
  }

  function renderMatchForm() {
    const fields = matchForm.elements;
    const offer = catalogue.get(fields.listing.value);
    evidence.replaceChildren();
    if (offer) {
      const condition = offer.condition === "new" ? "новий" : "стан невідомий";
      const complete = offer.complete === true ? "повний комплект" : "комплект невідомий";
      const available = offer.stock_qty == null ? "залишок невідомий" : `залишок: ${offer.stock_qty}`;
      const packing = offer.package_count == null ? "" : `упаковка: ${offer.package_count}`;
      evidence.append([condition, complete, available, packing].filter(Boolean).join(" · "), " ",
        onlineOfferLink(offer.url, "Звірити умови продавця (нова вкладка)"));
    }
    fields.verified.disabled = !offer;
    const evidenceRequired = fields.verified.checked && Boolean(offer);
    fields.stock.disabled = fields.valid_until.disabled = !evidenceRequired;
    fields.stock.required = fields.valid_until.required = evidenceRequired;
    addMatch.disabled = !offer || !fields.line.value;
  }

  function renderMatches() {
    matchList.replaceChildren(...Array.from(onlineMatches, ([id, { data, name }]) => {
      const row = element("li");
      const remove = element("button", "Вилучити зіставлення");
      remove.type = "button";
      remove.setAttribute("aria-label", `Вилучити зіставлення: ${name}`);
      remove.addEventListener("click", () => {
        onlineMatches.delete(id);
        renderMatches();
        matchForm.elements.listing.focus();
        invalidateChange();
      });
      const note = data.new ? " · Стан, комплект і залишок ввів користувач." : "";
      row.append(element("p", name + note), remove);
      return row;
    }));
  }

  async function loadCatalogue(after) {
    catalogueRequest?.abort();
    const current = catalogueRequest = new AbortController();
    const endpoint = new URL("products/catalog/online", document.baseURI);
    if (after) endpoint.searchParams.set("after", after);
    else {
      catalogue.clear();
      catalogueCursor = null;
      resetMatchEvidence();
      renderMatchForm();
    }
    const fields = matchForm.elements;
    reloadCatalogue.disabled = moreCatalogue.disabled = true;
    matchFields.disabled = true;
    matchStatus.textContent = "Завантажуємо актуальні пропозиції…";
    try {
      const response = await fetch(endpoint, { cache: "no-store", signal: current.signal });
      if (!response.ok) throw new Error();
      const { offers, next } = await response.json();
      if (current.signal.aborted) return;
      for (const offer of offers) {
        if (offer.available && offer.state === "fresh" && offer.condition !== "used" && offer.complete !== false) {
          catalogue.set(offer.product_key, offer);
        }
      }
      const previous = fields.listing.value;
      fields.listing.replaceChildren(new Option("Виберіть пропозицію", ""), ...Array.from(catalogue.values(), offer =>
        new Option(`${offer.title} · ${sources[offer.source]} · ${onlineSellerLabel(offer.source, offer.seller_id)}`, offer.product_key)));
      if (catalogue.has(previous)) fields.listing.value = previous;
      catalogueCursor = next;
      matchStatus.textContent = catalogue.size ? "" : "У цій частині вибірки немає актуальних пропозицій для зіставлення.";
      renderMatchForm();
    } catch {
      if (!current.signal.aborted) matchStatus.textContent = "Не вдалося завантажити пропозиції. Оновіть список.";
    } finally {
      if (catalogueRequest === current) {
        catalogueRequest = undefined;
        matchFields.disabled = !catalogue.size;
        reloadCatalogue.disabled = moreCatalogue.disabled = false;
        moreCatalogue.hidden = !catalogueCursor;
      }
    }
  }

  picker.addEventListener("toggle", () => {
    if (picker.open && !catalogue.size) void loadCatalogue();
  });
  reloadCatalogue.addEventListener("click", () => void loadCatalogue());
  moreCatalogue.addEventListener("click", () => void loadCatalogue(catalogueCursor));
  matchForm.addEventListener("change", event => {
    if (["listing", "line"].includes(event.target.name)) resetMatchEvidence();
    renderMatchForm();
  });
  matchForm.addEventListener("submit", event => {
    event.preventDefault();
    const fields = matchForm.elements;
    const offer = catalogue.get(fields.listing.value);
    if (!offer || !fields.line.value) return;
    const data = { item_id: fields.line.value, product_key: offer.product_key, observed_at: offer.observed_at };
    if (fields.verified.checked) {
      const quantity = fields.stock.value.trim().replace(",", ".");
      if (!/^\d{1,12}(?:\.\d{1,6})?$/.test(quantity) || !/[1-9]/.test(quantity)) {
        matchStatus.textContent = "Введіть підтверджений додатний залишок.";
        fields.stock.focus();
        return;
      }
      const validUntil = new Date(fields.valid_until.value);
      if (validUntil > new Date(offer.expires_at)) {
        matchStatus.textContent = "Підтвердження не може діяти довше за спостереження пропозиції.";
        fields.valid_until.focus();
        return;
      }
      Object.assign(data, { stock_qty: quantity, new: true, complete: true, valid_until: validUntil.toISOString() });
    }
    const id = JSON.stringify([data.item_id, data.product_key]);
    const name = `${fields.line.selectedOptions[0].textContent} — ${offer.title} · ${onlineSellerLabel(offer.source, offer.seller_id)}`;
    onlineMatches.set(id, { data, name });
    resetMatchEvidence();
    matchStatus.textContent = "Зіставлення діє тільки для цього розрахунку.";
    renderMatches();
    renderMatchForm();
    invalidateChange();
  });
  if (item) {
    matchForm.elements.line.replaceChildren(new Option(productTitle, "product"));
    line.hidden = true;
  }

  function payload() {
    const values = form.elements;
    const checkout = {
      destination: values.destination.value.trim(), method: values.method.value, payment: values.payment.value,
    };
    if (Object.values(checkout).some(Boolean) && !Object.values(checkout).every(Boolean)) {
      status.textContent = "Для перевірки доставки заповніть усі три поля отримання й оплати або залиште їх порожніми.";
      return;
    }
    const receiveBy = values.receive_by.value;
    let target = context;
    if (item) {
      const quantity = values.quantity.value.trim().replace(",", ".");
      const format = unit === "кг" ? /^\d{1,12}(?:\.\d{1,6})?$/ : /^\d{1,12}$/;
      if (!format.test(quantity) || !/[1-9]/.test(quantity)) {
        status.textContent = unit === "кг" ? "Введіть додатну кількість." : "Введіть додатну цілу кількість.";
        values.quantity.focus();
        return;
      }
      target = { product: item, quantity };
    }
    if (!target) return;
    return { ...target, checkout: checkout.destination ? checkout : null, receive_by: receiveBy ? new Date(receiveBy).toISOString() : null,
      ...(localMatches.length ? { matches: localMatches } : {}),
      ...(onlineMatches.size ? { online_matches: Array.from(onlineMatches.values(), ({ data }) => data) } : {}),
      ...(quotes.size ? { checkout_quotes: [...quotes.values()] } : {}),
    };
  }

  function breakdown(option, names, manualValidUntil, showSavings = true) {
    const content = element("div");
    const metric = (label, cents, fallback = "Не підтверджено") => element("p", `${label}: ${cents == null ? fallback : money(cents)}`);
    const name = id => names[id] ?? id;
    const quantity = line => `${line.quantity} ${units[line.unit]}`;
    content.append(metric(option.estimated ? "Повна сума (оцінка)" : "Повна сума", option.total_cents),
      metric("Товари", option.item_cents));
    const pickup = option.orders.reduce((sum, order) => sum + (order.pickup_cents ?? 0), 0);
    const travel = option.orders.reduce((sum, order) => sum + order.travel_cents, 0);
    content.append(metric(option.unknown_fees ? "Підтверджена частина комісій" : "Обов’язкові комісії", option.known_fee_cents - pickup - travel));
    if (option.unknown_fees) content.append(element("p", "Не всі обов’язкові платежі підтверджено."));
    if (option.orders.some(order => order.channel === "local")) {
      content.append(metric("Місцева видача", option.orders.some(order => order.pickup_cents == null) ? null : pickup));
    }
    if (travel) content.append(metric("Додаткова дорога", travel));
    if (option.orders.some(order => order.channel === "online")) {
      if (option.unknown_deliveries) {
        content.append(element("p", `Непідтверджених доставок: ${option.unknown_deliveries}.`));
        if (option.orders.some(order => order.shipments.some(shipment => shipment.delivery_cents != null))) {
          content.append(metric("Підтверджена частина доставки", option.known_delivery_cents));
        }
      } else content.append(metric("Доставка", option.known_delivery_cents));
    }
    if (option.estimated) content.append(metric("Ручна оцінка невідомих доставок", option.manual_delivery_cents));
    content.append(element("p", option.receives_at ? `Отримання до: ${stamp(option.receives_at)} (Київ)` : "Строк отримання не підтверджено."));
    const savings = option.savings_vs_local_cents;
    if (showSavings && savings != null && option.orders.some(order => order.channel === "online")) {
      const label = option.estimated ? "Орієнтовно" : "Порівняно з покупкою поруч";
      content.append(element("p", savings === 0 ? `${label}: рівність.` : `${label}: ${money(Math.abs(savings))} ${savings > 0 ? "дешевше" : "дорожче"}.`));
    }
    if (option.total_per_unit_cents != null) content.append(metric("Повна сума за одиницю", option.total_per_unit_cents));
    if (option.excess.length) {
      content.append(element("p", `Надлишок (не додано): ${option.excess.map(line => `${name(line.item_id)} — ${quantity(line)}`).join("; ")}.`));
      content.append(metric("Різниця проти точного варіанта", option.extra_vs_exact_cents, "Немає повної бази для порівняння"));
    }
    if (option.break_even_notice && !option.estimated) content.append(element("p", option.break_even_notice));
    const orders = element("ul");
    orders.className = "online-list";
    for (const order of option.orders) {
      const row = element("li");
      const { source, seller_id, order_id } = order.key;
      row.append(element("strong", `${sources[source] ?? source} · Продавець: ${onlineSellerLabel(source, seller_id)}`));
      if (order.receives_at) row.append(element("p", `Строк: ${stamp(order.receives_at)} (Київ)`));
      const lines = element("ul");
      for (const line of option.lines) {
        if (line.order.source !== source || line.order.seller_id !== seller_id || line.order.order_id !== order_id) continue;
        const packing = Number(line.pack_size) !== 1 ? ` · упаковок: ${line.sale_quantity}` : "";
        lines.append(element("li", `${name(line.item_id)} · ${quantity(line)}${packing} · ${money(line.item_cents)}`));
      }
      row.append(lines);
      if (order.fee_cents) row.append(metric("Комісія замовлення", order.fee_cents));
      for (const shipment of order.shipments) {
        const parts = [`Відправлення ${shipment.id}`, `доставка: ${shipment.delivery_cents == null ? "не підтверджена" : money(shipment.delivery_cents)}`];
        if (shipment.fee_cents) parts.push(`комісія: ${money(shipment.fee_cents)}`);
        if (shipment.receives_at) parts.push(`строк: ${stamp(shipment.receives_at)} (Київ)`);
        if (shipment.rate_source) parts.push(`тариф: ${shipment.rate_source === "user_confirmed"
          ? "умови ввів користувач; не перевірено системою" : shipment.rate_source}`);
        if (shipment.rate_checked_at) parts.push(`перевірено: ${stamp(shipment.rate_checked_at)} (Київ)`);
        if (shipment.rate_valid_until) parts.push(`діє до: ${stamp(shipment.rate_valid_until)} (Київ)`);
        row.append(element("p", parts.join(" · ")));
      }
      orders.append(row);
    }
    const details = element("details");
    details.append(element("summary", "Позиції, продавці та відправлення"), orders);
    content.append(details);
    if (option.manual_binding && manualValidUntil && !option.estimated) {
      const manual = element("form");
      manual.className = "cart-fields";
      manual.autocomplete = "off";
      const label = element("label", "Всього за невідомі доставки, грн");
      const input = element("input");
      input.type = "text";
      input.inputMode = "decimal";
      input.maxLength = 12;
      input.required = true;
      label.append(input);
      const apply = element("button", "Оцінити з ручною доставкою");
      apply.type = "submit";
      manual.append(label, apply);
      manual.addEventListener("submit", event => {
        event.preventDefault();
        const cents = readCents(input.value);
        if (cents == null) {
          status.textContent = "Введіть невід’ємну суму з точністю до копійки.";
          input.focus();
          return;
        }
        void calculate({ binding: option.manual_binding, cents, valid_until: manualValidUntil });
        run.focus();
      });
      content.append(manual);
    }
    return content;
  }

  function readCents(value) {
    const amount = value.trim().replace(",", ".");
    if (!/^\d{1,12}(?:\.\d{1,2})?$/.test(amount)) return null;
    const [whole, fraction = ""] = amount.split(".");
    const cents = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
    return cents <= 1_000_000_000_000 ? cents : null;
  }

  function checkoutEditor(candidates) {
    const editor = element("details");
    editor.className = "online-panel";
    editor.id = `${scope}-online-quotes`;
    const body = element("div");
    body.append(element("p", "Перевірте умови саме для показаних продавця, кількості, місця отримання й оплати. Позначте безкоштовну доставку нулем лише коли це підтверджено. Невідому доставку залиште порожньою."));
    editor.append(element("summary", "Ввести звірені умови отримання"), body);
    const list = element("ul");
    list.className = "online-list";
    for (const [index, candidate] of candidates.entries()) {
      const row = element("li");
      const packing = candidate.sale_quantity === candidate.quantity ? "" : ` · продажних одиниць: ${candidate.sale_quantity}`;
      row.append(element("h4", `${candidate.title} · ${sources[candidate.source] ?? candidate.source} · Продавець: ${onlineSellerLabel(candidate.source, candidate.seller_id)}`),
        element("p", `Кількість: ${candidate.quantity} ${units[candidate.unit] ?? candidate.unit}${packing} · Товари: ${money(candidate.item_cents)}.`),
        element("p", `Підтвердження може діяти до ${stamp(candidate.valid_until)} (Київ).`),
        onlineOfferLink(candidate.url, "Перевірити умови продавця (нова вкладка)"));
      const quote = element("form");
      quote.className = "cart-fields";
      quote.autocomplete = "off";
      const previous = quotes.get(candidate.binding);
      const id = `${scope}-online-quote-${index}`;
      quote.append(field("fee", "Усі обов’язкові комісії без доставки, грн", "text",
        { id: `${id}-fee`, maxlength: 15, inputmode: "decimal", value: previous ? (previous.fee_cents / 100).toFixed(2) : "" }),
        field("delivery", "Доставка, грн (порожньо, якщо невідома)", "text",
          { id: `${id}-delivery`, maxlength: 15, inputmode: "decimal", value: previous?.delivery_cents == null ? "" : (previous.delivery_cents / 100).toFixed(2) }),
        field("received", "Строк отримання (місцевий час)", "datetime-local", { id: `${id}-received` }),
        field("expires", "Раніший строк дії умов, якщо відомий (місцевий час)", "datetime-local", { id: `${id}-expires` }),
        button("Підтвердити звірені умови та перерахувати"));
      for (const [fieldName, value] of [["received", previous?.receives_at], ["expires", previous?.valid_until]]) {
        if (!value || (fieldName === "expires" && value === candidate.valid_until)) continue;
        const local = new Date(value);
        local.setMinutes(local.getMinutes() - local.getTimezoneOffset());
        quote.elements[fieldName].value = local.toISOString().slice(0, 16);
      }
      const error = element("p");
      error.setAttribute("role", "status");
      quote.append(error);
      quote.addEventListener("submit", event => {
        event.preventDefault();
        const { fee, delivery, received, expires } = quote.elements;
        const feeCents = readCents(fee.value);
        const deliveryCents = readCents(delivery.value);
        if (feeCents == null || (delivery.value.trim() && deliveryCents == null)) {
          error.textContent = "Введіть підтверджені комісії та, якщо відома, доставку з точністю до копійки.";
          (feeCents == null ? fee : delivery).focus();
          return;
        }
        const validUntil = expires.value ? new Date(expires.value).toISOString() : candidate.valid_until;
        if (Date.parse(validUntil) > Date.parse(candidate.valid_until)) {
          error.textContent = "Умови не можуть діяти довше за підтвердження пропозиції.";
          expires.focus();
          return;
        }
        quotes.set(candidate.binding, { binding: candidate.binding, fee_cents: feeCents, delivery_cents: deliveryCents,
          receives_at: received.value ? new Date(received.value).toISOString() : null, valid_until: validUntil });
        run.focus();
        void calculate();
      });
      if (previous) {
        const cancel = element("button", "Вилучити введені умови");
        cancel.type = "button";
        cancel.addEventListener("click", () => {
          quotes.delete(candidate.binding);
          run.focus();
          void calculate();
        });
        quote.append(cancel);
      }
      row.append(quote);
      list.append(row);
    }
    body.append(list);
    return editor;
  }

  function priceSummary(options, limited) {
    const online = options.find(row => row.mode === "online")?.best;
    const savings = online?.savings_vs_local_cents;
    if (savings == null) return;
    const label = online.estimated ? "За ручною оцінкою" : limited ? "Серед перевірених сум" : "За відомими сумами";
    const difference = savings === 0 ? "онлайн і поруч однаково" :
      `онлайн на ${money(Math.abs(savings))} ${savings > 0 ? "дешевше" : "дорожче"}, ніж поруч`;
    const line = element("p");
    line.append(element("strong", `${label}: ${difference}.`));
    result.append(line);
  }

  function pendingCosts(options) {
    const unknown = options.filter(row => row.unpriced);
    if (!unknown.length) return "Немає повного кошика на потрібну кількість. Перевірте позиції нижче.";
    const missing = new Map();
    for (const { mode, unpriced } of unknown) {
      const costs = [];
      if (unpriced.unknown_fees) costs.push("обов’язкові платежі");
      if (unpriced.unknown_deliveries) costs.push("доставку");
      const key = costs.join(" і ");
      if (!missing.has(key)) missing.set(key, []);
      missing.get(key).push(`«${modes[mode]}»`);
    }
    const details = Array.from(missing, ([cost, names]) => `${cost} для ${names.join(", ")}`);
    return `Щоб визначити найдешевший варіант, уточніть ${details.join("; ")}.`;
  }

  function render({ comparison, items, manual_valid_until: manualValidUntil, checkout_quotes: candidates }) {
    const columns = element("div");
    columns.className = "online-results";
    const { cheapest, estimated, search_limited: limited, alternatives_limited: extraLimited } = comparison;
    priceSummary(comparison.modes, limited);
    if (cheapest.length) {
      const label = limited ? "Найдешевше з перевірених" : cheapest.length === 1 ? "Найменша повна сума" : "Однакова найменша повна сума";
      result.append(element("p", `${label}: ${cheapest.map(mode => modes[mode]).join(" / ")}${estimated ? " (оцінка)" : ""}.`));
    } else if (limited) result.append(element("p", "Перебір обмежено. Не всі варіанти перевірено."));
    else result.append(element("p", pendingCosts(comparison.modes)));
    const quotesFirst = !cheapest.length && comparison.modes.some(row => row.unpriced);
    if (quotesFirst && candidates?.length) result.append(checkoutEditor(candidates));
    if (extraLimited) result.append(element("p", "Перевірено не всі варіанти з надлишком."));
    for (const mode of comparison.modes) {
      const column = element("section");
      column.className = "online-result";
      column.dataset.mode = mode.mode;
      column.append(element("h3", modes[mode.mode]));
      for (const option of [mode.best, mode.unpriced, mode.manual]) {
        if (option) column.append(breakdown(option, items, manualValidUntil, mode.mode !== "online" || option !== mode.best));
      }
      if (!mode.best && !mode.unpriced && !mode.manual) {
        const missing = mode.missing.map(row => `${items[row.item_id] ?? row.item_id} — ${row.quantity} ${units[row.unit]}`);
        column.append(element("p", missing.length ? `Бракує позицій: ${missing.join("; ")}.`
          : limited ? "Повний варіант не знайдено серед перевірених." : "Повний варіант не підтверджено."));
      }
      for (const option of mode.alternatives) {
        const extra = element("details");
        extra.append(element("summary", "Окремий варіант із надлишком"), breakdown(option, items, manualValidUntil));
        column.append(extra);
      }
      columns.append(column);
    }
    result.append(columns);
    if (!quotesFirst && candidates?.length) result.append(checkoutEditor(candidates));
  }

  async function calculate(manual) {
    const data = payload();
    if (!data) return;
    invalidate("Рахуємо повну вартість…");
    const current = pending = new AbortController();
    result.setAttribute("aria-busy", "true");
    try {
      const response = await fetch(new URL("products/catalog/online/basket", document.baseURI), {
        method: "POST", headers: { "Content-Type": "application/json" }, cache: "no-store", signal: current.signal,
        body: JSON.stringify(manual ? { ...data, manual_delivery: manual } : data),
      });
      if (current.signal.aborted) return;
      if (!response.ok) {
        const { error } = await response.json().catch(() => ({}));
        if (current.signal.aborted) return;
        if (["stale_online_match", "invalid_basket_match", "ambiguous_basket_match"].includes(error)) {
          clearOnline();
          status.textContent = error === "stale_online_match"
            ? "Спостереження або підтвердження застаріло. Звірте онлайн-пропозицію повторно."
            : "Дані не підтверджують точний збіг товарів. Перевірте зіставлення.";
        } else if (error === "stale_checkout_quote") {
          quotes.clear();
          status.textContent = "Звірені умови більше не діють. Перерахуйте без них і звірте актуальні умови.";
        } else if (response.status === 409) {
          quotes.clear();
          status.textContent = item ? "Умови або пропозиція змінилися. Оновіть картку й перерахуйте."
            : "Кошик або умови змінилися. Оновіть дані й перерахуйте.";
          onStale?.();
        } else {
          status.textContent = ({
            invalid_online_basket: "Перевірте кількість, населений пункт без адреси й умови отримання.",
            basket_size_limit: "Кошик завеликий для порівняння. Зменште кількість рядків.",
            products_disabled: "Товари вимкнено в налаштуваннях Home Assistant.",
          })[error] ?? "Не вдалося порахувати. Спробуйте ще раз.";
        }
        return;
      }
      const calculated = await response.json();
      if (current.signal.aborted) return;
      render(calculated);
      status.textContent = manual && !calculated.comparison.manual_applied
        ? "Оцінка не застосована: умови змінилися або строк оцінки минув." : "Розрахунок завершено.";
      const ends = [calculated.valid_until, manual && calculated.comparison.manual_applied ? manual.valid_until : null].filter(Boolean);
      if (ends.length && calculated.checked_at) {
        const remaining = Math.min(...ends.map(value => Date.parse(value))) - Date.parse(calculated.checked_at);
        expiration = setTimeout(() => {
          quotes.clear();
          invalidate("Дані розрахунку застаріли. Перевірте умови та порахуйте ще раз.");
        }, Math.max(0, Math.min(remaining, 2_147_483_647)));
      }
    } catch {
      if (!current.signal.aborted) {
        result.replaceChildren();
        status.textContent = "Не вдалося порахувати. Спробуйте ще раз.";
      }
    } finally {
      if (pending === current) {
        pending = undefined;
        result.removeAttribute("aria-busy");
      }
    }
  }
  function invalidateChange() {
    quotes.clear();
    invalidate("Дані змінилися. Порахуйте ще раз.");
  }
  function clearOnline() {
    catalogueRequest?.abort();
    catalogueCursor = null;
    catalogue.clear();
    onlineMatches.clear();
    matchForm.elements.listing.replaceChildren(new Option("Виберіть пропозицію", ""));
    resetMatchEvidence();
    renderMatchForm();
    matchFields.disabled = true;
    matchStatus.textContent = "";
    renderMatches();
    if (!picker.hidden && picker.open && node.isConnected) void loadCatalogue();
    invalidateChange();
  }
  form.addEventListener("input", invalidateChange);
  form.addEventListener("change", invalidateChange);
  form.addEventListener("submit", event => { event.preventDefault(); void calculate(); });
  return {
    node, clearOnline,
    release() { catalogueRequest?.abort(); invalidateChange(); },
    setMatches(matches) {
      if (!localMatches.length && !matches.length) return;
      localMatches = matches;
      clearOnline();
    },
    update(revision, lines) {
      const count = lines.length;
      const changed = context?.cart_revision !== revision || run.disabled !== !count;
      context = count ? { cart_revision: revision } : undefined;
      run.disabled = !context;
      if (changed) {
        const fields = matchForm.elements;
        fields.line.replaceChildren(new Option("Виберіть позицію", ""), ...lines.map(row => new Option(row.title, row.id)));
        picker.hidden = !count;
        clearOnline();
        renderMatchForm();
        status.textContent = count ? "Порівняти збережені кількості кошика." : "Додайте позиції до локального кошика.";
      }
    },
  };
}
