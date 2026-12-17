"use strict";

const packageHistory = (() => {
  const watch = document.getElementById("package-watch");
  const scope = document.getElementById("package-scope");
  const content = document.getElementById("package-content");
  const choices = document.getElementById("package-choices");
  const status = document.getElementById("package-status");
  const units = {g: "г", ml: "мл", pcs: "шт.", kg: "кг", l: "л"};
  const integer = new Intl.NumberFormat("uk");
  const money = new Intl.NumberFormat("uk", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const percent = new Intl.NumberFormat("uk", {maximumFractionDigits: 1, signDisplay: "exceptZero"});
  let request, timer, active = false, saving = false, watches = [], choicesKey = "", viewKey = "";

  function element(tag, text) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function setStatus(text) {
    if (status.textContent !== text) status.textContent = text;
  }

  function options(select, entries) {
    const value = select.value;
    select.replaceChildren(...entries.map(([key, label]) => new Option(label, key)));
    if (entries.some(([key]) => key === value)) select.value = value;
  }

  function scopes() {
    options(scope, (watches.find(item => item.product_key === watch.value)?.scopes || [])
      .map(item => [item.id, item.label]));
  }

  function size(value) {
    return value?.size_value != null ? `${integer.format(value.size_value)} ${units[value.size_unit]}` : "Невідомо";
  }

  function source(point) {
    if (!point.package) return "Невідомо";
    const {source, store_id} = point.package;
    return `${source === "public" ? "Публічне спостереження" : "MCP"} · ${store_id}`;
  }

  function witness(point) {
    const {package: pack} = point;
    const node = element("p", `${point.day}: ${size(pack)} · ${money.format(point.price)} ₴ · GTIN ${pack.gtin} · ${source(point)}`);
    if (pack.url) {
      const link = element("a", pack.title);
      link.href = pack.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      node.append(" · ", link);
    }
    return node;
  }

  function draw(data) {
    const nodes = [];
    for (const pair of data.candidates) {
      const section = element("section");
      const confirmed = pair.decision === "confirmed";
      section.append(element("h3", confirmed ? "Перехід підтверджено користувачем" : "Можливий перехід між пачками"),
        element("p", `Спільні ознаки: ${pair.identity.join(" · ")}`), witness(pair.before), witness(pair.after),
        element("p", `Зміна нетто: ${percent.format(pair.size_change)}%. Днів між спостереженнями: ${pair.gap_days}. Прогалина не доводить, що стара пачка зникла.`));
      if (confirmed) {
        const r = pair.regular;
        section.append(r ? element("p", `Звичайні ціни (${r.before_day} → ${r.after_day}): за пачку ${money.format(r.before_price)} → ${money.format(r.after_price)} ₴ (${percent.format(r.pack_change)}%); за ${units[r.unit]} ${money.format(r.before_unit_price)} → ${money.format(r.after_unit_price)} ₴ (${percent.format(r.unit_change)}%).`)
          : element("p", "Зміна звичайної ціни невідома: бракує двох зіставних публічних неакційних точок."));
      }
      for (const [decision, label] of [["confirmed", "Підтвердити пару"], ["rejected", "Відхилити пару"]]) {
        if (confirmed && decision === "confirmed") continue;
        const button = element("button", label);
        button.type = "button";
        button.addEventListener("click", () => decide(pair, decision));
        section.append(button);
      }
      nodes.push(section);
    }
    for (const pair of data.alternatives) {
      const section = element("section");
      section.append(element("h3", "Альтернативні розміри"), witness(pair.larger), witness(pair.smaller),
        element("p", "Періоди спостережень перетинаються. Це не доказ заміни."));
      nodes.push(section);
    }
    for (const version of data.versions) {
      const section = element("section");
      section.append(element("h3", `${version.product_key} · GTIN ${version.gtin || "невідомий"} · ${size(version)}`));
      if (version.inconsistent) section.append(element("p", "Цей GTIN має різні нетто. Дані потребують перевірки."));
      const table = element("table");
      const headers = table.createTHead().insertRow();
      for (const title of ["Дата", "Ціна пачки", "Ціна за одиницю", "Акція", "Джерело · магазин"]) {
        const cell = element("th", title);
        cell.scope = "col";
        headers.append(cell);
      }
      const body = table.createTBody();
      for (const point of version.points) {
        const pack = point.package;
        const row = body.insertRow();
        for (const value of [point.day, `${money.format(point.price)} ₴`,
          pack?.unit_price != null ? `${money.format(pack.unit_price)} ₴/${units[pack.unit_price_unit]}` : "Невідомо",
          ({yes: "Так", no: "Ні"})[pack?.promotion] || "Невідомо", source(point)]) row.insertCell().textContent = value;
      }
      section.append(table);
      nodes.push(section);
    }
    content.replaceChildren(...nodes);
  }

  async function load(notice = "") {
    if (!active || saving || document.hidden) return;
    request?.abort();
    const controller = request = new AbortController();
    const {signal} = controller;
    try {
      const response = await fetch("api/packages", {signal});
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (signal.aborted) return;
      choices.hidden = !data.enabled || !data.watches.length;
      const next = JSON.stringify(data.watches);
      if (next !== choicesKey) {
        watches = data.watches;
        options(watch, watches.map(item => [item.product_key, `${item.title} · ${item.product_key}`]));
        scopes();
        choicesKey = next;
      }
      if (choices.hidden || !scope.value) {
        content.replaceChildren();
        viewKey = "";
        setStatus(!data.enabled ? "Історію фасування вимкнено. Її можна ввімкнути в налаштуваннях аналізу знижок." :
          !watches.length ? "Немає товарів під стеженням." : "Для цього товару ще немає власних спостережень.");
        return;
      }
      const query = new URLSearchParams({product_key: watch.value, scope_id: scope.value});
      const details = await fetch(`api/packages/history?${query}`, {signal});
      if (!details.ok) throw new Error();
      const result = await details.json();
      if (signal.aborted) return;
      const signature = `${query}:${JSON.stringify(result)}`;
      if (signature !== viewKey) {
        draw(result);
        viewKey = signature;
      }
      if (notice || !status.textContent.startsWith("Докази змінилися")) setStatus(notice);
    } catch {
      if (signal.aborted) return;
      content.replaceChildren();
      viewKey = "";
      setStatus("Не вдалося завантажити історію фасування. Спробуємо ще раз.");
    }
  }

  async function decide(pair, decision) {
    if (saving || !active) return;
    saving = true;
    request?.abort();
    const {signal} = request = new AbortController();
    const data = {product_key: watch.value, scope_id: scope.value, before_gtin: pair.before_gtin,
      after_gtin: pair.after_gtin, evidence: pair.evidence, decision};
    let notice = "Не вдалося зберегти рішення.";
    try {
      const response = await fetch("api/packages/decision", {
        method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data), signal,
      });
      if (response.ok) notice = decision === "confirmed" ? "Пару підтверджено." : "Пару відхилено.";
      else if (response.status === 409) notice = "Докази змінилися. Перевірте оновлену історію, перш ніж підтвердити пару.";
    } catch {
      // Залишаємо повідомлення про помилку запиту, якщо користувач не покинув розділ.
    } finally {
      if (!signal.aborted) {
        saving = false;
        await load(notice);
        status.focus();
      }
    }
  }

  function change() {
    request?.abort();
    saving = false;
    viewKey = "";
    content.replaceChildren();
    setStatus("Завантажуємо історію фасування…");
    void load();
  }

  watch.addEventListener("change", () => { scopes(); change(); });
  scope.addEventListener("change", change);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) void load(); });
  return {
    enter() {
      if (active) return;
      active = true;
      setStatus("Завантажуємо історію фасування…");
      void load();
      timer = setInterval(() => void load(), 5000);
    },
    leave() {
      active = false;
      saving = false;
      clearInterval(timer);
      request?.abort();
      viewKey = "";
      content.replaceChildren();
      choices.hidden = true;
    },
  };
})();
