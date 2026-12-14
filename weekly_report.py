"""
Weekly health and results report for the forex bot. Read-only: it changes nothing.

Run:   python3 weekly_report.py        (last 7 days, plus everything since the bot started)
       python3 weekly_report.py 30     (last 30 days)
"""
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import config as cfg
from oanda import Oanda, OandaError, load_env

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "bot.log")
ENV = os.path.join(HERE, ".env")
START_BALANCE = 100000.0          # practice account's opening balance
DATA_MODE_START = "2026-12-14T02"  # trades opened after this use the smaller data-mode risk


def sh(cmd):
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception:
        return ""


def ts(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def line_time(line):
    try:
        return datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def summarize(trades, bal):
    pls = [float(t.get("realizedPL", 0)) + float(t.get("financing", 0)) for t in trades]
    if not pls:
        return "no closed trades"
    # R = result divided by the amount risked; risk was 2% per trade before data mode (Dec 14, 2026)
    rr = sum(p / ((0.02 if t["openTime"] < DATA_MODE_START else cfg.RISK_PER_TRADE) * bal)
             for p, t in zip(pls, trades))
    wins = [p for p in pls if p > 0]
    loss = [p for p in pls if p <= 0]
    gw, gl = sum(wins), -sum(loss)
    pf = gw / gl if gl > 0 else float("inf")
    return ("%d trades | win %.0f%% | P&L %+.2f USD (%+.2f%%) | about %+.1fR | profit factor %.2f | "
            "avg win %+.0f, avg loss %+.0f"
            % (len(pls), 100 * len(wins) / len(pls), sum(pls), 100 * sum(pls) / bal, rr, pf,
               gw / len(wins) if wins else 0, -gl / len(loss) if loss else 0))


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    print("FOREX BOT REPORT  %s UTC  (window: last %d days)" % (now.strftime("%Y-%m-%d %H:%M"), days))
    print("=" * 78)

    # ---------- 1. Is it running, and with the current login? ----------
    active = sh("systemctl is-active forexbot") or "unknown"
    started = sh("systemctl show forexbot -p ActiveEnterTimestamp --value")
    print("SERVICE   %s   (running since %s)" % (active, started or "?"))
    stale = False
    try:
        st = datetime.strptime(" ".join(started.split()[1:3]), "%Y-%m-%d %H:%M:%S")
        tz_out = sh("date +%z")
        off = timedelta(hours=int(tz_out[:3]), minutes=int(tz_out[0] + tz_out[3:])) if tz_out else timedelta(0)
        st = (st - off).replace(tzinfo=timezone.utc)
        env_mtime = datetime.fromtimestamp(os.path.getmtime(ENV), timezone.utc)
        if env_mtime > st:
            stale = True
            print("  !! The login file (.env) changed AFTER the bot started, so the bot is still using")
            print("     the old login. Fix:  sudo systemctl restart forexbot")
    except Exception:
        pass

    # ---------- 2. Log health ----------
    lines = []
    if os.path.exists(LOG):
        with open(LOG, errors="replace") as f:
            lines = f.read().splitlines()
    recent = [(line_time(l), l) for l in lines]
    recent = [(t, l) for t, l in recent if t and t >= since]
    fails = [l for t, l in recent if "Cycle failed" in l]
    auth = [l for t, l in recent if "401" in l or "authorization" in l.lower()]
    ok = [t for t, l in recent if l[20:].startswith("Account ")]
    opened = [l for t, l in recent if "OPENED " in l]
    print("LOG       %d good trading-hour cycles, %d failed cycles (%d login errors), %d trades opened"
          % (len(ok), len(fails), len(auth), len(opened)))
    if ok:
        print("          last good cycle: %s UTC" % ok[-1].strftime("%a %Y-%m-%d %H:%M"))
    if fails:
        first_fail = next(t for t, l in recent if "Cycle failed" in l)
        print("          failures since: %s UTC" % first_fail.strftime("%a %Y-%m-%d %H:%M"))
        print("          last error: %s" % fails[-1][20:160])
    if auth and not ok:
        print("  !! Every cycle in this window failed with a login error: the bot has NOT been trading.")

    # ---------- 3. Results from OANDA's own records ----------
    env = load_env(ENV)
    api = Oanda(env["OANDA_TOKEN"], env["OANDA_ACCOUNT"], env.get("OANDA_ENV", "practice"))
    try:
        acct = api.summary()
        closed = api.closed_trades(500)
        open_t = api.open_trades()
    except OandaError as e:
        print("OANDA     could not read the account: %s" % str(e)[:150])
        return
    bal = float(acct["balance"])
    print("ACCOUNT   %s  balance %.2f  NAV %.2f  open trades %d  (since start %+.2f%%)"
          % (env.get("OANDA_ENV", "practice").upper(), bal, float(acct["NAV"]), len(open_t),
             100 * (bal - START_BALANCE) / START_BALANCE))

    week = [t for t in closed if ts(t["closeTime"]) >= since]
    print("\nTHIS WINDOW   " + summarize(week, bal))
    print("ALL TIME      " + summarize(closed, bal))
    if closed:
        first = min(ts(t["openTime"]) for t in closed)
        last = max(ts(t["closeTime"]) for t in closed)
        print("              first trade %s, last trade %s" % (first.strftime("%Y-%m-%d"), last.strftime("%Y-%m-%d")))

    # by pair
    print("\nBY PAIR (all time)")
    for p in sorted({t["instrument"] for t in closed}):
        print("  %-8s %s" % (p, summarize([t for t in closed if t["instrument"] == p], bal)))

    # by week, to see the trend
    print("\nBY WEEK (all time)")
    weeks = {}
    for t in closed:
        d = ts(t["closeTime"])
        k = (d - timedelta(days=d.weekday())).strftime("%Y-%m-%d")
        weeks.setdefault(k, []).append(float(t.get("realizedPL", 0)) + float(t.get("financing", 0)))
    for k in sorted(weeks):
        print("  week of %s  %3d trades  %+9.2f USD" % (k, len(weeks[k]), sum(weeks[k])))

    # ---------- 4. Server ----------
    mem = sh("free -m | awk 'NR==2{print $3\"/\"$2\" MB used\"} NR==3{print \"swap \"$3\"/\"$2\" MB\"}'")
    print("\nSERVER    " + " | ".join(mem.splitlines()) + " | disk " + sh("df -h / | awk 'NR==2{print $5}'"))

    # ---------- 5. Verdict ----------
    print("\nCHECKS")
    print("  [%s] bot running" % ("OK" if active == "active" else "!!"))
    print("  [%s] using current login" % ("!!" if stale else "OK"))
    print("  [%s] no failed cycles this window" % ("OK" if not fails else "!!"))
    hit_dd = os.path.exists(os.path.join(HERE, "HALT"))
    print("  [%s] not halted by the -15%% drawdown limit" % ("!!" if hit_dd else "OK"))
    print("  [%s] not paused by a STOP file" % ("!!" if os.path.exists(os.path.join(HERE, "STOP")) else "OK"))
    print("END OF REPORT")


if __name__ == "__main__":
    main()
