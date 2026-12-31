from cdw.i18n import tr
"""Heroicons boundary: semantic names, recoloring, caching and DPI-aware SVGs."""

from enum import StrEnum
from functools import lru_cache
from importlib.resources import files
from math import ceil

from qtpy.QtCore import QByteArray, QRectF, QSize, Qt
from qtpy.QtGui import QColor, QIcon, QIconEngine, QPainter, QPixmap
from qtpy.QtSvg import QSvgRenderer

ASSET_DIRECTORY = "assets/heroicons"
ASSET_CACHE_SIZE = 128


class IconName(StrEnum):
    HOME = "home"
    DATABASE = "circle-stack"
    DATABASE_ADD = "database-add"
    MEMORY = "cpu-chip"
    SCHEDULE = "calendar-days"
    CLOCK = "clock"
    TASKS = "queue-list"
    SETTINGS = "cog-6-tooth"
    PROFILE = "user-circle"
    TERMINAL = "command-line"
    TABLE = "table-cells"
    HASH = "hash"
    PLAY = "play"
    PAUSE = "pause"
    RESUME = "resume"
    STOP = "stop"
    OMIT = "omit"
    REQUIRED = "required"
    ADD = "plus"
    EDIT = "pencil-square"
    DELETE = "trash"
    CLOSE = "x-mark"
    MINIMIZE = "minus"
    MAXIMIZE = "window-maximize"
    RESTORE = "window-restore"
    FOLDER = "folder-open"
    DOCUMENT = "document-text"
    COPY = "copy"
    CUT = "cut"
    PASTE = "paste"
    SELECT_ALL = "select-all"
    CLEAR = "clear"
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
    SEARCH = "search"
    MATCH_CASE = "match-case"
    MATCH_WORD = "match-word"
    MATCH_REGEX = "match-regex"
    FIND_SELECTION = "find-selection"
    FIND_NEXT = "find-next"
    REPLACE = "replace"
    REPLACE_ALL = "replace-all"
    CHEVRON_DOWN = "chevron-down"


class IconVariant(StrEnum):
    OUTLINE = "outline"
    SOLID = "solid"


# Align single-pixel outlines with the default 20px window control icon.
WINDOW_PATHS = {
    IconName.MAXIMIZE: "M5.5 5.5h9v9h-9Z",
    IconName.RESTORE: "M4.5 7.5h8v8h-8ZM7.5 7.5v-3h8v8h-3",
}


# Original CDW paths use the same 24-unit grid as the bundled icons.
WORKSPACE_PATHS = {
    IconName.CLOCK: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 6v6l4 2",
    IconName.COPY: "M8 8h12v13H8zM4 16V3h12v2",
    IconName.CUT: ("M9 7a3 3 0 1 1-6 0 3 3 0 1 1 6 0M9 17a3 3 0 1 1-6 0 3 3 0 1 1 6 0"
                   "M8.5 8.5 21 20M8.5 15.5 21 4"),
    IconName.PASTE: "M8 5H5v16h14V5h-3M8 3h8v4H8zM9 12h6m-6 4h6",
    IconName.SELECT_ALL: "M3 8V3h5m8 0h5v5m0 8v5h-5m-8 0H3v-5M8 8h8v8H8z",
    IconName.CLEAR: "M3 14 14 3l7 7-10 11H9zM8 9l8 7m-5 5h10",
    IconName.HASH: "M10 3 6 21M18 3l-4 18M4 9h17M3 15h17",
    IconName.DATABASE_ADD: ("M2 6a8 3.5 0 1 0 16 0 8 3.5 0 1 0-16 0M2 6v11c0 2 3 3.5 8 3.5"
                            "M2 11.5c0 2 3 3.5 9 3.5M18 6v4M17 13v9m-4.5-4.5h9"),
    IconName.SEARCH: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6",
    IconName.MATCH_CASE: ("M2 18 7 5l5 13M4 13h6M15 10q6-3 6 2v6m0-5q-7-1-7 3 0 4 7 1"),
    IconName.MATCH_WORD: ("M10 8v8m0-4a3 4 0 1 0-6 0 3 4 0 1 0 6 0M14 4v12m0-4a3 4 0 1 0 6 0 3 4 0 1 0-6 0"
                         "M2 18v3h20v-3"),
    IconName.MATCH_REGEX: "M16 3v12M11 6l10 6M11 12l10-6M7 18a1.5 1.5 0 1 1-3 0 1.5 1.5 0 1 1 3 0",
    IconName.FIND_SELECTION: "M4 6h16M4 12h10M4 18h16",
    IconName.FIND_NEXT: "M12 3v18m-7-7 7 7 7-7",
    IconName.REPLACE: ("M10 6H4v12h6m-3-3 3 3-3 3M20 3v6m0-3a3 3 0 1 0-6 0 3 3 0 1 0 6 0"
                       "M14 12v9m0-3a3 3 0 1 0 6 0 3 3 0 1 0-6 0"),
    IconName.REPLACE_ALL: ("M8 6H3v11h5m-3-3 3 3-3 3M11 3h8v5h-8zM15 11h7V6"
                           "M11 14h8v5h-8zM15 22h7v-5"),
    IconName.PAUSE: "M6 4h3v16H6zM15 4h3v16h-3z",
    IconName.RESUME: "M5 4v16M10 4l11 8-11 8z",
    IconName.REQUIRED: "M12 3v18M4.2 7.5l15.6 9M4.2 16.5l15.6-9",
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
    if name in WINDOW_PATHS:
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="none" '
                f'stroke="currentColor" stroke-width="1"><path d="{WINDOW_PATHS[name]}"/></svg>').encode("ascii")
    if name in WORKSPACE_PATHS:
        weight = 1.85 if variant == IconVariant.OUTLINE else 2.4
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
                f'stroke="currentColor" stroke-width="{weight}" stroke-linecap="round" stroke-linejoin="round">'
                f'<path d="{WORKSPACE_PATHS[name]}"/></svg>').encode("ascii")
    return files("cdw").joinpath(ASSET_DIRECTORY, variant.value, f"{name.value}.svg").read_bytes()


class SvgIconEngine(QIconEngine):

    INVALID_SVG = tr('icons.invalid_asset')

    def __init__(self, data: bytes, rotation: int = 0, *, centered=False) -> None:
        super().__init__()
        self._data = data
        self._rotation = rotation
        self._centered = centered
        self._renderer = QSvgRenderer(QByteArray(data))
        if not self._renderer.isValid():
            raise ValueError(SvgIconEngine.INVALID_SVG.format(name="SVG"))
        if centered:
            view = self._renderer.viewBoxF()
            ink = self._renderer.boundsOnElement("")
            offset = view.center() - ink.center()
            self._offset = (offset.x() / view.width(), offset.y() / view.height())

    def clone(self):
        return SvgIconEngine(self._data, self._rotation, centered=self._centered)

    def isNull(self):
        return False

    def paint(self, painter, rect, mode, state):
        painter.save()
        center = QRectF(rect).center()
        painter.translate(center)
        painter.rotate(self._rotation)
        painter.translate(-center)
        if self._centered:
            painter.translate(rect.width() * self._offset[0], rect.height() * self._offset[1])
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

    @staticmethod
    def button_size(name, style, metric="icon"):
        # Keep the close glyph's stroke and footprint identical to the window X.
        extent = style.metric("nav_icon" if name == IconName.CLOSE else metric)
        return QSize(extent, extent)

    def icon(self, name: IconName, color: str, variant: IconVariant = IconVariant.OUTLINE, *,
             rotation: int = 0, centered=False) -> QIcon:
        name, variant = IconName(name), IconVariant(variant)
        parsed_color = QColor(color)
        if not parsed_color.isValid():
            raise ValueError(tr('icons.invalid_color').format(color=color))
        normalized = parsed_color.name()
        key = name, normalized, variant, rotation % 360, centered
        if key not in self._cache:
            if len(self._cache) >= IconProvider.ICON_CACHE_SIZE:
                self._cache.clear()
            data = svg_source(name, variant).replace(IconProvider.SOURCE_COLOR, normalized.encode("ascii"))
            self._cache[key] = QIcon(SvgIconEngine(data, rotation, centered=centered))
        return QIcon(self._cache[key])

    def clear(self):
        self._cache.clear()
