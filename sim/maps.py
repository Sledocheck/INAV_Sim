"""Пресеты карт симулятора: центр, радиус, источник тайлов."""
from __future__ import annotations

import hashlib
import json
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from PySide6.QtCore import QSettings

HERE = Path(__file__).resolve().parents[1]          # INAV_Sim
APP_ROOT = (Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False) else HERE)
DATA_ROOT = APP_ROOT / "sim_data"                   # свои карты — сюда
BUNDLE_ROOT = (Path(getattr(sys, "_MEIPASS", "")) / "sim_data"
               if getattr(sys, "frozen", False) else DATA_ROOT)
MAPS_DIR = APP_ROOT / "userdata" / "maps"
MAPS_DIR.mkdir(parents=True, exist_ok=True)
BUILTIN_UID = "builtin:novorossiysk"

SOURCES = {
    "google": "GoSat (Google Satellite)",
}

# Детализация: радиус чётких тайлов z19 вокруг центра карты. Остальные
# уровни пирамиды выводятся из него (z18 — ×2, z16 — ×8, z14 — вся область),
# поэтому одна ручка задаёт и «сколько занимает», и «докуда видно чётко».
DETAIL_DEFAULT_KM = 0.75
DETAIL_MIN_KM = 0.3


def detail_limit_km(radius_km: float) -> float:
    """Верхний предел детализации — радиус самой области карты."""
    return max(DETAIL_MIN_KM, float(radius_km))


@dataclass
class MapPreset:
    uid: str = ""
    name: str = "Новая карта"
    center_lat: float = 44.862498
    center_lon: float = 37.623554
    radius_km: float = 30.0
    source: str = "google"
    detail_km: float = DETAIL_DEFAULT_KM
    note: str = ""
    builtin: bool = False


def _store() -> QSettings:
    return QSettings(str(APP_ROOT / "userdata" / "sim.ini"),
                     QSettings.IniFormat)


def builtin_preset() -> MapPreset:
    return MapPreset(
        uid=BUILTIN_UID, name="Новороссийск (встроенная)",
        center_lat=44.862498, center_lon=37.623554,
        radius_km=17.3, source="esri",
        note="Исходный спутниковый район симулятора.", builtin=True)


def _read_user(path: Path) -> MapPreset | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    try:
        p = MapPreset(
            uid=str(d.get("uid") or path.stem),
            name=str(d.get("name") or path.stem),
            center_lat=float(d.get("center_lat", 0.0)),
            center_lon=float(d.get("center_lon", 0.0)),
            radius_km=float(d.get("radius_km", 30.0)),
            source=str(d.get("source") or "google"),
            detail_km=float(d.get("detail_km", DETAIL_DEFAULT_KM)),
            note=str(d.get("note") or ""),
            builtin=False)
    except (TypeError, ValueError):
        return None
    p.center_lat = max(-85.0, min(85.0, p.center_lat))
    p.center_lon = max(-180.0, min(180.0, p.center_lon))
    p.radius_km = max(1.0, min(80.0, p.radius_km))
    p.detail_km = max(DETAIL_MIN_KM, min(detail_limit_km(p.radius_km),
                                        p.detail_km))
    if p.source not in SOURCES:
        p.source = "google"
    return p


def list_presets() -> list[MapPreset]:
    out = [builtin_preset()]
    for path in sorted(MAPS_DIR.glob("*.json")):
        p = _read_user(path)
        if p is not None:
            out.append(p)
    return out


def find_preset(uid: str) -> MapPreset | None:
    if uid == BUILTIN_UID:
        return builtin_preset()
    path = MAPS_DIR / (str(uid) + ".json")
    if path.is_file():
        return _read_user(path)
    for p in list_presets():
        if p.uid == uid:
            return p
    return None


def new_uid(name: str) -> str:
    raw = ("%s|%s|%s" % (name, time.time(), id(name))).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:10]


def save_user(p: MapPreset) -> MapPreset:
    p = MapPreset(**asdict(p))
    p.builtin = False
    if not p.uid:
        p.uid = new_uid(p.name)
    p.name = (p.name or "Карта").strip() or "Карта"
    p.source = p.source if p.source in SOURCES else "google"
    p.radius_km = max(1.0, min(80.0, float(p.radius_km)))
    p.detail_km = max(DETAIL_MIN_KM,
                      min(detail_limit_km(p.radius_km),
                          float(p.detail_km)))
    p.center_lat = max(-85.0, min(85.0, float(p.center_lat)))
    p.center_lon = max(-180.0, min(180.0, float(p.center_lon)))
    path = MAPS_DIR / (p.uid + ".json")
    path.write_text(json.dumps(asdict(p), ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return p


def delete_user(uid: str) -> None:
    if uid == BUILTIN_UID:
        return
    path = MAPS_DIR / (str(uid) + ".json")
    try:
        path.unlink()
    except OSError:
        pass


def data_dir(uid: str) -> Path:
    if uid == BUILTIN_UID:
        return BUNDLE_ROOT if BUNDLE_ROOT.is_dir() else DATA_ROOT
    return DATA_ROOT / "maps" / str(uid)


def has_data(uid: str) -> bool:
    d = data_dir(uid)
    return ((d / "tiles.json").is_file()
            or any(d.glob("overview*.json")))


def _data_meta(p: "MapPreset") -> dict | None:
    d = data_dir(p.uid)
    path = d / "tiles.json"
    if not path.is_file():
        return None
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def data_covers(p: "MapPreset") -> bool:
    """Скачанные тайлы покрывают область пресета (центр, радиус, источник)."""
    if p.builtin:
        return True
    meta = _data_meta(p)
    if meta is None:
        return False
    try:
        return (bool(meta.get("complete", True))
                and abs(float(meta.get("center_lat", 999.0))
                        - float(p.center_lat)) < 1e-7
                and abs(float(meta.get("center_lon", 999.0))
                        - float(p.center_lon)) < 1e-7
                and abs(float(meta.get("radius_km", -1.0))
                        - float(p.radius_km)) < 0.05
                and str(meta.get("source") or "") == str(p.source))
    except (TypeError, ValueError):
        return False


def data_matches(p: "MapPreset") -> bool:
    """Область покрыта И детализация не меньше выбранной в пресете."""
    if p.builtin:
        return True
    if not data_covers(p):
        return False
    meta = _data_meta(p) or {}
    if bool(meta.get("stream")):
        # В стриминговом режиме детализация не ограничена: тайлы
        # догружаются где нужно, поэтому поле в пресете не сравниваем.
        return True
    try:
        # «Не меньше»: если скачано шире, уменьшать детализацию можно
        # без перекачки.
        return (float(meta.get("detail_km", DETAIL_DEFAULT_KM)) + 1e-6
                >= float(p.detail_km))
    except (TypeError, ValueError):
        return False


def active_uid() -> str:
    try:
        uid = str(_store().value("core/map_preset", BUILTIN_UID) or "")
    except Exception:  # noqa: BLE001
        uid = BUILTIN_UID
    p = find_preset(uid)
    if p is None:
        return BUILTIN_UID
    if uid != BUILTIN_UID and not data_covers(p):
        return BUILTIN_UID
    return uid


def preview_data_dir(uid: str) -> Path:
    """Каталог данных для выбранного (ещё не сохранённого) пресета."""
    return data_dir(BUILTIN_UID) if uid == BUILTIN_UID else data_dir(uid)


def active_data_dir() -> Path:
    uid = active_uid()
    d = data_dir(uid)
    if not d.is_dir():
        d.mkdir(parents=True, exist_ok=True)
    return d


def active_preset() -> MapPreset:
    return find_preset(active_uid()) or builtin_preset()


__all__ = ["BUILTIN_UID", "SOURCES", "DETAIL_DEFAULT_KM", "DETAIL_MIN_KM",
           "MapPreset", "active_data_dir", "active_preset", "active_uid",
           "builtin_preset", "data_covers", "data_dir", "data_matches",
           "delete_user", "detail_limit_km", "find_preset", "has_data",
           "list_presets", "new_uid", "preview_data_dir", "save_user"]
