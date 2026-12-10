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
import time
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
MACOS_OCR_BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "macos_ocr")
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


def fetch_json(url: str, retries: int = 4) -> dict | list:
    """Fetch and decode JSON from a URL with retries."""
    last_exc: Exception | None = None
    payload: dict | list | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=REQUEST_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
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


def fetch_klines(
    alpha_id: str,
    interval: str = "1m",
    limit: int = 180,
    preferred_quote: str | None = None,
) -> tuple[str, str, list[list]]:
    """Fetch klines for {alpha_id}USDT or {alpha_id}USDC, trying preferred_quote first."""
    quotes = ("USDC", "USDT") if preferred_quote == "USDC" else ("USDT", "USDC")
    last_err: Exception | None = None
    for quote in quotes:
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


def _urlopen_with_retry(req: urllib.request.Request, retries: int = 3, timeout: int = 15) -> bytes:
    """Execute a urllib request with retries for transient TLS/network resets."""
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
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


def fetch_telegram_updates(bot_token: str, offset: int, timeout: int = 0) -> list[dict]:
    """Fetch pending Telegram updates starting at offset."""
    url = f"https://api.telegram.org/bot{bot_token}/getUpdates?offset={offset}&timeout={timeout}"
    req = urllib.request.Request(url)
    result = json.loads(_urlopen_with_retry(req, timeout=timeout + 15).decode("utf-8"))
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


def _extract_from_lines(
    line_items: list[tuple[float, str]],
    status_cutoff_y: float,
    watchlist_keys: list[str],
    hint_symbol: str | None,
    engine: str,
) -> dict:
    """Shared parser extracting symbol, cutoff, and HH:MM from OCR lines."""
    time_hhmm = None
    time_re = re.compile(r"\b(\d{1,2}[:.]\d{2})\s*(AM|PM|A\.M\.|P\.M\.)?\b", re.IGNORECASE)
    for top_y, line_txt in line_items:
        m = time_re.search(line_txt)
        if m and top_y <= status_cutoff_y:
            ampm = m.group(2).replace(".", "") if m.group(2) else None
            time_hhmm = _normalize_hhmm(m.group(1), ampm)
            if time_hhmm:
                break
    if not time_hhmm:
        for _, line_txt in line_items:
            m = time_re.search(line_txt)
            if m:
                ampm = m.group(2).replace(".", "") if m.group(2) else None
                time_hhmm = _normalize_hhmm(m.group(1), ampm)
                if time_hhmm:
                    break

    detected_symbol = hint_symbol
    if not detected_symbol and watchlist_keys:
        joined_upper = " ".join(txt for _, txt in line_items).upper()
        for sym in watchlist_keys:
            if re.search(rf"\b{re.escape(sym.upper())}\b", joined_upper):
                detected_symbol = sym.upper()
                break
        if not detected_symbol and len(watchlist_keys) == 1:
            detected_symbol = watchlist_keys[0].upper()

    cue_re = re.compile(r"(min|cut|win|top|threshold|qualify|2,?000|vol|score|usdt|usdc)", re.IGNORECASE)
    num_re = re.compile(r"\$?\d[\d,]*(?:\.\d+)?[KkMm]?")
    cue_candidates: list[float] = []
    moderate_candidates: list[float] = []
    all_candidates: list[float] = []
    for _, line_txt in line_items:
        cleaned_line = time_re.sub(" ", line_txt)
        has_cue = bool(cue_re.search(cleaned_line))
        for raw_num in num_re.findall(cleaned_line):
            val = _parse_number_token(raw_num)
            if val is None or val < 100 or val in (2025.0, 2026.0, 2027.0):
                continue
            all_candidates.append(val)
            if val <= 10_000_000:
                moderate_candidates.append(val)
            if has_cue and val != 2000.0 and val <= 10_000_000:
                cue_candidates.append(val)

    cutoff_val = None
    if cue_candidates:
        cutoff_val = max(cue_candidates)
    elif moderate_candidates:
        cutoff_val = max(moderate_candidates)
    elif all_candidates:
        cutoff_val = max(all_candidates)

    return {
        "symbol": detected_symbol,
        "cutoff": cutoff_val,
        "time_hhmm": time_hhmm,
        "engine": engine,
    }


def extract_with_macos_vision(
    image_bytes: bytes,
    ext: str,
    watchlist_keys: list[str],
    hint_symbol: str | None,
) -> dict:
    """Extract leaderboard data using compiled macOS Vision OCR helper."""
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
            tf.write(image_bytes)
            tmp_path = tf.name
        proc = subprocess.run(
            [MACOS_OCR_BIN, tmp_path],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"macos_ocr failed: {proc.stderr.strip()}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

    line_items: list[tuple[float, str]] = []
    for row in proc.stdout.splitlines():
        if "\t" not in row:
            continue
        top_str, txt = row.split("\t", 1)
        line_items.append((float(top_str), txt.strip()))

    return _extract_from_lines(line_items, 0.22, watchlist_keys, hint_symbol, "macOS Vision OCR")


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
    for r in rows:
        txt = (r.get("text") or "").strip()
        if not txt:
            continue
        key = (r.get("block_num", "0"), r.get("par_num", "0"), r.get("line_num", "0"))
        entry = lines_map.setdefault(key, {"top": int(r.get("top", 0) or 0), "words": []})
        entry["words"].append(txt)

    line_items = sorted(
        ((float(v["top"]), " ".join(v["words"])) for v in lines_map.values()),
        key=lambda item: item[0],
    )
    return _extract_from_lines(line_items, max_bottom * 0.22, watchlist_keys, hint_symbol, "Tesseract OCR")


def parse_screenshot(
    image_bytes: bytes,
    ext: str,
    watchlist_keys: list[str],
    hint_symbol: str | None,
) -> dict:
    """Extract leaderboard data using Gemini Vision, macOS Vision OCR, or Tesseract."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key:
        try:
            return extract_with_gemini(image_bytes, ext, watchlist_keys, hint_symbol, api_key)
        except Exception:
            pass
    if sys.platform == "darwin" and os.path.exists(MACOS_OCR_BIN):
        return extract_with_macos_vision(image_bytes, ext, watchlist_keys, hint_symbol)
    return extract_with_tesseract(image_bytes, ext, watchlist_keys, hint_symbol)


def parse_natural_log(
    text: str,
    watchlist_keys: list[str],
    active_symbol: str | None,
) -> dict | None:
    """Parse plain-English messages like 'now cutoff is 30,000 and it's 5pm'."""
    if not text or text.startswith("/"):
        return None

    lower = text.lower()
    has_intent = any(w in lower for w in ("cutoff", "cut off", "cut-off", "score", "threshold", "winner", "min"))
    time_re = re.compile(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(a\.?m\.?|p\.?m\.?)\b|\b([01]?\d|2[0-3]):([0-5]\d)\b", re.IGNORECASE)
    time_hhmm = None
    stripped_text = text

    m = time_re.search(text)
    if m:
        if m.group(1):
            hh = int(m.group(1))
            mm = int(m.group(2) or 0)
            ampm = m.group(3).replace(".", "").upper()
            time_hhmm = _normalize_hhmm(f"{hh}:{mm:02d}", ampm)
        else:
            time_hhmm = _normalize_hhmm(f"{int(m.group(4))}:{int(m.group(5)):02d}")
        stripped_text = text[:m.start()] + " " + text[m.end():]

    num_re = re.compile(r"\$?\d[\d,]*(?:\.\d+)?[KkMm]?")
    numbers = []
    for raw in num_re.findall(stripped_text):
        val = _parse_number_token(raw)
        if val is not None and val >= 100:
            numbers.append(val)

    if not numbers or (not has_intent and time_hhmm is None):
        return None

    symbol = None
    upper_text = text.upper()
    for key in watchlist_keys:
        if re.search(rf"\b{re.escape(key.upper())}\b", upper_text):
            symbol = key.upper()
            break
    if not symbol and active_symbol and active_symbol.upper() in [k.upper() for k in watchlist_keys]:
        symbol = active_symbol.upper()
    elif not symbol and len(watchlist_keys) == 1:
        symbol = watchlist_keys[0].upper()

    return {"symbol": symbol, "cutoff": numbers[0], "time_hhmm": time_hhmm}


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

    token = find_token(tokens, watchlist[key]["target"])
    cps = watchlist[key].setdefault("checkpoints", [])
    cp_entry = {
        "timestamp_ms": int(dt.timestamp() * 1000),
        "iso": dt.isoformat(timespec="minutes"),
        "cutoff": cutoff,
    }
    if token:
        if token.get("price"):
            cp_entry["price"] = token["price"]
        if token.get("volume24h"):
            cp_entry["token_list_vol24h"] = token["volume24h"]
    cps.append(cp_entry)
    cps.sort(key=lambda c: c["timestamp_ms"])
    state["active_symbol"] = key
    state["last_logged_symbol"] = key

    ratio_note = ""
    if token and token.get("alphaId") and len(cps) >= 2:
        pref_q = watchlist[key].get("quote_asset")
        ratio = compute_calibrated_ratio(token["alphaId"], cps, preferred_quote=pref_q)
        if ratio is not None:
            prev_cp, curr_cp = cps[-2], cps[-1]
            delta_cutoff = curr_cp["cutoff"] - prev_cp["cutoff"]
            delta_usd = sum_volume_between(
                token["alphaId"], prev_cp["timestamp_ms"], curr_cp["timestamp_ms"], preferred_quote=pref_q
            )
            history = state.setdefault("history", [])
            history.append(
                {
                    "symbol": key,
                    "timestamp_ms": curr_cp["timestamp_ms"],
                    "delta_cutoff": round(delta_cutoff, 2),
                    "delta_usd": round(delta_usd, 2),
                    "ratio": round(ratio, 6),
                }
            )
            del history[:-100]
            ratio_note = (
                f"\nWindow vol: `${delta_usd:,.2f}` | Calibrated ratio: `{ratio:.4f}` cutoff pts per `$1` "
                f"(learned from {len(history)} sample(s) total)."
            )
    return (
        f"Logged checkpoint for *{key}*: `{cutoff:,.0f}` at `{dt.strftime('%H:%M')}`.{ratio_note}\n"
        f"_(Send `/delete` or `/delete {key}` to remove this entry.)_"
    )


def delete_last_checkpoint(state: dict, key: str | None = None) -> str:
    """Delete the most recent checkpoint for key (or last_logged_symbol)."""
    watchlist = state.get("watchlist", {})
    target_key = key.upper() if key else state.get("last_logged_symbol")
    if not target_key or target_key not in watchlist:
        for sym, info in watchlist.items():
            if info.get("checkpoints"):
                target_key = sym
                break
    if not target_key or target_key not in watchlist:
        return "No saved checkpoint found to delete."

    cps = watchlist[target_key].get("checkpoints", [])
    if not cps:
        return f"No checkpoints saved for *{target_key}*."

    removed = cps.pop()
    history = state.get("history", [])
    if history and history[-1].get("symbol") == target_key and history[-1].get("timestamp_ms") == removed["timestamp_ms"]:
        history.pop()
    return f"Deleted *{target_key}* checkpoint: `{removed['cutoff']:,.0f}` at `{removed['iso']}`."


def sum_volume_between(
    alpha_id: str,
    start_ms: int,
    end_ms: int,
    preferred_quote: str | None = None,
) -> float:
    """Sum quote USD volume between two epoch-ms timestamps using 5m (<=30h) or 1h candles."""
    if end_ms <= start_ms:
        return 0.0
    now_ms = int(time.time() * 1000)
    age_hours = (now_ms - start_ms) / 3_600_000.0
    if age_hours <= 29.0:
        _, _, candles = fetch_klines(alpha_id, interval="5m", limit=360, preferred_quote=preferred_quote)
    else:
        _, _, candles = fetch_klines(alpha_id, interval="1h", limit=168, preferred_quote=preferred_quote)

    window = [
        c
        for c in candles
        if start_ms <= ((int(c[0]) + int(c[6])) / 2.0) <= end_ms
    ]
    _, vol_usd = sum_volumes(window)
    return vol_usd


def compute_calibrated_ratio(
    alpha_id: str,
    checkpoints: list[dict],
    preferred_quote: str | None = None,
) -> float | None:
    """Compute average cutoff-increase-per-USD ratio across consecutive checkpoints."""
    if len(checkpoints) < 2:
        return None
    ratios: list[float] = []
    for prev_cp, curr_cp in zip(checkpoints, checkpoints[1:]):
        delta_cutoff = curr_cp["cutoff"] - prev_cp["cutoff"]
        if delta_cutoff <= 0:
            continue
        vol_usd = sum_volume_between(
            alpha_id, prev_cp["timestamp_ms"], curr_cp["timestamp_ms"], preferred_quote=preferred_quote
        )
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
    poll_timeout: int = 0,
) -> tuple[list[str], bool]:
    """Process incoming Telegram commands; return (replies, trigger_now)."""
    replies: list[str] = []
    trigger_now = False
    offset = int(state.get("last_update_id", 0)) + 1
    updates = fetch_telegram_updates(bot_token, offset, timeout=poll_timeout)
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
            cleared = (
                state.pop("pending_screenshot", None) is not None
                or state.pop("pending_log", None) is not None
            )
            replies.append("Cancelled pending item." if cleared else "Nothing pending to cancel.")
            continue

        if state.get("pending_log") and not text.startswith("/"):
            cand_sym = text.strip().upper()
            if cand_sym in watchlist:
                plog = state.pop("pending_log")
                base_dt = (
                    datetime.datetime.fromtimestamp(int(plog["msg_date"]), tz=tz)
                    if plog.get("msg_date")
                    else None
                )
                dt = parse_checkpoint_time(plog.get("time_hhmm"), tz, base_dt=base_dt)
                replies.append(record_checkpoint(state, tokens, cand_sym, float(plog["cutoff"]), dt))
                continue

        if not text.startswith("/"):
            nat = parse_natural_log(text, list(watchlist.keys()), state.get("active_symbol"))
            if nat:
                base_dt = (
                    datetime.datetime.fromtimestamp(int(msg["date"]), tz=tz)
                    if msg.get("date")
                    else None
                )
                if nat["symbol"]:
                    dt = parse_checkpoint_time(nat["time_hhmm"], tz, base_dt=base_dt)
                    replies.append(record_checkpoint(state, tokens, nat["symbol"], float(nat["cutoff"]), dt))
                else:
                    state["pending_log"] = {
                        "cutoff": nat["cutoff"],
                        "time_hhmm": nat["time_hhmm"],
                        "msg_date": msg.get("date"),
                    }
                    coins = ", ".join(f"`{k}`" for k in watchlist.keys()) or "`XDP`"
                    t_disp = nat["time_hhmm"] or "now"
                    replies.append(
                        f"Got cutoff `{nat['cutoff']:,.0f}` at `{t_disp}`.\n"
                        f"Which coin is this for? Reply with the symbol ({coins})."
                    )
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
            state["active_symbol"] = key
            status_note = "found on Binance Alpha" if token else "not in token list yet (will keep checking)"
            replies.append(f"Added *{key}* to watchlist ({status_note}).")

        elif cmd == "/unwatch" and len(parts) >= 2:
            key = parts[1].upper()
            if key in watchlist:
                del watchlist[key]
                if state.get("active_symbol") == key:
                    state.pop("active_symbol", None)
                replies.append(f"Removed *{key}* from watchlist.")
            else:
                replies.append(f"*{key}* is not in your watchlist.")

        elif cmd == "/active" and len(parts) >= 2:
            key = parts[1].upper()
            if key in watchlist:
                state["active_symbol"] = key
                replies.append(f"Active coin set to *{key}*.")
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
            state.pop("pending_log", None)
            replies.append(record_checkpoint(state, tokens, key, cutoff, dt))

        elif cmd in ("/delete", "/undo"):
            target_key = parts[1].upper() if len(parts) >= 2 else None
            replies.append(delete_last_checkpoint(state, target_key))

        elif cmd == "/now":
            trigger_now = True

        elif cmd == "/interval" and len(parts) >= 2:
            try:
                mins = max(1, int(parts[1]))
                state["alert_interval_min"] = mins
                replies.append(f"Volume alert interval set to every *{mins}* minute(s).")
            except ValueError:
                replies.append("Usage: `/interval 15` (minutes)")

        elif cmd in ("/list", "/status"):
            if not watchlist:
                replies.append("Watchlist is empty. Use `/watch SYMBOL` to add a coin.")
            else:
                active = state.get("active_symbol")
                lines = ["*Active Watchlist:*"]
                for key, info in watchlist.items():
                    cps = info.get("checkpoints", [])
                    cp_txt = f" | Last cutoff: `{cps[-1]['cutoff']:,.0f}`" if cps else ""
                    act_txt = " _(active)_" if active == key else ""
                    lines.append(f"- *{key}* (`{info['target']}`){cp_txt}{act_txt}")
                replies.append("\n".join(lines))

        elif cmd == "/help":
            replies.append(
                "*Available Commands:*\n"
                "`/watch SYMBOL_OR_0X` — Watch coin & alert when tradable\n"
                "`/unwatch SYMBOL` — Stop watching coin\n"
                "`/log SYMBOL CUTOFF [HH:MM]` — Log leaderboard cutoff\n"
                "`/delete [SYMBOL]` — Delete last logged checkpoint\n"
                "`/active SYMBOL` — Set default coin for plain text logs\n"
                "`/now` — Send live volume report right now\n"
                "`/interval MIN` — Set periodic alert interval\n"
                "`/list` — Show active watchlist\n\n"
                "*Or just type naturally:*\n"
                "`Cutoff is 30,000 and it's 5 PM`\n"
                "Or send a leaderboard screenshot photo!"
            )

    return replies, trigger_now


def _fmt_ampm(dt: datetime.datetime) -> str:
    """Format datetime as e.g. '4:00 PM' without leading zero."""
    return dt.strftime("%I:%M %p").lstrip("0")


def build_coin_report(
    key: str,
    info: dict,
    tokens: list[dict],
    tz: datetime.timezone,
    fallback_ratio: float | None = None,
) -> str | None:
    """Check tradability and build clock-hour volume/projection report for one watched coin."""
    token = find_token(tokens, info["target"])
    if not token or token.get("offline") or token.get("offsell"):
        return None

    alpha_id = token.get("alphaId")
    if not alpha_id:
        return None

    try:
        pair, quote, candles_1h = fetch_klines(
            alpha_id, interval="1h", limit=3, preferred_quote=info.get("quote_asset")
        )
    except BinanceAPIError as exc:
        if exc.code == "-1121":
            return None
        raise
    info["quote_asset"] = quote

    just_became_tradable = not info.get("tradable_notified", False)
    info["tradable_notified"] = True

    now_dt = datetime.datetime.now(tz)
    now_ms = int(now_dt.timestamp() * 1000)
    latest_price = float(candles_1h[-1][4])
    now_str = f"{now_dt.strftime('%Y-%m-%d')} {_fmt_ampm(now_dt)} {now_dt.tzname()}"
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
    ]

    for c in candles_1h[-3:]:
        start_dt = datetime.datetime.fromtimestamp(int(c[0]) / 1000, tz=tz)
        end_dt = start_dt + datetime.timedelta(hours=1)
        is_live = int(c[6]) > now_ms
        end_label = f"{_fmt_ampm(now_dt)} (live)" if is_live else _fmt_ampm(end_dt)
        tok_vol = float(c[5])
        usd_vol = float(c[7])
        lines.append(
            f"*{_fmt_ampm(start_dt)} – {end_label}:* {tok_vol:,.0f} {symbol} (`${usd_vol:,.2f} {quote}`)"
        )

    checkpoints = info.get("checkpoints", [])
    if checkpoints:
        ratio = compute_calibrated_ratio(alpha_id, checkpoints, preferred_quote=quote)
        ratio_src = "coin-calibrated"
        if ratio is None and fallback_ratio is not None:
            ratio = fallback_ratio
            ratio_src = "historical avg"
        last_cp = checkpoints[-1]
        if ratio is not None:
            since_usd = sum_volume_between(
                alpha_id, last_cp["timestamp_ms"], now_ms, preferred_quote=quote
            )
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


def run_poll_loop(bot_token: str, chat_id: str, tz: datetime.timezone, default_interval_min: int) -> int:
    """Continuously long-poll Telegram for instant replies and send periodic alerts."""
    state = load_state()
    state.setdefault("alert_interval_min", default_interval_min)
    cached_tokens: list[dict] = []
    last_token_fetch = 0.0
    last_report_ts = float(state.get("last_report_ts") or time.time())

    print("Polling Telegram bot started (Ctrl+C to stop)...", flush=True)
    while True:
        try:
            now_ts = time.time()
            if not cached_tokens or (now_ts - last_token_fetch) >= 60:
                try:
                    token_resp = fetch_json(TOKEN_LIST_URL)
                    cached_tokens = token_resp.get("data", []) if isinstance(token_resp, dict) else token_resp
                    last_token_fetch = now_ts
                except Exception as tok_exc:
                    if not cached_tokens:
                        raise
                    print(f"Token list refresh warning (using cache): {tok_exc}", file=sys.stderr, flush=True)
                    last_token_fetch = now_ts - 45

            prev_update_id = state.get("last_update_id", 0)
            replies, trigger_now = process_commands(bot_token, chat_id, state, cached_tokens, tz, poll_timeout=20)
            for msg in replies:
                send_telegram_message(bot_token, chat_id, msg)

            interval_sec = max(1, int(state.get("alert_interval_min", default_interval_min))) * 60
            now_ts = time.time()
            due_for_report = trigger_now or (now_ts - last_report_ts) >= interval_sec
            has_unnotified = any(not v.get("tradable_notified", False) for v in state.get("watchlist", {}).values())

            state_changed = state.get("last_update_id", 0) != prev_update_id or bool(replies)

            if due_for_report or has_unnotified:
                fallback_ratio = global_learned_ratio(state)
                for key, info in state.get("watchlist", {}).items():
                    was_notified = info.get("tradable_notified", False)
                    try:
                        report = build_coin_report(key, info, cached_tokens, tz, fallback_ratio=fallback_ratio)
                    except Exception as coin_exc:
                        print(f"Coin {key} error: {coin_exc}", file=sys.stderr, flush=True)
                        continue
                    if report and (due_for_report or not was_notified):
                        send_telegram_message(bot_token, chat_id, report)
                        state_changed = True
                if due_for_report:
                    last_report_ts = now_ts
                    state["last_report_ts"] = last_report_ts
                    state_changed = True

            if state_changed:
                save_state(state)
        except KeyboardInterrupt:
            print("Polling stopped.")
            return 0
        except Exception as exc:
            print(f"Poll cycle error: {exc}", file=sys.stderr, flush=True)
            time.sleep(5)


def load_dotenv(path: str | None = None) -> None:
    """Load simple KEY=VALUE lines from .env if present."""
    env_path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Binance Alpha Telegram Watchlist Bot")
    parser.add_argument("--tz-offset", type=float, default=float(os.getenv("TZ_OFFSET_HOURS", "6")))
    parser.add_argument("--dry-run", action="store_true", help="Print messages without sending")
    parser.add_argument("--poll", action="store_true", help="Run continuously with Telegram long-polling")
    parser.add_argument("--interval", type=int, default=15, help="Alert interval in minutes for --poll mode")
    args = parser.parse_args()

    tz = datetime.timezone(datetime.timedelta(hours=args.tz_offset))
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if args.poll:
        if not bot_token or not chat_id:
            print("Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set.", file=sys.stderr)
            return 1
        return run_poll_loop(bot_token, chat_id, tz, args.interval)

    try:
        state = load_state()
        token_resp = fetch_json(TOKEN_LIST_URL)
        tokens = token_resp.get("data", []) if isinstance(token_resp, dict) else token_resp

        messages: list[str] = []
        if not args.dry_run and bot_token and chat_id:
            replies, _ = process_commands(bot_token, chat_id, state, tokens, tz)
            messages.extend(replies)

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
