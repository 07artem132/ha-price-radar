"use strict";

const planView = (() => {
  const form = document.getElementById("plan-lookup");
  const input = document.getElementById("plan-id");
  const content = document.getElementById("plan-result");
  const status = document.getElementById("plan-status");
  const title = document.getElementById("plan-title");
  const money = new Intl.NumberFormat("uk-UA", { style: "currency", currency: "UAH" });
  const number = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 6 });
  const formatUnit = unit => unit === "kg" ? "кг" : "шт.";
  const refreshMs = 5000;
  let planId, timer, request, stores, revision;

  function element(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  }

  function clear() {
    if (content.contains(document.activeElement)) title.focus();
    content.replaceChildren();
    revision = undefined;
    stores = undefined;
  }

  function renderPlan(payload) {
    const heading = element("h3", `Збережена сума: ${money.format(payload.total)}`);
    heading.tabIndex = -1;
    content.append(heading);
    stores = payload.stores.map(group => {
      const { store } = group;
      const section = document.createElement("section");
      section.append(element("h4", `${store.chain_name} — ${store.name}`), element("p", store.pickup_hint));
      const lines = document.createElement("ul");
      const slots = new Map();
      for (const item of group.items) {
        const line = document.createElement("li");
        const unit = item.sale_unit === "kg" ? "кг" : "од. продажу";
        line.append(element("span", `${item.title}: ${number.format(item.quantity)} ${unit} × ${money.format(item.price)} = ${money.format(item.sum)}`));
        if (item.notes?.length) line.append(element("p", item.notes.join("; ")));
        if (!slots.has(item.product_key)) slots.set(item.product_key, line);
        lines.append(line);
      }
      section.append(lines);
      if (group.fee) section.append(element("p", `Доплата за видачу: ${money.format(group.fee)}`));
      section.append(element("p", `Разом у магазині: ${money.format(group.sum)}`));
      content.append(section);
      return slots;
    });
    const unavailable = payload.recipe?.shortages ?? payload.unavailable;
    if (unavailable.length) {
      const missing = document.createElement("ul");
      for (const row of unavailable) {
        missing.append(element("li", `${row.query ?? row.product_key}: ${row.reason}`));
      }
      content.append(element("h4", "Не підібрано"), missing);
    }
    if (payload.recipe) content.append(createRecipeTodo("pickup", {plan_id: planId}));
    return heading;
  }

  function explanationText(row) {
    if (row.kind === "reference") return "Довідка: чинність умови, одиницю або наявність не підтверджено.";
    const selected = `${number.format(row.selected)} ${formatUnit(row.unit)}`;
    if (row.kind === "threshold") {
      const threshold = `${number.format(row.threshold)} ${formatUnit(row.unit)}`;
      const extra = row.extra_price_unknown ? " Ціна одиниць понад поріг не підтверджена." : "";
      return `Вибрано ${selected}. Поріг «від ${threshold}» ${row.reached ? "досягнуто" : "не досягнуто"}.${extra}`;
    }
    const remaining = row.remaining ? ` Ціна залишку не підтверджена.` : "";
    const repeat = row.repeat_unknown ? " Повторення умови на решту не підтверджено." : "";
    return `Вибрано ${selected}. Повних комплектів: ${row.bundles}; поза ними: ${row.remaining} шт.${remaining}${repeat}`;
  }

  function renderExplanations(payload) {
    const groups = payload.stores.map(group => group.quantity_explanations ?? []);
    const next = JSON.stringify(groups);
    if (next === revision) return;
    revision = next;
    for (const [index, rows] of groups.entries()) {
      const slots = stores[index];
      for (const slot of slots.values()) {
        const old = slot.querySelector(".plan-conditions");
        if (!old) continue;
        if (old.contains(document.activeElement)) {
          slot.tabIndex = -1;
          slot.focus();
        }
        old.remove();
      }
      const disclosures = new Map();
      for (const row of rows) {
        const slot = slots.get(row.product_key);
        if (!slot) continue;
        let details = disclosures.get(row.product_key);
        if (!details) {
          details = document.createElement("details");
          details.className = "plan-conditions";
          details.append(element("summary", "Умова магазину, не враховано в сумі"));
          slot.append(details);
          disclosures.set(row.product_key, details);
        }
        details.append(element("p", explanationText(row)));
        if (row.text) details.append(element("p", `Текст магазину: ${row.text}`));
      }
    }
  }

  function stop() {
    clearTimeout(timer);
    request?.abort();
    request = undefined;
  }

  async function load({ focus = false } = {}) {
    stop();
    const active = new AbortController();
    request = active;
    let repeat = true;
    try {
      const response = await fetch(`api/plans/${encodeURIComponent(planId)}`, { signal: active.signal, cache: "no-store" });
      if (response.status === 404) {
        if (active.signal.aborted) return;
        repeat = false;
        clear();
        status.textContent = "План не знайдено або строк його зберігання минув.";
        return;
      }
      if (!response.ok) throw new Error();
      const payload = await response.json();
      if (active.signal.aborted) return;
      status.textContent = "";
      const heading = stores ? null : renderPlan(payload);
      renderExplanations(payload);
      if (focus) heading?.focus();
    } catch (error) {
      if (active.signal.aborted) return;
      clear();
      status.textContent = "Не вдалося відкрити збережений план. Повторюємо читання.";
    } finally {
      if (request === active) {
        request = undefined;
        if (repeat) timer = setTimeout(() => void load(), refreshMs);
      }
    }
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    planId = input.value.trim();
    clear();
    status.textContent = "Відкриваємо збережений план…";
    void load({ focus: true });
  });

  return {
    enter() { if (planId) void load(); },
    leave() { stop(); clear(); status.textContent = ""; },
  };
})();
