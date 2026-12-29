from cdw.i18n import tr
"""Heroicons boundary: semantic names, recoloring, caching and DPI-aware SVGs."""

from enum import StrEnum
from functools import lru_cache
from importlib.resources import files
from math import ceil

from qtpy.QtCore import QByteArray, QRectF, Qt
from qtpy.QtGui import QColor, QIcon, QIconEngine, QPainter, QPixmap
from qtpy.QtSvg import QSvgRenderer

ASSET_DIRECTORY = "assets/heroicons"
ASSET_CACHE_SIZE = 128


class IconName(StrEnum):
    HOME = "home"
    DATABASE = "circle-stack"
    MEMORY = "cpu-chip"
    SCHEDULE = "calendar-days"
    TASKS = "queue-list"
    SETTINGS = "cog-6-tooth"
    PROFILE = "user-circle"
    TERMINAL = "command-line"
    TABLE = "table-cells"
    PLAY = "play"
    STOP = "stop"
    OMIT = "omit"
    ADD = "plus"
    EDIT = "pencil-square"
    DELETE = "trash"
    CLOSE = "x-mark"
    MINIMIZE = "minus"
    MAXIMIZE = "arrows-pointing-out"
    RESTORE = "square-2-stack"
    FOLDER = "folder-open"
    DOCUMENT = "document-text"
    SAVE = "save"
    UNDO = "undo"
    REDO = "redo"
    MERGE = "merge"
    JOIN = "join"
    GROUP = "group"
    FILTER = "filter"
    CLEAR_FILTERS = "clear-filters"
    SORT = "sort"
    MORE = "more"
    SHARE = "share"
    REFRESH = "arrow-path"
    RESET = "arrow-uturn-left"
    SUN = "sun"
    MOON = "moon"
    CHECK = "check"
    SUCCESS = "check-circle"
    WARNING = "exclamation-triangle"
    INFO = "information-circle"
    CHEVRON_DOWN = "chevron-down"


class IconVariant(StrEnum):
    OUTLINE = "outline"
    SOLID = "solid"


# Original CDW paths use the same 24-unit grid as the bundled icons.
WORKSPACE_PATHS = {
    IconName.OMIT: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M5.65 5.65l12.7 12.7",
    IconName.MERGE: "M3 4h3c4 0 4 8 8 8h7M3 20h3c4 0 4-8 8-8M17 8l4 4-4 4",
    IconName.JOIN: ("M15.5 12a6.5 6.5 0 1 1-13 0 6.5 6.5 0 1 1 13 0"
                    "M21.5 12a6.5 6.5 0 1 1-13 0 6.5 6.5 0 1 1 13 0"),
    IconName.GROUP: "M8 3h8v6H8zM3 15h7v6H3zM14 15h7v6h-7zM12 9v3M6.5 15v-3h11v3",
    IconName.FILTER: "M3 4h18v2l-7 8v5l-4 2v-7L3 6Z",
    IconName.CLEAR_FILTERS: "M3 4h18l-8 9v3l-4 3v-6L3 4Zm13 12 5 5m0-5-5 5",
    IconName.SORT: "M7 20V4m-4 4 4-4 4 4M17 4v16m-4-4 4 4 4-4",
    IconName.MORE: "M4.5 12h1M11.5 12h1M18.5 12h1",
    IconName.SAVE: ("M5 3.5h11.5l4 4V19a1.5 1.5 0 0 1-1.5 1.5H5A1.5 1.5 0 0 1 3.5 19V5"
                    "a1.5 1.5 0 0 1 1.5-1.5Z M7.5 3.5v6H16v-6 M7.5 20.5v-7h9v7"),
    IconName.UNDO: "M9 4.5 3.5 10 9 15.5M4 10h10.2a6.3 6.3 0 0 1 6.3 6.3v2",
    IconName.REDO: "M15 4.5 20.5 10 15 15.5M20 10H9.8a6.3 6.3 0 0 0-6.3 6.3v2",
    IconName.SHARE: ("M9.25 4.5h-4A1.75 1.75 0 0 0 3.5 6.25v12A1.75 1.75 0 0 0 5.25 20h12.5"
                     "a1.75 1.75 0 0 0 1.75-1.75V14M14 3.5h6.5V10M20 4 10 14"),
}


@lru_cache(maxsize=ASSET_CACHE_SIZE)
def svg_source(name: IconName, variant: IconVariant) -> bytes:
    if name in WORKSPACE_PATHS:
        weight = 1.85 if variant == IconVariant.OUTLINE else 2.4
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
                f'stroke="currentColor" stroke-width="{weight}" stroke-linecap="round" stroke-linejoin="round">'
                f'<path d="{WORKSPACE_PATHS[name]}"/></svg>').encode("ascii")
    return files("cdw").joinpath(ASSET_DIRECTORY, variant.value, f"{name.value}.svg").read_bytes()


class SvgIconEngine(QIconEngine):

    INVALID_SVG = tr('icons.invalid_asset')

    def __init__(self, data: bytes, rotation: int = 0) -> None:
        super().__init__()
        self._data = data
        self._rotation = rotation
        self._renderer = QSvgRenderer(QByteArray(data))
        if not self._renderer.isValid():
            raise ValueError(SvgIconEngine.INVALID_SVG.format(name="SVG"))

    def clone(self):
        return SvgIconEngine(self._data, self._rotation)

    def isNull(self):
        return False

    def paint(self, painter, rect, mode, state):
        painter.save()
        center = QRectF(rect).center()
        painter.translate(center)
        painter.rotate(self._rotation)
        painter.translate(-center)
        self._renderer.render(painter, QRectF(rect))
        painter.restore()

    def pixmap(self, size, mode, state):
        return self.scaledPixmap(size, mode, state, 1.0)

    def scaledPixmap(self, size, mode, state, scale):
        pixmap = QPixmap(ceil(size.width() * scale), ceil(size.height() * scale))
        pixmap.setDevicePixelRatio(scale)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        self.paint(painter, QRectF(0, 0, size.width(), size.height()), mode, state)
        painter.end()
        return pixmap


class IconProvider:
    """GUI-thread service. Qt requests fresh vector renders at each display DPI."""

    SOURCE_COLOR = b"currentColor"
    ICON_CACHE_SIZE = 256


    def __init__(self):
        self._cache: dict[tuple, QIcon] = {}

    def icon(self, name: IconName, color: str, variant: IconVariant = IconVariant.OUTLINE, *, rotation: int = 0) -> QIcon:
        name, variant = IconName(name), IconVariant(variant)
        parsed_color = QColor(color)
        if not parsed_color.isValid():
            raise ValueError(tr('icons.invalid_color').format(color=color))
        normalized = parsed_color.name()
        key = name, normalized, variant, rotation % 360
        if key not in self._cache:
            if len(self._cache) >= IconProvider.ICON_CACHE_SIZE:
                self._cache.clear()
            data = svg_source(name, variant).replace(IconProvider.SOURCE_COLOR, normalized.encode("ascii"))
            self._cache[key] = QIcon(SvgIconEngine(data, rotation))
        return QIcon(self._cache[key])

    def clear(self):
        self._cache.clear()
