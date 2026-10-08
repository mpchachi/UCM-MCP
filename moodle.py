"""Minimal async client for the Moodle Web Services REST API (UCM Campus Virtual)."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent
ENV_FILE = PROJECT_DIR / ".env"
CACHE_DIR = PROJECT_DIR / ".cache"

load_dotenv(ENV_FILE)

DEFAULT_URL = "https://cvdof.ucm.es/moodle"


class MoodleError(Exception):
    def __init__(self, errorcode: str, message: str, function: str = ""):
        self.errorcode = errorcode
        hint = ""
        if errorcode in ("invalidtoken", "accessexception") or "token" in errorcode:
            hint = " (¿token caducado o inválido? Vuelve a ejecutar: uv run get_token.py)"
        super().__init__(f"[{function}] {errorcode}: {message}{hint}")


def flatten(params: Any, prefix: str = "") -> dict[str, str]:
    """Flatten nested dicts/lists into Moodle's courseids[0]=1&options[0][name]=x form."""
    out: dict[str, str] = {}
    if isinstance(params, dict):
        items = params.items()
    elif isinstance(params, (list, tuple)):
        items = enumerate(params)
    else:
        if isinstance(params, bool):
            params = int(params)
        return {prefix: "" if params is None else str(params)}
    for key, value in items:
        out.update(flatten(value, f"{prefix}[{key}]" if prefix else str(key)))
    return out


class Moodle:
    def __init__(self, url: str | None = None, token: str | None = None):
        self.url = (url or os.getenv("MOODLE_URL") or DEFAULT_URL).rstrip("/")
        self.token = token or os.getenv("MOODLE_TOKEN", "")
        self.cache_ttl = int(os.getenv("MOODLE_CACHE_TTL", "3600"))
        self.download_dir = Path(
            os.path.expanduser(os.getenv("MOODLE_DOWNLOAD_DIR", "~/ucm-campus"))
        )
        self._client: httpx.AsyncClient | None = None
        self._userid: int | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=60, follow_redirects=True)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ---------- core call ----------

    async def call(self, function: str, params: dict | None = None, cache: bool = False,
                   refresh: bool = False) -> Any:
        if not self.token:
            raise MoodleError("notoken", "MOODLE_TOKEN no está definido en .env", function)
        params = params or {}
        key = self._cache_key(function, params)
        if cache and not refresh:
            hit = self._cache_get(key)
            if hit is not None:
                return hit

        data = {
            "wstoken": self.token,
            "wsfunction": function,
            "moodlewsrestformat": "json",
            **flatten(params),
        }
        resp = await self.client.post(f"{self.url}/webservice/rest/server.php", data=data)
        resp.raise_for_status()
        try:
            result = resp.json()
        except json.JSONDecodeError as e:
            raise MoodleError("invalidjson", resp.text[:300], function) from e
        if isinstance(result, dict) and "exception" in result:
            raise MoodleError(result.get("errorcode", "unknown"), result.get("message", ""), function)

        if cache:
            self._cache_set(key, result)
        return result

    async def site_info(self, refresh: bool = False) -> dict:
        return await self.call("core_webservice_get_site_info", cache=True, refresh=refresh)

    async def userid(self) -> int:
        if self._userid is None:
            self._userid = int((await self.site_info())["userid"])
        return self._userid

    # ---------- files ----------

    def is_moodle_url(self, url: str) -> bool:
        """Only ever attach the token to URLs on our own Moodle host."""
        base = httpx.URL(self.url)
        target = httpx.URL(url)
        return target.scheme == "https" and target.host == base.host

    def authed_file_url(self, url: str) -> str:
        if not self.is_moodle_url(url):
            raise ValueError(f"URL fuera de {self.url}; no se envía el token: {url}")
        u = httpx.URL(url)
        # The mobile app uses webservice/pluginfile.php for token auth.
        path = u.path
        if "/pluginfile.php" in path and "/webservice/pluginfile.php" not in path:
            path = path.replace("/pluginfile.php", "/webservice/pluginfile.php", 1)
        return str(u.copy_with(path=path).copy_merge_params({"token": self.token}))

    # ---------- disk cache ----------

    @staticmethod
    def _cache_key(function: str, params: dict) -> str:
        raw = function + json.dumps(params, sort_keys=True, default=str)
        return f"{function}-{hashlib.sha256(raw.encode()).hexdigest()[:16]}"

    def _cache_get(self, key: str) -> Any:
        path = CACHE_DIR / f"{key}.json"
        try:
            entry = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return None
        if time.time() - entry["ts"] > self.cache_ttl:
            return None
        return entry["data"]

    def _cache_set(self, key: str, data: Any) -> None:
        CACHE_DIR.mkdir(exist_ok=True)
        (CACHE_DIR / f"{key}.json").write_text(json.dumps({"ts": time.time(), "data": data}))


# ---------- formatting helpers ----------

_WEEKDAYS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def fmt_ts(ts: int | None) -> str | None:
    if not ts:
        return None
    dt = datetime.fromtimestamp(int(ts))
    return f"{_WEEKDAYS[dt.weekday()]} {dt:%d/%m/%Y %H:%M}"


def clean_html(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", text)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr)>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "• ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()
