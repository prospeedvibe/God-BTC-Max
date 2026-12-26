import os, asyncio, requests
from datetime import datetime, timezone
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

TOKEN = os.environ.get("BOT_TOKEN")
VALID_TF = {"4h", "1d"}
SUBSCRIBERS = set()
LAST_ALERT = {}

# ---------- DATA: NO BINANCE (451 BLOCK) ----------
def live_price():
    try:
        r = requests.get("https://api.coinbase.com/v2/prices/BTC-USD/spot", timeout=8)
        r.raise_for_status()
        return float(r.json()["data"]["amount"]), "Coinbase"
    except Exception:
        pass
    r = requests.get("https://api.kraken.com/0/public/Ticker",
                     params={"pair": "XBTUSD"}, timeout=8)
    r.raise_for_status()
    return float(list(r.json()["result"].values())[0]["c"][0]), "Kraken"

def klines(tf="4h", limit=300):
    interval = {"4h": 240, "1d": 1440}[tf]
    r = requests.get("https://api.kraken.com/0/public/OHLC",
        params={"pair": "XBTUSD", "interval": interval}, timeout=10)
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise ValueError(f"Kraken error: {data['error']}")
    rows = list(data["result"].values())[0]
    if len(rows) < 50:
        raise ValueError("Bad candle data from Kraken")
    c = [{"t": int(x[0])*1000, "o": float(x[1]), "h": float(x[2]),
          "l": float(x[3]), "c": float(x[4])} for x in rows[-limit:]]
    return c[:-1]  # closed candles only

def atr(c, n=14):
    trs = [max(c[i]["h"]-c[i]["l"], abs(c[i]["h"]-c[i-1]["c"]),
               abs(c[i]["l"]-c[i-1]["c"])) for i in range(1, len(c))]
    return sum(trs[-n:]) / min(n, len(trs))

# ---------- STRUCTURE B ----------
def pivots(c, n=3):
    p = []
    for i in range(n, len(c)-n):
        if c[i]["h"] > max(x["h"] for x in c[i-n:i]+c[i+1:i+n+1]):
            p.append([i, "H", c[i]["h"]])
        if c[i]["l"] < min(x["l"] for x in c[i-n:i]+c[i+1:i+n+1]):
            p.append([i, "L", c[i]["l"]])
    out = []
    for x in sorted(p):
        if out and out[-1][1] == x[1]:
            if (x[1]=="H" and x[2]>out[-1][2]) or (x[1]=="L" and x[2]<out[-1][2]):
                out[-1] = x
        else:
            out.append(x)
    return out

def bias_1d():
    p = pivots(klines("1d"))
    if len(p) < 4: return "NEUTRAL"
    a,b,d,e = p[-4:]; seq = a[1]+b[1]+d[1]+e[1]
    if seq=="HLHL" and d[2]<a[2] and e[2]<b[2]: return "BEARISH"
    if seq=="LHLH" and d[2]>a[2] and e[2]>b[2]: return "BULLISH"
    return "NEUTRAL"

# ---------- FVG A ----------
def find_fvg(c, direction, after_i, zone):
    for i in range(len(c)-1, max(2, after_i), -1):
        a, d, m = c[i-2], c[i], c[i-1]
        if abs(m["c"]-m["o"]) <= 0.5*((m["h"]-m["l"]) or 1):
            continue
        if direction=="SELL" and a["l"] > d["h"]:
            top, bottom = a["l"], d["h"]
            if any(x["h"] >= top for x in c[i+1:]): continue
            if zone[0] <= (top+bottom)/2 <= zone[1]:
                return {"top":top,"bottom":bottom,"mid":(top+bottom)/2}
        if direction=="BUY" and a["h"] < d["l"]:
            top, bottom = d["l"], a["h"]
            if any(x["l"] <= bottom for x in c[i+1:]): continue
            if zone[0] <= (top+bottom)/2 <= zone[1]:
                return {"top":top,"bottom":bottom,"mid":(top+bottom)/2}
    return None

# ---------- ANALYZE ----------
def analyze(tf="4h"):
    if tf not in VALID_TF:
        return {"score":0,"text":"❌ Swing only: /banksetup 4h or /banksetup 1d"}
    price, src = live_price()
    c = klines(tf)
    if abs(price-c[-1]["c"])/price > 0.05:
        return {"score":0,"text":"❌ Price data mismatch, try again."}
    p = pivots(c)
    now = datetime.now(timezone.utc).strftime("%H:%M UTC")
    if len(p) < 4:
        return {"score":0,"text":"⏳ Structure never form. WAIT."}
    a,b,d,e = p[-4:]; seq = a[1]+b[1]+d[1]+e[1]

    if seq=="HLHL" and d[2]<a[2] and e[2]<b[2]:
        direction="SELL"; zone=(e[2],d[2])
        trade_zone=((zone[0]+zone[1])/2, zone[1])
        label=f"LH {d[2]:,.0f} → LL {e[2]:,.0f}"; after_i=d[0]
    elif seq=="LHLH" and d[2]>a[2] and e[2]>b[2]:
        direction="BUY"; zone=(d[2],e[2])
        trade_zone=(zone[0], (zone[0]+zone[1])/2)
        label=f"HL {d[2]:,.0f} → HH {e[2]:,.0f}"; after_i=d[0]
    else:
        return {"score":0,"text":
            f"⏳ WAIT Swing {tf}\n💰 ${price:,.2f} ({src} {now})\n"
            f"Seq {seq}: "+" → ".join(f"{x[1]}{x[2]:,.0f}" for x in [a,b,d,e])+
            "\nNeed LH+LL sell or HH+HL buy."}

    htf = bias_1d() if tf=="4h" else "NEUTRAL"
    score = 40
    in_zone = trade_zone[0] <= price <= trade_zone[1]
    if in_zone: score += 20
    fvg = find_fvg(c, direction, after_i, trade_zone)
    if fvg: score += 30
    htf_ok = htf=="NEUTRAL" or (direction=="BUY" and htf=="BULLISH") \
             or (direction=="SELL" and htf=="BEARISH")
    if htf_ok: score += 10

    entry = fvg["mid"] if fvg else (trade_zone[0]+trade_zone[1])/2
    buf = atr(c)*0.25
    if direction=="SELL":
        sl=(fvg["top"] if fvg else zone[1])+buf
        tp1,tp2=zone[0],zone[0]-(zone[1]-zone[0])
    else:
        sl=(fvg["bottom"] if fvg else zone[0])-buf
        tp1,tp2=zone[1],zone[1]+(zone[1]-zone[0])
    rr = abs(tp2-entry)/abs(entry-sl) if entry!=sl else 0
    verdict = "🔥 BANK SWING SETUP" if score>=80 and rr>=2 else "⏳ WAIT"

    text=(f"🏦 V195.1 SWING A+B {tf}\n💰 ${price:,.2f} ({src} {now})\n"
          f"🌍 1D Bias: {htf} {'✅' if htf_ok else '❌ conflict'}\n"
          f"📐 B {direction}: {label}\n"
          f"Zone ${zone[0]:,.0f}-${zone[1]:,.0f} | "
          f"{'Premium' if direction=='SELL' else 'Discount'} "
          f"${trade_zone[0]:,.0f}-${trade_zone[1]:,.0f} In:{'YES' if in_zone else 'NO'}\n"
          f"🎯 A FVG: {'YES ✅' if fvg else 'NO ❌'}\n"
          f"⭐ {score}/100 {verdict}\n\nEntry ${entry:,.2f}\nSL ${sl:,.2f}\n"
          f"TP1 ${tp1:,.2f}\nTP2 ${tp2:,.2f}\nRR 1:{rr:.1f}")
    return {"score":score,"direction":direction,"entry":entry,"sl":sl,
            "key":f"{tf}-{direction}-{round(entry)}-{c[-1]['t']}","text":text}

# ---------- TELEGRAM ----------
async def reply(u, fn):
    try: await u.message.reply_text(await asyncio.to_thread(fn))
    except Exception as ex: await u.message.reply_text(f"❌ {ex}")

async def start(u:Update,ctx:ContextTypes.DEFAULT_TYPE):
    SUBSCRIBERS.add(u.effective_chat.id)
    await u.message.reply_text("🔥 V195.1 SWING BANK BOT 4H\n/banksetup\n/price\n/alert\n/risk 1000 1")

async def price_cmd(u:Update,ctx:ContextTypes.DEFAULT_TYPE):
    def f():
        p, s = live_price()
        return f"💰 BTC ${p:,.2f} ({s})"
    await reply(u, f)

async def banksetup(u:Update,ctx:ContextTypes.DEFAULT_TYPE):
    tf=ctx.args[0].lower() if ctx.args else "4h"
    await reply(u, lambda: analyze(tf)["text"])

async def alert_cmd(u:Update,ctx:ContextTypes.DEFAULT_TYPE):
    cid=u.effective_chat.id
    if cid in SUBSCRIBERS:
        SUBSCRIBERS.discard(cid); await u.message.reply_text("🔕 Alert OFF")
    else:
        SUBSCRIBERS.add(cid); await u.message.reply_text("🔔 Alert ON: 4H score 80+")

async def risk_cmd(u:Update,ctx:ContextTypes.DEFAULT_TYPE):
    try:
        bal=float(ctx.args[0]); pct=float(ctx.args[1]) if len(ctx.args)>1 else 1
        if bal<=0 or pct<=0 or pct>10: raise ValueError
    except Exception:
        await u.message.reply_text("Use: /risk 1000 1"); return
    r=await asyncio.to_thread(analyze,"4h")
    if "entry" not in r:
        await u.message.reply_text(r["text"]); return
    risk_usd=bal*pct/100; dist=abs(r["entry"]-r["sl"])
    qty=risk_usd/dist if dist else 0
    await u.message.reply_text(f"{r['text']}\n\n⚠️ Risk ${risk_usd:,.2f} ({pct}%)\n📦 Size: {qty:.4f} BTC")

async def auto_alert(ctx:ContextTypes.DEFAULT_TYPE):
    if not SUBSCRIBERS: return
    try: r=await asyncio.to_thread(analyze,"4h")
    except Exception: return
    if r["score"]>=80 and LAST_ALERT.get("key")!=r.get("key"):
        LAST_ALERT["key"]=r["key"]
        for cid in list(SUBSCRIBERS):
            try: await ctx.bot.send_message(cid, "🚨 AUTO ALERT\n"+r["text"])
            except Exception: SUBSCRIBERS.discard(cid)

def main():
    if not TOKEN: raise SystemExit("❌ BOT_TOKEN no set")
    app=Application.builder().token(TOKEN).build()
    for n,f in [("start",start),("price",price_cmd),("banksetup",banksetup),
                ("zones",banksetup),("sniper",banksetup),("alert",alert_cmd),
                ("risk",risk_cmd)]:
        app.add_handler(CommandHandler(n,f))
    if app.job_queue:
        app.job_queue.run_repeating(auto_alert, interval=900, first=30)
    print("V195.1 LIVE - KRAKEN CANDLES"); app.run_polling()

if __name__=="__main__": main()
