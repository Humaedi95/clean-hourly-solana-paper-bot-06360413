#!/usr/bin/env python3
"""Clean Hourly Solana Paper Bot.

A cross-sectional momentum bot for the agent-fun/bars-replay/v1 protocol.

How the wire works, in plain terms:
  * The harness opens with a "hello" message describing the universe
    (symbols and their price/qty scales), the starting capital, the
    position caps, the fees, and how many warmup bars (if any) precede
    the scored window.
  * It then sends one "batch" message per hourly bar.  Each batch carries
    the latest bar for every symbol plus the account state (cash, equity,
    open positions) after any fills from earlier orders.
  * We answer every batch with exactly one reply line echoing its seq and
    carrying our orders.  Orders decided on one bar fill at the next
    bar's open, so every decision here is made on closes only and must
    survive a one-bar delay.

Strategy summary (see README.md for the full rationale):
  * Score every symbol by a blend of 6h / 12h / 24h returns, lightly
    penalised for hourly volatility, so a steady climb outranks a
    one-bar spike.
  * Hold the top four symbols whose score is positive, each near (but
    safely under) the 25% per-symbol weight cap.  Concentration in the
    current winners is what can beat an equal-weight buy-and-hold
    baseline in a rising market; holding cash when nothing scores
    positive is what beats it in a falling one.
  * Rebalance at most every twelve bars, and only trade when a position is
    at least ~3% of equity away from its target, so the 10 bps fee plus
    5 bps slippage per side does not eat the edge.
  * A 10% trailing stop per position and an equity drawdown guard cut risk
    between rebalances if the market turns hard.
  * With no warmup history (the first scored bar is also the first bar
    we ever see), deploy equal-weight across the universe first -- that
    mirrors the baseline instead of sitting in cash while it runs away
    -- then rotate into momentum names as history builds.

The bot is deterministic: no clock, no environment, no randomness.
Two runs over the same bars produce byte-identical replies.
"""

import json
import math
import sys

# --------------------------------------------------------------------------
# Tunable strategy parameters.  These were chosen for robustness on an
# unseen 72-hour window rather than fitted to the dev window: round
# numbers, slow rebalancing, and hard risk caps.
# --------------------------------------------------------------------------

# Momentum horizons in bars (hours) and their weights in the score.
HORIZONS = ((6, 0.50), (12, 0.30), (24, 0.20))
# How many top-ranked positive-momentum symbols to hold at once.
TOP_N = 4
# Target weight per held symbol.  The cap is 25% (max_weight_bps 2500);
# 24% leaves room for the price to drift up before the next open without
# the buy being rejected for breaching the cap.
TARGET_WEIGHT = 0.24
# Equal weight used for the no-history opening deployment: 7 symbols at
# 13% keeps ~91% invested, close to buy-and-hold, with a cash buffer.
OPENING_WEIGHT = 0.13
# Bars between scheduled rebalances.
REBALANCE_EVERY = 12
# Only trade a symbol when it is at least this fraction of equity away
# from target; smaller drifts are not worth the round-trip cost.
MIN_TRADE_FRACTION = 0.03
# Volatility penalty: score -= VOL_PENALTY * hourly return stdev.
VOL_PENALTY = 0.5
# Minimum blended momentum score worth holding.  A merely positive score
# is mostly noise on hourly bars; requiring a clear trend keeps the bot
# in cash through directionless chop instead of buying every bounce.
SCORE_THRESHOLD = 0.004
# Trailing stop: exit a position that falls this far from the highest
# close seen while holding it (and whose 6h momentum is negative).
TRAILING_STOP = 0.10
# Equity drawdown from peak at which we flatten everything and cool off.
DRAWDOWN_FLATTEN = 0.18
COOLDOWN_BARS = 12
# Generous but bounded slippage tolerance on every order: hourly crypto
# bars routinely move 1-2% between close and next open, and a rejected
# order is worse than a slightly worse fill for a 72-bar window.
MAX_SLIPPAGE_BPS = 400


class Bot:
    """Stateful strategy: feed it hello/batch dicts, get orders back."""

    def __init__(self, hello):
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.symbol_names = sorted(self.symbols)
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello["caps"]
        self.warmup_bars = int(hello.get("warmup_bars", 0) or 0)
        fees = hello.get("fees", {})
        self.min_notional_units = int(fees.get("min_notional_quote_units", 0) or 0)

        self.closes = {name: [] for name in self.symbol_names}
        self.cash_units = int(hello["capital"]["quote_units"])
        self.equity_units = self.cash_units
        self.positions = {}          # symbol -> qty (integer, qty_scale)
        self.peak_equity_units = self.equity_units
        self.peak_close_while_held = {}   # symbol -> highest close held
        self.tradable_bars = 0       # scored bars answered so far
        self.next_rebalance_at = 0   # tradable-bar index of next rebalance
        self.cooldown_until = -1     # tradable-bar index; no buys before
        self.orders_sent = 0
        self._next_client_id = 1

    # -- unit helpers ------------------------------------------------------

    def price(self, symbol):
        """Latest close of a symbol in USDC (float), or None if unseen."""
        history = self.closes[symbol]
        return history[-1] if history else None

    def position_value_usdc(self, symbol):
        """Current market value of the held position, in USDC."""
        qty = self.positions.get(symbol, 0)
        price = self.price(symbol)
        if qty <= 0 or price is None:
            return 0.0
        return qty / (10 ** self.symbols[symbol]["qty_scale"]) * price

    def equity_usdc(self):
        return self.equity_units / (10 ** self.quote_scale)

    def cash_usdc(self):
        return self.cash_units / (10 ** self.quote_scale)

    # -- signal ------------------------------------------------------------

    def momentum_score(self, symbol):
        """Blended multi-horizon return, volatility-penalised.

        Returns None when there is not even a 6-bar history yet; with a
        partial history the available horizons are re-weighted.
        """
        history = self.closes[symbol]
        if len(history) < 7:
            return None
        total_weight = 0.0
        blended = 0.0
        for horizon, weight in HORIZONS:
            if len(history) > horizon and history[-1 - horizon] > 0:
                blended += weight * (history[-1] / history[-1 - horizon] - 1.0)
                total_weight += weight
        if total_weight == 0:
            return None
        blended /= total_weight

        # Hourly volatility over the last day (or what we have).
        recent = history[-25:]
        returns = [
            recent[i] / recent[i - 1] - 1.0
            for i in range(1, len(recent))
            if recent[i - 1] > 0
        ]
        if len(returns) >= 4:
            mean = sum(returns) / len(returns)
            variance = sum((r - mean) ** 2 for r in returns) / len(returns)
            blended -= VOL_PENALTY * math.sqrt(variance)
        return blended

    def target_weights(self):
        """Desired portfolio weights {symbol: fraction of equity}.

        Symbols absent from the dict have a target of zero (sell / stay
        out).  Cash is whatever is not allocated.
        """
        scores = {}
        for name in self.symbol_names:
            score = self.momentum_score(name)
            if score is not None:
                scores[name] = score

        # No usable history yet (no warmup): mirror the equal-weight
        # baseline so an up market does not leave us behind, then let
        # the first momentum rebalance rotate us into the leaders.
        if len(scores) < len(self.symbol_names) // 2:
            return {name: OPENING_WEIGHT for name in self.symbol_names}

        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        winners = [name for name, score in ranked if score > SCORE_THRESHOLD][:TOP_N]
        if not winners:
            # Broadly negative momentum: cash is the position.  In a
            # falling market this alone beats buy-and-hold, and it
            # keeps drawdown near zero until a trend reappears.
            return {}

        # Scale exposure down as equity drawdown deepens, well before
        # the 25% guardrail could ever be threatened.
        drawdown = 0.0
        if self.peak_equity_units > 0:
            drawdown = 1.0 - self.equity_units / self.peak_equity_units
        if drawdown >= 0.12:
            exposure = 0.4
        elif drawdown >= 0.08:
            exposure = 0.65
        else:
            exposure = 1.0

        cap_weight = min(
            TARGET_WEIGHT, self.caps["max_weight_bps"] / 10000.0 - 0.01
        )
        return {name: cap_weight * exposure for name in winners}

    # -- order construction --------------------------------------------------

    def _client_id(self):
        cid = "o%d" % self._next_client_id
        self._next_client_id += 1
        return cid

    def _buy_order(self, symbol, notional_usdc):
        units = int(notional_usdc * (10 ** self.quote_scale))
        if units < max(self.min_notional_units, 1):
            return None
        return {
            "side": "buy",
            "client_id": self._client_id(),
            "symbol": symbol,
            "notional_quote_units": str(units),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell_order(self, symbol, qty):
        if qty <= 0:
            return None
        return {
            "side": "sell",
            "client_id": self._client_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def rebalance_orders(self, min_trade_fraction=MIN_TRADE_FRACTION):
        """Orders that move the portfolio toward target weights.

        Sells are issued first.  Note the market rule that a sell's
        proceeds never fund a buy in the same reply: buys are sized
        against cash on hand only, and if a rotation needs the sale
        proceeds, the caller schedules a follow-up rebalance on the
        next bar when the cash has landed.
        """
        equity = self.equity_usdc()
        if equity <= 0:
            return [], False
        targets = self.target_weights()
        threshold = max(min_trade_fraction * equity, 5.0)
        max_weight = self.caps["max_weight_bps"] / 10000.0

        sells = []
        buys_wanted = []  # (symbol, notional_usdc) in rank order
        for name in self.symbol_names:
            current = self.position_value_usdc(name)
            target = targets.get(name, 0.0) * equity
            diff = target - current
            if diff < -threshold and current > 0:
                held_qty = self.positions.get(name, 0)
                if target <= 0:
                    qty = held_qty
                else:
                    qty = int(held_qty * (-diff) / current)
                order = self._sell_order(name, qty)
                if order is not None:
                    sells.append(order)
            elif diff > threshold and self.price(name) is not None:
                # Never ask for more than the weight cap allows.
                room = max_weight * equity - current
                notional = min(diff, room * 0.995)
                if notional > 0:
                    buys_wanted.append((name, notional))

        buys = []
        cash_left = self.cash_usdc()
        unfunded = False
        for name, notional in buys_wanted:
            spend = min(notional, cash_left)
            if spend * (10 ** self.quote_scale) < max(self.min_notional_units, 1):
                unfunded = True
                continue
            if spend < notional - threshold:
                unfunded = True
            order = self._buy_order(name, spend)
            if order is not None:
                buys.append(order)
                cash_left -= spend
        # A follow-up bar is needed when sells were sent and some buy
        # could not be fully funded from cash already on hand.
        needs_followup = bool(sells) and unfunded
        return sells + buys, needs_followup

    def emergency_orders(self):
        """Risk exits checked every bar, between scheduled rebalances."""
        # Equity-level guard: flatten well before the 25% drawdown
        # guardrail, then cool off instead of immediately re-buying.
        if self.peak_equity_units > 0:
            drawdown = 1.0 - self.equity_units / self.peak_equity_units
            if drawdown >= DRAWDOWN_FLATTEN and self.positions:
                orders = []
                for name in sorted(self.positions):
                    order = self._sell_order(name, self.positions[name])
                    if order is not None:
                        orders.append(order)
                self.cooldown_until = self.tradable_bars + COOLDOWN_BARS
                self.next_rebalance_at = self.cooldown_until
                return orders

        # Per-position trailing stop.
        orders = []
        for name in sorted(self.positions):
            price = self.price(name)
            peak = self.peak_close_while_held.get(name)
            if price is None or not peak:
                continue
            history = self.closes[name]
            ret_6h = (
                history[-1] / history[-7] - 1.0 if len(history) >= 7 else 0.0
            )
            if price < peak * (1.0 - TRAILING_STOP) and ret_6h < 0:
                order = self._sell_order(name, self.positions[name])
                if order is not None:
                    orders.append(order)
        if orders:
            # Re-evaluate the whole book next bar with the cash back.
            self.next_rebalance_at = min(
                self.next_rebalance_at, self.tradable_bars + 1
            )
        return orders

    # -- protocol ------------------------------------------------------------

    def on_batch(self, batch):
        """Record one batch (bars + account) and return our orders."""
        for bar in batch.get("bars", []):
            name = bar.get("symbol")
            if name in self.symbols:
                scale = self.symbols[name]["price_scale"]
                self.closes[name].append(int(bar["c"]) / (10 ** scale))

        account = batch.get("account", {})
        self.cash_units = int(account.get("cash_quote_units", self.cash_units))
        self.equity_units = int(
            account.get("equity_quote_units", self.equity_units)
        )
        self.positions = {
            p["symbol"]: int(p["qty"])
            for p in account.get("positions", [])
            if int(p["qty"]) > 0
        }
        self.peak_equity_units = max(self.peak_equity_units, self.equity_units)
        for name in self.positions:
            price = self.price(name)
            if price is not None:
                peak = self.peak_close_while_held.get(name, 0.0)
                self.peak_close_while_held[name] = max(peak, price)
        for name in list(self.peak_close_while_held):
            if name not in self.positions:
                del self.peak_close_while_held[name]

        seq = int(batch["seq"])
        if seq < self.warmup_bars:
            # Warmup bar: history only, orders would be rejected.
            return []

        orders = self.emergency_orders()
        if not orders and self.tradable_bars >= self.next_rebalance_at:
            if self.tradable_bars < self.cooldown_until:
                self.next_rebalance_at = self.cooldown_until
            else:
                orders, needs_followup = self.rebalance_orders()
                if needs_followup:
                    # Rotation sells settle into cash next bar; finish
                    # the buys then instead of waiting a full cycle.
                    self.next_rebalance_at = self.tradable_bars + 1
                else:
                    self.next_rebalance_at = (
                        self.tradable_bars + REBALANCE_EVERY
                    )

        # Guardrail insurance: at least 8 trades must happen.  Opening
        # deployment plus scheduled rotations normally clear that easily,
        # but in a dead-flat market the drift threshold could suppress
        # trades, so force a fine-grained rebalance late if needed.
        if not orders and self.tradable_bars >= 40 and self.orders_sent < 8:
            orders, _ = self.rebalance_orders(min_trade_fraction=0.005)
            if not orders and not self.positions and self.cash_usdc() > 0:
                # Still short of the trade minimum and sitting in cash
                # (a flat or falling tape): take small positions in the
                # two least-bad names.  The next scheduled rebalance
                # will exit them again if momentum stays negative, and
                # meeting the guardrail matters more than the small
                # expected cost of two modest round trips.
                scores = {
                    name: self.momentum_score(name)
                    for name in self.symbol_names
                }
                ranked = sorted(
                    (item for item in scores.items() if item[1] is not None),
                    key=lambda item: (-item[1], item[0]),
                )
                for name, _score in ranked[:2]:
                    order = self._buy_order(
                        name, min(0.10 * self.equity_usdc(), self.cash_usdc() / 2)
                    )
                    if order is not None:
                        orders.append(order)
            self.next_rebalance_at = self.tradable_bars + REBALANCE_EVERY

        max_orders = int(self.caps.get("max_orders_per_bar", 16))
        orders = orders[:max_orders]
        self.orders_sent += len(orders)
        self.tradable_bars += 1
        return orders


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(message)
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
