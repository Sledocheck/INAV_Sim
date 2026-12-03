"""GPU-рендер тайлового поля симулятора (этап 1).

Зачем: спутниковая земля рисуется как сотни перспективных квадов 256×256
(``FpvView._mesh_ground``).  На CPU это ~24 мс кадра из ~40 (замер на
Ryzen 5 4600H, 1280×720), а GL-движок QPainter делает ещё хуже — он не
держит 400+ текстур и перезаливает их каждый кадр (~92 мс).

Здесь тайлы лежат в VRAM (LRU-кэш ``QOpenGLTexture``), геометрия всех
видимых квадов собирается в один VBO, а near-плоскость и клип по горизонту
делает сам конвейер (w-отсечение), без ручного подразбиения квадов.

Модуль ничего не знает про физику: на вход идёт камера ``sim.camera.Camera``
и ``sim.sattiles.SatTiles``.  Всё остальное (небо, мозаики, дома, OSD)
рисует прежний QPainter.
"""
from __future__ import annotations

import math
from array import array
from collections import OrderedDict

from PySide6.QtGui import QMatrix4x4, QOpenGLFunctions, QPainter
from PySide6.QtOpenGL import (
    QOpenGLBuffer, QOpenGLShader, QOpenGLShaderProgram, QOpenGLTexture,
    QOpenGLVertexArrayObject,
)

# GL-константы (чтобы не тянуть PyOpenGL ради десятка значений).
GL_FLOAT = 0x1406
GL_TRIANGLES = 0x0004
GL_DEPTH_BUFFER_BIT = 0x0100
GL_DEPTH_TEST = 0x0B71
GL_BLEND = 0x0BE2
GL_CULL_FACE = 0x0B44
GL_STENCIL_TEST = 0x0B90
GL_LESS = 0x0201
GL_TEXTURE0 = 0x84C0
GL_SCISSOR_TEST = 0x0C11
GL_MULTISAMPLE = 0x809D

_FLOATS_PER_VERTEX = 5          # x, y, z, u, v


_VERT_SRC = """
attribute vec3 pos;
attribute vec2 uv;
uniform mat4 mvp;
uniform float depth_bias;
varying vec2 v_uv;

void main() {
    vec4 clip = mvp * vec4(pos, 1.0);
    // depth_bias (метры): ndc.z уменьшается на bias/w — чёткие слои
    // выигрывают у грубых на одной и той же плоскости земли.
    gl_Position = vec4(clip.xy, clip.z - depth_bias, clip.w);
    v_uv = uv;
}
"""

_FRAG_SRC = """
uniform sampler2D tex;
uniform vec3 horizon_ndc;   // (A, B, C) линии горизонта в NDC-плоскости
uniform vec2 vport;         // размер кадра, пиксели
varying vec2 v_uv;

void main() {
    // Небо над горизонтом не рисуем: иначе при крене/взгляде вверх
    // земля «вылезает» за горизонт и висит поверх неба.
    vec2 ndc = gl_FragCoord.xy / vport * 2.0 - 1.0;
    if (horizon_ndc.x * ndc.x + horizon_ndc.y * ndc.y
            + horizon_ndc.z > 0.0) {
        discard;
    }
    gl_FragColor = texture2D(tex, v_uv);
}
"""


class GlTerrain:
    """Батч тайлового поля: текстуры в VRAM, один VBO на кадр."""

    max_textures = 900
    max_tiles = 1200          # предохранитель для Python-сборки вершин

    def __init__(self) -> None:
        ctx = None
        try:
            from PySide6.QtGui import QOpenGLContext
            ctx = QOpenGLContext.currentContext()
        except Exception:  # noqa: BLE001
            ctx = None
        if ctx is None:
            raise RuntimeError("нет текущего GL-контекста")
        self._fn: QOpenGLFunctions = ctx.functions()
        self._tex: OrderedDict = OrderedDict()
        self._ok = False
        self.last_tiles = 0
        self.last_ms = 0.0
        # Слои земли копланарны (z=0) и рисуются от грубых к чётким, поэтому
        # порядок уже задаёт видимость. Z-буфер здесь только вредил: на
        # скользящих углах грубые слои местами перекрывали чёткие (артефакты
        # «мыльной» земли). Оставляем флаг для экспериментов.
        self.use_depth = False
        self.horizon_clip = True   # клип земли по горизонту в шейдере
        self.on_wish = None      # callback(список (z, tx, ty)) — что докачивать
        self._bias_drawn = None

        self._prog = QOpenGLShaderProgram()
        if not self._prog.addShaderFromSourceCode(
                QOpenGLShader.ShaderTypeBit.Vertex, _VERT_SRC):
            raise RuntimeError("vertex shader: " + self._prog.log())
        if not self._prog.addShaderFromSourceCode(
                QOpenGLShader.ShaderTypeBit.Fragment, _FRAG_SRC):
            raise RuntimeError("fragment shader: " + self._prog.log())
        if not self._prog.link():
            raise RuntimeError("link: " + self._prog.log())

        self._u = {
            name: self._prog.uniformLocation(name)
            for name in ("mvp", "depth_bias", "tex", "horizon_ndc", "vport")
        }

        self._vao = QOpenGLVertexArrayObject()
        if not self._vao.create():
            raise RuntimeError("VAO не создан")
        self._buf = QOpenGLBuffer(QOpenGLBuffer.Type.VertexBuffer)
        if not self._buf.create():
            raise RuntimeError("VBO не создан")

        stride = _FLOATS_PER_VERTEX * 4
        self._vao.bind()
        self._buf.bind()
        self._buf.allocate(stride * 6 * 64)
        self._prog.bind()
        for name, size, offset in (("pos", 3, 0), ("uv", 2, 3 * 4)):
            loc = self._prog.attributeLocation(name)
            if loc < 0:
                raise RuntimeError("атрибут %s не найден" % name)
            self._prog.enableAttributeArray(loc)
            self._prog.setAttributeBuffer(loc, GL_FLOAT, offset, size, stride)
        self._vao.release()
        self._buf.release()
        self._prog.release()
        self._ok = True

    # ── ресурсы ─────────────────────────────────────────────
    def release(self) -> None:
        """Освободить GL-ресурсы (вызывать при живом контексте)."""
        self._ok = False
        try:
            for tex in self._tex.values():
                tex.destroy()
        except Exception:  # noqa: BLE001
            pass
        self._tex.clear()
        try:
            self._buf.destroy()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._vao.destroy()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._prog.removeAllShaders()
        except Exception:  # noqa: BLE001
            pass

    def clear_textures(self) -> None:
        """Сменить карту: старые тайлы больше не соответствуют миру."""
        for tex in self._tex.values():
            try:
                tex.destroy()
            except Exception:  # noqa: BLE001
                pass
        self._tex.clear()

    @property
    def ok(self) -> bool:
        return self._ok

    # ── текстуры ────────────────────────────────────────────
    def _texture(self, tiles, z: int, tx: int, ty: int, keep=None):
        key = (int(z), int(tx), int(ty))
        tex = self._tex.get(key)
        if tex is not None:
            self._tex.move_to_end(key)
            return tex
        img = tiles.image(z, tx, ty)
        if img is None or img.isNull():
            return None
        try:
            tex = QOpenGLTexture(img)
            tex.setMinMagFilters(QOpenGLTexture.Filter.LinearMipMapLinear,
                                 QOpenGLTexture.Filter.Linear)
            tex.setWrapMode(QOpenGLTexture.WrapMode.ClampToEdge)
            # Земля уходит к горизонту под острым углом: без анизотропии
            # мипмапы размывают дальние тайлы в ровное пятно.
            try:
                tex.setMaximumAnisotropy(8.0)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            return None
        self._tex[key] = tex
        # Вытеснять можно только тайлы, которых нет в текущем кадре:
        # destroy() у уже собранного quad'а оставляет битую текстуру.
        self._evict(keep)
        return tex

    def _evict(self, keep=None) -> None:
        """LRU-вытеснение, не трогая тайлы текущего кадра."""
        if len(self._tex) <= self.max_textures:
            return
        keep = keep or ()
        for key in list(self._tex.keys()):
            if len(self._tex) <= self.max_textures:
                break
            if keep and key in keep:
                continue
            dead = self._tex.pop(key, None)
            if dead is None:
                continue
            try:
                dead.destroy()
            except Exception:  # noqa: BLE001
                pass

    # ── кадр ────────────────────────────────────────────────
    @staticmethod
    def _mvp(cam) -> QMatrix4x4:
        """Мир → clip: вид (right/down/fwd) × проекция (фокус, near-клип).

        Ручные юниформы векторов/фокуса в шейдере путались с NDC
        (пиксели против половин кадра) — матрица однозначна и проверена.
        """
        rx, ry, rz = (float(v) for v in cam.right)
        ux, uy, uz = (float(v) for v in cam.down)
        fx, fy, fz = (float(v) for v in cam.fwd)
        px, py, pz = float(cam.x), float(cam.y), -float(cam.alt)
        view = QMatrix4x4(
            rx, ry, rz, -(rx * px + ry * py + rz * pz),
            ux, uy, uz, -(ux * px + uy * py + uz * pz),
            fx, fy, fz, -(fx * px + fy * py + fz * pz),
            0.0, 0.0, 0.0, 1.0)
        hw = max(1.0, float(cam.w) / 2.0)
        hh = max(1.0, float(cam.h) / 2.0)
        near = float(cam.near)
        # Y со знаком минус: cam.down смотрит вниз, а NDC.y — вверх.
        proj = QMatrix4x4(
            float(cam.f) / hw, 0.0, 0.0, 0.0,
            0.0, -float(cam.f) / hh, 0.0, 0.0,
            0.0, 0.0, 1.0, -2.0 * near,
            0.0, 0.0, 1.0, 0.0)
        return proj * view

    def render(self, painter: QPainter, cam, tiles, agl=None) -> bool:
        """Нарисовать поле тайлов. ``True`` — что-то нарисовано.

        Вызывать только внутри ``QOpenGLWidget.paintGL``.  QPainter
        переводится в native-режим на время рисования, чтобы его
        состояние (кисти, clip, шейдеры) не смешивалось с нашим GL.

        ``agl`` (высота над землёй, м) задаёт радиусы LOD: чем выше,
        тем дальше берём чёткие тайлы.  Видимые тайлы уходят в
        ``on_wish`` — по ним фоновый стример решает, что докачивать.
        """
        if not self._ok or tiles is None:
            return False
        lst = self._visible(tiles, cam, agl)
        if not lst:
            return False
        if self.on_wish is not None:
            try:
                # Что заметнее на экране (размер тайла / дистанция),
                # то и качать первым: это и есть LOD по потребности.
                order = sorted(lst, key=lambda it: -(it[7] / max(1.0, it[6])))
                self.on_wish([(it[0], it[1], it[2]) for it in order])
            except Exception:  # noqa: BLE001
                pass
        try:
            dev = painter.device()
            dpr = float(dev.devicePixelRatioF())
            vw = max(1, int(round(dev.width() * dpr)))
            vh = max(1, int(round(dev.height() * dpr)))
        except Exception:  # noqa: BLE001
            vw, vh = max(1, int(cam.w)), max(1, int(cam.h))
        painter.beginNativePainting()
        try:
            ok = self._draw(cam, lst, tiles, (vw, vh))
        except Exception:  # noqa: BLE001
            self._ok = False
            ok = False
        finally:
            painter.endNativePainting()
        return ok

    def _visible(self, tiles, cam, agl=None) -> list:
        """Видимые тайлы: (z, tx, ty, pts, hs, cs, dist, size).

        Радиус на уровень зависит от высоты (LOD): чем выше, тем дальше
        чёткие тайлы, но каждый уровень — своё кольцо, а не «всё сразу».
        """
        out = []
        w, h, near = cam.w, cam.h, cam.near
        f = cam.f
        cx, cy = cam.cx, cam.cy
        zooms = list(tiles.zooms)
        if not zooms:
            return out
        fine = max(zooms)
        try:
            alt = float(agl if agl is not None else getattr(cam, "alt", 120.0))
        except (TypeError, ValueError):
            alt = 120.0
        alt = max(30.0, alt)
        # LOD: уровень нужен до расстояния, где его тексель ещё различим
        # на экране (≈4 пикселя на тексель). Радиус растёт с разрешением
        # окна и с грубостью уровня — а не «всё по 2.6 км», как раньше.
        lod_k = 4.0
        coarsest = min(zooms)
        fx, fy = math.cos(cam.yaw), math.sin(cam.yaw)
        for z in zooms:
            try:
                radius = lod_k * float(cam.f) * float(tiles.mpp(z))
            except Exception:  # noqa: BLE001
                radius = 2600.0
            if z == coarsest:
                # База (z14) покрывает карту целиком: это «пол» ландшафта,
                # на котором уточняются остальные уровни — без мозаик.
                radius = 60000.0
            else:
                radius = max(250.0, min(12000.0, radius))
            for tx, ty, tcx, tcy, size, x0, y0, hs in tiles.items_near(
                    z, cam.x, cam.y, radius):
                if size <= 4.0:
                    continue
                # Тайл целиком за спиной — дешёвый префильтр.
                if (tcx - cam.x) * fx + (tcy - cam.y) * fy < -size:
                    continue
                pts = ((x0, y0), (x0 - size, y0),
                       (x0 - size, y0 + size), (x0, y0 + size))
                cs = [cam.to_cam(x, y, -hh) for (x, y), hh in zip(pts, hs)]
                if all(c[2] <= near for c in cs):
                    continue
                if all(c[2] > near for c in cs):
                    xs = [cx + f * c[0] / c[2] for c in cs]
                    ys = [cy + f * c[1] / c[2] for c in cs]
                    if (max(xs) < -2.0 or min(xs) > w + 2.0
                            or max(ys) < -2.0 or min(ys) > h + 2.0):
                        continue
                dist = math.hypot(tcx - cam.x, tcy - cam.y)
                out.append((z, tx, ty, pts, hs, cs, dist, size))
                if len(out) >= self.max_tiles:
                    return out
        out.sort(key=lambda it: it[0])     # грубые зумы первыми
        return out

    def _draw(self, cam, lst, tiles, viewport) -> bool:
        fn = self._fn
        prog = self._prog
        u = self._u
        verts = array("f")
        ranges = []      # (z, offset_verts, texture)
        bias_of = {}
        zb = sorted({it[0] for it in lst})
        order = {z: i for i, z in enumerate(zb)}
        keep = {(it[0], it[1], it[2]) for it in lst}
        for z, tx, ty, pts, hs, _cs, _dist, _size in lst:
            tex = self._texture(tiles, z, tx, ty, keep)
            if tex is None:
                continue
            base = len(verts) // _FLOATS_PER_VERTEX
            # Порядок как в _draw_quad: NW, SW, SE, NE -> uv (0,0),(0,1),(1,1),(1,0)
            uvs = ((0.0, 0.0), (0.0, 1.0), (1.0, 1.0), (1.0, 0.0))
            quad = []
            for (x, y), hh, (uu, vv) in zip(pts, hs, uvs):
                quad.append((x, y, -hh, uu, vv))
            for i in (0, 1, 2, 0, 2, 3):
                x, y, zz, uu, vv = quad[i]
                verts.extend((x, y, zz, uu, vv))
            bias = 0.35 * order[z]
            bias_of[z] = bias
            ranges.append((z, base, tex))

        if not ranges:
            return False

        fn.glViewport(0, 0, int(viewport[0]), int(viewport[1]))
        fn.glDisable(GL_BLEND)
        fn.glDisable(GL_CULL_FACE)
        fn.glDisable(GL_STENCIL_TEST)
        fn.glDisable(GL_SCISSOR_TEST)
        fn.glDisable(GL_MULTISAMPLE)
        if self.use_depth:
            fn.glEnable(GL_DEPTH_TEST)
            fn.glDepthFunc(GL_LESS)
            fn.glDepthMask(True)
            fn.glClear(GL_DEPTH_BUFFER_BIT)
        else:
            fn.glDisable(GL_DEPTH_TEST)
            fn.glDepthMask(False)
        fn.glActiveTexture(GL_TEXTURE0)

        prog.bind()
        prog.setUniformValue(u["mvp"], self._mvp(cam))
        prog.setUniformValue(u["tex"], 0)
        try:
            ha, hb, hc = cam.horizon_line()
            hw = max(1.0, float(cam.w) / 2.0)
            hh = max(1.0, float(cam.h) / 2.0)
            if self.horizon_clip:
                prog.setUniformValue(u["horizon_ndc"], float(ha) * hw,
                                     -float(hb) * hh, float(hc))
            else:
                prog.setUniformValue(u["horizon_ndc"], 0.0, 0.0, -1e9)
        except Exception:  # noqa: BLE001
            prog.setUniformValue(u["horizon_ndc"], 0.0, 0.0, -1e9)
        prog.setUniformValue(u["vport"], float(viewport[0]),
                             float(viewport[1]))

        self._vao.bind()
        self._buf.bind()
        data = verts.tobytes()
        self._buf.allocate(data, len(data))

        last_bias = None
        for z, base, tex in ranges:
            bias = bias_of.get(z, 0.0)
            if bias != last_bias:
                prog.setUniformValue(u["depth_bias"], float(bias))
                last_bias = bias
            tex.bind(0)
            fn.glDrawArrays(GL_TRIANGLES, base, 6)
            tex.release(0)

        self._buf.release()
        self._vao.release()
        prog.release()
        fn.glDisable(GL_DEPTH_TEST)
        fn.glDepthMask(True)
        self._evict(keep)
        self.last_tiles = len(ranges)
        return True


__all__ = ["GlTerrain"]
