"use strict";

(() => {
  const byId = id => document.getElementById(id);
  const portal = byId("online-catalog");
  const editor = byId("online-selection");
  const filter = byId("online-source-filter");
  const offers = byId("online-offers");
  const photos = byId("online-photos");
  const thumbnails = createProductThumbnails(photos, offers, "li");
  const sources = byId("online-sources");
  const status = byId("online-list-status");
  const more = byId("online-next");
  const selectionStatus = byId("online-selection-status");
  const reload = byId("online-selection-reload");
  const targets = byId("online-targets");
  const form = byId("online-target-form");
  const fields = byId("online-target-fields");
  const { source, zone, kind, key, category } = form.elements;
  const save = byId("online-selection-save");
  const reset = byId("online-selection-reset");
  const url = "products/catalog/online";
  const kinds = { product: "Товар", listing: "Оголошення", category: "Категорія" };
  const rozetkaSlug = "[a-z0-9]+(?:[-_][a-z0-9]+)*";
  const rozetkaPath = `^https://rozetka\\.com\\.ua/ua/${rozetkaSlug}/`;
  const rozetkaCard = new RegExp(`${rozetkaPath}p([1-9][0-9]{0,19})/$`);
  const rozetkaSection = new RegExp(`${rozetkaPath}c[1-9][0-9]{0,19}/(?:producer=${rozetkaSlug}/)?$`);
  const units = { piece: "шт.", pack: "уп.", kg: "кг", l: "л" };
  const states = { fresh: "Актуальна", stale: "Застаріла", unavailable: "Недоступна", closed: "Оголошення закрито",
    observed: "Позиції зі зрізу підтверджено", partial: "Часткова вибірка", not_seen: "Не знайдено у вибірці",
    unknown_availability: "Наявність не підтверджена", format_changed: "Формат джерела змінився", unsupported: "Не підтримується" };
  const reasons = {
    partner_api_only_own_ads_and_public_collection_permission_unconfirmed: "Партнерський API доступний лише для власних оголошень; дозвіл на публічний збір не підтверджено.",
    confirmation_expired: "Строк підтвердження минув.", listing_gone: "Джерело підтвердило закриття оголошення.",
    out_of_stock: "Немає в наявності.", availability_not_confirmed: "Джерело не підтвердило наявність.",
    identity_conflict: "Ідентичність пропозиції потребує уточнення.", collection_scope: "Обмежено політикою категорій.",
    unclassified_category: "Частину категорій не вдалося визначити.", incomplete_source_evidence: "Покриття вибірки не підтверджено повністю.",
    not_in_selected_slice: "Позиція поза видимим зрізом джерела.", source_format_changed: "Формат джерела змінився.",
    source_unavailable: "Джерело недоступне.", unsupported_online_target: "Такий ключ або тип джерело не підтримує.",
    host_paused: "Запити до джерела призупинено.", host_budget: "Вичерпано бюджет запитів.",
    timeout: "Джерело не відповіло вчасно.", transport_error: "Не вдалося зв’язатися з джерелом.",
    daily_facts_conflict: "Спостереження цього дня суперечать одне одному.",
    invalid_online_target: "Перевірте зону, ключ та тип цілі.", duplicate_online_target: "Така ціль уже є.",
    online_target_limit: "Не можна зберегти більше ніж 100 цілей.",
  };
  const money = new Intl.NumberFormat("uk-UA", { style: "currency", currency: "UAH" });
  const date = new Intl.DateTimeFormat("uk-UA", { dateStyle: "medium", timeStyle: "short", timeZone: "Europe/Kiev" });
  let request, cursor, settings, draft, expiryTimer, busy = false, conflict = false;
  const activePrices = new Map();
  let metadata = new Map();
  editor.hidden = document.body.classList.contains("public-catalog");

  function node(tag, text) {
    const item = document.createElement(tag);
    item.textContent = text;
    return item;
  }
  function explain(code) {
    if (!code) return "";
    if (reasons[code]) return reasons[code];
    if (/^http_\d{3}$/.test(code)) return `Джерело відповіло HTTP ${code.slice(5)}.`;
    if (code.includes("budget")) return "Вичерпано бюджет запитів.";
    return "Джерело не підтвердило результат збору.";
  }
  function title(sourceId) {
    return metadata.get(sourceId)?.title ?? settings?.sources.find(row => row.source === sourceId)?.title ?? sourceId;
  }
  async function json(path, { signal, body } = {}) {
    const response = await fetch(new URL(path, document.baseURI), {
      signal, cache: "no-store",
      ...(body ? { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
    });
    if (!response.ok) {
      const problem = await response.json().catch(() => ({}));
      throw Object.assign(new Error("online catalog"), { status: response.status, code: problem.error });
    }
    return response.json();
  }

  function readSources(rows) {
    metadata = new Map(rows.map(row => [row.source, row]));
    const selected = filter.value;
    filter.replaceChildren(new Option("Усі джерела", ""), ...rows.map(row => new Option(row.title, row.source)));
    if (metadata.has(selected)) filter.value = selected;
    sources.replaceChildren(...rows.map(row => {
      const item = node("li", "");
      item.dataset.source = row.source;
      item.append(node("h3", row.title), node("p", row.supported
        ? row.full_supported ? "Підтверджені повний та вибірковий режими." : "Вибірковий збір · повний обхід не підтверджено."
        : `Немає публічного читача. ${explain(row.reason)}`));
      if (row.last_attempt) {
        const { status: outcome, reason, finished_at: finished } = row.last_attempt;
        item.append(node("p", ["Остання спроба", states[outcome] ?? "Результат не підтверджено",
          finished && date.format(new Date(finished)), explain(reason)].filter(Boolean).join(" · ")));
      }
      return item;
    }));
  }

  const historyRequests = new Map();
  function stopHistory(row) {
    historyRequests.get(row)?.abort();
    historyRequests.delete(row);
  }
  function clearHistories() {
    for (const pending of historyRequests.values()) pending.abort();
    historyRequests.clear();
  }

  function quantityHistory(row, offer) {
    const section = node("details", "");
    section.className = "online-history";
    const controls = node("form", "");
    controls.className = "cart-fields";
    const first = offer.quantity_terms?.[0] ?? offer.archive_quantity_terms?.[0];
    const unit = first?.unit ?? "piece";
    const input = node("input", "");
    input.name = "quantity";
    input.type = "number";
    input.inputMode = unit === "kg" ? "decimal" : "numeric";
    input.required = true;
    input.step = input.min = unit === "kg" ? "0.000001" : "1";
    input.max = "1000000000";
    input.value = first?.minimum ?? "1";
    const amount = node("label", "Кількість, " + units[unit]);
    amount.append(input);
    const period = node("select", "");
    period.name = "days";
    period.append(new Option("30 днів", "30"), new Option("90 днів", "90"), new Option("Уся історія", "all"));
    const interval = node("label", "Період");
    interval.append(period);
    const submit = node("button", "Показати");
    submit.type = "submit";
    controls.append(amount, interval, submit);
    const notice = node("p", "");
    notice.setAttribute("role", "status");
    const result = node("div", "");
    result.className = "online-history-result";
    section.append(node("summary", "Історія для моєї кількості"),
      node("p", "Сума за товар у цього продавця. Без доставки й комісій. Враховано умови кожного дня."),
      controls, notice, result);

    function invalidate() {
      stopHistory(row);
      notice.textContent = "";
      submit.disabled = false;
      result.replaceChildren();
    }
    async function load() {
      invalidate();
      if (!controls.reportValidity()) return;
      const current = new AbortController();
      historyRequests.set(row, current);
      submit.disabled = true;
      notice.textContent = "Завантажуємо історію…";
      const query = new URLSearchParams({ product_key: offer.product_key, quantity: input.value, unit, days: period.value });
      try {
        const data = await json(url + "/history?" + query, { signal: current.signal });
        if (current.signal.aborted || !row.isConnected) return;
        const count = data.quantity.toLocaleString("uk-UA", { maximumFractionDigits: 6 }) + " " + units[data.unit];
        notice.textContent = data.current_price != null && row.dataset.state === "fresh"
          ? "Зараз за " + count + ": " + money.format(data.current_price)
          : data.reason === "quantity_not_confirmed" ? "Немає підтвердженої ціни на таку кількість."
            : "Актуальної ціни немає.";
        if (!data.points.length) {
          result.append(node("p", "Немає спостережень для цієї кількості за обраний період."));
          return;
        }
        const list = node("ol", "");
        list.setAttribute("aria-label", "Вартість за " + count + " за датами");
        const older = node("button", "Показати попередні дні");
        older.type = "button";
        let remaining = data.points.length;
        function showPage() {
          const start = Math.max(remaining - 30, 0);
          while (remaining > start) {
            const point = data.points[--remaining];
            const day = node("time", point.day.split("-").reverse().join("."));
            day.dateTime = point.day;
            const item = node("li", "");
            item.append(day, node("strong", money.format(point.price)));
            list.append(item);
          }
          older.hidden = !remaining;
        }
        older.addEventListener("click", showPage);
        result.append(list, older);
        showPage();
      } catch (error) {
        if (!current.signal.aborted) notice.textContent = error.status === 400 ? "Перевірте кількість."
          : error.status === 404 ? "Пропозиція більше не доступна." : "Не вдалося завантажити історію. Спробуйте ще раз.";
      } finally {
        if (historyRequests.get(row) === current) {
          historyRequests.delete(row);
          submit.disabled = false;
        }
      }
    }
    controls.addEventListener("input", invalidate);
    period.addEventListener("change", invalidate);
    controls.addEventListener("submit", event => { event.preventDefault(); void load(); });
    section.addEventListener("toggle", () => { if (section.open) void load(); else invalidate(); });
    return section;
  }

  function offerRow(offer) {
    const item = node("li", "");
    item.dataset.state = offer.state;
    const heading = node("h3", offer.title);
    item.append(heading, node("p", `${title(offer.source)} · Продавець: ${onlineSellerLabel(offer.source, offer.seller_id)}`));
    const facts = [offer.condition === "new" ? "Новий товар" : offer.condition === "used" ? "Вживаний товар" : "Стан не підтверджено",
      offer.complete === true ? "Комплект підтверджено" : "Повний комплект не підтверджено"];
    if (offer.package_count != null && offer.package_count > 1) facts.push(`В упаковці: ${offer.package_count}`);
    const fresh = offer.state === "fresh" && offer.available && offer.price_kop != null;
    if (fresh) {
      const link = onlineOfferLink(offer.url, offer.title);
      link.title = "Відкрити у продавця (нова вкладка)";
      heading.replaceChildren(link);
      if (offer.photo_token) {
        item.prepend(thumbnails.thumbnail(offer));
        thumbnails.observe(item);
      }
    }
    if (fresh) facts.push(offer.stock_qty == null ? "Кількість у наявності невідома" : `Залишок: ${offer.stock_qty}`);
    item.append(node("p", facts.join(" · ")));
    const minimumLabel = tiers => {
      const tier = tiers?.[0];
      return tier && Number(tier.minimum) > 1 ? ` (від ${tier.minimum} ${units[tier.unit] ?? ""})` : "";
    };
    item.append(node("p", fresh ? `Поточна ціна товару${minimumLabel(offer.quantity_terms)}: ${money.format(offer.price_kop / 100)}`
      : [states[offer.state], explain(offer.reason)].filter(Boolean).join(" · ")));
    function showTerms(tiers, label) {
      const terms = node("details", "");
      terms.append(node("summary", label));
      for (const tier of tiers) {
        const unit = units[tier.unit] ?? tier.unit;
        const billing = tier.mode === "all" ? "для всієї партії" : "лише для одиниць у цьому діапазоні";
        const packing = Number(tier.pack_size) === 1 ? "за продажну одиницю" : `за упаковку (${tier.pack_size} ${unit})`;
        terms.append(node("p", [`Від ${tier.minimum}${tier.maximum != null ? ` до ${tier.maximum}` : ""} ${unit}`,
          `Крок: ${tier.step} ${unit}`, `${money.format(Number(tier.price))} ${packing}`, billing].join(" · ")));
      }
      item.append(terms);
    }
    if (fresh && offer.quantity_terms.length) showTerms(offer.quantity_terms, "Підтверджені умови для кількості");
    if (offer.archive_price_kop != null) {
      item.append(node("p", `Архівна ціна (${offer.archive_day})${minimumLabel(offer.archive_quantity_terms)}: ${money.format(offer.archive_price_kop / 100)}`));
      if (offer.archive_quantity_terms?.length) showTerms(offer.archive_quantity_terms, "Архівні умови для кількості");
    }
    if (offer.observed_at) item.append(node("p", `Перевірено: ${date.format(new Date(offer.observed_at))}`));
    if (offer.zones?.length) item.append(node("p", `Зона збору: ${offer.zones.join(", ")}`));
    if (offer.category_title) item.append(node("p", `Категорія: ${offer.category_title}`));
    if (offer.reason !== "identity_conflict") item.append(quantityHistory(item, offer));
    return item;
  }

  function expirePrices() {
    clearTimeout(expiryTimer);
    let next = Infinity;
    const now = performance.now();
    for (const [row, { offer, expiration }] of activePrices) {
      if (expiration > now) {
        next = Math.min(next, expiration);
        continue;
      }
      stopHistory(row);
      thumbnails.forget(row);
      row.replaceWith(offerRow({ ...offer, available: false, state: "stale", reason: "confirmation_expired" }));
      activePrices.delete(row);
    }
    photos.parentElement.hidden = !offers.querySelector("img");
    if (Number.isFinite(next)) expiryTimer = setTimeout(expirePrices, Math.ceil(next - now));
  }

  async function loadOffers(after) {
    request?.abort();
    const current = request = new AbortController();
    const query = new URLSearchParams({ limit: "50" });
    if (filter.value) query.set("source", filter.value);
    if (after) query.set("after", after);
    else {
      cursor = null;
      clearTimeout(expiryTimer);
      activePrices.clear();
      clearHistories();
      thumbnails.stopPhotos();
      photos.parentElement.hidden = true;
      offers.replaceChildren();
    }
    more.disabled = true;
    offers.setAttribute("aria-busy", "true");
    status.textContent = "Завантажуємо опубліковану вибірку…";
    try {
      const data = await json(`${url}?${query}`, { signal: current.signal });
      if (current.signal.aborted) return;
      readSources(data.sources);
      const checked = Date.parse(data.checked_at);
      const now = performance.now();
      const added = data.offers.map(offer => {
        const row = offerRow(offer);
        const remaining = Date.parse(offer.expires_at) - checked;
        if (offer.available && Number.isFinite(remaining)) activePrices.set(row, { offer, expiration: now + remaining });
        return row;
      });
      offers.append(...added);
      expirePrices();
      if (after && added.length && document.activeElement === more) {
        added[0].tabIndex = -1;
        added[0].focus();
      }
      cursor = data.next;
      status.textContent = [offers.children.length ? `Показано пропозицій: ${offers.children.length}.`
        : "Для цього вибору немає опублікованих пропозицій.",
      data.enabled === false ? "Фоновий збір вимкнено." : ""].filter(Boolean).join(" ");
    } catch {
      if (!current.signal.aborted) status.textContent = "Не вдалося завантажити вибірку. Спробуйте ще раз.";
    } finally {
      if (request === current) {
        request = undefined;
        more.hidden = !cursor;
        more.disabled = false;
        offers.removeAttribute("aria-busy");
      }
    }
  }

  function publicKey(value, categoryKey = false) {
    if (source.value === "rozetka") {
      const canonical = value.split(/[?#]/, 1)[0].replace(/\/?$/, "/");
      return (categoryKey ? rozetkaSection : rozetkaCard).test(canonical) ? canonical : "";
    }
    if (source.value === "prom" || !value.includes(":")) return value;
    const section = categoryKey || kind.value === "category";
    const match = source.value === "maudau"
      ? section
        ? /^https:\/\/maudau\.com\.ua\/category\/([a-z0-9-]+(?:\/[a-z0-9_]+=[a-z0-9-]+)?)\/?(?:[?#].*)?$/.exec(value)
        : /^https:\/\/maudau\.com\.ua\/product\/([a-z0-9_-]+)\/?(?:[?#].*)?$/.exec(value)
      : section && /^https:\/\/epicentrk\.ua\/ua\/shop\/([a-z0-9-]+(?:\/fs\/[a-z0-9-]+)?)\/?(?:[?#].*)?$/.exec(value);
    return match ? match[1] : "";
  }
  function targetValue({ source, zone, kind, key, category }) {
    return category == null ? { source, zone, kind, key } : { source, zone, kind, key, category };
  }
  const sameTarget = (a, b) => JSON.stringify(targetValue(a)) === JSON.stringify(targetValue(b));
  function updateControls() {
    const dirty = settings && (settings.targets.length !== draft.length || settings.targets.some((item, i) => !sameTarget(item, draft[i])));
    fields.disabled = busy || conflict || !settings || !source.options.length;
    save.disabled = busy || conflict || !dirty;
    reset.disabled = busy || !dirty;
    reload.disabled = busy;
    for (const button of targets.querySelectorAll("button")) button.disabled = busy || conflict;
  }
  function updateKinds() {
    const previous = kind.value;
    const kindsForSource = settings?.sources.find(row => row.source === source.value)?.kinds ?? [];
    kind.replaceChildren(...kindsForSource.map(value => new Option(kinds[value], value)));
    if (kindsForSource.includes(previous)) kind.value = previous;
    const field = byId("online-target-category");
    const needsCategory = source.value === "epicentr_online" && kind.value !== "category";
    field.hidden = category.disabled = kind.value === "category";
    const isRozetka = source.value === "rozetka";
    key.labels[0].firstChild.textContent = isRozetka ? "Посилання на товар " : "Посилання або код ";
    key.setAttribute("aria-describedby", "online-target-hint");
    key.inputMode = category.inputMode = isRozetka ? "url" : "";
    field.querySelector("span").textContent = source.value === "prom" ? "Категорія продавця на Prom"
      : isRozetka ? "Розділ Rozetka (необов’язково)" : "Категорія магазину";
    category.required = needsCategory;
    if (category.disabled) category.value = "";
    byId("online-target-hint").textContent = ({
      epicentr_online: needsCategory ? "Вкажіть код пропозиції та посилання на її категорію в Епіцентрі." : "Вставте посилання на категорію Епіцентру або її код.",
      maudau: kind.value === "category"
        ? "Вставте посилання на розділ MAUDAU. Перевіряється перша сторінка, без переходів у картки та інші магазини."
        : "Вставте посилання на товар MAUDAU. За обмеження категорій додайте посилання на розділ: перевіримо товар лише на першій сторінці списку.",
      prom: kind.value === "category" ? "Вкажіть канонічне HTTPS-посилання на категорію магазину на Prom."
        : "Вставте посилання на товар або номер оголошення. Для номера або за обмеження категорій потрібне також посилання на категорію цього продавця.",
      rozetka: "Вставте посилання на товар Rozetka. Якщо додасте розділ (можна з одним виробником), шукаємо товар лише на першій видимій сторінці списку. Перевіряємо окрему картку й ціну її продавця. За обмеження категорій посилання на розділ обов’язкове.",
    })[source.value] ?? "";
  }
  const sharedPage = row => row.requests === 0 && row.status !== "unavailable";
  function counters(row) {
    const attempts = sharedPage(row) ? "Спільна сторінка · додаткових запитів: 0" : `Запитів: ${row.requests}`;
    return [attempts, `Оглянуто: ${row.inspected}`, `Прийнято: ${row.accepted}`, `Виключено: ${row.excluded}`,
      `Поза вибором: ${row.unselected}`, `Без категорії: ${row.unclassified}`, `Не з’ясовано: ${row.unresolved}`].join(" · ");
  }
  function scopeNote(target) {
    if (target.scope_reason === "missing_category") {
      if (target.source === "rozetka") {
        return "На паузі. Додайте товар із посиланням на розділ Rozetka, щоб перевірити його в списку перед запитом картки.";
      }
      return target.source === "prom"
        ? "На паузі. Додайте оголошення з посиланням на категорію продавця, щоб перевірити його до запиту картки."
        : "На паузі. Додайте товар із посиланням на розділ MAUDAU, щоб перевіряти його в списку без запиту картки.";
    }
    if (target.scope_reason === "empty_scope") return "На паузі. Немає дозволених категорій.";
    if (target.scope_reason === "outside_scope") return "На паузі. Розділ поза вибором категорій цієї інсталяції.";
    return "";
  }
  function compactIdentifier(value) {
    return value.length <= 36 ? value : `${value.slice(0, 23)}…${value.slice(-10)}`;
  }
  function targetTitle(target, cardLabel) {
    const confirmed = target.kind === "category" ? target.section_title : target.display_title;
    if (confirmed) return confirmed;
    if (cardLabel) return cardLabel;
    // Ідентифікатор — не назва товару: не перетворюємо частини адреси на слова.
    if (target.source === "prom" && target.key.startsWith("https://")) {
      try {
        const address = new URL(target.key);
        const id = /\/([pg]\d+)(?=[-/]|$)/.exec(address.pathname)?.[1];
        return id ? `${address.hostname} · ${id}` : compactIdentifier(address.hostname + address.pathname);
      } catch {
        // До збереження в чернетці може бути некоректна адреса.
      }
    }
    return compactIdentifier(target.key);
  }
  const explainedByState = reason => reason === "incomplete_source_evidence" || reason === "not_in_selected_slice";
  function targetDetails(target, name) {
    const details = node("details", "");
    details.className = "online-target-details";
    const summary = node("summary", "Технічні дані");
    summary.setAttribute("aria-label", `Технічні дані: ${name}`);
    details.append(summary, node("p", `Повний ключ: ${target.key}`), node("p", `Зона збору: ${target.zone}`));
    if (target.section_title) details.append(node("p", `Розділ: ${target.section_title}`));
    if (target.category) details.append(node("p", target.source === "prom"
      ? `Категорія продавця на Prom: ${target.category}` : `Розділ джерела: ${target.category}`));
    if (target.source !== "prom" && target.source !== "rozetka") {
      const section = target.kind === "category" ? target.key : target.category;
      const separator = section?.indexOf("/") ?? -1;
      if (separator !== -1) details.append(node("p", `Фільтр: ${section.slice(separator + 1)}`));
    }
    if (target.latest) {
      details.append(node("p", counters(target.latest)));
      if (target.latest.finished_at) {
        details.append(node("p", `Збір завершено: ${date.format(new Date(target.latest.finished_at))}`));
      }
      if (explainedByState(target.latest.reason)) details.append(node("p", explain(target.latest.reason)));
    }
    const diagnostics = [target.scope_reason, target.latest?.reason].filter(Boolean);
    if (diagnostics.length) details.append(node("p", `Діагностика: ${diagnostics.join(" · ")}`));
    return details;
  }
  function renderTargets() {
    const labels = draft.map(target => {
      const cardId = target.source === "rozetka" ? rozetkaCard.exec(target.key)?.[1] : null;
      const cardLabel = cardId ? `Товар №${cardId}` : "";
      const heading = targetTitle(target, cardLabel);
      const context = `${title(target.source)} · ${kinds[target.kind]}`;
      const subtitle = cardLabel && cardLabel !== heading ? cardLabel : "";
      const name = `${context} · ${heading}${subtitle ? ` · ${subtitle}` : ""}`;
      return { heading, context, name, subtitle };
    });
    const zones = new Map();
    for (const [index, { name }] of labels.entries()) {
      const zone = draft[index].zone;
      if (!zones.has(name)) zones.set(name, zone);
      else if (zones.get(name) !== zone) zones.set(name, null);
    }
    targets.replaceChildren(...draft.map((target, index) => {
      const row = node("li", "");
      row.className = "online-target-row";
      const { heading, context, name, subtitle } = labels[index];
      const fullName = `${name} · зона ${target.zone}`;
      const overline = node("p", zones.get(name) === null ? `${context} · Зона: ${target.zone}` : context);
      overline.className = "online-target-context";
      row.append(overline, node("h3", heading));
      if (subtitle) row.append(node("p", subtitle));
      if (target.source === "rozetka" && target.category) {
        row.append(node("p", target.section_title ? `Розділ: ${target.section_title}` : "Розділ додано"));
      }
      const latest = target.latest;
      const note = scopeNote(target);
      if (latest) {
        const state = node("p", states[latest.status] ?? "Спостереження записано");
        if (latest.window_day) {
          const day = node("time", latest.window_day.split("-").reverse().join("."));
          day.dateTime = latest.window_day;
          state.append(" · ", day);
        }
        row.append(state);
        if (latest.reason && !explainedByState(latest.reason)) {
          row.append(node("p", explain(latest.reason)));
        }
        row.append(node("p", `Прийнято: ${latest.accepted}${sharedPage(latest) ? " · Спільна сторінка" : ""}`));
      } else if (!note) {
        row.append(node("p", settings.targets.includes(target)
          ? "Ще немає результатів для цього вибору." : "Ціль ще не збережена."));
      }
      if (note) row.append(node("p", note));
      const actions = node("div", "");
      actions.className = "online-target-actions";
      const remove = node("button", "Вилучити");
      remove.type = "button";
      remove.setAttribute("aria-label", `Вилучити ціль: ${fullName}`);
      remove.addEventListener("click", () => {
        draft.splice(index, 1);
        renderTargets();
        const buttons = targets.querySelectorAll(".online-target-actions > button");
        (buttons[Math.min(index, buttons.length - 1)] ?? source).focus();
        selectionStatus.textContent = "Ціль вилучено з чернетки. Збережіть зміни.";
      });
      actions.append(targetDetails(target, fullName), remove);
      row.append(actions);
      return row;
    }));
    if (settings.freshness?.length) {
      const summary = node("li", "");
      summary.append(node("h3", "Актуальність опублікованої вибірки"));
      for (const row of settings.freshness) {
        summary.append(node("p", `${title(row.source)} · Актуальних: ${row.fresh} · Застарілих: ${row.stale} · Недоступних: ${row.unavailable} · Закритих: ${row.closed}.`));
      }
      targets.append(summary);
    }
    const coverage = settings.coverage ?? [];
    for (const days of [7, 30]) {
      const report = node("li", "");
      const rows = coverage.filter(row => row.days === days);
      const heading = `Покриття за ${days} днів`;
      if (rows.length) {
        const details = node("details", "");
        details.className = "online-coverage";
        const summary = node("summary", "");
        const attempts = rows.reduce((count, row) => count + row.requests, 0);
        const incomplete = rows.reduce((count, row) => row.status === "observed" ? count : count + row.completed_runs, 0);
        summary.append(node("strong", heading), node("span", `Запитів: ${attempts} · Без повного підтвердження: ${incomplete}`));
        details.append(summary);
        for (const row of rows) {
          details.append(node("p", `${title(row.source)} · Вибірковий режим · ${states[row.status] ?? "Спостереження записано"} · цілей з результатом: ${row.completed_runs}. ${counters(row)} ${explain(row.reason)}`));
        }
        details.append(node("p", "Повних онлайн-обходів не підтверджено."));
        report.append(details);
      } else {
        report.append(node("strong", heading), node("p", "Немає результатів вибіркового збору."));
      }
      targets.append(report);
    }
    updateControls();
  }
  async function readSelection(body) {
    if (busy) return;
    busy = true;
    updateControls();
    selectionStatus.textContent = body ? "Зберігаємо вибір…" : "Читаємо вибір Home Assistant…";
    try {
      settings = await json(`${url}/selection`, { body });
      draft = [...settings.targets];
      conflict = false;
      reload.hidden = true;
      const previous = source.value;
      const supported = settings.sources.filter(row => row.supported && row.modes.includes("selection"));
      source.replaceChildren(...supported.map(row => new Option(row.title, row.source)));
      if (supported.some(row => row.source === previous)) source.value = previous;
      updateKinds();
      renderTargets();
      selectionStatus.textContent = [body ? "Цілі збережено в Home Assistant." : settings.targets.length ? "Завантажено збережені цілі." : "Цілей ще немає.",
        settings.enabled ? "" : "Фоновий збір вимкнено; вибір не запускає обхід."].filter(Boolean).join(" ");
      if (body) {
        document.dispatchEvent(new Event("online-selection-changed"));
        void loadOffers();
      }
    } catch (error) {
      if (error.status === 409) conflict = true;
      reload.hidden = body ? !conflict : false;
      selectionStatus.textContent = error.status === 403 ? "Home Assistant не підтвердив права адміністратора. Зміни не збережено."
        : error.status === 409 ? "Вибір уже змінився. Щоб відкинути чернетку, завантажте актуальний вибір."
        : error.status === 400 ? explain(error.code || "invalid_online_target") : "Дані не підтверджено. Спробуйте ще раз.";
    } finally {
      busy = false;
      updateControls();
    }
  }

  function syncPortal() {
    if (portal.open) {
      if (!request) void loadOffers();
    } else {
      request?.abort();
      request = undefined;
      clearTimeout(expiryTimer);
      activePrices.clear();
      clearHistories();
      thumbnails.stopPhotos();
    }
  }
  portal.addEventListener("toggle", syncPortal);
  // Нативний <details> можна розгорнути ще до виконання defer-скрипту.
  if (portal.open) syncPortal();
  function refresh() {
    if (portal.open) void loadOffers();
    if (portal.open && editor.open && save.disabled && !conflict) void readSelection();
  }
  byId("online-refresh").addEventListener("click", refresh);
  filter.addEventListener("change", () => void loadOffers());
  more.addEventListener("click", () => void loadOffers(cursor));
  window.addEventListener("focus", () => { if (portal.open && portal.getClientRects().length) void loadOffers(); });
  document.addEventListener("catalog-scope-changed", refresh);
  function syncEditor() {
    if (editor.open && !busy && (!settings || save.disabled && !conflict)) void readSelection();
  }
  editor.addEventListener("toggle", syncEditor);
  if (editor.open) syncEditor();
  reload.addEventListener("click", () => void readSelection());
  source.addEventListener("change", () => {
    category.value = "";
    updateKinds();
  });
  kind.addEventListener("change", updateKinds);
  form.addEventListener("submit", event => {
    event.preventDefault();
    const target = targetValue({ source: source.value, zone: zone.value.trim(), kind: kind.value, key: publicKey(key.value.trim()),
      category: category.disabled || !category.value.trim() ? undefined : publicKey(category.value.trim(), true) });
    const needsGroup = source.value === "prom" && /^\d+$/.test(target.key);
    if (!target.key || target.category === "" || ((category.required || needsGroup) && !target.category)) {
      selectionStatus.textContent = source.value === "rozetka"
        ? "Перевірте адресу товару та, якщо додали, адресу його розділу на rozetka.com.ua."
        : "Перевірте адресу або код і потрібну категорію вибраного магазину.";
      return;
    }
    if (draft.some(item => sameTarget(item, target))) {
      selectionStatus.textContent = reasons.duplicate_online_target;
      return;
    }
    if (draft.length >= 100) {
      selectionStatus.textContent = reasons.online_target_limit;
      return;
    }
    draft.push(settings.targets.find(item => sameTarget(item, target)) ?? target);
    renderTargets();
    key.value = "";
    category.value = "";
    key.focus();
    selectionStatus.textContent = "Ціль додано до чернетки. Збережіть зміни.";
  });
  save.addEventListener("click", () => void readSelection({ revision: settings.revision, targets: draft.map(targetValue) }));
  reset.addEventListener("click", () => {
    draft = [...settings.targets];
    renderTargets();
    (conflict ? reload : source).focus();
    selectionStatus.textContent = conflict ? "Чернетку скасовано. Завантажте актуальний вибір." : "Незбережені зміни скасовано.";
  });
})();
