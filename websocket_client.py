import asyncio
import threading
import json
from typing import Callable, Optional

try:
    import websockets
    HAS_WEBSOCKETS = True
except ImportError:
    HAS_WEBSOCKETS = False


class WebSocketClient:
    def __init__(self, log_fn: Callable[[str], None] = print):
        self.log = log_fn
        self.ws = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self.connected = False
        self.on_message: Optional[Callable[[dict], None]] = None

    def connect(self, wss_url: str, token: str):
        if not HAS_WEBSOCKETS:
            self.log("[WS] websockets package not available.")
            return
        self._thread = threading.Thread(
            target=self._run_loop, args=(wss_url, token), daemon=True
        )
        self._thread.start()

    def _run_loop(self, wss_url: str, token: str):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._connect(wss_url, token))

    async def _connect(self, wss_url: str, token: str):
        headers = {"x-token": token}
        try:
            self.log(f"[WS] Connecting to {wss_url}")
            async with websockets.connect(wss_url, extra_headers=headers) as ws:
                self.ws = ws
                self.connected = True
                self.log("[WS] Connected to signaling server.")
                async for message in ws:
                    try:
                        data = json.loads(message)
                        self.log(f"[WS] Received: {data}")
                        if self.on_message:
                            self.on_message(data)
                    except Exception as e:
                        self.log(f"[WS] Parse error: {e}")
        except Exception as e:
            self.log(f"[WS] Connection error: {e}")
            self.connected = False

    def send(self, data: dict):
        if self.ws and self.loop and self.connected:
            asyncio.run_coroutine_threadsafe(
                self.ws.send(json.dumps(data)), self.loop
            )

    def disconnect(self):
        self.connected = False
        if self.ws and self.loop:
            asyncio.run_coroutine_threadsafe(self.ws.close(), self.loop)
        self.log("[WS] Disconnected.")
