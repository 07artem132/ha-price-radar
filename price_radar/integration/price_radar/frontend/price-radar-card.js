const TAG = "price-radar-card";
const CHART_ROOT = "/api/price_radar/media/chart/";
const DEFAULTS = { mode: "deals", max_items: 6, show_chart: true, title: "Ціновий радар" };
const MODES = {
  deals: { label: "Вигідні пропозиції", empty: "Вигідних пропозицій немає" },
  fakes: { label: "Фейкові знижки", empty: "Фейкових знижок не знайдено" },
  watch: { label: "Список стеження", empty: "Список стеження порожній" },
};
const VERDICTS = {
  great: ["Дуже вигідно", "mdi:star"],
  good: ["Вигідно", "mdi:check-circle-outline"],
  fake: ["Фейкова знижка", "mdi:alert-circle-outline"],
  normal: ["Звичайна ціна", "mdi:minus-circle-outline"],
};
const PRICE = new Intl.NumberFormat("uk-UA", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const NUMBER = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 2 });
const STYLE = `
  :host { display: block; }
  ha-card { color: var(--primary-text-color); }
  h2 { font-size: var(--ha-font-size-xl, 1.25rem); font-weight: 500; margin: 0; padding: 16px; }
  .message { display: block; margin: 0; padding: 0 16px 16px; }
  article { border-top: 1px solid var(--divider-color); }
  .row { display: flex; align-items: flex-start; gap: 12px; padding: 12px 16px; }
  summary { cursor: pointer; list-style: none; }
  summary::-webkit-details-marker { display: none; }
  summary:focus-visible { outline: 2px solid var(--primary-color); outline-offset: -2px; }
  summary > ha-icon { align-self: center; flex: none; }
  details[open] summary > ha-icon { transform: rotate(180deg); }
  .photo { display: grid; place-items: center; flex: 0 0 48px; height: 48px;
    border-radius: 8px; background: var(--secondary-background-color); color: var(--secondary-text-color); }
  .photo img { width: 48px; height: 48px; object-fit: contain; border-radius: inherit; }
  .text { min-width: 0; overflow-wrap: anywhere; }
  .line, .place { display: block; }
  .place, del, .meta { color: var(--secondary-text-color); }
  .line { margin-top: 4px; }
  .chips { display: flex; flex-wrap: wrap; gap: 4px 8px; align-items: center; }
  .verdict { display: inline-flex; align-items: center; gap: 4px; }
  .verdict ha-icon { --mdc-icon-size: 16px; }
  .great ha-icon { color: var(--success-color); }
  .good ha-icon { color: var(--info-color); }
  .fake ha-icon { color: var(--error-color); }
  .reasons { margin: 0; padding: 0 16px 12px 36px; overflow-wrap: anywhere; }
  .evidence { margin: 0 16px 12px; overflow-wrap: anywhere; }
  .evidence summary { list-style: revert; padding: 4px; }
  .evidence ol { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 9rem), 1fr));
    gap: 8px; padding-inline-start: 24px; }
  .evidence li { padding: 6px; border: 1px solid var(--divider-color); border-radius: 6px; }
  .evidence p { margin: 4px 0; }
  .details { display: grid; gap: 8px; padding: 0 16px 12px; overflow-wrap: anywhere; }
  .chart { min-width: 0; }
  .chart img { display: block; width: 100%; height: auto; }
  a { color: var(--link-text-color, var(--primary-color)); }
`;

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function icon(name) {
  const element = node("ha-icon");
  element.setAttribute("icon", name);
  element.setAttribute("aria-hidden", "true");
  return element;
}

function webUrl(value) {
  if (typeof value !== "string" || !value) return null;
  try {
    const url = new URL(value, window.location.origin);
    return (url.protocol === "https:" || url.protocol === "http:") ? url.href : null;
  } catch {
    return null;
  }
}

function photo(imageUrl) {
  const image = node("span", null, "photo");
  const fallback = () => image.replaceChildren(icon("mdi:cart-outline"));
  const url = webUrl(imageUrl);
  if (url) {
    const img = node("img");
    img.alt = "";
    img.loading = "lazy";
    img.addEventListener("error", fallback, { once: true });
    img.src = url;
    image.append(img);
  } else {
    fallback();
  }
  return image;
}

function money(value) {
  return Number.isFinite(value) ? `${PRICE.format(value)} ₴` : "";
}

function reduction(value) {
  return `${value < 0 ? "+" : value > 0 ? "−" : ""}${NUMBER.format(Math.abs(value))}%`;
}

function offerRow(deal) {
  return { ...deal.offer, ...deal.evaluation, ...deal, chain_name: deal.chain_name ?? deal.offer.chain };
}

function watchRow(state) {
  const attrs = state.attributes;
  return { ...attrs, id: attrs.watch_id ?? state.entity_id, price: Number(state.state),
    title: attrs.friendly_name ?? attrs.product_key ?? state.entity_id };
}

function rowSummary(row, element) {
  const text = node("span", null, "text");
  text.append(node("strong", row.title));
  const chain = row.chain_name ?? row.chain?.toUpperCase();
  const distance = Number.isFinite(row.distance_km) ? `${NUMBER.format(row.distance_km)} км` : null;
  const place = [chain, row.store_address, distance].filter(Boolean).join(" · ");
  if (place) text.append(node("span", place, "place"));

  const prices = node("span", null, "line chips");
  const price = money(row.price);
  if (price) {
    prices.append(node("strong", price), node("span", row.price_label ?? "онлайн-ціна", "meta"));
    if (Number.isFinite(row.old_price)) prices.append(node("del", money(row.old_price)));
  } else {
    prices.append(node("span", "Ціна невідома", "meta"));
  }
  text.append(prices);

  const badges = node("span", null, "line chips");
  if (Object.hasOwn(VERDICTS, row.verdict)) {
    const [label, name] = VERDICTS[row.verdict];
    const verdict = node("span", label, `verdict ${row.verdict}`);
    verdict.prepend(icon(name));
    badges.append(verdict);
  }
  if (row.stock === "running_out") badges.append(node("span", "закінчується"));
  if (row.flags?.includes("short_history")) badges.append(node("span", "мало історії"));
  if (badges.childElementCount) text.append(badges);

  const savings = [];
  if (Number.isFinite(row.real_pct)) savings.push(`реально ${reduction(row.real_pct)}`);
  if (Number.isFinite(row.claimed_pct)) savings.push(`заявлено ${reduction(row.claimed_pct)}`);
  if (Number.isFinite(row.ref_price)) savings.push(`звична ціна ${money(row.ref_price)}`);
  if (savings.length) text.append(node("span", savings.join(" · "), "line"));
  element.append(photo(row.image_url), text);
  return chain;
}

function lazyChart(details, path, callWS) {
  const chart = node("div", null, "chart");
  chart.setAttribute("aria-live", "polite");
  const unavailable = () => { chart.textContent = "Графік недоступний"; };
  let pending = false;
  details.addEventListener("toggle", async () => {
    if (!details.open || pending || chart.querySelector("img")) return;
    pending = true;
    try {
      const { path: signed } = await callWS({ type: "auth/sign_path", path, expires: 300 });
      if (!details.isConnected || !details.open) return;
      // HA декодує шлях і запит у відповіді. Беремо лише підпис, не змінюючи URL.
      const signature = signed?.match(/[?&]authSig=([A-Za-z0-9_.-]+)$/)?.[1];
      if (!signature) {
        unavailable();
        return;
      }
      const img = node("img");
      img.alt = "Графік ціни";
      img.addEventListener("error", unavailable, { once: true });
      img.src = `${path}${path.includes("?") ? "&" : "?"}authSig=${signature}`;
      chart.replaceChildren(img);
    } catch {
      if (details.isConnected && details.open) unavailable();
    } finally {
      pending = false;
    }
  });
  return chart;
}

function periodRange(start, end) {
  const format = (date) => date.split("-").reverse().join(".");
  return start === end ? format(start) : `${format(start)}–${format(end)}`;
}

function appendPeriod(body, title, period, value) {
  body.append(node("strong", title), node("p", value || "Немає спостережень"),
    node("p", `${periodRange(period.start, period.end)} · ${period.observed} з ${period.days} днів`));
  if (period.gaps.length) {
    body.append(node("p", `Пропуски: ${period.gaps.map(([start, end]) => periodRange(start, end)).join(", ")}`, "meta"));
  }
}

function renderEvidence(evidence, rowId, expanded) {
  const details = node("details", null, "evidence");
  details.dataset.row = `evidence:${rowId}`;
  details.open = expanded.has(details.dataset.row);
  details.append(node("summary", "Шкала доказів"));
  const periods = node("ol");
  const earlier = node("li");
  appendPeriod(earlier, "Раніше", evidence.earlier,
    evidence.earlier.median === null ? null : `Типово ${money(evidence.earlier.median)}`);
  const before = node("li");
  appendPeriod(before, "Перед акцією", evidence.before, evidence.before.maximum === null ? null :
    `Максимум ${money(evidence.before.maximum)} · спостережених днів із цією ціною: ${evidence.before.maximum_days}`);
  const promotion = node("li");
  appendPeriod(promotion, "Спостережена акція", evidence.promotion,
    `${money(evidence.promotion.price)} замість ${money(evidence.promotion.old_price)}`);
  promotion.append(node("p", `Перший спостережений день: ${periodRange(evidence.promotion.start, evidence.promotion.start)}`));
  periods.append(earlier, before, promotion);
  details.append(periods);
  if (evidence.reference) {
    const reference = node("div");
    appendPeriod(reference, "Історія для перевірки перекресленої ціни", evidence.reference,
      `Спостережений максимум ${money(evidence.reference.maximum)}`);
    details.append(reference);
  }
  if (evidence.frequency) {
    const frequency = node("div");
    appendPeriod(frequency, "Частота акцій", evidence.frequency,
      `З перекресленою ціною: ${evidence.frequency.promo_days} із ${evidence.frequency.observed} спостережених днів`);
    details.append(frequency);
  }
  if (evidence.discount) {
    details.append(node("p", `Заявлено ${reduction(evidence.discount.claimed_pct)}, реально ${reduction(evidence.discount.real_pct)}`));
  }
  return details;
}

function renderRow(row, mode, expanded, callWS) {
  const article = node("article");
  const url = webUrl(row.product_url);
  const chartPath = callWS && row.chart_path?.startsWith(CHART_ROOT) ? row.chart_path : null;
  if (url || chartPath) {
    const details = node("details");
    details.dataset.row = row.id;
    details.open = expanded.has(details.dataset.row);
    const summary = node("summary", null, "row");
    const chain = rowSummary(row, summary);
    summary.append(icon("mdi:chevron-down"));
    const body = node("div", null, "details");
    if (chartPath) body.append(lazyChart(details, chartPath, callWS));
    if (url) {
      const link = node("a", chain ? `Відкрити на сайті ${chain}` : "Відкрити на сайті");
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      body.append(link);
    }
    details.append(summary, body);
    article.append(details);
  } else {
    const summary = node("div", null, "row");
    rowSummary(row, summary);
    article.append(summary);
  }
  if (mode === "fakes" && row.reasons?.length) {
    const list = node("ul", null, "reasons");
    for (const reason of row.reasons) list.append(node("li", reason));
    article.append(list);
  }
  if (mode === "fakes" && row.promotion_evidence) {
    article.append(renderEvidence(row.promotion_evidence, row.id, expanded));
  }
  return article;
}

class PriceRadarCard extends HTMLElement {
  static getStubConfig() {
    return { ...DEFAULTS };
  }

  static getConfigForm() {
    const labels = { mode: "Режим", max_items: "Кількість товарів", show_chart: "Показувати графік", title: "Заголовок" };
    return {
      schema: [
        { name: "mode", selector: { select: { mode: "dropdown", options: Object.entries(MODES).map(([value, { label }]) => ({ value, label })) } } },
        { name: "max_items", selector: { number: { min: 1, max: 20, mode: "box" } } },
        { name: "show_chart", selector: { boolean: {} } },
        { name: "title", selector: { text: {} } },
      ],
      computeLabel: ({ name }) => labels[name],
    };
  }

  constructor() {
    super();
    const card = node("ha-card");
    this._title = node("h2");
    this._content = node("div");
    const openCatalog = node("button", "Відкрити каталог");
    openCatalog.type = "button";
    const catalogStatus = node("span");
    catalogStatus.setAttribute("role", "status");
    openCatalog.addEventListener("click", async () => {
      openCatalog.disabled = true;
      catalogStatus.textContent = "";
      try {
        const { panel_url: url } = await this._hass.callApi("GET", "price_radar/catalog?projection=panel");
        if (typeof url !== "string" || !/^\/app\/[a-zA-Z0-9_-]+$/.test(url)) throw new Error();
        // Нативний маршрут HA створює ingress-сесію для поточного користувача.
        window.location.assign(url);
      } catch {
        catalogStatus.textContent = " Не вдалося відкрити каталог Цінового радара";
      } finally {
        openCatalog.disabled = false;
      }
    });
    card.append(this._title, openCatalog, catalogStatus, this._content);
    this.attachShadow({ mode: "open" }).append(node("style", STYLE), card);
  }

  setConfig(config) {
    const next = { ...DEFAULTS, ...config };
    if (!Object.hasOwn(MODES, next.mode)) throw new Error("Виберіть режим deals, fakes або watch.");
    if (!Number.isInteger(next.max_items) || next.max_items < 1 || next.max_items > 20) {
      throw new Error("Кількість товарів має бути цілим числом від 1 до 20.");
    }
    if (this._config?.mode !== next.mode) this._content.replaceChildren();
    this._config = next;
    this._title.textContent = next.title;
    this._selection = undefined;
    this._render();
  }

  set hass(hass) {
    const statesChanged = this._hass?.states !== hass.states;
    this._hass = hass;
    if (statesChanged) this._render();
  }

  getCardSize() {
    return 1 + (this._content.querySelectorAll("article").length || 1) * 2;
  }

  _render() {
    if (!this._config || !this._hass) return;
    const { mode, max_items: maxItems, show_chart: showChart } = this._config;
    const selection = [];
    let available = false;
    for (const state of Object.values(this._hass.states)) {
      const kind = state.attributes.price_radar_kind;
      if (kind === mode) selection.push(state);
      if (kind === mode || (mode === "watch" && kind === "deals")) {
        // Для товару зі списку стеження «unknown» означає, що ціни ще немає, а не збій.
        available ||= state.state !== "unavailable" && (kind === "watch" || state.state !== "unknown");
      }
    }
    if (this._selection?.available === available && this._selection.states.length === selection.length &&
      selection.every((state, index) => this._selection.states[index] === state)) return;
    this._selection = { available, states: selection };
    if (!available) {
      this._content.replaceChildren(node("p", "Ціновий радар недоступний", "message"));
      return;
    }
    let rows;
    if (mode === "watch") {
      rows = selection.filter((state) => state.state !== "unavailable").slice(0, maxItems).map(watchRow);
    } else {
      const deals = selection.find((state) => state.state !== "unavailable" && state.state !== "unknown")?.attributes[mode] ?? [];
      rows = (mode === "fakes" ? deals.filter((deal) => deal.evaluation.verdict === "fake") : deals)
        .slice(0, maxItems).map(offerRow);
    }
    const expanded = new Set(Array.from(this._content.querySelectorAll("details[open]"), (detail) => detail.dataset.row));
    const callWS = showChart ? (command) => this._hass.callWS(command) : null;
    this._content.replaceChildren(...(rows.length ? rows.map((row) => renderRow(row, mode, expanded, callWS)) :
      [node("p", MODES[mode].empty, "message")]));
  }
}

customElements.define(TAG, PriceRadarCard);
(window.customCards ??= []).push({ type: TAG, name: DEFAULTS.title, preview: true });
