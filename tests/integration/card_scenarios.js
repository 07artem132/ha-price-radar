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
  await waitFor(() => root.querySelector('img[alt="Графік ціни"]') || text().includes("Графік недоступний"));
  const chart = root.querySelector('img[alt="Графік ціни"]');
  if (!chart) return [...errors, "Підписаний графік не з’явився"];
  if (!chart.complete) {
    await new Promise((resolve) => {
      chart.addEventListener("load", resolve, { once: true });
      chart.addEventListener("error", resolve, { once: true });
    });
  }
  expect(chart.naturalWidth > 0, "Захищений маршрут не віддав графік з підписом");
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

  card.setConfig({ mode: "deals", max_items: 1 });
  const retryRow = root.querySelector("details");
  if (!retryRow.open) retryRow.querySelector("summary").click();
  await waitFor(() => text().includes("Графік недоступний"));
  expect(retryRow.querySelector("a")?.target === "_blank", "Збій графіка забрав посилання на товар");

  card.setConfig({ mode: "fakes" });
  expect(root.querySelectorAll("article").length === 1 && text().includes("Оманлива ціна") &&
    text().includes("Ціна не знижувалась"), "Режим фейків не відбирає або не пояснює вердикт");
  expect(root.querySelector('ha-icon[icon="mdi:cart-outline"]'), "Без фото не показано значок кошика");

  card.setConfig({ mode: "watch" });
  expect(root.querySelectorAll("article").length === 1 && text().includes("90,00"), "Втрачено товар зі списку стеження");

  card.setConfig({ mode: "deals" });
  card.hass = { states: { [dealState.entity_id]: { ...dealState, state: "0", attributes: { ...dealState.attributes, deals: [] } } } };
  expect(text().includes("Вигідних пропозицій немає"), "Порожній список не має окремого повідомлення");
  card.hass = { states: { [dealState.entity_id]: { ...dealState, state: "unavailable" } } };
  expect(text().includes("Ціновий радар недоступний"), "Недоступний сенсор показано як порожній");
  return errors;
}
