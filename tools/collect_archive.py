"""Публічний збір класу B із запису: python -m tools.collect_archive replay --help."""

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic

from price_radar.app.archive_collector import ArchiveReplayError, collect_replay, read_recording
from price_radar.app.clock import Clock


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Помилковий аргумент може містити пароль; не відлунюємо його.
        raise ArchiveReplayError('invalid_arguments')


class _ReplayClock(Clock):
    def __init__(self, at: datetime):
        self._at = at
        self._start = monotonic()

    def now(self) -> datetime:
        return self._at + timedelta(seconds=monotonic() - self._start)


def _instant(text: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
        if value.utcoffset() is not None and 2 <= value.year <= 9998:
            return value.astimezone(UTC)
    except ValueError:
        pass
    raise ArchiveReplayError('invalid_replay_time')


def _emit(report, *, stream):
    print(json.dumps(report, ensure_ascii=False), file=stream, flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description='Автономний збір класу B із публічних записів. '
                                 'Живого режиму немає: H.0a потребує трьох ночей 3.9 і згоди Q122; '
                                 'це не дозвіл на публікацію (H.4).')
    commands = parser.add_subparsers(dest='command', required=True)
    replay = commands.add_parser('replay', help='Відтворити каталог в окремій PostgreSQL БД',
                                 description='DSN порожньої БД або БД попереднього відтворення: PRICE_RADAR_ARCHIVE_DSN. '
                                             'Діагностика — JSONL без сирих даних запису. Нічого не публікується.')
    replay.add_argument('recording', type=Path, help='JSON v1: список stores, не більше однієї публічної філії '
                        'на мережу; без акаунтів, cookies і приватної географії. Збережіть той самий набір '
                        'філій під час продовження вікна. Приклад: tests/fixtures/archive-collector/silpo.json')
    replay.add_argument('--seconds', type=int, default=60, help='Межа часу роботи з каталогом, типово 60 с')
    replay.add_argument('--at', type=_instant, help='Початок часу відтворення ISO 8601 із поясом; '
                        'далі час плине звичайно. Без параметра — поточний час. '
                        'Для продовження задайте час у тому самому вікні, не раніше останньої спроби.')
    try:
        args = parser.parse_args(argv)
        if not 1 <= args.seconds <= 86400:
            raise ArchiveReplayError('invalid_duration')
        dsn = os.environ.get('PRICE_RADAR_ARCHIVE_DSN')
        if not dsn:
            raise ArchiveReplayError('archive_database_required')
        recording = read_recording(args.recording.read_bytes())
        clock = _ReplayClock(args.at) if args.at else Clock()
        report = asyncio.run(collect_replay(dsn, recording, clock=clock, seconds=args.seconds,
                                            emit=lambda event: _emit(event, stream=sys.stdout)))
    except ArchiveReplayError as error:
        _emit({'error': str(error)}, stream=sys.stderr)
        return 2
    except OSError:
        _emit({'error': 'recording_unavailable'}, stream=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return int(report['state'] != 'complete')


if __name__ == '__main__':
    sys.exit(main())
