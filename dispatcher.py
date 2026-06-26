import time
import threading
from typing import Callable, Optional
from api import LimoreAPI


class DispatcherManager:
    POLL_INTERVAL = 3
    QUEUE_REFRESH = 30

    def __init__(self, api: LimoreAPI, log_fn: Callable[[str], None] = print):
        self.api = api
        self.log = log_fn
        self.task_id: Optional[str] = None
        self.session_data: Optional[dict] = None
        self.running = False
        self._poll_thread: Optional[threading.Thread] = None
        self._queue_thread: Optional[threading.Thread] = None
        self.on_session_ready: Optional[Callable[[dict], None]] = None
        self.on_queue_update: Optional[Callable[[int, dict], None]] = None
        self.queue_position: int = -1
        self._areas_cache: list = []
        self._retry_count = 0
        self.MAX_RETRIES = 5

    def connect(self, area_code: int, config_id: int, cost_type: int = 2, cost_scope: int = 1) -> bool:
        try:
            self.log(f"[Dispatcher] Requesting session — area={area_code}, config={config_id}, cost_type={cost_type}")
            result = self.api.create_session(area_code, config_id, cost_type, cost_scope)
            if result.get("code") == 0:
                self.task_id = str(result.get("data", ""))
                self.log(f"[Dispatcher] Task ID: {self.task_id}")
                self._start_polling()
                return True
            else:
                msg = result.get("msg", "Unknown error")
                self.log(f"[Dispatcher] Failed to create session: {msg}")
                return False
        except Exception as e:
            self.log(f"[Dispatcher] Connection error: {e}")
            return False

    def monitor(self) -> bool:
        """Poll the account's current active session without creating a new one.
        Used when the official app already created a queue entry — we just track it."""
        try:
            self.log("[Monitor] Checking for existing active session on account...")
            data = self.api.get_dispatcher_status(task_id=None)
            if data.get("code") == 0:
                session = data.get("data", {})
                pos = self._extract_pos(session)
                ip  = session.get("ip", "")
                if ip:
                    # Already ready!
                    self.session_data = session
                    self.log(f"[Monitor] Session already active! IP={ip}")
                    if self.on_session_ready:
                        self.on_session_ready(session)
                    return True
                elif pos >= 0 or session:
                    # Queue is active — start polling it
                    self.task_id = None   # poll without task_id
                    self.log(f"[Monitor] Found active queue. Position: {pos}")
                    self._start_polling()
                    return True
                else:
                    self.log("[Monitor] No active session found. Use the official app to join a queue first.")
                    return False
            else:
                self.log(f"[Monitor] No active session: code={data.get('code')} {data.get('msg','')}")
                return False
        except Exception as e:
            self.log(f"[Monitor] Error: {e}")
            return False

    def cancel(self):
        self.running = False
        try:
            result = self.api.cancel_session()
            self.log(f"[Dispatcher] Session cancelled: {result}")
        except Exception as e:
            self.log(f"[Dispatcher] Cancel error: {e}")
        self.task_id = None
        self.session_data = None
        self.queue_position = -1

    def start_session(self, tid: int = 0):
        try:
            result = self.api.hang_up(opr=2, tid=tid)
            self.log(f"[Dispatcher] Session started (opr=2): {result}")
        except Exception as e:
            self.log(f"[Dispatcher] Hang-up start error: {e}")

    def end_session(self, tid: int = 0):
        try:
            result = self.api.hang_up(opr=0, tid=tid)
            self.log(f"[Dispatcher] Session ended (opr=0): {result}")
        except Exception as e:
            self.log(f"[Dispatcher] Hang-up end error: {e}")

    def _start_polling(self):
        self.running = True
        self._retry_count = 0
        self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._poll_thread.start()

    # All known field names the API might use for queue position
    _POS_FIELDS = ("line", "queue_line", "line_num", "position",
                   "queue_position", "queue_num", "rank", "sort")

    @staticmethod
    def _extract_pos(session: dict) -> int:
        """Return queue position from session dict, trying all known field names."""
        for key in DispatcherManager._POS_FIELDS:
            val = session.get(key)
            if val is not None:
                try:
                    return int(val)
                except (TypeError, ValueError):
                    pass
        return -1

    def _poll_loop(self):
        self.log("[Dispatcher] Polling for session...")
        first_poll = True
        while self.running:
            try:
                data = self.api.get_dispatcher_status(self.task_id)
                if data.get("code") == 0:
                    session = data.get("data", {})
                    # Log raw keys on first poll so we can see the actual field names
                    if first_poll:
                        first_poll = False
                        keys_preview = {k: v for k, v in session.items()
                                        if k not in ("ip", "wss", "token")}
                        self.log(f"[Dispatcher] Poll data keys: {keys_preview}")
                    ip  = session.get("ip", "")
                    pos = self._extract_pos(session)
                    if ip:
                        self.session_data = session
                        self.running = False
                        self.log(f"[Dispatcher] Session ready! IP={ip} Port={session.get('port')}")
                        if self.on_session_ready:
                            self.on_session_ready(session)
                        return
                    else:
                        if pos != self.queue_position:
                            prev = self.queue_position
                            self.queue_position = pos
                            if prev >= 0 and pos >= 0:
                                jump = prev - pos
                                self.log(f"[Queue] {prev} → {pos}  (−{jump} jump, poll={self.POLL_INTERVAL}s)")
                            else:
                                self.log(f"[Queue] Position: {pos}")
                            if self.on_queue_update:
                                self.on_queue_update(pos, session)
                else:
                    self.log(f"[Dispatcher] Poll returned code={data.get('code')}: {data.get('msg')}")
            except Exception as e:
                self._retry_count += 1
                self.log(f"[Dispatcher] Poll error ({self._retry_count}/{self.MAX_RETRIES}): {e}")
                if self._retry_count >= self.MAX_RETRIES:
                    self.log("[Dispatcher] Max retries reached. Stopping poll.")
                    self.running = False
                    return
            time.sleep(self.POLL_INTERVAL)

    def start_queue_refresh(self, callback: Callable[[list], None]):
        self._queue_callback = callback
        t = threading.Thread(target=self._queue_refresh_loop, daemon=True)
        t.start()

    def _queue_refresh_loop(self):
        while True:
            try:
                data = self.api.get_areas(config_id=0)
                if data.get("code") == 0:
                    areas = data.get("data", {}).get("list", [])
                    self._areas_cache = areas
                    if hasattr(self, "_queue_callback"):
                        self._queue_callback(areas)
            except Exception as e:
                pass
            time.sleep(self.QUEUE_REFRESH)
