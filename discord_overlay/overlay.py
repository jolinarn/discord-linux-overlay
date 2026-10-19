from PyQt6.QtCore import Qt, QPoint, QRect, QRectF, QSize, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRegion,
)
from PyQt6.QtWidgets import QApplication, QWidget

from . import wayland, x11
from .avatars import AvatarManager

PANEL_WIDTH = 200
USER_HEIGHT = 36
HEADER_HEIGHT = 24
PADDING = 10
AVATAR_SIZE = 28
RADIUS = 8
MARGIN = 4
RING_WIDTH = 2.0

BG_COLOR = QColor(30, 31, 34, 150)
TEXT_COLOR = QColor(219, 222, 225)
DIM_COLOR = QColor(148, 155, 164)
SPEAKING_COLOR = QColor(35, 165, 90)
MUTED_COLOR = QColor(242, 63, 67)
DISCONNECT_COLOR = QColor(240, 160, 60)

STATUS_HEIGHT = 20


class OverlayWindow(QWidget):
    lock_changed = pyqtSignal(bool)

    def __init__(self, config: dict):
        super().__init__()
        self._config = config
        self._wayland = wayland.is_wayland()
        self._layer_shell = False
        self._channel_name = ""
        self._users: dict[str, dict] = {}
        self._speaking_timers: dict[str, QTimer] = {}
        self._status_msg = ""
        self._avatars = AvatarManager()
        self._avatars.avatar_ready.connect(self._on_avatar_ready)
        self._locked = True
        self._was_connected = False
        self._drag_pos: QPoint | None = None
        # Wayland edit mode: while unlocked, the layer surface fills the
        # screen and the panel is painted at _panel_pos so it can be dragged.
        self._editing = False
        self._edit_from_corner = False
        self._panel_pos = QPoint(0, 0)
        self._setup_window()

    def _setup_window(self):
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        if not self._wayland:
            flags |= Qt.WindowType.X11BypassWindowManagerHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        if self._wayland:
            wx = self._config.get("wayland_x")
            wy = self._config.get("wayland_y")
            if wx is not None and wy is not None:
                pos, ox, oy = "top-left", wx, wy
            else:
                pos = self._config.get("position", "bottom-left")
                ox = self._config.get("offset_x", 10)
                oy = self._config.get("offset_y", 10)
            self._layer_shell = wayland.setup_layer_shell(
                self, pos, ox, oy,
                screen_name=self._config.get("screen", ""),
            )

        self._reposition()

    def setup_platform(self):
        if self._editing:
            self._update_edit_mask()
        elif self._wayland:
            wayland.set_click_through(self)
        else:
            wid = int(self.winId())
            x11.set_click_through(wid)
            x11.set_blur_behind(wid)

    def _reposition(self):
        if self._editing:
            self._clamp_panel()
            self._update_edit_mask()
            self.update()
            return

        w = PANEL_WIDTH + 2 * MARGIN
        h = self._calculate_height()
        self.setFixedSize(w, h)

        if self._layer_shell:
            return

        cx = self._config.get("custom_x")
        cy = self._config.get("custom_y")
        if cx is not None and cy is not None:
            self.move(cx, cy)
            return

        screen = QApplication.primaryScreen()
        if not screen:
            return
        geo = screen.geometry()
        pos = self._config.get("position", "bottom-left")
        ox = self._config.get("offset_x", 10)
        oy = self._config.get("offset_y", 10)

        if "left" in pos:
            x = geo.x() + ox
        else:
            x = geo.x() + geo.width() - w - ox
        if "top" in pos:
            y = geo.y() + oy
        else:
            y = geo.y() + geo.height() - h - oy

        self.move(x, y)

    def _calculate_height(self):
        n = min(len(self._users), self._config.get("max_users", 10))
        h = MARGIN * 2 + PADDING
        if self._channel_name:
            h += HEADER_HEIGHT
        h += n * USER_HEIGHT
        if self._status_msg:
            h += STATUS_HEIGHT
        if n > 0:
            h += PADDING
        return max(h, MARGIN * 2 + HEADER_HEIGHT + PADDING * 2)

    # --- slots ---

    def _on_avatar_ready(self, user_id: str):
        if user_id in self._users:
            self.update()

    def on_connected(self):
        self._was_connected = True
        self._status_msg = ""
        self.update()

    def on_disconnected(self):
        if not self._was_connected:
            return
        self._status_msg = "Reconnecting..."
        self._reposition()
        if not self.isVisible() and self._channel_name:
            self.show()
            self.setup_platform()
        self.update()

    def on_voice_channel(self, data: dict):
        if not data or not data.get("id"):
            self._channel_name = ""
            self._users.clear()
            for t in self._speaking_timers.values():
                t.stop()
            self._speaking_timers.clear()
            self.hide()
            return

        self._channel_name = data.get("name", "Voice Channel")
        self._users.clear()
        for vs in data.get("voice_states", []):
            user = vs.get("user", {})
            uid = user.get("id", "")
            if not uid:
                continue
            nick = vs.get("nick") or user.get("global_name") or user.get("username", "?")
            avatar_hash = user.get("avatar")
            vstate = vs.get("voice_state", {})
            self._users[uid] = {
                "username": nick,
                "avatar_hash": avatar_hash,
                "speaking": False,
                "muted": vstate.get("mute", False),
                "deafened": vstate.get("deaf", False),
                "self_mute": vstate.get("self_mute", False),
                "self_deaf": vstate.get("self_deaf", False),
            }
            self._avatars.request(uid, avatar_hash)
        self._reposition()
        self.show()
        self.setup_platform()
        self.update()

    def on_voice_state(self, data: dict):
        event = data.get("event")
        user = data.get("user", {})
        uid = user.get("id", "")
        if not uid:
            return

        if event == "create":
            nick = data.get("nick") or user.get("global_name") or user.get("username", "?")
            avatar_hash = user.get("avatar")
            vs = data.get("voice_state", {})
            self._users[uid] = {
                "username": nick,
                "avatar_hash": avatar_hash,
                "speaking": False,
                "muted": vs.get("mute", False),
                "deafened": vs.get("deaf", False),
                "self_mute": vs.get("self_mute", False),
                "self_deaf": vs.get("self_deaf", False),
            }
            self._avatars.request(uid, avatar_hash)
        elif event == "update" and uid in self._users:
            nick = data.get("nick") or user.get("global_name") or user.get("username")
            if nick:
                self._users[uid]["username"] = nick
            vs = data.get("voice_state", {})
            self._users[uid]["muted"] = vs.get("mute", False)
            self._users[uid]["deafened"] = vs.get("deaf", False)
            self._users[uid]["self_mute"] = vs.get("self_mute", False)
            self._users[uid]["self_deaf"] = vs.get("self_deaf", False)
        elif event == "delete":
            self._users.pop(uid, None)
            if uid in self._speaking_timers:
                self._speaking_timers.pop(uid).stop()

        self._reposition()
        self.update()

    def on_speaking_start(self, user_id: str):
        if user_id in self._users:
            self._users[user_id]["speaking"] = True
            if user_id in self._speaking_timers:
                self._speaking_timers[user_id].stop()
            self.update()

    def on_speaking_stop(self, user_id: str):
        if user_id not in self._users:
            return
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda uid=user_id: self._clear_speaking(uid))
        timer.start(300)
        self._speaking_timers[user_id] = timer

    def _clear_speaking(self, user_id: str):
        if user_id in self._users:
            self._users[user_id]["speaking"] = False
            self.update()
        self._speaking_timers.pop(user_id, None)

    def on_error(self, msg: str):
        if not self._was_connected:
            return
        self._status_msg = msg
        self._reposition()
        if not self.isVisible():
            self.show()
            self.setup_platform()
        self.update()

    def toggle_visibility(self):
        if self.isVisible():
            self.hide()
        else:
            self.show()
            self.setup_platform()

    def set_position(self, position: str):
        self._config["position"] = position
        self._config.pop("custom_x", None)
        self._config.pop("custom_y", None)
        self._config.pop("wayland_x", None)
        self._config.pop("wayland_y", None)
        from . import config as cfg_mod
        cfg_mod.save_config(self._config)
        if self._editing:
            self._panel_pos = self._corner_pos(self.width(), self.height())
            self._reposition()
        elif self._layer_shell:
            ox = self._config.get("offset_x", 10)
            oy = self._config.get("offset_y", 10)
            was_visible = self.isVisible()
            if was_visible:
                self.hide()
            wayland.update_position(self, position, ox, oy)
            if was_visible:
                self.show()
        else:
            self._reposition()

    def set_screen(self, screen):
        self._config["screen"] = screen.name()
        from . import config as cfg_mod
        cfg_mod.save_config(self._config)
        if self._layer_shell:
            was_visible = self.isVisible()
            if was_visible:
                self.hide()
            wayland.update_screen(self, screen)
            if was_visible:
                self.show()

    @property
    def locked(self) -> bool:
        return self._locked

    def set_locked(self, locked: bool):
        self._locked = locked
        if self._layer_shell:
            if locked:
                self._end_edit()
            else:
                self._begin_edit()
        elif self._wayland:
            if locked:
                wayland.set_click_through(self)
            else:
                wayland.remove_click_through(self)
        else:
            wid = int(self.winId())
            if locked:
                x11.set_click_through(wid)
            else:
                x11.remove_click_through(wid)
        self.lock_changed.emit(locked)
        self.update()

    # --- Wayland edit mode ---

    def _panel_size(self) -> QSize:
        return QSize(PANEL_WIDTH + 2 * MARGIN, self._calculate_height())

    def _corner_pos(self, area_w: int, area_h: int) -> QPoint:
        size = self._panel_size()
        pos = self._config.get("position", "bottom-left")
        ox = self._config.get("offset_x", 10)
        oy = self._config.get("offset_y", 10)
        x = ox if "left" in pos else area_w - size.width() - ox
        y = oy if "top" in pos else area_h - size.height() - oy
        return QPoint(x, y)

    def _clamp_panel(self):
        size = self._panel_size()
        x = max(0, min(self._panel_pos.x(), self.width() - size.width()))
        y = max(0, min(self._panel_pos.y(), self.height() - size.height()))
        self._panel_pos = QPoint(x, y)

    def _update_edit_mask(self):
        win = self.windowHandle()
        if win:
            win.setMask(QRegion(QRect(self._panel_pos, self._panel_size())))

    def _begin_edit(self):
        wx = self._config.get("wayland_x")
        wy = self._config.get("wayland_y")
        if wx is not None and wy is not None:
            self._panel_pos = QPoint(wx, wy)
            self._edit_from_corner = False
        else:
            # corner position depends on the usable area, known after resize
            self._edit_from_corner = True
        self._editing = True
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        wayland.set_fill_screen(self)
        self._update_edit_mask()

    def _end_edit(self):
        if not self._editing:
            wayland.set_click_through(self)
            return
        self._editing = False
        self._drag_pos = None
        if self._config.get("wayland_x") is not None:
            wayland.set_free_position(self, self._panel_pos.x(), self._panel_pos.y())
        else:
            wayland.update_position(
                self,
                self._config.get("position", "bottom-left"),
                self._config.get("offset_x", 10),
                self._config.get("offset_y", 10),
            )
        self._reposition()
        wayland.set_click_through(self)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._editing:
            if self._edit_from_corner:
                self._panel_pos = self._corner_pos(self.width(), self.height())
                self._edit_from_corner = False
            self._clamp_panel()
            self._update_edit_mask()

    def mousePressEvent(self, event):
        if self._editing:
            local = event.position().toPoint()
            panel = QRect(self._panel_pos, self._panel_size())
            if event.button() == Qt.MouseButton.LeftButton and panel.contains(local):
                self._drag_pos = local - self._panel_pos
                event.accept()
            return
        if self._layer_shell:
            return
        if not self._locked and event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.pos()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._editing:
            if self._drag_pos is not None:
                self._panel_pos = event.position().toPoint() - self._drag_pos
                self._clamp_panel()
                self._update_edit_mask()
                self.update()
                event.accept()
            return
        if self._layer_shell:
            return
        if not self._locked and self._drag_pos is not None:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event):
        if self._editing:
            if event.button() == Qt.MouseButton.LeftButton and self._drag_pos is not None:
                self._drag_pos = None
                self._config["wayland_x"] = self._panel_pos.x()
                self._config["wayland_y"] = self._panel_pos.y()
                from . import config as cfg_mod
                cfg_mod.save_config(self._config)
                event.accept()
            return
        if self._layer_shell:
            return
        if not self._locked and event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = None
            p = self.pos()
            self._config["custom_x"] = p.x()
            self._config["custom_y"] = p.y()
            from . import config as cfg_mod
            cfg_mod.save_config(self._config)
            event.accept()

    # --- painting ---

    def paintEvent(self, _):
        if not self._channel_name and not self._users and not self._status_msg:
            return

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if self._editing:
            p.translate(self._panel_pos)

        panel = QRectF(MARGIN, MARGIN, PANEL_WIDTH, self._calculate_height() - 2 * MARGIN)
        bg_path = QPainterPath()
        bg_path.addRoundedRect(panel, RADIUS, RADIUS)
        p.fillPath(bg_path, QBrush(BG_COLOR))

        if not self._locked:
            p.setPen(QPen(QColor(88, 101, 242, 200), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(panel.adjusted(0.5, 0.5, -0.5, -0.5), RADIUS, RADIUS)

        y = MARGIN + PADDING
        x = MARGIN + PADDING

        if self._channel_name:
            p.setPen(QPen(DIM_COLOR))
            f = QFont("Sans", 8, QFont.Weight.DemiBold)
            f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.5)
            p.setFont(f)
            p.drawText(
                int(x), int(y),
                int(PANEL_WIDTH - PADDING * 2), HEADER_HEIGHT,
                Qt.AlignmentFlag.AlignVCenter,
                self._channel_name.upper(),
            )
            y += HEADER_HEIGHT

        max_users = self._config.get("max_users", 10)
        for i, (uid, user) in enumerate(self._users.items()):
            if i >= max_users:
                break
            self._paint_user(p, uid, x, y, user)
            y += USER_HEIGHT

        if self._status_msg:
            p.setPen(QPen(DISCONNECT_COLOR))
            p.setFont(QFont("Sans", 7))
            p.drawText(
                int(x), int(y),
                int(PANEL_WIDTH - PADDING * 2), STATUS_HEIGHT,
                Qt.AlignmentFlag.AlignVCenter,
                self._status_msg,
            )

        p.end()

    def _paint_user(self, p: QPainter, uid: str, x: float, y: float, user: dict):
        speaking = user["speaking"]
        muted = user["muted"] or user["self_mute"]
        deafened = user["deafened"] or user["self_deaf"]

        avatar_y = y + (USER_HEIGHT - AVATAR_SIZE) / 2
        avatar_rect = QRectF(x, avatar_y, AVATAR_SIZE, AVATAR_SIZE)

        # avatar image (circular clip)
        pixmap = self._avatars.get(uid)
        if pixmap:
            clip = QPainterPath()
            clip.addEllipse(avatar_rect)
            p.save()
            p.setClipPath(clip)
            scaled = pixmap.scaled(
                AVATAR_SIZE, AVATAR_SIZE,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            p.drawPixmap(avatar_rect.toRect(), scaled)
            p.restore()
        else:
            # fallback: colored initial
            hue = hash(user["username"]) % 360
            bg = QColor.fromHsv(hue, 100, 140)
            circle = QPainterPath()
            circle.addEllipse(avatar_rect)
            p.fillPath(circle, QBrush(bg))
            p.setPen(QPen(QColor(255, 255, 255)))
            p.setFont(QFont("Sans", 10, QFont.Weight.Bold))
            p.drawText(avatar_rect.toRect(), Qt.AlignmentFlag.AlignCenter,
                       user["username"][0].upper())

        # speaking ring
        if speaking:
            p.setPen(QPen(SPEAKING_COLOR, RING_WIDTH))
            p.setBrush(Qt.BrushStyle.NoBrush)
            ring = avatar_rect.adjusted(-1, -1, 1, 1)
            p.drawEllipse(ring)

        # username
        text_x = x + AVATAR_SIZE + 10
        text_color = SPEAKING_COLOR if speaking else TEXT_COLOR
        if muted or deafened:
            text_color = DIM_COLOR
        p.setPen(QPen(text_color))
        p.setFont(QFont("Sans", 9, QFont.Weight.Medium))

        name = user["username"]
        if len(name) > 16:
            name = name[:15] + "…"

        text_w = int(PANEL_WIDTH - AVATAR_SIZE - PADDING * 2 - 24)
        p.drawText(
            int(text_x), int(y), text_w, USER_HEIGHT,
            Qt.AlignmentFlag.AlignVCenter, name,
        )

        # mute/deafen indicator (always shown)
        icon_x = x + PANEL_WIDTH - PADDING * 2 - 12
        icon_cy = y + USER_HEIGHT / 2
        self._draw_status_icon(p, icon_x, icon_cy, muted, deafened)

    def _draw_status_icon(self, p: QPainter, x: float, cy: float, muted: bool, deafened: bool):
        color = MUTED_COLOR if muted or deafened else DIM_COLOR
        p.setPen(QPen(color, 1.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        if deafened:
            p.drawArc(QRectF(x, cy - 5, 10, 8), 0, 180 * 16)
            p.drawLine(int(x), int(cy - 1), int(x), int(cy + 4))
            p.drawLine(int(x + 10), int(cy - 1), int(x + 10), int(cy + 4))
        else:
            p.drawRoundedRect(QRectF(x + 2, cy - 5, 6, 8), 3, 3)
            p.drawLine(int(x + 5), int(cy + 3), int(x + 5), int(cy + 5))
        if muted or deafened:
            p.setPen(QPen(MUTED_COLOR, 2.0))
            p.drawLine(int(x), int(cy + 5), int(x + 10), int(cy - 5))
