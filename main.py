import os
import threading
import json
import base64
from datetime import datetime

from textual.app import App, ComposeResult
from textual.containers import Container, Horizontal, Vertical, ScrollableContainer
from textual.widgets import (
    Header, Footer, Button, Input, Label,
    DataTable, Log, Checkbox, ContentSwitcher, ProgressBar
)
from textual.binding import Binding
from textual import on
from textual.message import Message
from textual.screen import ModalScreen

from api import LimoreAPI, save_token, load_token, load_config, save_config
from dispatcher import DispatcherManager
from websocket_client import WebSocketClient


# ─── Queue Popup Modal ───────────────────────────────────────────────────────

class QueueModal(ModalScreen):
    """Real-time queue position popup shown while waiting for a session."""

    CSS = """
    QueueModal {
        align: center middle;
    }
    #qm-box {
        background: $surface;
        border: round $warning;
        padding: 2 4;
        width: 58;
        height: auto;
        min-height: 20;
    }
    #qm-title {
        text-align: center;
        color: $warning;
        text-style: bold;
        margin-bottom: 1;
    }
    #qm-server {
        text-align: center;
        color: $primary-lighten-1;
        text-style: bold;
        margin-bottom: 1;
    }
    #qm-pos {
        text-align: center;
        color: $text;
        text-style: bold;
        height: 3;
        content-align: center middle;
        margin-bottom: 1;
    }
    #qm-pos-num {
        text-align: center;
        color: $warning;
        text-style: bold;
        margin-bottom: 1;
    }
    #qm-bar { margin-bottom: 1; }
    #qm-detail {
        text-align: center;
        color: $text-muted;
        margin-bottom: 2;
    }
    #qm-cancel {
        width: 100%;
    }
    """

    # When real pos <= this threshold, show a padded countdown instead
    COUNTDOWN_PAD = 4   # display starts at real_pos + COUNTDOWN_PAD (min 5)

    def __init__(self, server_name: str, config_id: int,
                 cost_label: str, area_code: int) -> None:
        super().__init__()
        self._server_name  = server_name
        self._config_id    = config_id
        self._cost_label   = cost_label
        self._area_code    = area_code
        self._display_pos  = 0      # what we actually show
        self._real_pos     = -1     # last reported by API
        self._countdown_timer = None
        self._is_ready     = False

    def compose(self) -> ComposeResult:
        with Container(id="qm-box"):
            yield Label("⏳  WAITING IN QUEUE", id="qm-title")
            yield Label(self._server_name,       id="qm-server")
            yield Label("Connecting...",          id="qm-pos")
            yield Label("",                       id="qm-pos-num")
            yield ProgressBar(total=100, show_eta=False, id="qm-bar")
            yield Label(
                f"Config: {self._config_id}  ·  Cost: {self._cost_label}  ·  Area: {self._area_code}",
                id="qm-detail",
            )
            yield Button("✕  Cancel", variant="error", id="qm-cancel-btn")

    # ── position display ───────────────────────────────────────────────────────

    def _render_pos(self, display: int) -> None:
        fill = max(5, 100 - min(display * 5, 90))
        self.query_one("#qm-pos",     Label).update("Currently in line")
        self.query_one("#qm-pos-num", Label).update(str(display))
        self.query_one("#qm-bar", ProgressBar).update(progress=fill)

    def _tick_countdown(self) -> None:
        """Ticked every second while display_pos > real_pos."""
        if self._is_ready:
            return
        if self._display_pos > max(self._real_pos, 1):
            self._display_pos -= 1
            self._render_pos(self._display_pos)
        else:
            # reached actual position — stop ticking
            if self._countdown_timer:
                self._countdown_timer.stop()
                self._countdown_timer = None
            if self._real_pos <= 0:
                self.query_one("#qm-pos",     Label).update("Finalizing session...")
                self.query_one("#qm-pos-num", Label).update("")
                self.query_one("#qm-bar", ProgressBar).update(progress=95)

    def update_position(self, pos: int) -> None:
        if self._is_ready:
            return
        prev_real = self._real_pos
        self._real_pos = pos
        if pos <= 0:
            # API says done waiting — drain display to 1 then finalize
            if self._display_pos <= 1 or self._countdown_timer is None:
                self.query_one("#qm-pos",     Label).update("Finalizing session...")
                self.query_one("#qm-pos-num", Label).update("")
                self.query_one("#qm-bar", ProgressBar).update(progress=95)
            # else _tick_countdown drains naturally
        else:
            if self._display_pos <= pos:
                # First report or real pos went UP — pad display above real pos
                self._display_pos = pos + self.COUNTDOWN_PAD
                # (Re)start countdown only when setting a new padded target
                if self._countdown_timer is None:
                    self._countdown_timer = self.set_interval(1, self._tick_countdown)
                self._render_pos(self._display_pos)
            elif pos < prev_real and prev_real > 0:
                # Real pos moved down — let display chase it (timer already running)
                pass
            # If same pos as before and display already at pos, just hold — no flicker

    def set_ready(self) -> None:
        self._is_ready = True
        if self._countdown_timer:
            self._countdown_timer.stop()
            self._countdown_timer = None
        self.query_one("#qm-title",  Label).update("✅  SESSION READY!")
        self.query_one("#qm-pos",    Label).update("Connecting to server...")
        self.query_one("#qm-pos-num",Label).update("")
        self.query_one("#qm-bar", ProgressBar).update(progress=100)
        self.query_one("#qm-cancel-btn", Button).disabled = True

    @on(Button.Pressed, "#qm-cancel-btn")
    def do_cancel(self) -> None:
        if self._countdown_timer:
            self._countdown_timer.stop()
        self.dismiss("cancel")


# ─── Cross-thread messages ────────────────────────────────────────────────────

class AppLog(Message):
    def __init__(self, text: str) -> None:
        super().__init__(); self.text = text

class UserUpdated(Message):
    def __init__(self, data: dict) -> None:
        super().__init__(); self.data = data

class AreasLoaded(Message):
    def __init__(self, areas: list) -> None:
        super().__init__(); self.areas = areas

class SessionReady(Message):
    def __init__(self, session: dict) -> None:
        super().__init__(); self.session = session

class QueuePos(Message):
    def __init__(self, pos: int, data: dict) -> None:
        super().__init__(); self.pos = pos; self.data = data

class AuthFail(Message):
    def __init__(self, reason: str) -> None:
        super().__init__(); self.reason = reason

class AuthOK(Message):
    def __init__(self, user: dict) -> None:
        super().__init__(); self.user = user


# ─── App ──────────────────────────────────────────────────────────────────────

class LimoreApp(App):
    TITLE = "Limore Cloud Gaming Launcher"

    BINDINGS = [
        Binding("ctrl+q", "quit",    "Quit"),
        Binding("ctrl+r", "refresh", "Refresh"),
    ]

    CSS = """
    /* ── Global ── */
    Screen { background: $background; }

    /* ── Login panel ── */
    #login-panel { align: center middle; height: 1fr; }
    #login-box {
        background: $surface;
        border: round $primary;
        padding: 2 4;
        width: 62;
        height: auto;
    }
    #login-title {
        text-align: center; color: $primary;
        text-style: bold; margin-bottom: 1;
    }
    #login-sub  { text-align: center; color: $text-muted; margin-bottom: 2; }
    #token-lbl  { color: $text-muted; margin-bottom: 0; }
    #token-in   { margin-bottom: 1; }
    #auth-err   { color: $error; text-align: center; height: 1; margin-bottom: 1; }
    #login-btn  { width: 100%; }
    #login-hint { text-align: center; color: $text-disabled; margin-top: 1; }

    /* ── Main panel ── */
    #main-panel { padding: 0 1; height: 1fr; }

    /* User bar */
    #user-bar {
        background: $surface;
        border: round $primary-darken-2;
        height: 5; margin-bottom: 1; padding: 0 2;
    }
    #user-stats { height: 3; align: center middle; }
    .scol { width: 1fr; align: center middle; padding: 0 1; }
    .sval { text-style: bold; color: $primary-lighten-1; }
    .skey { color: $text-muted; }
    #user-btns  { width: auto; align: center middle; }
    #user-btns Button { margin-left: 1; }

    /* Tab bar (manual) */
    #tab-bar {
        height: 3; background: $surface;
        border-bottom: solid $primary-darken-3;
        align: left middle; padding: 0 1;
        margin-bottom: 1;
    }
    #tab-bar Button { margin-right: 1; width: auto; }
    .tab-active   { background: $primary; color: $text; }
    .tab-inactive { background: $surface; color: $text-muted; border: none; }

    /* Tab content area */
    #tab-content { height: 1fr; }

    /* Server browser */
    #srv-view { height: 1fr; }
    #srv-toolbar {
        height: 3; align: left middle; margin-bottom: 0;
    }
    #srv-toolbar Button { margin-right: 1; }
    #cost-bar {
        height: 3; align: left middle;
        margin-bottom: 1; padding: 0 0;
    }
    #cost-bar Label { margin-right: 1; }
    #cost-bar Button { margin-right: 1; }
    .cost-active { background: $success; color: $text; }
    .cost-inactive { background: $surface; color: $text-muted; border: none; }
    .cfg-active  { background: $primary; color: $text; }
    .cfg-inactive { background: $surface; color: $text-muted; border: none; }
    #server-table { height: 1fr; border: round $primary-darken-3; }
    #srv-bottom { height: 3; align: right middle; margin-top: 1; }

    /* Session control */
    #sess-view { height: 1fr; }
    #status-card {
        background: $surface;
        border: round $primary-darken-2;
        padding: 1 2; margin-bottom: 1; height: auto;
    }
    #s-row { height: 1; margin-bottom: 1; }
    #s-dot { width: 3; }
    #s-txt { text-style: bold; color: $text-muted; }
    #s-queue {
        text-align: center; text-style: bold;
        color: $primary; height: 3;
        content-align: center middle;
    }
    #s-info {
        background: $background;
        border: round $primary-darken-3;
        padding: 1 2; margin-top: 1; display: none;
    }
    #s-info-cols { height: auto; }
    #s-col-left  { width: 1fr; }
    #s-col-right { width: 1fr; }
    .irow { height: 1; }
    .ikey { width: 12; color: $text-muted; }
    .ival { color: cyan; }
    #si-elapsed { color: $warning; text-style: bold; }
    #si-wss     { color: $primary 60%; }
    #s-divider  { height: 1; color: $primary-darken-3; margin-top: 1; }
    #sess-btns { height: 3; align: left middle; margin-top: 1; }
    #sess-btns Button { margin-right: 1; }
    #auto-box {
        background: $surface; border: round $primary-darken-3;
        padding: 1 2; margin-top: 1; height: auto;
    }

    /* Settings view */
    /* Community tab */
    #com-view { height: 1fr; padding: 1 2; }
    #com-top  { height: auto; }
    #com-share-box, #com-join-box {
        width: 1fr; background: $surface;
        border: round $primary-darken-3;
        padding: 1 2; margin-right: 1; height: auto;
    }
    #com-share-title, #com-join-title {
        text-style: bold; color: $primary-lighten-1; margin-bottom: 1;
    }
    #com-share-hint, #com-join-hint {
        color: $text-muted; margin-bottom: 1; height: auto;
    }
    #com-code-out, #com-code-in { margin-top: 1; margin-bottom: 1; }
    #com-gen-status, #com-import-status {
        height: 1; text-style: bold; margin-top: 1;
    }
    #com-info-box {
        background: $surface; border: round $primary-darken-3;
        padding: 1 2; margin-top: 1; height: auto;
    }
    #com-info-title { text-style: bold; color: $warning; margin-bottom: 1; }
    #com-info-body  { color: $text-muted; }

    #cfg-view { height: 1fr; padding: 1 2; }
    #cfg-card {
        background: $surface; border: round $primary-darken-3;
        padding: 1 2; margin-bottom: 1; height: auto;
    }
    #cfg-title { text-style: bold; color: $primary-lighten-1; margin-bottom: 1; }
    #cfg-hint  { color: $text-muted; margin-bottom: 1; }
    #cfg-divider { color: $primary-darken-3; margin-bottom: 1; }
    .cfg-row { height: 3; align: left middle; margin-bottom: 1; }
    .cfg-key { width: 14; color: $text-muted; }
    .cfg-row Input { width: 40; }
    #cfg-status { margin-top: 1; text-style: bold; }
    #cfg-howto {
        background: $surface; border: round $primary-darken-3;
        padding: 1 2; height: auto;
    }
    #howto-title { text-style: bold; color: $warning; margin-bottom: 1; }
    #howto-body  { color: $text-muted; }
    #cfg-current-uuid { color: $accent; text-style: bold; margin-top: 1; }

    /* Log */
    #log-area {
        height: 13; border: round $primary-darken-3; margin-top: 1;
    }
    #log-toolbar {
        height: 3; align: left middle;
        background: $surface; padding: 0 1;
    }
    #log-title { width: 1fr; color: $primary-lighten-1; text-style: bold; }
    #log-toolbar Button { margin-left: 1; }
    Log { height: 1fr; background: $background; }
    """

    # ── State ─────────────────────────────────────────────────────────────────

    def __init__(self) -> None:
        super().__init__()
        self.api        = LimoreAPI()
        self.dispatcher = DispatcherManager(self.api, log_fn=self._log)
        self.ws_client  = WebSocketClient(log_fn=self._log)
        self._logged_in = False
        self._flat_rows: list[dict] = []
        self._sort_mode = 0
        self._session_data: dict | None = None
        self._areas: list = []
        self._cost_type  = 1       # 1=Experience(free), 2=Payment(coins)
        self._cost_scope = 0       # 0=fallback, 1=normal
        self._cfg_override: int | None = None
        self._queue_modal: QueueModal | None = None   # active queue popup
        self._conn_row: dict = {}                     # server info for popup
        self._connected_at: datetime | None = None    # session start time
        self._elapsed_timer = None                    # set_interval handle

        self.dispatcher.on_session_ready = lambda d: self.call_from_thread(
            self.post_message, SessionReady(d))
        self.dispatcher.on_queue_update  = lambda p, d: self.call_from_thread(
            self.post_message, QueuePos(p, d))

    # ── Layout ────────────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Header()

        # Login panel
        with Container(id="login-panel"):
            with Container(id="login-box"):
                yield Label("⚡  LIMORE",                id="login-title")
                yield Label("Cloud Gaming Launcher",      id="login-sub")
                yield Label("JWT Token  (x-token)",       id="token-lbl")
                yield Input(
                    value=load_token(),
                    placeholder="Paste your x-token here...",
                    password=True, id="token-in",
                )
                yield Label("", id="auth-err")
                yield Button("Connect with Token", variant="primary", id="login-btn")
                yield Label("Token saved locally in token.txt", id="login-hint")

        # Main panel (hidden until login)
        with Vertical(id="main-panel"):
            # User bar
            with Horizontal(id="user-bar"):
                with Horizontal(id="user-stats"):
                    with Vertical(classes="scol"):
                        yield Label("—", classes="sval", id="u-nick")
                        yield Label("Nickname", classes="skey")
                    with Vertical(classes="scol"):
                        yield Label("—", classes="sval", id="u-id")
                        yield Label("User ID",  classes="skey")
                    with Vertical(classes="scol"):
                        yield Label("—", classes="sval", id="u-min")
                        yield Label("Minutes",  classes="skey")
                    with Vertical(classes="scol"):
                        yield Label("—", classes="sval", id="u-coin")
                        yield Label("Coins",    classes="skey")
                with Horizontal(id="user-btns"):
                    yield Button("↻",      variant="default", id="btn-refresh-user")
                    yield Button("Logout", variant="error",   id="btn-logout")

            # Manual tab bar
            with Horizontal(id="tab-bar"):
                yield Button("Server Browser",   id="tab-srv-btn",   classes="tab-active")
                yield Button("Session Control",  id="tab-sess-btn",  classes="tab-inactive")
                yield Button("👥 Community",     id="tab-com-btn",   classes="tab-inactive")
                yield Button("⚙ Settings",       id="tab-cfg-btn",   classes="tab-inactive")

            # Tab content
            with ContentSwitcher(initial="srv-view", id="tab-content"):

                # ── Server Browser ──
                with Vertical(id="srv-view"):
                    with Horizontal(id="srv-toolbar"):
                        yield Button("⬇ Queue",       variant="default", id="sort-q")
                        yield Button("↑ Performance", variant="default", id="sort-p")
                        yield Button("~ Ping",        variant="default", id="sort-l")
                        yield Button("⚡ Auto-Select",variant="primary",  id="auto-sel")
                        yield Button("↻ Refresh",     variant="default", id="srv-ref")
                    with Horizontal(id="cost-bar"):
                        yield Label("Cost:", classes="skey", id="cost-lbl")
                        yield Button("Experience (Free)", variant="success", id="cost-exp",  classes="cost-active")
                        yield Button("Payment (Coins)",   variant="default", id="cost-pay",  classes="cost-inactive")
                        yield Label("  Config:", classes="skey")
                        yield Button("Auto",   variant="success", id="cfg-auto", classes="cfg-active")
                        yield Button("Basic",  variant="default", id="cfg-1",    classes="cfg-inactive")
                        yield Button("Perf",   variant="default", id="cfg-3",    classes="cfg-inactive")
                    yield DataTable(id="server-table", cursor_type="row")
                    with Horizontal(id="srv-bottom"):
                        yield Button("▶  Connect to Selected", variant="success", id="srv-connect")
                        yield Button("👁  Monitor (App gốc)", variant="warning", id="srv-monitor")

                # ── Session Control ──
                with Vertical(id="sess-view"):
                    with Vertical(id="status-card"):
                        with Horizontal(id="s-row"):
                            yield Label("●", id="s-dot")
                            yield Label("No active session", id="s-txt")
                        yield Label("", id="s-queue")
                        with Vertical(id="s-info"):
                            with Horizontal(id="s-info-cols"):
                                with Vertical(id="s-col-left"):
                                    with Horizontal(classes="irow"):
                                        yield Label("IP:",      classes="ikey")
                                        yield Label("—", classes="ival", id="si-ip")
                                    with Horizontal(classes="irow"):
                                        yield Label("Port:",    classes="ikey")
                                        yield Label("—", classes="ival", id="si-port")
                                    with Horizontal(classes="irow"):
                                        yield Label("Config:",  classes="ikey")
                                        yield Label("—", classes="ival", id="si-cfg")
                                    with Horizontal(classes="irow"):
                                        yield Label("Cost:",    classes="ikey")
                                        yield Label("—", classes="ival", id="si-cost")
                                with Vertical(id="s-col-right"):
                                    with Horizontal(classes="irow"):
                                        yield Label("Session:",  classes="ikey")
                                        yield Label("—", classes="ival", id="si-tid")
                                    with Horizontal(classes="irow"):
                                        yield Label("Area:",    classes="ikey")
                                        yield Label("—", classes="ival", id="si-area")
                                    with Horizontal(classes="irow"):
                                        yield Label("Started:",  classes="ikey")
                                        yield Label("—", classes="ival", id="si-start")
                                    with Horizontal(classes="irow"):
                                        yield Label("Elapsed:", classes="ikey")
                                        yield Label("—", classes="ival", id="si-elapsed")
                            with Horizontal(classes="irow", id="s-divider"):
                                yield Label("WSS:", classes="ikey")
                                yield Label("—", classes="ival", id="si-wss")
                    with Horizontal(id="sess-btns"):
                        yield Button("✕ Cancel",       variant="error",   id="sess-cancel", disabled=True)
                        yield Button("▶ Start Stream", variant="success", id="sess-start",  disabled=True)
                        yield Button("■ End Session",  variant="error",   id="sess-end",    disabled=True)
                    with Vertical(id="auto-box"):
                        yield Label("Automation", classes="skey")
                        yield Checkbox("Auto-retry failed connections",       value=True, id="cb-retry")
                        yield Checkbox("Auto-select lowest queue on connect", value=True, id="cb-auto")

                # ── Community ──
                with Vertical(id="com-view"):
                    with Horizontal(id="com-top"):
                        # Left: Share your session
                        with Vertical(id="com-share-box"):
                            yield Label("📤  Chia sẻ session của bạn", id="com-share-title")
                            yield Label(
                                "Khi có session sẵn, tạo Share Code\n"
                                "và gửi cho bạn bè qua Discord/Zalo.",
                                id="com-share-hint",
                            )
                            yield Button("🔗  Tạo Share Code", variant="success", id="com-gen-btn")
                            yield Label("", id="com-gen-status")
                            yield Input(
                                placeholder="Share code sẽ hiện ở đây...",
                                id="com-code-out",
                            )
                            yield Button("📋  Copy Code", variant="default", id="com-copy-btn", disabled=True)
                        # Right: Join someone's session
                        with Vertical(id="com-join-box"):
                            yield Label("📥  Dùng session của người khác", id="com-join-title")
                            yield Label(
                                "Paste Share Code từ bạn bè vào đây.\n"
                                "Tool sẽ điền thông tin server tự động.",
                                id="com-join-hint",
                            )
                            yield Input(
                                placeholder="Paste share code ở đây...",
                                id="com-code-in",
                            )
                            yield Button("📥  Import & Kết nối", variant="primary", id="com-import-btn")
                            yield Label("", id="com-import-status")
                    with Vertical(id="com-info-box"):
                        yield Label("ℹ  Cách dùng Community Session", id="com-info-title")
                        yield Label(
                            "1. Người có session sẵn (bước cuối queue) → bấm 🔗 Tạo Share Code\n"
                            "2. Copy code → gửi qua Discord/Zalo/Telegram cho nhóm\n"
                            "3. Người nhận → paste vào ô Import → bấm 📥 Import & Kết nối\n"
                            "4. Tool điền IP/Port/WSS tự động vào Session Control\n\n"
                            "⚠  Lưu ý: Share Code chứa thông tin server, KHÔNG chứa token tài khoản.\n"
                            "   Mỗi share code chỉ dùng được ~30 phút (thời gian session còn lại).",
                            id="com-info-body",
                        )

                # ── Settings ──
                with Vertical(id="cfg-view"):
                    with Vertical(id="cfg-card"):
                        yield Label("⚙  Device Identity", id="cfg-title")
                        yield Label(
                            "Để tool join đúng queue thật, nhập x-uuid từ thiết bị Android của bạn.",
                            id="cfg-hint",
                        )
                        yield Label("━" * 60, id="cfg-divider")
                        with Horizontal(classes="cfg-row"):
                            yield Label("x-uuid:", classes="cfg-key")
                            yield Input(placeholder="e.g. a1b2c3d4e5f60718", id="cfg-uuid-in")
                        with Horizontal(classes="cfg-row"):
                            yield Label("x-version:", classes="cfg-key")
                            yield Input(placeholder="e.g. 1.1.8", id="cfg-ver-in")
                        with Horizontal(classes="cfg-row"):
                            yield Label("", classes="cfg-key")
                            yield Button("💾  Save Device Settings", variant="success", id="cfg-save")
                        yield Label("", id="cfg-status")
                    with Vertical(id="cfg-howto"):
                        yield Label("📋  Cách lấy x-uuid từ Android:", id="howto-title")
                        yield Label(
                            "Cách 1 — ADB (nếu bật USB Debug):\n"
                            "  adb shell settings get secure android_id\n\n"
                            "Cách 2 — Xem log BlueStacks/app gốc:\n"
                            "  Mở app Limore → bắt HTTP traffic (Charles / mitmproxy)\n"
                            "  → tìm header  x-uuid  trong request bất kỳ\n\n"
                            "Cách 3 — Xem file SharedPreferences trong app:\n"
                            "  /data/data/com.lingwoyun.limore/shared_prefs/\n"
                            "  (cần root hoặc ADB backup)\n\n"
                            "UUID hiện tại của tool:",
                            id="howto-body",
                        )
                        yield Label("", id="cfg-current-uuid")

            # Log panel
            with Vertical(id="log-area"):
                with Horizontal(id="log-toolbar"):
                    yield Label("Console", id="log-title")
                    yield Button("⬇ Export", variant="default", id="log-export")
                    yield Button("Clear",    variant="default", id="log-clear")
                yield Log(id="app-log", highlight=True)

        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#main-panel").display = False
        self.query_one("#token-in").focus()

        saved = load_token()
        if saved:
            self._do_login(saved)

    # ── Login ─────────────────────────────────────────────────────────────────

    @on(Button.Pressed, "#login-btn")
    def on_login_btn(self) -> None:
        token = self.query_one("#token-in", Input).value.strip()
        if not token:
            self.query_one("#auth-err", Label).update("Please enter your JWT token.")
            return
        self.query_one("#auth-err", Label).update("")
        self.query_one("#login-btn", Button).disabled = True
        self.query_one("#login-btn", Button).label    = "Connecting..."
        self._do_login(token)

    @on(Input.Submitted, "#token-in")
    def on_token_enter(self) -> None:
        self.on_login_btn()

    def _do_login(self, token: str) -> None:
        self.api.set_token(token)
        def _t():
            try:
                r = self.api.get_user_info()
                if r.get("code") == 0:
                    save_token(token)
                    self.call_from_thread(self.post_message, AuthOK(r["data"]))
                else:
                    self.call_from_thread(self.post_message, AuthFail(r.get("msg", "Auth failed")))
            except Exception as e:
                self.call_from_thread(self.post_message, AuthFail(str(e)))
        threading.Thread(target=_t, daemon=True).start()

    def on_auth_ok(self, msg: AuthOK) -> None:
        self.query_one("#login-panel").display = False
        self.query_one("#main-panel").display  = True
        self._logged_in = True
        self._update_user_bar(msg.user)
        self._post_log("[System] Login successful.")
        self._load_areas()
        self.dispatcher.start_queue_refresh(
            lambda areas: self.call_from_thread(self.post_message, AreasLoaded(areas))
        )
        self._start_user_refresh()

    def on_auth_fail(self, msg: AuthFail) -> None:
        self.query_one("#auth-err", Label).update(f"Login failed: {msg.reason}")
        btn = self.query_one("#login-btn", Button)
        btn.disabled = False; btn.label = "Connect with Token"
        self._post_log(f"[Error] {msg.reason}")

    # ── Tab switching ─────────────────────────────────────────────────────────

    def _all_tabs(self):
        return ["#tab-srv-btn", "#tab-sess-btn", "#tab-com-btn", "#tab-cfg-btn"]

    def _switch_tab(self, active_id: str, view_id: str) -> None:
        self.query_one("#tab-content", ContentSwitcher).current = view_id
        for tid in self._all_tabs():
            btn = self.query_one(tid, Button)
            btn.set_classes("tab-active" if tid == active_id else "tab-inactive")

    @on(Button.Pressed, "#tab-srv-btn")
    def show_servers(self) -> None:
        self._switch_tab("#tab-srv-btn", "srv-view")

    @on(Button.Pressed, "#tab-sess-btn")
    def show_session(self) -> None:
        self._switch_tab("#tab-sess-btn", "sess-view")

    @on(Button.Pressed, "#tab-com-btn")
    def show_community(self) -> None:
        self._switch_tab("#tab-com-btn", "com-view")

    @on(Button.Pressed, "#tab-cfg-btn")
    def show_cfg(self) -> None:
        self._switch_tab("#tab-cfg-btn", "cfg-view")
        # refresh current UUID display
        cur = self.api.get_uuid()
        self.query_one("#cfg-current-uuid", Label).update(f"  ➤  {cur}")
        self.query_one("#cfg-uuid-in", Input).value = cur
        self.query_one("#cfg-ver-in", Input).value = self.api.get_version()

    @on(Button.Pressed, "#cfg-save")
    def do_cfg_save(self) -> None:
        uuid_val = self.query_one("#cfg-uuid-in", Input).value.strip()
        ver_val  = self.query_one("#cfg-ver-in",  Input).value.strip()
        if not uuid_val:
            self.query_one("#cfg-status", Label).update("⚠  UUID không được để trống!")
            self.query_one("#cfg-status", Label).styles.color = "red"
            return
        self.api.update_device(uuid_val, ver_val)
        self.query_one("#cfg-current-uuid", Label).update(f"  ➤  {uuid_val}")
        self.query_one("#cfg-status", Label).update(f"✅  Đã lưu! x-uuid={uuid_val}")
        self.query_one("#cfg-status", Label).styles.color = "green"
        self._post_log(f"[Settings] x-uuid updated → {uuid_val}")
        if ver_val:
            self._post_log(f"[Settings] x-version updated → {ver_val}")

    # ── Community ─────────────────────────────────────────────────────────────

    def _make_share_code(self, sess: dict) -> str:
        """Encode active session info as a base64 share code."""
        payload = {
            "ip":   sess.get("ip",  ""),
            "port": sess.get("port", 0),
            "wss":  sess.get("wss_url", sess.get("wss", "")),
            "tid":  sess.get("tid", sess.get("task_id", "")),
            "area": sess.get("area_code", ""),
            "cfg":  sess.get("config_id", ""),
        }
        raw = json.dumps(payload, separators=(",", ":"))
        return "LIM:" + base64.b64encode(raw.encode()).decode()

    def _decode_share_code(self, code: str) -> dict | None:
        """Decode a share code back to session dict."""
        try:
            code = code.strip()
            if code.startswith("LIM:"):
                code = code[4:]
            raw = base64.b64decode(code).decode()
            return json.loads(raw)
        except Exception:
            return None

    @on(Button.Pressed, "#com-gen-btn")
    def do_gen_share_code(self) -> None:
        sess = self._session_data
        if not sess:
            self.query_one("#com-gen-status", Label).update("⚠  Chưa có session! Hãy connect trước.")
            self.query_one("#com-gen-status", Label).styles.color = "red"
            return
        # Check session has IP (not just queuing)
        ip = sess.get("ip", "")
        if not ip:
            self.query_one("#com-gen-status", Label).update("⚠  Session chưa sẵn (chưa có IP/Port).")
            self.query_one("#com-gen-status", Label).styles.color = "yellow"
            return
        code = self._make_share_code(sess)
        self.query_one("#com-code-out", Input).value = code
        self.query_one("#com-copy-btn", Button).disabled = False
        self.query_one("#com-gen-status", Label).update("✅  Share code tạo thành công! Copy và gửi cho bạn bè.")
        self.query_one("#com-gen-status", Label).styles.color = "green"
        self._post_log(f"[Community] Share code generated for IP={ip}")

    @on(Button.Pressed, "#com-copy-btn")
    def do_copy_code(self) -> None:
        import subprocess
        code = self.query_one("#com-code-out", Input).value
        if not code:
            return
        try:
            if os.name == "nt":
                subprocess.run(["clip"], input=code.encode("utf-16-le"), check=True)
            else:
                subprocess.run(["xclip", "-selection", "clipboard"],
                               input=code.encode(), check=True)
            self.query_one("#com-gen-status", Label).update("📋  Đã copy vào clipboard!")
        except Exception:
            self.query_one("#com-gen-status", Label).update("ℹ  Copy thủ công từ ô bên dưới.")

    @on(Button.Pressed, "#com-import-btn")
    def do_import_share_code(self) -> None:
        code = self.query_one("#com-code-in", Input).value.strip()
        if not code:
            self.query_one("#com-import-status", Label).update("⚠  Paste share code vào ô trên!")
            self.query_one("#com-import-status", Label).styles.color = "red"
            return
        data = self._decode_share_code(code)
        if not data:
            self.query_one("#com-import-status", Label).update("⚠  Share code không hợp lệ!")
            self.query_one("#com-import-status", Label).styles.color = "red"
            return
        ip   = data.get("ip", "")
        port = data.get("port", 0)
        wss  = data.get("wss", "")
        tid  = data.get("tid", "")
        area = data.get("area", "")
        # Inject into _session_data and update session view
        self._session_data = data
        self._set_connected()
        self._switch_tab("#tab-sess-btn", "sess-view")
        try:
            self.query_one("#si-ip",   Label).update(str(ip))
            self.query_one("#si-port", Label).update(str(port))
            self.query_one("#si-wss",  Label).update(str(wss)[:50] if wss else "—")
            self.query_one("#si-tid",  Label).update(str(tid))
            self.query_one("#si-area", Label).update(str(area))
        except Exception:
            pass
        self.query_one("#com-import-status", Label).update("✅  Đã import! Xem tab Session Control.")
        self.query_one("#com-import-status", Label).styles.color = "green"
        self._post_log(f"[Community] Imported session from share code: IP={ip} port={port}")

    # ── User bar ──────────────────────────────────────────────────────────────

    def _update_user_bar(self, data: dict) -> None:
        self.query_one("#u-nick", Label).update(str(data.get("nickname", "—")))
        self.query_one("#u-id",   Label).update(str(data.get("id",       "—")))
        mins = int(data.get("duration", 0))
        lbl  = self.query_one("#u-min", Label)
        lbl.update(str(mins))
        lbl.styles.color = "cyan" if mins > 30 else ("yellow" if mins > 0 else "red")
        self.query_one("#u-coin", Label).update(str(data.get("coin", 0)))

    @on(Button.Pressed, "#btn-logout")
    def do_logout(self) -> None:
        self._logged_in = False
        self.dispatcher.running = False
        self.api.set_token(""); save_token("")
        self.query_one("#main-panel").display  = False
        self.query_one("#login-panel").display = True
        self.query_one("#auth-err", Label).update("")
        btn = self.query_one("#login-btn", Button)
        btn.disabled = False; btn.label = "Connect with Token"
        self._post_log("[System] Logged out.")

    @on(Button.Pressed, "#btn-refresh-user")
    def do_refresh_user(self) -> None:
        self._refresh_user()

    # ── Server browser ────────────────────────────────────────────────────────

    @on(Button.Pressed, "#sort-q")
    def sort_q(self) -> None: self._render_table(0)
    @on(Button.Pressed, "#sort-p")
    def sort_p(self) -> None: self._render_table(1)
    @on(Button.Pressed, "#sort-l")
    def sort_l(self) -> None: self._render_table(2)

    # ── Cost type toggle ──────────────────────────────────────────────────────
    @on(Button.Pressed, "#cost-exp")
    def use_experience(self) -> None:
        self._cost_type  = 1
        self._cost_scope = 0
        self.query_one("#cost-exp", Button).set_classes("cost-active")
        self.query_one("#cost-pay", Button).set_classes("cost-inactive")
        self._post_log("[Config] Cost: Experience (Free)")

    @on(Button.Pressed, "#cost-pay")
    def use_payment(self) -> None:
        self._cost_type  = 2
        self._cost_scope = 1
        self.query_one("#cost-pay", Button).set_classes("cost-active")
        self.query_one("#cost-exp", Button).set_classes("cost-inactive")
        self._post_log("[Config] Cost: Payment (Coins)")

    # ── Config override toggle ────────────────────────────────────────────────
    @on(Button.Pressed, "#cfg-auto")
    def cfg_auto(self) -> None:
        self._cfg_override = None
        self._set_cfg_active("cfg-auto")
        self._post_log("[Config] Config: Auto (from server row)")

    @on(Button.Pressed, "#cfg-1")
    def cfg_basic(self) -> None:
        self._cfg_override = 1
        self._set_cfg_active("cfg-1")
        self._post_log("[Config] Config: 1 (Basic)")

    @on(Button.Pressed, "#cfg-3")
    def cfg_perf(self) -> None:
        self._cfg_override = 3
        self._set_cfg_active("cfg-3")
        self._post_log("[Config] Config: 3 (Performance)")

    def _set_cfg_active(self, active_id: str) -> None:
        for bid in ("cfg-auto", "cfg-1", "cfg-3"):
            self.query_one(f"#{bid}", Button).set_classes(
                "cfg-active" if bid == active_id else "cfg-inactive"
            )

    @on(Button.Pressed, "#srv-ref")
    def do_srv_refresh(self) -> None:
        self._post_log("[Server] Refreshing..."); self._load_areas()

    @on(Button.Pressed, "#auto-sel")
    def do_auto_select(self) -> None:
        if not self._flat_rows: return
        best = min(range(len(self._flat_rows)), key=lambda i: self._flat_rows[i]["queue"])
        self.query_one("#server-table", DataTable).move_cursor(row=best)
        r = self._flat_rows[best]
        self._post_log(f"[Auto] {r['name']} config={r['cid']} queue={r['queue']}")

    @on(Button.Pressed, "#srv-connect")
    def do_connect(self) -> None:
        row = self._selected_row()
        if not row:
            self._post_log("[Error] No server selected."); return
        config_id  = self._cfg_override if self._cfg_override is not None else row["cid"]
        cost_label = "Experience (Free)" if self._cost_type == 1 else "Payment (Coins)"
        self._conn_row = {**row, "config_id": config_id, "cost_label": cost_label}
        self._post_log(
            f"[Connect] area={row['code']} config={config_id} cost={cost_label}"
        )
        self._set_waiting(0)
        # open queue popup
        self._queue_modal = QueueModal(
            server_name=row["name"],
            config_id=config_id,
            cost_label=cost_label,
            area_code=row["code"],
        )
        def _on_dismiss(result) -> None:
            self._queue_modal = None
            if result == "cancel":
                self._set_idle()
                self._post_log("[Session] Cancelled via popup.")
                threading.Thread(target=self.dispatcher.cancel, daemon=True).start()
        self.push_screen(self._queue_modal, _on_dismiss)
        threading.Thread(
            target=self.dispatcher.connect,
            args=(row["code"], config_id, self._cost_type, self._cost_scope),
            daemon=True,
        ).start()

    @on(Button.Pressed, "#srv-monitor")
    def do_monitor(self) -> None:
        """Monitor mode — track queue session created by the official app, no new session created."""
        self._post_log("[Monitor] Looking for active session from official app...")
        self._set_waiting(0)
        # Open queue popup with generic label (we don't know which server yet)
        self._queue_modal = QueueModal(
            server_name="Official App Session",
            config_id=0,
            cost_label="(tracking official app)",
            area_code=0,
        )
        def _on_dismiss(result) -> None:
            self._queue_modal = None
            if result == "cancel":
                self._set_idle()
                self._post_log("[Monitor] Stopped monitoring.")
                self.dispatcher.cancel()
        self.push_screen(self._queue_modal, _on_dismiss)
        def _run():
            ok = self.dispatcher.monitor()
            if not ok:
                self.call_from_thread(self._monitor_not_found)
        threading.Thread(target=_run, daemon=True).start()

    def _monitor_not_found(self) -> None:
        self._dismiss_queue_modal()
        self._set_idle()
        self._post_log("[Monitor] No active session found on this account.")
        self._post_log("[Monitor] → Open the official Limore app, join a queue, then press 👁 Monitor.")

    _TABLE_COLS = ("Region", "Code", "Config", "Queue", "Performance", "Ping IP", "Status")

    def _render_table(self, mode: int) -> None:
        self._sort_mode = mode
        rows: list[dict] = []
        for area in self._areas:
            name = area.get("name", "?")
            code = area.get("code", 0)
            ping = area.get("ping", "—")
            for cid in area.get("config_id", []):
                q = int(area.get("queue_cnt", {}).get(str(cid), 0))
                r = int(area.get("rate",      {}).get(str(cid), 0))
                rows.append({"name": name, "code": code, "cid": cid,
                              "queue": q, "rate": r, "ping": ping})
        if mode == 0:
            rows.sort(key=lambda x: x["queue"])
        elif mode == 1:
            rows.sort(key=lambda x: x["rate"], reverse=True)
        else:
            rows.sort(key=lambda x: x["ping"])
        self._flat_rows = rows

        tbl = self.query_one("#server-table", DataTable)
        # always wipe and recreate — avoids column/row state drift in Textual 8.x
        tbl.clear(columns=True)
        tbl.add_columns(*self._TABLE_COLS)

        if not rows:
            return
        min_q = min(r["queue"] for r in rows)
        for row in rows:
            best = row["queue"] == min_q
            tbl.add_row(
                row["name"],
                str(row["code"]),
                str(row["cid"]),
                str(row["queue"]),
                f"{row['rate']}%",
                row["ping"],
                "⚡ FASTEST" if best else "Available",
            )
        tbl.refresh()

    def _selected_row(self) -> dict | None:
        idx = self.query_one("#server-table", DataTable).cursor_row
        return self._flat_rows[idx] if 0 <= idx < len(self._flat_rows) else None

    # ── Session control ───────────────────────────────────────────────────────

    def _set_waiting(self, pos: int) -> None:
        self.query_one("#s-dot").styles.color = "yellow"
        self.query_one("#s-txt", Label).update("In Queue" if pos > 0 else "Finalizing...")
        self.query_one("#s-txt").styles.color = "yellow"
        self.query_one("#s-queue", Label).update(
            f"Position #{pos}" if pos > 0 else "Almost ready!")
        self.query_one("#s-info").display = False
        self.query_one("#sess-cancel", Button).disabled = False
        self.query_one("#sess-start",  Button).disabled = True
        self.query_one("#sess-end",    Button).disabled = True

    def _set_connected(self, data: dict) -> None:
        ip   = data.get("ip",   "—")
        port = data.get("port", "—")
        wss  = str(data.get("wss", "—"))
        tid  = data.get("tid", data.get("task_id", "—"))
        cfg  = data.get("config_id", data.get("cid", "—"))
        area = data.get("area_code", data.get("code", self._conn_row.get("code", "—")))
        cost = self._conn_row.get("cost_label", "—")
        self._connected_at = datetime.now()
        started_str = self._connected_at.strftime("%H:%M:%S")
        self.query_one("#s-dot").styles.color = "cyan"
        self.query_one("#s-txt",  Label).update("● Session Active")
        self.query_one("#s-txt").styles.color = "cyan"
        self.query_one("#s-queue",Label).update(f"Connected  ·  {ip} : {port}")
        self.query_one("#si-ip",      Label).update(str(ip))
        self.query_one("#si-port",    Label).update(str(port))
        self.query_one("#si-cfg",     Label).update(str(cfg))
        self.query_one("#si-cost",    Label).update(str(cost))
        self.query_one("#si-tid",     Label).update(str(tid))
        self.query_one("#si-area",    Label).update(str(area))
        self.query_one("#si-start",   Label).update(started_str)
        self.query_one("#si-elapsed", Label).update("0:00:00")
        self.query_one("#si-wss",     Label).update(wss[:72] + ("…" if len(wss) > 72 else ""))
        self.query_one("#s-info").display = True
        self.query_one("#sess-cancel", Button).disabled = True
        self.query_one("#sess-start",  Button).disabled = False
        self.query_one("#sess-end",    Button).disabled = False
        # start live elapsed timer (1-second ticks)
        if self._elapsed_timer:
            self._elapsed_timer.stop()
        self._elapsed_timer = self.set_interval(1, self._tick_elapsed)

    def _set_idle(self) -> None:
        if self._elapsed_timer:
            self._elapsed_timer.stop()
            self._elapsed_timer = None
        self._connected_at = None
        self.query_one("#s-dot").styles.color = "white 30%"
        self.query_one("#s-txt", Label).update("No active session")
        self.query_one("#s-txt").styles.color = "white 50%"
        self.query_one("#s-queue", Label).update("")
        self.query_one("#s-info").display = False
        self.query_one("#sess-cancel", Button).disabled = True
        self.query_one("#sess-start",  Button).disabled = True
        self.query_one("#sess-end",    Button).disabled = True

    def _tick_elapsed(self) -> None:
        if self._connected_at is None:
            return
        delta = datetime.now() - self._connected_at
        total_s = int(delta.total_seconds())
        h, rem = divmod(total_s, 3600)
        m, s   = divmod(rem, 60)
        try:
            self.query_one("#si-elapsed", Label).update(f"{h}:{m:02d}:{s:02d}")
        except Exception:
            pass

    @on(Button.Pressed, "#sess-cancel")
    def do_cancel(self) -> None:
        self.dispatcher.cancel(); self._set_idle()
        self._post_log("[Session] Cancelled.")

    @on(Button.Pressed, "#sess-start")
    def do_start(self) -> None:
        tid = (self._session_data or {}).get("tid", 0)
        threading.Thread(target=self.dispatcher.start_session, args=(tid,), daemon=True).start()
        self._post_log("[Session] Stream started (opr=2).")

    @on(Button.Pressed, "#sess-end")
    def do_end(self) -> None:
        tid = (self._session_data or {}).get("tid", 0)
        threading.Thread(target=self.dispatcher.end_session, args=(tid,), daemon=True).start()
        self._session_data = None; self._set_idle()
        self._post_log("[Session] Session ended (opr=0).")

    # ── Log ───────────────────────────────────────────────────────────────────

    def _post_log(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        try:
            self.query_one("#app-log", Log).write_line(f"[{ts}] {text}")
        except Exception:
            pass

    @on(Button.Pressed, "#log-export")
    def do_export(self) -> None:
        log_w = self.query_one("#app-log", Log)
        lines = getattr(log_w, "lines", [])
        ts    = datetime.now().strftime("%Y%m%d_%H%M%S")
        path  = os.path.join(os.path.dirname(__file__), f"limore_log_{ts}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(str(l) for l in lines))
        self._post_log(f"[System] Log exported → {path}")

    @on(Button.Pressed, "#log-clear")
    def do_clear(self) -> None:
        try: self.query_one("#app-log", Log).clear()
        except Exception: pass

    # ── Message handlers ──────────────────────────────────────────────────────

    def on_app_log(self, msg: AppLog) -> None:
        self._post_log(msg.text)

    def on_user_updated(self, msg: UserUpdated) -> None:
        self._update_user_bar(msg.data)

    def on_areas_loaded(self, msg: AreasLoaded) -> None:
        self._areas = msg.areas
        self._render_table(self._sort_mode)
        self._post_log(f"[Server] Loaded {len(msg.areas)} regions.")

    def on_session_ready(self, msg: SessionReady) -> None:
        self._session_data = msg.session
        self._set_connected(msg.session)
        ip   = msg.session.get("ip")
        port = msg.session.get("port")
        tid  = msg.session.get("tid", msg.session.get("task_id", 0))
        self._post_log(f"[Session] Server assigned → IP={ip}  Port={port}  tid={tid}")

        # ── Auto start stream (opr=2) immediately — same as official app ──────
        # Without this the server-side session times out after ~30s even when IP is ready.
        self._post_log("[Session] Auto-calling opr=2 to start stream...")
        threading.Thread(
            target=self._auto_start_stream, args=(tid,), daemon=True
        ).start()

        # update popup to "ready" then auto-dismiss after 1.5s
        if self._queue_modal is not None:
            try:
                self._queue_modal.set_ready()
            except Exception:
                pass
            def _auto_close():
                import time; time.sleep(1.5)
                self.call_from_thread(self._dismiss_queue_modal)
            threading.Thread(target=_auto_close, daemon=True).start()

        # WebSocket signaling
        wss = msg.session.get("wss", "")
        if wss:
            self._post_log(f"[WS] Connecting to signaling server...")
            threading.Thread(
                target=self.ws_client.connect, args=(wss, self.api.token), daemon=True
            ).start()
        else:
            self._post_log("[WS] No WSS URL in session — skipping WebSocket.")

    def _auto_start_stream(self, tid) -> None:
        """Called in background thread: sends opr=2 to actually begin the gaming stream."""
        import time
        time.sleep(0.5)   # tiny delay to let WebSocket handshake start first
        try:
            result = self.dispatcher.api.hang_up(opr=2, tid=int(tid) if tid else 0)
            code = result.get("code", -1)
            if code == 0:
                self._log("[Session] Stream started ✓ (opr=2 accepted)")
            else:
                self._log(f"[Session] opr=2 response: code={code} msg={result.get('msg','')}")
        except Exception as e:
            self._log(f"[Session] opr=2 error: {e}")

    def _dismiss_queue_modal(self) -> None:
        if self._queue_modal is not None:
            try:
                self._queue_modal.dismiss(None)
            except Exception:
                pass
            self._queue_modal = None

    def on_queue_pos(self, msg: QueuePos) -> None:
        if msg.pos >= 0:
            self._set_waiting(msg.pos)
            if self._queue_modal is not None:
                try:
                    self._queue_modal.update_position(msg.pos)
                except Exception:
                    pass
        else:
            self._set_idle()

    # ── Background helpers ────────────────────────────────────────────────────

    def _log(self, text: str) -> None:
        import threading as _threading
        if _threading.get_ident() == self._thread_id:
            # already on the Textual main thread — post directly
            self.post_message(AppLog(text))
        else:
            self.call_from_thread(self.post_message, AppLog(text))

    def _load_areas(self) -> None:
        def _t():
            try:
                r = self.api.get_areas()
                if r.get("code") == 0:
                    self.call_from_thread(self.post_message, AreasLoaded(r["data"]["list"]))
                else:
                    self._log(f"[Error] Areas: {r.get('msg')}")
            except Exception as e:
                self._log(f"[Error] Load areas: {e}")
        threading.Thread(target=_t, daemon=True).start()

    def _refresh_user(self) -> None:
        def _t():
            try:
                r = self.api.get_user_info()
                if r.get("code") == 0:
                    self.call_from_thread(self.post_message, UserUpdated(r["data"]))
            except Exception as e:
                self._log(f"[Error] Refresh: {e}")
        threading.Thread(target=_t, daemon=True).start()

    def _start_user_refresh(self) -> None:
        import time
        def _loop():
            while self._logged_in:
                time.sleep(60)
                if self._logged_in: self._refresh_user()
        threading.Thread(target=_loop, daemon=True).start()

    def action_refresh(self) -> None:
        self._refresh_user(); self._load_areas()


if __name__ == "__main__":
    LimoreApp().run()
