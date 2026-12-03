"""Перспективная камера симулятора.

Одна камера на весь ПК-симулятор: и вид пилота (аналоговая, 120°), и
цифровая камера детектора (160°), и облёт цели — это одна и та же
прямолинейная (pinhole) модель, отличаются только FOV и размер кадра.

Оси мира: ``x`` — север, ``y`` — восток, ``z`` — вниз (высота хранится
положительной). Углы в градусах: ``roll < 0`` — левое крыло вниз,
``pitch > 0`` — нос вверх, ``yaw > 0`` — вправо.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF

# Разумные пределы FOV: уже 40° — «телевик», шире 160° прямолинейная
# проекция даёт нефизименные искажения на краях.
FOV_MIN = 40.0
FOV_MAX = 160.0


def clamp(value: float, lo: float, hi: float) -> float:
    return lo if value < lo else (hi if value > hi else value)


def focal_px(width: float, fov_h_deg: float) -> float:
    """Фокусное расстояние в пикселях по горизонтальному FOV и ширине кадра."""
    fov = math.radians(clamp(float(fov_h_deg), FOV_MIN, FOV_MAX))
    return (float(width) / 2.0) / max(0.05, math.tan(fov / 2.0))


class Pose:
    """Поза камеры: то, что нужно конструктору :class:`Camera`."""

    __slots__ = ("x", "y", "alt", "roll", "pitch", "yaw")


class Camera:
    """Прямолинейная камера: мир → камера → экран.

    ``near`` — минимальная глубина, ближе которой точки не проецируются
    (делим на z, поэтому всё, что ближе, отсекается вызывающим кодом).
    """

    near = 0.6

    def __init__(self, air, w: int, h: int, fov_h_deg: float):
        self.x = float(air.x)
        self.y = float(air.y)
        self.alt = float(air.alt)
        self.roll = math.radians(float(air.roll))
        self.pitch = math.radians(
            clamp(float(air.pitch), -89.0, 89.0))
        self.yaw = math.radians(float(air.yaw))
        self.w = float(w)
        self.h = float(h)
        self.cx = float(w) / 2.0
        self.cy = float(h) / 2.0
        self.fov_h_deg = clamp(float(fov_h_deg), FOV_MIN, FOV_MAX)
        self.f = focal_px(self.w, self.fov_h_deg)
        cr, sr = math.cos(self.roll), math.sin(self.roll)
        cp, sp = math.cos(self.pitch), math.sin(self.pitch)
        cy, sy = math.cos(self.yaw), math.sin(self.yaw)
        fx, fy, fz = cp * cy, cp * sy, -sp
        r0x, r0y, r0z = -sy, cy, 0.0
        d0x, d0y, d0z = sp * cy, sp * sy, cp
        # Базис камеры с учётом крена: right/down/fwd в мировых осях.
        self.right = (r0x * cr + d0x * sr,
                      r0y * cr + d0y * sr,
                      r0z * cr + d0z * sr)
        self.down = (d0x * cr - r0x * sr,
                     d0y * cr - r0y * sr,
                     d0z * cr - r0z * sr)
        self.fwd = (fx, fy, fz)

    # ── проекция ────────────────────────────────────────────
    def to_cam(self, x: float, y: float, z: float) -> tuple:
        """Мировая точка → координаты камеры (u вправо, v вниз, w вперёд)."""
        dx, dy, dz = x - self.x, y - self.y, z + self.alt
        rx, ry, rz = self.right
        ux, uy, uz = self.down
        fx, fy, fz = self.fwd
        return (dx * rx + dy * ry + dz * rz,
                dx * ux + dy * uy + dz * uz,
                dx * fx + dy * fy + dz * fz)

    def screen(self, c) -> QPointF:
        """Координаты камеры → пиксели кадра (без проверки near)."""
        z = c[2]
        return QPointF(self.cx + self.f * c[0] / z,
                       self.cy + self.f * c[1] / z)

    def project(self, x: float, y: float, z: float):
        """Мир → экран; ``None``, если точка за near-плоскостью."""
        c = self.to_cam(x, y, z)
        if c[2] <= self.near:
            return None
        return self.screen(c)

    def horizon_line(self) -> tuple[float, float, float]:
        """(A, B, C) линии горизонта: A·(px-cx) + B·(py-cy) + C = 0."""
        cp, sp = math.cos(self.pitch), math.sin(self.pitch)
        cr, sr = math.cos(self.roll), math.sin(self.roll)
        return (-sr * cp, -cr * cp, sp * self.f)


__all__ = ["Camera", "Pose", "FOV_MIN", "FOV_MAX", "focal_px"]
