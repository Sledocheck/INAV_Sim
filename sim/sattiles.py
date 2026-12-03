"""Тайлы спутниковой карты (Esri World Imagery) с загрузкой по требованию.

Готовит ``tools/make_tiles.py``. Здесь — привязка тайлов к миру, LRU-кэш
расшифрованных картинок и тонирование по рельефу (чтобы 3D-меш был
освещён склонaми, а не выглядел плоским).

Оси как в мире: x — север, y — восток. Тайл 256×256, север сверху.
"""
from __future__ import annotations

import json
import math
import sys
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage, QPainter

from .maps import active_data_dir

SHADE_AZ = math.radians(38.0)
SHADE_EL = math.radians(24.0)


class SatTiles:
    """Набор тайлов + кэш и выборка по миру."""

    def __init__(self, root: Path, meta: dict):
        self.root = Path(root)
        self.meta = meta or {}
        self.tile_px = int(self.meta.get("tile_px", 256))
        self.zooms = sorted(int(z) for z in (self.meta.get("zooms") or {}))
        # stream=True: недостающие тайлы разрешено догружать в полёте.
        self.stream = bool(self.meta.get("stream", False))
        self.on_missing = None
        self._cache: OrderedDict = OrderedDict()
        self._max = 420
        self._terrain = None
        self._zero = 0.0
        # Высоты углов тайлов — по требованию (индекс не перечисляем:
        # при стриминге диапазоны уровня могут покрывать всю область).
        self._hs: dict = {}
        self._hs_max = 20000

    def attach_terrain(self, terrain, zero: float = 0.0) -> None:
        """Привязать рельеф: высоты углов считаются по требованию."""
        self._terrain = terrain
        self._zero = float(zero)
        self._hs.clear()

    def items_near(self, z: int, x: float, y: float, radius: float) -> list:
        """Тайлы уровня z вокруг (x, y): индекс считается на месте.

        Диапазоны уровня (x/y в tiles.json) — это «сколько разрешено»
        (при стриминге — вся область), поэтому полный список тайлов
        никогда не строится: перебираем только квадрат вокруг точки.
        """
        info = self._info(z)
        try:
            mpp = float(info.get("mpp", 1.0)) or 1.0
            ox, oy = (float(v) for v in info.get("origin", (0.0, 0.0)))
        except (TypeError, ValueError):
            return []
        xr = info.get("x") or [0, -1]
        yr = info.get("y") or [0, -1]
        try:
            x_lo, x_hi = int(xr[0]), int(xr[1])
            y_lo, y_hi = int(yr[0]), int(yr[1])
        except (IndexError, TypeError, ValueError):
            return []
        size = self.tile_px * mpp
        if size <= 0.0:
            return []
        tp = float(self.tile_px)
        r = float(radius)
        # Предохранитель: не перебирать больше ~64×64 тайлов на запрос.
        if r > size * 32.0:
            r = size * 32.0
        # Центр тайла: cx = -(ty*tp - oy)*mpp - size/2,
        #              cy =  (tx*tp - ox)*mpp + size/2
        ty_a = (oy * mpp - size / 2.0 - (x + r)) / size
        ty_b = (oy * mpp - size / 2.0 - (x - r)) / size
        tx_a = ((y - r) - size / 2.0 + ox * mpp) / size
        tx_b = ((y + r) - size / 2.0 + ox * mpp) / size
        ty0 = max(y_lo, int(math.floor(min(ty_a, ty_b))))
        ty1 = min(y_hi, int(math.ceil(max(ty_a, ty_b))))
        tx0 = max(x_lo, int(math.floor(min(tx_a, tx_b))))
        tx1 = min(x_hi, int(math.ceil(max(tx_a, tx_b))))
        out = []
        r2 = r * r
        for ty in range(ty0, ty1 + 1):
            x0 = -(ty * tp - oy) * mpp
            cx = x0 - size / 2.0
            for tx in range(tx0, tx1 + 1):
                y0 = (tx * tp - ox) * mpp
                cy = y0 + size / 2.0
                dx = cx - x
                dy = cy - y
                if dx * dx + dy * dy <= r2:
                    out.append((tx, ty, cx, cy, size, x0, y0,
                                self._heights(z, tx, ty)))
        return out

    def _heights(self, z: int, tx: int, ty: int) -> tuple:
        """Высоты углов тайла (NW, SW, SE, NE) — с кэшем по тайлу."""
        key = (z, tx, ty)
        hs = self._hs.get(key)
        if hs is not None:
            return hs
        t = self._terrain
        if t is None or not getattr(t, "ok", False):
            hs = (0.0, 0.0, 0.0, 0.0)
        else:
            x0, y0, size = self.tile_rect(z, tx, ty)
            hs = tuple(float(t.height_at(x, y)) - self._zero
                       for x, y in ((x0, y0), (x0 - size, y0),
                                    (x0 - size, y0 + size),
                                    (x0, y0 + size)))
        if len(self._hs) >= self._hs_max:
            self._hs.clear()
        self._hs[key] = hs
        return hs

    def tiles_near(self, z: int, x: float, y: float, radius: float) -> list:
        return [(it[0], it[1], it[2], it[3], it[4])
                for it in self.items_near(z, x, y, radius)]

    # ── загрузка ────────────────────────────────────────────
    @classmethod
    def load(cls, data_path: Path | None = None) -> "SatTiles | None":
        here = Path(__file__).resolve()
        dirs: list[Path] = []
        custom = False
        try:
            from .maps import BUILTIN_UID, active_uid
            if data_path is None:
                data_path = active_data_dir()
                custom = active_uid() != BUILTIN_UID
            dirs.append(Path(data_path))
        except Exception:  # noqa: BLE001
            if data_path is not None:
                dirs.append(Path(data_path))
        if not custom:
            base = getattr(sys, "_MEIPASS", "")
            if base:
                dirs.append(Path(base) / "sim_data")
            if len(here.parents) > 1:
                dirs.append(here.parents[1] / "sim_data")
            dirs.append(Path(sys.executable).resolve().parent / "sim_data")
        seen = set()
        for d in dirs:
            key = str(d.resolve()) if d.is_dir() else str(d)
            if key in seen:
                continue
            seen.add(key)
            path = d / "tiles.json"
            if not path.is_file():
                continue
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not (meta.get("zooms") and (d / "tiles").is_dir()):
                continue
            return cls(d / "tiles", meta)
        return None

    # ── привязка ────────────────────────────────────────────
    def _info(self, z: int) -> dict:
        return self.meta["zooms"].get(str(z)) or {}

    def mpp(self, z: int) -> float:
        try:
            return float(self._info(z).get("mpp", 1.0))
        except (TypeError, ValueError):
            return 1.0

    def tile_rect(self, z: int, tx: int, ty: int) -> tuple[float, float, float]:
        """(x север, y восток) северо-западного угла и размер, метры."""
        info = self._info(z)
        try:
            mpp = float(info.get("mpp", 1.0))
            ox, oy = (float(v) for v in info.get("origin", (0.0, 0.0)))
        except (TypeError, ValueError):
            return 0.0, 0.0, 0.0
        size = self.tile_px * mpp
        y0 = (tx * self.tile_px - ox) * mpp
        x0 = -(ty * self.tile_px - oy) * mpp
        return x0, y0, size

    def bounds(self, z: int) -> tuple[float, float, float, float]:
        """Габариты набора тайлов: x0, y0, x1, y1 (мир, метры)."""
        info = self._info(z)
        xr = info.get("x") or [0, -1]
        yr = info.get("y") or [0, -1]
        mpp = self.mpp(z)
        ox, oy = (float(v) for v in info.get("origin", (0.0, 0.0)))
        size = self.tile_px * mpp
        y0 = (xr[0] * self.tile_px - ox) * mpp
        y1 = ((xr[1] + 1) * self.tile_px - ox) * mpp
        x0 = -((yr[1] + 1) * self.tile_px - oy) * mpp
        x1 = -(yr[0] * self.tile_px - oy) * mpp
        return x0, y0, x1, y1

    def _build_index(self) -> None:
        """Устарело: индекс тайлов больше не строится целиком.

        Оставлено пустым, чтобы старые вызовы (если где-то остались)
        не падали: реальная выборка — в :meth:`items_near`.
        """

    # ── картинки ────────────────────────────────────────────
    def image(self, z: int, tx: int, ty: int) -> QImage | None:
        key = (z, tx, ty)
        img = self._cache.get(key)
        if img is not None:
            self._cache.move_to_end(key)
            return img
        path = self.root / str(z) / ("%d_%d.jpg" % (tx, ty))
        if not path.is_file():
            self._request(z, tx, ty)
            return None
        img = QImage(str(path))
        if img.isNull():
            return None
        img = img.convertToFormat(QImage.Format_RGB32)
        if self._terrain is not None:
            self._tint(img, z, tx, ty)
        self._cache[key] = img
        while len(self._cache) > self._max:
            self._cache.popitem(last=False)
        return img

    def _request(self, z: int, tx: int, ty: int) -> None:
        """Тайла нет на диске: если карта стриминговая — заказать в фоне."""
        if not self.stream or self.on_missing is None:
            return
        info = self._info(z)
        try:
            xr = info.get("x") or ()
            yr = info.get("y") or ()
            if not (int(xr[0]) <= int(tx) <= int(xr[1])
                    and int(yr[0]) <= int(ty) <= int(yr[1])):
                return
        except (IndexError, TypeError, ValueError):
            return
        try:
            self.on_missing(int(z), int(tx), int(ty))
        except Exception:  # noqa: BLE001
            pass

    def _tint(self, img: QImage, z: int, tx: int, ty: int) -> None:
        """Один тон на тайл по уклону рельефа — дешёвая подсветка склонов."""
        t = self._terrain
        try:
            x0, y0, size = self.tile_rect(z, tx, ty)
        except (TypeError, ValueError):
            return
        if size <= 0.0 or t is None or not getattr(t, "ok", False):
            return
        cx, cy = x0 - size / 2.0, y0 + size / 2.0
        half = size / 2.0
        gx = (t.height_at(cx + half, cy) - t.height_at(cx - half, cy)) / size
        gy = (t.height_at(cx, cy + half) - t.height_at(cx, cy - half)) / size
        lx = math.cos(SHADE_EL) * math.cos(SHADE_AZ)
        ly = math.cos(SHADE_EL) * math.sin(SHADE_AZ)
        lz = math.sin(SHADE_EL)
        dot = (-gx * lx - gy * ly + lz) / math.sqrt(gx * gx + gy * gy + 1.0)
        k = max(0.0, min(1.0, 0.5 + 1.6 * (dot - lz)))
        p = QPainter(img)
        p.setCompositionMode(QPainter.CompositionMode_SourceAtop)
        if k >= 0.5:
            a = int(min(1.0, (k - 0.5) * 2.6) * 34)
            p.fillRect(QRectF(0, 0, img.width(), img.height()),
                       QColor(255, 255, 255, a))
        else:
            a = int(min(1.0, (0.5 - k) * 2.6) * 44)
            p.fillRect(QRectF(0, 0, img.width(), img.height()),
                       QColor(0, 0, 0, a))
        p.end()


__all__ = ["SatTiles"]
