"""Paper bot for seventy-two unseen hourly bars: wait, then pounce.

Christmas-week Solana flow is thin, so forced selling into shallow
pools overshoots and snaps back, while a calm tape just bleeds fees
to anyone churning hourly signals. This bot therefore holds cash by
default and only spends it on two events it can see in the bars:

Capitulation reclaim. When a symbol sits more than ten percent below
its trailing day high yet has already reclaimed half a percent over
three hours without still collapsing on the latest bar, the washout
looks exhausted rather than ongoing. Those names are bought at the
full twenty-five percent weight cap, deepest washout first, at most
four at once. Each carries a six percent hard stop, a trailing exit
that arms once the trade is up four percent, and a thirty-six hour
time stop, because reclaim flow either arrives within two days or
the thesis was wrong.

Confirmed trend sleeve. Cash loses to buy-and-hold in a straight-up
window, so when the whole basket is up over one percent across
twelve hours, checked every twelve bars, exposure scales toward
seventy percent gross spread evenly over every symbol. A basket that
rolls back under minus half a percent over twelve hours cuts the
sleeve again at the next check.

Guardrails sit far inside the contest limits. A ten percent equity
brake flattens the book and stands down until equity recovers close
to its peak, well before the twenty-five percent drawdown limit can
bind. If a dead-flat window produces almost no orders, small late
buys top the count up so the eight-trade minimum still clears.

Everything is deterministic: no clock, no network, no randomness, and
orders decided on one bar fill at the next bar open through the
vendored bars-replay shim.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

WASHOUT = 0.10        # deeper than 10% under the trailing 24h high
RECLAIM_3H = 0.005    # and already up 0.5% over the last three bars
SLOT_FRAC = 0.25      # buy at the per-symbol weight cap
MAX_SLOTS = 4
STOP_LOSS = 0.06
TRAIL_ARM = 0.04      # trailing exit arms above +4%
TRAIL_GAP = 0.025     # then exits 2.5% under the position peak
HOLD_BARS = 36
BRAKE_DD = 0.10       # equity brake, guardrail allows 0.25
TREND_12H = 0.01      # basket +1% over 12h confirms the sleeve
TREND_GROSS = 0.70
TREND_CUT = -0.005
CHECK_EVERY = 12
BUY_SLIP = 300
SELL_SLIP = 500


class ReclaimBot:
    def __init__(self):
        self.closes = {}
        self.highs = {}
        self.opened_at = {}
        self.peak_close = {}
        self.sleeve_names = set()
        self.equity_peak = None
        self.standing_down = False
        self.orders_sent = 0
        self.insurance_rounds = 0

    def remember(self, batch):
        for bar in batch["bars"]:
            name = bar["symbol"]
            self.closes.setdefault(name, []).append(int(bar["c"]))
            self.highs.setdefault(name, []).append(int(bar["h"]))

    def basket_change(self, names, lookback):
        moves = []
        for name in names:
            hist = self.closes.get(name, [])
            if len(hist) > lookback and hist[-1 - lookback] > 0:
                moves.append(hist[-1] / hist[-1 - lookback] - 1.0)
        return sum(moves) / len(moves) if moves else 0.0

    def held_value(self, state, name):
        held = state.positions.get(name)
        return state.value(name, held.qty) if held else 0

    def on_batch(self, state, batch):
        self.remember(batch)
        if state.warming_up:
            return []
        names = [entry["symbol"] for entry in state.hello["symbols"]]
        age = state.seq - state.warmup_bars
        equity = state.equity
        if self.equity_peak is None or equity > self.equity_peak:
            self.equity_peak = equity
        drawdown = 1.0 - equity / self.equity_peak if self.equity_peak else 0.0
        if drawdown > BRAKE_DD:
            self.standing_down = True
        elif self.standing_down and drawdown < BRAKE_DD * 0.35:
            self.standing_down = False

        basket12 = self.basket_change(names, 12)
        orders = []
        exiting = set()

        # Exits before entries: brake, stop, trailing take-profit,
        # sleeve cut on a rolled-over basket, reclaim time stop.
        for name in names:
            held = state.positions.get(name)
            if held is None or held.qty <= 0:
                continue
            close = state.close(name)
            if close is None:
                continue
            self.peak_close[name] = max(self.peak_close.get(name, close), close)
            gain = self.held_value(state, name) / held.cost - 1.0 if held.cost else 0.0
            bars_held = age - self.opened_at.get(name, age)
            reason = None
            if self.standing_down:
                reason = "brake"
            elif gain < -STOP_LOSS:
                reason = "stop"
            elif gain > TRAIL_ARM and close < self.peak_close[name] * (1.0 - TRAIL_GAP):
                reason = "trail"
            elif (name in self.sleeve_names and age >= CHECK_EVERY
                    and age % CHECK_EVERY == 0 and basket12 < TREND_CUT):
                reason = "sleeve-cut"
            elif name not in self.sleeve_names and bars_held >= HOLD_BARS:
                reason = "time"
            if reason and bars_held >= 2:
                orders.append({"side": "sell", "symbol": name, "qty": held.qty,
                               "max_slippage_bps": SELL_SLIP})
                exiting.add(name)

        if not self.standing_down:
            # Capitulation entries, deepest confirmed washout first.
            if age >= 6:
                ranked = []
                for name in names:
                    if name in state.positions or name in exiting:
                        continue
                    hist = self.closes.get(name, [])
                    if len(hist) < 7:
                        continue
                    day_high = max(self.highs[name][-24:])
                    wash = 1.0 - hist[-1] / day_high if day_high else 0.0
                    move3 = hist[-1] / hist[-4] - 1.0
                    move1 = hist[-1] / hist[-2] - 1.0
                    if wash > WASHOUT and move3 > RECLAIM_3H and move1 > -0.01:
                        ranked.append((wash * (1.0 + min(move3 * 8.0, 1.0)), name))
                ranked.sort(reverse=True)
                still_open = sum(1 for n in names
                                 if n in state.positions and n not in exiting)
                free_slots = MAX_SLOTS - still_open
                committed = 0
                for _score, name in ranked[:max(free_slots, 0)]:
                    spend = int(min(SLOT_FRAC * equity, state.cash - committed))
                    headroom = int(0.25 * equity) - self.held_value(state, name)
                    spend = min(spend, max(headroom, 0))
                    if spend > 200_000_000:
                        orders.append({"side": "buy", "symbol": name,
                                       "notional_quote_units": spend,
                                       "max_slippage_bps": BUY_SLIP})
                        committed += spend
                        self.opened_at[name] = age
                        self.peak_close.pop(name, None)

            # Trend sleeve: top exposure up toward the gross target.
            if age >= CHECK_EVERY and age % CHECK_EVERY == 0 and basket12 > TREND_12H:
                gross_now = (sum(self.held_value(state, n) for n in names) / equity
                             if equity else 0.0)
                if gross_now < TREND_GROSS:
                    committed = sum(o.get("notional_quote_units", 0) for o in orders)
                    for name in names:
                        if name in exiting or state.close(name) is None:
                            continue
                        current = self.held_value(state, name) / equity if equity else 0.0
                        target = TREND_GROSS / len(names)
                        if target > current + 0.03:
                            spend = int((target - current) * equity)
                            headroom = int(0.25 * equity) - self.held_value(state, name)
                            spend = min(spend, max(headroom, 0), state.cash - committed)
                            if spend > 1_000_000:  # above the minimum notional
                                orders.append({"side": "buy", "symbol": name,
                                               "notional_quote_units": spend,
                                               "max_slippage_bps": BUY_SLIP})
                                committed += spend
                                self.sleeve_names.add(name)
                                self.opened_at.setdefault(name, age)

            # Trade-count insurance for a window where nothing fires.
            if (age >= 48 and self.orders_sent + len(orders) < 10
                    and self.insurance_rounds < 2
                    and age >= 48 + 12 * self.insurance_rounds):
                self.insurance_rounds += 1
                for name in names:
                    if (name not in state.positions and name not in exiting
                            and state.close(name) is not None
                            and state.cash > int(0.02 * equity)):
                        orders.append({"side": "buy", "symbol": name,
                                       "notional_quote_units": int(0.02 * equity),
                                       "max_slippage_bps": BUY_SLIP})
                        self.opened_at[name] = age
                        break

        for order in orders:
            if order["side"] == "sell":
                self.sleeve_names.discard(order["symbol"])
                self.peak_close.pop(order["symbol"], None)
        orders.sort(key=lambda o: 0 if o["side"] == "sell" else 1)
        orders = orders[:state.hello["caps"]["max_orders_per_bar"]]
        self.orders_sent += len(orders)
        return orders


BOT = ReclaimBot()

if __name__ == "__main__":
    makefun_bars.run(BOT.on_batch)
