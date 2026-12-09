"""Рабочая область: показ деталей и раскладки, выбор деталей (Shift — несколько),
ось вращения, поворот через меню и клавишей Пробел, сдвиг стрелками, отмена правок."""
from __future__ import annotations

import dataclasses
import math

import numpy as np
from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import (QAction, QActionGroup, QBrush, QColor, QKeySequence, QPainter, QPainterPath, QPen,
                           QPolygonF, QTransform)
from PySide6.QtWidgets import (QGraphicsLineItem, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QGraphicsItem, QGraphicsPathItem, QGraphicsRectItem, QGraphicsScene,
                               QGraphicsSimpleTextItem, QGraphicsView, QInputDialog, QMenu, QStyle,
                               QStyleOptionGraphicsItem)
from scipy.spatial import cKDTree

from ..core.geometry import apply_mat, mat_rotate, mat_translate
from ..core.model import Part, PartGroup
from ..core.numbering import label_spot
from ..nesting.engine import _densify, _in_solid
from ..core.snaps import SheetGeometry, clip_line, guide_line, nearest_chord, nearest_snap
from .i18n import T


def _palette(i: int) -> QColor:
    c = QColor()
    c.setHsv((i * 47) % 360, 110, 235)
    return c


# ----------------------------------------------------- построение путей (один раз на деталь)
def _decimate(poly: np.ndarray, step: float = 0.25) -> np.ndarray:
    """Для показа: убираем лишние точки (шаг не менее step мм) — на экране разницы не видно, рисуется быстрее."""
    if len(poly) < 40:
        return poly
    d = np.hypot(*np.diff(np.vstack([poly, poly[:1]]), axis=0).T)
    cs = np.concatenate([[0.0], np.cumsum(d)])[:-1]
    idx = np.unique(np.searchsorted(cs, np.arange(0.0, cs[-1], step)))
    return poly[idx] if len(idx) >= 3 else poly


def _poly_path(path: QPainterPath, pts, closed=True):
    poly = QPolygonF([QPointF(float(x), -float(y)) for x, y in pts])
    path.addPolygon(poly)
    if closed:
        path.closeSubpath()


_QCACHE: dict = {}
_DCACHE: dict = {}


def part_paths(part: Part):
    """(контур с отверстиями, гравировка) в координатах детали, Y перевёрнут для сцены. Кэшируется."""
    cached = _QCACHE.get(id(part))       # не храним Qt-объекты в самой детали: её нужно уметь передавать в процессы
    if cached is not None and cached[0] is part:
        return cached[1:]
    outline = QPainterPath()
    outline.setFillRule(Qt.OddEvenFill)
    for lp in [part.outer] + list(part.holes):
        _poly_path(outline, _decimate(lp.polygon))
    extras = QPainterPath()
    for segs, closed in part.extras:
        pts = []
        for s in segs:
            f = s.flatten(0.15)
            pts.extend(f if not pts else f[1:])
        if len(pts) >= 2:
            sub = QPainterPath()
            _poly_path(sub, _decimate(np.array(pts), 0.2), closed)
            extras.addPath(sub)
    _QCACHE[id(part)] = (part, outline, extras)
    return outline, extras


def scene_transform(m: np.ndarray) -> QTransform:
    """Матрица детали (Y вверх) -> преобразование для путей с перевёрнутым Y."""
    return QTransform(m[0, 0], -m[1, 0], -m[0, 1], m[1, 1], m[0, 2], -m[1, 2])


def _dense_local(part: Part) -> np.ndarray:
    c = _DCACHE.get(id(part))
    if c is None or c[0] is not part:
        c = (part, np.vstack([_densify(lp.polygon, 0.7) for lp in [part.outer] + list(part.holes)]))
        _DCACHE[id(part)] = c
    return c[1]


class PartItem(QGraphicsPathItem):
    def __init__(self, part: Part, group_index: int, path: QPainterPath):
        super().__init__(path)
        self.part = part
        self.group_index = group_index
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setAcceptHoverEvents(True)
        self.setToolTip(f"{part.name}\n{part.width:.2f} × {part.height:.2f} мм\n"
                        f"Площадь: {part.area:,.1f} мм²".replace(",", " "))


class SheetItem(QGraphicsPathItem):
    """Деталь на листе: выбирается, подсвечивается рамкой выбора."""

    def __init__(self, idx: int, placed, path: QPainterPath):
        super().__init__(path)
        self.idx = idx
        self.placed = placed
        self.group_index = placed.group_index
        self.extras_item: QGraphicsPathItem | None = None
        self.label: QGraphicsSimpleTextItem | None = None
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)

    def paint(self, painter, option, widget=None):
        opt = QStyleOptionGraphicsItem(option)
        opt.state &= ~QStyle.State_Selected
        super().paint(painter, opt, widget)
        if self.isSelected():
            pen = QPen(QColor(20, 110, 255))
            pen.setCosmetic(True)
            pen.setWidthF(3.0)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(self.path())


class Canvas(QGraphicsView):
    group_clicked = Signal(int)
    edited = Signal(str)
    info = Signal(str)
    changed = Signal(str)             # раскладка изменена вручную
    renest_requested = Signal()
    guides_changed = Signal()
    guide_picked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorUnderMouse)
        self.setBackgroundBrush(QBrush(QColor(250, 250, 250)))
        self.setViewportUpdateMode(QGraphicsView.SmartViewportUpdate)
        self.setFocusPolicy(Qt.StrongFocus)
        self._groups: list[PartGroup] = []
        self._labels_on = True
        self._labels: list[QGraphicsSimpleTextItem] = []
        self._items: list[QGraphicsPathItem] = []
        # правка раскладки
        self._sheet = None
        self._need = 5.0
        self._sitems: list[SheetItem] = []
        self._undo: list = []
        self._bad: set[int] = set()
        self.pivot_mode = "each"          # each / selection / corner / point
        self.pivot_point = None           # (x, y) мм, если mode == point
        self._pick_pivot = False
        self._marker: QGraphicsPathItem | None = None
        self._pan_last = None
        self.snap_step = 0.0
        self._gitems: list = []
        self._gdrag = None
        self._pick_guide = False
        self._geo = None
        self._pick_items: list = []
        self.viewport().setMouseTracking(True)
        self._guard = False
        self._drag = None
        self._scene.selectionChanged.connect(self._on_selection)

    # ------------------------------------------------------------ показ деталей
    def show_groups(self, groups: list[PartGroup]):
        self._groups = groups
        self._sheet = None
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self._reset_scene()
        for gi, g in enumerate(groups):
            for part in g.parts:
                outline, extras = part_paths(part)
                item = PartItem(part, gi, outline)
                if not extras.isEmpty():
                    ch = QGraphicsPathItem(extras, item)
                    self._style_extras(ch)
                self._scene.addItem(item)
                self._items.append(item)
                b = part.bbox
                self._add_label(str(getattr(g, 'number', 0) or gi + 1), (b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
        self.refresh_styles()
        self.fit_all()

    def _reset_scene(self):
        self._scene.clear()
        self._labels.clear()
        self._items.clear()
        self._sitems = []
        self._undo = []
        self._bad = set()
        self._marker = None
        self._drag = None
        self._gitems = []
        self._gdrag = None
        self._pick_items = []
        self._pick_guide = False

    @staticmethod
    def _style_extras(ch: QGraphicsPathItem):
        pen = QPen(QColor(60, 60, 60, 210))
        pen.setCosmetic(True)
        pen.setWidthF(0.8)
        ch.setPen(pen)
        ch.setBrush(Qt.NoBrush)
        ch.setAcceptedMouseButtons(Qt.NoButton)

    def _add_label(self, text, x, y):
        lab = QGraphicsSimpleTextItem(text)
        lab.setFlag(QGraphicsItem.ItemIgnoresTransformations, True)
        lab.setPos(x, -y)
        lab.setVisible(self._labels_on)
        lab.setAcceptedMouseButtons(Qt.NoButton)
        self._scene.addItem(lab)
        self._labels.append(lab)
        return lab

    def set_theme_colors(self, rgb: tuple):
        self.setBackgroundBrush(QBrush(QColor(*rgb)))

    # ------------------------------------------------------------ показ листа
    def show_sheet(self, sheet, need: float = 5.0):
        self._groups = []
        self._reset_scene()
        self._sheet = sheet
        self._need = need
        self.setDragMode(QGraphicsView.RubberBandDrag)      # выбор рамкой; двигать лист — средней кнопкой
        sheet_rect = QGraphicsRectItem(0, -sheet.height, sheet.width, sheet.height)
        pen = QPen(QColor(30, 30, 30))
        pen.setCosmetic(True)
        pen.setWidthF(2.0)
        sheet_rect.setPen(pen)
        sheet_rect.setBrush(QBrush(QColor(255, 255, 255)))
        sheet_rect.setZValue(-2)
        sheet_rect.setAcceptedMouseButtons(Qt.NoButton)
        self._scene.addItem(sheet_rect)
        m = sheet.margin
        if m > 0:
            inner = QGraphicsRectItem(m, -(sheet.height - m), sheet.width - 2 * m, sheet.height - 2 * m)
            ip = QPen(QColor(150, 150, 150))
            ip.setCosmetic(True)
            ip.setStyle(Qt.DashLine)
            inner.setPen(ip)
            inner.setBrush(Qt.NoBrush)
            inner.setZValue(-1)
            inner.setAcceptedMouseButtons(Qt.NoButton)
            self._scene.addItem(inner)
        self._build_items()
        self._build_guides()
        self.fit_all()
        self.info.emit("Правка: щелчок или рамка — выбрать, Shift+щелчок — добавить, перетаскивание — переместить, "
                       "стрелки — сдвиг на шаг, Пробел — повернуть, правая кнопка — все остальные действия.")

    def _build_items(self):
        """Создаёт графику деталей листа заново (после копирования, удаления, отмены)."""
        for it in self._sitems:
            if it.label is not None:
                self._scene.removeItem(it.label)
                if it.label in self._labels:
                    self._labels.remove(it.label)
            self._scene.removeItem(it)
        self._items = [i for i in self._items if i not in self._sitems]
        self._sitems = []
        self._bad = set()
        for k, p in enumerate(self._sheet.placed):
            outline, extras = part_paths(p.part)
            tr = scene_transform(p.matrix)
            item = SheetItem(k, p, tr.map(outline))
            item.setBrush(QBrush(_palette(p.group_index)))
            if not extras.isEmpty():
                ch = QGraphicsPathItem(tr.map(extras), item)
                self._style_extras(ch)
                item.extras_item = ch
            self._scene.addItem(item)
            self._items.append(item)
            self._sitems.append(item)
            item.label = self._add_label("", 0, 0)
            self._place_label(item)
            self._style_item(item)

    def _label_pos(self, p):
        x, y, _h = label_spot(p.part)
        v = p.matrix @ np.array([x, y, 1.0])
        return float(v[0]), float(v[1])

    def _place_label(self, it: SheetItem):
        p = it.placed
        x, y = self._label_pos(p)
        it.label.setPos(x, -y)
        n = getattr(p.group, "number", 0) or (p.group_index + 1)
        tag = ("·З" if p.frozen else "") + ("·Б" if p.lock_rot else "") + ("·Г%d" % p.gid if p.gid else "")
        it.label.setText(f"{n}{tag}")
        it.setToolTip(f"Номер {n}: {p.group.name}\n{p.part.width:.1f} × {p.part.height:.1f} мм\n"
                      f"Угол {p.angle:.1f}°{', отражена' if p.flip else ''}"
                      f"{chr(10) + 'ЗАМОРОЖЕНА: остаётся на месте при перераскладке' if p.frozen else ''}"
                      f"{chr(10) + 'Вращение заблокировано (Б)' if p.lock_rot else ''}"
                      f"{chr(10) + 'Группа %d' % p.gid if p.gid else ''}")

    def _style_item(self, it: SheetItem):
        p = it.placed
        bad = it.idx in self._bad
        if bad:
            pen = QPen(QColor(230, 30, 30))
            pen.setWidthF(2.6)
        elif p.frozen:
            pen = QPen(QColor(40, 90, 230))
            pen.setWidthF(2.4)
            pen.setStyle(Qt.DashLine)
        elif p.lock_rot:
            pen = QPen(QColor(235, 130, 20))
            pen.setWidthF(2.0)
        else:
            pen = QPen(QColor(40, 40, 40))
            pen.setWidthF(1.2)
        pen.setCosmetic(True)
        it.setPen(pen)

    # ------------------------------------------------------------ стили
    def refresh_styles(self):
        if not self._groups:
            return
        for it in self._items:
            g = self._groups[it.group_index]
            pen = QPen(QColor(40, 40, 40) if g.enabled else QColor(150, 150, 150))
            pen.setCosmetic(True)
            pen.setWidthF(1.2)
            if not g.enabled:
                pen.setStyle(Qt.DashLine)
            it.setPen(pen)
            col = _palette(it.group_index) if g.enabled else QColor(225, 225, 225)
            it.setBrush(QBrush(col))

    def set_labels_visible(self, on: bool):
        self._labels_on = on
        for lab in self._labels:
            lab.setVisible(on)

    def select_group(self, gi: int):
        if not self._groups:
            return
        self._scene.blockSignals(True)
        for it in self._items:
            it.setSelected(it.group_index == gi)
        self._scene.blockSignals(False)
        self.viewport().update()

    def _on_selection(self):
        if self._sheet is not None:
            n = len(self.selected_indices())
            self.info.emit(f"Выбрано деталей: {n}. Пробел — повернуть на 90°, правая кнопка — меню оси вращения."
                           if n else "Ничего не выбрано.")
            return
        sel = self._scene.selectedItems()
        if sel and isinstance(sel[0], PartItem):
            self.group_clicked.emit(sel[0].group_index)

    def fit_all(self):
        rect = self._scene.itemsBoundingRect()
        if rect.isNull():
            return
        m = max(rect.width(), rect.height()) * 0.05 + 5
        self._scene.setSceneRect(rect.adjusted(-m * 20, -m * 20, m * 20, m * 20))
        self.fitInView(rect.adjusted(-m, -m, m, m), Qt.KeepAspectRatio)

    def wheelEvent(self, e):
        factor = 1.2 if e.angleDelta().y() > 0 else 1 / 1.2
        self.scale(factor, factor)

    # ------------------------------------------------------------ правка раскладки
    def has_sheet(self) -> bool:
        return self._sheet is not None

    def selected_indices(self) -> list[int]:
        return sorted(it.idx for it in self._sitems if it.isSelected())

    def select_all(self):
        for it in self._sitems:
            it.setSelected(True)

    def clear_selection(self):
        self._scene.clearSelection()

    def set_snap(self, step: float):
        self.snap_step = max(0.0, float(step))
        self.viewport().update()

    # --- отмена: снимок всего листа
    def _snap(self):
        return [dataclasses.replace(p, matrix=p.matrix.copy()) for p in self._sheet.placed]

    def _push_undo(self):
        self._undo.append(self._snap())
        del self._undo[:-40]

    def undo(self):
        if not self._undo or self._sheet is None:
            return
        self._sheet.placed[:] = self._undo.pop()
        self._rebuild()
        self.changed.emit("Правка отменена.")

    def _rebuild(self, select: list | None = None):
        self._scene.blockSignals(True)
        self._build_items()
        self._scene.blockSignals(False)
        self._recheck(set(range(len(self._sitems))))
        for i in select or []:
            if i < len(self._sitems):
                self._sitems[i].setSelected(True)

    def _refresh_item(self, i: int):
        it = self._sitems[i]
        p = it.placed
        outline, extras = part_paths(p.part)
        tr = scene_transform(p.matrix)
        it.setPath(tr.map(outline))
        if it.extras_item is not None:
            it.extras_item.setPath(tr.map(extras))
        self._place_label(it)

    def _new_bbox(self, p) -> tuple:
        poly = apply_mat(p.matrix, p.part.outer.polygon)
        mn, mx = poly.min(axis=0), poly.max(axis=0)
        return (float(mn[0]), float(mn[1]), float(mx[0]), float(mx[1]))

    @staticmethod
    def _sync_angle(p):
        """Угол и отражение выводятся из матрицы: так они всегда совпадают с тем, что нарисовано."""
        L = p.matrix[:2, :2]
        p.flip = float(np.linalg.det(L)) < 0
        if p.flip:
            p.angle = math.degrees(math.atan2(-L[1, 0], -L[0, 0])) % 360.0
        else:
            p.angle = math.degrees(math.atan2(L[1, 0], L[0, 0])) % 360.0

    def _free_ids(self, ids) -> list[int]:
        free = [i for i in ids if not self._sheet.placed[i].frozen]
        if len(free) < len(ids):
            self.edited.emit("Замороженные детали не меняются (снимите заморозку в меню).")
        return free

    def _report(self, what: str, n: int):
        bad = len(self._bad)
        msg = f"{what}: деталей {n}."
        msg += f" Внимание: конфликтов с соседями или краем листа — {bad} (красные)." if bad else " Конфликтов нет."
        self.changed.emit(msg)

    def _apply(self, ids, mats: dict, what: str, autolock: bool = False):
        ids = self._free_ids(ids)
        if not ids:
            return
        self._push_undo()
        for i in ids:
            p = self._sheet.placed[i]
            p.matrix = mats[i] @ p.matrix
            self._sync_angle(p)
            p.bbox = self._new_bbox(p)
            if autolock:
                p.lock_rot = True      # развёрнутую вручную деталь при перераскладке не вращаем
            self._refresh_item(i)
        self._recheck(set(ids))
        self._report(what, len(ids))

    # --- ось вращения
    def _pivot_for(self, ids, i):
        pl = self._sheet.placed
        if self.pivot_mode == "each":
            gid = pl[i].gid
            mem = [k for k in ids if gid and pl[k].gid == gid] or [i]
            bb = np.array([pl[k].bbox for k in mem])
            return ((bb[:, 0].min() + bb[:, 2].max()) / 2, (bb[:, 1].min() + bb[:, 3].max()) / 2)
        sel = np.array([pl[k].bbox for k in ids])
        if self.pivot_mode == "selection":
            return ((sel[:, 0].min() + sel[:, 2].max()) / 2, (sel[:, 1].min() + sel[:, 3].max()) / 2)
        if self.pivot_mode == "corner":
            return (float(sel[:, 0].min()), float(sel[:, 1].min()))
        return self.pivot_point or (self._sheet.width / 2, self._sheet.height / 2)

    def _about_pivot(self, ids, linear: np.ndarray) -> dict:
        mats = {}
        for i in ids:
            px, py = self._pivot_for(ids, i)
            mats[i] = mat_translate(px, py) @ linear @ mat_translate(-px, -py)
        return mats

    def _need_sel(self) -> list[int]:
        ids = self.selected_indices()
        if not ids:
            self.edited.emit("Сначала выберите детали (щелчок, Shift+щелчок или рамка).")
        return ids

    def rotate_selected(self, deg: float):
        if self._sheet is None:
            return
        ids = self._free_ids(self._need_sel())
        if ids:
            self._apply(ids, self._about_pivot(ids, mat_rotate(math.radians(deg))), f"Поворот на {deg:g}°", True)

    def mirror_selected(self, axis: str):
        """axis 'x' — отражение лево↔право (относительно вертикальной оси), 'y' — верх↔низ."""
        if self._sheet is None:
            return
        ids = self._free_ids(self._need_sel())
        if ids:
            lin = np.diag([-1.0, 1.0, 1.0]) if axis == "x" else np.diag([1.0, -1.0, 1.0])
            self._apply(ids, self._about_pivot(ids, lin), "Отражение по " + ("X" if axis == "x" else "Y"), True)

    def move_selected(self, dx: float, dy: float):
        if self._sheet is None:
            return
        ids = self._free_ids(self._need_sel())
        if ids:
            m = mat_translate(dx, dy)
            self._apply(ids, {i: m for i in ids}, f"Сдвиг на {dx:g}; {dy:g} мм")

    def copy_selected(self):
        ids = self._need_sel()
        if not ids or self._sheet is None:
            return
        sh = self._sheet
        self._push_undo()
        bb = np.array([sh.placed[i].bbox for i in ids])
        w, h = bb[:, 2].max() - bb[:, 0].min(), bb[:, 3].max() - bb[:, 1].min()
        gap = max(self._need, self.snap_step)
        ox, oy = w + gap, 0.0
        if bb[:, 2].max() + ox > sh.width - sh.margin:
            ox, oy = 0.0, h + gap
        if self.snap_step > 0:
            ox = math.ceil(ox / self.snap_step) * self.snap_step
            oy = math.ceil(oy / self.snap_step) * self.snap_step
        top = max([p.gid for p in sh.placed] + [0])
        gmap: dict = {}
        first = len(sh.placed)
        for i in ids:
            p = sh.placed[i]
            if p.gid and p.gid not in gmap:
                top += 1
                gmap[p.gid] = top
            q = dataclasses.replace(p, matrix=mat_translate(ox, oy) @ p.matrix, frozen=False,
                                    gid=gmap.get(p.gid, 0))
            q.bbox = self._new_bbox(q)
            sh.placed.append(q)
        self._rebuild(list(range(first, len(sh.placed))))
        self._report("Копия", len(ids))

    def delete_selected(self):
        ids = self._free_ids(self._need_sel())
        if not ids or self._sheet is None:
            return
        self._push_undo()
        dead = set(ids)
        self._sheet.placed[:] = [p for k, p in enumerate(self._sheet.placed) if k not in dead]
        self._rebuild()
        self._report("Удалено", len(ids))

    def group_selected(self, on: bool = True):
        ids = self._need_sel()
        if not ids:
            return
        self._push_undo()
        pl = self._sheet.placed
        new = max([p.gid for p in pl] + [0]) + 1
        for i in ids:
            pl[i].gid = new if (on and len(ids) > 1) else 0
        for i in ids:
            self._place_label(self._sitems[i])
        self.changed.emit(("Сгруппировано" if on and len(ids) > 1 else "Группа разбита") + f": деталей {len(ids)}.")

    def set_frozen(self, on: bool):
        ids = self._need_sel()
        if not ids:
            return
        self._push_undo()
        for i in ids:
            self._sheet.placed[i].frozen = on
            self._place_label(self._sitems[i])
            self._style_item(self._sitems[i])
        self.changed.emit(("Заморожено" if on else "Разморожено") + f": деталей {len(ids)}. "
                          + ("При перераскладке они останутся на месте." if on else ""))

    def set_lock_rot(self, on: bool):
        ids = self._need_sel()
        if not ids:
            return
        self._push_undo()
        for i in ids:
            self._sheet.placed[i].lock_rot = on
            self._place_label(self._sitems[i])
            self._style_item(self._sitems[i])
        self.changed.emit(("Вращение заблокировано" if on else "Вращение разрешено") + f": деталей {len(ids)}.")

    # --- проверка конфликтов
    def _world_pts(self, i):
        p = self._sheet.placed[i]
        return apply_mat(p.matrix, _dense_local(p.part))

    def _loops_world(self, i):
        p = self._sheet.placed[i]
        return [apply_mat(p.matrix, lp.polygon) for lp in [p.part.outer] + list(p.part.holes)]

    def _conflicts_of(self, i) -> bool:
        sh = self._sheet
        a = sh.placed[i]
        bb = a.bbox
        eps = 0.01
        if (bb[0] < sh.margin - eps or bb[1] < sh.margin - eps or
                bb[2] > sh.width - sh.margin + eps or bb[3] > sh.height - sh.margin + eps):
            return True
        need = self._need
        pts_a = None
        la = None
        for j, b in enumerate(sh.placed):
            if j == i:
                continue
            c = b.bbox
            if c[0] > bb[2] + need or c[2] < bb[0] - need or c[1] > bb[3] + need or c[3] < bb[1] - need:
                continue
            if pts_a is None:
                pts_a = self._world_pts(i)
                la = self._loops_world(i)
            d, _ = cKDTree(self._world_pts(j)).query(pts_a)
            if float(d.min()) < need - 0.2:
                return True
            lb = self._loops_world(j)
            if _in_solid(la[0][0], lb) or _in_solid(lb[0][0], la):
                return True
        return False

    def _recheck(self, moved: set):
        n = len(self._sitems)
        todo = {i for i in (set(moved) | set(self._bad)) if i < n}
        # соседи подвинутых тоже могли перестать/начать мешать
        for i in list(todo):
            bb = self._sheet.placed[i].bbox
            for j, b in enumerate(self._sheet.placed):
                c = b.bbox
                if not (c[0] > bb[2] + 60 or c[2] < bb[0] - 60 or c[1] > bb[3] + 60 or c[3] < bb[1] - 60):
                    todo.add(j)
        for i in todo:
            (self._bad.add if self._conflicts_of(i) else self._bad.discard)(i)
        for i in todo:
            self._style_item(self._sitems[i])

    # --- маркер оси
    def _update_marker(self):
        if self._marker is not None:
            self._scene.removeItem(self._marker)
            self._marker = None
        if self.pivot_mode == "point" and self.pivot_point is not None and self._sheet is not None:
            path = QPainterPath()
            path.moveTo(-9, 0)
            path.lineTo(9, 0)
            path.moveTo(0, -9)
            path.lineTo(0, 9)
            path.addEllipse(QPointF(0, 0), 5, 5)
            mk = QGraphicsPathItem(path)
            pen = QPen(QColor(230, 30, 30))
            pen.setWidthF(2.0)
            mk.setPen(pen)
            mk.setFlag(QGraphicsItem.ItemIgnoresTransformations, True)
            mk.setPos(self.pivot_point[0], -self.pivot_point[1])
            mk.setZValue(50)
            mk.setAcceptedMouseButtons(Qt.NoButton)
            self._scene.addItem(mk)
            self._marker = mk

    def set_pivot_mode(self, mode: str):
        self.pivot_mode = mode
        if mode == "point":
            self._pick_pivot = True
            self.edited.emit("Ось вращения: щёлкните по листу, куда её поставить (Esc — отмена).")
            self.viewport().setCursor(Qt.CrossCursor)
        else:
            self._pick_pivot = False
            self.viewport().unsetCursor()
            names = {"each": "центр каждой детали (группы — общий центр)", "selection": "центр выделения",
                     "corner": "левый нижний угол выделения"}
            self.edited.emit(f"Ось вращения: {names[mode]}.")
        self._update_marker()

    # --- сетка привязки
    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        st = self.snap_step
        sh = self._sheet
        if sh is None or st <= 0:
            return
        sc = self.transform().m11()
        for k in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000):
            if st * k * sc >= 9:                  # точки не чаще, чем раз в 9 экранных пикселей
                st *= k
                break
        else:
            return
        x0 = max(0.0, rect.left())
        x1 = min(sh.width, rect.right())
        y0 = max(0.0, -rect.bottom())
        y1 = min(sh.height, -rect.top())
        if x1 <= x0 or y1 <= y0:
            return
        xs = np.arange(math.ceil(x0 / st) * st, x1 + 1e-9, st)
        ys = np.arange(math.ceil(y0 / st) * st, y1 + 1e-9, st)
        if len(xs) * len(ys) > 150000:
            return
        pen = QPen(QColor(95, 110, 150, 110))
        pen.setCosmetic(True)
        pen.setWidthF(1.6)
        painter.setPen(pen)
        poly = QPolygonF([QPointF(float(x), -float(y)) for x in xs for y in ys])
        painter.drawPoints(poly)

    # --- выбор и перетаскивание
    def _on_selection(self):
        if self._guard:
            return
        if self._sheet is not None:
            sel = [it for it in self._sitems if it.isSelected()]
            gids = {it.placed.gid for it in sel if it.placed.gid}
            extra = [it for it in self._sitems if it.placed.gid in gids and not it.isSelected()]
            if extra:
                self._guard = True
                for it in extra:
                    it.setSelected(True)
                self._guard = False
            n = len(self.selected_indices())
            self.info.emit(f"Выбрано деталей: {n}. Правая кнопка — меню: повернуть, отразить, сдвинуть, копировать, "
                           f"удалить, группа, заморозка." if n else "Ничего не выбрано.")
            return
        sel = self._scene.selectedItems()
        if sel and isinstance(sel[0], PartItem):
            self.group_clicked.emit(sel[0].group_index)

    def _sheet_item_at(self, pos):
        it = self.itemAt(pos)
        while it is not None and not isinstance(it, SheetItem):
            it = it.parentItem()
        return it

    def _toggle_with_group(self, it: SheetItem):
        gid = it.placed.gid
        members = [x for x in self._sitems if (gid and x.placed.gid == gid) or x is it]
        new = not it.isSelected()
        self._guard = True
        for x in members:
            x.setSelected(new)
        self._guard = False
        self._on_selection()

    def _snap_delta(self, ids, dx, dy):
        bb = np.array([self._sheet.placed[i].bbox for i in ids])
        x0, y0, x1, y1 = bb[:, 0].min(), bb[:, 1].min(), bb[:, 2].max(), bb[:, 3].max()
        tol = 8.0 / max(self.transform().m11(), 1e-9)          # 8 экранных пикселей
        gx = gy = None
        for g in getattr(self._sheet, "guides", []):  # вспомогательные линии сильнее сетки
            orient = g[0]
            if orient not in ("v", "h"):
                continue
            pos = g[1]
            if orient == "v":
                for e in (x0 + dx, x1 + dx):
                    if abs(e - pos) < tol and (gx is None or abs(e - pos) < abs(gx[0])):
                        gx = (pos - e, )
            else:
                for e in (y0 + dy, y1 + dy):
                    if abs(e - pos) < tol and (gy is None or abs(e - pos) < abs(gy[0])):
                        gy = (pos - e, )
        st = self.snap_step
        if gx is not None:
            dx += gx[0]
        elif st > 0:
            dx = round((x0 + dx) / st) * st - x0
        if gy is not None:
            dy += gy[0]
        elif st > 0:
            dy = round((y0 + dy) / st) * st - y0
        return dx, dy

    def _end_drag(self, apply: bool):
        d = self._drag
        self._drag = None
        if not d:
            return
        for i, (lx, ly) in d["labels"].items():
            self._sitems[i].setPos(0, 0)
            self._sitems[i].label.setPos(lx, ly)
        if apply and d["moved"]:
            m = mat_translate(d["dx"], d["dy"])
            self._apply(d["ids"], {i: m for i in d["ids"]}, f"Перемещено на {d['dx']:.1f}; {d['dy']:.1f} мм")

    # --- вспомогательные линии (как в БАЗИС-Мебельщик): вертикальные и горизонтальные, двигаются мышью,
    # правка положения числом, детали при перетаскивании прилипают к ним краями
    def _guide_list(self) -> list:
        if self._sheet is None:
            return []
        if not hasattr(self._sheet, "guides"):
            self._sheet.guides = []
        return self._sheet.guides

    def _build_guides(self):
        self._gitems = []
        for g in self._guide_list():
            self._make_guide_item(g)

    def _make_guide_item(self, g):
        sh = self._sheet
        line = QGraphicsLineItem()
        pen = QPen(QColor(0, 150, 210))
        pen.setCosmetic(True)
        pen.setWidthF(1.4)
        pen.setStyle(Qt.DashDotLine)
        line.setPen(pen)
        line.setZValue(40)
        line.setAcceptedMouseButtons(Qt.NoButton)
        lab = QGraphicsSimpleTextItem()
        lab.setBrush(QBrush(QColor(0, 120, 175)))
        lab.setFlag(QGraphicsItem.ItemIgnoresTransformations, True)
        lab.setZValue(41)
        lab.setAcceptedMouseButtons(Qt.NoButton)
        self._scene.addItem(line)
        self._scene.addItem(lab)
        self._gitems.append((g, line, lab))
        self._update_guide_item(g, line, lab)

    def _update_guide_item(self, g, line, lab):
        sh = self._sheet
        p, d = guide_line(g)
        seg = clip_line(p, d, (-40.0, -40.0, sh.width + 40.0, sh.height + 40.0))
        if seg is None:
            line.setVisible(False)
            lab.setVisible(False)
            return
        line.setVisible(True)
        lab.setVisible(True)
        a, b = seg
        line.setLine(a[0], -a[1], b[0], -b[1])
        if g[0] == "v":
            lab.setPos(g[1] + 3, -sh.height - 40)
            lab.setText(f"X = {g[1]:.1f}")
        elif g[0] == "h":
            lab.setPos(sh.width + 3, -g[1] - 14)
            lab.setText(f"Y = {g[1]:.1f}")
        else:
            lab.setPos(b[0] + 3, -b[1] - 14)
            lab.setText(f"∠ {g[3] % 180.0:.1f}°  ({g[1]:.0f}; {g[2]:.0f})")

    def add_guide(self, orient: str, pos: float | None = None):
        if self._sheet is None:
            return
        if pos is None:
            pos = (self._sheet.width if orient == "v" else self._sheet.height) / 2
        g = [orient, float(pos)]
        self._guide_list().append(g)
        self._make_guide_item(g)
        self.edited.emit(f"Вспомогательная линия: {'X' if orient == 'v' else 'Y'} = {pos:.1f} мм. "
                         "Тяните мышью, двойной щелчок — ввести число, правая кнопка — удалить.")
        self.guides_changed.emit()

    def clear_guides(self):
        if self._sheet is None:
            return
        for g, line, lab in self._gitems:
            self._scene.removeItem(line)
            self._scene.removeItem(lab)
        self._gitems = []
        self._guide_list().clear()
        self.guides_changed.emit()

    def remove_guide(self, g):
        for k, (gg, line, lab) in enumerate(self._gitems):
            if gg is g:
                self._scene.removeItem(line)
                self._scene.removeItem(lab)
                del self._gitems[k]
                break
        gl = self._guide_list()
        if g in gl:
            gl.remove(g)
        self.guides_changed.emit()

    def begin_guide_pick(self):
        """Режим «создать вспомогательную линию по линии»: щёлкните по линии детали или листа — линия пройдёт под тем
        же углом через выбранную точку привязки (угол, узел, центр, пересечение, центр отверстия, сетка)."""
        if self._sheet is None:
            return
        self._geo = SheetGeometry(self._sheet)
        self._pick_guide = True
        self._pick_pivot = False
        self.viewport().setCursor(Qt.CrossCursor)
        self.edited.emit(T("Вспомогательная линия: наведите на линию детали и щёлкните. Привязки: угол, узел, "
                           "центр линии, центр детали и отверстия, пересечения, сетка. Esc — отмена."))

    def _end_pick(self):
        self._pick_guide = False
        for it in self._pick_items:
            if it.scene() is not None:
                self._scene.removeItem(it)
        self._pick_items = []
        self.viewport().unsetCursor()

    def _pick_hover(self, view_pos):
        sp = self.mapToScene(view_pos)
        pt = np.array([sp.x(), -sp.y()])
        r = 12.0 / max(self.transform().m11(), 1e-9)
        snap = nearest_snap(self._geo, pt, r, self._guide_list(), self.snap_step)
        ch = nearest_chord(self._geo, pt, r)
        for it in self._pick_items:
            self._scene.removeItem(it)
        self._pick_items = []
        if ch is not None:
            _d, proj, ang = ch
            q = QPainterPath()
            a = math.radians(ang)
            hl = 25.0 / max(self.transform().m11(), 1e-9)
            q.moveTo(proj[0] - math.cos(a) * hl, -(proj[1] - math.sin(a) * hl))
            q.lineTo(proj[0] + math.cos(a) * hl, -(proj[1] + math.sin(a) * hl))
            li = QGraphicsPathItem(q)
            pen = QPen(QColor(0, 150, 210))
            pen.setCosmetic(True)
            pen.setWidthF(3.0)
            li.setPen(pen)
            li.setZValue(60)
            self._scene.addItem(li)
            self._pick_items.append(li)
        if snap is not None:
            mk = QPainterPath()
            mk.addRect(-6, -6, 12, 12)
            it = QGraphicsPathItem(mk)
            pen = QPen(QColor(230, 30, 30))
            pen.setCosmetic(True)
            pen.setWidthF(2.0)
            it.setPen(pen)
            it.setFlag(QGraphicsItem.ItemIgnoresTransformations, True)
            it.setPos(float(snap[0][0]), -float(snap[0][1]))
            it.setZValue(61)
            self._scene.addItem(it)
            self._pick_items.append(it)
            self.edited.emit(f"{T('Привязка')}: {T(snap[1])}  ({snap[0][0]:.1f}; {snap[0][1]:.1f})")
        return snap, ch

    def _pick_click(self, view_pos):
        snap, ch = self._pick_hover(view_pos)
        if ch is None:
            self.edited.emit(T("Щёлкните по линии детали или листа — по ней берётся угол."))
            return
        _d, proj, ang = ch
        pt = snap[0] if snap is not None else proj
        g = ["l", float(pt[0]), float(pt[1]), float(ang)]
        self._end_pick()
        self._guide_list().append(g)
        self._make_guide_item(g)
        self.edited.emit(f"{T('Вспомогательная линия')}: ∠ {ang:.1f}°, {T('точка')} {pt[0]:.1f}; {pt[1]:.1f}")
        self.guides_changed.emit()

    def _guide_at(self, view_pos):
        if self._sheet is None or not self._gitems:
            return None
        sp = self.mapToScene(view_pos)
        sc = max(self.transform().m11(), 1e-9)
        q = np.array([sp.x(), -sp.y()])
        for g, _l, _t in self._gitems:
            p, d = guide_line(g)
            dist = abs((q[0] - p[0]) * d[1] - (q[1] - p[1]) * d[0])     # расстояние до прямой
            if dist * sc <= 6:
                return g
        return None

    def _drag_guide_to(self, g, q):
        """Двигает линию параллельно себе так, чтобы она прошла через точку q (с привязкой)."""
        if g[0] == "v":
            v = q[0]
        elif g[0] == "h":
            v = q[1]
        else:
            p, d = guide_line(g)
            n = np.array([-d[1], d[0]])
            sn = nearest_snap(self._geo_now(), q, 10.0 / max(self.transform().m11(), 1e-9),
                              [x for x in self._guide_list() if x is not g], self.snap_step) if self._sheet else None
            if sn is not None:
                q = sn[0]
            np_ = p + n * float((q - p) @ n)
            g[1], g[2] = float(np_[0]), float(np_[1])
            for gg, line, lab in self._gitems:
                if gg is g:
                    self._update_guide_item(g, line, lab)
            return
        if self.snap_step > 0:
            v = round(v / self.snap_step) * self.snap_step
        self._set_guide_pos(g, v)

    def _geo_now(self):
        if self._geo is None:
            self._geo = SheetGeometry(self._sheet)
        return self._geo

    def _set_guide_pos(self, g, pos: float):
        g[1] = float(pos)
        for gg, line, lab in self._gitems:
            if gg is g:
                self._update_guide_item(g, line, lab)

    def ask_guide_pos(self, g):
        if g[0] == "l":
            dlg = QDialog(self)
            dlg.setWindowTitle(T("Вспомогательная линия"))
            form = QFormLayout(dlg)
            sp = []
            for label, val, lo, hi in (("Точка X, мм", g[1], -100000, 100000), ("Точка Y, мм", g[2], -100000, 100000),
                                       ("Угол, градусов", g[3] % 180.0, -360, 360)):
                w = QDoubleSpinBox()
                w.setRange(lo, hi)
                w.setDecimals(2)
                w.setValue(val)
                form.addRow(T(label), w)
                sp.append(w)
            bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            bb.accepted.connect(dlg.accept)
            bb.rejected.connect(dlg.reject)
            form.addRow(bb)
            if dlg.exec() == QDialog.Accepted:
                g[1], g[2], g[3] = sp[0].value(), sp[1].value(), sp[2].value()
                for gg, line, lab in self._gitems:
                    if gg is g:
                        self._update_guide_item(g, line, lab)
                self.guides_changed.emit()
            return
        v, ok = QInputDialog.getDouble(self, T("Вспомогательная линия"), T("Положение линии, мм:"), g[1],
                                       -100000.0, 100000.0, 2)
        if ok:
            self._set_guide_pos(g, v)
            self.guides_changed.emit()

    # --- события
    def mousePressEvent(self, e):
        self.setFocus()
        if e.button() == Qt.MiddleButton:                       # двигать лист средней кнопкой
            self._pan_last = e.position().toPoint()
            self.viewport().setCursor(Qt.ClosedHandCursor)
            return
        if self._sheet is not None and e.button() == Qt.LeftButton:
            if self._pick_pivot:
                sp = self.mapToScene(e.position().toPoint())
                self.pivot_point = (sp.x(), -sp.y())
                self._pick_pivot = False
                self.viewport().unsetCursor()
                self._update_marker()
                self.edited.emit(f"Ось вращения: точка {sp.x():.1f}; {-sp.y():.1f} мм.")
                return
            if self._pick_guide:
                self._pick_click(e.position().toPoint())
                return
            gd = self._guide_at(e.position().toPoint())
            if gd is not None:
                self._gdrag = gd
                self.viewport().setCursor(Qt.SizeAllCursor if gd[0] == "l" else
                                          Qt.SizeHorCursor if gd[0] == "v" else Qt.SizeVerCursor)
                self._geo = None
                return
            it = self._sheet_item_at(e.position().toPoint())
            if it is not None and e.modifiers() & (Qt.ShiftModifier | Qt.ControlModifier):
                self._toggle_with_group(it)
                return
            if it is not None:
                if not it.isSelected():
                    self._scene.clearSelection()
                    it.setSelected(True)
                ids = self.selected_indices()
                sp = self.mapToScene(e.position().toPoint())
                labels = {i: (self._sitems[i].label.pos().x(), self._sitems[i].label.pos().y()) for i in ids}
                self._drag = {"start": sp, "ids": [i for i in ids if not self._sheet.placed[i].frozen],
                              "labels": labels, "moved": False, "dx": 0.0, "dy": 0.0}
                return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._pan_last is not None:
            p = e.position().toPoint()
            d = p - self._pan_last
            self._pan_last = p
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - d.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - d.y())
            return
        if self._gdrag is not None:
            sp = self.mapToScene(e.position().toPoint())
            self._drag_guide_to(self._gdrag, np.array([sp.x(), -sp.y()]))
            return
        if self._pick_guide:
            self._pick_hover(e.position().toPoint())
            return
        if self._sheet is not None and self._drag is None and not (e.buttons() & Qt.LeftButton):
            gd = self._guide_at(e.position().toPoint())
            if gd is not None:
                self.viewport().setCursor(Qt.SizeAllCursor if gd[0] == "l" else
                                          Qt.SizeHorCursor if gd[0] == "v" else Qt.SizeVerCursor)
            elif not self._pick_pivot:
                self.viewport().unsetCursor()
        d = self._drag
        if d is not None:
            sp = self.mapToScene(e.position().toPoint())
            dx, dy = sp.x() - d["start"].x(), -(sp.y() - d["start"].y())
            if not d["moved"] and math.hypot(dx, dy) * self.transform().m11() < 5:
                return
            if not d["ids"]:
                return
            d["moved"] = True
            dx, dy = self._snap_delta(d["ids"], dx, dy)
            d["dx"], d["dy"] = dx, dy
            for i in d["ids"]:
                self._sitems[i].setPos(dx, -dy)
                lx, ly = d["labels"][i]
                self._sitems[i].label.setPos(lx + dx, ly - dy)
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._pan_last is not None and e.button() == Qt.MiddleButton:
            self._pan_last = None
            self.viewport().unsetCursor()
            return
        if self._gdrag is not None and e.button() == Qt.LeftButton:
            self._gdrag = None
            self.viewport().unsetCursor()
            self.guides_changed.emit()
            return
        if self._drag is not None and e.button() == Qt.LeftButton:
            d = self._drag
            if not d["ids"] and not d["moved"]:
                self.edited.emit("Деталь заморожена: чтобы двигать, снимите заморозку (правая кнопка).")
            self._end_drag(True)
            return
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        if self._sheet is not None and e.button() == Qt.LeftButton:
            gd = self._guide_at(e.position().toPoint())
            if gd is not None:
                self._gdrag = None
                self.ask_guide_pos(gd)
                return
        super().mouseDoubleClickEvent(e)

    def keyPressEvent(self, e):
        if self._sheet is None:
            return super().keyPressEvent(e)
        k, mods = e.key(), e.modifiers()
        ctrl, shift = bool(mods & Qt.ControlModifier), bool(mods & Qt.ShiftModifier)
        if k == Qt.Key_Space:
            self.rotate_selected(-90.0 if shift else 90.0)
        elif k == Qt.Key_Escape:
            if self._pick_guide:
                self._end_pick()
                return
            if self._drag:
                self._end_drag(False)
            self._pick_pivot = False
            self.viewport().unsetCursor()
            self.clear_selection()
        elif k == Qt.Key_A and ctrl:
            self.select_all()
        elif k == Qt.Key_Z and ctrl:
            self.undo()
        elif k == Qt.Key_D and ctrl:
            self.copy_selected()
        elif k == Qt.Key_G and ctrl:
            self.group_selected(not shift)
        elif k == Qt.Key_Delete:
            self.delete_selected()
        elif k in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down):
            if self.snap_step > 0:
                st = self.snap_step * (10 if shift else 1)       # кратно шагу привязки
            else:
                st = 10.0 if shift else (0.1 if ctrl else 1.0)
            dx = {Qt.Key_Left: -st, Qt.Key_Right: st}.get(k, 0.0)
            dy = {Qt.Key_Up: st, Qt.Key_Down: -st}.get(k, 0.0)
            self.move_selected(dx, dy)
        else:
            super().keyPressEvent(e)

    def contextMenuEvent(self, e):
        if self._sheet is None:
            return
        if self._pick_guide:
            self._end_pick()
            return
        gd = self._guide_at(self.mapFromGlobal(e.globalPos()))
        if gd is not None:
            gm = QMenu(self)
            gm.addAction(T("Изменить положение…")).triggered.connect(lambda: self.ask_guide_pos(gd))
            gm.addAction(T("Удалить линию")).triggered.connect(lambda: self.remove_guide(gd))
            gm.exec(e.globalPos())
            return
        # правый щелчок по детали, которая не выбрана, выбирает её
        it = self._sheet_item_at(self.mapFromGlobal(e.globalPos()))
        if it is not None and not it.isSelected():
            self._scene.clearSelection()
            it.setSelected(True)
        sel = self.selected_indices()
        has = bool(sel)
        pl = self._sheet.placed
        menu = QMenu(self)

        def add(m, text, fn, enabled=True, checked=None):
            act = m.addAction(T(text))
            act.setEnabled(enabled)
            if checked is not None:
                act.setCheckable(True)
                act.setChecked(checked)
            act.triggered.connect(lambda _c=False: fn())
            return act

        add(menu, "Выделить всё\tCtrl+A", self.select_all)
        add(menu, "Снять выделение\tEsc", self.clear_selection)
        menu.addSeparator()
        rot = menu.addMenu(T("Повернуть"))
        for text, deg in (("На 90° против часовой\tПробел", 90.0), ("На 90° по часовой\tShift+Пробел", -90.0),
                          ("На 45° против часовой", 45.0), ("На 45° по часовой", -45.0),
                          ("На 180°", 180.0)):
            add(rot, text, lambda d=deg: self.rotate_selected(d), has)
        add(rot, "На свой угол…", self._ask_angle, has)
        ax = menu.addMenu(T("Ось вращения"))
        grp = QActionGroup(ax)
        for mode, text in (("each", "Центр каждой детали (группы — общий центр)"),
                           ("selection", "Центр выделенных деталей"),
                           ("corner", "Левый нижний угол выделения"), ("point", "Своя точка на листе…")):
            act = QAction(T(text), ax)
            act.setCheckable(True)
            act.setChecked(self.pivot_mode == mode)
            act.triggered.connect(lambda _c=False, m=mode: self.set_pivot_mode(m))
            grp.addAction(act)
            ax.addAction(act)
        mir = menu.addMenu(T("Отзеркалить"))
        add(mir, "По X (лево ↔ право)", lambda: self.mirror_selected("x"), has)
        add(mir, "По Y (верх ↔ низ)", lambda: self.mirror_selected("y"), has)
        mv = menu.addMenu(T("Переместить"))
        add(mv, "На расстояние по X и Y…", self._ask_move, has)
        add(mv, "Стрелки — на шаг привязки (Shift — на 10 шагов)", lambda: None, False)
        menu.addSeparator()
        add(menu, "Копировать\tCtrl+D", self.copy_selected, has)
        add(menu, "Удалить\tDelete", self.delete_selected, has)
        menu.addSeparator()
        grouped = has and any(pl[i].gid for i in sel)
        add(menu, "Сгруппировать\tCtrl+G", lambda: self.group_selected(True), len(sel) > 1)
        add(menu, "Разгруппировать\tCtrl+Shift+G", lambda: self.group_selected(False), grouped)
        menu.addSeparator()
        all_lock = has and all(pl[i].lock_rot for i in sel)
        all_frozen = has and all(pl[i].frozen for i in sel)
        add(menu, "Заблокировать вращение", lambda: self.set_lock_rot(not all_lock), has, all_lock)
        add(menu, "Заморозить на месте", lambda: self.set_frozen(not all_frozen), has, all_frozen)
        add(menu, "Перераскладить остальное вокруг замороженных", self.renest_requested.emit)
        menu.addSeparator()
        add(menu, "Отменить правку\tCtrl+Z", self.undo, bool(self._undo))
        menu.exec(e.globalPos())

    def _ask_angle(self):
        v, ok = QInputDialog.getDouble(self, "Поворот", "Угол, градусов (против часовой):", 15.0, -360.0, 360.0, 2)
        if ok and abs(v) > 1e-9:
            self.rotate_selected(v)

    def _ask_move(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Переместить на расстояние")
        form = QFormLayout(dlg)
        sx, sy = QDoubleSpinBox(), QDoubleSpinBox()
        for sp in (sx, sy):
            sp.setRange(-100000, 100000)
            sp.setDecimals(2)
            sp.setSuffix(" мм")
            sp.setSingleStep(self.snap_step if self.snap_step > 0 else 1.0)
        form.addRow("По X (вправо +)", sx)
        form.addRow("По Y (вверх +)", sy)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() == QDialog.Accepted and (abs(sx.value()) > 1e-9 or abs(sy.value()) > 1e-9):
            self.move_selected(sx.value(), sy.value())
