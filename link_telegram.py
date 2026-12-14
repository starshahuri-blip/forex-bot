"""
Copies the Telegram bot token and chat ID from the stock bot (~/trading-bot/.env) into this bot's
.env, so both bots post to the same chat. Never prints the secret values.

Run:   python3 link_telegram.py
"""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.expanduser("~/trading-bot/.env")
DST = os.path.join(HERE, ".env")


def read(path):
    vals = {}
    with open(path) as f:
        for line in f:
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_]+)\s*=\s*(.*?)\s*$", line)
            if m:
                vals[m.group(1)] = m.group(2).strip().strip("'\"")
    return vals


src = read(SRC)
token, chat = src.get("TELEGRAM_BOT_TOKEN"), src.get("TELEGRAM_CHAT_ID")
if not token or not chat:
    raise SystemExit("Could not find TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in %s" % SRC)

with open(DST) as f:
    keep = [l for l in f if not re.match(r"\s*(TG_TOKEN|TG_CHAT)\s*=", l)]
if keep and not keep[-1].endswith("\n"):
    keep[-1] += "\n"
keep += ["TG_TOKEN=%s\n" % token, "TG_CHAT=%s\n" % chat]
with open(DST, "w") as f:
    f.writelines(keep)
os.chmod(DST, 0o600)

# send a test message
import urllib.parse
import urllib.request
try:
    data = urllib.parse.urlencode({"chat_id": chat, "text": "FX bot: connected to this chat. You'll get trades, wins/losses and a daily summary."}).encode()
    urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % token, data=data, timeout=15)
    print("OK: Telegram linked and a test message was sent. Check your chat.")
except Exception as e:
    print("Saved, but the test message failed: %s" % str(e).replace(token, "***")[:200])
