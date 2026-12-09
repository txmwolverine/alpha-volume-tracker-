#!/usr/bin/env python3
"""Binance Alpha watchlist, tradability alert, and cutoff projection Telegram bot."""

from __future__ import annotations

import argparse
import base64
import csv
import datetime
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

TOKEN_LIST_URL = (
    "https://www.binance.com/bapi/defi/v1/public/wallet-direct/"
    "buw/wallet/cex/alpha/all/token/list"
)
KLINES_URL_TEMPLATE = (
    "https://www.binance.com/bapi/defi/v1/public/alpha-trade/klines"
    "?symbol={pair}&interval={interval}&limit={limit}"
)
XDP_BASE_CONTRACT = "0x07b3d902783c3c12b077508c3b5c00113d1291d0"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; alpha_telegram_bot/2.0)",
    "Accept": "application/json",
}

_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _ORIG_GETADDRINFO(host, port, socket.AF_INET, type, proto, flags)


socket.getaddrinfo = _ipv4_getaddrinfo


class BinanceAPIError(RuntimeError):
    """Raised when the Binance API returns an error payload."""

    def __init__(self, code: str | None, message: str) -> None:
        self.code = code
        super().__init__(f"Binance API error (code={code}): {message}")


def fetch_json(url: str, retries: int = 3) -> dict | list:
    """Fetch and decode JSON from a URL with retries."""
    last_exc: Exception | None = None
    payload: dict | list | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=REQUEST_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status} from {url}")
                payload = json.loads(resp.read().decode("utf-8"))
                break
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"HTTP error {exc.code} fetching {url}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt == retries:
                raise RuntimeError(f"Network error fetching {url}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid JSON response from {url}: {exc}") from exc

    if payload is None and last_exc is not None:
        raise RuntimeError(f"Network error fetching {url}: {last_exc}") from last_exc

    if isinstance(payload, dict):
        success = payload.get("success")
        code = payload.get("code")
        if success is False or (code is not None and str(code) != "000000"):
            msg = payload.get("message") or payload.get("msg") or "Unknown API error"
            raise BinanceAPIError(str(code) if code is not None else None, msg)

    return payload


def load_state(path: str = STATE_FILE) -> dict:
    """Load persisted watchlist and checkpoint state."""
    if not os.path.exists(path):
        return {
            "last_update_id": 0,
            "history": [],
            "watchlist": {
                "XDP": {
                    "target": XDP_BASE_CONTRACT,
                    "tradable_notified": True,
                    "checkpoints": [],
                }
            },
        }
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    data.setdefault("history", [])
    return data


def save_state(state: dict, path: str = STATE_FILE) -> None:
    """Persist state to disk."""
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")


def find_token(tokens: list[dict], target: str) -> dict | None:
    """Find a token by contract address or symbol."""
    cleaned = target.strip()
    if cleaned.lower().startswith("0x"):
        addr_target = cleaned.lower()
        return next(
            (t for t in tokens if str(t.get("contractAddress", "")).lower() == addr_target),
            None,
        )

    sym_target = cleaned.upper()
    if sym_target == "XDP":
        addr_target = XDP_BASE_CONTRACT.lower()
        match = next(
            (t for t in tokens if str(t.get("contractAddress", "")).lower() == addr_target),
            None,
        )
        if match:
            return match

    return next(
        (t for t in tokens if str(t.get("symbol", "")).upper() == sym_target),
        None,
    )


def fetch_klines(alpha_id: str, interval: str = "1m", limit: int = 180) -> tuple[str, str, list[list]]:
    """Fetch klines for {alpha_id}USDT, falling back to {alpha_id}USDC if invalid symbol."""
    last_err: Exception | None = None
    for quote in ("USDT", "USDC"):
        pair = f"{alpha_id}{quote}"
        url = KLINES_URL_TEMPLATE.format(pair=pair, interval=interval, limit=limit)
        try:
            resp = fetch_json(url)
            candles = resp.get("data", []) if isinstance(resp, dict) else resp
            if isinstance(candles, list) and candles:
                return pair, quote, candles
        except BinanceAPIError as exc:
            last_err = exc
            if exc.code == "-1121":
                continue
            raise
    if last_err:
        raise last_err
    raise RuntimeError(f"No {interval} candle data returned for {alpha_id}USDT or {alpha_id}USDC.")


def sum_volumes(candles: list[list]) -> tuple[float, float]:
    """Sum token volume (index 5) and quote volume (index 7)."""
    return (
        sum(float(c[5]) for c in candles),
        sum(float(c[7]) for c in candles),
    )


def _urlopen_with_retry(req: urllib.request.Request, retries: int = 3) -> bytes:
    """Execute a urllib request with retries for transient TLS/network resets."""
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt == retries:
                raise
    raise RuntimeError(f"Request failed: {last_exc}")


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
    """Send a Markdown-formatted message via Telegram Bot API."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    data = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "Markdown",
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    result = json.loads(_urlopen_with_retry(req).decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")


def fetch_telegram_updates(bot_token: str, offset: int) -> list[dict]:
    """Fetch pending Telegram updates starting at offset."""
    url = f"https://api.telegram.org/bot{bot_token}/getUpdates?offset={offset}&timeout=0"
    req = urllib.request.Request(url)
    result = json.loads(_urlopen_with_retry(req).decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(f"Telegram getUpdates error: {result}")
    return result.get("result", [])


def parse_checkpoint_time(
    time_str: str | None,
    tz: datetime.timezone,
    base_dt: datetime.datetime | None = None,
) -> datetime.datetime:
    """Parse optional HH:MM (on base_dt/today in tz) or ISO timestamp, defaulting to now."""
    ref = base_dt or datetime.datetime.now(tz)
    if not time_str:
        return ref
    if "T" in time_str:
        return datetime.datetime.fromisoformat(time_str)
    hour, minute = map(int, time_str.split(":"))
    return ref.replace(hour=hour, minute=minute, second=0, microsecond=0)


def download_telegram_file(bot_token: str, file_id: str) -> tuple[bytes, str]:
    """Download a file from Telegram by file_id and return (bytes, extension)."""
    meta_url = f"https://api.telegram.org/bot{bot_token}/getFile?file_id={urllib.parse.quote(file_id)}"
    meta = json.loads(_urlopen_with_retry(urllib.request.Request(meta_url)).decode("utf-8"))
    if not meta.get("ok"):
        raise RuntimeError(f"Telegram getFile error: {meta}")
    file_path = meta["result"]["file_path"]
    ext = os.path.splitext(file_path)[1].lower() or ".jpg"
    dl_url = f"https://api.telegram.org/file/bot{bot_token}/{file_path}"
    return _urlopen_with_retry(urllib.request.Request(dl_url)), ext


def _normalize_hhmm(raw: str, ampm: str | None = None) -> str | None:
    """Validate and normalize a clock string into 24-hour HH:MM."""
    m = re.match(r"^(\d{1,2})[:.](\d{2})$", raw.strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if minute > 59:
        return None
    if ampm:
        tag = ampm.strip().upper()
        if hour < 1 or hour > 12:
            return None
        if tag == "PM" and hour != 12:
            hour += 12
        elif tag == "AM" and hour == 12:
            hour = 0
    elif hour > 23:
        return None
    return f"{hour:02d}:{minute:02d}"


def _parse_number_token(token: str) -> float | None:
    """Parse numeric token like '34,000', '$34.5K', or '1.2M'."""
    cleaned = token.strip().lstrip("$").replace(",", "").upper()
    mult = 1.0
    if cleaned.endswith("K"):
        mult = 1_000.0
        cleaned = cleaned[:-1]
    elif cleaned.endswith("M"):
        mult = 1_000_000.0
        cleaned = cleaned[:-1]
    if not re.match(r"^\d+(\.\d+)?$", cleaned):
        return None
    return float(cleaned) * mult


def extract_with_gemini(
    image_bytes: bytes,
    ext: str,
    watchlist_keys: list[str],
    hint_symbol: str | None,
    api_key: str,
) -> dict:
    """Extract coin symbol, cutoff, and HH:MM timestamp using Gemini Vision API."""
    mime = "image/png" if ext == ".png" else "image/jpeg"
    wl_str = ", ".join(watchlist_keys) if watchlist_keys else "any Binance Alpha coin"
    hint_line = f"User caption hint: {hint_symbol}\n" if hint_symbol else ""
    prompt = (
        "Read this Binance Alpha trading competition leaderboard screenshot.\n"
        f"Watched symbols: {wl_str}\n"
        f"{hint_line}"
        "Extract as JSON with keys:\n"
        '- "symbol": coin ticker string or null\n'
        '- "cutoff": numeric minimum winning cutoff/volume threshold (number, no commas) or null\n'
        '- "time_hhmm": 24-hour HH:MM time visible on the screenshot (check status bar clock or update timestamp) or null'
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime, "data": base64.b64encode(image_bytes).decode()}},
                ]
            }
        ],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    resp = json.loads(_urlopen_with_retry(req).decode("utf-8"))
    raw_text = resp["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(raw_text)
    if isinstance(parsed, list) and parsed:
        parsed = parsed[0]
    time_hhmm = _normalize_hhmm(str(parsed.get("time_hhmm"))) if parsed.get("time_hhmm") else None
    cutoff_val = float(parsed["cutoff"]) if parsed.get("cutoff") is not None else None
    sym = str(parsed["symbol"]).upper() if parsed.get("symbol") else hint_symbol
    return {"symbol": sym, "cutoff": cutoff_val, "time_hhmm": time_hhmm, "engine": "Gemini Vision"}


def extract_with_tesseract(
    image_bytes: bytes,
    ext: str,
    watchlist_keys: list[str],
    hint_symbol: str | None,
) -> dict:
    """Extract coin symbol, cutoff, and HH:MM timestamp using local tesseract OCR."""
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
            tf.write(image_bytes)
            tmp_path = tf.name
        proc = subprocess.run(
            ["tesseract", tmp_path, "stdout", "--psm", "6", "tsv"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"tesseract failed: {proc.stderr.strip()}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

    rows = list(csv.DictReader(io.StringIO(proc.stdout), delimiter="\t"))
    max_bottom = max(
        (int(r["top"]) + int(r["height"]) for r in rows if r.get("top", "").isdigit() and r.get("height", "").isdigit()),
        default=1000,
    )
    lines_map: dict[tuple[str, str, str], dict] = {}
    full_tokens: list[str] = []
    for r in rows:
        txt = (r.get("text") or "").strip()
        if not txt:
            continue
        full_tokens.append(txt)
        key = (r.get("block_num", "0"), r.get("par_num", "0"), r.get("line_num", "0"))
        entry = lines_map.setdefault(key, {"top": int(r.get("top", 0) or 0), "words": []})
        entry["words"].append(txt)

    line_items = sorted(
        ((v["top"], " ".join(v["words"])) for v in lines_map.values()),
        key=lambda item: item[0],
    )

    time_hhmm = None
    status_cutoff_y = max_bottom * 0.22
    time_re = re.compile(r"\b(\d{1,2}[:.]\d{2})\s*(AM|PM)?\b", re.IGNORECASE)
    for top_y, line_txt in line_items:
        m = time_re.search(line_txt)
        if m and top_y <= status_cutoff_y:
            time_hhmm = _normalize_hhmm(m.group(1), m.group(2))
            if time_hhmm:
                break
    if not time_hhmm:
        for _, line_txt in line_items:
            m = time_re.search(line_txt)
            if m:
                time_hhmm = _normalize_hhmm(m.group(1), m.group(2))
                if time_hhmm:
                    break

    detected_symbol = hint_symbol
    if not detected_symbol and watchlist_keys:
        joined_upper = " ".join(full_tokens).upper()
        for sym in watchlist_keys:
            if re.search(rf"\b{re.escape(sym.upper())}\b", joined_upper):
                detected_symbol = sym.upper()
                break
        if not detected_symbol and len(watchlist_keys) == 1:
            detected_symbol = watchlist_keys[0].upper()

    cue_re = re.compile(r"(min|cut|win|top|threshold|qualify|2,?000|vol|score|usdt|usdc)", re.IGNORECASE)
    num_re = re.compile(r"\$?\d[\d,]*(?:\.\d+)?[KkMm]?")
    cue_candidates: list[float] = []
    all_candidates: list[float] = []
    for _, line_txt in line_items:
        has_cue = bool(cue_re.search(line_txt))
        for raw_num in num_re.findall(line_txt):
            val = _parse_number_token(raw_num)
            if val is None or val < 100 or val in (2025.0, 2026.0, 2027.0):
                continue
            all_candidates.append(val)
            if has_cue and val != 2000.0:
                cue_candidates.append(val)

    cutoff_val = None
    if cue_candidates:
        cutoff_val = max(cue_candidates)
    elif all_candidates:
        cutoff_val = max(all_candidates)

    return {
        "symbol": detected_symbol,
        "cutoff": cutoff_val,
        "time_hhmm": time_hhmm,
        "engine": "Tesseract OCR",
    }


def parse_screenshot(
    image_bytes: bytes,
    ext: str,
    watchlist_keys: list[str],
    hint_symbol: str | None,
) -> dict:
    """Extract leaderboard data using Gemini Vision if configured, else Tesseract OCR."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key:
        try:
            return extract_with_gemini(image_bytes, ext, watchlist_keys, hint_symbol, api_key)
        except Exception:
            pass
    return extract_with_tesseract(image_bytes, ext, watchlist_keys, hint_symbol)


def record_checkpoint(
    state: dict,
    tokens: list[dict],
    key: str,
    cutoff: float,
    dt: datetime.datetime,
) -> str:
    """Store a checkpoint, recalibrate ratio if possible, and return confirmation text."""
    watchlist = state.setdefault("watchlist", {})
    if key not in watchlist:
        watchlist[key] = {"target": key, "tradable_notified": True, "checkpoints": []}

    cps = watchlist[key].setdefault("checkpoints", [])
    cps.append(
        {
            "timestamp_ms": int(dt.timestamp() * 1000),
            "iso": dt.isoformat(timespec="minutes"),
            "cutoff": cutoff,
        }
    )
    cps.sort(key=lambda c: c["timestamp_ms"])

    token = find_token(tokens, watchlist[key]["target"])
    ratio_note = ""
    if token and token.get("alphaId") and len(cps) >= 2:
        ratio = compute_calibrated_ratio(token["alphaId"], cps)
        if ratio is not None:
            history = state.setdefault("history", [])
            history.append(
                {
                    "symbol": key,
                    "timestamp_ms": cps[-1]["timestamp_ms"],
                    "ratio": round(ratio, 6),
                }
            )
            del history[:-100]
            ratio_note = (
                f"\nCalibrated ratio: `{ratio:.4f}` cutoff pts per `$1` volume "
                f"(learned from {len(history)} sample(s) total)."
            )
    return f"Logged checkpoint for *{key}*: `{cutoff:,.0f}` at `{dt.strftime('%H:%M')}`.{ratio_note}"


def compute_calibrated_ratio(
    alpha_id: str,
    checkpoints: list[dict],
) -> float | None:
    """Compute average cutoff-increase-per-USD ratio across consecutive checkpoints."""
    if len(checkpoints) < 2:
        return None
    _, _, candles_1h = fetch_klines(alpha_id, interval="1h", limit=24)
    ratios: list[float] = []
    for prev_cp, curr_cp in zip(checkpoints, checkpoints[1:]):
        delta_cutoff = curr_cp["cutoff"] - prev_cp["cutoff"]
        if delta_cutoff <= 0:
            continue
        window = [
            c
            for c in candles_1h
            if prev_cp["timestamp_ms"] <= int(c[0]) < curr_cp["timestamp_ms"]
        ]
        if not window:
            window = [
                c
                for c in candles_1h
                if int(c[6]) >= prev_cp["timestamp_ms"] and int(c[0]) <= curr_cp["timestamp_ms"]
            ]
        _, vol_usd = sum_volumes(window)
        if vol_usd > 0:
            ratios.append(delta_cutoff / vol_usd)
    if not ratios:
        return None
    return sum(ratios) / len(ratios)


def global_learned_ratio(state: dict) -> float | None:
    """Return average cutoff-per-USD ratio learned across past competitions."""
    history = state.get("history", [])
    ratios = [h["ratio"] for h in history if h.get("ratio", 0) > 0]
    if not ratios:
        return None
    return sum(ratios) / len(ratios)


def process_commands(
    bot_token: str,
    chat_id: str,
    state: dict,
    tokens: list[dict],
    tz: datetime.timezone,
) -> list[str]:
    """Process incoming Telegram commands from the authorized chat_id."""
    replies: list[str] = []
    offset = int(state.get("last_update_id", 0)) + 1
    updates = fetch_telegram_updates(bot_token, offset)
    watchlist = state.setdefault("watchlist", {})

    for upd in updates:
        state["last_update_id"] = max(int(state.get("last_update_id", 0)), int(upd["update_id"]))
        msg = upd.get("message") or {}
        if str(msg.get("chat", {}).get("id", "")) != str(chat_id):
            continue

        file_id = None
        if msg.get("photo"):
            file_id = msg["photo"][-1]["file_id"]
        elif (msg.get("document") or {}).get("mime_type", "").startswith("image/"):
            file_id = msg["document"]["file_id"]

        if file_id:
            caption = (msg.get("caption") or "").strip()
            hint_sym = caption.split()[0].upper() if caption else None
            try:
                img_bytes, ext = download_telegram_file(bot_token, file_id)
                parsed = parse_screenshot(img_bytes, ext, list(watchlist.keys()), hint_sym)
            except Exception as exc:
                replies.append(f"Could not read screenshot: `{exc}`\nUse `/log SYMBOL CUTOFF [HH:MM]` instead.")
                continue

            state["pending_screenshot"] = {
                "symbol": parsed.get("symbol"),
                "cutoff": parsed.get("cutoff"),
                "time_hhmm": parsed.get("time_hhmm"),
                "msg_date": msg.get("date"),
            }
            sym_disp = parsed["symbol"] or "Not detected"
            cut_disp = f"{parsed['cutoff']:,.0f}" if parsed.get("cutoff") is not None else "Not detected"
            time_disp = parsed.get("time_hhmm") or "Not detected"
            fix_sym = parsed["symbol"] or "SYMBOL"
            fix_cut = f"{int(parsed['cutoff'])}" if parsed.get("cutoff") is not None else "CUTOFF"
            fix_time = parsed.get("time_hhmm") or "HH:MM"
            replies.append(
                f"📸 *Screenshot Read ({parsed.get('engine', 'OCR')}):*\n"
                f"• Coin: *{sym_disp}*\n"
                f"• Cutoff: `{cut_disp}`\n"
                f"• Time: `{time_disp}`\n\n"
                f"Reply `/confirm` (or `yes`) to save & calibrate, `/cancel` to discard, "
                f"or `/log {fix_sym} {fix_cut} {fix_time}` to adjust."
            )
            continue

        text = (msg.get("text") or "").strip()
        if not text:
            continue

        lower_text = text.lower()
        if lower_text in ("confirm", "yes", "ok") or lower_text.startswith("/confirm"):
            pending = state.get("pending_screenshot")
            if not pending:
                replies.append("No pending screenshot to confirm. Send a screenshot or use `/log SYMBOL CUTOFF [HH:MM]`.")
                continue

            parts = text.split()
            key = pending.get("symbol")
            cutoff = pending.get("cutoff")
            time_hhmm = pending.get("time_hhmm")

            if len(parts) == 2 and parts[1].replace(",", "").replace(".", "", 1).isdigit():
                cutoff = float(parts[1].replace(",", ""))
            elif len(parts) == 3:
                cutoff = float(parts[1].replace(",", ""))
                time_hhmm = parts[2]
            elif len(parts) >= 4:
                key = parts[1].upper()
                cutoff = float(parts[2].replace(",", ""))
                time_hhmm = parts[3]

            if not key or cutoff is None:
                replies.append("Missing coin or cutoff. Please use `/log SYMBOL CUTOFF [HH:MM]`.")
                continue

            base_dt = (
                datetime.datetime.fromtimestamp(int(pending["msg_date"]), tz=tz)
                if pending.get("msg_date")
                else None
            )
            dt = parse_checkpoint_time(time_hhmm, tz, base_dt=base_dt)
            state.pop("pending_screenshot", None)
            replies.append(record_checkpoint(state, tokens, key, float(cutoff), dt))
            continue

        if lower_text == "/cancel":
            if state.pop("pending_screenshot", None) is not None:
                replies.append("Cancelled pending screenshot.")
            else:
                replies.append("Nothing pending to cancel.")
            continue

        if not text.startswith("/"):
            continue

        parts = text.split()
        cmd = parts[0].split("@")[0].lower()

        if cmd == "/watch" and len(parts) >= 2:
            target = parts[1]
            token = find_token(tokens, target)
            key = (token.get("symbol") if token else target).upper()
            watchlist[key] = {
                "target": target,
                "tradable_notified": False,
                "checkpoints": [],
            }
            status_note = "found on Binance Alpha" if token else "not in token list yet (will keep checking)"
            replies.append(f"Added *{key}* to watchlist ({status_note}).")

        elif cmd == "/unwatch" and len(parts) >= 2:
            key = parts[1].upper()
            if key in watchlist:
                del watchlist[key]
                replies.append(f"Removed *{key}* from watchlist.")
            else:
                replies.append(f"*{key}* is not in your watchlist.")

        elif cmd == "/log" and len(parts) >= 3:
            key = parts[1].upper()
            try:
                cutoff = float(parts[2].replace(",", ""))
                dt = parse_checkpoint_time(parts[3] if len(parts) >= 4 else None, tz)
            except ValueError:
                replies.append("Usage: `/log SYMBOL CUTOFF [HH:MM]` (e.g. `/log XDP 34000 17:00`)")
                continue
            state.pop("pending_screenshot", None)
            replies.append(record_checkpoint(state, tokens, key, cutoff, dt))

        elif cmd in ("/list", "/status"):
            if not watchlist:
                replies.append("Watchlist is empty. Use `/watch SYMBOL` to add a coin.")
            else:
                lines = ["*Active Watchlist:*"]
                for key, info in watchlist.items():
                    cps = info.get("checkpoints", [])
                    cp_txt = f" | Last cutoff: `{cps[-1]['cutoff']:,.0f}`" if cps else ""
                    lines.append(f"- *{key}* (`{info['target']}`){cp_txt}")
                replies.append("\n".join(lines))

        elif cmd == "/help":
            replies.append(
                "*Available Commands:*\n"
                "`/watch SYMBOL_OR_0X` — Watch coin & alert when tradable\n"
                "`/unwatch SYMBOL` — Stop watching coin\n"
                "`/log SYMBOL CUTOFF [HH:MM]` — Log leaderboard cutoff\n"
                "`/confirm` — Confirm detected screenshot values\n"
                "`/list` — Show active watchlist\n"
                "Or send a leaderboard screenshot photo directly!"
            )

    return replies


def build_coin_report(
    key: str,
    info: dict,
    tokens: list[dict],
    tz: datetime.timezone,
    fallback_ratio: float | None = None,
) -> str | None:
    """Check tradability and build volume/projection report for one watched coin."""
    token = find_token(tokens, info["target"])
    if not token or token.get("offline") or token.get("offsell"):
        return None

    alpha_id = token.get("alphaId")
    if not alpha_id:
        return None

    try:
        pair, quote, candles_1m = fetch_klines(alpha_id, interval="1m", limit=180)
    except BinanceAPIError as exc:
        if exc.code == "-1121":
            return None
        raise

    just_became_tradable = not info.get("tradable_notified", False)
    info["tradable_notified"] = True

    vol_1h_tok, vol_1h_usd = sum_volumes(candles_1m[-60:])
    vol_2h_tok, vol_2h_usd = sum_volumes(candles_1m[-120:])
    vol_3h_tok, vol_3h_usd = sum_volumes(candles_1m[-180:])

    latest_price = float(candles_1m[-1][4])
    now_str = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")
    coin_name = token.get("name") or token.get("symbol") or key
    symbol = token.get("symbol") or key
    price_str = f"${latest_price:,.8f}".rstrip("0").rstrip(".")

    header = (
        f"🟢 *{coin_name} ({symbol}) IS NOW TRADABLE!* — `{pair}`"
        if just_became_tradable
        else f"*{coin_name} ({symbol})* — `{pair}`"
    )

    lines = [
        header,
        f"Time: `{now_str}` | Price: `{price_str}`",
        "",
        f"*1h Vol:* {vol_1h_tok:,.0f} {symbol} (`${vol_1h_usd:,.2f} {quote}`)",
        f"*2h Vol:* {vol_2h_tok:,.0f} {symbol} (`${vol_2h_usd:,.2f} {quote}`)",
        f"*3h Vol:* {vol_3h_tok:,.0f} {symbol} (`${vol_3h_usd:,.2f} {quote}`)",
    ]

    checkpoints = info.get("checkpoints", [])
    if checkpoints:
        ratio = compute_calibrated_ratio(alpha_id, checkpoints)
        ratio_src = "coin-calibrated"
        if ratio is None and fallback_ratio is not None:
            ratio = fallback_ratio
            ratio_src = "historical avg"
        last_cp = checkpoints[-1]
        if ratio is not None:
            _, _, candles_1h = fetch_klines(alpha_id, interval="1h", limit=24)
            since_candles = [c for c in candles_1h if int(c[6]) >= last_cp["timestamp_ms"]]
            _, since_usd = sum_volumes(since_candles)
            est_inc = since_usd * ratio
            proj = last_cp["cutoff"] + est_inc
            lines.extend(
                [
                    "",
                    f"*Leaderboard Projection ({ratio_src}):*",
                    f"Last Cutoff: `{last_cp['cutoff']:,.0f}` | Vol since: `${since_usd:,.2f}`",
                    f"Est. Cutoff: *~{proj:,.0f}* (+{est_inc:,.0f})",
                ]
            )

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Binance Alpha Telegram Watchlist Bot")
    parser.add_argument("--tz-offset", type=float, default=float(os.getenv("TZ_OFFSET_HOURS", "6")))
    parser.add_argument("--dry-run", action="store_true", help="Print messages without sending")
    args = parser.parse_args()

    tz = datetime.timezone(datetime.timedelta(hours=args.tz_offset))
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    try:
        state = load_state()
        token_resp = fetch_json(TOKEN_LIST_URL)
        tokens = token_resp.get("data", []) if isinstance(token_resp, dict) else token_resp

        messages: list[str] = []
        if not args.dry_run and bot_token and chat_id:
            messages.extend(process_commands(bot_token, chat_id, state, tokens, tz))

        fallback_ratio = global_learned_ratio(state)
        for key, info in state.get("watchlist", {}).items():
            report = build_coin_report(key, info, tokens, tz, fallback_ratio=fallback_ratio)
            if report:
                messages.append(report)

        if not args.dry_run:
            if not bot_token or not chat_id:
                print("Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set.", file=sys.stderr)
                return 1
            for msg in messages:
                send_telegram_message(bot_token, chat_id, msg)
            save_state(state)
            print(f"Sent {len(messages)} Telegram message(s).")
            return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print("\n\n---\n\n".join(messages) if messages else "No tradable coins in watchlist.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
