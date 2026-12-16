#!/usr/bin/env python3
"""Відкриває кабінет у ABKit для ручного входу й записує лише метадані мережі."""

import argparse
import asyncio
import json
import os
import re
import sys
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
SITES = {"silpo": "https://silpo.ua", "atb": "https://www.atbmarket.com", "varus": "https://varus.ua"}
MASK = "[masked]"
FIELD = re.compile(r"[a-zA-Z_$][a-zA-Z0-9_$.-]{0,63}\Z")
PATH_SEGMENT = re.compile(r"[a-z_-][a-z0-9_.-]{0,31}\Z|[vV][0-9]{1,2}\Z")
HTTP_METHOD = re.compile(r"[A-Z]{2,16}\Z")
MIME = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*\Z")
SECRET_FIELD = re.compile(
    r"token|cookie|password|authorization|firstname|lastname|middlename|fullname|surname|patronymic|"
    r"address|phone|mobile|email|card(number|id|code)|barcodecard|fiscal|receipt(url|number|id)|"
    r"credential|session(id|key)|apikey|clientsecret|codeverifier|codechallenge"
)
SECRET_KEYS = {"name", "otp", "pin", "code", "state", "secret", "session", "card", "username", "login"}
SHAPE_TYPES = {"null", "boolean", "number", "string", "object", "array"}


def safe_url(url: str) -> str:
    """Зберігає хост і статичний шлях, а не параметри, коди та ідентифікатори."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return MASK
    if parts.scheme not in {"http", "https"} or not host:
        return MASK
    host = f"[{host}]" if ":" in host else host
    path = "/".join(
        segment if not segment or PATH_SEGMENT.fullmatch(segment) else ":masked"
        for segment in parts.path.split("/")
    )
    return urlunsplit((parts.scheme, f"{host}:{port}" if port else host, path, "", ""))


def network_record(method: str, event: dict) -> dict | None:
    """Проєкція ABKit `response`: ніколи не переносить тіла або заголовки в журнал."""
    url = safe_url(event.get("url", ""))
    if url == MASK or not HTTP_METHOD.fullmatch(method):
        return None
    mime = (event.get("mime") or "").split(";", 1)[0].strip().lower()
    status = event.get("status")
    return {"method": method, "url": url, "status": status if type(status) is int else None,
            "content_type": mime if MIME.fullmatch(mime) else None, "json_shape": None}


def _fields(value: dict):
    masked = 0
    for key, item in value.items():
        if FIELD.fullmatch(key) and key != MASK:
            yield key, key, item
        else:
            masked += 1
            yield MASK if masked == 1 else f"[masked-{masked}]", key, item


def _shape(value):
    # Вхід — тільки дерево типів, не зразок відповіді.
    if isinstance(value, dict):
        return {key: _shape(item) for key, _, item in _fields(value)}
    if isinstance(value, list):
        return [_shape(item) for item in value]
    return value if isinstance(value, str) and value in SHAPE_TYPES else None


def sanitize_sample(value, *, _key: str = "", _sensitive: bool = False):
    """Залишає структуру, замінюючи текстові й позначені персональні значення."""
    key = re.sub(r"[^a-z0-9]", "", _key.lower())
    sensitive = _sensitive or key in SECRET_KEYS or bool(SECRET_FIELD.search(key))
    if isinstance(value, dict):
        return {
            output: (_shape(item) if original == "json_shape" and not sensitive
                     else sanitize_sample(item, _key=original, _sensitive=sensitive))
            for output, original, item in _fields(value)
        }
    if isinstance(value, list):
        return [sanitize_sample(item, _key=_key, _sensitive=sensitive) for item in value]
    if value is None or isinstance(value, bool):
        return value
    if sensitive:
        return MASK if isinstance(value, str) else type(value)(0)
    if isinstance(value, str):
        if not value:
            return value
        if key == "url":
            return safe_url(value)
        if key == "method" and HTTP_METHOD.fullmatch(value):
            return value
        if key == "contenttype" and MIME.fullmatch(value):
            return value
        if key in {"ean", "gtin", "lagerid", "productid", "externalproductid", "sku"} and re.fullmatch(r"[0-9]{1,14}", value):
            return value
        return MASK
    if isinstance(value, int) and abs(value) >= 10**8 and key not in {
        "ean", "gtin", "lagerid", "productid", "externalproductid", "sku"
    }:
        return 0
    return value


def sanitize_file(source: Path, target: Path) -> None:
    text = source.read_text(encoding="utf-8")
    if source.suffix.lower() == ".jsonl":
        result = "".join(
            json.dumps(sanitize_sample(json.loads(line)), ensure_ascii=False) + "\n"
            for line in text.splitlines() if line.strip()
        )
    else:
        result = json.dumps(sanitize_sample(json.loads(text)), ensure_ascii=False, indent=2) + "\n"
    with target.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(result)


# `network` ABKit не повертає тіла. Пасивно будуємо тільки дерево типів JSON
# для fetch/XHR на сайті мережі, без зміни запитів і без повторного завантаження.
# Сторінки авторизації поза доменом, коди, токени й самі значення не передаємо.
_OBSERVE_JSON = r"""
(() => {
    const domain = DOMAIN;
    const sameSite = (host) => host === domain || host.endsWith('.' + domain);
    if (!sameSite(location.hostname)) return;
    const send = window.webkit.messageHandlers.stencil;
    const parse = JSON.parse.bind(JSON);
    const stringify = JSON.stringify.bind(JSON);
    const marker = MARKER;
    const mime = (value) => (value || '').split(';')[0].trim().toLowerCase();
    const isJSON = (type) => type === 'application/json' || type.endsWith('+json');
    const shape = (value, depth, budget) => {
        if (value === null) return 'null';
        if (typeof value !== 'object') return typeof value;
        if (Array.isArray(value)) {
            if (!depth || !budget.left) return 'array';
            return value.slice(0, 3).map((item) => shape(item, depth - 1, budget));
        }
        if (!depth || !budget.left) return 'object';
        const result = Object.create(null);
        let masked = 0;
        for (const key of Object.keys(value)) {
            if (!budget.left) break;
            budget.left--;
            const field = /^[A-Za-z_$][A-Za-z0-9_$.-]{0,63}$/.test(key) ? key : `[masked-${++masked}]`;
            result[field] = shape(value[key], depth - 1, budget);
        }
        return result;
    };
    const observe = async (url, method, status, type, read) => {
        try {
            const address = new URL(url);
            if (!sameSite(address.hostname) || !isJSON(type) ||
                /(?:auth|login|logout|token|otp|session|password)/i.test(address.pathname)) return;
            address.search = '';
            address.hash = '';
            // Клонуємо до того, як обробник сайту прочитає оригінал.
            const value = await read();
            send.postMessage(stringify({marker, url: address.href, method: String(method).toUpperCase(), status,
                                        mime: type, shape: shape(value, 8, {left: 300})}));
        } catch (_) {}
    };
    const readJSON = async (response) => {
        const reader = response.clone().body.getReader();
        const decoder = new TextDecoder();
        let text = '', bytes = 0;
        for (;;) {
            const {done, value} = await reader.read();
            if (done) return parse(text + decoder.decode());
            bytes += value.byteLength;
            if (bytes > 1024 * 1024) {
                reader.cancel().catch(() => {});
                throw Error();
            }
            text += decoder.decode(value, {stream: true});
        }
    };
    const fetch = window.fetch;
    window.fetch = function(input, init) {
        const promise = Reflect.apply(fetch, this, arguments);
        promise.then((res) => {
            if (res.url) return observe(res.url, init?.method || input?.method || 'GET', res.status,
                                        mime(res.headers.get('content-type')), () => readJSON(res));
        }).catch(() => {});
        return promise;
    };
    const open = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function(method) {
        const result = Reflect.apply(open, this, arguments);
        this.addEventListener('loadend', () => {
            if (this.responseURL) observe(this.responseURL, method, this.status,
                mime(this.getResponseHeader('content-type')), () => {
                    if (this.responseType === 'json') return this.response;
                    if (this.responseText.length <= 1024 * 1024) return parse(this.responseText);
                    throw Error();
                });
        }, {once: true});
        return result;
    };
})();
"""


def _write_row(stream, row: dict | None) -> None:
    if row is not None:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


async def _record(host, block: int, stream, marker: str) -> None:
    after = 0
    methods: dict[int, str] = {}
    while True:
        batch = await host.call("events", block=block, after=after, wait=True)
        after = batch["next"]
        if batch.get("dropped"):
            methods.clear()
            print("Частина мережевих подій ABKit недоступна.", file=sys.stderr)
        for event in batch["events"]:
            kind = event["type"]
            if kind == "request":
                methods[event["id"]] = event["method"]
            elif kind == "response":
                _write_row(stream, network_record(methods.get(event["id"], ""), event))
            elif kind in {"requestFinished", "requestFailed"}:
                method = methods.pop(event["id"], "")
                if kind == "requestFailed":
                    _write_row(stream, network_record(method, event))
            elif kind == "message":
                try:
                    body = json.loads(event["body"])
                except (ValueError, TypeError):
                    continue
                if isinstance(body, dict) and body.get("marker") == marker:
                    row = network_record(body["method"], body)
                    if row is not None:
                        row["json_shape"] = _shape(body["shape"])
                        _write_row(stream, row)
        stream.flush()


_TK_KEYS = {
    "BackSpace": "Backspace", "Return": "Enter", "KP_Enter": "Enter", "Escape": "Escape", "Tab": "Tab",
    "ISO_Left_Tab": "Tab", "Delete": "Delete", "Home": "Home", "End": "End", "Prior": "PageUp",
    "Next": "PageDown", **{key: f"Arrow{key}" for key in ("Left", "Right", "Up", "Down")},
}


async def _desktop(host, block: int, root, canvas, record: asyncio.Task, domain: str) -> None:
    import tkinter as tk

    closed = False
    navigation = None
    steps: list[dict] = []
    previous = None
    image = None
    layer = canvas.create_image(0, 0, anchor="nw")

    toolbar = tk.Frame(root)
    toolbar.pack(before=canvas, fill="x")
    address = tk.Entry(toolbar)
    address.pack(side="left", fill="x", expand=True)
    hint = tk.Label(toolbar)
    hint.pack(side="right")

    def navigate(_event=None):
        nonlocal navigation
        url = address.get().strip()
        try:
            target = urlsplit(url)
            hostname = target.hostname or ""
            allowed = (target.scheme == "https" and target.username is None
                       and (hostname == domain or hostname.endswith("." + domain)))
        except ValueError:
            allowed = False
        if allowed:
            address.delete(0, "end")
            hint.configure(text="")
            navigation = ("goto", {"url": url})
            canvas.focus_set()
        else:
            hint.configure(text="Вкажіть HTTPS-адресу мережі")

    def back():
        nonlocal navigation
        navigation = ("nav", {"go": "back"})
        canvas.focus_set()

    tk.Button(toolbar, text="Назад", command=back).pack(side="right")
    tk.Button(toolbar, text="Відкрити адресу", command=navigate).pack(side="right")
    address.bind("<Return>", navigate)

    def close():
        nonlocal closed
        closed = True

    def mouse(event, action):
        steps.append({"type": "mouse", "action": action, "x": event.x, "y": event.y, "button": "left"})

    def wheel(event, direction):
        steps.append({"type": "wheel", "x": event.x, "y": event.y, "dx": 0,
                      "dy": 80 * direction, "precise": False})

    def key(event):
        if event.char and event.char.isprintable() and not event.state & 4:
            steps.append({"type": "text", "text": event.char})
        elif event.state & 4 and event.keysym.lower() == "v":
            with suppress(tk.TclError):
                steps.append({"type": "text", "text": root.clipboard_get()})
        elif mapped := _TK_KEYS.get(event.keysym) or ("a" if event.state & 4 and event.keysym == "a" else None):
            mods = [name for mask, name in ((1, "shift"), (4, "ctrl")) if event.state & mask]
            steps.extend({"type": "key", "action": action, "key": mapped, "mods": mods}
                         for action in ("down", "up"))

    root.protocol("WM_DELETE_WINDOW", close)
    canvas.bind("<Motion>", lambda event: mouse(event, "move"))
    canvas.bind("<ButtonPress-1>", lambda event: mouse(event, "down"))
    canvas.bind("<ButtonRelease-1>", lambda event: mouse(event, "up"))
    canvas.bind("<Button-4>", lambda event: wheel(event, -1))
    canvas.bind("<Button-5>", lambda event: wheel(event, 1))
    canvas.bind("<MouseWheel>", lambda event: wheel(event, -1 if event.delta > 0 else 1))
    canvas.bind("<KeyPress>", key)
    canvas.focus_set()
    while not closed:
        root.update()
        if record.done():
            await record
        if closed:
            break
        if navigation:
            op, fields = navigation
            navigation = None
            await host.call(op, block=block, **fields)
        if steps:
            await host.call("input", block=block, events=steps, live=True)
            steps.clear()
        frame = await host.call("capture", block=block, format="png")
        data = frame["data"]
        if data != previous:
            previous = data
            image = tk.PhotoImage(data=data, format="png")
            canvas.itemconfigure(layer, image=image)
        await asyncio.sleep(0.08)


async def _probe(chain: str, executable: Path, output: Path) -> None:
    import secrets
    import tempfile
    import tkinter as tk

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from price_radar.app.browser import AbHost

    root = tk.Tk()
    try:
        root.title(f"Ціновий радар — {chain} · ABKit")
        width = min(root.winfo_screenwidth() - 32, 1280)
        height = min(root.winfo_screenheight() - 100, 800)
        root.resizable(False, False)
        canvas = tk.Canvas(root, width=width, height=height, highlightthickness=0)
        canvas.pack()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(output, flags, 0o600), "w", encoding="utf-8", newline="\n") as stream:
            with tempfile.TemporaryDirectory(prefix="account-probe-") as temporary:
                host = await AbHost.start(executable, Path(temporary))
                try:
                    block = (await host.call("open", width=width, height=height, profile=None))["block"]
                    marker = secrets.token_hex(16)
                    domain = urlsplit(SITES[chain]).hostname.removeprefix("www.")
                    script = _OBSERVE_JSON.replace("DOMAIN", json.dumps(domain)).replace("MARKER", json.dumps(marker))
                    await host.call("scripts", block=block, scripts=[
                        {"source": script, "world": "page", "frames": "all", "at": "start"},
                    ])
                    record = asyncio.create_task(_record(host, block, stream, marker))
                    try:
                        await host.call("goto", block=block, url=SITES[chain])
                        print("Увійдіть вручну у вікні ABKit. Закрийте вікно, щоб завершити запис.")
                        await _desktop(host, block, root, canvas, record, domain)
                    finally:
                        record.cancel()
                        with suppress(asyncio.CancelledError):
                            await record
                finally:
                    await host.close()
    finally:
        root.destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--chain", choices=SITES, help="мережа для ручного входу")
    mode.add_argument("--sanitize", nargs=2, type=Path, metavar=("ВХІД", "ВИХІД"),
                      help="знеособити зразок JSON або JSONL у новий файл")
    parser.add_argument("--output", type=Path, help="новий файл JSONL поза репозиторієм")
    parser.add_argument("--host", type=Path, help="виконуваний файл ABHost (або PRICE_RADAR_ABKIT_HOST)")
    args = parser.parse_args()
    if args.sanitize:
        if args.output or args.host:
            parser.error("--output і --host використовуються тільки з --chain")
        try:
            sanitize_file(*args.sanitize)
        except (OSError, ValueError, RecursionError):
            sys.exit("Не вдалося знеособити зразок: перевірте формат JSON і шляхи файлів.")
        return
    if not args.output:
        parser.error("Для запису необхідний --output поза репозиторієм")
    output = args.output.resolve()
    if output.is_relative_to(ROOT) or any((directory / ".git").exists() for directory in output.parents):
        parser.error("Журнал має бути поза Git-репозиторієм")
    default = Path.home() / ".o2/lib/abkit" / ("ABHost.exe" if os.name == "nt" else "ABHost")
    executable = (args.host or Path(os.environ.get("PRICE_RADAR_ABKIT_HOST", default))).resolve()
    if not executable.is_file():
        parser.error("ABHost не знайдено. Вкажіть шлях через --host або PRICE_RADAR_ABKIT_HOST.")
    try:
        asyncio.run(_probe(args.chain, executable, output))
    except KeyboardInterrupt:
        pass
    except Exception:
        # Помилки ABHost і сторінки іноді містять приватні URL чи інші дані.
        sys.exit("Не вдалося завершити запис. Перевірте ABHost, Python із Tk, дисплей і шлях журналу.")


if __name__ == "__main__":
    main()
