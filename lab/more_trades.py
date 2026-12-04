"""Gold signals that trade more often: a buy side, and more markets.

    python lab/more_trades.py

Why (Dec 2026): the gold channel has 8 of the 30 calls it needs before going
public, all SELLs, because both passing rules only trade WITH the slow daily
trend and gold has been falling. Two ways to get more calls, both scored on
the usual bar (PF >= 1.3 in both halves after costs, n >= 30, beats the
shuffled-market luck test). Textbook parameters, never tuned here.

  A. A BUY side for gold that is allowed to buy while the daily trend is down.
  B. The two passing gold rules, unchanged, on the other markets prop firms offer.

About 100 rule/market pairs are scored, so a few will pass by luck. A pass
here earns a private paper test, never a public channel.
"""
from datetime import datetime, timezone

import data
import engine
import run as lab
import strategies as st
from engine import Order
from intraday import make_asia_break, skip_us

RISK_PCT = 0.25        # risk per trade, % of the account (prop-firm safe)

MARKETS = {   # (yahoo symbol, round-trip cost as share of price) - same as the prop-firm scan
    "XAUUSD gold": ("GC=F", 0.00013),
    "XAGUSD silver": ("SI=F", 0.0006),
    "XPTUSD platinum": ("PL=F", 0.001),
    "COPPER": ("HG=F", 0.0008),
    "USOIL WTI": ("CL=F", 0.0004),
    "UKOIL Brent": ("BZ=F", 0.0004),
    "NATGAS": ("NG=F", 0.002),
    "US500": ("ES=F", 0.0001),
    "NAS100": ("NQ=F", 0.0001),
    "US30": ("YM=F", 0.0001),
    "US2000": ("RTY=F", 0.0002),
    "GER40": ("^GDAXI", 0.0001),
    "UK100": ("^FTSE", 0.00015),
    "JP225": ("^N225", 0.0002),
    "BTCUSD": ("BTC-USD", 0.0008),
    "ETHUSD": ("ETH-USD", 0.001),
    "USDJPY": ("JPY=X", 0.00011),
    "AUDJPY": ("AUDJPY=X", 0.0002),
    "AUDUSD": ("AUDUSD=X", 0.00015),
}


def _hour(b):
    return datetime.fromtimestamp(b["t"], tz=timezone.utc).hour


def _day(b):
    return datetime.fromtimestamp(b["t"], tz=timezone.utc).date()


def make_orb(bars, r0, r1, end, close_hour, target_r=1.5):
    """Opening-range breakout: range = high/low of hours r0..r1-1 UTC, trade the
    first close outside it from r1 until `end`, stop at the other side, 1.5R
    target, out at close_hour. One trade a day."""
    taken = set()

    def s(bars, i):
        b = bars[i]
        h = _hour(b)
        if not (r1 <= h < end) or _day(b) in taken:
            return None
        rng = [x for x in bars[max(0, i - 12):i] if _day(x) == _day(b) and r0 <= _hour(x) < r1]
        if len(rng) < max(1, r1 - r0 - 1):
            return None
        hi, lo = max(x["h"] for x in rng), min(x["l"] for x in rng)
        if hi <= lo:
            return None
        if b["c"] > hi:
            taken.add(_day(b))
            return Order(1, b["c"] - lo, target_r, close_hour - h)
        if b["c"] < lo:
            taken.add(_day(b))
            return Order(-1, hi - b["c"], target_r, close_hour - h)
        return None
    return s


def tokyo(bars):
    return make_asia_break(bars)


def new_york(bars):
    """US open range: 13:00-14:59 UTC (covers the 13:30/14:30 cash open), trade 15-17, out 20:00."""
    return make_orb(bars, 13, 15, 18, 20)


def longs_only(make):
    def make2(bars):
        inner = make(bars)

        def s(bars, i):
            o = inner(bars, i)
            return o if o is not None and o.direction > 0 else None
        return s
    return make2


def sma_side(daily, n=200):
    """date -> +1 above / -1 below the 200-day SMA, known at the prior close.
    Slower than the 50/200 EMA cross: gold can be falling for weeks and still
    sit above its 200-day line, so longs are allowed in a bull-market pullback."""
    c = [b["c"] for b in daily]
    days = [_day(b) for b in daily]
    state = {}
    for k in range(n, len(daily)):
        m = sum(c[k - n + 1:k + 1]) / n
        state[days[k]] = 1 if c[k] > m else -1
    order = sorted(state)

    def at(t):
        d = datetime.fromtimestamp(t, tz=timezone.utc).date()
        lo, hi = 0, len(order)
        while lo < hi:
            mid = (lo + hi) // 2
            if order[mid] < d:
                lo = mid + 1
            else:
                hi = mid
        return state[order[lo - 1]] if lo else 0
    return at


def make_dip_daily(bars, stop_atr=3.0, hold=10):
    """Buy the dip in a bull market (Connors RSI-2, daily bars): close above the
    200-day SMA and 2-day RSI below 10 = buy next open; out when a close is back
    above the 5-day SMA, 3 x ATR
    stop, 10 days max. Long only."""
    c = [b["c"] for b in bars]

    def rsi2(i):
        up = dn = 0.0
        for a, b in zip(c[i - 2:i], c[i - 1:i + 1]):
            up += max(b - a, 0)
            dn += max(a - b, 0)
        return 100.0 if dn == 0 else 100 - 100 / (1 + up / dn)

    def s(bars, i):
        if i < 210:
            return None
        sma200 = sum(c[i - 199:i + 1]) / 200
        if c[i] > sma200 and rsi2(i) < 10:
            return Order(1, stop_atr * st._atr(bars, i), 0, hold, exit_above_sma=5)
        return None
    return s


def line(label, trades, days, end_t, luck):
    mid_t = end_t - days * 86400 / 2
    a = [t for t in trades if t["t"] < mid_t]
    b = [t for t in trades if t["t"] >= mid_t]
    last = [t for t in trades if t["t"] >= end_t - 180 * 86400]
    s, sa, sb, sl = (engine.stats(trades, days), engine.stats(a, days / 2),
                     engine.stats(b, days / 2), engine.stats(last, 180))
    ok = sa["pf"] >= 1.3 and sb["pf"] >= 1.3 and s["n"] >= 30 and s["pf"] > luck
    lg = engine.stats([t for t in trades if t["dir"] > 0], days)
    sh = engine.stats([t for t in trades if t["dir"] < 0], days)
    return ok, (f"| {label} | {s['n']} | {s['per_month']} | {s['win']}% | {s['pf']} | "
                f"{sa['pf']} | {sb['pf']} | {sl['pf']} ({sl['n']}) | {lg['pf']} ({lg['n']}) | "
                f"{sh['pf']} ({sh['n']}) | {s['total_r']:+} | {s['max_dd_r']} | "
                f"{round(s['max_dd_r'] * RISK_PCT, 1)}% | {luck or '-'} | {'PASS' if ok else 'no'} |")


HEAD = ("| rule | trades | per month | win | PF | PF 1st half | PF 2nd half | PF last 6m (n) | "
        "PF longs (n) | PF shorts (n) | total R | worst drawdown R | worst drawdown at 0.25% | "
        "luck PF (95%) | verdict |\n|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")


def score(label, bars, make, cost):
    tr = engine.run(bars, make(bars), cost)
    days = (bars[-1]["t"] - bars[0]["t"]) / 86400
    luck = lab.luck_pf(bars, make, cost) if len(tr) >= 10 else 0
    ok, txt = line(label, tr, days, bars[-1]["t"], luck)
    return ok, tr, txt


def main():
    print(f"## Gold: more calls ({datetime.now(timezone.utc):%d %b %Y})\n")
    sym, share = MARKETS["XAUUSD gold"]
    h = data.bars(sym, "60m", "730d")
    d = data.bars(sym, "1d", "20y")
    gcost = lab.MARKETS["gold"][1]
    trend, side = st.daily_trend(d), sma_side(d)
    now = h[-1]["t"]
    print(f"Today: daily 50/200 trend {trend(now):+d}, price vs 200-day SMA {side(now):+d} "
          f"(last close {h[-1]['c']:.2f}).\n")

    print("### A. A buy side for gold\n")
    print(HEAD)
    live = skip_us(st.with_daily_trend(st.make_donchian, trend))
    tk = st.with_daily_trend(tokyo, trend)
    for label, bars, make in (
        ("LIVE channel rule (breakout + daily trend + skip US)", h, live),
        ("Tokyo breakout + daily trend (Staalwag-desk PR #6)", h, tk),
        ("Tokyo breakout, buys only, no trend filter", h, longs_only(tokyo)),
        ("Tokyo breakout + 200-day SMA side (buys in bull-market dips)", h, st.with_daily_trend(tokyo, side)),
        ("live breakout + 200-day SMA side + skip US", h, skip_us(st.with_daily_trend(st.make_donchian, side))),
        ("buy the dip, daily RSI-2 above 200-day SMA (20y daily)", d, make_dip_daily),
    ):
        print(score(label, bars, make, gcost)[2])

    print("\n### B. The two passing gold rules on other markets (unchanged)\n")
    print("Tokyo = 00-02 UTC range, trade 02-08 UTC. New York = 13-15 UTC range, trade 15-18 UTC. "
          "Both only with that market's own daily 50/200 trend.\n")
    print(HEAD)
    passes = []
    for name, (sym, share) in MARKETS.items():
        try:
            hh = h if sym == "GC=F" else data.bars(sym, "60m", "730d")
            dd = d if sym == "GC=F" else data.bars(sym, "1d", "20y")
        except Exception as e:
            print(f"| {name} | skipped: {e} |")
            continue
        if len(hh) < 500 or len(dd) < 260:
            print(f"| {name} | too little data |")
            continue
        closes = sorted(b["c"] for b in hh)
        cost = share * closes[len(closes) // 2]
        tr_ = st.daily_trend(dd)
        for rule, make in (("live breakout + skip US", skip_us(st.with_daily_trend(st.make_donchian, tr_))),
                           ("Tokyo breakout", st.with_daily_trend(tokyo, tr_)),
                           ("New York breakout", st.with_daily_trend(new_york, tr_))):
            if sym == "GC=F" and rule != "New York breakout":
                continue                                  # already in section A
            ok, tr, txt = score(f"{name}: {rule}", hh, make, cost)
            print(txt)
            if ok:
                passes.append((f"{name}: {rule}", tr, hh))

    print("\n### C. What the passes add up to\n")
    pool = []
    for label, make in (("gold LIVE", live), ("gold Tokyo", tk)):
        pool += engine.run(h, make(h), gcost)
    days = (h[-1]["t"] - h[0]["t"]) / 86400
    print(HEAD)
    print(line("gold today: LIVE + Tokyo (one position per rule)", sorted(pool, key=lambda t: t["t"]),
               days, now, 0)[1])
    for label, tr, hh in passes:
        pool += tr
    print(line(f"gold + every pass above ({len(passes)} market rules)", sorted(pool, key=lambda t: t["t"]),
               days, now, 0)[1])
    print("\nPasses: " + (", ".join(p[0] for p in passes) or "none") +
          f".\n\n1h bars: {len(h)}. Gold over the window: {100 * (h[-1]['c'] / h[0]['c'] - 1):+.0f}%.")


if __name__ == "__main__":
    main()
