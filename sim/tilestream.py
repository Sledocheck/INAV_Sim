"""Фоновое скачивание тайлов карты по требованию (LOD-стриминг).

Зачем: качать всю пирамиду z14/z16/z18/z19 для всей области — это гигабайты,
причём высокое разрешение нужно только там, где реально летаем.  Пресет
скачивает только обзорный базовый уровень (z14), а остальное подгружается
в полёте: рендерер каждый кадр сообщает, какие тайлы ему нужны (по LOD),
а этот модуль качает их в фоне, начиная с самых заметных на экране.

Протокол:
  * ``want(items)`` — заменить список нужных тайлов (``(z, tx, ty)`` в
    порядке важности);
  * ``need(z, tx, ty)`` — точечная заявка (например, миникарта в OSD);
  * ``generation`` — счётчик скачанных тайлов: UI раз в 0.5 с сравнивает
    его и перерисовывает кадр.

Сеть: используется тот же источник, что и у кнопки «Скачать карту»
(``maptiles``).  Без интернета воркеры уходят в паузу после серии ошибок,
симулятор продолжает работать на базовом слое.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from . import maptiles


class TileStreamer:
    """Пул фоновых потоков, качающих недостающие тайлы по приоритету."""

    MAX_WANT = 900          # больше за кадр всё равно не нужно
    MAX_EXTRA = 256
    RETRY_S = 30.0          # повтор после ошибки тайла
    PAUSE_AFTER_ERRORS = 8  # серия ошибок -> пауза (нет сети)
    PAUSE_S = 60.0

    def __init__(self, root, workers: int = 3, rate: float = 8.0,
                 parent=None):
        self.root = Path(root)
        self.rate = max(1.0, float(rate))
        self.generation = 0
        self.paused = False
        self._lock = threading.Lock()
        self._wanted_all: list[tuple[int, int, int]] = []
        self._wanted: list[tuple[int, int, int]] = []
        self._extra: list[tuple[int, int, int]] = []
        self._pending: set = set()
        self._have: set = set()
        self._failed: dict = {}
        self._active: dict = {}
        self._errors = 0
        self._pause_until = 0.0
        self._last_scan = 0.0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []
        for i in range(max(1, int(workers))):
            t = threading.Thread(target=self._run, name="tiles-%d" % i,
                                 daemon=True)
            t.start()
            self._threads.append(t)

    # ── API ─────────────────────────────────────────────────
    def want(self, items) -> None:
        """Список нужных тайлов в порядке важности (заменяет прошлый)."""
        items = list(items)[:self.MAX_WANT]
        with self._lock:
            if items == self._wanted_all:
                return
            self._wanted_all = items
        self._wake.set()

    def need(self, z: int, tx: int, ty: int) -> None:
        """Точечная заявка (radar/старт-карта): живёт до скачивания."""
        item = (int(z), int(tx), int(ty))
        with self._lock:
            if (item in self._pending or item in self._have
                    or len(self._extra) >= self.MAX_EXTRA):
                return
            if item not in self._extra:
                self._extra.append(item)
        self._wake.set()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(0.5)
        self._threads.clear()

    @property
    def queued(self) -> int:
        with self._lock:
            return len(self._wanted) + len(self._extra)

    def status(self) -> dict:
        """Что происходит сейчас — для индикатора в нижней панели."""
        with self._lock:
            total = len(self._wanted_all)
            missing = len(self._wanted)
            zooms: dict = {}
            for item in self._wanted_all:
                slot = zooms.setdefault(item[0], [0, 0])
                slot[1] += 1
            for item in self._wanted:
                zooms[item[0]][0] += 1
            active = list(self._active.values())
            return {
                "total": total,
                "missing": missing,
                "queued": missing + len(self._extra),
                "active": len(active),
                "tile": active[-1] if active else None,
                "paused": bool(self.paused),
                "zooms": sorted((z, v[0], v[1]) for z, v in zooms.items()),
                "gen": self.generation,
            }

    # ── потоки ──────────────────────────────────────────────
    def _run(self) -> None:
        while not self._stop.is_set():
            self._refresh()
            item = self._take()
            if item is None:
                self._wake.wait(0.25)
                self._wake.clear()
                continue
            ok = self._download(item)
            if self._stop.is_set():
                break
            time.sleep(1.0 / self.rate)
            if not ok:
                continue

    def _refresh(self) -> None:
        """Раз в 0.35 с отбросить тайлы, которые уже лежат на диске."""
        now = time.monotonic()
        if now - self._last_scan < 0.35:
            return
        self._last_scan = now
        with self._lock:
            src = self._wanted_all
        keep = []
        have = set()
        for item in src:
            if item in self._have:
                continue
            path = (self.root / str(item[0])
                    / ("%d_%d.jpg" % (item[1], item[2])))
            try:
                if path.is_file() and path.stat().st_size > 800:
                    have.add(item)
                    continue
            except OSError:
                pass
            keep.append(item)
        if have:
            with self._lock:
                self._have |= have
        with self._lock:
            self._wanted = keep
            self._extra = [it for it in self._extra if it not in self._have]

    def _take(self):
        now = time.time()
        with self._lock:
            if now < self._pause_until:
                self.paused = True
                return None
            self.paused = False
            for source in (self._wanted, self._extra):
                for item in source:
                    if item in self._pending or item in self._have:
                        continue
                    if self._failed.get(item, 0.0) > now:
                        continue
                    self._pending.add(item)
                    return item
        return None

    def _download(self, item) -> bool:
        z, tx, ty = item
        path = self.root / str(z) / ("%d_%d.jpg" % (tx, ty))
        tid = threading.get_ident()
        with self._lock:
            self._active[tid] = item
        ok = False
        try:
            ok = maptiles._fetch(maptiles._url(z, tx, ty), path, 800)
        except Exception:  # noqa: BLE001
            ok = False
        finally:
            with self._lock:
                self._active.pop(tid, None)
        with self._lock:
            self._pending.discard(item)
            if ok:
                self._have.add(item)
                self._failed.pop(item, None)
                self.generation += 1
                self._errors = 0
            else:
                self._failed[item] = time.time() + self.RETRY_S
                self._errors += 1
                if self._errors >= self.PAUSE_AFTER_ERRORS:
                    # похоже, сети нет — не долбим сервер каждым тайлом
                    self._pause_until = time.time() + self.PAUSE_S
                    self._errors = 0
        return ok


__all__ = ["TileStreamer"]
