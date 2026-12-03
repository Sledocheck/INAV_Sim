"""Рельеф из карты высот (DEM).

Данные готовит ``tools/make_terrain.py`` из AWS Terrain Tiles: сетка
высот вокруг точки старта (по умолчанию ±13.8 км, шаг ~108 м). Высоты
абсолютные (метры над уровнем моря), оси как в мире симулятора:
``x`` — север, ``y`` — восток.

Используется для:
  * столкновения с землёй (а не с плоскостью z=0);
  * посадки домов на настоящую высоту;
  * подсказки в HUD (рельеф под бортом).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


class Terrain:
    """Сетка высот с билинейной выборкой."""

    def __init__(self, data: dict):
        self.center_lat = float(data.get("center_lat", 0.0))
        self.center_lon = float(data.get("center_lon", 0.0))
        self.width_m = float(data.get("width_m", 0.0))
        self.height_m = float(data.get("height_m", 0.0))
        self.cols = int(data.get("cols", 0))
        self.rows = int(data.get("rows", 0))
        self.step_m = float(data.get("step_m", 1.0))
        self.min_h = float(data.get("min_h", 0.0))
        self.max_h = float(data.get("max_h", 0.0))
        self.rows_h: list[list[float]] = data.get("heights") or []
        self.ok = bool(self.rows_h and self.cols >= 2 and self.rows >= 2)

    # ── выборка ─────────────────────────────────────────────
    def height_at(self, x: float, y: float) -> float:
        """Высота (м MSL) в мировой точке; вне сетки — 0."""
        if not self.ok:
            return 0.0
        gx = (0.5 - float(x) / max(1.0, self.height_m)) * (self.rows - 1)
        gy = (float(y) / max(1.0, self.width_m) + 0.5) * (self.cols - 1)
        if gx < 0.0 or gy < 0.0 or gx > self.rows - 1 or gy > self.cols - 1:
            return 0.0
        i0, j0 = int(gy), int(gx)
        i1 = min(self.cols - 1, i0 + 1)
        j1 = min(self.rows - 1, j0 + 1)
        fx, fy = gy - i0, gx - j0
        h00 = self.rows_h[j0][i0]
        h01 = self.rows_h[j0][i1]
        h10 = self.rows_h[j1][i0]
        h11 = self.rows_h[j1][i1]
        top = h00 + (h01 - h00) * fx
        bot = h10 + (h11 - h10) * fx
        return top + (bot - top) * fy

    def __repr__(self) -> str:  # pragma: no cover - отладка
        return "Terrain(%.1fx%.1f км, %.0f..%.0f м)" % (
            self.width_m / 1000.0, self.height_m / 1000.0,
            self.min_h, self.max_h)


_CACHE: Terrain | None = None
_CACHE_PATH = ""
_LOADED = False


def _dirs() -> list[Path]:
    here = Path(__file__).resolve()
    out: list[Path] = []
    base = getattr(sys, "_MEIPASS", "")
    if base:
        out.append(Path(base) / "sim_data")
    if len(here.parents) > 1:
        out.append(here.parents[1] / "sim_data")
    out.append(Path(sys.executable).resolve().parent / "sim_data")
    return out


def load_terrain(force: bool = False) -> Terrain | None:
    """Загрузить terrain.json активной карты (с кэшем на процесс)."""
    global _CACHE, _LOADED, _CACHE_PATH
    try:
        from .maps import active_data_dir, active_uid, BUILTIN_UID
        d = active_data_dir()
        dirs = [d]
        if active_uid() == BUILTIN_UID:
            dirs.extend(_dirs())
    except Exception:  # noqa: BLE001
        d = None
        dirs = _dirs()
    key = str(d) if d is not None else ""
    if _LOADED and not force and key == _CACHE_PATH:
        return _CACHE
    _LOADED = True
    _CACHE_PATH = key
    _CACHE = None
    for d in dirs:
        path = d / "terrain.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            t = Terrain(data)
        except (OSError, ValueError):
            continue
        if t.ok:
            _CACHE = t
            break
    return _CACHE


__all__ = ["Terrain", "load_terrain"]
