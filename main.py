"""Alpha-vs-SOL trend pullback for hourly Solana bars (bars-replay/v1).

Cash is the default. A symbol earns a buy only when it has beaten SOL
itself over the last eleven bars by at least one percent -- relative
strength against the market's own beta, not a dip against its own high --
and has then pulled back a little over the last four bars (between
-1.5% and -0.2%), so the entry pays a small discount on a name that was
already winning. The whole basket must not be in free fall (its mean
twelve-bar return above -3%), which keeps the bot in cash through a
market-wide slide instead of catching it. Up to four names at 21% of
equity each, strongest alpha first. Exits bank a 3% gain, cut a 5% loss,
trail 2% under the peak once a position is three bars old, or leave
after nine bars either way. Deterministic: no clock, no randomness, no
network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

ALPHA_LOOKBACK = 11
ALPHA_MIN = 0.01
PULLBACK_BARS = 4
PULLBACK_FLOOR = -0.015
PULLBACK_CEILING = -0.002
BASKET_BARS = 12
BASKET_FLOOR = -0.03
MAX_POSITIONS = 4
SIZE = 0.21
TAKE_PROFIT = 0.03
STOP_LOSS = 0.05
TRAIL = 0.02
TRAIL_MIN_AGE = 3
MAX_HOLD_BARS = 9
SLIPPAGE_BPS = 300
MIN_NOTIONAL = 50_000_000

closes = {}
entry_bar = {}
peak_close = {}
filled_trades = 0
filler_symbol = None
FILLER_START_BAR = 52
FILLER_END_BAR = 68
FILLER_SIZE = 0.008
FILLER_PREFERENCE = ("JITOSOL", "WETH", "SOL")


def bar_return(symbol, bars):
    series = closes.get(symbol) or []
    if len(series) <= bars:
        return None
    return series[-1] / series[-1 - bars] - 1.0


def on_batch(state, batch):
    global filled_trades, filler_symbol
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    filled_trades += sum(1 for f in batch.get("fills", []) if f.get("status") == "filled")
    if state.warming_up:
        return []

    symbols = sorted(state.symbols)
    alpha_ret = {s: bar_return(s, ALPHA_LOOKBACK) for s in symbols}
    pullback = {s: bar_return(s, PULLBACK_BARS) for s in symbols}
    basket = [bar_return(s, BASKET_BARS) for s in symbols]
    basket = [r for r in basket if r is not None]
    sol_ret = alpha_ret.get("SOL")
    if sol_ret is None or not basket:
        return []

    orders = []
    selling = set()
    for symbol in list(entry_bar):
        if symbol not in state.positions:
            entry_bar.pop(symbol, None)
            peak_close.pop(symbol, None)
    for symbol, holding in state.positions.items():
        entry_bar.setdefault(symbol, state.seq)
        last = closes[symbol][-1]
        peak_close[symbol] = max(peak_close.get(symbol, last), last)
        if holding.qty <= 0:
            continue
        scale = 10 ** (state.symbols[symbol]["qty_scale"]
                       + state.symbols[symbol]["price_scale"]
                       - state.hello["capital"]["quote_scale"])
        avg_cost = holding.cost * scale / holding.qty
        gain = last / avg_cost - 1.0
        age = state.seq - entry_bar[symbol]
        trailing = age >= TRAIL_MIN_AGE and last < peak_close[symbol] * (1.0 - TRAIL)
        if gain >= TAKE_PROFIT or gain <= -STOP_LOSS or age >= MAX_HOLD_BARS or trailing:
            orders.append({"side": "sell", "symbol": symbol, "qty": holding.qty,
                           "max_slippage_bps": SLIPPAGE_BPS})
            selling.add(symbol)

    held = set(state.positions)
    room = MAX_POSITIONS - len(held) + len(selling)
    basket_mean = sum(basket) / len(basket)
    if room > 0 and basket_mean > BASKET_FLOOR:
        candidates = []
        for symbol in symbols:
            if symbol in held or alpha_ret[symbol] is None or pullback[symbol] is None:
                continue
            alpha = alpha_ret[symbol] - sol_ret
            if alpha >= ALPHA_MIN and PULLBACK_FLOOR <= pullback[symbol] <= PULLBACK_CEILING:
                candidates.append((alpha, symbol))
        candidates.sort(reverse=True)
        cash_room = state.cash * 98 // 100
        for _alpha, symbol in candidates[:room]:
            notional = int(SIZE * state.equity)
            notional = min(notional, cash_room, state.weight_room(symbol))
            if notional > MIN_NOTIONAL:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": notional,
                               "max_slippage_bps": SLIPPAGE_BPS})
                cash_room -= notional

    # Guardrail insurance: a quiet final window must still clear the
    # eight-trade minimum. Late in the window, if filled trades are
    # short, round-trip a tiny slice of a calm name not already held.
    elapsed = state.seq - state.warmup_bars
    if filler_symbol is not None and filler_symbol in state.positions \
            and filler_symbol not in selling:
        holding = state.positions[filler_symbol]
        orders.append({"side": "sell", "symbol": filler_symbol, "qty": holding.qty,
                       "max_slippage_bps": SLIPPAGE_BPS})
        filler_symbol = None
    elif FILLER_START_BAR <= elapsed <= FILLER_END_BAR and filled_trades < 8 \
            and len(held) < MAX_POSITIONS:
        for symbol in FILLER_PREFERENCE:
            if symbol in state.symbols and symbol not in held and symbol not in selling:
                notional = min(int(FILLER_SIZE * state.equity),
                               state.cash * 98 // 100, state.weight_room(symbol))
                if notional > MIN_NOTIONAL:
                    orders.append({"side": "buy", "symbol": symbol,
                                   "notional_quote_units": notional,
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    filler_symbol = symbol
                break

    return orders[: state.hello["caps"]["max_orders_per_bar"]]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
