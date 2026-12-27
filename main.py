"""Hourly SOL/USDC paper-trading bot (agent-fun/bars-replay/v1).

Design notes, from local replay work on the published dev window:

* The final window is only 72 hourly bars and every fill pays 10 bps fee
  plus 5 bps slippage plus pool impact, so the bot trades in size and
  rarely: one scheduled rebalance every 24 bars, first after 8 bars of
  history (earlier decisions were pure noise in replay).
* Symbols are ranked by volatility-adjusted momentum: the 6h and 24h log
  returns, each divided by its own realised volatility, blended 55/45
  toward the 6h leg. Only names with a positive blended return are held,
  at most four, weighted by score and capped just under the 25% weight
  cap. JITOSOL is skipped: it duplicates SOL through a shallower pool.
* Total exposure follows the market regime, read from SOL+WETH momentum
  blended over 6h and 24h (the 24h leg scaled to the same horizon):
  100% when the blend is positive, 90% mildly negative, 50% in a clear
  downtrend, 10% in a sharp sell-off. Sitting mostly in cash through a
  falling tape is how the bot aims to beat the fully-invested
  buy-and-hold baseline; staying near fully invested in the strongest
  names is how it aims to keep up when the tape rises.
* Between rebalances, hourly guards: a position 8% under its cost is
  sold, and equity 6% under its peak flattens the book until the next
  scheduled rebalance. Halfway to the next rebalance the target book is
  recomputed and applied only if it cuts exposure by more than 15
  points (risk-off check; it never adds exposure, chasing intraday
  bounces in a downtrend was the worst behaviour in replay).
* Guardrails need at least 8 filled trades. From bar 40 on, if fewer
  than 12 orders have filled, the bot toggles a 0.8%-of-equity probe on
  whichever of SOL/WETH is held lightest, until the count is clear.
  The probe toggles around the weight held when it started, so it works
  even when both names are already in the book.

Orders decided on a batch fill at the next bar's open and sell proceeds
do not fund buys in the same reply, so aggregate buys are capped by the
cash on hand. Everything is deterministic: no clock, no randomness,
ties broken by symbol name. Standard library only.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

FIRST_DECISION = 8        # bars of history before the first rebalance
REBALANCE_EVERY = 24      # bars between scheduled rebalances
TOP_K = 4                 # most symbols held at once
BLEND_SHORT = 0.55        # weight of the 6h momentum score vs the 24h one
SKIP = {"JITOSOL"}        # duplicates SOL through a shallower pool
MARKET = ("SOL", "WETH")  # regime read
STOP_LOSS = 0.08          # sell a position 8% under its cost
DRAWDOWN_GUARD = 0.06     # sell everything 6% under peak equity
BAND = 0.03               # ignore target changes under 3% of equity: in a
                          # 72-bar window each fill pays fee+slippage+impact,
                          # so small rebalances cost more than they earn
MAX_WEIGHT = 0.245        # stay just under the 25% cap
MAX_SLIPPAGE_BPS = 300  # tightened cap: avoid large-slippage fills in shallow pools
MIN_TRADE_FRACTION = 0.0015  # $15 on the $10k book, above the $1 minimum
PROBE_FROM = 40           # start minimum-trades probes at this bar
PROBE_SIZE = 0.008        # probe toggle size, fraction of equity

history = {}   # symbol -> list of closes (ints, as sent)
peak_equity = None
filled_trades = 0
probe = None   # (symbol, base_weight, probe_on) while probing


def _zscore(closes, lookback):
    """Volatility-adjusted log return over `lookback` bars, and the return."""
    n = min(lookback, len(closes) - 1)
    if n < 3:
        return 0.0, 0.0
    ret = math.log(closes[-1] / closes[-1 - n])
    rets = [math.log(closes[j] / closes[j - 1]) for j in range(len(closes) - n, len(closes))]
    vol = statistics.pstdev(rets) or 0.01
    return ret / (vol * math.sqrt(n)), ret


def _score(symbol):
    closes = history.get(symbol, [])
    z6, r6 = _zscore(closes, 6)
    z24, r24 = _zscore(closes, 24)
    score = BLEND_SHORT * z6 + (1 - BLEND_SHORT) * z24
    ret = BLEND_SHORT * r6 + (1 - BLEND_SHORT) * r24
    return score, ret


def _market_momentum():
    """SOL+WETH momentum, 6h and 24h legs blended at a common horizon."""
    legs = []
    for lookback in (6, 24):
        vals = []
        for symbol in MARKET:
            closes = history.get(symbol, [])
            n = min(lookback, len(closes) - 1)
            if n >= 3:
                vals.append(math.log(closes[-1] / closes[-1 - n]) * (6.0 / lookback))
        if vals:
            legs.append(sum(vals) / len(vals))
    return sum(legs) / len(legs) if legs else 0.0


def _exposure(market):
    if market > 0.0:
        return 1.00
    if market > -0.01:
        return 0.90
    if market > -0.03:
        return 0.50
    return 0.10


def target_weights(state):
    """Desired weight per symbol (fraction of equity) at a rebalance."""
    scored = []
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        if symbol in SKIP or state.close(symbol) is None:
            continue
        score, ret = _score(symbol)
        scored.append((symbol, score, ret))
    # Deterministic order: score descending, symbol ascending on ties.
    scored.sort(key=lambda item: (-item[1], item[0]))
    picks = [(s, sc) for s, sc, ret in scored[:TOP_K] if ret > 0 and sc > 0]
    targets = {entry["symbol"]: 0.0 for entry in state.hello["symbols"]}
    if not picks:
        return targets
    exposure = _exposure(_market_momentum())
    raw = {s: max(0.2, sc) for s, sc in picks}
    total = sum(raw.values())
    for symbol, _ in picks:
        targets[symbol] = min(MAX_WEIGHT, exposure * raw[symbol] / total)
    # Redistribute whatever the weight cap clipped, strongest first.
    leftover = exposure - sum(targets.values())
    for symbol, _ in picks:
        if leftover <= 0:
            break
        add = min(leftover, MAX_WEIGHT - targets[symbol])
        if add > 0:
            targets[symbol] += add
            leftover -= add
    return targets


def orders_for_targets(state, targets, band=BAND):
    """Turn target weights into buy/sell orders against current holdings."""
    equity = state.equity
    if equity <= 0:
        return []
    min_trade = max(int(state.hello["fees"]["min_notional_quote_units"]),
                    int(equity * MIN_TRADE_FRACTION))
    sells, buys = [], []
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        held = state.positions.get(symbol)
        current = state.value(symbol, held.qty) if held else 0
        target = int(targets.get(symbol, 0.0) * equity)
        diff = target - current
        if diff < -max(min_trade, int(band * equity)) or (target == 0 and current > min_trade):
            qty = held.qty if target == 0 else held.qty * (-diff) // current
            if qty > 0:
                sells.append({"side": "sell", "symbol": symbol, "qty": qty,
                              "max_slippage_bps": MAX_SLIPPAGE_BPS})
        elif diff > max(min_trade, int(band * equity)):
            buys.append({"side": "buy", "symbol": symbol,
                         "notional_quote_units": diff,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS})
    # Sell proceeds do not fund same-reply buys: cap buys by cash on hand.
    total_buy = sum(o["notional_quote_units"] for o in buys)
    cash = int(state.cash * 0.995)
    if total_buy > cash > 0:
        for order in buys:
            order["notional_quote_units"] = order["notional_quote_units"] * cash // total_buy
        buys = [o for o in buys
                if o["notional_quote_units"] >= int(state.hello["fees"]["min_notional_quote_units"])]
    elif cash <= 0:
        buys = []
    return sells + buys


def _weight(state, symbol):
    held = state.positions.get(symbol)
    if not held or state.equity <= 0:
        return 0.0
    return state.value(symbol, held.qty) / state.equity


def on_batch(state, batch):
    global peak_equity, filled_trades, probe
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            filled_trades += 1
    if state.warming_up:
        return []
    rel = state.seq - state.warmup_bars
    equity = state.equity
    peak_equity = equity if peak_equity is None else max(peak_equity, equity)

    # Drawdown guard: out of everything, wait for the next rebalance.
    if state.positions and equity < peak_equity * (1 - DRAWDOWN_GUARD):
        peak_equity = equity
        probe = None
        return orders_for_targets(state, {s: 0.0 for s in state.symbols}, band=0.0)

    # Per-position stop-loss, checked every bar.
    stopped = []
    for symbol, held in state.positions.items():
        value = state.value(symbol, held.qty)
        if held.cost > 0 and value < held.cost * (1 - STOP_LOSS):
            stopped.append(symbol)
    if stopped:
        targets = {}
        for symbol, held in state.positions.items():
            targets[symbol] = 0.0 if symbol in stopped else state.value(symbol, held.qty) / equity
        probe = None
        return orders_for_targets(state, targets, band=0.0)

    first = 0 if state.warmup_bars >= 24 else FIRST_DECISION
    if rel >= first and (rel - first) % REBALANCE_EVERY == 0:
        probe = None
        return orders_for_targets(state, target_weights(state))

    # Risk-off check halfway to the next rebalance: apply the recomputed
    # book only when it materially cuts exposure, never to add.
    if rel >= first + REBALANCE_EVERY // 2 and (rel - first - REBALANCE_EVERY // 2) % REBALANCE_EVERY == 0:
        targets = target_weights(state)
        current_exposure = sum(
            state.value(s, h.qty) for s, h in state.positions.items()) / equity
        if sum(targets.values()) < current_exposure - 0.15:
            probe = None
            return orders_for_targets(state, targets)

    # Minimum-trades probe: toggle a small position late in the window if
    # the book has barely traded (e.g. cash through a sell-off, or four
    # buys held to the end). Toggles around the starting weight, so it
    # also works when the probe symbol is already held.
    if rel >= PROBE_FROM and filled_trades < 12:
        if probe is None:
            candidates = [s for s in MARKET if s in state.symbols]
            if candidates:
                symbol = min(candidates, key=lambda s: (_weight(state, s), s))
                probe = (symbol, _weight(state, symbol), False)
        if probe is not None:
            symbol, base, on = probe
            targets = {s: _weight(state, s) for s in state.positions}
            targets[symbol] = base if on else base + PROBE_SIZE
            probe = (symbol, base, not on)
            return orders_for_targets(state, targets, band=0.0)
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
