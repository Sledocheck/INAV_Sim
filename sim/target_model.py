"""Геометрия 3D-модели цели, общая для рендера и детекта.

Координаты в теле цели: x вперёд, y вправо, z вниз; масштаб — размах крыла.
"""
from __future__ import annotations

import math

# Простой высокоплан из «пенопласта».
MODEL_BOXES = (
    (-0.36, 0.38, -0.045, 0.045, -0.045, 0.045, (222, 222, 214)),
    (-0.02, 0.16, -0.500, 0.500, -0.082, -0.058, (238, 238, 232)),
    (-0.46, -0.30, -0.190, 0.190, -0.030, -0.008, (225, 225, 218)),
    (-0.46, -0.30, -0.010, 0.010, -0.240, 0.015, (92, 96, 96)),
    # Красный нос-обтекатель: сразу видно, куда направлен борт.
    (0.38, 0.44, -0.040, 0.040, -0.040, 0.040, (185, 62, 48)),
    (-0.02, 0.16, -0.052, 0.052, -0.090, -0.040, (58, 74, 90)),
    # Навигационные огни: левый красный, правый зелёный.
    (0.00, 0.08, -0.520, -0.500, -0.075, -0.060, (220, 45, 35)),
    (0.00, 0.08, 0.500, 0.520, -0.075, -0.060, (35, 180, 80)),
)
BOX_FACES = (
    ((0, 1, 2, 3), (0.0, 0.0, -1.0)),
    ((4, 7, 6, 5), (0.0, 0.0, 1.0)),
    ((0, 3, 7, 4), (-1.0, 0.0, 0.0)),
    ((1, 5, 6, 2), (1.0, 0.0, 0.0)),
    ((0, 4, 5, 1), (0.0, -1.0, 0.0)),
    ((3, 2, 6, 7), (0.0, 1.0, 0.0)),
)


def rx(a: float):
    c, s = math.cos(a), math.sin(a)
    return ((1.0, 0.0, 0.0), (0.0, c, -s), (0.0, s, c))


def ry(a: float):
    c, s = math.cos(a), math.sin(a)
    return ((c, 0.0, s), (0.0, 1.0, 0.0), (-s, 0.0, c))


def rz(a: float):
    c, s = math.cos(a), math.sin(a)
    return ((c, -s, 0.0), (s, c, 0.0), (0.0, 0.0, 1.0))


def mm(a, b):
    return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(3))
                       for j in range(3)) for i in range(3))


def mv(a, v):
    return tuple(sum(a[i][k] * v[k] for k in range(3)) for i in range(3))


def box_corners(box):
    x0, x1, y0, y1, z0, z1, _base = box
    return (
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    )


def project_model(cam, x: float, y: float, alt: float, yaw: float,
                  pitch: float, bank: float, span: float):
    """Спроецировать все вершины модели цели одной камерой.

    Единая точка правды для рендера и детектора: и картинка, и bbox
    считаются по одним и тем же вершинам, поэтому они не могут разойтись.

    Возвращает ``(rt, world, cams)``: матрицу поворота модели, мировые
    координаты вершин и координаты в камере. Вершины идут по 8 на каждый
    блок :data:`MODEL_BOXES` в порядке :func:`box_corners`.
    """
    rt = mm(rz(math.radians(float(yaw))),
            mm(ry(math.radians(float(pitch))),
               rx(math.radians(float(bank)))))
    scale = max(0.1, float(span))
    cx, cy, cz = float(x), float(y), -float(alt)
    world: list[tuple[float, float, float]] = []
    cams: list[tuple[float, float, float]] = []
    for box in MODEL_BOXES:
        for v in box_corners(box):
            wv = mv(rt, (v[0] * scale, v[1] * scale, v[2] * scale))
            wp = (cx + wv[0], cy + wv[1], cz + wv[2])
            world.append(wp)
            cams.append(cam.to_cam(*wp))
    return rt, world, cams


__all__ = ["MODEL_BOXES", "BOX_FACES", "box_corners", "mm", "mv",
           "project_model", "rx", "ry", "rz"]
