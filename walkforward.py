"""
Walk-forward test: "tune on the last 60 days, trade the next 30, repeat."

This is the honest way to use short windows. Every 30 days the program picks the settings that
did best over the PREVIOUS 60 days, then trades them on the NEXT 30 days, which it has not seen.
It repeats that across 2 years of real OANDA bid/ask prices, so the result is what you would
actually have earned by re-tuning every month, not what looks good in hindsight.

It also tests chart-reading and macro rules as add-ons to today's bot:
  daily  = big-picture trend: only buy when the DAILY chart is above its 20-day average (sell below)
  news   = no new trades around US news times (8:30, 10:00 and 14:00 New York time)
  overlap= only trade the London/New York overlap (12:00-16:00 UTC), the busiest, cheapest hours

Run:   cd ~/forex-bot && git pull && nohup python3 walkforward.py > walkforward.txt 2>&1 &
Check: tail -n 5 walkforward.txt         (about 10-20 minutes; last line says FINISHED)
"""
import math
import os
from array import array
import sys
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York")
except Exception:                      # very old Python: fall back to a fixed offset
    NY = timezone(timedelta(hours=-5))

import config as cfg
from oanda import Oanda, load_env
from research import aggregate, fetch
from strategy import atr_adx, ema

HERE = os.path.dirname(os.path.abspath(__file__))
DAYS = 730
TRAIN_DAYS = 60
TEST_DAYS = 30
MIN_TRAIN_TRADES = 8
SLIP_PIPS = 0.2          # extra cost per side on market fills (entry, stop, evening close)
DAY = 86400

# Settings the monthly re-tune may choose from (12 combinations)
GRID = [(adx, stop, tgt) for adx in (20, 30) for stop in (1.5, 2.5) for tgt in (1.5, 2.0, 3.0)]
DEFAULT = (cfg.ADX_MIN, cfg.STOP_ATR, cfg.TARGET_R)          # what the live bot uses

VARIANTS = [
    ("A  Bot as it runs today",              1,  ()),
    ("B  + daily-chart trend",               1,  ("daily",)),
    ("C  + news blackout",                   1,  ("news",)),
    ("D  + London/NY overlap only",          1,  ("overlap",)),
    ("E  B + C + D together",                1,  ("daily", "news", "overlap")),
    ("F  E on 15-minute bars",               3,  ("daily", "news", "overlap")),
    ("G  B + C on 1-hour bars",              12, ("daily", "news")),
]
NEWS_ET = [(8 * 60 + 15, 9 * 60), (9 * 60 + 45, 10 * 60 + 30), (13 * 60 + 45, 14 * 60 + 45)]

sys.stdout.reconfigure(line_buffering=True)


# ---------------------------------------------------------------- preparing each pair
class Pair:
    def __init__(self, d, pip):
        self.d = d
        self.pip = pip
        n = len(d["t"])
        self.t = d["t"]
        self.h = [(d["bh"][i] + d["ah"][i]) / 2 for i in range(n)]
        self.l = [(d["bl"][i] + d["al"][i]) / 2 for i in range(n)]
        self.c = [(d["bc"][i] + d["ac"][i]) / 2 for i in range(n)]
        self.ef = ema(self.c, cfg.EMA_FAST)
        self.es = ema(self.c, cfg.EMA_SLOW)
        self.atr, self.adx = atr_adx(self.h, self.l, self.c, cfg.ATR_PERIOD)
        self.hour = [(x // 3600) % 24 for x in self.t]
        self.wd = [((x // DAY) + 3) % 7 for x in self.t]           # 0 = Monday
        self.flat = [self.wd[i] > 4 or self.hour[i] >= cfg.FLATTEN_UTC or self.hour[i] < cfg.SESSION_START_UTC
                     for i in range(n)]
        # daily trend from the previous completed UTC day: +1 above its 20-day average, -1 below
        day_close, order = {}, []
        for i in range(n):
            k = self.t[i] // DAY
            if k not in day_close:
                order.append(k)
            day_close[k] = self.c[i]
        closes = [day_close[k] for k in order]
        e20 = ema(closes, 20)
        trend = {}
        for j in range(1, len(order)):
            if e20[j - 1] is not None:
                trend[order[j]] = 1 if closes[j - 1] > e20[j - 1] else -1
        self.dtrend = [trend.get(self.t[i] // DAY, 0) for i in range(n)]
        # breakout candidates (same rule as the live bot, lowest ADX in the grid)
        self.cands = []
        nb = cfg.BREAKOUT_BARS
        for i in range(max(cfg.EMA_SLOW + 50, nb + 1), n - 1):
            a, x, f, s = self.atr[i], self.adx[i], self.ef[i], self.es[i]
            if a is None or x is None or f is None or s is None or a <= 0 or x < 20:
                continue
            if self.h[i] - self.l[i] > cfg.MAX_BAR_ATR * a:
                continue
            c = self.c[i]
            side = 0
            if c > max(self.h[i - nb:i]) and f > s and c > f:
                side = 1
            elif c < min(self.l[i - nb:i]) and f < s and c < f:
                side = -1
            if side:
                self.cands.append((i, side))
        # keep only what the simulation needs, in compact form (the server has little memory)
        self.atr = array("d", [x or 0.0 for x in self.atr])
        self.adx = array("d", [x or 0.0 for x in self.adx])
        self.hour = bytes(self.hour)
        self.wd = bytes(self.wd)
        self.flat = bytes(self.flat)
        self.dtrend = array("b", self.dtrend)
        del self.h, self.l, self.c, self.ef, self.es

    def allowed(self, i, side, filters):
        j = i + 1
        t = self.t[j]
        wd, hr = self.wd[j], self.hour[j]
        if wd > 4 or not (cfg.SESSION_START_UTC <= hr < cfg.SESSION_END_UTC):
            return False
        if wd == 4 and hr >= cfg.FRIDAY_LAST_ENTRY_UTC:
            return False
        if "daily" in filters and self.dtrend[i] != side:
            return False
        if "overlap" in filters and not (12 <= hr < 16):
            return False
        if "news" in filters:
            et = datetime.fromtimestamp(t, NY)
            m = et.hour * 60 + et.minute
            if any(a <= m < b for a, b in NEWS_ET):
                return False
        return True

    def simulate(self, filters, combo):
        """Trades as (entry_time, R). Real bid/ask fills, stop checked before target."""
        adx_min, stop_atr, tgt = combo
        d = self.d
        out = []
        busy = -1
        n = len(self.t)
        for i, side in self.cands:
            if i < busy or self.adx[i] < adx_min or not self.allowed(i, side, filters):
                continue
            e = i + 1
            dist = max(stop_atr * self.atr[i], cfg.MIN_STOP_PIPS * self.pip)
            if d["ao"][e] - d["bo"][e] > cfg.MAX_SPREAD_FRAC * dist:
                continue
            slip = SLIP_PIPS * self.pip
            entry = (d["ao"][e] if side > 0 else d["bo"][e]) + side * slip
            sl = entry - side * dist
            tp = entry + side * tgt * dist
            j = e
            exit_px = None
            while j < n:
                if side > 0:
                    o, hi, lo = d["bo"][j], d["bh"][j], d["bl"][j]
                else:
                    o, hi, lo = d["ao"][j], d["ah"][j], d["al"][j]
                if j > e and self.flat[j]:
                    exit_px = o - side * slip
                elif (side > 0 and o <= sl) or (side < 0 and o >= sl):
                    exit_px = o - side * slip
                elif (side > 0 and lo <= sl) or (side < 0 and hi >= sl):
                    exit_px = sl - side * slip
                elif (side > 0 and hi >= tp) or (side < 0 and lo <= tp):
                    exit_px = tp
                if exit_px is not None:
                    break
                best = hi if side > 0 else lo
                if (best - entry) * side >= cfg.BREAKEVEN_AT_R * dist and (sl - entry) * side < 0:
                    sl = entry
                j += 1
            if exit_px is None:
                break
            out.append((self.t[e], side * (exit_px - entry) / dist))
            busy = j
        return out


# ---------------------------------------------------------------- walk-forward
def window_sum(trades, a, b):
    rs = [r for t, r in trades if a <= t < b]
    return len(rs), sum(rs)


def tstat(xs):
    if len(xs) < 3:
        return 0.0
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))
    return m / sd * math.sqrt(len(xs)) if sd > 0 else 0.0


def walk(by_combo, t0, t1):
    """Returns monthly rows: (start, chosen combo or None, trades, R)."""
    rows = []
    ws = t0 + TRAIN_DAYS * DAY
    while ws + TEST_DAYS * DAY <= t1:
        best, best_r = None, 0.0
        for combo, trades in by_combo.items():
            n, r = window_sum(trades, ws - TRAIN_DAYS * DAY, ws)
            if n >= MIN_TRAIN_TRADES and r > best_r:
                best, best_r = combo, r
        if best is None:
            rows.append((ws, None, 0, 0.0))                 # nothing worked lately: sit out
        else:
            n, r = window_sum(by_combo[best], ws, ws + TEST_DAYS * DAY)
            rows.append((ws, best, n, r))
        ws += TEST_DAYS * DAY
    return rows


def fixed_rows(trades, t0, t1):
    rows = []
    ws = t0 + TRAIN_DAYS * DAY
    while ws + TEST_DAYS * DAY <= t1:
        n, r = window_sum(trades, ws, ws + TEST_DAYS * DAY)
        rows.append((ws, DEFAULT, n, r))
        ws += TEST_DAYS * DAY
    return rows


def describe(rows):
    traded = [r for _, c, _, r in rows if c is not None]
    tot = sum(r for _, _, _, r in rows)
    n = sum(k for _, _, k, _ in rows)
    pos = sum(1 for _, c, _, r in rows if c is not None and r > 0)
    sat = sum(1 for _, c, _, _ in rows if c is None)
    return {"R": tot, "n": n, "pos": pos, "months": len(rows), "sat": sat,
            "t": tstat([r for _, _, _, r in rows]), "traded": len(traded)}


def fmt(s):
    return ("%+7.1fR (%+6.1f%%) | %4d trades | %2d of %2d months up | sat out %2d | t %+5.2f"
            % (s["R"], s["R"] * cfg.RISK_PER_TRADE * 100, s["n"], s["pos"], s["months"], s["sat"], s["t"]))


def verdict(s):
    if s["R"] > 0 and s["t"] >= 2.0 and s["pos"] >= 0.6 * max(1, s["traded"]):
        return "PROMISING"
    if s["R"] > 0:
        return "POSITIVE BUT COULD BE LUCK"
    return "LOSES"


def main():
    env = load_env(os.path.join(HERE, ".env"))
    api = Oanda(env["OANDA_TOKEN"], env["OANDA_ACCOUNT"], env.get("OANDA_ENV", "practice"))
    specs = api.instruments(cfg.PAIRS)
    print("WALK-FORWARD TEST: tune on the last %d days, trade the next %d, repeat for %d days"
          % (TRAIN_DAYS, TEST_DAYS, DAYS))
    print("Pairs: %s | real OANDA bid/ask prices | R = amount risked per trade (2%% of account)\n"
          % ", ".join(cfg.PAIRS))

    raw = {}
    for p in cfg.PAIRS:
        print("Downloading %s ..." % p)
        raw[p] = fetch(api, p, DAYS)
    t0 = max(raw[p]["t"][0] for p in cfg.PAIRS) + 30 * DAY      # leave room for indicators to warm up
    t1 = min(raw[p]["t"][-1] for p in cfg.PAIRS)

    results = []
    for name, k, filters in VARIANTS:
        print("Testing %s ..." % name)
        by_combo = {combo: [] for combo in GRID}
        for p in cfg.PAIRS:                       # one pair at a time to save memory
            pr = Pair(aggregate(raw[p], k), 10 ** specs[p]["pipLocation"])
            for combo in GRID:
                by_combo[combo] += pr.simulate(filters, combo)
            del pr
        for combo in GRID:
            by_combo[combo].sort()
        fx = describe(fixed_rows(by_combo[DEFAULT], t0, t1))
        rows = walk(by_combo, t0, t1)
        wf = describe(rows)
        hind = max(GRID, key=lambda c: window_sum(by_combo[c], t0 + TRAIN_DAYS * DAY, t1)[1])
        hn, hr = window_sum(by_combo[hind], t0 + TRAIN_DAYS * DAY, t1)
        ln, lr = window_sum(by_combo[DEFAULT], t1 - 28 * DAY, t1)
        results.append((name, fx, wf, rows, (hind, hn, hr), (ln, lr)))

    print("\n" + "=" * 100)
    print("RESULTS (every month below was traded on data the settings had NOT seen)")
    print("=" * 100)
    for name, fx, wf, rows, (hind, hn, hr), (ln, lr) in results:
        print("\n" + name)
        print("  fixed settings      " + fmt(fx))
        print("  re-tuned monthly    " + fmt(wf) + "   -> " + verdict(wf))
        print("  hindsight best      %+7.1fR with ADX %d, stop %.1f ATR, target %.1fR  (NOT achievable: "
              "chosen after the fact)" % (hr, hind[0], hind[1], hind[2]))
        print("  last 4 weeks        %+7.1fR on %d trades with today's settings" % (lr, ln))

    best = max(results, key=lambda x: x[2]["R"])
    print("\n" + "=" * 100)
    print("MONTH BY MONTH for the best re-tuned version: %s" % best[0])
    for ws, combo, n, r in best[3]:
        m = datetime.fromtimestamp(ws, timezone.utc).strftime("%Y-%m-%d")
        if combo is None:
            print("  %s  sat out (nothing worked in the previous 60 days)" % m)
        else:
            print("  %s  ADX %d stop %.1f target %.1f  %3d trades  %+6.1fR" % (m, combo[0], combo[1], combo[2], n, r))

    print("\nHOW TO READ THIS")
    print("  PROMISING = made money re-tuning monthly, t >= 2, and most traded months were up.")
    print("  'Hindsight best' shows how much better things LOOK when you pick settings after seeing")
    print("  the results. The gap between that line and 're-tuned monthly' is the curve-fitting trap.")
    print("FINISHED")


if __name__ == "__main__":
    main()
