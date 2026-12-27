"""Локальний рендеринг історії цін і карток вигідних пропозицій."""

from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
from math import hypot

from PIL import Image, ImageDraw, ImageFont, PngImagePlugin

from .analysis import PricePoint, history_window_start
from .reference.presentation import ChartReference, ReferenceSeries, chart_reference

_INK = "#172534"
_MUTED = "#526273"
_GRID = "#dfe6ed"
_PRICE = "#135cc5"
_OLD = "#8d4b21"
_PROMO = "#fff1d7"
_REF = "#26704d"
_MIN = "#7142a3"
_BADGES = {"great": ("Дуже вигідно", "#157349"), "good": ("Вигідно", "#116c71"),
           "fake": ("Фейкова знижка", "#a92936")}
_CHART_SIZE = (800, 400)
_CHART_BOUNDS = (86, 82, 744, 326)
CHART_COLUMNS = _CHART_BOUNDS[2] - _CHART_BOUNDS[0]
_CARD_SIZE = (800, 420)
_EXTERNAL = ("#647386", "#807146")


@lru_cache(maxsize=16)
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", size)


def _png(image: Image.Image, metadata: PngImagePlugin.PngInfo | None = None) -> bytes:
    with BytesIO() as output:
        image.save(output, "PNG", pnginfo=metadata)
        return output.getvalue()


def _dash(draw: ImageDraw.ImageDraw, start: float, end: float, y: float, color: str) -> None:
    while start <= end:
        draw.line((start, y, min(start + 5, end), y), fill=color, width=2)
        start += 10


def _external_segment(draw, x1, y1, x2, y2, color, *, dash: int) -> None:
    dx, dy = x2 - x1, y2 - y1
    length = hypot(dx, dy)
    for offset in range(0, int(length), dash + 3):
        a, b = offset / length, min(offset + dash, length) / length
        draw.line((x1 + a * dx, y1 + a * dy, x1 + b * dx, y1 + b * dy), fill=color)


def _plot(draw: ImageDraw.ImageDraw, points: Sequence[PricePoint], start: date, days: int,
          bounds: tuple[int, int, int, int], *, full: bool = False,
          ref_price: Decimal | None = None, pre_promo_min: Decimal | None = None,
          external: Sequence[ChartReference] = ()) -> None:
    left, top, right, bottom = bounds
    day_width = (right - left) / days
    if points:
        low = min(point["price"] for point in points)
        high = max(point["price"] for point in points)
    else:
        low = high = external[0].points[0][1]
    for row in external:
        for _, price in row.points:
            low, high = min(low, price), max(high, price)
    references = ((ref_price, _REF, "звична ціна"), (pre_promo_min, _MIN, "мінімум 30 днів до акції"))
    for point in points:
        if (old := point["old_price"]) is not None:
            low, high = min(low, old), max(high, old)
    for amount, _, _ in references:
        if amount is not None:
            low, high = min(low, amount), max(high, amount)
    padding = max((high - low) * Decimal("0.12"), high * Decimal("0.02"), Decimal("0.05"))
    low, high = max(low - padding, Decimal(0)), high + padding

    def x(day: date) -> float:
        return left + (day - start).days * day_width

    def y(price: Decimal) -> float:
        return bottom - float((price - low) / (high - low)) * (bottom - top)

    for point in points:
        if point["old_price"] is not None:
            day_start = x(point["day"])
            draw.rectangle((day_start, top, day_start + day_width, bottom), fill=_PROMO)

    axis_font = _font(12 if full else 11)
    for tick in range(5 if full else 3):
        fraction = Decimal(tick) / (4 if full else 2)
        amount = low + (high - low) * fraction
        level = y(amount)
        draw.line((left, level, right, level), fill=_GRID)
        if full:
            draw.text((left - 10, level), f"{amount:.2f}", anchor="rm", font=axis_font, fill=_MUTED)
    ticks = 6 if full else 2
    date_format = "%d.%m.%Y" if days > 365 else "%d.%m"
    for tick in range(ticks):
        when = start + timedelta(days=round(tick * (days - 1) / (ticks - 1)))
        draw.text((x(when) + day_width / 2, bottom + 8), when.strftime(date_format),
                  anchor="mt", font=axis_font, fill=_MUTED)

    legend_x = left
    for index, (amount, color, label) in enumerate(references):
        if amount is None:
            continue
        level = y(amount)
        if index == 0:
            draw.line((left, level, right, level), fill=color, width=2)
            draw.line((legend_x, 369, legend_x + 22, 369), fill=color, width=2)
        else:
            _dash(draw, left, right, level, color)
            _dash(draw, legend_x, legend_x + 22, 369, color)
        draw.text((legend_x + 29, 369), label, anchor="lm", font=axis_font, fill=_INK)
        legend_x += 48 + round(draw.textlength(label, font=axis_font))

    for index, row in enumerate(external):
        color, dash = _EXTERNAL[index], 5 - 2 * index
        previous = None
        for day, price in row.points:
            px, py = x(day) + day_width / 2, y(price)
            if previous is not None and (day - previous[0]).days == 1:
                _external_segment(draw, previous[1], previous[2], px, py, color, dash=dash)
            draw.ellipse((px - 1, py - 1, px + 1, py + 1), fill=color)
            previous = day, px, py
        level = 351 + 36 * index
        _external_segment(draw, left, level, left + 22, level, color, dash=dash)
        text = f"{row.label} · за зіставленням" if row.series.get("via_match") else row.label
        label = _ellipsize(draw, text, right - left - 29, axis_font)
        draw.text((left + 29, level), label, anchor="lm", font=axis_font, fill=color)
    if not points:
        return

    # Пунктир об'єднує суміжні дні лише там, де справді спостерігали ту саму стару ціну.
    old = None
    old_start = old_end = x(start)
    previous_x, previous_y = x(points[0]["day"]), y(points[0]["price"])
    previous_day = points[0]["day"]
    for point in points:
        day, amount = point["day"], point["old_price"]
        day_x, day_y = x(day), y(point["price"])
        if amount != old or (day - previous_day).days != 1:
            if old is not None:
                _dash(draw, old_start, old_end, y(old), _OLD)
            old_start, old = day_x, amount
        old_end = day_x + day_width
        previous_day = day
        draw.line(((previous_x, previous_y), (day_x, previous_y), (day_x, day_y)), fill=_PRICE, width=3)
        previous_x, previous_y = day_x, day_y
    if old is not None:
        _dash(draw, old_start, old_end, y(old), _OLD)
    draw.line((previous_x, previous_y, previous_x + day_width, previous_y), fill=_PRICE, width=3)

    marker = previous_x + day_width / 2
    draw.ellipse((marker - 4, previous_y - 4, marker + 4, previous_y + 4), fill=_PRICE, outline="white")
    if full:
        label = f"{points[-1]['price']:.2f} ₴"
        font = _font(13, True)
        width = draw.textlength(label, font=font) + 16
        label_x = min(max(marker - width - 9, left), right - width)
        label_y = max(top + 4, previous_y - 28)
        draw.rounded_rectangle((label_x, label_y, label_x + width, label_y + 22), radius=6, fill=_PRICE)
        draw.text((label_x + width / 2, label_y + 11), label, anchor="mm", font=font, fill="white")


def _window(history: Sequence[PricePoint], today: date, days: int) -> tuple[date, list[PricePoint]]:
    start = history_window_start(today, days)
    return start, [point for point in history if start <= point["day"] <= today]


def render_chart(history: Sequence[PricePoint], *, today: date, days: int, ref_price: Decimal | None,
                 pre_promo_min: Decimal | None, observed_days: int | None = None,
                 reference: Sequence[ReferenceSeries] = (), chain: str | None = None) -> bytes:
    """Малює власні ціни та до двох незалежних довідкових рядів."""
    external = chart_reference(reference, chain=chain, start=history_window_start(today, days), end=today)
    return render_history_chart(history, today=today, days=days, ref_price=ref_price, pre_promo_min=pre_promo_min,
                                observed_days=observed_days, external=external)


def render_history_chart(history: Sequence[PricePoint], *, today: date, days: int, ref_price: Decimal | None,
                         pre_promo_min: Decimal | None, observed_days: int | None = None,
                         external: Sequence[ChartReference] = ()) -> bytes:
    start, points = _window(history, today, days)
    with Image.new("RGB", _CHART_SIZE, "white") as image:
        draw = ImageDraw.Draw(image)
        draw.text((28, 21), "Історія цін", anchor="lt", font=_font(21, True), fill=_INK)
        draw.text((28, 57), "грн", anchor="lt", font=_font(12), fill=_MUTED)
        count = len(points) if observed_days is None else observed_days
        if count < 14:
            draw.text((772, 29), f"Історія лише {count} днів", anchor="rm", font=_font(13), fill=_MUTED)
        if points or external:
            _plot(draw, points, start, days, _CHART_BOUNDS, full=True, external=external,
                  ref_price=ref_price, pre_promo_min=pre_promo_min)
        metadata = None
        for index, row in enumerate(external, 1):
            if url := row.series.get("source_url"):
                if metadata is None:
                    metadata = PngImagePlugin.PngInfo()
                metadata.add_itxt(f"Reference {index}", f"{row.label}\n{url}")
        return _png(image, metadata)


def _fitting_prefix(draw: ImageDraw.ImageDraw, text: str, width: int, font: ImageFont.FreeTypeFont) -> int:
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if draw.textlength(text[:mid], font=font) <= width:
            low = mid
        else:
            high = mid - 1
    return low


def _ellipsize(draw: ImageDraw.ImageDraw, text: str, width: int, font: ImageFont.FreeTypeFont) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    prefix = _fitting_prefix(draw, text, width - draw.textlength("…", font=font), font)
    return text[:prefix].rstrip() + "…"


def _title(draw: ImageDraw.ImageDraw, title: str, left: int, width: int) -> None:
    title = " ".join(title.split())
    font = _font(26, True)
    split = _fitting_prefix(draw, title, width, font)
    if split < len(title):
        word_end = title.rfind(" ", 0, split + 1)
        if word_end > 0:
            split = word_end
        second = _ellipsize(draw, title[split:].lstrip(), width, font)
        draw.text((left, 54), second, anchor="lt", font=font, fill=_INK)
    draw.text((left, 24), title[:split], anchor="lt", font=font, fill=_INK)


def _location(deal: dict) -> tuple[str, str]:
    chain = deal["chain_name"]
    if "store_address" in deal:
        return f"{chain} · {deal['store_address']}", f" · {deal['distance_km']:.2f} км"
    # Старі знімки зберегли місце й відстань разом лише в другій частині повідомлення.
    location = deal["message_parts"][1]["text"].strip()
    place, _, distance = location.rpartition(" (")
    if place.startswith(f"{chain}, "):
        place = f"{chain} · {place.removeprefix(f'{chain}, ')}"
    return place, f" · {distance.removesuffix(')')}"


def _photo(image: Image.Image, draw: ImageDraw.ImageDraw, photo: bytes | None) -> None:
    if photo is None:
        draw.rounded_rectangle((24, 24, 240, 240), radius=12, fill="#e8ecf0")
        draw.text((132, 132), "Фото немає", anchor="mm", font=_font(14), fill=_MUTED)
        return
    with Image.open(BytesIO(photo)) as source:
        source.thumbnail((216, 216), Image.Resampling.LANCZOS)
        if source.mode == "RGB":
            image.paste(source, (132 - source.width // 2, 132 - source.height // 2))
        else:
            with source.convert("RGBA") as transparent:
                image.paste(transparent, (132 - source.width // 2, 132 - source.height // 2), transparent)


def _discount(label: str, value: float) -> str:
    sign = "−" if value > 0 else "+" if value < 0 else ""
    return f"{label} {sign}{f'{abs(value):.1f}'.removesuffix('.0')}%"


def render_card(deal: dict, history: Sequence[PricePoint], photo: bytes | None, *, today: date) -> bytes:
    """Малює картку зі знімка, локального фото та історії на день знімка."""
    offer, evaluation = deal["offer"], deal["evaluation"]
    with Image.new("RGB", _CARD_SIZE, "white") as image:
        draw = ImageDraw.Draw(image)
        _photo(image, draw, photo)
        left, width = 264, 512
        _title(draw, offer["title"], left, width)
        font = _font(15)
        place, distance = _location(deal)
        place = _ellipsize(draw, place, width - round(draw.textlength(distance, font=font)), font)
        draw.text((left, 91), place + distance, anchor="lt", font=font, fill=_MUTED)
        draw.text((left, 122), "онлайн-ціна", anchor="lt", font=_font(13, True), fill=_MUTED)
        price, bold = f"{offer['price']:.2f} ₴", _font(40, True)
        draw.text((left, 143), price, anchor="lt", font=bold, fill=_INK)
        if (old := offer["old_price"]) is not None:
            old_price, font = f"{old:.2f} ₴", _font(22)
            old_x = left + draw.textlength(price, font=bold) + 18
            draw.text((old_x, 162), old_price, anchor="lm", font=font, fill=_MUTED)
            draw.line((old_x, 162, old_x + draw.textlength(old_price, font=font), 162), fill=_MUTED, width=2)
        discounts = " · ".join(_discount(label, value)
                               for key, label in (("real_pct", "реально"), ("claimed_pct", "заявлено"))
                               if (value := evaluation[key]) is not None)
        draw.text((left, 192), discounts, anchor="lt", font=_font(15), fill=_INK)
        verdict, color = _BADGES[evaluation["verdict"]]
        font = _font(14, True)
        badge_width = draw.textlength(verdict, font=font) + 20
        draw.rounded_rectangle((left, 217, left + badge_width, 242), radius=8, fill=color)
        draw.text((left + 10, 229), verdict, anchor="lm", font=font, fill="white")
        if offer["stock"] == "running_out":
            draw.text((left + badge_width + 16, 229), "закінчується", anchor="lm", font=font, fill=_OLD)

        draw.text((24, 260), "Історія цін · 90 днів", anchor="lt", font=_font(14, True), fill=_INK)
        start, points = _window(history, today, 90)
        if points:
            _plot(draw, points, start, 90, (32, 286, 768, 388))
        else:
            draw.text((400, 337), "Історії цін немає", anchor="mm", font=_font(14), fill=_MUTED)
        return _png(image)
