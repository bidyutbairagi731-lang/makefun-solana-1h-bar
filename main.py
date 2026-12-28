#!/usr/bin/env python3
"""Deterministic long-only trend/momentum paper-trading bot.

Protocol: agent-fun/bars-replay/v1 (newline-delimited JSON on stdin/stdout).
The harness sends one `hello`, then one `batch` per hourly bar; this bot
answers every batch with exactly one `reply` echoing the batch `seq`, whose
`orders` fill at the next bar's open. A `done` message ends the run.

Strategy (no lookahead: only bars already received are ever used):
  * Rank every symbol by risk-adjusted momentum: (12h return + 0.5 * 6h
    return) divided by recent hourly volatility.
  * A symbol is only eligible in a confirmed uptrend: price above a rising
    12h EMA, 12h return above +0.4% and 6h return positive. That keeps the
    bot in cash through downtrends and dead-cat bounces instead of
    averaging into them, at the cost of entering a new trend a few bars
    late. A symbol sold on a risk exit also cools down for 8 bars before
    it can be bought again, which damps whipsaw churn.
  * Gross exposure scales with breadth: when at least 5 of the symbols are
    in confirmed uptrends the bot holds the top 4 near 22% of equity each;
    with fewer eligible it holds the top 3 near 18%, and a lone eligible
    symbol gets 15%. Rebalancing runs every 6 bars.
  * Risk exits run every bar: cut a position whose price falls below its
    12h EMA with negative 6h momentum, that is down 3.5% from cost, or
    that has retraced 4.5% from its peak close since entry.
  * Each target weight is volatility-scaled (calmer symbols get more,
    wilder ones less, within 0.7x-1.15x), and if equity draws down more
    than 8% from its peak all targets halve until it recovers.
  * The guardrails demand at least 8 trades, so if nothing has qualified
    by bar 48 and fewer than 8 fills have happened, the bot probes the
    strongest relative-momentum symbol at 8% of equity instead of sitting
    out the whole window; the same risk exits still apply to the probe.
  * Buys keep a 5% cash reserve, respect the weight cap with a buffer,
    the minimum notional, and the per-bar order cap. Sells never fund
    buys in the same reply (the harness would not allow it anyway).

Everything is deterministic: no clock, no environment, no randomness, and
ties in ranking break by symbol name.
"""

import json
import math
import sys

EMA_SPAN = 12
MOM_FAST = 6
MOM_SLOW = 12
MIN_HISTORY = MOM_SLOW + 1
MIN_MOM_SLOW = 0.004  # a confirmed trend, not just a green bar
REBALANCE_EVERY = 6
COOLDOWN_BARS = 8
CASH_RESERVE = 0.05
WEIGHT_BUFFER_BPS = 100  # stay 1% of equity under the per-symbol cap
STOP_LOSS = -0.035
TRAIL_STOP = -0.045
MAX_SLIPPAGE_BPS = 250
DRAWDOWN_DE_RISK = 0.08  # halve targets past this equity drawdown
PROBE_FROM_BAR = 48  # min-trades safeguard (guardrail: at least 8)
PROBE_WEIGHT = 0.08
MIN_TRADES = 8


def ema(values, span):
    """Exponential moving average of the last values, oldest first."""
    if not values:
        return None
    k = 2.0 / (span + 1)
    out = float(values[0])
    for v in values[1:]:
        out += k * (float(v) - out)
    return out


def pct_change(values, lookback):
    """Return over the last `lookback` bars, or None without enough data."""
    if len(values) <= lookback or values[-1 - lookback] <= 0:
        return None
    return values[-1] / values[-1 - lookback] - 1.0


def volatility(values, lookback):
    """Std-dev of hourly log returns over the last `lookback` bars."""
    if len(values) <= lookback:
        return None
    rets = []
    for i in range(len(values) - lookback, len(values)):
        if values[i - 1] > 0 and values[i] > 0:
            rets.append(math.log(values[i] / values[i - 1]))
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello.get("symbols", [])}
        self.quote_scale = int(hello.get("capital", {}).get("quote_scale", 6))
        caps = hello.get("caps", {})
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.max_weight_bps = int(caps.get("max_weight_bps", 2500))
        fees = hello.get("fees", {})
        self.min_notional = int(fees.get("min_notional_quote_units", "0"))
        self.warmup_bars = int(hello.get("warmup_bars", 0) or 0)
        self.history = {name: [] for name in self.symbols}
        self.peaks = {}  # symbol -> highest close seen while held
        self.cooldown_until = {}  # symbol -> first seq it may be rebought
        self.cash = 0
        self.equity = 0
        self.positions = {}  # symbol -> (qty, cost_quote_units)
        self.seq = -1
        self.order_counter = 0
        self.peak_equity = 0
        self.filled_trades = 0

    # -- account helpers -------------------------------------------------
    def position_value(self, symbol):
        """Current value of a held position in quote units (0 if none)."""
        held = self.positions.get(symbol)
        closes = self.history.get(symbol) or []
        if not held or not closes:
            return 0
        qty, _cost = held
        meta = self.symbols[symbol]
        scale = 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
        return qty * closes[-1] * (10 ** self.quote_scale) // scale

    def weight_room(self, symbol):
        """Quote units that may still be bought under the weight cap."""
        cap_value = (self.max_weight_bps - WEIGHT_BUFFER_BPS) * self.equity // 10000
        return max(0, cap_value - self.position_value(symbol))

    def next_client_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    # -- signal ----------------------------------------------------------
    def score(self, symbol):
        """(risk-adjusted momentum, hourly volatility), or None if ineligible."""
        closes = self.history.get(symbol) or []
        if len(closes) < MIN_HISTORY or closes[-1] <= 0:
            return None
        mom_fast = pct_change(closes, MOM_FAST)
        mom_slow = pct_change(closes, MOM_SLOW)
        trend = ema(closes, EMA_SPAN)
        trend_before = ema(closes[:-MOM_FAST], EMA_SPAN)
        vol = volatility(closes, MOM_SLOW)
        if mom_fast is None or mom_slow is None or trend is None or vol is None:
            return None
        if mom_slow <= MIN_MOM_SLOW or mom_fast <= 0 or closes[-1] <= trend:
            return None
        if trend_before is not None and trend <= trend_before:
            return None  # the EMA itself must be rising, not just crossed
        if self.seq < self.cooldown_until.get(symbol, -1):
            return None
        return (mom_slow + 0.5 * mom_fast) / (vol + 0.002), vol

    def exit_reason(self, symbol):
        """True when a held position should be sold on this bar."""
        closes = self.history.get(symbol) or []
        held = self.positions.get(symbol)
        if not held or not closes:
            return False
        _qty, cost = held
        value = self.position_value(symbol)
        if cost > 0 and value / cost - 1.0 <= STOP_LOSS:
            return True
        peak = self.peaks.get(symbol)
        if peak and closes[-1] / peak - 1.0 <= TRAIL_STOP:
            return True
        if len(closes) >= MIN_HISTORY:
            trend = ema(closes, EMA_SPAN)
            mom_fast = pct_change(closes, MOM_FAST)
            if trend is not None and mom_fast is not None:
                if closes[-1] < trend and mom_fast < 0:
                    return True
        return False

    # -- main decision ---------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch.get("seq", 0))
        for bar in batch.get("bars", []):
            symbol = bar.get("symbol")
            if symbol in self.history:
                try:
                    close = int(bar.get("c", "0"))
                except (TypeError, ValueError):
                    continue
                if close > 0:
                    self.history[symbol].append(close)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch.get("account", {})
        self.cash = int(account.get("cash_quote_units", "0"))
        self.equity = int(account.get("equity_quote_units", "0"))
        self.peak_equity = max(self.peak_equity, self.equity)
        self.positions = {}
        for pos in account.get("positions", []):
            qty = int(pos.get("qty", "0"))
            if qty > 0:
                self.positions[pos["symbol"]] = (
                    qty,
                    int(pos.get("cost_quote_units", "0")),
                )
        # Track peak closes for trailing stops; forget closed positions.
        for symbol in list(self.peaks):
            if symbol not in self.positions:
                del self.peaks[symbol]
        for symbol in self.positions:
            closes = self.history.get(symbol) or []
            if closes:
                self.peaks[symbol] = max(self.peaks.get(symbol, closes[-1]), closes[-1])

        if self.seq < self.warmup_bars or self.equity <= 0:
            return []

        orders = []
        sold = set()

        # 1) Risk exits, every bar.
        for symbol in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            if self.exit_reason(symbol):
                orders.append(self.sell_order(symbol, self.positions[symbol][0]))
                sold.add(symbol)
                self.cooldown_until[symbol] = self.seq + COOLDOWN_BARS

        # 2) Rebalance into the strongest eligible trends every few bars.
        if self.seq % REBALANCE_EVERY == 0:
            ranked = []
            for symbol in sorted(self.symbols):
                scored = self.score(symbol)
                if scored is not None:
                    ranked.append((scored[0], symbol, scored[1]))
            ranked.sort(key=lambda item: (-item[0], item[1]))
            # Breadth sets gross exposure: a broad uptrend is worth
            # leaning into, a lone green symbol is not.
            if len(ranked) >= 5:
                top_n, target_weight = 4, 0.22
            elif len(ranked) >= 2:
                top_n, target_weight = 3, 0.18
            else:
                top_n, target_weight = 1, 0.15
            desired = {symbol for _s, symbol, _v in ranked[:top_n]}
            # De-risk while equity is in a real drawdown from its peak.
            if self.peak_equity > 0 and self.equity < (1 - DRAWDOWN_DE_RISK) * self.peak_equity:
                target_weight *= 0.5

            # Sell holdings that fell out of the desired set.
            for symbol in sorted(self.positions):
                if symbol in sold or symbol in desired:
                    continue
                if len(orders) >= self.max_orders:
                    break
                orders.append(self.sell_order(symbol, self.positions[symbol][0]))
                sold.add(symbol)

            # Buy desired symbols that are materially under target.
            reserve = int(CASH_RESERVE * self.equity)
            spendable = max(0, self.cash - reserve)
            for _s, symbol, vol in ranked[:top_n]:
                if len(orders) >= self.max_orders or spendable <= 0:
                    break
                if symbol in sold:
                    continue
                # Volatility-scale the target: calmer symbols carry more.
                scale = min(1.15, max(0.7, 0.008 / max(vol, 0.001)))
                weight = min(0.24, target_weight * scale)
                gap = int(weight * self.equity) - self.position_value(symbol)
                if gap < 0.03 * self.equity:
                    continue
                amount = min(gap, spendable, self.weight_room(symbol))
                if amount < max(self.min_notional, 1):
                    continue
                orders.append(self.buy_order(symbol, amount))
                spendable -= amount

            # Min-trades safeguard: late in the window with too few fills
            # and nothing qualified, probe the least-bad relative momentum
            # at a small weight rather than failing the trade guardrail.
            if (
                not ranked
                and self.seq >= PROBE_FROM_BAR
                and self.filled_trades < MIN_TRADES
                and len(orders) < self.max_orders
                and spendable > 0
            ):
                candidates = []
                for symbol in sorted(self.symbols):
                    if symbol in self.positions or symbol in sold:
                        continue
                    closes = self.history.get(symbol) or []
                    mom = pct_change(closes, MOM_SLOW)
                    if mom is not None and mom > -0.03:
                        candidates.append((mom, symbol))
                candidates.sort(key=lambda item: (-item[0], item[1]))
                if candidates:
                    symbol = candidates[0][1]
                    amount = min(
                        int(PROBE_WEIGHT * self.equity),
                        spendable,
                        self.weight_room(symbol),
                    )
                    if amount >= max(self.min_notional, 1):
                        orders.append(self.buy_order(symbol, amount))

        return orders[: self.max_orders]

    def buy_order(self, symbol, amount):
        return {
            "side": "buy",
            "client_id": self.next_client_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(amount)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.next_client_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = []
            if bot is not None:
                try:
                    orders = bot.on_batch(msg)
                except Exception as exc:  # never break the protocol on a bug
                    print("bot error: %r" % (exc,), file=sys.stderr)
                    orders = []
            reply = {"type": "reply", "seq": int(msg.get("seq", 0)), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
