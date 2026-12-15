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
  card.hass = { states };
  const root = card.shadowRoot;
  const text = () => root.querySelector("ha-card").textContent;
  expect(root.querySelectorAll("article").length === 1, "Ліміт кількості товарів не діє");
  for (const fragment of ["Мої пропозиції", "Сир 3*200г", "онлайн-ціна", "закінчується", "мало історії",
    "79,90", "реально −20,1%", "заявлено −27,36%", "звична ціна 100,00", "Дуже вигідно",
    "METRO · вул. Сержа Лифаря, 2А · 9,79 км"]) {
    expect(text().includes(fragment), `Пропозиція не містить «${fragment}»`);
  }
  expect(root.querySelector("del")?.textContent.includes("110,00"), "Стара ціна не перекреслена");
  expect(root.querySelector("img")?.getAttribute("src") === "https://img.example.com/cheese.png", "Втрачено фото товару");

  const row = root.querySelector("details");
  row?.querySelector("summary").click();
  expect(row?.open, "Натискання не розгортає рядок");
  const link = row?.querySelector("a");
  expect(link?.textContent === "Відкрити на сайті METRO" && link.target === "_blank" &&
    link.href === "https://metro.zakaz.ua/uk/products/4820000000000/", "Помилкове посилання на товар");
  card.hass = { states: { ...states, "sensor.other": { state: "1", attributes: {} } } };
  expect(root.querySelector("details") === row && row.open, "Сторонній сенсор згорнув рядок");

  card.setConfig({ mode: "fakes" });
  expect(root.querySelectorAll("article").length === 1 && text().includes("Оманлива ціна") &&
    text().includes("Ціна не знижувалась"), "Режим фейків не відбирає або не пояснює вердикт");
  expect(root.querySelector('ha-icon[icon="mdi:cart-outline"]'), "Без фото не показано значок кошика");

  card.setConfig({ mode: "watch" });
  expect(root.querySelectorAll("article").length === 1 && text().includes("90,00"), "Втрачено товар зі списку стеження");

  card.setConfig({ mode: "deals" });
  const dealState = Object.values(states).find((state) => state.attributes.price_radar_kind === "deals");
  card.hass = { states: { [dealState.entity_id]: { ...dealState, state: "0", attributes: { ...dealState.attributes, deals: [] } } } };
  expect(text().includes("Вигідних пропозицій немає"), "Порожній список не має окремого повідомлення");
  card.hass = { states: { [dealState.entity_id]: { ...dealState, state: "unavailable" } } };
  expect(text().includes("Ціновий радар недоступний"), "Недоступний сенсор показано як порожній");
  return errors;
}
