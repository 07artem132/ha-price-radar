"use strict";

const catalogAdmin = document.getElementById("catalog-admin");
if (!document.body.classList.contains("public-catalog")) {
  const forms = Array.from(catalogAdmin.querySelectorAll("form"));
  const [settingsForm, registryForm, resetForm, storageForm] = forms;
  const storageNote = document.getElementById("catalog-storage-note");
  const mib = 1024 * 1024;
  let storage;
  const status = document.getElementById("catalog-admin-status");
  const resetSummary = document.getElementById("catalog-reset-summary");
  const search = document.getElementById("scope-search");
  const tree = document.getElementById("scope-tree");
  const summary = document.getElementById("scope-summary");
  const projection = document.getElementById("scope-projection");
  const save = document.getElementById("scope-save");
  const revert = document.getElementById("scope-revert");
  const saveStatus = document.getElementById("scope-save-status");
  const mode = settingsForm.elements.mode;
  const rows = new Map();
  const open = new Set();
  let busy = false;
  let settings, registry, reset, included, excluded, previewRequest;
  catalogAdmin.hidden = false;

  async function request(name, data, signal) {
    const response = await fetch(new URL(`products/catalog/${name}`, document.baseURI), {
      signal, cache: "no-store",
      ...(data === undefined ? {} : {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
      }),
    });
    if (!response.ok) throw new Error("catalog", { cause: response.status });
    return response.json();
  }

  function report(error) {
    status.textContent = ({
      400: "Перевірте формат даних і підтвердьте зміни.",
      403: "Home Assistant не підтвердив права адміністратора. Зміни не збережено.",
      409: "Хтось уже змінив налаштування. Закрийте й знову відкрийте цей розділ, щоб оновити дані.",
    })[error.cause] ?? "Не вдалося підтвердити дію. Закрийте й знову відкрийте цей розділ.";
  }

  function showReset() {
    const shortenings = Object.values(reset.shortenings);
    resetSummary.textContent = reset.changed
      ? (shortenings.length
          ? `Історію буде скорочено до ${Math.min(...shortenings)} днів. Усі змінені параметри add-on буде скинуто.`
          : "Буде скинуто всі змінені параметри add-on, зокрема вибір категорій і винятки.")
      : "Немає змінених параметрів для скидання.";
    resetForm.elements.confirm.checked = false;
    resetForm.elements.confirm.disabled = !reset.changed;
  }

  async function perform(action) {
    if (busy) return;
    busy = true;
    status.textContent = "Перевіряємо права й налаштування…";
    for (const form of forms) form.querySelector("fieldset").disabled = true;
    try {
      await action();
    } catch (error) {
      report(error);
    } finally {
      settingsForm.querySelector("fieldset").disabled = !settings;
      registryForm.querySelector("fieldset").disabled = !registry;
      resetForm.querySelector("fieldset").disabled = !reset?.changed;
      storageForm.querySelector("fieldset").disabled = !storage;
      busy = false;
      if (requestedCategory) focusCategory();
    }
  }

  // Перехід з чеків лише знаходить чинну категорію в редакторі. Режим і чернетку не змінюємо.
  let requestedCategory;
  function focusCategory() {
    if (busy) return;
    const row = rows.get(requestedCategory);
    requestedCategory = undefined;
    if (!catalogAdmin.open || catalogAdmin.closest("[hidden]") || !settings) return;
    if (!row) {
      status.textContent = "Цієї категорії вже немає в чинному довіднику.";
      return;
    }
    search.value = "";
    for (let item = row; item.parent; item = rows.get(item.parent)) open.add(item.parent);
    filterTree();
    row.control.focus({ preventScroll: true });
    row.control.scrollIntoView({ block: "center" });
  }

  document.addEventListener("catalog-focus-category", event => {
    requestedCategory = event.detail;
    if (catalogAdmin.open) focusCategory();
    else catalogAdmin.open = true;
  });

  function filterTree() {
    const query = search.value.trim().toLocaleLowerCase("uk");
    const matches = new Set();
    if (query) {
      for (const row of rows.values()) {
        if (!row.title.toLocaleLowerCase("uk").includes(query)) continue;
        for (let item = row; item; item = rows.get(item.parent)) matches.add(item.key);
        const descendants = [...row.children];
        for (const child of descendants) {
          matches.add(child.key);
          descendants.push(...rows.get(child.key).children);
        }
      }
    }
    for (const row of rows.values()) {
      const parent = rows.get(row.parent);
      const expanded = open.has(row.key);
      row.node.hidden = query ? !matches.has(row.key) : !!parent && (parent.node.hidden || !open.has(row.parent));
      if (row.toggle) {
        row.toggle.setAttribute("aria-expanded", String(query ? row.children.some(child => matches.has(child.key)) : expanded));
      }
    }
    document.getElementById("scope-none").hidden = !query || !!matches.size;
  }

  function buildTree(categories) {
    rows.clear();
    tree.replaceChildren();
    const groups = new Map();
    for (const item of categories) {
      if (!groups.has(item.parent)) groups.set(item.parent, []);
      groups.get(item.parent).push(item);
    }
    function append(category, depth) {
      const { key, title } = category;
      const children = groups.get(key) ?? [];
      const node = document.createElement("div");
      node.className = "scope-node";
      node.style.setProperty("--depth", depth);
      const label = document.createElement("div");
      const toggle = children.length ? document.createElement("button") : null;
      if (toggle) {
        toggle.type = "button";
        toggle.textContent = title;
        toggle.addEventListener("click", () => {
          if (search.value.trim()) {
            search.value = "";
            for (let item = category; item; item = rows.get(item.parent)) open.add(item.key);
          } else if (open.has(key)) open.delete(key);
          else open.add(key);
          filterTree();
        });
        label.append(toggle);
      } else {
        const name = document.createElement("label");
        name.htmlFor = `scope-${key}`;
        name.textContent = title;
        label.append(name);
      }
      const state = document.createElement("small");
      state.id = `scope-state-${key}`;
      label.append(state);
      const control = document.createElement("select");
      control.id = `scope-${key}`;
      control.setAttribute("aria-label", title);
      control.setAttribute("aria-describedby", state.id);
      control.add(new Option(category.parent ? "Як у групі" : "Типово", "inherit"));
      control.add(new Option("Збирати", "include"));
      control.add(new Option("Не збирати", "exclude"));
      control.addEventListener("change", () => {
        if (mode.value === "selected") {
          if (control.value === "include") included.add(key);
          else included.delete(key);
        }
        if (control.value === "exclude") excluded.add(key);
        else excluded.delete(key);
        void preview();
      });
      node.append(label, control);
      tree.append(node);
      rows.set(key, { ...category, children, node, toggle, control, state });
      for (const child of children) append(child, depth + 1);
    }
    for (const category of groups.get(null) ?? []) append(category, 0);
    filterTree();
  }

  function updateControls() {
    const selected = mode.value === "selected";
    for (const [key, { control }] of rows) {
      control.options[1].hidden = control.options[1].disabled = !selected;
      control.value = excluded.has(key) ? "exclude" : selected && included.has(key) ? "include" : "inherit";
    }
  }

  function showOnline({ enabled, sources }) {
    const panel = document.getElementById("scope-online");
    panel.hidden = !sources.length;
    panel.querySelector(".scope-off").hidden = enabled;
    const list = panel.querySelector("dl");
    list.replaceChildren();
    for (const source of sources) {
      const row = document.createElement("div");
      addLine(row, "dt", source.title);
      const total = source.eligible + source.outside_scope + source.missing_category + source.empty_scope;
      const details = [`До перевірки: ${source.eligible} з ${total}`];
      if (source.outside_scope) details.push(`Поза вибором: ${source.outside_scope}`);
      if (source.missing_category) details.push(`Без підтвердженої категорії: ${source.missing_category}`);
      if (source.empty_scope) details.push("Немає дозволених категорій");
      addLine(row, "dd", details.join(" · "));
      list.append(row);
    }
  }

  function showChains(view, names) {
    const messages = {
      full_store_inventory_unverified: "Весь магазин не підтверджено. Скористайтеся режимом «Збирати лише вибране».",
      selected_roots_unverified: "Для вибраних груп немає підтверджених розділів. Запитів не буде.",
      empty_scope: "Немає дозволених категорій.",
    };
    const chains = document.getElementById("scope-chains");
    document.getElementById("scope-no-stores").hidden = !!view.chains.length;
    showOnline(view.online);
    document.getElementById("scope-off").hidden = !view.chains.some(source => !source.enabled && !source.reason)
      && (!view.online.sources.length || view.online.enabled);
    document.getElementById("scope-limit").hidden = !view.restricted || !(view.chains.some(source => !source.reason)
      || view.online.sources.some(source => source.eligible));
    chains.replaceChildren(...view.chains.map(source => {
      const row = document.createElement("div");
      const heading = document.createElement("dt");
      heading.textContent = source.name;
      if (!source.enabled) {
        const off = document.createElement("span");
        off.className = "scope-off";
        off.textContent = " · збір вимкнено";
        heading.append(off);
      }
      const info = document.createElement("dd");
      if (source.reason) {
        info.textContent = messages[source.reason] ?? "Тільки пошук і стеження. Фоновий обхід не підтримується.";
      } else if (!view.restricted) {
        info.textContent = "Усі категорії магазину.";
      } else {
        const label = source.showcase
          ? (source.direct_groups ? "Вітрина · окремі групи" : "Вітрина · спільний розділ")
          : (source.direct_groups ? "Сторінки груп" : "Розпізнаємо");
        if (source.groups.length > 4) {
          const more = document.createElement("details");
          addLine(more, "summary", label + " · груп: " + source.groups.length);
          addLine(more, "p", names(source.groups));
          info.append(more);
        } else {
          info.textContent = label + ": " + names(source.groups) + ".";
        }
      }
      row.append(heading, info);
      return row;
    }));
  }

  function showImpact(view) {
    const labels = { accepted: "Дозволено", excluded: "Виключено", unselected: "Поза вибором", unclassified: "Частково" };
    for (const item of view.categories) {
      const row = rows.get(item.key);
      row.node.dataset.outcome = item.outcome;
      row.state.textContent = item.outcome === "excluded" && !excluded.has(item.key)
        ? "Виключено з батьківською групою" : labels[item.outcome];
    }
    const names = keys => Array.from(keys, key => rows.get(key)?.title ?? key).join(", ");
    summary.textContent = view.empty ? "Збір не запускатиметься: немає дозволених категорій."
      : mode.value === "selected" ? "Лише вибрані категорії" : excluded.size ? "Усі категорії, крім винятків" : "Усі категорії";
    document.getElementById("scope-includes").textContent = mode.value === "selected" && included.size
      ? `Вибрано: ${names(included)}.` : "";
    document.getElementById("scope-excludes").textContent = excluded.size ? `Не збирати: ${names(excluded)}.` : "";
    showChains(view, names);
    const watches = document.getElementById("scope-watches");
    watches.hidden = !view.watches.length;
    watches.querySelector("ul").replaceChildren(...view.watches.map(title => {
      const item = document.createElement("li");
      item.textContent = title;
      return item;
    }));
  }

  function draft() {
    return { revision: settings.revision, collection_mode: mode.value,
      included_categories: [...included].sort(), excluded_categories: [...excluded].sort() };
  }

  async function preview({ initial = false } = {}) {
    previewRequest?.abort();
    const controller = previewRequest = new AbortController();
    const data = draft();
    const dirty = data.collection_mode !== settings.collection_mode ||
      data.included_categories.join(",") !== settings.included_categories.join(",") ||
      data.excluded_categories.join(",") !== settings.excluded_categories.join(",");
    save.disabled = true;
    revert.disabled = !dirty;
    saveStatus.textContent = "";
    status.textContent = "";
    projection.hidden = true;
    summary.textContent = "Перевіряємо вибір…";
    updateControls();
    try {
      const view = await request("scope", data, controller.signal);
      if (controller !== previewRequest) return;
      if (initial || !rows.size) {
        buildTree(view.categories);
        updateControls();
      }
      showImpact(view);
      projection.hidden = false;
      save.disabled = !dirty;
    } catch (error) {
      if (controller !== previewRequest) return;
      summary.textContent = "Обсяг збору не підтверджено.";
      report(error);
    }
  }

  function restore(initial = false) {
    mode.value = settings.collection_mode;
    included = new Set(settings.included_categories);
    excluded = new Set(settings.excluded_categories);
    return preview({ initial });
  }

  function showStorage() {
    storageForm.elements.quota.value = storage.quota_bytes === null ? "" : storage.quota_bytes / mib;
    storageForm.elements.reserve.value = storage.reserve_bytes === null ? "" : storage.reserve_bytes / mib;
    const size = storage.database_bytes === null ? "Розмір невідомий." : `База займає ${Math.ceil(storage.database_bytes / mib)} МіБ.`;
    const blocked = storage.reason === "storage_insufficient" ? "Збір призупинено: замало вільного місця."
      : storage.reason ? "Збір призупинено до підтвердження доступного місця." : "Запас підтверджено.";
    storageNote.textContent = `${size} ${blocked}`;
  }

  storageForm.addEventListener("submit", event => {
    event.preventDefault();
    void perform(async () => {
      const { quota, reserve } = storageForm.elements;
      storage = await request("storage", {
        revision: storage.revision, quota_bytes: quota.valueAsNumber * mib, reserve_bytes: reserve.valueAsNumber * mib,
      });
      showStorage();
      status.textContent = "Квоту та резерв збережено.";
      document.dispatchEvent(new Event("catalog-storage-changed"));
    });
  });

  async function load() {
    previewRequest?.abort();
    settings = registry = reset = storage = undefined;
    projection.hidden = true;
    summary.textContent = "";
    save.disabled = revert.disabled = true;
    document.getElementById("scope-watches").hidden = true;
    document.querySelector("#scope-watches ul").replaceChildren();
    [settings, registry, reset, storage] = await Promise.all([
      request("settings"), request("registry"), request("reset"), request("storage"),
    ]);
    showStorage();
    registryForm.elements.categories.value = JSON.stringify(registry.categories, null, 2);
    showReset();
    await restore(true);
  }

  const coverage = document.getElementById("catalog-coverage");
  const range = document.getElementById("catalog-coverage-days");
  const coverStatus = document.getElementById("catalog-coverage-note");
  const dates = document.getElementById("catalog-coverage-dates");
  const dayLabel = new Intl.DateTimeFormat("uk-UA", { day: "numeric", month: "long", timeZone: "Europe/Kiev" });
  const outcomes = {
    complete: "Завершено", missed: "Пропущено", unsupported: "Не підтримується", running: "Збір триває",
    pending: "Заплановано", paused: "Призупинено",
  };
  const reasons = {
    scheduler_missed: "планувальник не запустився", attempt_budget: "не вистачає спроб",
    time_budget: "недостатньо часу", count_unknown: "обсяг невідомий", deadline: "вікно завершилося",
    host_budget_exhausted: "спроби хоста вичерпано", chain_budget_exhausted: "спроби мережі вичерпано",
    storage_unknown: "квоту БД не підтверджено", storage_insufficient: "недостатньо місця в БД",
    quarantine_sku_drop: "підозріле зменшення кількості товарів",
    quarantine_valid_price_share_drop: "підозріле зменшення частки дійсних цін",
    quarantine_rejected: "обхід у карантині відхилено адміністратором",
    completion_after_deadline: "завершено запізно", host_paused: "джерело на паузі",
    unavailable: "джерело недоступне", unsupported: "обхід не підтверджено",
    empty_scope: "усі розділи магазину поза вибором",
  };
  let coverageRequest;
  function addLine(parent, tag, text) {
    const row = document.createElement(tag);
    row.textContent = text;
    parent.append(row);
  }
  async function showCoverage() {
    coverageRequest?.abort();
    if (!coverage.open) return;
    const current = coverageRequest = new AbortController();
    dates.replaceChildren();
    coverStatus.textContent = "Читаємо журнал…";
    try {
      const result = await request(`coverage?days=${range.value}`, undefined, current.signal);
      if (current.signal.aborted) return;
      const { full, sample } = result.modes;
      coverStatus.textContent = [`За ${result.days} днів`,
        `повних публікацій — ${full.complete}`, `завершених вибірок — ${sample.complete}`,
        `пропущених цілей — ${full.missed + sample.missed}`,
        `непідтримуваних — ${full.unsupported + sample.unsupported}`,
        `без запуску — ${result.scheduler_missed_windows}`,
        `з невідомим складом — ${result.unknown_target_windows}`,
        `днів без відомого розкладу — ${result.unknown_schedule_days.length}`].join(" · ");
      for (const window of result.windows.reverse()) {
        const section = document.createElement("details");
        const date = dayLabel.format(new Date(window.window_start));
        const state = !window.targets_known ? "склад невідомий" : window.scheduler_missed ? "без запуску"
          : `завершено ${window.targets.filter(t => t.status === "complete").length} із ${window.targets.length}`;
        addLine(section, "summary", `${date} · ${state}`);
        for (const item of window.targets) {
          const reason = item.reason || item.forecast_reason;
          const parts = [item.target_id, item.mode === "full" ? "повний обхід" : "вибірка", outcomes[item.status],
            `Спроб: ${item.attempts}`, `Сторінок: ${item.pages}`];
          if (reason && item.status !== "complete") parts.push(reasons[reason] || `Причина: ${reason}`);
          if (item.deficit_attempts) parts.push(`Бракує спроб: ${item.deficit_attempts}`);
          if (item.deficit_seconds) parts.push(`Бракує часу: ${Math.ceil(item.deficit_seconds)} с`);
          addLine(section, "p", parts.join(" · "));
        }
        dates.append(section);
      }
    } catch {
      if (!current.signal.aborted) coverStatus.textContent = "Не вдалося отримати журнал. Перевірте доступ адміністратора.";
    }
  }
  coverage.addEventListener("toggle", showCoverage);
  range.addEventListener("change", showCoverage);
  document.getElementById("catalog-coverage-refresh").addEventListener("click", showCoverage);
  document.addEventListener("catalog-review-decided", showCoverage);
  document.addEventListener("online-selection-changed", () => {
    if (catalogAdmin.open && settings && !busy) void preview();
  });

  catalogAdmin.addEventListener("toggle", () => {
    if (catalogAdmin.open) void perform(load);
  });
  // Нативний details можна відкрити, доки виконується попередній defer-скрипт.
  if (catalogAdmin.open) void perform(load);
  search.addEventListener("input", filterTree);
  search.addEventListener("keydown", event => { if (event.key === "Enter") event.preventDefault(); });
  for (const input of mode) input.addEventListener("change", () => void preview());
  revert.addEventListener("click", () => void restore());
  settingsForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (save.disabled) return;
    void perform(async () => {
      settings = await request("settings", draft());
      document.dispatchEvent(new Event("catalog-scope-changed"));
      save.disabled = revert.disabled = true;
      saveStatus.textContent = "Вибір збережено в Home Assistant.";
      status.textContent = "";
      reset = await request("reset");
      showReset();
    });
  });
  registryForm.addEventListener("submit", (event) => {
    event.preventDefault();
    void perform(async () => {
      let categories;
      try {
        categories = JSON.parse(registryForm.elements.categories.value);
      } catch {
        throw new Error("categories", { cause: 400 });
      }
      registry = await request("registry", { revision: registry.revision, reason: registryForm.elements.reason.value, categories });
      registryForm.elements.reason.value = "";
      status.textContent = "Чернетку довідника збережено. Чинний довідник не змінено.";
    });
  });
  resetForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!resetForm.elements.confirm.checked) return;
    void perform(async () => {
      await request("reset", { revision: reset.revision, confirm_retention: reset.shortenings });
      document.dispatchEvent(new Event("catalog-scope-changed"));
      await load();
      status.textContent = "Загальні налаштування add-on скинуто.";
    });
  });
}
