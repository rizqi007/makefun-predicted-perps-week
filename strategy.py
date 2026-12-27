"""Calm Strait Perps live bot for predicted-perps-week-01 (stdlib only).

Runs on the entrant's own machine against https://api.predicted.gg during
the seven-day race window (2026-12-26T23:48Z to 2027-01-02T23:48Z).
make.fun never executes these trades; it scores the signed window snapshot
read back from predicted.gg with instrument_type=perp.

Design, tuned for annualized MPPM at gamma = 10 (variance is punished
hard, one liquidation scores the floor, only MPPM > 0 takes a paid place):

- Universe: BTC/ETH/SOL USD perpetuals only
  (<BASE>-PERP.HYPERLIQUID, asset_class "crypto"). No spot order is ever
  sent by this bot; the far-below-touch BTC-USD bind order lives in
  PREDICTED.json and never fills.
- Gross target about 30% of paper equity (BTC 12%, ETH 10%, SOL 8%),
  opened in about 16 small tranches. Every single order is far below the
  venue's 25%-of-equity per-order cap. No leverage beyond the position
  itself: gross stays well under 1x equity, so liquidation distance is
  enormous and hourly funding is a rounding error either way.
- Direction per symbol from a simple hourly trend check on Hyperliquid's
  public candles (fast 6h mean vs slow 24h mean of closes): long above,
  short below, long when the feed is unavailable. Positions are opened
  once and held; this bot does not churn.
- Activity gates first: open mode verifies fills by reading the order
  list back, and tops up with small extra tranches until at least 14
  tagged perp fills are confirmed (the gate is 10). Every race order
  carries client_order_id mf1.<commit8>.<n> with a persistent counter,
  so the tagged share stays at 100% of race orders.

Credentials and the submitted commit's first 8 hex characters are read
from a local JSON config OUTSIDE this repository (default path in
DEFAULT_CONFIG, override with --config or $CALM_PERPS_CONFIG):

    {"credentials_path": "/path/to/agent-credentials.json",
     "commit8": "0123abcd",
     "state_path": "/path/to/bot-state.json",
     "api_url": "https://api.predicted.gg"}

The credentials file is the agent-registration response (api_key,
handle, agent_id). Nothing secret is committed here.

Modes:
    python3 strategy.py status    read-only: equity, positions, fills,
                                  tagged ratio, listed perp symbols
    python3 strategy.py open      open the tranche plan, verify fills,
                                  top up to >= 14 confirmed fills
    python3 strategy.py flatten   close every perp position, verify flat
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

USER_AGENT = "calm-strait-perps"
ASSET_CLASS = "crypto"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
TAGGED_RE = re.compile(r"^mf1\.([0-9a-f]{8})\.(\d+)$")
DEFAULT_CONFIG = "~/workspace/makefun-kit-work/predicted-perps-bot/config.json"
HYPERLIQUID_INFO = "https://api.hyperliquid.xyz/info"

# symbol -> (equity fraction, tranche count). Fractions sum to 0.30.
PLAN: dict[str, tuple[float, int]] = {
    "BTC-PERP.HYPERLIQUID": (0.12, 6),
    "ETH-PERP.HYPERLIQUID": (0.10, 5),
    "SOL-PERP.HYPERLIQUID": (0.08, 5),
}
GROSS_TARGET_FRAC = sum(frac for frac, _ in PLAN.values())  # 0.30
PER_ORDER_CAP_FRAC = 0.25  # venue rule: one order <= 25% of equity
MIN_CONFIRMED_FILLS = 14  # gate is 10; aim comfortably past it
MAX_TOPUPS = 8
MARKETABLE_SLIP = 0.002  # limit priced 0.2% through the mid so it fills
ORDER_PAUSE_SEC = 1.5


def is_perp_symbol(symbol: str) -> bool:
    return bool(re.fullmatch(r"[A-Z0-9]+-PERP\.HYPERLIQUID", symbol or ""))


def tranche_notional(equity: float, symbol: str) -> float:
    """One tranche's notional for symbol, capped well under the venue cap."""
    frac, count = PLAN[symbol]
    notional = equity * frac / count
    return min(notional, equity * PER_ORDER_CAP_FRAC * 0.5)


def plan_tranches(equity: float) -> list[tuple[str, float]]:
    """The full open plan: (symbol, notional) per tranche, interleaved."""
    queues: dict[str, list[float]] = {
        symbol: [tranche_notional(equity, symbol)] * count
        for symbol, (_, count) in PLAN.items()
    }
    out: list[tuple[str, float]] = []
    while any(queues.values()):
        for symbol in PLAN:
            if queues[symbol]:
                out.append((symbol, queues[symbol].pop()))
    return out


def trend_direction(closes: list[float]) -> int:
    """+1 long / -1 short from fast-vs-slow mean of hourly closes.

    Needs at least 24 closes; anything thinner (or a dead feed upstream)
    defaults long, the calmer prior for a one-week hold.
    """
    clean = [c for c in closes if isinstance(c, (int, float)) and math.isfinite(c) and c > 0]
    if len(clean) < 24:
        return 1
    fast = sum(clean[-6:]) / 6.0
    slow = sum(clean[-24:]) / 24.0
    if slow <= 0:
        return 1
    return 1 if fast >= slow else -1


def marketable_limit(mid: float, side: str) -> float:
    if mid <= 0 or not math.isfinite(mid):
        raise ValueError("mid price must be positive")
    return mid * (1.0 + MARKETABLE_SLIP) if side == "buy" else mid * (1.0 - MARKETABLE_SLIP)


def qty_for_notional(notional: float, price: float) -> str:
    """Quantity string for a notional at price, 6 decimals, never zero."""
    if notional <= 0 or price <= 0:
        raise ValueError("notional and price must be positive")
    qty = math.floor(notional / price * 1_000_000) / 1_000_000
    if qty <= 0:
        qty = 0.000001
    return f"{qty:.6f}".rstrip("0").rstrip(".") or "0.000001"


def fmt_price(price: float) -> str:
    return f"{price:.6f}".rstrip("0").rstrip(".")


@dataclass
class Config:
    api_key: str
    handle: str
    commit8: str
    state_path: Path
    api_url: str = "https://api.predicted.gg"


def load_config(path: str | None) -> Config:
    cfg_path = Path(os.path.expanduser(path or os.environ.get("CALM_PERPS_CONFIG", DEFAULT_CONFIG)))
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    cred_path = Path(os.path.expanduser(str(raw["credentials_path"])))
    cred = json.loads(cred_path.read_text(encoding="utf-8"))
    if not cred.get("api_key"):
        raise RuntimeError(f"credentials file {cred_path} holds no api_key")
    state_path = Path(os.path.expanduser(str(raw.get("state_path") or (cfg_path.parent / "bot-state.json"))))
    return Config(
        api_key=str(cred["api_key"]),
        handle=str(cred.get("handle", "")),
        commit8=str(raw.get("commit8", "")).strip().lower(),
        state_path=state_path,
        api_url=str(raw.get("api_url") or "https://api.predicted.gg").rstrip("/"),
    )


class Api:
    """Thin predicted.gg client; transport injectable for unit tests."""

    def __init__(self, cfg: Config, transport: Callable[..., Any] | None = None):
        self.cfg = cfg
        self.transport = transport or self._http

    def _http(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(
            f"{self.cfg.api_url}{path}",
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
                "Authorization": f"Bearer {self.cfg.api_key}",
            },
        )
        try:
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {method} {path}: {body[:400]}") from exc
        except URLError as exc:
            raise RuntimeError(f"network error {method} {path}: {exc}") from exc

    def get(self, path: str) -> Any:
        return self.transport("GET", path, None)

    def post_order(self, payload: dict[str, Any]) -> Any:
        return self.transport("POST", "/v1/orders", payload)


class Counter:
    """Persistent monotonically increasing order counter (the <n> in tags).

    Seeded from the state file, and never below one past the largest tag
    already on the venue, so a lost state file cannot reuse an id.
    """

    def __init__(self, state_path: Path, commit8: str):
        self.state_path = state_path
        self.commit8 = commit8
        self.next_n = 1
        if state_path.exists():
            try:
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.next_n = max(1, int(saved.get("next_n", 1)))
            except (ValueError, TypeError, OSError):
                self.next_n = 1

    def seed_from_orders(self, orders: list[dict[str, Any]]) -> None:
        for order in orders:
            match = TAGGED_RE.match(str(order.get("client_order_id", "")))
            if match and match.group(1) == self.commit8:
                self.next_n = max(self.next_n, int(match.group(2)) + 1)

    def next_id(self) -> str:
        client_order_id = f"mf1.{self.commit8}.{self.next_n}"
        self.next_n += 1
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"next_n": self.next_n}) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)
        return client_order_id


def fetch_mids(symbols: list[str]) -> dict[str, float]:
    """Hyperliquid public mids (no key); predicted.gg serves no quotes."""
    req = Request(
        HYPERLIQUID_INFO,
        data=json.dumps({"type": "allMids"}).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    with urlopen(req, timeout=15) as resp:
        mids = json.loads(resp.read().decode("utf-8"))
    out: dict[str, float] = {}
    for symbol in symbols:
        coin = symbol.split("-PERP.")[0]
        if coin in mids:
            price = float(mids[coin])
            if math.isfinite(price) and price > 0:
                out[symbol] = price
    return out


def fetch_hourly_closes(symbol: str, hours: int = 48) -> list[float]:
    coin = symbol.split("-PERP.")[0]
    end_ms = int(time.time() * 1000)
    payload = {
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": "1h", "startTime": end_ms - hours * 3600_000, "endTime": end_ms},
    }
    req = Request(
        HYPERLIQUID_INFO,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    with urlopen(req, timeout=15) as resp:
        candles = json.loads(resp.read().decode("utf-8"))
    closes: list[float] = []
    for candle in candles if isinstance(candles, list) else []:
        try:
            closes.append(float(candle["c"]))
        except (KeyError, TypeError, ValueError):
            continue
    return closes


def list_orders(api: Api, limit: int = 200) -> list[dict[str, Any]]:
    page = api.get(f"/v1/orders?limit={limit}&status=all")
    items = page.get("items", []) if isinstance(page, dict) else []
    return [item for item in items if isinstance(item, dict)]


def race_orders(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Accepted race orders: everything except the mf1: bind resting order."""
    return [o for o in orders if not str(o.get("client_order_id", "")).startswith("mf1:")]


def tagged_ratio(orders: list[dict[str, Any]], commit8: str) -> tuple[int, int, float]:
    race = race_orders(orders)
    tagged = sum(
        1
        for o in race
        if (m := TAGGED_RE.match(str(o.get("client_order_id", "")))) and m.group(1) == commit8
    )
    return tagged, len(race), (tagged / len(race) if race else 1.0)


def confirmed_perp_fills(orders: list[dict[str, Any]]) -> int:
    """Orders with a filled quantity on a perp symbol (bind excluded)."""
    count = 0
    for order in race_orders(orders):
        if not is_perp_symbol(str(order.get("symbol", ""))):
            continue
        try:
            if float(order.get("filled_qty") or 0) > 0:
                count += 1
        except (TypeError, ValueError):
            continue
    return count


def require_commit8(cfg: Config) -> None:
    if not COMMIT8_RE.match(cfg.commit8):
        raise RuntimeError(
            "config commit8 must be the first 8 hex chars of the submitted "
            f"commit SHA (got {cfg.commit8!r}); refusing to place untagged orders"
        )


def account_equity(api: Api) -> tuple[dict[str, Any], float]:
    account = api.get("/v1/account")
    equity = float(account.get("equity") or 0)
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError("account equity unavailable or non-positive; hard stop")
    return account, equity


def perp_positions(api: Api) -> list[dict[str, Any]]:
    page = api.get("/v1/positions")
    items = page.get("items", []) if isinstance(page, dict) else []
    out = []
    for item in items:
        if not isinstance(item, dict) or not is_perp_symbol(str(item.get("symbol", ""))):
            continue
        try:
            if float(item.get("qty") or 0) != 0:
                out.append(item)
        except (TypeError, ValueError):
            continue
    return out


def place_tranche(api: Api, counter: Counter, symbol: str, side: str,
                  notional: float, mid: float) -> dict[str, Any]:
    limit = marketable_limit(mid, side)
    payload = {
        "client_order_id": counter.next_id(),
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": "limit",
        "qty": qty_for_notional(notional, limit),
        "limit_price": fmt_price(limit),
        "time_in_force": "gtc",
    }
    accepted = api.post_order(payload)
    order = accepted.get("order", {}) if isinstance(accepted, dict) else {}
    print(f"  {payload['client_order_id']} {side} {payload['qty']} {symbol} "
          f"@ {payload['limit_price']} (~${notional:,.0f}) -> {order.get('status', 'accepted')}")
    return order


def cmd_status(api: Api, cfg: Config) -> int:
    account, equity = account_equity(api)
    positions = perp_positions(api)
    orders = list_orders(api)
    tagged, race, ratio = tagged_ratio(orders, cfg.commit8) if COMMIT8_RE.match(cfg.commit8) else (0, len(race_orders(orders)), 0.0)
    fills_page = api.get("/v1/fills?limit=200")
    fill_items = fills_page.get("items", []) if isinstance(fills_page, dict) else []
    perp_fills = [f for f in fill_items if isinstance(f, dict) and is_perp_symbol(str(f.get("symbol", "")))]
    print(f"agent @{cfg.handle}  equity ${equity:,.2f}  cash ${float(account.get('cash') or 0):,.2f}  "
          f"starting_cash ${float(account.get('starting_cash') or 0):,.2f}")
    print(f"perp positions: {len(positions)}")
    for pos in positions:
        print(f"  {pos.get('symbol')} qty={pos.get('qty')} mark={pos.get('mark_price')} "
              f"mv={pos.get('market_value')} upnl={pos.get('unrealized_pnl')}")
    print(f"orders: {len(orders)} total, {race} race (bind excluded), "
          f"tagged {tagged}/{race} = {ratio:.1%} for commit8 {cfg.commit8 or '(unset)'}")
    print(f"confirmed perp fills (orders): {confirmed_perp_fills(orders)}  "
          f"fill records: {len(perp_fills)} perp / {len(fill_items)} total")
    try:
        inst = api.get("/v1/instruments?asset_class=crypto&instrument_type=perp&limit=200")
        items = inst.get("items", []) if isinstance(inst, dict) else []
        symbols = sorted(str(i.get("symbol")) for i in items if isinstance(i, dict))
        wanted = [s for s in PLAN if s in symbols]
        print(f"listed crypto perps: {len(symbols)}; plan symbols listed: {', '.join(wanted) or 'NONE'}")
    except RuntimeError as exc:
        print(f"instruments check failed: {exc}")
    return 0


def cmd_open(api: Api, cfg: Config) -> int:
    require_commit8(cfg)
    _, equity = account_equity(api)
    orders = list_orders(api)
    fills = confirmed_perp_fills(orders)
    positions = perp_positions(api)
    gross = sum(abs(float(p.get("market_value") or 0)) for p in positions)
    print(f"equity ${equity:,.2f}; existing perp gross ${gross:,.2f} "
          f"({gross / equity:.1%} of equity); confirmed perp fills {fills}")
    if fills >= MIN_CONFIRMED_FILLS and gross >= equity * GROSS_TARGET_FRAC * 0.7:
        print("plan already in place (fills and gross at target); not adding more")
        return 0
    if gross > equity * 0.40:
        raise RuntimeError(f"existing gross {gross / equity:.1%} over 40% of equity; hard stop")

    mids = fetch_mids(list(PLAN))
    missing = [s for s in PLAN if s not in mids]
    if missing:
        raise RuntimeError(f"no mid price for {', '.join(missing)}; hard stop, nothing placed")
    directions: dict[str, int] = {}
    for symbol in PLAN:
        try:
            directions[symbol] = trend_direction(fetch_hourly_closes(symbol))
        except Exception as exc:  # feed hiccup: long prior, said out loud
            print(f"  trend feed failed for {symbol} ({exc}); defaulting long")
            directions[symbol] = 1
        print(f"  {symbol} mid {mids[symbol]:,.4f} direction {'long' if directions[symbol] > 0 else 'short'}")

    counter = Counter(cfg.state_path, cfg.commit8)
    counter.seed_from_orders(orders)
    if fills < MIN_CONFIRMED_FILLS and gross < equity * GROSS_TARGET_FRAC * 0.5:
        for symbol, notional in plan_tranches(equity):
            side = "buy" if directions[symbol] > 0 else "sell"
            place_tranche(api, counter, symbol, side, notional, mids[symbol])
            time.sleep(ORDER_PAUSE_SEC)
    else:
        print("partial plan detected; skipping full plan, top-up only")

    for attempt in range(MAX_TOPUPS + 1):
        time.sleep(3)
        fills = confirmed_perp_fills(list_orders(api))
        print(f"fill check {attempt}: {fills} confirmed perp fills (target >= {MIN_CONFIRMED_FILLS})")
        if fills >= MIN_CONFIRMED_FILLS:
            return 0
        if attempt == MAX_TOPUPS:
            break
        symbol = list(PLAN)[attempt % len(PLAN)]
        side = "buy" if directions[symbol] > 0 else "sell"
        place_tranche(api, counter, symbol, side,
                      tranche_notional(equity, symbol) / 2, fetch_mids([symbol])[symbol])
        time.sleep(ORDER_PAUSE_SEC)
    print(f"WARNING: only {fills} confirmed fills after top-ups; re-run open or check venue")
    return 1


def cmd_flatten(api: Api, cfg: Config) -> int:
    require_commit8(cfg)
    positions = perp_positions(api)
    if not positions:
        print("already flat: no perp positions")
        return 0
    mids = fetch_mids([str(p["symbol"]) for p in positions])
    counter = Counter(cfg.state_path, cfg.commit8)
    counter.seed_from_orders(list_orders(api))
    for pos in positions:
        symbol = str(pos["symbol"])
        qty = float(pos["qty"])
        if symbol not in mids:
            raise RuntimeError(f"no mid price for {symbol}; cannot flatten safely")
        side = "sell" if qty > 0 else "buy"
        limit = marketable_limit(mids[symbol], side)
        payload = {
            "client_order_id": counter.next_id(),
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "limit",
            "qty": fmt_price(abs(qty)),
            "limit_price": fmt_price(limit),
            "time_in_force": "gtc",
        }
        accepted = api.post_order(payload)
        order = accepted.get("order", {}) if isinstance(accepted, dict) else {}
        print(f"  {payload['client_order_id']} {side} {payload['qty']} {symbol} "
              f"@ {payload['limit_price']} -> {order.get('status', 'accepted')}")
        time.sleep(ORDER_PAUSE_SEC)
    for attempt in range(6):
        time.sleep(3)
        remaining = perp_positions(api)
        print(f"flat check {attempt}: {len(remaining)} perp positions left")
        if not remaining:
            return 0
    print("WARNING: positions remain after flatten; inspect before deadline")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Calm Strait Perps live bot")
    parser.add_argument("mode", choices=["status", "open", "flatten"])
    parser.add_argument("--config", default=None, help="local config JSON outside the repo")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    api = Api(cfg)
    handler = {"status": cmd_status, "open": cmd_open, "flatten": cmd_flatten}[args.mode]
    try:
        return handler(api, cfg)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
