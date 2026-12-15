#!/usr/bin/env python3
"""Вирізає мінімальний фрагмент публічної відповіді для тестів провайдера."""

import argparse
import json
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

USER_AGENT = "PriceRadar fixtures (+https://github.com/07artem132/ha-price-radar)"
MAX_BYTES = 10 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(url: str) -> bytes:
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username is not None or target.fragment:
        raise ValueError("Потрібна публічна HTTPS-адреса без облікових даних або фрагмента")
    time.sleep(1)
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with build_opener(_NoRedirect()).open(request, timeout=20) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("Розмір відповіді перевищує 10 МіБ")
    return body


def _json_fragment(body: bytes, pointer: str, fields: list[str]) -> str:
    document = json.loads(body)
    for part in unquote(pointer).split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        document = document[int(key)] if isinstance(document, list) else document[key]
    if fields:
        if isinstance(document, list):
            document = [{key: item[key] for key in fields if key in item} for item in document]
        else:
            document = {key: document[key] for key in fields if key in document}
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def _html_fragment(body: bytes, start: str, end: str) -> str:
    text = body.decode("utf-8")
    first = text.index(start)
    last = text.index(end, first + len(start)) + len(end)
    return text[first:last] + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="публічна HTTPS-адреса, без входу в акаунт")
    parser.add_argument("output", type=Path, help="файл під tests/fixtures/providers/")
    fragment = parser.add_mutually_exclusive_group(required=True)
    fragment.add_argument("--json-pointer", help="шлях RFC 6901 до фрагмента JSON; порожній для кореня з --field")
    fragment.add_argument("--html-between", nargs=2, metavar=("ПОЧАТОК", "КІНЕЦЬ"), help="межі фрагмента HTML включно")
    parser.add_argument("--field", action="append", default=[], help="поле об'єкта JSON, яке лишиться у фікстурі")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1] / "tests/fixtures/providers"
    output = args.output.resolve()
    if not output.is_relative_to(root):
        parser.error("Файл призначення має бути під tests/fixtures/providers/")
    if args.json_pointer is not None and not (
        args.json_pointer.startswith("/") or (args.json_pointer == "" and args.field)
    ):
        parser.error("Вкажіть JSON Pointer або явно виберіть поля кореневого об'єкта")
    if args.html_between is not None and (args.field or not all(args.html_between)):
        parser.error("Для HTML вкажіть дві непорожні межі без --field")

    try:
        body = _fetch(args.url)
        if args.html_between is None:
            result = _json_fragment(body, args.json_pointer, args.field)
        else:
            result = _html_fragment(body, *args.html_between)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result, encoding="utf-8", newline="\n")
    except HTTPError as exc:
        sys.exit(f"Не вдалося записати фікстуру: HTTP {exc.code}. Не повторюйте запит на 403/429.")
    except (OSError, URLError, ValueError, KeyError, IndexError, TypeError):
        sys.exit("Не вдалося записати фікстуру. Перевірте адресу, межі фрагмента й шлях файлу.")


if __name__ == "__main__":
    main()
