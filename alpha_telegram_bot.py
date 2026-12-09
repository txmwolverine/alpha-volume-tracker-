#!/usr/bin/env python3
"""Binance Alpha watchlist, tradability alert, and cutoff projection Telegram bot."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import socket
import sys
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


def parse_checkpoint_time(time_str: str | None, tz: datetime.timezone) -> datetime.datetime:
    """Parse optional HH:MM (today in tz) or ISO timestamp, defaulting to now."""
    now = datetime.datetime.now(tz)
    if not time_str:
        return now
    if "T" in time_str:
        return datetime.datetime.fromisoformat(time_str)
    hour, minute = map(int, time_str.split(":"))
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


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
        text = (msg.get("text") or "").strip()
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
            replies.append(
                f"Logged checkpoint for *{key}*: `{cutoff:,.0f}` at `{dt.strftime('%H:%M')}`.{ratio_note}"
            )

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
                "`/list` — Show active watchlist"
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
