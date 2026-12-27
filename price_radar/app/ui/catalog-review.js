(() => {
  "use strict";
  if (document.body.classList.contains("public-catalog")) return;
  const section = document.getElementById("catalog-review");
  const admin = document.getElementById("catalog-admin");
  const path = "products/catalog/review";
  const kyivDate = timeZone => new Intl.DateTimeFormat("uk-UA", {
    dateStyle: "short", timeStyle: "short", timeZone,
  });
  let date;
  try {
    date = kyivDate("Europe/Kyiv");
  } catch (error) {
    if (!(error instanceof RangeError)) throw error;
    // Старі версії ICU знають лише попереднє імʼя тієї ж зони IANA.
    date = kyivDate("Europe/Kiev");
  }
  const count = new Intl.NumberFormat("uk-UA");
  const share = new Intl.NumberFormat("uk-UA", { style: "percent", maximumFractionDigits: 1 });
  const el = (tag, text) => {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    return node;
  };
  const title = el("h3", "Перегляд карантину каталогу");
  title.id = "catalog-review-title";
  const refresh = el("button", "Оновити карантин");
  refresh.type = "button";
  const status = el("p");
  status.setAttribute("role", "status");
  const list = el("div");
  section.append(title, refresh, status, list);
  let busy = false;
  let queued = false;

  const metrics = run => `${run.window_day}: ${count.format(run.skus)} товарів, ` +
    `${count.format(run.valid_prices)} з дійсною ціною (${share.format(run.valid_prices / run.skus)}).`;

  function render(report, approvalBlocked) {
    const item = el("article");
    const scope = report.scope;
    const confirm = el("input");
    confirm.type = "checkbox";
    const label = el("label");
    label.append(confirm, document.createTextNode(" Я перевірив(-ла) магазин, склад вибірки та наведені показники."));
    const approve = el("button", "Підтвердити та опублікувати");
    const reject = el("button", "Відхилити карантинний результат");
    for (const button of [approve, reject]) {
      button.type = "button";
      button.disabled = true;
    }
    confirm.addEventListener("change", () => {
      approve.disabled = !confirm.checked || Boolean(approvalBlocked);
      reject.disabled = !confirm.checked;
    });
    approve.addEventListener("click", () => void decide(report, "approve"));
    reject.addEventListener("click", () => void decide(report, "reject"));
    const actions = el("div");
    actions.append(approve, " ", reject);
    item.append(
      el("h4", `${report.store_name} · ${report.chain}${report.store_address ? " · " + report.store_address : ""}`),
      el("p", (report.restricted || report.chain === "atb" ? "Вибірковий каталог" : "Повний каталог") +
        (scope.included.length ? ` · включено: ${scope.included.join(", ")}` : "") +
        (scope.excluded.length ? ` · виключено: ${scope.excluded.join(", ")}` : "")),
      el("p", report.reason === "quarantine_sku_drop" ? "Підозріле зменшення кількості товарів." :
        "Підозріле зменшення частки дійсних цін."),
      el("p", `Попередня публікація — ${metrics(report.previous)}`),
      el("p", `Карантинний обхід — ${metrics(report.candidate)}`),
      el("p", `Карантин з ${date.format(new Date(report.quarantined_at))}; рішення до ${date.format(new Date(report.expires_at))} (Київ).`),
      el("p", "Підтвердження замінює попередню публікацію. Відхилення залишає її лише до чинного строку показу."),
      label, actions,
    );
    list.append(item);
  }

  async function load(message = "") {
    list.replaceChildren();
    if (busy) {
      queued = true;
      return;
    }
    busy = refresh.disabled = true;
    section.hidden = false;
    status.textContent = message || "Завантаження карантину…";
    try {
      const response = await fetch(path, { cache: "no-store" });
      if (queued || !admin.open) return;
      if (response.status === 403) {
        status.textContent = "Для перегляду та рішень потрібні права адміністратора Home Assistant.";
      } else if (!response.ok) {
        status.textContent = "Не вдалося завантажити карантин. Спробуйте оновити.";
      } else {
        const { reviews, approval_blocked: approvalBlocked } = await response.json();
        if (queued || !admin.open) return;
        for (const report of reviews) render(report, approvalBlocked);
        const hint = approvalBlocked === "storage_unknown" ? "Квоту БД не підтверджено." :
          approvalBlocked === "storage_insufficient" ? "Недостатньо місця в межах квоти БД." : "";
        status.textContent = [
          message, hint && `${hint} Поки доступне лише відхилення.`,
          !message && !reviews.length && "Немає актуальних результатів для перегляду.",
        ].filter(Boolean).join(" ");
      }
    } catch {
      status.textContent = "Не вдалося завантажити карантин. Спробуйте оновити.";
    } finally {
      busy = refresh.disabled = false;
      if (queued) {
        queued = false;
        if (admin.open) void load(message);
      }
    }
  }

  async function decide(report, decision) {
    if (busy) return;
    const restoreFocus = list.contains(document.activeElement);
    list.replaceChildren();
    if (restoreFocus) {
      status.tabIndex = -1;
      status.focus();
    }
    busy = refresh.disabled = true;
    status.textContent = "Збереження рішення…";
    let message = "";
    try {
      const response = await fetch(path, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_id: report.candidate.run_id, review: report.review, decision, confirm: true }),
      });
      if (response.ok) {
        message = decision === "approve" ? "Карантинний результат опубліковано." : "Карантинний результат відхилено.";
        document.dispatchEvent(new CustomEvent("catalog-review-decided", { detail: { decision } }));
      } else if (response.status === 409) {
        message = "Вибірка або карантин змінилися. Перегляньте оновлені дані перед новим рішенням.";
      } else if (response.status === 403) {
        message = "Рішення не прийнято: потрібні права адміністратора Home Assistant.";
      } else if (response.status === 503) {
        message = "Рішення не прийнято. Для публікації перевірте квоту й резерв БД у налаштуваннях збору.";
      } else {
        message = "Рішення не прийнято. Перегляньте дані та спробуйте знову.";
      }
    } catch {
      message = "Відповідь не отримано. Перевірте поточний стан карантину перед повтором.";
    } finally {
      busy = refresh.disabled = false;
      queued = false;
      status.textContent = message;
      if (admin.open) void load(message);
    }
  }

  refresh.addEventListener("click", () => void load());
  admin.addEventListener("toggle", () => {
    if (admin.open) void load();
    else list.replaceChildren();
  });
  const invalidate = () => { if (admin.open) void load(); };
  document.addEventListener("catalog-scope-changed", invalidate);
  document.addEventListener("catalog-storage-changed", invalidate);
  if (admin.open) void load();
})();
