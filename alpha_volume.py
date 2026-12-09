#!/usr/bin/env python3
"""Fetch rolling 2-hour and 3-hour trading volume for a Binance Alpha coin."""

from __future__ import annotations

import datetime
import json
import socket
import sys
import urllib.error
import urllib.request

TOKEN_LIST_URL = (
    "https://www.binance.com/bapi/defi/v1/public/wallet-direct/"
    "buw/wallet/cex/alpha/all/token/list"
)
KLINES_URL_TEMPLATE = (
    "https://www.binance.com/bapi/defi/v1/public/alpha-trade/klines"
    "?symbol={pair}&interval=1m&limit=180"
)
XDP_BASE_CONTRACT = "0x07b3d902783c3c12b077508c3b5c00113d1291d0"
REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; alpha_volume/1.0)",
    "Accept": "application/json",
}

# Prefer IPv4 to avoid hanging on networks with broken IPv6 routes.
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
    """Fetch and decode JSON from a URL with basic error handling and retries."""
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


def find_token(tokens: list[dict], target: str | None) -> dict | None:
    """Find a token by Base contract address (default XDP) or by symbol."""
    if target is None:
        addr_target = XDP_BASE_CONTRACT.lower()
        for token in tokens:
            if str(token.get("contractAddress", "")).lower() == addr_target:
                return token
        return None

    cleaned = target.strip()
    if cleaned.lower().startswith("0x"):
        addr_target = cleaned.lower()
        for token in tokens:
            if str(token.get("contractAddress", "")).lower() == addr_target:
                return token
        return None

    sym_target = cleaned.upper()
    if sym_target == "XDP":
        addr_target = XDP_BASE_CONTRACT.lower()
        for token in tokens:
            if str(token.get("contractAddress", "")).lower() == addr_target:
                return token

    for token in tokens:
        if str(token.get("symbol", "")).upper() == sym_target:
            return token
    return None


def fetch_klines(alpha_id: str) -> tuple[str, str, list[list]]:
    """Fetch 1m klines for {alpha_id}USDT, falling back to {alpha_id}USDC if needed."""
    last_err: Exception | None = None
    for quote in ("USDT", "USDC"):
        pair = f"{alpha_id}{quote}"
        try:
            kline_resp = fetch_json(KLINES_URL_TEMPLATE.format(pair=pair))
            candles = kline_resp.get("data", []) if isinstance(kline_resp, dict) else kline_resp
            if isinstance(candles, list) and candles:
                return pair, quote, candles
        except BinanceAPIError as exc:
            last_err = exc
            if exc.code == "-1121":
                continue
            raise
    if last_err:
        raise last_err
    raise RuntimeError(f"No 1m candle data returned for {alpha_id}USDT or {alpha_id}USDC.")


def sum_volumes(candles: list[list]) -> tuple[float, float]:
    """Sum token volume (index 5) and quote volume (index 7) for candles."""
    token_vol = 0.0
    quote_vol = 0.0
    for candle in candles:
        token_vol += float(candle[5])
        quote_vol += float(candle[7])
    return token_vol, quote_vol


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else None

    try:
        token_resp = fetch_json(TOKEN_LIST_URL)
        tokens = token_resp.get("data", []) if isinstance(token_resp, dict) else token_resp
        if not isinstance(tokens, list):
            raise RuntimeError("Unexpected token list format from Binance API.")

        token = find_token(tokens, target)
        if not token:
            label = target if target else f"XDP ({XDP_BASE_CONTRACT})"
            print(f"Error: Token '{label}' not found in Binance Alpha token list.", file=sys.stderr)
            return 1

        alpha_id = token.get("alphaId")
        if not alpha_id:
            print(f"Error: Missing alphaId for token {token.get('symbol')}.", file=sys.stderr)
            return 1

        pair, quote, candles = fetch_klines(alpha_id)

        vol_2h_tokens, vol_2h_quote = sum_volumes(candles[-120:])
        vol_3h_tokens, vol_3h_quote = sum_volumes(candles[-180:])

        latest_close = float(candles[-1][4])
        now_local = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")

        coin_name = token.get("name") or token.get("symbol") or "Unknown"
        symbol = token.get("symbol") or alpha_id

        print("=" * 60)
        print(f"Binance Alpha Volume Summary: {coin_name} ({symbol})")
        print("=" * 60)
        print(f"Alpha Symbol   : {alpha_id} (Pair: {pair})")
        print(f"Local Time     : {now_local}")
        print(f"Latest Price   : ${latest_close:,.8f}".rstrip("0").rstrip("."))
        print(f"Candles Fetched: {len(candles)} x 1m")
        print("-" * 60)
        print(f"Last 2h Volume : {vol_2h_tokens:,.4f} {symbol}  |  ${vol_2h_quote:,.2f} {quote}")
        print(f"Last 3h Volume : {vol_3h_tokens:,.4f} {symbol}  |  ${vol_3h_quote:,.2f} {quote}")
        print("=" * 60)
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
