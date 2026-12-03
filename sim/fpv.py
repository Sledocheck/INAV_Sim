"""FPV-вид от первого лица для чистого симулятора (только физика).

Никакой цели, детекта и OSD борта AIR: небо, земля, полоса, пара ориентиров
и лёгкий HUD с высотой/скоростью/курсом. Камера жёстко закреплена на борту.
"""
from __future__ import annotations

import json
import math
import os
import random
import sys
import time
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush, QColor, QFont, QImage, QLinearGradient, QPainter,
    QPen, QPolygonF, QRadialGradient, QRegion, QSurfaceFormat, QTransform,
)
from PySide6.QtOpenGLWidgets import QOpenGLWidget

from .camera import Camera, Pose
from .gl_terrain import GlTerrain
from .maps import BUILTIN_UID, active_data_dir, active_uid
from .osd import OsdRenderer
from .sattiles import SatTiles
from .target_model import BOX_FACES, MODEL_BOXES, mv, project_model
from .tilestream import TileStreamer


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _sim_dirs() -> list[Path]:
    """Где искать sim_data (исходники, EXE, PyInstaller)."""
    here = Path(__file__).resolve()
    out: list[Path] = []
    base = getattr(sys, "_MEIPASS", "")
    if base:
        out.append(Path(base) / "sim_data")
    if len(here.parents) > 1:
        out.append(here.parents[1] / "sim_data")
    out.append(Path(sys.executable).resolve().parent / "sim_data")
    return out


# Горизонтальный FOV обзорной камеры (облёт цели). Кадр борта остаётся
# на цифровом FOV симулятора; это отдельный «операторский» вид.
_ORBIT_FOV = 65.0


def _make_scene() -> list[tuple[float, float, float, float, float]]:
    """Детерминированные постройки вокруг старта: (x, y, w, d, h)."""
    rnd = random.Random(20261119)
    out = []
    for _ in range(30):
        ang = rnd.uniform(-1.1, 1.1)
        dist = rnd.uniform(100.0, 760.0)
        x = math.cos(ang) * dist
        y = math.sin(ang) * dist
        if -120.0 < x < 320.0 and abs(y) < 55.0:
            continue
        w = rnd.uniform(6.0, 26.0)
        d = rnd.uniform(6.0, 26.0)
        h = rnd.uniform(5.0, 30.0)
        out.append((x, y, w, d, h))
    for x in (120.0, 260.0, 420.0):
        for y in (-190.0, -90.0, 120.0, 230.0):
            out.append((x + rnd.uniform(-30, 30), y + rnd.uniform(-30, 30),
                        rnd.uniform(9, 22), rnd.uniform(9, 22),
                        rnd.uniform(6, 26)))
    out.append((150.0, -95.0, 3.0, 3.0, 64.0))   # мачта
    out.append((-30.0, 120.0, 18.0, 30.0, 9.0))  # ангар
    return out


def _clip_rect_polygon(points, w: int, h: int,
                       margin: float = 2.0):
    """Пересечь полигон с прямоугольником экрана (Sutherland–Hodgman)."""
    pts = list(points or ())
    if not pts:
        return None
    xmin, xmax = -margin, float(w) + margin
    ymin, ymax = -margin, float(h) + margin

    def clip(poly, keep, cross):
        out = []
        n = len(poly)
        for i in range(n):
            a = poly[i]
            b = poly[(i + 1) % n]
            ka, kb = keep(a), keep(b)
            if ka:
                out.append(a)
            if ka != kb:
                out.append(cross(a, b))
        return out

    def cx(a, b, x):
        dx = b.x() - a.x()
        if abs(dx) < 1e-9:
            return QPointF(x, a.y())
        return QPointF(x, a.y() + (b.y() - a.y()) * (x - a.x()) / dx)

    def cy(a, b, y):
        dy = b.y() - a.y()
        if abs(dy) < 1e-9:
            return QPointF(a.x(), y)
        return QPointF(a.x() + (b.x() - a.x()) * (y - a.y()) / dy, y)

    for keep, cross in (
            (lambda q: q.x() >= xmin, lambda a, b: cx(a, b, xmin)),
            (lambda q: q.x() <= xmax, lambda a, b: cx(a, b, xmax)),
            (lambda q: q.y() >= ymin, lambda a, b: cy(a, b, ymin)),
            (lambda q: q.y() <= ymax, lambda a, b: cy(a, b, ymax))):
        pts = clip(pts, keep, cross)
        if not pts:
            return None
    return QPolygonF(pts) if len(pts) >= 3 else None


class FpvView(QOpenGLWidget):
    clicked = Signal()
    radar_range_changed = Signal(float)
    radar_follow_changed = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        # Контекст с гарантированным depth-буфером: тайловое поле на GPU
        # рисуется с z-буфером (near-клип делает конвейер, без ручного
        # подразбиения квадов). Версия 2.1 — минимальная для шейдеров,
        # драйвер всё равно отдаёт свой максимум в compatibility-профиле.
        fmt = QSurfaceFormat()
        fmt.setDepthBufferSize(24)
        fmt.setVersion(2, 1)
        fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.NoProfile)
        self.setFormat(fmt)
        self._gl_terrain = None
        self._gpu_terrain = os.environ.get("SKYLOCK_GL_TERRAIN", "1") != "0"
        self._streamer = None
        self._stream_gen = 0
        self.air = None
        self.cfg = None
        self.physics = ""
        self.fps = 0.0
        self.paused = False
        self.crashed = False
        self.collision = False
        self.fov = 160.0
        self.trim = 0.0
        self.target = None
        self.det = None
        self.mode = "AH"
        self.control = "PILOT"
        self.air_data: dict = {}
        self._aim_pt = None
        self._flt_pt = None
        self._aim_hold = None
        self._frame = None
        self.t = 0.0
        self.osd_scale = 1.0
        # Доля крена в развороте AIM/FLT (guidance.roll_comp_pct / 100):
        # 1 — как раньше, 0 — маркеры не вращаются при крене борта.
        self.roll_comp = 1.0
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.home_x = 0.0
        self.home_y = 0.0
        self.radar_x = 0.0
        self.radar_y = 0.0
        self.radar_range = 500.0
        self.radar_follow = False
        # Автомасштаб: радиус подбирается под дистанцию борт–цель, чтобы
        # обе отметки всегда были видны.
        self.radar_auto_zoom = False
        self.radar_lost_s = 1.2
        self.radar_quiet_s = 4.0
        self.radar_accuracy_m = 3.0
        self.radar_delay_s = 0.8
        self.radar_refresh_s = 0.7
        self.osd_target_arrow = True
        self._radar_cx = 0.0
        self._radar_cy = 0.0
        self._radar_range_now = 500.0
        self._radar_zoom_mul = 1.0   # ручной зум поверх автомасштаба
        self._radar_auto_t = None
        self._radar_drag = None
        self.setToolTip("Миникарта: перетаскивание — сдвиг центра, "
                        "+/− — масштаб, 0 — центр между бортом и целью")
        self._target_bbox = None
        self.sat_img = None
        self.sat_meta = None
        self.sat_layers = []
        self.det_size = (1640, 1232)   # кадр цифровой камеры борта, px
        self.sensor_fov = 160.0        # FOV цифровой камеры, °
        self.world_enable = True
        self.world_scale = 1.0
        self.world_zooms = {18, 16, 14}
        self.world_houses = True
        self.buildings = []
        self.relief_img = None
        self.relief_meta = None
        self.world_relief = True
        self.world_mesh = True
        self._sat_tiles = SatTiles.load()
        self._terrain = None
        self.ground_zero = 0.0
        self._load_satellite()
        self._load_buildings()
        self._load_relief()
        self._osd_font = Path(__file__).resolve().parents[1] / "assets" / "font_inav.png"
        self._osd = OsdRenderer(self._osd_font)
        self.osd_screen = None
        self.status_hint = ""
        self._scene = _make_scene()
        self._sans = QFont("Segoe UI")
        self._sans.setPointSize(10)
        # Камера: "board" — от борта, "target" — облёт цели.
        self.cam_mode = "board"
        self._orbit_yaw = 0.0       # градусы вокруг цели, 0 — сзади
        self._orbit_pitch = 12.0    # градусы выше цели
        self._orbit_dist = 14.0     # метры до цели
        self._drag = None
        self.setMinimumSize(480, 300)
        self.setFocusPolicy(Qt.StrongFocus)
        # Раз в 0.5 с проверяем, не докачались ли тайлы: тогда перерисовать.
        self._stream_timer = QTimer(self)
        self._stream_timer.setInterval(500)
        self._stream_timer.timeout.connect(self._on_stream_tick)
        self._stream_timer.start()
        self._sync_streamer()

    # ── GPU ─────────────────────────────────────────────────
    def initializeGL(self) -> None:
        """GL готов: поднять рендер тайлового поля на GPU."""
        self._release_gl()
        if not self._gpu_terrain:
            return
        try:
            self._gl_terrain = GlTerrain()
            self._gl_terrain.on_wish = self._on_tiles_wish
        except Exception:  # noqa: BLE001
            # Нет GL 2.1/шейдеров — остаёмся на CPU-меше (_mesh_ground).
            self._gl_terrain = None
        try:
            self.aboutToBeDestroyed.connect(self._release_gl)
            self.aboutToBeDestroyed.connect(self._stop_streamer)
        except Exception:  # noqa: BLE001
            pass

    def _release_gl(self) -> None:
        """Освободить текстуры/VBO (контекст ещё жив при вызове)."""
        t = getattr(self, "_gl_terrain", None)
        if t is not None:
            try:
                t.release()
            except Exception:  # noqa: BLE001
                pass
            self._gl_terrain = None

    def set_gpu_terrain(self, on: bool) -> None:
        """Включить/выключить GPU-путь (диагностика, сравнение FPS)."""
        self._gpu_terrain = bool(on)
        self.update()

    @property
    def gpu_terrain_active(self) -> bool:
        """GPU-поле реально работает (для индикатора в шапке)."""
        t = self._gl_terrain
        return bool(self._gpu_terrain and t is not None and t.ok)

    def _drop_gl_textures(self) -> None:
        """Сбросить VRAM-кэш тайлов (сменилась карта/привязка рельефа)."""
        t = getattr(self, "_gl_terrain", None)
        if t is None:
            return
        try:
            self.makeCurrent()
        except Exception:  # noqa: BLE001
            return
        try:
            t.clear_textures()
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                self.doneCurrent()
            except Exception:  # noqa: BLE001
                pass

    # ── LOD-стриминг тайлов ─────────────────────────────────
    def _sync_streamer(self) -> None:
        """Поднять фоновый догрузчик для текущей карты (если stream=true)."""
        self._stop_streamer()
        st = self._sat_tiles
        if st is None or not getattr(st, "stream", False):
            return
        try:
            self._streamer = TileStreamer(st.root)
            st.on_missing = self._streamer.need
        except Exception:  # noqa: BLE001
            self._streamer = None

    def _stop_streamer(self) -> None:
        st = self._sat_tiles
        if st is not None:
            st.on_missing = None
        s = self._streamer
        self._streamer = None
        if s is not None:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass

    def _on_tiles_wish(self, items) -> None:
        """Рендер сообщил, какие тайлы нужны сейчас (по важности)."""
        s = self._streamer
        if s is not None:
            try:
                s.want(items)
            except Exception:  # noqa: BLE001
                pass

    def _on_stream_tick(self) -> None:
        s = self._streamer
        if s is None:
            return
        if s.generation != self._stream_gen:
            self._stream_gen = s.generation
            self.update()

    def stream_status(self) -> dict:
        """Статус фоновой загрузки тайлов (для нижней панели)."""
        s = self._streamer
        if s is None:
            return {"stream": False}
        try:
            out = s.status()
        except Exception:  # noqa: BLE001
            return {"stream": False}
        out["stream"] = True
        return out

    def closeEvent(self, ev) -> None:
        self._stop_streamer()
        super().closeEvent(ev)

    def set_cam_mode(self, mode: str) -> None:
        """Переключить камеру: "board" (от борта) или "target" (облёт)."""
        mode = "target" if mode == "target" else "board"
        if mode == self.cam_mode:
            return
        self.cam_mode = mode
        if mode == "target":
            self.reset_orbit()
        self.update()

    def reset_orbit(self) -> None:
        """Вернуть камеру облёта в исходное положение вокруг цели."""
        self._orbit_yaw = 0.0
        self._orbit_pitch = 12.0
        span = 8.0
        if self.target is not None:
            try:
                span = float(getattr(self.target, "visual_span", 8.0))
            except (TypeError, ValueError):
                span = 8.0
        self._orbit_dist = _clamp(span * 5.0, 4.0, 200.0)

    def orbit_step(self, direction: float) -> None:
        """Повернуть камеру облёта вокруг цели (Q/E)."""
        if self.cam_mode != "target" or self.target is None:
            return
        self._orbit_yaw += 12.0 if direction >= 0 else -12.0
        self.update()

    def orbit_zoom(self, direction: float) -> None:
        """Приблизить/отдалить камеру облёта (PageUp/PageDown)."""
        if self.cam_mode != "target" or self.target is None:
            return
        k = 0.86 if direction > 0 else 1.0 / 0.86
        self._orbit_dist = _clamp(self._orbit_dist * k, 2.0, 500.0)
        self.update()

    def reset_radar_view(self) -> None:
        """Вернуть миникарту в стартовую точку и масштаб из настроек."""
        self._radar_cx = float(self.radar_x)
        self._radar_cy = float(self.radar_y)
        self._radar_range_now = float(self.radar_range)
        self._radar_zoom_mul = 1.0
        self._radar_auto_t = None
        self.update()

    def set_radar_auto_zoom(self, on: bool) -> None:
        """Автомасштаб по дистанции борт–цель."""
        self.radar_auto_zoom = bool(on)
        self._radar_auto_t = None
        if not self.radar_auto_zoom:
            self._radar_range_now = _clamp(
                self._radar_range_now / max(0.25, self._radar_zoom_mul),
                50.0, 5000.0)
            self._radar_zoom_mul = 1.0
        self.update()

    def _radar_auto_range(self, t: float) -> None:
        """Плавно подобрать радиус под дистанцию между бортом и целью."""
        if not self.radar_auto_zoom or self.air is None:
            return
        if self.target is None:
            return
        try:
            dist = math.hypot(float(self.target.x) - float(self.air.x),
                              float(self.target.y) - float(self.air.y))
        except (TypeError, ValueError, AttributeError):
            return
        # Центр радара — середина отрезка, поэтому до каждой отметки
        # dist/2. Коэффициент 0.75 даёт запас до края круга.
        want = _clamp(dist * 0.75 * self._radar_zoom_mul, 50.0, 5000.0)
        t = float(t)
        dt = 0.0
        if self._radar_auto_t is not None:
            dt = t - self._radar_auto_t
            if dt <= 0.0 or dt > 5.0:
                dt = 0.0
        self._radar_auto_t = t
        if dt <= 0.0:
            self._radar_range_now = want
        else:
            k = 1.0 - math.exp(-dt / 0.7)
            self._radar_range_now += (want - self._radar_range_now) * k

    def radar_zoom(self, direction: float) -> None:
        """+ приближает миникарту, − отдаляет; зум запоминается."""
        k = 1.25 if direction < 0 else 1.0 / 1.25
        if self.radar_auto_zoom:
            # При автомасштабе ручной зум — множитель поверх дистанции.
            self._radar_zoom_mul = max(
                0.25, min(4.0, self._radar_zoom_mul * k))
            self.update()
            return
        self._radar_range_now = _clamp(self._radar_range_now * k,
                                       50.0, 5000.0)
        self.radar_range_changed.emit(self._radar_range_now)
        self.update()

    def radar_jump(self) -> None:
        """0 — поставить центр миникарты между бортом и целью."""
        self._radar_midpoint()
        self.update()

    def _radar_midpoint(self) -> None:
        if self.air is None:
            return
        if self.target is None:
            self._radar_cx = float(self.air.x)
            self._radar_cy = float(self.air.y)
        else:
            # 2D-середина: (цель - борт) / 2 + борт.
            self._radar_cx = (float(self.air.x) + float(self.target.x)) / 2.0
            self._radar_cy = (float(self.air.y) + float(self.target.y)) / 2.0

    def set_radar_follow(self, on: bool) -> None:
        """Режим следования: центр всегда между бортом и целью."""
        self.radar_follow = bool(on)
        if self.radar_follow:
            self._radar_midpoint()
        self.update()

    def _radar_rect(self) -> QRectF:
        return self._osd.radar_rect(self.width(), self.height(),
                                    self.osd_scale)

    def mousePressEvent(self, ev) -> None:
        self.clicked.emit()
        if ev.button() == Qt.LeftButton:
            rr = self._radar_rect().adjusted(-6, -6, 6, 6)
            if rr.contains(ev.position()):
                if self.radar_follow:
                    self.radar_follow = False
                    self.radar_follow_changed.emit(False)
                self._radar_drag = (ev.position(), self._radar_cx,
                                    self._radar_cy)
                self.setCursor(Qt.ClosedHandCursor)
                ev.accept()
                return
        if (self.cam_mode == "target" and self.target is not None
                and ev.button() == Qt.LeftButton):
            self._drag = (ev.position(), self._orbit_yaw,
                          self._orbit_pitch)
            self.setCursor(Qt.ClosedHandCursor)
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        if self._radar_drag is not None:
            p0, cx0, cy0 = self._radar_drag
            pos = ev.position()
            r = self._radar_rect()
            rr = max(10.0, r.width() * 0.5 - max(10.0, r.width() * 0.08))
            rng = max(10.0, self._radar_range_now)
            dx, dy = pos.x() - p0.x(), pos.y() - p0.y()
            # Тянем карту: вправо — центр западнее, вниз — севернее.
            self._radar_cx = cx0 + dy / rr * rng
            self._radar_cy = cy0 - dx / rr * rng
            self.update()
            ev.accept()
            return
        if self._drag is not None:
            p0, yaw0, pitch0 = self._drag
            pos = ev.position()
            self._orbit_yaw = yaw0 + (pos.x() - p0.x()) * 0.35
            self._orbit_pitch = _clamp(
                pitch0 - (pos.y() - p0.y()) * 0.30, -80.0, 82.0)
            self.update()
            ev.accept()
            return
        if self._radar_rect().adjusted(-6, -6, 6, 6).contains(ev.position()):
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        if self._radar_drag is not None:
            self._radar_drag = None
            self.unsetCursor()
            ev.accept()
            return
        if self._drag is not None:
            self._drag = None
            self.unsetCursor()
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def wheelEvent(self, ev) -> None:
        if self._radar_rect().adjusted(-4, -4, 4, 4).contains(
                ev.position()):
            steps = ev.angleDelta().y() / 120.0
            if steps:
                self.radar_zoom(1.0 if steps > 0 else -1.0)
            ev.accept()
            return
        if self.cam_mode == "target" and self.target is not None:
            steps = ev.angleDelta().y() / 120.0
            if steps:
                self._orbit_dist = _clamp(
                    self._orbit_dist * (0.86 ** steps), 2.0, 500.0)
                self.update()
            ev.accept()
            return
        super().wheelEvent(ev)

    def set_state(self, air, cfg=None, physics: str = "", fps: float = 0.0,
                  paused: bool = False, crashed: bool = False,
                  trim: float = 0.0, target=None, det=None,
                  mode: str = "AH", control: str = "PILOT", t: float = 0.0,
                  osd_scale: float = 1.0, air_info=None,
                  collision: bool = False) -> None:
        self.air = air
        self.cfg = cfg
        self.physics = physics
        self.fps = fps
        self.paused = paused
        self.crashed = crashed
        self.collision = bool(collision)
        self.trim = float(trim)
        self.target = target
        self.det = det
        self.mode = str(mode)
        self.control = str(control)
        self.air_data = dict(air_info or {})
        self.t = float(t)
        self.osd_scale = float(osd_scale)
        self._radar_auto_range(self.t)
        if self.radar_follow:
            self._radar_midpoint()
        self.update()

    def _load_satellite(self) -> None:
        """Загрузить спутниковые мозаики и их геопривязки, если есть."""
        dirs = []
        try:
            d = active_data_dir()
            dirs.append(d)
            if active_uid() == BUILTIN_UID:
                dirs.extend(_sim_dirs())
        except Exception:  # noqa: BLE001
            dirs = _sim_dirs()
        layers = []
        seen = set()
        for d in dirs:
            if not d.is_dir():
                continue
            for meta_path in sorted(d.glob("*.json")):
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    image = str(meta["image"])
                    width = float(meta.get("width_m", 0.0))
                    mpp = float(meta.get("meters_per_pixel", 0.0))
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                if width <= 0.0 or mpp <= 0.0:
                    continue
                key = (meta.get("center_lat"), meta.get("center_lon"),
                       image, width)
                if key in seen:
                    continue
                img = QImage(str(d / image))
                if img.isNull():
                    continue
                # Дальние слои можно уменьшить: на горизонте детализация
                # всё равно теряется, а память и отрисовка дешевле.
                if width > 4000.0:
                    target = 2048
                elif img.width() > 6144:
                    target = 4096
                else:
                    target = 0
                if target and img.width() > target:
                    img = img.scaled(target, target, Qt.KeepAspectRatio,
                                     Qt.SmoothTransformation)
                seen.add(key)
                layers.append({"img": img, "meta": meta})
        # Дальний обзорный слой рисуется первым, детальный — поверх.
        layers.sort(key=lambda x: float(x["meta"].get("width_m", 0.0)),
                    reverse=True)
        self.sat_layers = layers
        if layers:
            best = min(layers,
                       key=lambda x: float(x["meta"].get("width_m", 1e18)))
            self.sat_img = best["img"]
            self.sat_meta = best["meta"]
        else:
            self.sat_img = None
            self.sat_meta = None

    def _load_buildings(self) -> None:
        """Загрузить контуры домов из OpenStreetMap (world-метры)."""
        self.buildings = []
        dirs = []
        try:
            dirs.append(active_data_dir())
            if active_uid() == BUILTIN_UID:
                dirs.extend(_sim_dirs())
        except Exception:  # noqa: BLE001
            dirs = _sim_dirs()
        for d in dirs:
            path = d / "buildings.json"
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            items = data.get("buildings") or []
            self.buildings = [
                b for b in items
                if isinstance(b, dict) and len(b.get("pts") or []) >= 3]
            return

    def _load_relief(self) -> None:
        """Картинка рельефа (hillshade) в привязке terrain.json."""
        self.relief_img = None
        self.relief_meta = None
        dirs = []
        try:
            dirs.append(active_data_dir())
            if active_uid() == BUILTIN_UID:
                dirs.extend(_sim_dirs())
        except Exception:  # noqa: BLE001
            dirs = _sim_dirs()
        for d in dirs:
            img = QImage(str(d / "relief.png"))
            if img.isNull():
                continue
            try:
                meta = json.loads((d / "terrain.json").read_text(
                    encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if float(meta.get("width_m", 0.0)) <= 0.0:
                continue
            self.relief_img = img
            self.relief_meta = meta
            return

    def reload_map(self) -> None:
        """Перечитать карту (пресет/область) без пересоздания окна."""
        self.sat_layers = []
        self.sat_img = None
        self.sat_meta = None
        self.buildings = []
        self.relief_img = None
        self.relief_meta = None
        self._drop_gl_textures()
        self._stop_streamer()
        self._sat_tiles = SatTiles.load()
        self._load_satellite()
        self._load_buildings()
        self._load_relief()
        self._osd = OsdRenderer(self._osd_font)
        self._sync_streamer()
        self._terrain = None
        self.ground_zero = 0.0
        self.update()

    def _ground_h(self, x: float, y: float) -> float:
        """Высота земли относительно плоскости снимка (м)."""
        t = self._terrain
        if t is None or not self.world_relief:
            return 0.0
        return t.height_at(x, y) - float(self.ground_zero)

    @staticmethod
    def _ground_transform(cam: Camera, mpp: float, img_w: float,
                          img_h: float) -> QTransform:
        """QTransform «пиксель снимка → экран» для плоскости земли z=0.

        Сначала собирается матрица «мир (x, y, 0) → экран», затем в неё
        подставляется привязка снимка (пиксель → метры). Одна проективная
        матрица покрывает и землю под бортом, и горизонт; часть плоскости
        за камерой Qt отсекает сам по линии w=0.
        """
        rx, ry, _rz = cam.right
        ux, uy, _uz = cam.down
        fx, fy, _fz = cam.fwd
        tu, tv, tw = cam.to_cam(0.0, 0.0, 0.0)
        f, cx, cy = cam.f, cam.cx, cam.cy
        # Матрица «мир (x, y, 0) → экран», строки X, Y, W.
        m00, m01, m02 = f * rx + cx * fx, f * ry + cx * fy, f * tu + cx * tw
        m10, m11, m12 = f * ux + cy * fx, f * uy + cy * fy, f * tv + cy * tw
        m20, m21, m22 = fx, fy, tw
        # Пиксель снимка → мир: север сверху, восток справа.
        #   x = -(py - H/2) * mpp,  y = (px - W/2) * mpp
        hx = img_h * 0.5 * mpp
        wy0 = -img_w * 0.5 * mpp
        # QTransform(m11, m12, m13, m21, m22, m23, m31, m32, m33).
        return QTransform(
            m01 * mpp, m11 * mpp, m21 * mpp,
            -m00 * mpp, -m10 * mpp, -m20 * mpp,
            m00 * hx + m01 * wy0 + m02,
            m10 * hx + m11 * wy0 + m12,
            m20 * hx + m21 * wy0 + m22)

    def _satellite_ground(self, p: QPainter, cam: Camera) -> None:
        """Земля: поле тайлов (z14‑база + уточнение по дистанции).

        Раньше под/поверх меша рисовались ещё и JPEG‑мозаики — получались
        «две земли»: одна внизу, вторая (проективная накладка) вылезала за
        горизонт при крене. Теперь при живом GPU‑меше мозаики не рисуются
        вообще: есть один ландшафт из тайлов, как в игровом движке. Мозаики
        остались только аварийным фоном, если GL/тайлы недоступны.
        """
        try:
            agl = float(getattr(self.air, "alt", 0.0)) - float(self.ground_zero)
        except (TypeError, ValueError):
            agl = 0.0
        drawn = False
        if self.gpu_terrain_active and self.world_mesh:
            try:
                drawn = self._gl_terrain.render(p, cam, self._sat_tiles, agl)
            except Exception:  # noqa: BLE001
                drawn = False
            if drawn:
                if self.world_houses and self.buildings:
                    self._draw_buildings(p, cam)
                return
        layers = getattr(self, "sat_layers", None) or []
        if not layers:
            return
        use = [layer for layer in layers
               if int((layer.get("meta") or {}).get("zoom", 0) or 0)
               in self.world_zooms]
        if not use:
            return
        # Аварийный путь без GPU: обзорные JPEG-слои под тайлами.
        if agl <= 220.0:
            keep = 1
        elif agl <= 700.0:
            keep = 2
        else:
            keep = len(use)
        # use отсортирован от крупного обзора к детальному.
        use = use[-keep:]
        for layer in use:
            img = layer.get("img")
            meta = layer.get("meta") or {}
            if img is None:
                continue
            try:
                zoom = int(meta.get("zoom", 0))
                width_m = float(meta.get("width_m", 0.0))
            except (TypeError, ValueError):
                continue
            if zoom and zoom not in self.world_zooms:
                continue
            if width_m <= 0.0 or img.width() <= 0:
                continue
            scale = max(1e-4, float(getattr(self, "world_scale", 1.0)))
            mpp = (width_m / float(img.width())) / scale
            if mpp <= 0.0:
                continue
            t = self._ground_transform(cam, mpp, float(img.width()),
                                       float(img.height()))
            if not t.isInvertible():
                continue
            p.save()
            p.setRenderHint(QPainter.SmoothPixmapTransform, False)
            p.setTransform(t)
            p.drawImage(QPointF(0.0, 0.0), img)
            p.restore()
        # Рельеф: 3D-поле тайлов. На GPU — батч квадов (текстуры в VRAM,
        # near-клип конвейером), иначе — прежний QPainter-меш, а если и он
        # не смог, плоская накладка hillshade поверх мозаики.
        drawn = False
        if self.gpu_terrain_active and self.world_mesh:
            try:
                drawn = self._gl_terrain.render(p, cam, self._sat_tiles, agl)
            except Exception:  # noqa: BLE001
                drawn = False
        if not drawn and not self._mesh_ground(p, cam):
            self._relief(p, cam)

    # ── 3D-меш земли из тайлов ──────────────────────────────
    def _mesh_ground(self, p: QPainter, cam: Camera) -> bool:
        st = self._sat_tiles
        if st is None or not self.world_mesh:
            return False
        drawn = False
        fx, fy = math.cos(cam.yaw), math.sin(cam.yaw)
        p.save()
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        # Дальние зумы первыми, ближние поверх. Радиус ограничен: чёткий
        # z19 нужен вблизи, дальше хватает z17 (иначе — сотни drawImage).
        for z in st.zooms:
            radius = 300.0 if z == max(st.zooms) else 2600.0
            items = st.items_near(z, cam.x, cam.y, radius)
            # Дальние тайлы рисуем раньше: ближние перекрывают их.
            items.sort(key=lambda it: -((it[2] - cam.x) ** 2
                                        + (it[3] - cam.y) ** 2))
            for tx, ty, cx, cy, size, x0, y0, hs in items:
                dx, dy = cx - cam.x, cy - cam.y
                if dx * fx + dy * fy < -size:    # тайл за спиной
                    continue
                if size <= 0.0:
                    continue
                if self._tile_quad(p, cam, st, z, tx, ty, x0, y0, size,
                                   hs, 0):
                    drawn = True
        p.restore()
        return drawn

    def _tile_quad(self, p: QPainter, cam: Camera, st, z: int,
                   tx: int, ty: int, x0: float, y0: float, size: float,
                   hs, depth: int) -> bool:
        """3D-квад тайла. Картинка грузится только если тайл реально виден."""
        pts = ((x0, y0), (x0 - size, y0),
               (x0 - size, y0 + size), (x0, y0 + size))
        cs = [cam.to_cam(x, y, -h) for (x, y), h in zip(pts, hs)]
        if all(c[2] <= cam.near for c in cs):
            return False
        if any(c[2] <= cam.near for c in cs):
            # Тайл пересекает near-плоскость — делим его на 4 и рисуем части.
            if depth >= 2 or size <= 4.0:
                return False
            img = st.image(z, tx, ty)
            if img is None:
                return False
            return self._subdivide(p, cam, img, x0, y0, size, hs, depth)
        dst = [cam.screen(c) for c in cs]
        xs = [q.x() for q in dst]
        ys = [q.y() for q in dst]
        if (max(xs) < -2.0 or min(xs) > cam.w + 2.0
                or max(ys) < -2.0 or min(ys) > cam.h + 2.0):
            return False
        img = st.image(z, tx, ty)
        if img is None:
            return False
        return self._draw_quad(p, img, dst)

    def _subquad(self, p: QPainter, cam: Camera, img: QImage,
                 x0: float, y0: float, size: float, hs, depth: int) -> bool:
        pts = ((x0, y0), (x0 - size, y0),
               (x0 - size, y0 + size), (x0, y0 + size))
        cs = [cam.to_cam(x, y, -h) for (x, y), h in zip(pts, hs)]
        if all(c[2] <= cam.near for c in cs):
            return False
        if any(c[2] <= cam.near for c in cs):
            if depth >= 2 or size <= 4.0:
                return False
            return self._subdivide(p, cam, img, x0, y0, size, hs, depth)
        return self._draw_quad(p, img, [cam.screen(c) for c in cs])

    def _subdivide(self, p: QPainter, cam: Camera, img: QImage,
                   x0: float, y0: float, size: float, hs, depth: int) -> bool:
        """Разбить тайл на 4 части (для near-плоскости), высоты — средние."""
        h0, h1, h2, h3 = hs          # NW, SW, SE, NE
        wl, wr = (h0 + h1) * 0.5, (h2 + h3) * 0.5
        wt, wb = (h0 + h3) * 0.5, (h1 + h2) * 0.5
        hc = (h0 + h1 + h2 + h3) * 0.25
        half = size / 2.0
        iw, ih = img.width(), img.height()
        parts = (
            (0, 0, x0, y0, (h0, wl, hc, wt)),                    # NW
            (0, 1, x0, y0 + half, (wl, h1, wb, hc)),             # SW
            (1, 1, x0 - half, y0 + half, (hc, wb, h2, wr)),      # SE
            (1, 0, x0 - half, y0, (wt, hc, wr, h3)),             # NE
        )
        ok = False
        for ix, iy, sx, sy, shs in parts:
            sub = img.copy(int(ix * iw / 2), int(iy * ih / 2),
                           int(iw / 2), int(ih / 2))
            if self._subquad(p, cam, sub, sx, sy, half, shs, depth + 1):
                ok = True
        return ok

    @staticmethod
    def _draw_quad(p: QPainter, img: QImage, dst) -> bool:
        """Нарисовать тайл проективно (углы — по рельефу)."""
        src = QPolygonF([QPointF(0.0, 0.0),
                         QPointF(0.0, float(img.height())),
                         QPointF(float(img.width()), float(img.height())),
                         QPointF(float(img.width()), 0.0)])
        tr = QTransform.quadToQuad(src, QPolygonF(dst))
        if tr is None or not tr.isInvertible():
            return False
        p.setTransform(tr)
        p.drawImage(QPointF(0.0, 0.0), img)
        return True

    def _relief(self, p: QPainter, cam: Camera) -> None:
        if not self.world_relief or self.relief_img is None:
            return
        meta = self.relief_meta or {}
        try:
            width_m = float(meta.get("width_m", 0.0))
        except (TypeError, ValueError):
            return
        img = self.relief_img
        if width_m <= 0.0 or img.width() <= 0 or img.height() <= 0:
            return
        mpp = width_m / float(img.width())
        t = self._ground_transform(cam, mpp, img.width(), img.height())
        if not t.isInvertible():
            return
        p.save()
        p.setOpacity(0.7)
        p.setRenderHint(QPainter.SmoothPixmapTransform, False)
        p.setTransform(t)
        p.drawImage(QPointF(0.0, 0.0), img)
        p.restore()

    def _draw_buildings(self, p: QPainter, cam: Camera) -> None:
        """Простые 3D-модели домов по контурам OSM."""
        items = []
        scale = max(1e-4, float(self.world_scale))
        fx, fy = math.cos(cam.yaw), math.sin(cam.yaw)
        f_px = max(1.0, float(cam.f))
        for b in self.buildings:
            cached = b.get("_draw")
            if cached is None or cached[0] != scale:
                pts0 = b.get("pts") or []
                if len(pts0) < 3:
                    b["_draw"] = (scale, (), 0.0, 0.0, 0.0, 0.0, None, None)
                    continue
                try:
                    pts = [(float(q[0]) * scale, float(q[1]) * scale)
                           for q in pts0]
                    wall_h = max(1.2, min(40.0, float(b.get("wall_h", 3.0))))
                    roof_h = max(0.0, min(6.0, float(b.get("roof_h", 1.5))))
                except (TypeError, ValueError, IndexError):
                    b["_draw"] = (scale, (), 0.0, 0.0, 0.0, 0.0, None, None)
                    continue
                wall = QColor(str(b.get("wall") or "#d9d3c6"))
                roof = QColor(str(b.get("roof") or "#7d6a58"))
                if not wall.isValid():
                    wall = QColor("#d9d3c6")
                if not roof.isValid():
                    roof = QColor("#7d6a58")
                n = len(pts)
                cx = sum(q[0] for q in pts) / n
                cy = sum(q[1] for q in pts) / n
                cached = (scale, pts, cx, cy, wall_h, roof_h, wall, roof)
                b["_draw"] = cached
            _sc, pts, cx, cy, wall_h, roof_h, wall, roof = cached
            if not pts:
                continue
            dx, dy = cx - cam.x, cy - cam.y
            dist = math.hypot(dx, dy)
            if dist > 1200.0:
                continue
            # Совсем мелкие дома (меньше ~2 px по высоте) не рисуем.
            if (wall_h + roof_h) * f_px / max(1.0, dist) < 2.2:
                continue
            # не рисуем то, что за камерой
            if dx * fx + dy * fy < -0.25 * dist:
                continue
            items.append((dist, pts, cx, cy, wall_h, roof_h, wall, roof))
        if not items:
            return
        # Ближние важнее; ограничиваем число моделей для стабильных 50 Гц.
        items.sort(key=lambda t: t[0])
        items = items[:80]
        items.sort(key=lambda t: -t[0])
        outline = QPen(QColor(35, 34, 30, 120), 0.6)
        p.save()
        p.setRenderHint(QPainter.Antialiasing, False)
        for dist, pts, cx, cy, wall_h, roof_h, wall, roof in items:
            n = len(pts)
            gh = self._ground_h(cx, cy)
            if dist > 160.0:
                top = [(x, y, -gh - wall_h - roof_h * 0.5) for x, y in pts]
                self._ground_poly(p, cam, top, roof, outline)
                continue
            # Стены: дальние -> ближние, чтобы ближние перекрывали дальние.
            walls = []
            for i in range(n):
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % n]
                mx, my = (x1 + x2) * 0.5, (y1 + y2) * 0.5
                walls.append((math.hypot(mx - cam.x, my - cam.y),
                              (x1, y1), (x2, y2)))
            walls.sort(key=lambda t: -t[0])
            for _d, (x1, y1), (x2, y2) in walls:
                ex, ey = x2 - x1, y2 - y1
                el = math.hypot(ex, ey)
                if el < 0.05:
                    continue
                nx, ny = ey / el, -ex / el
                k = 0.72 + 0.28 * abs(0.55 * nx - 0.83 * ny)
                col = QColor(max(0, min(255, int(wall.red() * k))),
                             max(0, min(255, int(wall.green() * k))),
                             max(0, min(255, int(wall.blue() * k))))
                self._ground_poly(
                    p, cam,
                    [(x1, y1, -gh), (x2, y2, -gh),
                     (x2, y2, -gh - wall_h), (x1, y1, -gh - wall_h)],
                    col, outline)
            if dist <= 90.0 and roof_h > 0.15:
                ridge = (cx, cy, -gh - wall_h - roof_h)
                for i in range(n):
                    x1, y1 = pts[i]
                    x2, y2 = pts[(i + 1) % n]
                    ex, ey = x2 - x1, y2 - y1
                    el = math.hypot(ex, ey)
                    if el < 0.05:
                        continue
                    nx, ny = ey / el, -ex / el
                    k = 0.78 + 0.22 * abs(0.55 * nx - 0.83 * ny)
                    col = QColor(max(0, min(255, int(roof.red() * k))),
                                 max(0, min(255, int(roof.green() * k))),
                                 max(0, min(255, int(roof.blue() * k))))
                    self._ground_poly(
                        p, cam,
                        [(x1, y1, -gh - wall_h), (x2, y2, -gh - wall_h),
                         ridge],
                        col, outline)
            else:
                top = [(x, y, -gh - wall_h) for x, y in pts]
                self._ground_poly(p, cam, top, roof, outline)
        p.restore()

    # ── отрисовка ───────────────────────────────────────────
    def paintGL(self) -> None:
        w0, h0 = self.width(), self.height()
        if w0 < 2 or h0 < 2:
            return
        # GPU-путь рисует прямо в кадр виджета: тайловое поле всё равно на
        # видеокарте, поэтому ужимать кадр в 1280×720 больше не нужно.
        # Без GPU (старый GL/софтверный fallback) — прежний буфер, иначе
        # QPainter на полном размере окна заметно медленнее.
        gpu = self.gpu_terrain_active
        if gpu:
            w, h = w0, h0
            p = QPainter(self)
            scaled = False
        else:
            scale = min(1.0, 1280.0 / w0, 720.0 / h0)
            scaled = scale < 0.999
            if scaled:
                w = max(320, int(round(w0 * scale)))
                h = max(180, int(round(h0 * scale)))
                if (self._frame is None or self._frame.width() != w
                        or self._frame.height() != h):
                    self._frame = QImage(w, h,
                                         QImage.Format_ARGB32_Premultiplied)
                p = QPainter(self._frame)
            else:
                w, h = w0, h0
                p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        def flush() -> None:
            if not scaled:
                return
            p.end()
            out = QPainter(self)
            out.setRenderHint(QPainter.SmoothPixmapTransform, True)
            out.drawImage(QRectF(0, 0, w0, h0), self._frame)

        if self.air is None:
            p.fillRect(0, 0, w, h, QColor("#0b1526"))
            p.setPen(QColor("#9fb6c8"))
            p.setFont(self._sans)
            p.drawText(QRectF(0, 0, w, h), Qt.AlignCenter,
                       "Нет данных физики")
            flush()
            return
        cam = self.Camera(w, h)
        self._sky(p, cam, w, h)
        ground = self._ground_polygon(cam, w, h)
        bounded = (_clip_rect_polygon(ground, w, h, margin=1.0)
                   if ground is not None else None)
        if bounded is not None:
            p.save()
            # Клип по диагональной линии горизонта: QPainterPath с
            # антиалиасингом растрирует маску на весь экран каждый кадр
            # (~10 мс). QRegion по сканлайнам заметно дешевле, а рваный
            # край закрывает линия горизонта.
            p.setRenderHint(QPainter.Antialiasing, False)
            p.setClipRegion(QRegion(bounded.toPolygon()))
            self._ground(p, cam, w, h)
            if self.world_enable and (self.gpu_terrain_active
                                      or self.sat_layers):
                self._satellite_ground(p, cam)
            else:
                self._grid(p, cam)
                self._runway(p, cam)
                self._objects(p, cam)
            p.restore()
            p.setClipping(False)
        # (обводка полигона земли убрана: край теперь режет конвейер —
        # рваная линия от drawPolygon только портила горизонт)
        # Если земля целиком ушла за кадр (взгляд вверх/петля), ground
        # отбрасывается: иначе заливка и проективные мозаики закрашивают
        # небо и «горизонт» висит по центру экрана.
        self._sun(p, cam)
        self._horizon(p, cam)
        if self.cam_mode == "target" and self.target is not None:
            self._draw_own(p, cam)
        self._draw_target(p, cam)
        if self.cam_mode == "target" and self.target is not None:
            self._aim_pt = None
            self._flt_pt = None
        else:
            self._aim_pt = self._aim_point(cam, w, h)
            self._flt_pt = self._flt_point(cam, w, h)
        self._draw_osd(p, w, h)
        self._draw_cam_hint(p, w, h)
        if self.paused or self.crashed:
            p.fillRect(0, 0, w, h, QColor(0, 0, 0, 120))
            if self.crashed and self.collision:
                self._draw_collision_flash(p, w, h)
                text = "СТОЛКНОВЕНИЕ С ЦЕЛЬЮ — R для сброса"
            elif self.crashed:
                text = "КРУШЕНИЕ — R для сброса"
            else:
                text = "ПАУЗА"
            fs = max(12, int(h / 28))
            p.setFont(QFont("Segoe UI", fs, QFont.Bold))
            while (fs > 11 and p.fontMetrics().horizontalAdvance(text)
                   > w * 0.94):
                fs -= 1
                p.setFont(QFont("Segoe UI", fs, QFont.Bold))
            p.setPen(QColor("#ff5a4a") if self.crashed else QColor("#ffd166"))
            p.drawText(QRectF(0, 0, w, h), Qt.AlignCenter, text)
        flush()

    def _draw_collision_flash(self, p: QPainter, w: int, h: int) -> None:
        """Вспышка в точке столкновения (по рамке цели, иначе по центру)."""
        bb = self._target_bbox
        if bb is not None:
            cx = (bb[0] + bb[2]) / 2.0
            cy = (bb[1] + bb[3]) / 2.0
        else:
            cx, cy = w / 2.0, h / 2.0
        r = max(40.0, min(w, h) * 0.085)
        g = QRadialGradient(QPointF(cx, cy), r * 2.4)
        g.setColorAt(0.0, QColor(255, 255, 224, 240))
        g.setColorAt(0.16, QColor(255, 214, 96, 225))
        g.setColorAt(0.42, QColor(255, 112, 40, 135))
        g.setColorAt(1.0, QColor(255, 60, 20, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(g)
        p.drawEllipse(QPointF(cx, cy), r * 2.4, r * 2.4)
        p.setPen(QPen(QColor(255, 224, 128, 210), 2.0))
        for i in range(12):
            a = i * math.pi / 6.0 + 0.22
            p.drawLine(
                QPointF(cx + math.cos(a) * r * 0.55,
                        cy + math.sin(a) * r * 0.55),
                QPointF(cx + math.cos(a) * r * (1.35 + 0.25 * (i % 3)),
                        cy + math.sin(a) * r * (1.35 + 0.25 * (i % 3))))

    # ── камера ──────────────────────────────────────────────
    def Camera(self, w: int, h: int) -> Camera:
        if self.cam_mode == "target" and self.target is not None:
            return Camera(self._orbitPose(), w, h, _ORBIT_FOV)
        return Camera(self.air, w, h, self.fov)

    def _orbitPose(self) -> Pose:
        """Поза камеры, вращающейся вокруг цели."""
        tgt = self.target
        yaw = math.radians(float(tgt.yaw) + self._orbit_yaw)
        el = math.radians(_clamp(self._orbit_pitch, -80.0, 82.0))
        dist = max(3.0, float(self._orbit_dist))
        horiz = dist * math.cos(el)
        pose = Pose()
        pose.x = float(tgt.x) - math.cos(yaw) * horiz
        pose.y = float(tgt.y) - math.sin(yaw) * horiz
        pose.alt = max(1.5, float(tgt.alt) + dist * math.sin(el))
        pose.yaw = math.degrees(yaw)
        pose.pitch = math.degrees(-el)
        pose.roll = 0.0
        return pose

    def _sky(self, p: QPainter, cam: Camera, w: int, h: int) -> None:
        p.fillRect(0, 0, w, h, self._sky_brush(h))

    @staticmethod
    def _sky_brush(h: int) -> QBrush:
        g = QLinearGradient(0, 0, 0, h)
        g.setColorAt(0.0, QColor("#1d6fc0"))
        g.setColorAt(0.45, QColor("#4b9bde"))
        g.setColorAt(0.8, QColor("#8ec5f0"))
        g.setColorAt(1.0, QColor("#cfe8fb"))
        return QBrush(g)

    def _ground_polygon(self, cam: Camera, w: int, h: int):
        a, b, c = cam.horizon_line()
        den = a * a + b * b
        if den < 1e-8:
            if cam.pitch < 0.0:
                return QPolygonF([QPointF(-w, -h), QPointF(2 * w, -h),
                                  QPointF(2 * w, 2 * h),
                                  QPointF(-w, 2 * h)])
            return None
        x0 = cam.cx - c * a / den
        y0 = cam.cy - c * b / den
        d = math.sqrt(den)
        dx, dy = -b / d, a / d
        nx, ny = -a / d, -b / d
        big = 1e5
        return QPolygonF([
            QPointF(x0 - dx * big, y0 - dy * big),
            QPointF(x0 + dx * big, y0 + dy * big),
            QPointF(x0 + dx * big + nx * big, y0 + dy * big + ny * big),
            QPointF(x0 - dx * big + nx * big, y0 - dy * big + ny * big),
        ])

    def _ground(self, p: QPainter, cam: Camera, w: int, h: int) -> None:
        """Фон земли: теперь это только «дымка» за краем карты.

        Саму землю рисуют тайлы; тёмный зелёный градиент за краем карты
        смотрелся как обрыв, поэтому здесь — светлая дымка у горизонта.
        """
        a, b, c = cam.horizon_line()
        hy = cam.cy - (c * b / (a * a + b * b)) if (a * a + b * b) > 1e-8 else cam.cy
        g = QLinearGradient(0, _clamp(hy, 0, h), 0, h + 200)
        g.setColorAt(0.0, QColor("#c6d9e6"))
        g.setColorAt(0.30, QColor("#a8b8b4"))
        g.setColorAt(1.0, QColor("#8a9a90"))
        p.fillRect(0, 0, w, h, g)

    def _line(self, p: QPainter, cam: Camera, a, b, pen: QPen) -> None:
        ca = cam.to_cam(*a)
        cb = cam.to_cam(*b)
        if ca[2] <= cam.near and cb[2] <= cam.near:
            return
        if ca[2] <= cam.near:
            t = (cam.near - ca[2]) / (cb[2] - ca[2])
            ca = tuple(ca[i] + (cb[i] - ca[i]) * t for i in range(3))
        elif cb[2] <= cam.near:
            t = (cam.near - cb[2]) / (ca[2] - cb[2])
            cb = tuple(cb[i] + (ca[i] - cb[i]) * t for i in range(3))
        p.setPen(pen)
        p.drawLine(cam.screen(ca), cam.screen(cb))

    def _grid(self, p: QPainter, cam: Camera) -> None:
        step = 25.0
        rad = 700.0
        x0 = math.floor(cam.x / step) * step
        y0 = math.floor(cam.y / step) * step
        for i in range(-int(rad / step), int(rad / step) + 1):
            x = x0 + i * step
            y = y0 + i * step
            d_x = abs(x - cam.x)
            d_y = abs(y - cam.y)
            ax = int(_clamp(130.0 - d_x * 0.11, 14.0, 120.0))
            ay = int(_clamp(130.0 - d_y * 0.11, 14.0, 120.0))
            self._line(p, cam, (x, cam.y - rad, 0.0),
                       (x, cam.y + rad, 0.0),
                       QPen(QColor(130, 180, 120, ax), 1.0))
            self._line(p, cam, (cam.x - rad, y, 0.0),
                       (cam.x + rad, y, 0.0),
                       QPen(QColor(130, 180, 120, ay), 1.0))

    def _clip_cs(self, cam: Camera, cs):
        near = cam.near
        out = []
        n = len(cs)
        for i in range(n):
            a = cs[i]
            b = cs[(i + 1) % n]
            az, bz = a[2], b[2]
            if az >= near:
                out.append(a)
            if (az >= near) != (bz >= near):
                t = (near - az) / (bz - az)
                out.append(tuple(a[j] + (b[j] - a[j]) * t
                                 for j in range(3)))
        return out

    def _ground_poly(self, p: QPainter, cam: Camera, pts,
                     brush, pen=None) -> None:
        cs = self._clip_cs(cam, [cam.to_cam(*q) for q in pts])
        if len(cs) < 3:
            return
        p.setBrush(brush)
        p.setPen(pen if pen is not None else Qt.NoPen)
        p.drawPolygon(QPolygonF([cam.screen(c) for c in cs]))

    def _runway(self, p: QPainter, cam: Camera) -> None:
        self._ground_poly(p, cam, [(180, -18, 0), (520, -18, 0),
                                   (520, 18, 0), (180, 18, 0)],
                          QColor("#3c4148"))
        # кромки
        for y in (-18, 18):
            self._line(p, cam, (180, y, 0.05), (520, y, 0.05),
                       QPen(QColor(235, 235, 220, 170), 1.4))
        # осевая
        self._line(p, cam, (184, 0, 0.05), (516, 0, 0.05),
                   QPen(QColor(235, 235, 220, 190), 1.8, Qt.DashLine))
        # торцы
        for x in (182, 512):
            for y in range(-15, 16, 4):
                self._ground_poly(
                    p, cam, [(x, y, 0.04), (x + 9, y, 0.04),
                             (x + 9, y + 2.2, 0.04), (x, y + 2.2, 0.04)],
                    QColor(235, 235, 220, 210))

    def _objects(self, p: QPainter, cam: Camera) -> None:
        items = []
        for x, y, w, d, h in self._scene:
            dist = math.hypot(x - cam.x, y - cam.y)
            items.append((dist, x, y, w, d, h))
        items.sort(reverse=True)
        for _dist, x, y, w, d, h in items:
            x0, x1 = x - w / 2.0, x + w / 2.0
            y0, y1 = y - d / 2.0, y + d / 2.0
            z0, z1 = 0.0, -h
            if all(cam.to_cam(px, py, pz)[2] <= cam.near
                   for px in (x0, x1) for py in (y0, y1)
                   for pz in (z0, z1)):
                continue
            # видимые боковые грани
            fx = x1 if cam.x >= x1 else (x0 if cam.x <= x0 else None)
            fy = y1 if cam.y >= y1 else (y0 if cam.y <= y0 else None)
            edge = QPen(QColor(28, 36, 28, 150), 0.8)
            if fx is not None:
                self._ground_poly(
                    p, cam, [(fx, y0, z0), (fx, y1, z0),
                             (fx, y1, z1), (fx, y0, z1)],
                    QColor(74, 82, 68) if fx == x0 else QColor(86, 95, 79),
                    edge)
            if fy is not None:
                self._ground_poly(
                    p, cam, [(x0, fy, z0), (x1, fy, z0),
                             (x1, fy, z1), (x0, fy, z1)],
                    QColor(62, 70, 58) if fy == y0 else QColor(96, 106, 87),
                    edge)
            self._ground_poly(
                p, cam, [(x0, y0, z1), (x1, y0, z1),
                         (x1, y1, z1), (x0, y1, z1)],
                QColor(126, 136, 112), edge)

    def _sun(self, p: QPainter, cam: Camera) -> None:
        az, el = math.radians(38.0), math.radians(24.0)
        wx = math.cos(el) * math.cos(az)
        wy = math.cos(el) * math.sin(az)
        wz = -math.sin(el)
        c = cam.to_cam(cam.x + wx * 50000.0,
                       cam.y + wy * 50000.0,
                       -cam.alt + wz * 50000.0)
        if c[2] <= cam.near:
            return
        pt = cam.screen(c)
        r = max(26.0, cam.w / 26.0)
        g = QRadialGradient(pt, r * 3.2)
        g.setColorAt(0.0, QColor(255, 248, 210, 235))
        g.setColorAt(0.12, QColor(255, 232, 160, 150))
        g.setColorAt(0.5, QColor(255, 220, 140, 30))
        g.setColorAt(1.0, QColor(255, 220, 140, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(g)
        p.drawEllipse(pt, r * 3.2, r * 3.2)

    def _horizon(self, p: QPainter, cam: Camera) -> None:
        a, b, c = cam.horizon_line()
        den = a * a + b * b
        if den < 1e-8:
            return
        d = math.sqrt(den)
        x0 = cam.cx - c * a / den
        y0 = cam.cy - c * b / den
        dx, dy = -b / d, a / d
        big = 1e5
        p.setPen(QPen(QColor(225, 242, 255, 30), 26.0))
        p.drawLine(QPointF(x0 - dx * big, y0 - dy * big),
                   QPointF(x0 + dx * big, y0 + dy * big))
        p.setPen(QPen(QColor(235, 246, 255, 90), 1.0))
        p.drawLine(QPointF(x0 - dx * big, y0 - dy * big),
                   QPointF(x0 + dx * big, y0 + dy * big))

    def _level_point(self, cam: Camera, az, el, w: int, h: int,
                     clamp: bool = False):
        """(az, el) в уровневой системе -> точка на экране или None."""
        if az is None or el is None:
            return None
        try:
            yaw = math.radians(float(self.air.yaw) + float(az))
            elev = math.radians(float(el))
        except (TypeError, ValueError):
            return None
        comp = float(getattr(self, "roll_comp", 1.0) or 0.0)
        if abs(comp - 1.0) > 1e-6:
            # Уровневое направление проецируем камерой с «частичным» креном,
            # как LevelFrame на AIR: AIM/FLT должны совпадать с aim_px/flt_px
            # борта, а не крутиться на весь физический крен.
            pose = Pose()
            pose.x, pose.y, pose.alt = cam.x, cam.y, cam.alt
            pose.roll = math.degrees(cam.roll * comp)
            pose.pitch = math.degrees(cam.pitch)
            pose.yaw = math.degrees(cam.yaw)
            cam = Camera(pose, w, h, cam.fov_h_deg)
        dx = math.cos(elev) * math.cos(yaw)
        dy = math.cos(elev) * math.sin(yaw)
        dz = -math.sin(elev)
        c = cam.to_cam(cam.x + dx * 1000.0, cam.y + dy * 1000.0,
                       -cam.alt + dz * 1000.0)
        if c[2] <= cam.near:
            return None
        p = cam.screen(c)
        if 0.0 <= p.x() <= w and 0.0 <= p.y() <= h:
            return (p.x(), p.y())
        if clamp:
            return (max(4.0, min(w - 4.0, p.x())),
                    max(4.0, min(h - 4.0, p.y())))
        return None

    def _aim_point(self, cam: Camera, w: int, h: int):
        """Точка прицеливания AIR в экранных координатах (или None)."""
        a = self.air_data or {}
        now = float(getattr(self, "t", 0.0) or 0.0)
        if self._aim_hold is not None and now < self._aim_hold[1] - 1e-3:
            # Перезапуск/сброс времени: старая метка уже не относится к кадру.
            self._aim_hold = None
        p = self._level_point(cam, a.get("aim_az"), a.get("aim_el"),
                              w, h)
        if p is not None:
            self._aim_hold = (p, now)
            return p
        # Короткий провал/перезахват цели: держим последнюю метку.
        if self._aim_hold is not None and now - self._aim_hold[1] <= 1.5:
            return self._aim_hold[0]
        # Контур ещё не захватил цель после перезапуска — показываем
        # метку по текущему направлению на цель, чтобы AIM не пропадал.
        tgt = self.target
        if tgt is None or self.air is None:
            return None
        try:
            dx = float(tgt.x) - float(self.air.x)
            dy = float(tgt.y) - float(self.air.y)
            dz = float(tgt.alt) - float(self.air.alt)
            az = math.degrees(math.atan2(dy, dx)) - float(self.air.yaw)
            el = math.degrees(math.atan2(dz, max(1.0, math.hypot(dx, dy))))
        except (AttributeError, TypeError, ValueError):
            return None
        return self._level_point(cam, az, el, w, h)

    def _flt_point(self, cam: Camera, w: int, h: int):
        """Плавающая (сглаженная) точка цели AIR на экране (или None)."""
        a = self.air_data or {}
        return self._level_point(cam, a.get("flt_az"), a.get("flt_el"),
                                 w, h)

    def _draw_target(self, p: QPainter, cam: Camera) -> None:
        self._target_bbox = None
        tgt = self.target
        if tgt is None:
            return
        # Размер — реальный размах из пресета (visual_span), без «подсветки»:
        # на дистанции цель может быть всего в пару пикселей, как в жизни.
        scale = max(0.1, float(getattr(tgt, "visual_span", 1.0)))
        try:
            tx, ty, tz = float(tgt.x), float(tgt.y), float(tgt.alt)
            dist = math.sqrt((tx - cam.x) ** 2 + (ty - cam.y) ** 2
                             + (tz - cam.alt) ** 2)
        except (TypeError, ValueError):
            dist = 0.0
        # Дальняя цель занимает 1–3 пикселя: полноценная 3D-модель из
        # сотен граней не видна, но стоит ~2–3 мс на кадр.
        if dist > 1.0 and cam.f * scale / dist < 4.0:
            c = cam.to_cam(tx, ty, -tz)
            if c[2] > cam.near:
                pt = cam.screen(c)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(235, 235, 235, 235))
                p.drawEllipse(pt, 1.4, 1.4)
            self._target_bbox = self._det_bbox_in_view(cam)
            return
        rt, world, cams = project_model(
            cam, tgt.x, tgt.y, tgt.alt, tgt.yaw, tgt.pitch, tgt.bank,
            scale)
        light = (-0.35, -0.45, -0.82)
        faces = []
        xs = []
        ys = []
        cam_pos = (cam.x, cam.y, -cam.alt)
        for bi, box in enumerate(MODEL_BOXES):
            base = box[6]
            si = bi * 8
            box_cams = cams[si:si + 8]
            if all(c[2] <= cam.near for c in box_cams):
                continue
            for idxs, normal in BOX_FACES:
                nl = mv(rt, normal)
                cxw = sum(world[si + i][0] for i in idxs) / 4.0
                cyw = sum(world[si + i][1] for i in idxs) / 4.0
                czw = sum(world[si + i][2] for i in idxs) / 4.0
                vx, vy, vz = (cam_pos[0] - cxw, cam_pos[1] - cyw,
                              cam_pos[2] - czw)
                if nl[0] * vx + nl[1] * vy + nl[2] * vz <= 0.0:
                    continue
                if any(box_cams[i][2] <= cam.near for i in idxs):
                    continue
                pts = [cam.screen(box_cams[i]) for i in idxs]
                xs.extend(q.x() for q in pts)
                ys.extend(q.y() for q in pts)
                dot = max(0.0, nl[0] * light[0] + nl[1] * light[1]
                          + nl[2] * light[2])
                k = 0.60 + 0.40 * dot
                col = QColor(max(0, min(255, int(base[0] * k))),
                             max(0, min(255, int(base[1] * k))),
                             max(0, min(255, int(base[2] * k))))
                d = box_cams[idxs[0]][2]
                faces.append((d, pts, col))
        if not faces:
            return
        faces.sort(key=lambda f: -f[0])
        for _d, pts, col in faces:
            p.setBrush(col)
            p.setPen(QPen(QColor(30, 30, 30, 190), 0.7))
            p.drawPolygon(QPolygonF(pts))
        if xs and ys:
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            if x1 > 0 and x0 < cam.w and y1 > 0 and y0 < cam.h:
                # Рамка — это выход детектора (цифровая камера), пересчитанный
                # в кадр вида: тот же угол, другая фокусная. Иначе рамка живёт
                # своей жизнью и не совпадает с цифрами SZ/BB.
                bb = self._det_bbox_in_view(cam)
                self._target_bbox = bb if bb is not None else (x0, y0, x1, y1)

    def _det_bbox_in_view(self, cam: Camera):
        """bbox детектора (цифровой кадр) → координаты кадра вида."""
        det = self.det or {}
        if not det.get("visible"):
            return None
        try:
            sw, sh = self.det_size
            sw = max(1.0, float(sw))
            sh = max(1.0, float(sh))
            fov = _clamp(float(getattr(self, "sensor_fov", 160.0)),
                         40.0, 170.0)
            fs = (sw / 2.0) / math.tan(math.radians(fov) / 2.0)
            k = cam.f / fs
            cx = float(det.get("cx", 0.5)) * sw
            cy = float(det.get("cy", 0.5)) * sh
            bw = max(0.0, float(det.get("w", 0.0)) * sw)
            bh = max(0.0, float(det.get("h", 0.0)) * sh)
            return (cam.cx + (cx - bw / 2.0 - sw / 2.0) * k,
                    cam.cy + (cy - bh / 2.0 - sh / 2.0) * k,
                    cam.cx + (cx + bw / 2.0 - sw / 2.0) * k,
                    cam.cy + (cy + bh / 2.0 - sh / 2.0) * k)
        except (TypeError, ValueError, ZeroDivisionError):
            return None

    def _draw_own(self, p: QPainter, cam: Camera) -> None:
        """Свой борт в камере облёта: метка и линия до цели."""
        air = self.air
        try:
            wx, wy = float(air.x), float(air.y)
            wz = -float(air.alt)
            yaw = math.radians(float(air.yaw))
            pit = math.radians(_clamp(float(air.pitch), -89.0, 89.0))
            rol = math.radians(float(air.roll))
        except (AttributeError, TypeError, ValueError):
            return
        c = cam.to_cam(wx, wy, wz)
        if c[2] <= cam.near:
            return
        dist = max(1.0, math.sqrt(c[0] * c[0] + c[1] * c[1]
                                  + c[2] * c[2]))
        half = max(1.0, dist * 0.02)
        cp, sp = math.cos(pit), math.sin(pit)
        fx, fy, fz = cp * math.cos(yaw), cp * math.sin(yaw), -sp
        r0x, r0y, r0z = -math.sin(yaw), math.cos(yaw), 0.0
        d0x, d0y, d0z = sp * math.cos(yaw), sp * math.sin(yaw), cp
        cr, sr = math.cos(rol), math.sin(rol)
        rx_, ry_, rz_ = (r0x * cr + d0x * sr,
                         r0y * cr + d0y * sr,
                         r0z * cr + d0z * sr)
        dx_, dy_, dz_ = (d0x * cr - r0x * sr,
                         d0y * cr - r0y * sr,
                         d0z * cr - r0z * sr)
        if self.target is not None:
            t = self.target
            self._line(p, cam, (wx, wy, wz),
                       (float(t.x), float(t.y), -float(t.alt)),
                       QPen(QColor(120, 220, 255, 70), 1.0, Qt.DashLine))
        pen = QPen(QColor(110, 225, 255, 235),
                   max(1.2, min(2.6, 120.0 / dist)))
        self._line(p, cam,
                   (wx - rx_ * half * 1.4, wy - ry_ * half * 1.4,
                    wz - rz_ * half * 1.4),
                   (wx + rx_ * half * 1.4, wy + ry_ * half * 1.4,
                    wz + rz_ * half * 1.4), pen)
        self._line(p, cam,
                   (wx - fx * half * 1.8, wy - fy * half * 1.8,
                    wz - fz * half * 1.8),
                   (wx + fx * half * 1.8, wy + fy * half * 1.8,
                    wz + fz * half * 1.8), pen)
        self._line(p, cam,
                   (wx, wy, wz),
                   (wx - dx_ * half * 1.2, wy - dy_ * half * 1.2,
                    wz - dz_ * half * 1.2), pen)
        pt = cam.screen(c)
        p.setFont(QFont("Segoe UI", 9))
        p.setPen(QColor(150, 235, 255, 235))
        p.drawText(QPointF(pt.x() + 8.0, pt.y() - 8.0), "БОРТ")

    def _draw_cam_hint(self, p: QPainter, w: int, h: int) -> None:
        if self.cam_mode != "target" or self.target is None:
            return
        text = "1 — цель · 2 — борт · мышь или Q/E — облёт · колесо — ближе/дальше"
        p.setFont(QFont("Segoe UI", max(8, int(h / 62))))
        fm = p.fontMetrics()
        text = fm.elidedText(text, Qt.ElideRight, int(w * 0.72))
        tw = fm.horizontalAdvance(text) + 22
        th = fm.height() + 8
        x = (w - tw) / 2.0
        y = max(26.0, h / 28.0 * 4.2)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(6, 14, 24, 150))
        p.drawRoundedRect(QRectF(x, y, tw, th), 6, 6)
        p.setPen(QColor(205, 232, 255, 225))
        p.drawText(QRectF(x, y, tw, th), Qt.AlignCenter, text)

    def _draw_osd(self, p: QPainter, w: int, h: int) -> None:
        if self.osd_screen is not None:
            snap = self.osd_screen.snapshot()
            last = snap[4]
            stale = (time.monotonic() - last) > 1.5 if last > 0 else True
            self._osd.draw(p, w, h, snap, self.osd_scale, stale=stale)
        if self.status_hint:
            p.save()
            box_w = min(w - 40, 520)
            box_h = 92
            x = (w - box_w) / 2.0
            y = (h - box_h) / 2.0
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(8, 12, 18, 200))
            p.drawRoundedRect(QRectF(x, y, box_w, box_h), 8, 8)
            p.setPen(QColor(235, 240, 245))
            fs = max(11, int(h / 50))
            p.setFont(QFont("Segoe UI", fs, QFont.Bold))
            p.drawText(QRectF(x, y, box_w, box_h), Qt.AlignCenter,
                       self.status_hint)
            p.restore()

