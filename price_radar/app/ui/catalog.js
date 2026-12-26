"use strict";

const catalogAdmin = document.getElementById("catalog-admin");
if (!document.body.classList.contains("public-catalog")) {
  const forms = Array.from(catalogAdmin.querySelectorAll("form"));
  const status = document.getElementById("catalog-admin-status");
  const resetSummary = document.getElementById("catalog-reset-summary");
  let busy = false;
  catalogAdmin.hidden = false;

  async function request(name, data) {
    const response = await fetch(new URL(`products/catalog/${name}`, document.baseURI), {
      cache: "no-store",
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

  let settings, registry, reset;
  const [settingsForm, registryForm, resetForm] = forms;
  function showReset() {
    const shortenings = Object.values(reset.shortenings);
    resetSummary.textContent = reset.changed
      ? (shortenings.length
          ? `Історію буде скорочено до ${Math.min(...shortenings)} днів. Усі змінені параметри add-on буде скинуто.`
          : "Буде скинуто всі змінені параметри add-on, зокрема «Не збирати».")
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
      busy = false;
    }
  }

  async function load() {
    [settings, registry, reset] = await Promise.all([request("settings"), request("registry"), request("reset")]);
    settingsForm.elements.categories.value = settings.excluded_categories.join("\n");
    registryForm.elements.categories.value = JSON.stringify(registry.categories, null, 2);
    showReset();
    status.textContent = "";
  }

  catalogAdmin.addEventListener("toggle", () => {
    if (catalogAdmin.open) void perform(load);
  });
  settingsForm.addEventListener("submit", (event) => {
    event.preventDefault();
    void perform(async () => {
      const excluded_categories = settingsForm.elements.categories.value.split(/\s+/).filter(Boolean);
      settings = await request("settings", { revision: settings.revision, excluded_categories: excluded_categories.length ? excluded_categories : null });
      reset = await request("reset");
      showReset();
      status.textContent = "Правило «Не збирати» збережено.";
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
      await load();
      status.textContent = "Загальні налаштування add-on скинуто.";
    });
  });
}
