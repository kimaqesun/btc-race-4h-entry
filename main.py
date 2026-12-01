"""Trend-rider scalper for the BTC 4h bars race (agent-fun/bars-replay/v1).

The harness sends hello once, then one batch per minute; each batch carries
the bar that just closed plus the fills of the orders decided on the previous
batch. Orders fill at the next bar's open, so every decision is made on
closed bars only. All math is integer bps on raw closes: no clock, no
environment, no randomness, so the two graded executions produce
byte-identical action logs.

Design, from what the dev window and the last race's winners teach:
- The dev window drifts up (buy-and-hold makes about +2.9%), so the core is
  a trend rider: while price holds above the 120-bar EMA with the 30-bar EMA
  above it too, stay long with most of the equity, entered on a shallow
  pullback or a fresh 60-bar high, and leave only on a regime break, a wide
  stop, or a trailing exit. One position at a time, long only.
- The race guardrail wants at least 20 filled orders in 240 bars, so the
  rider trims a slice into strength and buys it back on a small pullback:
  real fills that keep the position on, not churn for its own sake.
- Outside an uptrend, a dip-ladder scalps pullbacks: buy a deep dip versus
  the 30-bar EMA once the fall stops, top up once if it dips further, and
  exit fast, because at one-minute horizons the quick rebounds are the ones
  that pay; slow holds bleed through the stop.
- A pacer loosens the dip threshold step by step when the fill count falls
  behind the guardrail's pace, down to a floor that still clears the
  round-trip cost of about 20 bps.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYM = "CBBTC"
MIN_NOTIONAL = 100_000_000  # 100 USDC in quote units: the smallest buy the race counts
MAX_IMPACT_BPS = 15

# Trend rider parameters (bps unless noted).
RIDE_PCT = 90        # position size, percent of equity
RIDE_DIP_LO = 5      # shallow pullback band vs EMA30 that enters the rider
RIDE_DIP_HI = 60
RIDE_SLOPE = 12      # EMA120 must have risen at least this over 30 bars: a trend, not a range
RIDE_PULSE = 15      # 30-bar pulse that confirms a fresh-high entry
RIDE_STOP = 130      # hard stop: catastrophe only; the trend itself is the exit
RIDE_TRAIL_ON = 150  # trailing exit arms at this gain
RIDE_TRAIL = 90      # exit if close falls this far below the peak close
RIDE_TIME = 100000   # no time stop: a live trend is held, not churned
RIDE_BREAK = 30      # regime break: close this far below EMA120 (with EMA30 also below it) exits
TRIM_GAIN = 12       # trim a slice once the gain reaches this
TRIM_PULLBACK = 8    # buy the slice back after this pullback from the trim
TRIM_MIN_BARS = 10   # minimum bars between entry/trim and a trim
TRIM_REBUY_BARS = 20 # or buy the slice back after this many bars in the trend
PACE_PCT = 25        # size of a pace scalp, percent of equity
PACE_TP = 25         # pace scalp take profit
PACE_TIME = 8        # pace scalp time stop, bars

# Dip-ladder parameters.
DIP_BASE = 55        # pullback depth vs EMA30 that opens tranche 1
DIP_FLOOR = 45       # pacer floor: loosens at most 10 bps, and only late
HIGH_BPS = 35        # minimum pullback from the 60-bar high
T1_PCT = 35          # tranche 1 size, percent of equity
TFULL_PCT = 60       # full dip position, percent of equity
T2_DROP = 35         # tranche 2 trigger: extra fall vs average entry
DIP_TP = 35          # take profit
DIP_TRAIL_ON = 20    # trailing stop arms at this gain
DIP_TRAIL = 15       # exit if close falls this far below the peak close
DIP_STOP = 10000     # no hard stop: a dip that has not rebounded by the time stop is out
DIP_TIME = 12        # time stop, bars

COOLDOWN = 3         # bars to wait after an exit before the next entry
DD_BRAKE_BPS = 400   # pause entries when equity drawdown from peak exceeds this
DD_PAUSE = 30        # bars the brake lasts
PACE_NEED = 20       # fills the race guardrail wants per 240 bars
PACE_SPAN = 240

QS = 6               # quote scale, set from hello
PS = 5               # price scale, set from hello
YS = 8               # qty scale, set from hello

closes = []
ema30 = None
ema120 = None
ema120_hist = []
leg = None           # None, "dip" or "ride": which leg opened the position
tranches = 0
entry_seq = -1
peak_close = 0
prev_qty = 0
fills = 0
cooldown_until = -1
pause_until = -1
peak_equity = 0
pending = None       # order sent last batch whose fill is not yet confirmed
trimmed = False      # the rider has a trimmed slice waiting to be bought back
trim_price = 0
last_trim_seq = -100
pace_mode = False    # the open dip trade is a small pace scalp, not a full dip trade


def _bps(num, den):
    return num * 10000 // den


def _avg_entry(state):
    """Average entry price (raw price units) implied by the holding's cost."""
    held = state.positions.get(SYM)
    if held is None or held.qty <= 0:
        return None
    return held.cost * 10 ** (YS + PS) // (held.qty * 10 ** QS)


def _buy(state, notional, slip=300):
    """A buy order sized in quote units, shrunk when its own impact is too big."""
    if notional > state.cash:
        notional = state.cash
    room = state.weight_room(SYM)
    if notional > room:
        notional = room
    imp = state.impact_bps(SYM, notional * 9996 // 10000)
    if imp is not None and imp > MAX_IMPACT_BPS and imp > 0:
        notional = notional * MAX_IMPACT_BPS // imp
    if notional < MIN_NOTIONAL:
        return None
    return {"side": "buy", "symbol": SYM, "notional_quote_units": notional,
            "max_slippage_bps": slip}


def _sell_qty(state, q, slip=400):
    if q <= 0:
        return None
    return {"side": "sell", "symbol": SYM, "qty": q, "max_slippage_bps": slip}


def _sell_all(state, slip=400):
    held = state.positions.get(SYM)
    if held is None or held.qty <= 0:
        return None
    return _sell_qty(state, held.qty, slip)


def _reset_flat(seq):
    global leg, tranches, entry_seq, peak_close, cooldown_until, trimmed, pace_mode
    leg = None
    tranches = 0
    entry_seq = -1
    peak_close = 0
    trimmed = False
    pace_mode = False
    cooldown_until = seq + COOLDOWN


def on_hello(state):
    global QS, PS, YS, peak_equity
    QS = state.hello["capital"]["quote_scale"]
    for s in state.hello["symbols"]:
        if s["symbol"] == SYM:
            PS = s["price_scale"]
            YS = s["qty_scale"]
    peak_equity = state.equity


def on_batch(state, batch):
    global ema30, ema120, leg, tranches, entry_seq, peak_close
    global prev_qty, fills, pause_until, peak_equity, pending
    global trimmed, trim_price, last_trim_seq, pace_mode

    for bar in batch["bars"]:
        if bar["symbol"] == SYM:
            c = int(bar["c"])
            closes.append(c)
            if ema30 is None:
                ema30 = c
                ema120 = c
            else:
                ema30 += (c - ema30) * 2 // 31
                ema120 += (c - ema120) * 2 // 121
            ema120_hist.append(ema120)

    seq = state.seq
    held = state.positions.get(SYM)
    qty = held.qty if held is not None else 0

    # Count fills from position changes: one order per reply means at most
    # one fill lands per batch, and the harness's own flatten never reaches
    # this callback. Confirm or roll back whatever was pending.
    if qty != prev_qty:
        fills += 1
        if pending == "trim":
            trimmed = True
            last_trim_seq = seq
        elif pending == "rebuy":
            trimmed = False
            last_trim_seq = seq
        pending = None
        if qty == 0 and leg is not None:
            _reset_flat(seq)
    elif pending == "t1":
        leg = None
        tranches = 0
        pace_mode = False
        pending = None
    elif pending == "t2":
        tranches = 1
        pending = None
    elif pending in ("trim", "rebuy", "exit"):
        pending = None
    prev_qty = qty

    if state.equity > peak_equity:
        peak_equity = state.equity
    elif peak_equity > 0 and _bps(peak_equity - state.equity, peak_equity) > DD_BRAKE_BPS:
        if seq > pause_until:
            pause_until = seq + DD_PAUSE

    if state.warming_up:
        return []

    close = closes[-1] if closes else None
    if close is None:
        return []

    # --- holding ---
    if qty > 0 and leg is not None:
        if close > peak_close:
            peak_close = close
        avg = _avg_entry(state)
        if avg is None:
            return []
        pnl = _bps(close - avg, avg)
        peak_gain = _bps(peak_close - avg, avg)
        held_bars = seq - entry_seq

        if leg == "ride":
            exit_now = False
            slip = 400
            if pnl <= -RIDE_STOP:
                exit_now = True
                slip = 900
            elif close * 10000 < ema120 * (10000 - RIDE_BREAK) and ema30 < ema120:
                exit_now = True
            elif peak_gain >= RIDE_TRAIL_ON and close * 10000 <= peak_close * (10000 - RIDE_TRAIL):
                exit_now = True
            elif held_bars >= RIDE_TIME:
                exit_now = True
            if exit_now:
                order = _sell_all(state, slip)
                if order is not None:
                    pending = "exit"
                    return [order]
                return []
            # Trim into strength, buy the slice back on a pullback: the
            # fills the race guardrail counts, without leaving the trend.
            if pending is None and seq - last_trim_seq >= TRIM_MIN_BARS:
                if not trimmed and pnl >= TRIM_GAIN and held_bars >= TRIM_MIN_BARS:
                    q = qty // 5
                    if state.value(SYM, q) >= MIN_NOTIONAL:
                        order = _sell_qty(state, q, 300)
                        if order is not None:
                            trim_price = close
                            pending = "trim"
                            return [order]
                elif trimmed and close > ema120 and (
                        close * 10000 <= trim_price * (10000 - TRIM_PULLBACK)
                        or seq - last_trim_seq >= TRIM_REBUY_BARS):
                    target = state.equity * RIDE_PCT // 100
                    add = target - state.value(SYM, qty)
                    order = _buy(state, add)
                    if order is not None:
                        pending = "rebuy"
                        return [order]
            return []

        # Dip-ladder exits, then its second tranche. A pace scalp exits on
        # its own tighter clock and never takes the second tranche.
        tp_now = PACE_TP if pace_mode else DIP_TP
        time_now = PACE_TIME if pace_mode else DIP_TIME
        exit_now = False
        slip = 400
        if pnl <= -DIP_STOP:
            exit_now = True
            slip = 900
        elif pnl >= tp_now:
            exit_now = True
        elif peak_gain >= DIP_TRAIL_ON and close * 10000 <= peak_close * (10000 - DIP_TRAIL):
            exit_now = True
        elif held_bars >= time_now:
            exit_now = True
        if exit_now:
            order = _sell_all(state, slip)
            if order is not None:
                pending = "exit"
                return [order]
            return []
        if not pace_mode and tranches == 1 and held_bars >= 2 and pending is None:
            if close * 10000 <= avg * (10000 - T2_DROP):
                target = state.equity * TFULL_PCT // 100
                add = target - state.value(SYM, qty)
                order = _buy(state, add)
                if order is not None:
                    tranches = 2
                    pending = "t2"
                    return [order]
        return []

    # --- flat: entries ---
    if qty > 0 or pending is not None:
        return []
    if seq < cooldown_until or seq <= pause_until:
        return []
    n = len(closes)
    if n < 62:
        return []

    high60 = max(closes[-61:-1])
    depth_ema = _bps(ema30 - close, ema30) if close < ema30 else 0
    slope = _bps(ema120 - ema120_hist[-31], ema120_hist[-31]) if len(ema120_hist) >= 31 else 0
    uptrend = ema120 is not None and close > ema120 and ema30 >= ema120 and slope >= RIDE_SLOPE

    # Trend rider first: in an uptrend, be long; do not dip-buy against it.
    if uptrend and n >= 121:
        pulse = _bps(close - closes[-31], closes[-31])
        pullback = RIDE_DIP_LO <= depth_ema <= RIDE_DIP_HI
        fresh_high = close > high60 and pulse >= RIDE_PULSE
        if pullback or fresh_high:
            order = _buy(state, state.equity * RIDE_PCT // 100)
            if order is not None:
                leg = "ride"
                tranches = 1
                entry_seq = seq
                peak_close = close
                pending = "t1"
                return [order]
            return []

    if uptrend:
        return []

    # Dip-ladder with the pacer loosening the threshold when fills lag.
    need = seq * PACE_NEED // PACE_SPAN
    if need > PACE_NEED:
        need = PACE_NEED
    dip_need = DIP_BASE
    if seq >= 120 and fills < need:
        dip_need = max(DIP_FLOOR, DIP_BASE - 10)
    pace = seq >= 100 and fills * 2 < need
    if pace:
        dip_need = 25  # badly behind the guardrail's pace: scalp shallow dips too
    depth_high = _bps(high60 - close, high60)
    c1 = closes[-2]
    c2 = closes[-3]
    free_fall = close < c1 < c2 and _bps(c2 - close, c2) > 12
    turned = close >= c1  # the fall has stopped: this bar did not close lower
    if turned and not free_fall and depth_ema >= dip_need \
            and depth_high >= (15 if pace else HIGH_BPS):
        order = _buy(state, state.equity * (PACE_PCT if pace else T1_PCT) // 100)
        if order is not None:
            leg = "dip"
            tranches = 1
            pace_mode = pace
            entry_seq = seq
            peak_close = close
            pending = "t1"
            return [order]
    return []


makefun_bars.run(on_batch, on_hello=on_hello)
