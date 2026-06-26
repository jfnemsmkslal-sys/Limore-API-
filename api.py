import requests
import os
import json
import hashlib
import platform
import subprocess
import uuid as _uuid_mod

BASE_URL    = "https://cpc.limorecloud.com"
TOKEN_FILE  = os.path.join(os.path.dirname(__file__), "token.txt")
CONFIG_FILE = os.path.join(os.path.dirname(__file__), "config.json")


def _get_machine_uuid() -> str:
    """Derive a stable 16-char hex UUID from this PC, or generate and persist one."""
    raw = None

    if platform.system() == "Windows":
        # Windows: read MachineGuid from registry
        try:
            out = subprocess.check_output(
                ["reg", "query",
                 r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Cryptography",
                 "/v", "MachineGuid"],
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).decode(errors="ignore")
            for line in out.splitlines():
                if "MachineGuid" in line:
                    raw = line.split()[-1].strip()
                    break
        except Exception:
            pass

    elif platform.system() == "Linux":
        # Linux: /etc/machine-id or dbus machine-id
        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            if os.path.exists(path):
                try:
                    with open(path, "r") as f:
                        raw = f.read().strip()
                    break
                except Exception:
                    pass

    elif platform.system() == "Darwin":
        # macOS: IOPlatformSerialNumber
        try:
            out = subprocess.check_output(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                stderr=subprocess.DEVNULL, timeout=5,
            ).decode(errors="ignore")
            for line in out.splitlines():
                if "IOPlatformSerialNumber" in line:
                    raw = line.split("=")[-1].strip().strip('"')
                    break
        except Exception:
            pass

    if raw:
        # Deterministic 16-char hex derived from machine identifier
        return hashlib.md5(raw.encode()).hexdigest()[:16]

    # Fallback: generate a random UUID once and save it
    fallback_file = os.path.join(os.path.dirname(__file__), ".device_id")
    if os.path.exists(fallback_file):
        try:
            with open(fallback_file, "r") as f:
                existing = f.read().strip()
                if len(existing) == 16:
                    return existing
        except Exception:
            pass
    new_id = _uuid_mod.uuid4().hex[:16]
    try:
        with open(fallback_file, "w") as f:
            f.write(new_id)
    except Exception:
        pass
    return new_id


def load_config() -> dict:
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                # If no uuid saved yet, auto-detect
                if not data.get("x_uuid"):
                    data["x_uuid"] = _get_machine_uuid()
                    save_config(data)
                return {"x_version": "1.1.8", "x_client": "2", **data}
        except Exception:
            pass
    # First run — auto-detect and save
    cfg = {
        "x_uuid":    _get_machine_uuid(),
        "x_version": "1.1.8",
        "x_client":  "2",
    }
    save_config(cfg)
    return cfg


def save_config(cfg: dict) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def load_token() -> str:
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def save_token(token: str):
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(token.strip())


class LimoreAPI:
    def __init__(self, token: str = ""):
        self.token = token
        self.session = requests.Session()
        self._cfg = load_config()
        self._apply_headers()

    def _apply_headers(self) -> None:
        self.session.headers.update({
            "x-version":       self._cfg["x_version"],
            "x-client":        self._cfg["x_client"],
            "x-uuid":          self._cfg["x_uuid"],
            "User-Agent":      "okhttp/4.8.0",
            "Accept-Encoding": "gzip",
        })

    def update_device(self, x_uuid: str, x_version: str = "") -> None:
        self._cfg["x_uuid"] = x_uuid.strip()
        if x_version.strip():
            self._cfg["x_version"] = x_version.strip()
        save_config(self._cfg)
        self._apply_headers()

    def get_uuid(self) -> str:
        return self._cfg["x_uuid"]

    def get_version(self) -> str:
        return self._cfg["x_version"]

    def _headers(self) -> dict:
        h = {
            "x-version":       self._cfg["x_version"],
            "x-client":        self._cfg["x_client"],
            "x-uuid":          self._cfg["x_uuid"],
            "User-Agent":      "okhttp/4.8.0",
            "Accept-Encoding": "gzip",
        }
        if self.token:
            h["x-token"] = self.token
        return h

    def set_token(self, token: str):
        self.token = token

    def get_user_info(self) -> dict:
        resp = self.session.get(
            f"{BASE_URL}/user/v1/info",
            headers=self._headers(),
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def get_areas(self, config_id: int = 0) -> dict:
        resp = self.session.get(
            f"{BASE_URL}/pc/v2/area",
            params={"config_id": config_id},
            headers=self._headers(),
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def get_dispatcher_status(self, task_id: str = None) -> dict:
        params = {}
        if task_id:
            params["task_id"] = task_id
        resp = self.session.get(
            f"{BASE_URL}/api/v2/dispatcher/client/",
            params=params,
            headers=self._headers(),
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def create_session(self, area_code: int, config_id: int,
                       cost_type: int = 2, cost_scope: int = 1) -> dict:
        payload = {
            "account_type":          0,
            "areas":                 [area_code],
            "config_id":             config_id,
            "conn_type":             0,
            "cost_scope":            cost_scope,
            "cost_type":             cost_type,
            "desktop_plan":          1,
            "game_id":               0,
            "official_account_boot": False,
            "roomId":                0,
        }
        headers = self._headers()
        headers["Content-Type"] = "application/json"
        resp = self.session.post(
            f"{BASE_URL}/api/v2/dispatcher/client/",
            params={"version": "2.1.0.0"},
            json=payload,
            headers=headers,
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def cancel_session(self) -> dict:
        resp = self.session.delete(
            f"{BASE_URL}/api/v2/dispatcher/client/",
            params={"version": "2.1.0.0", "delay_ms": 0, "error_code": 0},
            headers=self._headers(),
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def hang_up(self, opr: int, tid: int = 0) -> dict:
        headers = self._headers()
        headers["Content-Type"] = "application/json"
        resp = self.session.put(
            f"{BASE_URL}/api/v2/dispatcher/client/hang_up",
            json={"opr": opr, "tid": tid},
            headers=headers,
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()
