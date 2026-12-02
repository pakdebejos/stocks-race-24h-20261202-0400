"""Variant B: Slow Trend Core + Churn -- stocks-race-24h-20261202-0400.

Design (see NOTES.md):
  * CORE: hold an asset only while its slow trend is up (EMA(FAST) above
    EMA(SLOW), confirmed for CONFIRM bars). Enter on a dip (close at least
    DIP_BPS below its 30-bar high) at up to CORE_BPS of equity per asset.
    Exit on trend flip, a hard stop below the entry fill, or a trailing
    stop below the peak since entry. Few, patient trades.
  * CHURN: while a core is held, trade small slices (CHURN_SIZE_USDC)
    around it, in both directions, to lift the trade count safely above
    the 20-trade guardrail:
      - SELL legs: sell a slice when the close bounces CHURN_UP_BPS above
        the previous 10-bar low; buy it back when the close fades
        CHURN_DN_BPS below the sell fill price.
      - BUY legs: buy a slice when the close dips CHURN_DIP_BPS below the
        previous 10-bar high; sell it when the close rises CHURN_RISE_BPS
        above the buy fill price.
    Each leg costs ~30 bps round-trip, so the trigger spreads must exceed
    that. At most MAX_SELL_LEGS / MAX_BUY_LEGS open legs per asset, with
    a cooldown between churn actions. Churn never runs when flat.

Pure standard library, deterministic: no clock, env, network or unseeded
random. All decisions come from the bars in the batch and the confirmed
fills of the previous batch; position changes are booked only on fills.
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

PARAMS = dict(
    FAST=120,             # fast EMA lookback (bars)
    SLOW=360,             # slow EMA lookback (bars)
    DIP_BPS=60,           # entry needs close >= DIP_BPS below 30-bar high
    CONFIRM=20,           # bars the fast EMA must have stayed above slow
    CORE_BPS=2500,        # core size, bps of equity per asset (25%)
    STOP_BPS=500,         # hard stop below entry fill price
    TRAIL_BPS=400,        # trailing stop below peak since entry
    CHURN_SIZE_USDC=10,    # churn leg size in USDC (0 = churn off)
    CHURN_UP_BPS=80,      # sell leg: bounce above prev 10-bar low
    CHURN_DN_BPS=60,      # sell leg buy-back: fade below sell fill price
    CHURN_DIP_BPS=50,     # buy leg: dip below prev 10-bar high
    CHURN_RISE_BPS=40,    # buy leg sell: rise above buy fill price
    MAX_SELL_LEGS=2,      # max open sell legs per asset
    MAX_BUY_LEGS=2,       # max open buy legs per asset
    CHURN_COOLDOWN=10,    # bars between churn actions per asset
    WARMUP=360,           # bars before core entries are allowed
    LAST_ENTRY_BAR=1320,  # no new core entries after this batch seq
    MAX_SLIP_BPS=500,     # max_slippage_bps on every order
)

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")
QSCALE = 6   # quote (USDC) decimals
PSCALE = 7   # price decimals
QTYSCALE = 8 # quantity decimals


def qty_for_value(value_units, price):
    """Raw token qty worth value_units (micro-USDC) at price (scale 7)."""
    return value_units * 10 ** (QTYSCALE + PSCALE) // (price * 10 ** QSCALE)


class Asset:
    def __init__(self):
        self.closes = []        # int closes, price scale 7
        self.ema_f = None
        self.ema_s = None
        self.up_streak = 0      # consecutive bars fast EMA above slow EMA
        # core bookkeeping (booked only on confirmed fills)
        self.core = False       # core position open
        self.entry = 0          # entry fill price
        self.peak = 0           # highest close since entry
        # churn legs (fill prices; booked only on confirmed fills)
        self.sell_legs = []     # prices slices were sold at
        self.buy_legs = []      # prices slices were bought at
        self.last_churn_bar = -10 ** 9

    def on_bar(self, close, p):
        self.closes.append(close)
        af = 2.0 / (p["FAST"] + 1)
        as_ = 2.0 / (p["SLOW"] + 1)
        if self.ema_f is None:
            self.ema_f = float(close)
            self.ema_s = float(close)
        else:
            self.ema_f = af * close + (1.0 - af) * self.ema_f
            self.ema_s = as_ * close + (1.0 - as_) * self.ema_s
        if self.ema_f > self.ema_s:
            self.up_streak += 1
        else:
            self.up_streak = 0
        if self.core and close > self.peak:
            self.peak = close

    def high30(self):
        return max(self.closes[-30:])

    def low10_prev(self):
        # lowest close of the 10 bars before the latest one
        return min(self.closes[-11:-1]) if len(self.closes) >= 11 else None

    def high10_prev(self):
        # highest close of the 10 bars before the latest one
        return max(self.closes[-11:-1]) if len(self.closes) >= 11 else None


P = PARAMS
assets = {s: Asset() for s in SYMBOLS}
# client_id -> (kind, symbol, leg_price or None)
# kinds: core_buy, core_sell, sell_leg, sell_leg_close, buy_leg, buy_leg_close
pending = {}


def on_batch(state, batch):
    # 1. Book fills / rejections from the previous batch first.
    for f in batch.get("fills", []):
        info = pending.pop(f["client_id"], None)
        if info is None or f.get("status") != "filled":
            continue
        kind, sym, leg_price = info
        a = assets[sym]
        price = int(f["price"])
        if kind == "core_buy":
            a.core = True
            a.entry = price
            a.peak = price
        elif kind == "core_sell":
            a.core = False
            a.entry = 0
            a.peak = 0
            a.sell_legs = []
            a.buy_legs = []
        elif kind == "sell_leg":
            a.sell_legs.append(price)
        elif kind == "sell_leg_close":
            if leg_price in a.sell_legs:
                a.sell_legs.remove(leg_price)
        elif kind == "buy_leg":
            a.buy_legs.append(price)
        elif kind == "buy_leg_close":
            if leg_price in a.buy_legs:
                a.buy_legs.remove(leg_price)

    # 2. Fold in this batch's bars.
    for bar in batch["bars"]:
        sym = bar["symbol"]
        if sym in assets:
            assets[sym].on_bar(int(bar["c"]), P)

    seq = state.seq
    orders = []
    cash_left = state.cash  # buys in one reply may spend at most the cash held

    def send(order, kind, sym, leg_price=None):
        if len(orders) >= 14:  # stay safely under the 16-order cap
            return False
        cid = state.client_id()
        order["client_id"] = cid
        pending[cid] = (kind, sym, leg_price)
        orders.append(order)
        return True

    for sym in SYMBOLS:
        a = assets[sym]
        if not a.closes:
            continue
        close = a.closes[-1]
        held = state.positions.get(sym)
        qty = held.qty if held else 0

        # --- core exit (trend flip / hard stop / trailing stop) ---
        exit_core = False
        if a.core and qty > 0:
            if a.ema_f < a.ema_s:
                exit_core = True
            elif close <= a.entry * (10000 - P["STOP_BPS"]) // 10000:
                exit_core = True
            elif close <= a.peak * (10000 - P["TRAIL_BPS"]) // 10000:
                exit_core = True
        if exit_core:
            send({"side": "sell", "symbol": sym, "qty": qty,
                  "max_slippage_bps": P["MAX_SLIP_BPS"]}, "core_sell", sym)
            continue  # flat after this; no churn on the same bar

        # --- core entry (trend up + confirmed + dip) ---
        if (not a.core and qty == 0 and seq >= P["WARMUP"]
                and seq <= P["LAST_ENTRY_BAR"]
                and a.up_streak >= P["CONFIRM"]
                and close <= a.high30() * (10000 - P["DIP_BPS"]) // 10000):
            target = P["CORE_BPS"] * state.equity // 10000
            room = state.weight_room(sym)
            spend = min(target, room, cash_left)
            if spend >= 1_000_000:  # >= $1 min notional
                send({"side": "buy", "symbol": sym,
                      "notional_quote_units": spend,
                      "max_slippage_bps": P["MAX_SLIP_BPS"]}, "core_buy", sym)
                cash_left -= spend
            continue

        # --- churn (only while a core is held) ---
        if P["CHURN_SIZE_USDC"] <= 0 or not a.core or qty == 0:
            continue
        size_units = P["CHURN_SIZE_USDC"] * 1_000_000
        pos_value = state.value(sym, qty)
        qty_left = qty  # sells in this reply draw it down; never over-sell
        cooled = seq - a.last_churn_bar >= P["CHURN_COOLDOWN"]

        # close sell legs on a fade below their sell price
        for leg in list(a.sell_legs):
            if close <= leg * (10000 - P["CHURN_DN_BPS"]) // 10000:
                spend = min(size_units, cash_left)
                if spend >= 1_000_000:
                    if send({"side": "buy", "symbol": sym,
                             "notional_quote_units": spend,
                             "max_slippage_bps": P["MAX_SLIP_BPS"]},
                            "sell_leg_close", sym, leg):
                        cash_left -= spend
                        a.last_churn_bar = seq
        # close buy legs on a rise above their buy price
        for leg in list(a.buy_legs):
            if close >= leg * (10000 + P["CHURN_RISE_BPS"]) // 10000:
                sell_qty = qty_for_value(size_units, close)
                if (0 < sell_qty < qty_left
                        and state.value(sym, qty_left) >= size_units + 2_000_000):
                    if send({"side": "sell", "symbol": sym, "qty": sell_qty,
                             "max_slippage_bps": P["MAX_SLIP_BPS"]},
                            "buy_leg_close", sym, leg):
                        qty_left -= sell_qty
                        a.last_churn_bar = seq
        # open a sell leg on a bounce off the recent low
        low10 = a.low10_prev()
        if (cooled and low10 is not None
                and len(a.sell_legs) < P["MAX_SELL_LEGS"]
                and close >= low10 * (10000 + P["CHURN_UP_BPS"]) // 10000
                and pos_value >= size_units * (len(a.sell_legs) + 1) + 2_000_000):
            sell_qty = qty_for_value(size_units, close)
            if 0 < sell_qty < qty_left:
                if send({"side": "sell", "symbol": sym, "qty": sell_qty,
                         "max_slippage_bps": P["MAX_SLIP_BPS"]},
                        "sell_leg", sym):
                    qty_left -= sell_qty
                    a.last_churn_bar = seq
        # open a buy leg on a dip below the recent high
        high10 = a.high10_prev()
        if (cooled and high10 is not None
                and len(a.buy_legs) < P["MAX_BUY_LEGS"]
                and close <= high10 * (10000 - P["CHURN_DIP_BPS"]) // 10000):
            spend = min(size_units, cash_left, state.weight_room(sym))
            if spend >= 1_000_000:
                if send({"side": "buy", "symbol": sym,
                         "notional_quote_units": spend,
                         "max_slippage_bps": P["MAX_SLIP_BPS"]},
                        "buy_leg", sym):
                    cash_left -= spend
                    a.last_churn_bar = seq

    return orders


makefun_bars.run(on_batch)
