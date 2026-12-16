"""Встроенный HTTP-сервер Telegram Mini App для выбора обложек через covers.musichoarders.xyz.

Реализует официальный Remote protocol (`remote.port=browser`) сайта covers.musichoarders.xyz:
  - Открывает официальный сайт во фрейме Telegram Mini App (или в браузере).
  - Отображает видимую атрибуцию `https://covers.musichoarders.xyz` (согласно п. 0.5 Decorum).
  - При клике пользователя на обложку получает `postMessage` (`type: "pick"`),
    проверяет одноразовый токен сессии `sid` и подпись Telegram `initData`,
    передаёт выбранную обложку в бота и автоматически закрывает Mini App.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, parse_qsl, quote, urlparse

import h11

log = logging.getLogger(__name__)

DEFAULT_MH_SOURCES = "amazonmusic,applemusic,deezer,qobuz,spotify,tidal"
MAX_BODY_BYTES = 65536


def verify_telegram_init_data(init_data: str, bot_token: str, owner_id: int) -> bool:
    """Проверяет HMAC-SHA256 подпись Telegram.WebApp.initData и ID владельца."""
    if not init_data or not bot_token:
        return False
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", "")
        if not received_hash:
            return False

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return False

        user_raw = parsed.get("user")
        if not user_raw:
            return False
        user_obj = json.loads(user_raw)
        return int(user_obj.get("id", 0)) == int(owner_id)
    except Exception as exc:
        log.warning("Ошибка проверки Telegram initData: %s", exc)
        return False


def _render_picker_html(sid: str, artist: str, album: str, sources: str) -> str:
    """Формирует HTML-страницу Telegram Mini App с интеграцией covers.musichoarders.xyz."""
    label = f"{artist} — {album}".strip(" —") or "релиз"
    remote_text = f"NaviSan • Нажмите на обложку для выбора ({label})"

    base_params = [
        ("remote.port", "browser"),
        ("remote.agent", "NaviSan/1.0"),
        ("remote.text", remote_text),
        ("sources", sources or DEFAULT_MH_SOURCES),
    ]
    if artist:
        base_params.append(("artist", artist))
    if album:
        base_params.append(("album", album))

    qs_encoded = "&".join(f"{quote(k)}={quote(v)}" for k, v in base_params)
    mh_base_url = f"https://covers.musichoarders.xyz/?{qs_encoded}"

    # Прямая ссылка без remote.port для открытия в обычной вкладке при необходимости
    plain_params = [("sources", sources or DEFAULT_MH_SOURCES)]
    if artist:
        plain_params.append(("artist", artist))
    if album:
        plain_params.append(("album", album))
    plain_url = "https://covers.musichoarders.xyz/?" + "&".join(
        f"{quote(k)}={quote(v)}" for k, v in plain_params
    )

    js_config = json.dumps(
        {
            "sid": sid,
            "mhUrl": mh_base_url,
        },
        ensure_ascii=False,
    )

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
  <title>NaviSan — Выбор обложки</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    html, body {{
      width: 100%;
      height: 100%;
      overflow: hidden;
      background: var(--tg-theme-bg-color, #141417);
      color: var(--tg-theme-text-color, #e8e8ec);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      display: flex;
      flex-direction: column;
    }}
    .bar {{
      height: 32px;
      min-height: 32px;
      padding: 0 12px;
      background: var(--tg-theme-secondary-bg-color, #1e1e24);
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 12px;
      gap: 8px;
    }}
    .bar a {{
      color: var(--tg-theme-link-color, #6ab2f2);
      text-decoration: none;
      white-space: nowrap;
    }}
    .bar .attrib {{
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      opacity: 0.85;
    }}
    iframe {{
      flex: 1;
      width: 100%;
      border: 0;
      background: #141417;
    }}
    .overlay {{
      position: fixed;
      inset: 0;
      background: rgba(15, 15, 20, 0.82);
      display: none;
      align-items: center;
      justify-content: center;
      flex-direction: column;
      gap: 10px;
      z-index: 100;
      font-size: 15px;
      font-weight: 500;
      text-align: center;
      padding: 20px;
    }}
    .overlay.visible {{ display: flex; }}
  </style>
</head>
<body>
  <div class="bar">
    <span class="attrib">Powered by <a href="{html.escape(plain_url)}" target="_blank" rel="noopener noreferrer">https://covers.musichoarders.xyz</a></span>
    <a href="#" id="popupBtn" title="Открыть в отдельном окне">↗ Окно</a>
  </div>
  <iframe id="mhFrame" allow="clipboard-read; clipboard-write" referrerpolicy="origin"></iframe>
  <div class="overlay" id="overlay">⏳ Отправляю выбранную обложку в NaviSan…</div>

  <script>
    const CFG = {js_config};
    const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
    if (tg) {{
      try {{
        tg.ready();
        tg.expand();
      }} catch (_) {{}}
    }}

    const theme = (tg && tg.colorScheme === "light") ? "light" : "dark";
    const fullMhUrl = CFG.mhUrl + "&theme=" + encodeURIComponent(theme);
    const frame = document.getElementById("mhFrame");
    const overlay = document.getElementById("overlay");
    let popupWin = null;
    let picking = false;

    frame.src = fullMhUrl;

    document.getElementById("popupBtn").addEventListener("click", (ev) => {{
      ev.preventDefault();
      popupWin = window.open(fullMhUrl, "mh_picker");
    }});

    function sendToChild(payload) {{
      try {{
        if (frame && frame.contentWindow) {{
          frame.contentWindow.postMessage(payload, "*");
        }}
      }} catch (_) {{}}
      try {{
        if (popupWin && !popupWin.closed) {{
          popupWin.postMessage(payload, "*");
        }}
      }} catch (_) {{}}
    }}

    window.addEventListener("message", async (event) => {{
      if (event.origin !== "https://covers.musichoarders.xyz") return;
      let msg = event.data;
      if (typeof msg === "string") {{
        try {{ msg = JSON.parse(msg); }} catch (_) {{ return; }}
      }}
      if (!msg || typeof msg !== "object" || msg.type !== "pick") return;
      if (picking) return;
      picking = true;

      overlay.textContent = "⏳ Отправляю выбранную обложку в NaviSan…";
      overlay.classList.add("visible");
      sendToChild({{ type: "text", text: "NaviSan • Сохраняю выбранную обложку…" }});

      try {{
        const resp = await fetch("/api/pick", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            sid: CFG.sid,
            initData: (tg && tg.initData) ? tg.initData : "",
            pick: msg
          }})
        }});
        const res = await resp.json().catch(() => ({{}}));
        if (!resp.ok || !res.ok) {{
          const errText = res.error || ("Ошибка сервера (" + resp.status + ")");
          picking = false;
          overlay.classList.remove("visible");
          sendToChild({{ type: "error", text: errText }});
          if (tg && tg.showAlert) tg.showAlert(errText);
          return;
        }}

        overlay.textContent = "✅ Обложка отправлена в бота!";
        sendToChild({{ type: "close" }});
        try {{ if (popupWin && !popupWin.closed) popupWin.close(); }} catch (_) {{}}
        if (tg) {{
          setTimeout(() => {{ try {{ tg.close(); }} catch (_) {{}} }}, 150);
        }} else {{
          setTimeout(() => {{ try {{ window.close(); }} catch (_) {{}} }}, 300);
        }}
      }} catch (err) {{
        picking = false;
        overlay.classList.remove("visible");
        const errMsg = "Сетевая ошибка связи с ботом: " + (err && err.message ? err.message : err);
        sendToChild({{ type: "error", text: errMsg }});
        if (tg && tg.showAlert) tg.showAlert(errMsg);
      }}
    }});
  </script>
</body>
</html>
"""


PickCallback = Callable[[str, dict[str, Any]], Awaitable[tuple[bool, str]]]


class WebAppServer:
    """Минималистичный HTTP/1.1 сервер на базе asyncio + h11."""

    def __init__(
        self,
        *,
        port: int,
        bot_token: str,
        owner_id: int,
        on_pick: PickCallback,
    ) -> None:
        self.port = port
        self.bot_token = bot_token
        self.owner_id = owner_id
        self.on_pick = on_pick
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, host="0.0.0.0", port=self.port)
        log.info("Mini App HTTP-сервер запущен на 0.0.0.0:%d", self.port)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = h11.Connection(h11.SERVER)
        req: h11.Request | None = None
        body_chunks: list[bytes] = []
        body_len = 0

        try:
            while True:
                event = conn.next_event()
                if event is h11.NEED_DATA:
                    data = await asyncio.wait_for(reader.read(16384), timeout=15.0)
                    conn.receive_data(data)
                    continue

                if isinstance(event, h11.Request):
                    req = event
                elif isinstance(event, h11.Data):
                    body_len += len(event.data)
                    if body_len > MAX_BODY_BYTES:
                        await self._send_json(conn, writer, 413, {"ok": False, "error": "Payload too large"})
                        return
                    body_chunks.append(event.data)
                elif isinstance(event, h11.EndOfMessage):
                    if req is not None:
                        await self._dispatch(conn, writer, req, b"".join(body_chunks))
                    return
                elif isinstance(event, h11.ConnectionClosed):
                    return
        except asyncio.TimeoutError:
            pass
        except Exception as exc:
            log.debug("HTTP соединение закрыто с ошибкой: %s", exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _send_response(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        status: int,
        content_type: str,
        body: bytes,
    ) -> None:
        headers = [
            ("Content-Type", content_type),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("Connection", "close"),
        ]
        writer.write(conn.send(h11.Response(status_code=status, headers=headers)))
        writer.write(conn.send(h11.Data(data=body)))
        writer.write(conn.send(h11.EndOfMessage()))
        await writer.drain()

    async def _send_json(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        status: int,
        payload: dict[str, Any],
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await self._send_response(conn, writer, status, "application/json; charset=utf-8", raw)

    async def _dispatch(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        req: h11.Request,
        body: bytes,
    ) -> None:
        method = req.method.decode("ascii", errors="ignore").upper()
        target = req.target.decode("utf-8", errors="replace")
        parsed = urlparse(target)
        path = parsed.path

        if method == "GET" and path == "/health":
            await self._send_json(conn, writer, 200, {"ok": True, "service": "navisan-webapp"})
            return

        if method == "GET" and path in ("/", "/picker"):
            qs = parse_qs(parsed.query)
            sid = (qs.get("sid", [""])[0] or "").strip()
            artist = (qs.get("artist", [""])[0] or "").strip()
            album = (qs.get("album", [""])[0] or "").strip()
            sources = (qs.get("sources", [DEFAULT_MH_SOURCES])[0] or DEFAULT_MH_SOURCES).strip()

            if not sid:
                await self._send_response(
                    conn,
                    writer,
                    400,
                    "text/plain; charset=utf-8",
                    "Отсутствует токен сессии (откройте страницу через кнопку в Telegram-боте NaviSan).".encode("utf-8"),
                )
                return

            page = _render_picker_html(sid=sid, artist=artist, album=album, sources=sources)
            await self._send_response(conn, writer, 200, "text/html; charset=utf-8", page.encode("utf-8"))
            return

        if method == "POST" and path == "/api/pick":
            try:
                data = json.loads(body.decode("utf-8"))
            except Exception:
                await self._send_json(conn, writer, 400, {"ok": False, "error": "Некорректный JSON"})
                return

            sid = str(data.get("sid") or "").strip()
            init_data = str(data.get("initData") or "").strip()
            pick = data.get("pick")

            if not sid or not isinstance(pick, dict):
                await self._send_json(conn, writer, 400, {"ok": False, "error": "Отсутствуют параметры sid/pick"})
                return

            # Если запрос пришёл внутри Telegram Mini App (initData присутствует) — проверяем криптоподпись и OWNER_ID
            if init_data and not verify_telegram_init_data(init_data, self.bot_token, self.owner_id):
                await self._send_json(conn, writer, 403, {"ok": False, "error": "Недействительная подпись Telegram WebApp"})
                return

            ok, msg = await self.on_pick(sid, pick)
            status_code = 200 if ok else 400
            await self._send_json(conn, writer, status_code, {"ok": ok, "error": None if ok else msg})
            return

        await self._send_json(conn, writer, 404, {"ok": False, "error": "Not found"})
