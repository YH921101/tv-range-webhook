"""Discord への送信（旧 Render から移植）。再試行・送信間隔・フォーラム投稿・画像添付・1,800字分割。"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlsplit

import httpx

from . import config

_LOCK = asyncio.Lock()
_WEBHOOK_GUILDS: Dict[str, str] = {}


async def _request_with_retry(client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> Optional[httpx.Response]:
    last: Optional[httpx.Response] = None
    for attempt in range(config.DISCORD_MAX_RETRIES):
        try:
            resp = await client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            print("discord request error: " + type(exc).__name__)
            await asyncio.sleep(config.DISCORD_BASE_DELAY_SECONDS * (2 ** attempt))
            continue
        last = resp
        if resp.status_code == 429:
            await asyncio.sleep(_retry_after(resp))
            continue
        if resp.status_code >= 500:
            await asyncio.sleep(config.DISCORD_BASE_DELAY_SECONDS * (2 ** attempt))
            continue
        return resp
    return last


def _retry_after(resp: httpx.Response) -> float:
    try:
        return float(resp.json().get("retry_after", 1.0)) + 0.2
    except Exception:  # noqa: BLE001
        pass
    try:
        return float(resp.headers.get("Retry-After", "1")) + 0.2
    except ValueError:
        return 1.2


def split_message(message: str, max_chars: int = 1800) -> List[str]:
    parts: List[str] = []
    buf = ""
    for line in message.split("\n"):
        while len(line) > max_chars:
            if buf:
                parts.append(buf)
                buf = ""
            parts.append(line[:max_chars])
            line = line[max_chars:]
        if len(buf) + len(line) + 1 > max_chars:
            if buf:
                parts.append(buf)
            buf = line
        else:
            buf = line if not buf else buf + "\n" + line
    if buf:
        parts.append(buf)
    return parts


def truncate_thread_name(name: str, max_len: int = 100) -> str:
    return name if len(name) <= max_len else name[: max_len - 1] + "…"


async def _webhook_guild(client: httpx.AsyncClient, webhook_url: str) -> Optional[str]:
    """Execute Webhook messages often omit guild_id; read webhook metadata once."""
    parsed = urlsplit(webhook_url)
    if parsed.scheme != "https" or parsed.hostname not in ("discord.com", "discordapp.com", "canary.discord.com", "ptb.discord.com"):
        return None
    parts = parsed.path.rstrip("/").split("/")
    if len(parts) < 5 or not parts[-2].isdigit():
        return None
    webhook_id = parts[-2]
    if webhook_id in _WEBHOOK_GUILDS:
        return _WEBHOOK_GUILDS[webhook_id]
    response = await _request_with_retry(client, "GET", webhook_url)
    if response is not None and response.status_code == 200:
        try:
            guild = str(response.json().get("guild_id") or "")
        except ValueError:
            return None
        if guild.isdigit():
            _WEBHOOK_GUILDS[webhook_id] = guild
            return guild
    return None


async def post(webhook_url: str, message: str, thread_name: Optional[str] = None,
               attachment: Optional[Dict[str, Any]] = None, *, checkpoint: Optional[Dict[str, Any]] = None,
               on_progress: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None) -> Optional[str]:
    """通常チャンネルにもフォーラムにも使える。フォーラムなら thread_name を渡す。
    戻り値：全パート送信後の最初の投稿URL。失敗時はNone。"""
    if not webhook_url:
        return None
    chunks = split_message(message)
    state = checkpoint if checkpoint is not None else {}
    url_out = state.get("message_url")
    thread_id = state.get("thread_id")
    async with _LOCK:
        async with httpx.AsyncClient(timeout=30) as client:
            for i, chunk in enumerate(chunks):
                if i < state.get("next_chunk", 0):
                    continue
                payload: Dict[str, Any] = {"content": chunk, "allowed_mentions": {"parse": []}}
                params: Dict[str, Any] = {"wait": "true"}
                if thread_id:
                    params["thread_id"] = thread_id
                elif thread_name and i == 0:
                    payload["thread_name"] = truncate_thread_name(thread_name)
                if i == 0 and attachment:
                    files = {"files[0]": (attachment["filename"], attachment["data"], attachment.get("content_type", "image/png"))}
                    data = {"payload_json": json.dumps(payload, ensure_ascii=False)}
                    resp = await _request_with_retry(client, "POST", webhook_url, params=params, data=data, files=files)
                else:
                    resp = await _request_with_retry(client, "POST", webhook_url, params=params, json=payload)
                if resp is None or resp.status_code >= 400:
                    detail = "no response" if resp is None else "%d %s" % (resp.status_code, resp.text[:200])
                    print("discord post failed: " + detail)
                    return None
                if not url_out:
                    try:
                        j = resp.json()
                        if not j.get("guild_id"):
                            guild = await _webhook_guild(client, webhook_url)
                            if guild:
                                j["guild_id"] = guild
                        url_out = _message_url(j)
                        if thread_name and not thread_id:
                            thread_id = str(j.get("channel_id") or "") or None
                    except Exception:  # noqa: BLE001
                        return None
                if not url_out or (thread_name and not thread_id):
                    return None
                state.update(next_chunk=i + 1, message_url=url_out, thread_id=thread_id)
                if on_progress:
                    await on_progress(state)
                await asyncio.sleep(config.DISCORD_SEND_SPACING_SECONDS)
    return url_out


def thread_id_from_url(url: Optional[str]) -> Optional[str]:
    """スレッドの URL からスレッド ID を取り出す（/channels/<guild>/<thread>/<message>）。"""
    if not url:
        return None
    parts = [p for p in str(url).split("/") if p]
    return parts[-2] if len(parts) >= 2 and parts[-2].isdigit() else None


async def post_in_thread(webhook_url: str, thread_id: str, message: str) -> Optional[str]:
    """既にあるスレッドに追記する。銘柄ごとの記録を1本にまとめるため。"""
    if not webhook_url or not thread_id:
        return None
    return await post(webhook_url, message, checkpoint={"thread_id": thread_id})


def _message_url(j: Dict[str, Any]) -> Optional[str]:
    guild = j.get("guild_id")
    channel = j.get("channel_id")
    mid = j.get("id")
    if channel and mid:
        return "https://discord.com/channels/%s/%s/%s" % (guild or "@me", channel, mid)
    return None


async def error(message: str) -> None:
    """エラーの知らせ。ここが黙ると異常に気づけないので、通常チャンネルとして
    送って通らなかったときはフォーラムの形でもう一度だけ試す。"""
    url = config.DISCORD_WEBHOOK_URL_ERROR
    if not url:
        print("error channel not configured: " + message[:200])
        return
    try:
        if await post(url, message):
            return
        print("error channel: 通常チャンネルとして送れず。フォーラムとして再試行")
        await post(url, message, thread_name="エラー " + _now_hm())
    except Exception as exc:  # noqa: BLE001
        print("error channel post failed: " + str(exc))


def _now_hm() -> str:
    from datetime import datetime
    return datetime.now(config.JST).strftime("%m-%d %H:%M")
