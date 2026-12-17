async (states) => {
  const errors = [];
  const expect = (ok, message) => { if (!ok) errors.push(message); };
  const tag = "price-radar-card";
  const registration = window.customCards?.find(({ type }) => type === tag);
  expect(registration?.name === "Ціновий радар" && registration.preview, "Немає картки з переглядом у виборі");
  const Card = customElements.get(tag);
  if (!Card) return [...errors, "Елемент картки не зареєстровано"];
  expect(Card.getConfigForm().schema.map(({ name }) => name).join() === "mode,max_items,show_chart,title",
    "Візуальний редактор не пропонує всі налаштування");
  const card = document.createElement(tag);
  card.setConfig({ ...Card.getStubConfig(), max_items: 1, title: "Мої пропозиції" });
  document.body.append(card);
  const commands = [];
  const callWS = async (command) => {
    commands.push(command);
    const response = await fetch("/ws-command", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(command),
    });
    const message = await response.json();
    if (!message.success) throw new Error(message.error.message);
    return message.result;
  };
  card.hass = { states, callWS };
  const root = card.shadowRoot;
  const text = () => root.querySelector("ha-card").textContent;
  const waitFor = (match) => new Promise((resolve) => {
    const observer = new MutationObserver(check);
    function check() {
      if (match()) {
        observer.disconnect();
        resolve();
      }
    }
    observer.observe(root, { subtree: true, childList: true, characterData: true });
    check();
  });
  const loadedChart = async () => {
    const image = () => root.querySelector('img[alt="Графік ціни"]');
    await waitFor(() => image() || text().includes("Графік недоступний"));
    const chart = image();
    if (chart && !chart.complete) {
      await new Promise((resolve) => {
        chart.addEventListener("load", resolve, { once: true });
        chart.addEventListener("error", resolve, { once: true });
      });
    }
    return chart?.naturalWidth > 0;
  };
  expect(root.querySelectorAll("article").length === 1, "Ліміт кількості товарів не діє");
  for (const fragment of ["Мої пропозиції", "Сир 3*200г", "онлайн-ціна", "закінчується", "мало історії",
    "79,90", "реально −20,1%", "заявлено −27,36%", "звична ціна 100,00", "Дуже вигідно",
    "METRO · вул. Сержа Лифаря, 2А · 9,79 км"]) {
    expect(text().includes(fragment), `Пропозиція не містить «${fragment}»`);
  }
  expect(root.querySelector("del")?.textContent.includes("110,00"), "Стара ціна не перекреслена");
  expect(root.querySelector("img")?.src === `${location.origin}/sample-photo.png`, "Втрачено фото товару");

  const row = root.querySelector("details");
  expect(commands.length === 0, "Підпис запитано до розгортання");
  row?.querySelector("summary").click();
  expect(row?.open, "Натискання не розгортає рядок");
  const link = row?.querySelector("a");
  expect(link?.textContent === "Відкрити на сайті METRO" && link.target === "_blank" &&
    link.href === "https://metro.zakaz.ua/uk/products/4820000000000/", "Помилкове посилання на товар");
  const dealState = Object.values(states).find((state) => state.attributes.price_radar_kind === "deals");
  const path = dealState.attributes.deals[0].chart_path;
  if (!path) return [...errors, "Пропозиція зі спостереженням не має chart_path"];
  await new Promise((resolve) => row.addEventListener("toggle", resolve, { once: true }));
  if (commands.length === 0) return [...errors, "Відкриття рядка не запитало підпис"];
  expect(await loadedChart(), "Захищений маршрут не віддав графік з підписом");
  expect(commands[0].type === "auth/sign_path" && commands[0].path === path && commands[0].expires === 300,
    "Картка запитала неправильний шлях або строк дії підпису");
  card.hass = { callWS, states: { ...states, "sensor.other": { state: "1", attributes: {} } } };
  expect(root.querySelector("details") === row && row.open, "Сторонній сенсор згорнув рядок");

  card.setConfig({ mode: "deals", show_chart: false, max_items: 1 });
  expect(root.querySelector("a")?.target === "_blank" && !root.querySelector('img[alt="Графік ціни"]'),
    "Вимкнений графік показано або зникло посилання");
  const disabledRow = root.querySelector("details");
  if (disabledRow.open) await new Promise((resolve) => disabledRow.addEventListener("toggle", resolve, { once: true }));
  expect(commands.length === 1, "Картка запросила підпис для вимкненого графіка");

  // Змінюємо URL, щоб WebKit не перевикористав уже декодоване зображення.
  const changedDeals = dealState.attributes.deals.map((deal) => ({ ...deal, chart_path: `${deal.chart_path}&days=90` }));
  card.hass = { callWS, states: {
    ...states, [dealState.entity_id]: { ...dealState, attributes: { ...dealState.attributes, deals: changedDeals } },
  } };
  card.setConfig({ mode: "deals", max_items: 1 });
  const retryRow = root.querySelector("details");
  if (!retryRow.open) retryRow.querySelector("summary").click();
  expect(!(await loadedChart()) && text().includes("Графік недоступний"), "Збій графіка не позначено");
  expect(retryRow.querySelector("a")?.target === "_blank", "Збій графіка забрав посилання на товар");

  card.setConfig({ mode: "fakes" });
  expect(root.querySelectorAll("article").length === 2 && text().includes("Оманлива ціна") &&
    text().includes("Ціна не знижувалась"), "Режим фейків не відбирає або не пояснює вердикт");
  expect(root.querySelector('ha-icon[icon="mdi:cart-outline"]'), "Без фото не показано значок кошика");
  const [evidence, single] = root.querySelectorAll("details.evidence");
  const summary = evidence?.querySelector("summary");
  summary?.focus();
  expect(root.activeElement === summary && !evidence.open, "Пояснення не має доступного з клавіатури перемикача");
  summary?.click();
  expect(evidence?.open && evidence.querySelectorAll("ol > li").length === 3, "Не видно трьох періодів доказів");
  expect(["Типово 80,00", "днів із цією ціною: 4", "88,00", "Пропуски: 01.07.2025"].every(
    (fragment) => evidence?.textContent.includes(fragment)), "Шкала не розрізняє рівні цін і прогалини");
  expect(single?.textContent.includes("днів із цією ціною: 1") && single.textContent.includes("1 з 30 днів"),
    "Одиночний максимум не відокремлено від тривалості вікна");
  const fakeState = Object.values(states).find((state) => state.attributes.price_radar_kind === "fakes");
  const hiddenFakes = fakeState.attributes.fakes.map(({evaluation: { promotion_evidence, ...evaluation }, ...deal}) =>
    ({ ...deal, evaluation }));
  card.hass = { callWS, states: {
    ...states, [fakeState.entity_id]: { ...fakeState, attributes: { ...fakeState.attributes, fakes: hiddenFakes } },
  } };
  expect(!root.querySelector(".evidence") && text().includes("Ціна не знижувалась"),
    "Вимкнення шкали без перезапуску сховало причину або залишило шкалу");

  card.setConfig({ mode: "watch" });
  expect(root.querySelectorAll("article").length === 1 && text().includes("90,00"), "Втрачено товар зі списку стеження");
  const watchSummary = root.querySelector("summary");
  if (!watchSummary) return [...errors, "Стеження з графіком не розгортається без посилання"];
  watchSummary.click();
  expect(await loadedChart(), "Стеження не показує графік поточної пропозиції");

  card.setConfig({ mode: "deals" });
  card.hass = { states: { [dealState.entity_id]: { ...dealState, state: "0", attributes: { ...dealState.attributes, deals: [] } } } };
  expect(text().includes("Вигідних пропозицій немає"), "Порожній список не має окремого повідомлення");
  card.hass = { states: { [dealState.entity_id]: { ...dealState, state: "unavailable" } } };
  expect(text().includes("Ціновий радар недоступний"), "Недоступний сенсор показано як порожній");
  return errors;
}
