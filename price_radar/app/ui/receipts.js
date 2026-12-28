"use strict";

function createReceiptView(section, navigate) {
  const get = id => section.querySelector(`#${id}`);
  const sync = get("receipts-sync");
  const accountStatus = get("receipts-account");
  const syncStatus = get("receipts-sync-status");
  const status = get("receipts-status");
  const retry = get("receipts-retry");
  const overview = get("receipts-overview");
  const products = get("receipts-products");
  const categories = get("receipts-categories");
  const list = get("receipts-list");
  const heading = get("receipts-recent-title");
  const pagination = get("receipts-pagination");
  const previous = get("receipts-previous");
  const next = get("receipts-next");
  const range = get("receipts-page");
  const disclosure = get("receipts-import");
  const form = get("receipts-import-form");
  const kind = get("receipts-import-kind");
  const text = get("receipts-text");
  const url = get("receipts-url");
  const submit = get("receipts-import-submit");
  const importStatus = get("receipts-import-status");
  const money = new Intl.NumberFormat("uk-UA", { style: "currency", currency: "UAH" });
  const number = new Intl.NumberFormat("uk-UA", { maximumFractionDigits: 6 });
  const day = new Intl.DateTimeFormat("uk-UA", { dateStyle: "medium", timeZone: "UTC" });
  const moment = new Intl.DateTimeFormat("uk-UA", { dateStyle: "short", timeStyle: "short", timeZone: "Europe/Kiev" });
  const sources = { text: "Імпорт тексту", checkbox: "Checkbox", "account:silpo": "Сільпо" };
  const importErrors = new Map([
    ["invalid_receipt_url", "Вставте публічне посилання на е-чек Checkbox."],
    ["invalid_receipt", "Введіть текст е-чека або публічне посилання Checkbox."],
    ["receipt_unavailable", "Не вдалося отримати е-чек Checkbox. Спробуйте додати його текст."],
    ["no_receipt_items", "У чеку не розпізнано жодної позиції. Перевірте, чи вставили повний текст."],
  ]);
  let session, pageRequest, timer;
  let offset = 0, nextOffset = null, retryOffset = 0;
  let account, accountRevision = 0, starting = false, importing = false;

  function element(tag, value) {
    const node = document.createElement(tag);
    if (value !== undefined) node.textContent = value;
    return node;
  }

  function post(path, body, signal) {
    return fetch(path, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      signal, cache: "no-store",
    });
  }

  function unavailable(response, signal) {
    if (signal.aborted) return true;
    if (response.status !== 401 && response.status !== 403) return false;
    view.leave();
    disclosure.hidden = true;
    status.textContent = "Перегляд чеків доступний лише адміністратору Home Assistant.";
    return true;
  }

  function renderFrequencies(target, rows) {
    target.replaceChildren(...rows.map(row => {
      const item = element("li");
      const group = element("div");
      group.className = "receipt-frequency";
      const count = element("span", `Різних чеків: ${number.format(row.count)}`);
      count.className = "receipt-note";
      group.append(element("span", row.title), count);
      if (target === categories && !document.getElementById("show-products").hidden) {
        const action = element("button", "Правило збору");
        action.type = "button";
        action.setAttribute("aria-label", `Правило збору: ${row.title}`);
        action.addEventListener("click", () => {
          navigate("products", { trigger: action });
          document.dispatchEvent(new CustomEvent("catalog-focus-category", { detail: row.key }));
        });
        group.append(action);
      }
      item.append(group);
      return item;
    }));
    get(`${target.id}-empty`).hidden = rows.length !== 0;
  }

  function renderReceipt(row) {
    const item = element("li");
    const details = element("details");
    details.className = "receipt-details";
    const summary = element("summary");
    const description = element("span");
    const date = element("time", day.format(new Date(`${row.day}T00:00:00Z`)));
    date.dateTime = row.day;
    description.append(date, element("span", sources[row.source]), element("span", money.format(row.total)));
    summary.append(description);
    details.append(summary);
    if (row.items.length) {
      const items = element("ul");
      items.className = "receipt-items";
      for (const position of row.items) {
        const entry = element("li");
        const values = element("p", `Кількість: ${number.format(position.qty)} · Ціна за одиницю: ${money.format(position.price)} · Сума: ${money.format(position.total)}`);
        values.className = "receipt-note";
        entry.append(element("strong", position.title), values);
        items.append(entry);
      }
      details.append(items);
    } else {
      details.append(element("p", "Немає розпізнаних позицій."));
    }
    item.append(details);
    return item;
  }

  function updatePageControls() {
    previous.disabled = offset === 0;
    next.disabled = nextOffset === null;
    for (const button of [previous, next, retry]) {
      button.setAttribute("aria-disabled", String(Boolean(pageRequest) || button.disabled));
    }
  }

  function updateSyncControl() {
    sync.setAttribute("aria-disabled", String(account === undefined || starting || Boolean(account?.running)));
  }

  function setAccount(accounts) {
    account = accounts.find(row => row.chain === "silpo") ?? null;
    accountRevision += 1;
    updateSyncControl();
    sync.textContent = account?.connected ? "Підтягнути чеки" : "Підключити Сільпо";
    if (account?.running) accountStatus.textContent = "Сільпо: синхронізація триває.";
    else if (account?.state === "expired") accountStatus.textContent = "Сеанс Сільпо завершився. Увійдіть знову.";
    else if (!account?.connected) accountStatus.textContent = "Підключіть Сільпо в розділі «Акаунти мереж».";
    else if (account.state === "error") accountStatus.textContent = "Сільпо: помилка синхронізації акаунта.";
    else if (account.last_sync) accountStatus.textContent = `Сільпо: остання синхронізація — ${moment.format(new Date(account.last_sync))}.`;
    else accountStatus.textContent = "Сільпо підключено. Синхронізацій ще не було.";
  }

  async function loadPage(at, trigger = null) {
    if (!session) return;
    pageRequest?.controller.abort();
    const controller = new AbortController();
    const current = { controller, at, trigger };
    const revision = accountRevision;
    pageRequest = current;
    status.textContent = "Завантажуємо чеки…";
    overview.setAttribute("aria-busy", "true");
    updatePageControls();
    try {
      const response = await fetch(`api/receipts?offset=${at}`, { signal: controller.signal, cache: "no-store" });
      if (unavailable(response, controller.signal)) return;
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (controller.signal.aborted) return;
      if (revision === accountRevision && !starting && !account?.running) {
        setAccount(data.accounts);
        if (account?.running) watchSync(account.last_sync);
      }
      offset = at;
      nextOffset = data.next_offset;
      const focused = document.activeElement;
      overview.hidden = false;
      if (focused === trigger || list.contains(focused)) heading.focus();
      renderFrequencies(products, data.products);
      renderFrequencies(categories, data.categories);
      list.replaceChildren(...data.receipts.map(renderReceipt));
      get("receipts-empty").hidden = data.receipts.length !== 0;
      pagination.hidden = offset === 0 && nextOffset === null;
      range.textContent = data.receipts.length ? `Чеки ${number.format(offset + 1)}–${number.format(offset + data.receipts.length)} з ${number.format(data.count)}` : "";
      status.textContent = `Чеків за останні ${number.format(data.days)} днів: ${number.format(data.count)}.`;
      retry.hidden = true;
    } catch {
      if (controller.signal.aborted) return;
      retryOffset = at;
      status.textContent = "Не вдалося завантажити чеки. Спробуйте ще раз.";
      retry.hidden = false;
    } finally {
      if (pageRequest === current) {
        pageRequest = undefined;
        overview.removeAttribute("aria-busy");
        updatePageControls();
      }
    }
  }

  function watchSync(lastSync) {
    const { signal } = session;
    const running = "Підтягуємо чеки Сільпо…";
    syncStatus.textContent = running;
    async function poll() {
      let accounts;
      try {
        const response = await fetch("api/receipts/sync-status", { signal, cache: "no-store" });
        if (unavailable(response, signal)) return;
        if (!response.ok) throw new Error();
        ({ accounts } = await response.json());
      } catch {
        if (signal.aborted) return;
        account = undefined;
        updateSyncControl();
        syncStatus.textContent = "Не вдалося перевірити стан синхронізації. Оновіть дані, не запускаючи її повторно.";
        retryOffset = offset;
        retry.hidden = false;
        return;
      }
      if (signal.aborted) return;
      setAccount(accounts);
      if (account?.running) {
        if (syncStatus.textContent !== running) syncStatus.textContent = running;
        timer = setTimeout(poll, 2500);
        return;
      }
      if (account?.state === "expired") syncStatus.textContent = "Не вдалося підтягнути чеки: увійдіть у Сільпо знову.";
      else if (account?.state === "error") syncStatus.textContent = "Під час синхронізації Сільпо сталася помилка.";
      else if (account?.state === "connected" && account.last_sync && account.last_sync !== lastSync) {
        syncStatus.textContent = "Синхронізацію Сільпо завершено.";
      } else {
        syncStatus.textContent = "Синхронізація більше не триває, але її результат не підтверджено.";
      }
      void loadPage(pageRequest?.at ?? offset, pageRequest?.trigger);
    }
    void poll();
  }

  sync.addEventListener("click", async event => {
    if (!session || account === undefined || account?.running || starting) return;
    if (!account?.connected) {
      navigate("accounts", { trigger: event.currentTarget });
      return;
    }
    const { chain, last_sync: lastSync } = account;
    const { signal } = session;
    starting = true;
    accountRevision += 1;
    updateSyncControl();
    syncStatus.textContent = "Запускаємо синхронізацію Сільпо…";
    try {
      const response = await post(`api/accounts/${chain}/sync`, {}, signal);
      if (unavailable(response, signal)) return;
      const result = await response.json();
      if (signal.aborted) return;
      if ((response.status === 202 && result.status === "started") || result.error === "sync_running") {
        setAccount([{ ...account, running: true }]);
        watchSync(lastSync);
      } else if (result.error === "sync_rate_limited") {
        syncStatus.textContent = "Оновлювати чеки вручну можна раз на 10 хвилин.";
      } else if (result.error === "account_not_connected") {
        setAccount([]);
        syncStatus.textContent = "Сільпо не підключено. Перейдіть до акаунтів мереж.";
      } else if (result.error === "unsupported") {
        syncStatus.textContent = "Для цієї мережі синхронізація чеків недоступна.";
      } else {
        syncStatus.textContent = "Не вдалося запустити синхронізацію чеків.";
      }
    } catch {
      if (!signal.aborted) syncStatus.textContent = "Не вдалося запустити синхронізацію чеків.";
    } finally {
      if (!signal.aborted) {
        starting = false;
        updateSyncControl();
      }
    }
  });

  function updateImportFields() {
    const useUrl = kind.value === "url";
    get("receipts-text-field").hidden = text.disabled = useUrl;
    get("receipts-url-field").hidden = url.disabled = !useUrl;
    url.required = useUrl;
  }

  function setImporting(busy) {
    importing = kind.disabled = text.readOnly = url.readOnly = busy;
    submit.setAttribute("aria-disabled", String(busy));
  }

  kind.addEventListener("change", updateImportFields);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (!session || importing) return;
    const field = kind.value === "url" ? url : text;
    const value = field.value.trim();
    if (!value) {
      importStatus.textContent = importErrors.get("invalid_receipt");
      field.focus();
      return;
    }
    const { signal } = session;
    setImporting(true);
    importStatus.textContent = "Імпортуємо чек…";
    const failed = "Не вдалося імпортувати чек. Спробуйте ще раз.";
    try {
      const response = await post("api/receipts", { [kind.value]: value }, signal);
      if (unavailable(response, signal)) return;
      const data = await response.json();
      if (signal.aborted) return;
      if (!response.ok) {
        importStatus.textContent = importErrors.get(data.error) ?? failed;
        return;
      }
      field.value = "";
      if (data.duplicate) {
        importStatus.textContent = "Цей чек уже додано. Покупки не дублюються.";
        return;
      }
      const skipped = data.unparsed ? ` Нерозпізнаних рядків: ${number.format(data.unparsed)}.` : "";
      importStatus.textContent = `Чек додано. Розпізнаних позицій: ${number.format(data.item_count)}.${skipped}`;
      void loadPage(0);
    } catch {
      if (!signal.aborted) importStatus.textContent = failed;
    } finally {
      if (!signal.aborted) setImporting(false);
    }
  });

  previous.addEventListener("click", event => {
    if (!pageRequest && offset > 0) void loadPage(Math.max(0, offset - 10), event.currentTarget);
  });
  next.addEventListener("click", event => {
    if (!pageRequest && nextOffset !== null) void loadPage(nextOffset, event.currentTarget);
  });
  retry.addEventListener("click", event => {
    if (pageRequest) return;
    if (account === undefined) syncStatus.textContent = "";
    void loadPage(retryOffset, event.currentTarget);
  });

  const view = {
    enter() {
      if (session || document.body.classList.contains("public-catalog")) return;
      disclosure.hidden = false;
      session = new AbortController();
      return loadPage(0);
    },
    leave() {
      if (!session) return;
      session.abort();
      session = undefined;
      clearTimeout(timer);
      pageRequest?.controller.abort();
      pageRequest = undefined;
      offset = retryOffset = 0;
      nextOffset = null;
      account = undefined;
      starting = false;
      overview.hidden = pagination.hidden = retry.hidden = true;
      overview.removeAttribute("aria-busy");
      for (const target of [products, categories, list, range, status, accountStatus, syncStatus, importStatus]) {
        target.replaceChildren();
      }
      disclosure.open = false;
      setImporting(false);
      form.reset();
      updateImportFields();
      updatePageControls();
      updateSyncControl();
    },
  };
  window.addEventListener("pagehide", view.leave);
  window.addEventListener("pageshow", event => {
    if (event.persisted && !section.hidden) void view.enter();
  });
  return view;
}
