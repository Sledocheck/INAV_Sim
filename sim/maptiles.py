"""Скачивание спутниковых тайлов и сборка обзорных JPEG для карт."""
from __future__ import annotations

import json
import math
import shutil
import time
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.error import HTTPError

from PySide6.QtCore import QRectF
from PySide6.QtGui import (QColor, QImage, QPainter, qBlue, qGreen, qRed,
                           qRgba)

from .maps import BUILTIN_UID, MapPreset, data_dir

TILE = 256
R_EARTH = 6378137.0
UA = "SKYLOCK-sim/1.0 (offline satellite tiles)"
GOOGLE = "https://mt1.google.com/vt/lyrs=s&x=%d&y=%d&z=%d"
TERRAIN = ("https://s3.amazonaws.com/elevation-tiles-prod/terrarium/"
           "%d/%d/%d.png")
TERRAIN_GRID = 256
RELIEF_PX = 1024
BASE_ZOOM = 14       # обзорный слой, который качается всегда


def world_px(lat: float, lon: float, z: int) -> tuple[float, float]:
    n = float(2 ** z) * TILE
    px = (lon + 180.0) / 360.0 * n
    py = (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n
    return px, py


def mpp(z: int, lat: float) -> float:
    return (2.0 * math.pi * R_EARTH * math.cos(math.radians(lat))
            / (2 ** z * TILE))


def specs(p: MapPreset) -> list[tuple[int, float]]:
    """(зум, половина стороны покрытия в метрах) для офлайн-загрузки.

    Пирамида выводится из ``detail_km`` — радиуса чётких тайлов z19:
    каждый следующий (более грубый) уровень покрывает в 2^Δz раз большую
    площадь, поэтому число тайлов на уровень примерно одинаковое.
    По умолчанию 0.75 км даёт прежние 1.5 / 6 / вся область.
    """
    r = max(1.0, float(p.radius_km)) * 1000.0
    base = min(r, max(200.0,
                      float(getattr(p, "detail_km", 0.75)) * 1000.0))
    return [
        (14, r),
        (16, min(r, base * 8.0)),
        (18, min(r, base * 2.0)),
        (19, min(r, base)),
    ]


def _range(lat: float, lon: float, z: int, half_m: float):
    res = mpp(z, lat)
    cx, cy = world_px(lat, lon, z)
    half_px = max(1.0, half_m / max(0.01, res))
    tx0 = int((cx - half_px) // TILE)
    tx1 = int((cx + half_px) // TILE)
    ty0 = int((cy - half_px) // TILE)
    ty1 = int((cy + half_px) // TILE)
    return cx, cy, tx0, tx1, ty0, ty1


def terrain_zoom(p: MapPreset) -> int:
    """Зум DEM: сетка рельефа 257 узлов на 2 радиуса."""
    r = max(1.0, float(p.radius_km)) * 1000.0
    step = 2.0 * r / TERRAIN_GRID
    desired = max(1.0, step / 4.0)
    z = int(round(math.log2(2.0 * math.pi * R_EARTH
                            * math.cos(math.radians(p.center_lat))
                            / (TILE * desired))))
    return max(10, min(14, z))


def terrain_jobs(p: MapPreset) -> tuple[int, list[tuple[int, int, int]]]:
    z = terrain_zoom(p)
    r = max(1.0, float(p.radius_km)) * 1000.0
    _cx, _cy, tx0, tx1, ty0, ty1 = _range(
        p.center_lat, p.center_lon, z, r)
    return z, [(z, tx, ty) for ty in range(ty0, ty1 + 1)
               for tx in range(tx0, tx1 + 1)]


def coverage(p: MapPreset, mode: str = "full") -> list[tuple[int, float]]:
    """Радиусы покрытия уровней — то, что пишется в ``tiles.json``.

    ``base`` (стриминг): все уровни объявлены на всю область. Это не
    объём загрузки, а разрешение «где вообще можно брать чёткие тайлы»:
    стример качает только видимое, диск растёт по факту полёта.
    ``full`` (офлайн): пирамида от ``detail_km`` — конечный объём.
    """
    if mode == "base":
        r = max(1.0, float(p.radius_km)) * 1000.0
        return [(z, r) for z in (14, 16, 18, 19)]
    return specs(p)


def estimate(p: MapPreset, mode: str = "full") -> int:
    """Сколько тайлов скачает :func:`download_map` в этом режиме.

    ``mode="base"`` — только обзорный слой (z14) и рельеф; остальное
    догружается в полёте (LOD-стриминг).
    """
    total = 0
    for z, half_m in specs(p):
        if mode == "base" and z != BASE_ZOOM:
            continue
        _cx, _cy, tx0, tx1, ty0, ty1 = _range(
            p.center_lat, p.center_lon, z, half_m)
        total += (tx1 - tx0 + 1) * (ty1 - ty0 + 1)
    total += len(terrain_jobs(p)[1])
    return total


def _url(z: int, x: int, y: int) -> str:
    return GOOGLE % (x, y, z)


def _fetch(url: str, path: Path, min_size: int = 800) -> bool:
    if path.is_file() and path.stat().st_size > min_size:
        return True
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=25) as r:
                data = r.read()
            if len(data) < min_size:
                raise ValueError("мало данных")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return True
        except HTTPError as e:
            if e.code in (403, 404):
                return False
            time.sleep(0.4 * (attempt + 1))
        except Exception:  # noqa: BLE001
            time.sleep(0.4 * (attempt + 1))
    return False


def _overview(p: MapPreset, root: Path, z: int, half_m: float,
              name: str) -> Path | None:
    res = mpp(z, p.center_lat)
    cx, cy, tx0, tx1, ty0, ty1 = _range(
        p.center_lat, p.center_lon, z, half_m)
    half_px = max(1.0, half_m / max(0.01, res))
    target = int(min(4096.0, max(256.0, math.ceil(2.0 * half_px))))
    scale = target / (2.0 * half_px)
    img = QImage(target, target, QImage.Format_RGB32)
    img.fill(QColor("#0b1526"))
    painter = QPainter(img)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    x_left = cx - half_px
    y_top = cy - half_px
    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            src = QImage(str(root / "tiles" / str(z)
                             / ("%d_%d.jpg" % (tx, ty))))
            if src.isNull():
                continue
            dx = (tx * TILE - x_left) * scale
            dy = (ty * TILE - y_top) * scale
            w = TILE * scale
            painter.drawImage(QRectF(dx, dy, w + 0.6, w + 0.6), src)
    painter.end()
    jpg = root / (name + ".jpg")
    if not img.save(str(jpg), "JPG", 88):
        return None
    meta = {
        "center_lat": p.center_lat, "center_lon": p.center_lon,
        "width_m": 2.0 * half_m, "height_m": 2.0 * half_m,
        "meters_per_pixel": (2.0 * half_m) / float(target),
        "zoom": z, "size_px": target, "source": p.source,
        "image": jpg.name, "north_up": True,
    }
    (root / (name + ".json")).write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return jpg


def _terrain_sample(tiles: dict, px: float, py: float) -> float | None:
    tx, ty = int(px // TILE), int(py // TILE)
    img = tiles.get((tx, ty))
    if img is None or img.isNull():
        return None
    x0 = int(min(TILE - 1, max(0.0, px - tx * TILE)))
    y0 = int(min(TILE - 1, max(0.0, py - ty * TILE)))
    c = img.pixel(x0, y0)
    return (qRed(c) * 256.0 + qGreen(c) + qBlue(c) / 256.0) - 32768.0


def _blur(heights: list[list[float]]) -> list[list[float]]:
    n = len(heights) - 1
    out = []
    for j in range(n + 1):
        row = []
        for i in range(n + 1):
            acc = 0.0
            k = 0
            for dj in (-1, 0, 1):
                for di in (-1, 0, 1):
                    jj = min(n, max(0, j + dj))
                    ii = min(n, max(0, i + di))
                    acc += heights[jj][ii]
                    k += 1
            row.append(acc / k)
        out.append(row)
    return out


def _build_terrain(p: MapPreset, root: Path) -> bool:
    """Собрать terrain.json и relief.png из скачанных DEM-тайлов."""
    z, jobs = terrain_jobs(p)
    tiles: dict[tuple[int, int], QImage] = {}
    for _z, tx, ty in jobs:
        path = root / "dem" / str(z) / ("%d_%d.png" % (tx, ty))
        img = QImage(str(path))
        if not img.isNull():
            tiles[(tx, ty)] = img
    if not tiles:
        return False
    r = max(1.0, float(p.radius_km)) * 1000.0
    width_m = height_m = 2.0 * r
    cos_lat = math.cos(math.radians(p.center_lat))
    heights: list[list[float]] = []
    lo, hi = 1e9, -1e9
    for j in range(TERRAIN_GRID + 1):
        x = (0.5 - j / TERRAIN_GRID) * height_m
        row = []
        for i in range(TERRAIN_GRID + 1):
            y = (i / TERRAIN_GRID - 0.5) * width_m
            lat = p.center_lat + math.degrees(x / R_EARTH)
            lon = p.center_lon + math.degrees(
                y / (R_EARTH * max(0.05, cos_lat)))
            px, py = world_px(lat, lon, z)
            h = _terrain_sample(tiles, px, py)
            if h is None:
                h = 0.0
            h = round(h, 1)
            row.append(h)
            lo, hi = min(lo, h), max(hi, h)
        heights.append(row)
    meta = {
        "center_lat": p.center_lat, "center_lon": p.center_lon,
        "width_m": round(width_m, 1), "height_m": round(height_m, 1),
        "cols": TERRAIN_GRID + 1, "rows": TERRAIN_GRID + 1,
        "step_m": round(width_m / TERRAIN_GRID, 2),
        "min_h": round(lo, 1), "max_h": round(hi, 1),
        "source": "AWS Terrain Tiles (terrarium, SRTM et al.)",
        "heights": heights,
    }
    (root / "terrain.json").write_text(
        json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    smooth = _blur(heights)
    # Hillshade: свет как у солнца в симуляторе (азимут 38°, высота 24°).
    az, el = math.radians(38.0), math.radians(24.0)
    lx = math.cos(el) * math.cos(az)
    ly = math.cos(el) * math.sin(az)
    lz = math.sin(el)
    img = QImage(RELIEF_PX, RELIEF_PX, QImage.Format_ARGB32_Premultiplied)
    img.fill(QColor(0, 0, 0, 0))
    cell = width_m / TERRAIN_GRID
    n = TERRAIN_GRID
    for j in range(RELIEF_PX):
        gj = j * n // (RELIEF_PX - 1)
        for i in range(RELIEF_PX):
            gi = i * n // (RELIEF_PX - 1)
            hl = smooth[gj][max(0, gi - 1)]
            hr = smooth[gj][min(n, gi + 1)]
            hu = smooth[max(0, gj - 1)][gi]
            hd = smooth[min(n, gj + 1)][gi]
            gx = (hu - hd) / (2.0 * cell)
            gy = (hr - hl) / (2.0 * cell)
            dot = (-gx * lx - gy * ly + lz) / math.sqrt(
                gx * gx + gy * gy + 1.0)
            shade = max(0.0, min(1.0, 0.5 + 1.6 * (dot - lz)))
            if shade >= 0.5:
                a = int(min(1.0, (shade - 0.5) * 2.6) * 110)
                img.setPixel(i, j, qRgba(255, 255, 255, a))
            else:
                a = int(min(1.0, (0.5 - shade) * 2.6) * 110)
                img.setPixel(i, j, qRgba(0, 0, 0, a))
    return bool(img.save(str(root / "relief.png"), "PNG"))


def download_map(p: MapPreset, *, progress=None, cancel=None,
                 mode: str = "full") -> tuple[bool, str]:
    """Скачать тайлы и обзорные слои. progress(done, total), cancel().

    ``mode="base"`` — только обзорный слой z14 (и рельеф): остальные
    уровни помечаются в ``tiles.json`` как доступные и догружаются в
    полёте через :class:`tilestream.TileStreamer` (LOD).
    ``mode="full"`` — вся пирамида сразу (офлайн-комплект).
    """
    base_only = (mode == "base")
    if p.uid == BUILTIN_UID:
        return False, "Встроенную карту перекачивать не нужно."
    root = data_dir(p.uid)
    if root.is_dir():
        try:
            prev = json.loads((root / "tiles.json").read_text(
                encoding="utf-8"))
        except (OSError, ValueError):
            prev = {}
        same = (
            abs(float(prev.get("center_lat", 999.0))
                - float(p.center_lat)) < 1e-7
            and abs(float(prev.get("center_lon", 999.0))
                    - float(p.center_lon)) < 1e-7
            and abs(float(prev.get("radius_km", -1.0))
                    - float(p.radius_km)) < 0.05
            and str(prev.get("source") or "") == str(p.source))
        if not same:
            shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    tile_root = root / "tiles"
    tile_root.mkdir(parents=True, exist_ok=True)
    jobs: list[tuple[int, int, int]] = []
    zooms: dict[str, dict] = {}
    for z, half_m in coverage(p, mode):
        cx, cy, tx0, tx1, ty0, ty1 = _range(
            p.center_lat, p.center_lon, z, half_m)
        zooms[str(z)] = {
            "mpp": mpp(z, p.center_lat),
            "origin": [cx, cy], "x": [tx0, tx1], "y": [ty0, ty1],
        }
        if base_only and z != BASE_ZOOM:
            continue
        for ty in range(ty0, ty1 + 1):
            for tx in range(tx0, tx1 + 1):
                jobs.append((z, tx, ty))
    dem_z, dem_jobs = terrain_jobs(p)
    total = len(jobs) + len(dem_jobs)
    if total == 0:
        return False, "Нет тайлов для скачивания."
    done = 0
    ok = 0
    jobs_iter = iter(jobs)
    pending = set()

    def _submit(pool):
        try:
            z, tx, ty = next(jobs_iter)
        except StopIteration:
            return False
        path = tile_root / str(z) / ("%d_%d.jpg" % (tx, ty))
        pending.add(pool.submit(_fetch, _url(z, tx, ty), path))
        return True

    with ThreadPoolExecutor(max_workers=6) as pool:
        for _ in range(12):
            if not _submit(pool):
                break
        while pending:
            if cancel is not None and cancel():
                for fut in pending:
                    fut.cancel()
                return False, "Скачивание отменено."
            done_now, pending = wait(pending,
                                     return_when=FIRST_COMPLETED)
            for fut in done_now:
                try:
                    if fut.result():
                        ok += 1
                except Exception:  # noqa: BLE001
                    pass
                done += 1
                _submit(pool)
            if progress is not None and (done % max(1, total // 200) == 0
                                         or done == total):
                progress(done, total)
    # ── DEM (рельеф) ────────────────────────────────────────
    dem_ok = 0
    if dem_jobs:
        dem_iter = iter(dem_jobs)
        pending = set()

        def _submit_dem(pool):
            try:
                z, tx, ty = next(dem_iter)
            except StopIteration:
                return False
            path = (root / "dem" / str(z)
                    / ("%d_%d.png" % (tx, ty)))
            pending.add(pool.submit(
                _fetch, TERRAIN % (z, tx, ty), path, 100))
            return True

        with ThreadPoolExecutor(max_workers=6) as pool:
            for _ in range(12):
                if not _submit_dem(pool):
                    break
            while pending:
                if cancel is not None and cancel():
                    for fut in pending:
                        fut.cancel()
                    return False, "Скачивание отменено."
                done_now, pending = wait(pending,
                                         return_when=FIRST_COMPLETED)
                for fut in done_now:
                    try:
                        if fut.result():
                            dem_ok += 1
                    except Exception:  # noqa: BLE001
                        pass
                    done += 1
                    _submit_dem(pool)
                if progress is not None and (
                        done % max(1, total // 200) == 0 or done == total):
                    progress(done, total)
    terrain_ok = _build_terrain(p, root) if dem_ok else False
    complete = ok >= len(jobs) * 0.98
    meta = {
        "center_lat": p.center_lat, "center_lon": p.center_lon,
        "radius_km": p.radius_km,
        "detail_km": float(getattr(p, "detail_km", 0.75)),
        "tile_px": TILE, "source": p.source, "zooms": zooms,
        "terrain": bool(terrain_ok), "complete": bool(complete),
        # base: остальные уровни качаются в полёте по потребности.
        "stream": bool(base_only),
    }
    (root / "tiles.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    # Обзорные JPEG: z14 — вся область; z16/z18 — только если скачаны
    # (в режиме base их тайлов ещё нет, мозаика была бы пустой).
    for z, half_m in specs(p):
        if z > 18 or (base_only and z != BASE_ZOOM):
            continue
        name = "overview" if z == 14 else ("overview_z%d" % z)
        _overview(p, root, z, half_m, name)
    if not complete:
        return False, ("Скачано %d из %d тайлов. Проверьте интернет "
                       "или источник." % (ok, len(jobs)))
    tail = (", рельеф собран" if terrain_ok
            else " (рельеф скачать не удалось)")
    if base_only:
        return True, ("Готово: базовый слой %d тайлов%s. Остальные "
                      "уровни догружаются в полёте." % (ok, tail))
    return True, ("Готово: %d тайлов карты%s." % (ok, tail))


__all__ = ["download_map", "estimate", "mpp", "specs", "terrain_jobs",
           "terrain_zoom", "world_px"]
