"use strict";

function createPriceTargetView(section) {
  const one = selector => section.querySelector(selector);
  const editor = one("#targets-editor");
  const draft = one("#targets-draft");
  const controls = editor.elements;
  const status = one("#targets-status");
  const editorStatus = one("#targets-editor-status");
  const globalToggle = one("#targets-switch");
  const reload = one("#targets-reload");
  const newButton = one("#targets-new");
  const addRow = one("#targets-add-row");
  const items = one("#targets-items");
  const stores = one("#targets-stores");
  const confirmation = one("#targets-confirm-import");
  const list = one("#targets-list");
  const endpoint = "api/price-targets";
  const units = { kg: "кг", l: "л", pcs: "шт.", pack: "упаковок", list: "список" };
  const states = { above: "Вище", at_or_below: "Досягнуто", incomplete: "Неповно", disabled: "Вимкнено" };
  const pickupModes = { shelf: "Покупка з полиці", online_pickup: "Замовлення онлайн із самовивозом" };
  const reasons = {
    watch_unavailable: "Стеження більше не активне", store_unavailable: "Магазин більше не вибраний",
    incompatible_unit: "Одиниця не сумісна зі стеженням", unknown_unit: "Немає підтвердженого фасування або міри",
    collection_error: "Не вдалося перевірити пропозиції", stale: "Сплив строк дії даних",
    unknown_stock: "Не підтверджено потрібну наявність", unknown_pickup: "Не підтверджено умови видачі",
    insufficient_coverage: "Бракує чинних даних для повної оцінки", calculation_limit: "Не вдалося довести повний мінімум",
    invalid_name: "Введіть назву цілі", invalid_threshold: "Введіть позитивну межу з точністю до копійки",
    invalid_amount: "Перевірте кількість: до трьох знаків після коми, лише цілі штуки й упаковки",
    invalid_store_count: "Виберіть від одного до шести магазинів",
    invalid_item_count: "Список має містити від однієї до 30 позицій", duplicate_watch: "Кожне стеження має бути окремою позицією",
    plan_unavailable: "План не знайдено або строк його зберігання минув. Складіть список вручну.",
    plan_has_no_draft: "Цей план збережено без вихідних позицій. Складіть список вручну.",
  };
  const formatter = new Intl.DateTimeFormat("uk-UA", { dateStyle: "short", timeStyle: "short" });
  const storeKey = ({ chain, store_id }) => JSON.stringify([chain, store_id]);
  const blank = () => ({ watch_id: null, unit: "kg", amount: "1" });
  let choices;
  let policy;
  let targets = [];
  let selection;
  let editing;
  let imported = false;
  let busy = false;

  function element(tag, text) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    return node;
  }

  function button(text, callback) {
    const node = element("button", text);
    node.type = "button";
    node.addEventListener("click", callback);
    return node;
  }

  function labelled(text, control) {
    const label = element("label", text + " ");
    label.append(control);
    return label;
  }

  function option(value, text) {
    const node = element("option", text);
    node.value = value;
    return node;
  }

  async function json(path = "", method = "GET", payload) {
    const response = await fetch(endpoint + path, {
      method,
      ...(payload === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }),
      cache: "no-store",
    });
    if (response.status === 204) return;
    if (!response.ok) {
      const { error } = await response.json().catch(() => ({}));
      throw Object.assign(new Error(error), { status: response.status });
    }
    return response.json();
  }

  function showError(error, fallback) {
    return reasons[error.message] ?? fallback;
  }

  function storeLabel(store) {
    const known = choices.stores.find(value => storeKey(value) === storeKey(store));
    return known ? [known.name || known.chain, known.address].filter(Boolean).join(" · ") : `${store.chain} · ${store.store_id}`;
  }

  function issueText(issue) {
    const watch = issue.watch_id == null ? "" : choices.watches.find(row => row.id === issue.watch_id)?.title ?? `№${issue.watch_id}`;
    return [reasons[issue.code] ?? "Причину не визначено", watch, issue.store_id && storeLabel(issue)].filter(Boolean).join(" · ");
  }

  function formatAmount({ amount_uah, unit }) {
    return `${amount_uah.replace(".", ",")} ₴ за ${units[unit]}`;
  }

  function renderList() {
    list.replaceChildren();
    let focus;
    for (const target of targets) {
      const evaluation = target.evaluation;
      const row = element("li");
      row.tabIndex = -1;
      if (target.id === selection) focus = row;
      const unit = target.kind === "list" ? "list" : target.unit;
      row.append(element("h3", target.name), element("p", `${states[evaluation.status]} · Межа ${formatAmount({ amount_uah: target.threshold_uah, unit })}`));
      if (target.initial_below) row.append(element("p", "На межі або нижче; початкову ціну зафіксовано."));
      if (evaluation.amount_uah != null) {
        const caption = target.kind === "list" ? "Поточна оцінка закупівлі" : "Поточна ціна";
        row.append(element("p", `${caption}: ${formatAmount(evaluation)} · ${formatter.format(new Date(evaluation.observed_at))}`));
        const places = evaluation.stores ?? (evaluation.store ? [evaluation.store] : []);
        const location = [places.map(storeLabel).join("; "), pickupModes[evaluation.pickup_mode]].filter(Boolean);
        if (location.length) row.append(element("p", location.join(" · ")));
      } else if (target.last_complete) {
        const observed = formatter.format(new Date(target.last_complete.observed_at));
        row.append(element("p", `Остання повна оцінка (не чинна): ${formatAmount(target.last_complete)} · ${observed}`));
      }
      if (evaluation.issues?.length) {
        const problems = element("ul");
        for (const issue of evaluation.issues) problems.append(element("li", issueText(issue)));
        row.append(problems);
      } else if (target.issue.code !== "insufficient_coverage") {
        row.append(element("p", issueText(target.issue)));
      }
      row.append(button("Редагувати", () => begin(target)), button("Видалити", () => void remove(target)));
      list.append(row);
    }
    selection = null;
    if (focus && !section.hidden) {
      focus.focus({ preventScroll: true });
      focus.scrollIntoView({ block: "nearest" });
    }
    list.hidden = !targets.length;
  }

  function renderStores(selected) {
    const active = new Set(choices.stores.map(storeKey));
    stores.replaceChildren();
    for (const place of [...choices.stores, ...selected.filter(row => !active.has(storeKey(row)))]) {
      const input = element("input");
      input.type = "checkbox";
      input.value = storeKey(place);
      input.checked = selected.some(row => storeKey(row) === input.value);
      const known = active.has(input.value);
      stores.append(labelled(known ? storeLabel(place) : `Недоступний магазин: ${storeLabel(place)}`, input));
    }
    if (!stores.childElementCount) stores.append(element("p", "Спочатку виберіть магазини в налаштуваннях Home Assistant."));
  }

  function formStores() {
    return Array.from(stores.querySelectorAll("input:checked"), ({ value }) => {
      const [chain, store_id] = JSON.parse(value);
      return { chain, store_id };
    });
  }

  function formRows() {
    return Array.from(items.children, row => ({
      watch_id: Number(row.querySelector("[data-watch]").value) || null,
      unit: row.querySelector("[data-unit]").value,
      amount: row.querySelector("input")?.value ?? "1",
      label: row.dataset.label,
    }));
  }

  function renderRows(rows) {
    const fixed = controls.kind.value === "list";
    items.replaceChildren();
    for (const [index, item] of (fixed ? rows : rows.slice(0, 1)).entries()) {
      const row = element("div");
      if (item.label) {
        row.dataset.label = item.label;
        row.append(element("p", `З плану: ${item.label}`));
      }
      const watch = element("select");
      watch.dataset.watch = "";
      watch.required = true;
      watch.append(option("", "Виберіть активне стеження"));
      for (const choice of choices.watches) watch.append(option(choice.id, `${choice.title} · №${choice.id}`));
      if (item.watch_id != null && !choices.watches.some(choice => choice.id === item.watch_id)) {
        watch.append(option(item.watch_id, `Недоступне стеження №${item.watch_id}`));
      }
      watch.value = item.watch_id ?? "";
      const unit = element("select");
      unit.dataset.unit = "";
      for (const key of fixed ? ["pack", "pcs", "kg", "l"] : ["kg", "l", "pcs"]) unit.append(option(key, units[key]));
      unit.value = !fixed && item.unit === "pack" ? "kg" : item.unit;
      row.append(labelled(`Стеження ${index + 1}`, watch), labelled("Одиниця", unit));
      if (fixed) {
        const amount = element("input");
        amount.value = item.amount;
        amount.required = true;
        amount.inputMode = "decimal";
        row.append(labelled("Кількість", amount));
        if (rows.length > 1) row.append(button("Прибрати позицію", () => {
          renderRows(formRows().filter((_, i) => i !== index));
          (items.children[index] ?? items.lastElementChild)?.querySelector("select")?.focus();
        }));
      }
      items.append(row);
    }
    addRow.hidden = !fixed;
    addRow.disabled = rows.length >= 30;
  }

  function begin(target, draftRows) {
    if (busy && draftRows == null) return;
    editing = target ?? null;
    imported = draftRows != null;
    editor.hidden = false;
    editorStatus.textContent = "";
    one("#targets-editor-title").textContent = target ? "Редагування цілі" : "Нова ціль";
    controls.name.value = target?.name ?? "";
    controls.kind.value = target?.kind ?? (imported ? "list" : "unit");
    controls.kind.disabled = imported;
    controls.threshold.value = target?.threshold_uah ?? "";
    controls.enabled.checked = target?.enabled ?? true;
    controls.confirm.checked = false;
    confirmation.hidden = !imported;
    renderStores(target?.stores ?? []);
    renderRows(draftRows ?? target?.items ?? (target ? [target] : [blank()]));
    if (!section.hidden) controls.name.focus();
  }

  async function load() {
    const [result, context, current] = await Promise.all([json(), json("/context"), json("/settings")]);
    targets = result.targets;
    choices = context;
    policy = current;
    globalToggle.setAttribute("aria-checked", String(policy.enabled));
    renderList();
    if (!editor.hidden) {
      renderStores(formStores());
      renderRows(formRows());
    }
  }

  async function run(operation, fallback, output = status) {
    if (busy) return;
    busy = true;
    output.textContent = "";
    globalToggle.disabled = reload.disabled = newButton.disabled = true;
    try {
      await operation();
    } catch (error) {
      output.textContent = showError(error, fallback);
    } finally {
      busy = false;
      reload.disabled = false;
      newButton.disabled = !choices;
      globalToggle.disabled = !policy;
    }
  }

  async function remove(target) {
    if (busy || !window.confirm(`Видалити ціль «${target.name}»?`)) return;
    await run(async () => {
      let message = "Ціль видалено.";
      try {
        await json(`/${target.id}?revision=${target.revision}`, "DELETE");
      } catch (error) {
        if (![404, 409].includes(error.status)) throw error;
        message = "Ціль змінилася. Перечитайте її перед видаленням.";
      }
      await load();
      status.textContent = message;
    }, "Не вдалося видалити ціль.");
  }

  async function importDraft(plan) {
    await run(async () => {
      if (!choices) await load();
      const { items: draftRows } = await json(`/draft/${encodeURIComponent(plan)}`);
      begin(null, draftRows);
      status.textContent = "Чернетку завантажено. Прив’яжіть непов’язані позиції, виберіть магазини та перевірте кількості.";
    }, "Не вдалося прочитати план. Складіть список вручну.");
  }

  editor.addEventListener("submit", event => {
    event.preventDefault();
    if (busy) return;
    const kind = controls.kind.value;
    const rows = formRows();
    const scope = formStores();
    const money = value => value.trim().replace(",", ".");
    if (imported && !controls.confirm.checked) {
      editorStatus.textContent = "Підтвердьте склад і кількості чернетки.";
      controls.confirm.focus();
      return;
    }
    const existingRows = editing?.items ?? (editing ? [editing] : []);
    if (rows.some(row => !choices.watches.some(watch => watch.id === row.watch_id) &&
      !existingRows.some(watch => watch.watch_id === row.watch_id && watch.unit === row.unit))) {
      editorStatus.textContent = "Для кожної позиції явно виберіть активне стеження.";
      return;
    }
    if (scope.some(place => !choices.stores.some(store => storeKey(store) === storeKey(place)) &&
      !editing?.stores.some(store => storeKey(store) === storeKey(place)))) {
      editorStatus.textContent = "Зніміть вибір недоступного магазину й за потреби виберіть інший.";
      return;
    }
    const first = rows[0];
    const payload = { name: controls.name.value, kind, enabled: controls.enabled.checked,
      threshold_uah: money(controls.threshold.value), stores: scope,
      ...(kind === "unit" ? { watch_id: first.watch_id, unit: first.unit }
        : { items: rows.map(({ watch_id, unit, amount }) => ({ watch_id, unit, amount: money(amount) })) }),
      ...(editing ? { revision: editing.revision } : {}),
    };
    const fields = editor.firstElementChild;
    fields.disabled = true;
    void run(async () => {
      try {
        const saved = await json(editing ? `/${editing.id}` : "", editing ? "PUT" : "POST", payload);
        editor.hidden = true;
        selection = saved.id;
        await load();
        status.textContent = "Ціль збережено.";
      } catch (error) {
        if (error.status !== 409 && !(editing && error.status === 404)) throw error;
        await load();
        if (editing) {
          editing = targets.find(row => row.id === editing.id) ?? null;
          editorStatus.textContent = editing
            ? "Ціль змінилася. Актуальний запис перечитано; перевірте його та явно збережіть свою правку ще раз."
            : "Ціль видалено під час редагування. Введене збережено у формі; можна явно створити нову ціль.";
        } else {
          editorStatus.textContent = "Дані змінилися. Перевірте актуальні стеження та магазини й збережіть ще раз.";
        }
      }
    }, "Не вдалося зберегти ціль. Перевірте межу, магазини та позиції.", editorStatus)
      .finally(() => { fields.disabled = false; });
  });

  controls.kind.addEventListener("change", () => renderRows(formRows()));
  addRow.addEventListener("click", () => {
    renderRows([...formRows(), blank()]);
    items.lastElementChild.querySelector("select").focus();
  });
  newButton.addEventListener("click", () => begin(null));
  one("#targets-cancel").addEventListener("click", () => { editor.hidden = true; newButton.focus(); });
  reload.addEventListener("click", () => void run(load, "Не вдалося оновити цілі."));
  draft.addEventListener("submit", event => {
    event.preventDefault();
    void importDraft(draft.elements.plan.value.trim());
  });
  globalToggle.addEventListener("click", () => void run(async () => {
    try {
      await json("/settings", "POST", { enabled: !policy.enabled, revision: policy.revision });
      await load();
      status.textContent = policy.enabled ? "Оцінювання й сповіщення увімкнено." : "Оцінювання й сповіщення вимкнено. Цілі збережено.";
    } catch (error) {
      if (error.status !== 409) throw error;
      await load();
      status.textContent = "Налаштування змінилися. Актуальний стан перечитано; за потреби перемкніть ще раз.";
    }
  }, "Не вдалося змінити налаштування цілей."));

  return {
    enter(params) {
      selection = params?.get("target");
      const plan = params?.get("plan_id");
      if (plan) {
        draft.elements.plan.value = plan;
        void importDraft(plan);
      } else {
        void run(load, "Не вдалося завантажити цілі.");
      }
    },
    leave() { selection = null; },
  };
}
