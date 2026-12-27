"""DoChen Steady Perps - live paper-trading bot for predicted-perps-week-01.

Python 3.13, standard library only. Runs on the entrant's own machine against
https://api.predicted.gg (paper markets; no real funds move). The make.fun
sandbox entrypoint is the separate root ``main.py``; this file is the bot.

Strategy (built for MPPM gamma=10, where variance is taxed hard):
  * Universe: BTC / ETH / SOL perpetuals (``<BASE>-PERP.HYPERLIQUID``,
    ``asset_class="crypto"`` only - never a spot symbol, so
    ``out_of_class_fills`` stays 0).
  * Signal: hourly Hyperliquid candles -> EMA(24) vs EMA(96) trend plus
    24h/72h momentum, each normalised by realised volatility (a z-score, not
    a raw percentage), squashed with tanh. Long, short, or flat inside a
    deadband.
  * Sizing: volatility targeting. Each asset gets an annualised vol budget,
    the book is scaled so estimated portfolio vol (assumed 0.75 pairwise
    correlation - these coins move together) stays under a cap, per-asset
    weight is capped, and gross exposure is capped well under the 2x
    effective-leverage ceiling this entry allows itself (venue cap is 5x;
    one liquidation scores the floor, so leverage stays boring on purpose).
  * Funding-aware: Hyperliquid hourly funding is annualised; a position that
    would pay rich funding is shrunk (or skipped), one that receives funding
    gets a small boost.
  * Stops: per-position adverse-move stop and trailing give-back stop
    (vol-scaled, with a cooldown), a portfolio drawdown brake, and a UTC
    daily-loss brake.
  * Orders: every race order is tagged ``mf1.<RACE_COMMIT8>.<n>`` with a
    monotonic counter persisted across restarts; any single order opens/adds
    at most 20% of equity (venue limit is 25%), larger moves are chunked.
    A heartbeat rebalance keeps the fill count comfortably above the
    10-fill gate without wash trading: it only ever trades toward target.

Environment (never commit keys):
  CT_API_KEY            predicted.gg agent API key (required unless DRY_RUN)
  RACE_COMMIT8          first 8 hex chars of the submitted commit SHA
  PREDICTED_API_URL     default https://api.predicted.gg (CT_API_URL also ok)
  DRY_RUN=1             print intended orders, send nothing (key optional)
  ONCE=1                one cycle, then exit
  POLL_INTERVAL_SEC     default 900
  BOT_STATE_FILE        default ~/.cache/dochen-steady-perps/state.json
  TARGET_ASSET_VOL      per-asset annualised vol budget (default 0.08)
  PORT_VOL_CAP          portfolio annualised vol cap (default 0.16)
  GROSS_CAP             gross exposure cap, x equity (default 0.75, max 2)
  DRY_EQUITY            equity assumed in keyless dry-run (default 100000)

Run ``python3 main.py --selftest`` for offline unit checks (no network).
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
USER_AGENT = "dochen-steady-perps/1.0"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
TAG_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[0-9]+$")
COINS = ("BTC", "ETH", "SOL")
# Hyperliquid size decimals per coin; sell quantities are floored to these.
QTY_DECIMALS = {"BTC": 5, "ETH": 4, "SOL": 2}
HOURS_YEAR = 24 * 365
ASSUMED_CORR = 0.75
PER_ASSET_CAP = 0.35          # max |weight| per coin, fraction of equity
MAX_ORDER_FRAC = 0.20         # one order opens/adds <= 20% equity (< 25% rule)
DEADBAND = 0.10               # |score| below this -> flat
MIN_TRADE_FRAC = 0.004        # ignore deltas under 0.4% of equity
BAND_FRAC = 0.008             # rebalance band: 0.8% of equity ...
BAND_REL = 0.22               # ... or 22% of the target, whichever is larger
HEARTBEAT_HOURS = 10.0        # no order for this long -> trade toward target
MIN_FILLS_TARGET = 14         # heartbeat only while under this many orders


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


# --------------------------------------------------------------------------- #
# HTTP helpers (stdlib only, retrying: the public price feed drops reads)
# --------------------------------------------------------------------------- #
def fetch_json(url: str, payload: Any = None, headers: dict[str, str] | None = None,
               attempts: int = 6) -> Any:
    data = None if payload is None else json.dumps(payload).encode()
    hdrs = {"Accept": "application/json", "Accept-Encoding": "identity",
            "User-Agent": USER_AGENT}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    last: Exception | None = None
    for i in range(attempts):
        try:
            with urlopen(Request(url, data=data, headers=hdrs), timeout=25) as resp:
                return json.loads(resp.read().decode())
        except http.client.IncompleteRead as exc:
            # A truncated body sometimes still holds complete JSON; try it,
            # otherwise retry - a partial candle list must never be traded on.
            try:
                return json.loads(exc.partial.decode())
            except Exception:
                last = exc
        except HTTPError as exc:
            body = exc.read().decode(errors="replace")
            if exc.code != 429:
                raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc
            last = RuntimeError(f"HTTP 429 {url}")   # rate limited: back off
        except (URLError, OSError, ValueError) as exc:
            last = exc
        time.sleep(min(30.0, 2.0 * 2 ** i))
    raise RuntimeError(f"fetch failed after {attempts} tries: {url}: {last}")


class Predicted:
    """Thin client for the three predicted.gg endpoints this bot needs."""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"}

    def account(self) -> dict[str, Any]:
        return fetch_json(f"{self.base}/v1/account", headers=self.headers)

    def positions(self) -> dict[str, dict[str, Any]]:
        doc = fetch_json(f"{self.base}/v1/positions", headers=self.headers)
        out: dict[str, dict[str, Any]] = {}
        for item in doc.get("items", []):
            out[str(item["symbol"])] = item
        return out

    def place(self, order: dict[str, Any]) -> dict[str, Any]:
        return fetch_json(f"{self.base}/v1/orders", payload=order,
                          headers=self.headers, attempts=1)


# --------------------------------------------------------------------------- #
# Market data: Hyperliquid public API (no key). predicted.gg sends no prices.
# --------------------------------------------------------------------------- #
@dataclass
class Market:
    coin: str
    symbol: str
    price: float
    funding_hr: float            # fraction per hour; longs pay when positive
    closes: list[float] = field(default_factory=list)   # hourly, oldest first
    candle_ts: float = 0.0


CANDLE_CLOSE_RE = re.compile(r'"c"\s*:\s*"([0-9]+(?:\.[0-9]+)?)"')


def parse_candle_closes(body: bytes) -> list[float]:
    """Closes from a candleSnapshot body, salvaging complete fields if the
    connection dropped mid-array (the public feed does this under load)."""
    try:
        doc = json.loads(body.decode())
        return [float(c["c"]) for c in doc if float(c["c"]) > 0]
    except Exception:
        return [float(x) for x in CANDLE_CLOSE_RE.findall(
            body.decode(errors="replace")) if float(x) > 0]


def fetch_candles(coin: str, hours: int = 260) -> list[float]:
    end_ms = int(time.time() * 1000)
    payload = {"type": "candleSnapshot",
               "req": {"coin": coin, "interval": "1h",
                       "startTime": end_ms - hours * 3600 * 1000,
                       "endTime": end_ms}}
    last: Exception | None = None
    for i in range(3):   # then the fallback feed; don't stall the cycle
        try:
            req = Request("https://api.hyperliquid.xyz/info",
                          data=json.dumps(payload).encode(),
                          headers={"Accept": "application/json",
                                   "Accept-Encoding": "identity",
                                   "Content-Type": "application/json",
                                   "User-Agent": USER_AGENT})
            with urlopen(req, timeout=25) as resp:
                closes = parse_candle_closes(resp.read())
        except http.client.IncompleteRead as exc:
            closes = parse_candle_closes(exc.partial)
            last = exc
        except HTTPError as exc:
            if exc.code != 429:
                raise
            closes, last = [], exc
        except (URLError, OSError) as exc:
            closes, last = [], exc
        # A truncated body salvages the OLDEST closes and loses the newest
        # hours - a stale signal. Only accept a near-complete window;
        # otherwise fall through to the fallback feed for fresh candles.
        if len(closes) >= 220:
            return closes
        time.sleep(min(30.0, 2.0 * 2 ** i))
    raise RuntimeError(f"candles for {coin} unavailable: {last}")


def parse_coinbase_candles(doc: Any) -> list[float]:
    """Coinbase hourly candles: [time, low, high, open, close, volume],
    newest first -> closes oldest first."""
    rows = sorted(doc, key=lambda r: r[0])
    return [float(r[4]) for r in rows if float(r[4]) > 0]


def fetch_candles_fallback(coin: str) -> list[float]:
    """Last-resort public candles if Hyperliquid is unreachable/rate-limited.
    Spot closes track the perp closely enough for a trend signal; orders and
    funding still come from the perp venue."""
    doc = fetch_json(
        f"https://api.exchange.coinbase.com/products/{coin}-USD/candles"
        "?granularity=3600", attempts=3)
    closes = parse_coinbase_candles(doc)[-260:]
    if len(closes) < 220:
        raise RuntimeError(f"fallback candles for {coin}: {len(closes)}")
    return closes


def fetch_markets(prev: dict[str, Market]) -> dict[str, Market]:
    try:
        meta, ctxs = fetch_json("https://api.hyperliquid.xyz/info",
                                {"type": "metaAndAssetCtxs"}, attempts=3)
        by_coin = {u["name"]: c for u, c in zip(meta["universe"], ctxs)}
    except Exception as exc:
        log(f"metaAndAssetCtxs failed ({exc}); falling back to allMids")
        mids = fetch_json("https://api.hyperliquid.xyz/info",
                          {"type": "allMids"}, attempts=3)
        by_coin = {c: {"midPx": mids[c],
                       "funding": prev[c].funding_hr if c in prev else 0.0}
                   for c in COINS}
    now = time.time()
    markets: dict[str, Market] = {}
    for coin in COINS:
        ctx = by_coin[coin]
        price = float(ctx.get("midPx") or ctx.get("markPx") or 0.0)
        if not (math.isfinite(price) and price > 0):
            raise RuntimeError(f"no usable price for {coin}")
        mkt = Market(coin=coin, symbol=f"{coin}-PERP.HYPERLIQUID", price=price,
                     funding_hr=float(ctx.get("funding") or 0.0))
        old = prev.get(coin)
        if old and old.closes and now - old.candle_ts < 3300:
            mkt.closes, mkt.candle_ts = old.closes, old.candle_ts
        else:
            time.sleep(1.2)      # space public-feed calls; it rate-limits
            try:
                mkt.closes = fetch_candles(coin)
            except Exception as exc:
                log(f"{coin} Hyperliquid candles failed ({exc}); "
                    "trying fallback feed")
                try:
                    mkt.closes = fetch_candles_fallback(coin)
                except Exception as exc2:
                    if old and old.closes:
                        log(f"{coin} fallback failed ({exc2}); "
                            "reusing cached candles")
                        mkt.closes = old.closes
                    else:
                        raise
            mkt.candle_ts = now
        markets[coin] = mkt
    return markets


# --------------------------------------------------------------------------- #
# Signal + sizing (pure functions; covered by --selftest)
# --------------------------------------------------------------------------- #
def ema(values: list[float], span: int) -> float:
    k = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc = v * k + acc * (1.0 - k)
    return acc


@dataclass
class Signal:
    score: float        # -1..1 after deadband (0 = flat)
    ann_vol: float
    z_trend: float
    z_mom: float
    raw: float = 0.0    # pre-deadband score, for the heartbeat probe


def compute_signal(closes: list[float]) -> Signal:
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    sigma_h = statistics.pstdev(rets[-168:]) if len(rets) >= 24 else 0.01
    sigma_h = clamp(sigma_h, 0.0015, 0.06)
    ann_vol = clamp(sigma_h * math.sqrt(HOURS_YEAR), 0.15, 2.0)

    gap = (ema(closes, 24) - ema(closes, 96)) / ema(closes, 96)
    z_trend = clamp(gap / (sigma_h * math.sqrt(48)), -2.5, 2.5)
    mom72 = math.log(closes[-1] / closes[-73]) if len(closes) > 73 else 0.0
    mom24 = math.log(closes[-1] / closes[-25]) if len(closes) > 25 else 0.0
    z_mom = clamp(0.65 * mom72 / (sigma_h * math.sqrt(72))
                  + 0.35 * mom24 / (sigma_h * math.sqrt(24)), -2.5, 2.5)

    raw = math.tanh((0.55 * z_trend + 0.45 * z_mom) / 1.2)
    if abs(raw) < DEADBAND:
        score = 0.0
    else:
        score = math.copysign((abs(raw) - DEADBAND) / (1.0 - DEADBAND), raw)
    return Signal(score=score, raw=raw, ann_vol=ann_vol, z_trend=z_trend, z_mom=z_mom)


def funding_factor(score: float, funding_hr: float) -> float:
    """Shrink a position that pays rich funding; small boost if it receives."""
    if score == 0.0:
        return 0.0
    cost_ann = math.copysign(1.0, score) * funding_hr * HOURS_YEAR
    if cost_ann > 0.90 and abs(score) < 0.75:
        return 0.0                      # paying >90%/yr to hold a weak view
    if cost_ann > 0.25:
        return clamp(1.0 - (cost_ann - 0.25), 0.25, 1.0)
    if cost_ann < -0.10:
        return min(1.15, 1.0 + abs(cost_ann) * 0.20)
    return 1.0


def target_weights(signals: dict[str, Signal], funding: dict[str, float],
                   asset_vol_budget: float, port_vol_cap: float,
                   gross_cap: float) -> dict[str, float]:
    weights: dict[str, float] = {}
    for coin, sig in signals.items():
        w = sig.score * asset_vol_budget / sig.ann_vol
        w *= funding_factor(sig.score, funding.get(coin, 0.0))
        weights[coin] = clamp(w, -PER_ASSET_CAP, PER_ASSET_CAP)
    # Portfolio vol with correlated coins, then gross cap; scale, never lever up.
    contrib = {c: abs(weights[c]) * signals[c].ann_vol for c in weights}
    var = sum(v * v for v in contrib.values())
    coins = list(contrib)
    for i in range(len(coins)):
        for j in range(i + 1, len(coins)):
            var += 2 * ASSUMED_CORR * contrib[coins[i]] * contrib[coins[j]] \
                * (1 if weights[coins[i]] * weights[coins[j]] >= 0 else -1)
    port_vol = math.sqrt(max(var, 0.0))
    gross = sum(abs(w) for w in weights.values())
    scale = 1.0
    if port_vol > port_vol_cap:
        scale = min(scale, port_vol_cap / port_vol)
    if gross > gross_cap:
        scale = min(scale, gross_cap / gross)
    return {c: w * scale for c, w in weights.items()}


def chunk_deltas(delta: float, equity: float) -> list[float]:
    """Split a signed notional delta into orders of <=20% of equity each."""
    cap = MAX_ORDER_FRAC * equity
    chunks: list[float] = []
    remaining = delta
    while abs(remaining) > 1e-9 and len(chunks) < 8:
        step = math.copysign(min(abs(remaining), cap), remaining)
        chunks.append(step)
        remaining -= step
    return chunks


def floor_qty(qty: float, coin: str) -> str:
    dec = QTY_DECIMALS.get(coin, 2)
    scale = 10 ** dec
    return f"{math.floor(qty * scale + 1e-9) / scale:.{dec}f}"


# --------------------------------------------------------------------------- #
# Persistent state (seq counter, brakes, entry tracking). Local file only.
# --------------------------------------------------------------------------- #
class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {}
        try:
            self.data = json.loads(path.read_text())
        except Exception:
            self.data = {}
        self.data.setdefault("seq", int(time.time()))
        self.data.setdefault("accepted_orders", 0)
        self.data.setdefault("last_order_ts", 0.0)
        self.data.setdefault("peak_equity", 0.0)
        self.data.setdefault("day", "")
        self.data.setdefault("day_start_equity", 0.0)
        self.data.setdefault("entries", {})     # coin -> {price, best, side}
        self.data.setdefault("cooldown_until", {})

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            tmp.replace(self.path)
        except OSError as exc:
            log(f"state save failed ({exc}); continuing in-memory")

    def next_tag(self, commit8: str) -> str:
        self.data["seq"] = max(int(self.data["seq"]) + 1, int(time.time()))
        return f"mf1.{commit8}.{self.data['seq']}"


# --------------------------------------------------------------------------- #
# One trading cycle
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    commit8: str
    dry_run: bool
    asset_vol_budget: float
    port_vol_cap: float
    gross_cap: float


def run_cycle(cfg: Config, api: Predicted | None, state: State,
              markets: dict[str, Market]) -> None:
    if api is not None:
        equity = float(api.account().get("equity") or 0.0)
        positions = api.positions()
    else:
        equity = float(os.environ.get("DRY_EQUITY", "100000"))
        positions = {}
    if not (math.isfinite(equity) and equity > 0):
        raise RuntimeError("equity unavailable or non-positive")

    now = time.time()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if state.data["day"] != today:
        state.data["day"], state.data["day_start_equity"] = today, equity
    state.data["peak_equity"] = max(float(state.data["peak_equity"]), equity)
    peak = float(state.data["peak_equity"])
    drawdown = 1.0 - equity / peak if peak > 0 else 0.0
    day_ret = equity / float(state.data["day_start_equity"]) - 1.0 \
        if state.data["day_start_equity"] else 0.0

    brake = 1.0
    flatten_all = False
    if drawdown > 0.06 or day_ret < -0.02:
        flatten_all = True
    elif drawdown > 0.035 or day_ret < -0.012:
        brake = 0.5

    signals = {c: compute_signal(markets[c].closes) for c in COINS}
    funding = {c: markets[c].funding_hr for c in COINS}
    weights = target_weights(signals, funding, cfg.asset_vol_budget,
                             cfg.port_vol_cap, cfg.gross_cap)
    if flatten_all:
        weights = {c: 0.0 for c in COINS}
    else:
        weights = {c: w * brake for c, w in weights.items()}

    heartbeat = (now - float(state.data["last_order_ts"]) > HEARTBEAT_HOURS * 3600
                 and int(state.data["accepted_orders"]) < MIN_FILLS_TARGET)

    log(f"equity={equity:.2f} dd={drawdown:.2%} day={day_ret:.2%} "
        f"brake={brake} flatten={flatten_all} heartbeat={heartbeat}")
    for coin in COINS:
        m, s = markets[coin], signals[coin]
        log(f"  {coin} px={m.price:.4f} score={s.score:+.3f} "
            f"zT={s.z_trend:+.2f} zM={s.z_mom:+.2f} vol={s.ann_vol:.0%} "
            f"fund_ann={m.funding_hr * HOURS_YEAR:+.1%} target_w={weights[coin]:+.3f}")

    # Fill assurance probe: flat everywhere for a long stretch and the best
    # signal is merely inside the deadband -> take a small 3% probe toward it
    # rather than sit out the whole window under the 10-fill gate.
    if heartbeat and all(w == 0.0 for w in weights.values()) and not flatten_all:
        best = max(COINS, key=lambda c: abs(signals[c].raw))
        raw_best = signals[best].raw
        if abs(raw_best) > 0.04:
            weights[best] = math.copysign(0.03, raw_best)
            log(f"  heartbeat probe {best} w={weights[best]:+.3f}")

    for coin in COINS:
        mkt = markets[coin]
        pos = positions.get(mkt.symbol, {})
        qty = float(pos.get("qty") or 0.0)
        qty_text = str(pos.get("qty") or "0")
        current = qty * mkt.price
        target = weights[coin] * equity

        # Per-position stop / trailing stop, tracked from our own entries
        # (positions payload shape beyond qty is not relied on).
        entry = state.data["entries"].get(coin)
        if qty == 0.0:
            state.data["entries"].pop(coin, None)
            entry = None
        elif entry is None or entry.get("side") != (1 if qty > 0 else -1):
            entry = {"price": mkt.price, "best": mkt.price,
                     "side": 1 if qty > 0 else -1}
            state.data["entries"][coin] = entry
        if entry is not None and qty != 0.0:
            side = int(entry["side"])
            entry["best"] = max(entry["best"], mkt.price) if side > 0 \
                else min(entry["best"], mkt.price)
            daily_vol = signals[coin].ann_vol / math.sqrt(365)
            adverse = -side * (mkt.price / float(entry["price"]) - 1.0)
            favourable = side * (float(entry["best"]) / float(entry["price"]) - 1.0)
            giveback = side * (float(entry["best"]) - mkt.price) / float(entry["best"])
            stop_hit = adverse > max(0.03, 1.6 * daily_vol)
            trail_hit = favourable > 0.04 and giveback > max(0.025, 1.2 * daily_vol)
            if stop_hit or trail_hit:
                log(f"  {coin} STOP adverse={adverse:.2%} giveback={giveback:.2%} "
                    f"-> flat, 8h cooldown")
                target = 0.0
                state.data["cooldown_until"][coin] = now + 8 * 3600
        if now < float(state.data["cooldown_until"].get(coin, 0.0)) and qty == 0.0:
            target = 0.0

        delta = target - current
        band = max(BAND_FRAC * equity, BAND_REL * abs(target))
        if heartbeat:
            band = min(band, MIN_TRADE_FRAC * equity)
        if abs(delta) < max(MIN_TRADE_FRAC * equity, band) \
                and not (target == 0.0 and qty != 0.0
                         and abs(delta) >= MIN_TRADE_FRAC * equity):
            continue

        for step in chunk_deltas(delta, equity):
            tag = state.next_tag(cfg.commit8)
            assert TAG_RE.match(tag), tag
            if step > 0:    # buy: open/add long or cover short, by notional
                order = {"client_order_id": tag, "symbol": mkt.symbol,
                         "asset_class": ASSET_CLASS, "side": "buy",
                         "type": "market", "notional": f"{step:.2f}",
                         "time_in_force": TIME_IN_FORCE}
                desc = f"buy ${step:.2f}"
            else:           # sell: reduce/close long or open/add short, by qty
                if target == 0.0 and qty > 0 and abs(step) >= current - 1e-6:
                    sell_qty = qty_text          # exact close, no dust
                else:
                    sell_qty = floor_qty(abs(step) / mkt.price, coin)
                if float(sell_qty) <= 0:
                    continue
                order = {"client_order_id": tag, "symbol": mkt.symbol,
                         "asset_class": ASSET_CLASS, "side": "sell",
                         "type": "market", "qty": sell_qty,
                         "time_in_force": TIME_IN_FORCE}
                desc = f"sell {sell_qty} {coin}"
            if cfg.dry_run or api is None:
                log(f"  DRY {desc} {mkt.symbol} id={tag} (not sent)")
                continue
            try:
                accepted = api.place(order)
            except RuntimeError as exc:
                log(f"  {coin} order refused: {exc}")
                break
            state.data["accepted_orders"] = int(state.data["accepted_orders"]) + 1
            state.data["last_order_ts"] = time.time()
            oid = (accepted.get("receipt") or {}).get("order_id") \
                or (accepted.get("order") or {}).get("id") or ""
            status = (accepted.get("order") or {}).get("status", "accepted")
            log(f"  {desc} {mkt.symbol} id={tag} order={oid} status={status}")
            state.save()
    if not cfg.dry_run:
        state.save()


# --------------------------------------------------------------------------- #
# Offline self-test: synthetic series, no network, no orders
# --------------------------------------------------------------------------- #
def selftest() -> int:
    def series(drift: float, vol: float, n: int = 260) -> list[float]:
        out, px = [], 100.0
        for i in range(n):
            px *= math.exp(drift + vol * math.sin(i * 1.7))
            out.append(px)
        return out

    up = compute_signal(series(0.0012, 0.004))
    down = compute_signal(series(-0.0012, 0.004))
    flat = compute_signal(series(0.0, 0.004))
    assert up.score > 0.3, up
    assert down.score < -0.3, down
    assert abs(flat.score) < 0.35, flat
    assert 0.15 <= up.ann_vol <= 2.0

    sigs = {c: Signal(score=1.0, ann_vol=0.6, z_trend=2.0, z_mom=2.0)
            for c in COINS}
    w = target_weights(sigs, {c: 0.0 for c in COINS}, 0.08, 0.16, 0.75)
    assert all(0 < x <= PER_ASSET_CAP for x in w.values()), w
    assert sum(abs(x) for x in w.values()) <= 0.75 + 1e-9, w
    shorts = {c: Signal(score=-1.0, ann_vol=0.6, z_trend=-2.0, z_mom=-2.0)
              for c in COINS}
    w2 = target_weights(shorts, {c: 0.0 for c in COINS}, 0.08, 0.16, 2.0)
    assert all(x < 0 for x in w2.values()), w2
    assert sum(abs(x) for x in w2.values()) <= 2.0, w2   # <=2x effective

    assert funding_factor(0.5, 0.0002) == 0.0            # pays 175%/yr, weak
    assert funding_factor(0.5, -0.00005) > 1.0           # receives funding
    assert funding_factor(-0.5, 0.00005) > 1.0           # short receives
    assert funding_factor(0.0, 0.001) == 0.0

    chunks = chunk_deltas(0.55 * 100_000, 100_000)
    assert len(chunks) == 3 and all(c <= 0.20 * 100_000 + 1e-9 for c in chunks)
    assert abs(sum(chunks) - 55_000) < 1e-6
    assert chunk_deltas(-5_000, 100_000) == [-5_000.0]
    assert floor_qty(0.1234567, "BTC") == "0.12345"
    assert floor_qty(12.3456, "SOL") == "12.34"
    assert TAG_RE.match("mf1.0123abcd.1234567890")
    whole = b'[{"t":1,"c":"101.5"},{"t":2,"c":"102.25"}]'
    cut = b'[{"t":1,"c":"101.5"},{"t":2,"c":"102.25"},{"t":3,"c":"10'
    assert parse_candle_closes(whole) == [101.5, 102.25]
    assert parse_candle_closes(cut) == [101.5, 102.25]
    cb = [[200, 1, 3, 2, 2.5, 9], [100, 1, 2, 1, 1.5, 9]]
    assert parse_coinbase_candles(cb) == [1.5, 2.5]
    print("selftest OK: signal signs, vol/gross caps, funding, chunking, tags")
    return 0


def main(argv: list[str]) -> int:
    if "--selftest" in argv:
        return selftest()
    dry_run = os.environ.get("DRY_RUN", "") == "1"
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        if dry_run and not commit8:
            commit8 = "00000000"
        else:
            raise SystemExit("RACE_COMMIT8 must be the first 8 hex chars of "
                             "the submitted commit SHA")
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key and not dry_run:
        raise SystemExit("CT_API_KEY is required (or set DRY_RUN=1)")
    base = os.environ.get("PREDICTED_API_URL", "").strip() \
        or os.environ.get("CT_API_URL", "").strip() \
        or "https://api.predicted.gg"
    cfg = Config(
        commit8=commit8,
        dry_run=dry_run,
        asset_vol_budget=clamp(float(os.environ.get("TARGET_ASSET_VOL", "0.08")), 0.01, 0.30),
        port_vol_cap=clamp(float(os.environ.get("PORT_VOL_CAP", "0.16")), 0.02, 0.60),
        gross_cap=clamp(float(os.environ.get("GROSS_CAP", "0.75")), 0.05, 2.0),
    )
    state_path = Path(os.environ.get(
        "BOT_STATE_FILE",
        str(Path.home() / ".cache/dochen-steady-perps/state.json")))
    state = State(state_path)
    api = Predicted(base, api_key) if api_key else None
    poll = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "900")))
    once = os.environ.get("ONCE", "") == "1"
    log(f"DoChen Steady Perps start dry_run={dry_run} commit8={commit8} "
        f"symbols={','.join(c + '-PERP.HYPERLIQUID' for c in COINS)} "
        f"gross_cap={cfg.gross_cap}x port_vol_cap={cfg.port_vol_cap:.0%}")
    markets: dict[str, Market] = {}
    for coin, saved in (state.data.get("market_cache") or {}).items():
        if coin in COINS and saved.get("closes"):
            markets[coin] = Market(
                coin=coin, symbol=f"{coin}-PERP.HYPERLIQUID",
                price=float(saved.get("price") or 0.0),
                funding_hr=float(saved.get("funding_hr") or 0.0),
                closes=[float(x) for x in saved["closes"]],
                candle_ts=float(saved.get("candle_ts") or 0.0))
    while True:
        try:
            markets = fetch_markets(markets)
            state.data["market_cache"] = {
                c: {"price": m.price, "funding_hr": m.funding_hr,
                    "closes": m.closes[-260:], "candle_ts": m.candle_ts}
                for c, m in markets.items()}
            state.save()   # cache candles even in dry-run
            run_cycle(cfg, api, state, markets)
        except Exception as exc:    # one bad cycle must not kill a 7-day race
            log(f"cycle error (retrying next poll): {exc}")
            if once:
                return 1
        if once:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
