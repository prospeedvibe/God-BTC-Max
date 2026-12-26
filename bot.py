import os, asyncio, time, json, requests
from datetime import datetime, timezone
from telegram import Update, BotCommand
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

TOKEN=os.environ.get("BOT_TOKEN")
PAY_INFO=os.environ.get("PAY_INFO","Contact admin to pay 250 GHS/month")
PREMIUM_IDS={int(x) for x in os.environ.get("PREMIUM_IDS","").split(",") if x.strip().isdigit()}
VALID_TF={"4h","1d"}
PAIRS={"BTC":("BTC-USD","XBTUSD"),"ETH":("ETH-USD","ETHUSD"),"SOL":("SOL-USD","SOLUSD")}
CACHE={}; LAST_ALERT={}
try: DB=json.load(open("data.json"))
except Exception: DB={"subscribers":[],"users":{},"journal":[]}
SUBSCRIBERS=set(DB.get("subscribers",[]))
def save():
    DB["subscribers"]=list(SUBSCRIBERS)
    try: json.dump(DB,open("data.json","w"))
    except Exception: pass
def state(cid): return DB["users"].setdefault(str(cid),{"autotrade":False,"lot":0.4,"symbol":"BTC"})
def sym(cid): return state(cid)["symbol"]

def live_price(symbol="BTC"):
    cb,kr=PAIRS[symbol]
    try:
        r=requests.get(f"https://api.coinbase.com/v2/prices/{cb}/spot",timeout=8)
        r.raise_for_status(); return float(r.json()["data"]["amount"]),"Coinbase"
    except Exception: pass
    r=requests.get("https://api.kraken.com/0/public/Ticker",params={"pair":kr},timeout=8)
    r.raise_for_status(); return float(list(r.json()["result"].values())[0]["c"][0]),"Kraken"
def klines(tf="4h",symbol="BTC",limit=300):
    key=(tf,symbol); hit=CACHE.get(key)
    if hit and time.time()-hit[0]<60: return hit[1]
    r=requests.get("https://api.kraken.com/0/public/OHLC",
        params={"pair":PAIRS[symbol][1],"interval":{"4h":240,"1d":1440}[tf]},timeout=10)
    r.raise_for_status(); data=r.json()
    if data.get("error"): raise ValueError(str(data["error"]))
    rows=list(data["result"].values())[0]
    if len(rows)<50: raise ValueError("Bad Kraken data")
    c=[{"t":int(x[0])*1000,"o":float(x[1]),"h":float(x[2]),"l":float(x[3]),
        "c":float(x[4]),"v":float(x[6])} for x in rows[-limit:]][:-1]
    CACHE[key]=(time.time(),c); return c
def atr(c,n=14):
    trs=[max(c[i]["h"]-c[i]["l"],abs(c[i]["h"]-c[i-1]["c"]),abs(c[i]["l"]-c[i-1]["c"])) for i in range(1,len(c))]
    return sum(trs[-n:])/min(n,len(trs))
def rsi(c,n=14):
    g=l=0
    for i in range(len(c)-n,len(c)):
        d=c[i]["c"]-c[i-1]["c"]; g+=max(d,0); l+=max(-d,0)
    return 100 if l==0 else 100-(100/(1+(g/n)/(l/n)))
def ema(vals,n):
    k=2/(n+1); e=vals[0]
    for v in vals[1:]: e=v*k+e*(1-k)
    return e

def pivots(c,n=3):
    p=[]
    for i in range(n,len(c)-n):
        if c[i]["h"]>max(x["h"] for x in c[i-n:i]+c[i+1:i+n+1]): p.append([i,"H",c[i]["h"]])
        if c[i]["l"]<min(x["l"] for x in c[i-n:i]+c[i+1:i+n+1]): p.append([i,"L",c[i]["l"]])
    out=[]
    for x in sorted(p):
        if out and out[-1][1]==x[1]:
            if (x[1]=="H" and x[2]>out[-1][2]) or (x[1]=="L" and x[2]<out[-1][2]): out[-1]=x
        else: out.append(x)
    return out
def bias_1d(symbol="BTC"):
    p=pivots(klines("1d",symbol))
    if len(p)<4: return "NEUTRAL"
    a,b,d,e=p[-4:]; seq=a[1]+b[1]+d[1]+e[1]
    if seq=="HLHL" and d[2]<a[2] and e[2]<b[2]: return "BEARISH"
    if seq=="LHLH" and d[2]>a[2] and e[2]>b[2]: return "BULLISH"
    return "NEUTRAL"

# ONE ENTRY = B + A COMBINED
def setup_b(c,price):
    p=pivots(c)
    if len(p)<4: return None
    a,b,d,e=p[-4:]; seq=a[1]+b[1]+d[1]+e[1]
    if seq=="HLHL" and d[2]<a[2] and e[2]<b[2] and price<=d[2]:
        return "SELL",(e[2],d[2]),((e[2]+d[2])/2,d[2]),d[0],f"LH {d[2]:,.2f}→LL {e[2]:,.2f}"
    if seq=="LHLH" and d[2]>a[2] and e[2]>b[2] and price>=d[2]:
        return "BUY",(d[2],e[2]),(d[2],(d[2]+e[2])/2),d[0],f"HL {d[2]:,.2f}→HH {e[2]:,.2f}"
    return None
def find_fvg_a(c,direction,after_i,zone):
    for i in range(len(c)-1,max(2,after_i),-1):
        a,d,m=c[i-2],c[i],c[i-1]
        if abs(m["c"]-m["o"])<=0.5*((m["h"]-m["l"]) or 1): continue
        if direction=="SELL" and a["l"]>d["h"]:
            top,bottom=a["l"],d["h"]
            if any(x["h"]>=top for x in c[i+1:]): continue
            if zone[0]<=(top+bottom)/2<=zone[1]: return {"top":top,"bottom":bottom,"mid":(top+bottom)/2}
        if direction=="BUY" and a["h"]<d["l"]:
            top,bottom=d["l"],a["h"]
            if any(x["l"]<=bottom for x in c[i+1:]): continue
            if zone[0]<=(top+bottom)/2<=zone[1]: return {"top":top,"bottom":bottom,"mid":(top+bottom)/2}
    return None

def analyze(tf="4h",symbol="BTC"):
    if tf not in VALID_TF: return {"score":0,"text":"❌ Swing only /banksetup 4h or 1d"}
    price,src=live_price(symbol); c=klines(tf,symbol)
    if abs(price-c[-1]["c"])/price>0.05: return {"score":0,"text":"❌ Price mismatch"}
    now=datetime.now(timezone.utc).strftime("%H:%M UTC")
    s=setup_b(c,price)
    if not s:
        return {"score":0,"text":f"⏳ WAIT {symbol} {tf}\n💰 ${price:,.2f} ({src} {now})\n🎯 ONE ENTRY: NONE\nReason: B structure no complete/invalidated"}
    direction,zone,tz,after_i,label=s
    fvg=find_fvg_a(c,direction,after_i,tz)
    htf=bias_1d(symbol) if tf=="4h" else "NEUTRAL"
    htf_ok=htf=="NEUTRAL" or (direction=="BUY" and htf=="BULLISH") or (direction=="SELL" and htf=="BEARISH")
    in_zone=tz[0]<=price<=tz[1]

    # ONE accurate entry: only FVG 50%. No FVG = no entry price.
    if not fvg:
        return {"score":50,"text":f"⏳ WAIT {symbol} {direction} {tf}\n💰 ${price:,.2f} ({src} {now})\n"
                f"🎯 ONE ENTRY: NONE YET\nReason: B {label} ready, A fresh FVG never form for "
                f"{'premium' if direction=='SELL' else 'discount'} ${tz[0]:,.2f}-${tz[1]:,.2f}"}
    entry=fvg["mid"]; a=atr(c)
    sl=(fvg["top"]+a*0.25) if direction=="SELL" else (fvg["bottom"]-a*0.25)
    if direction=="SELL" and sl-entry<a*0.5: sl=entry+a*0.5
    if direction=="BUY" and entry-sl<a*0.5: sl=entry-a*0.5
    tp1=zone[0] if direction=="SELL" else zone[1]
    tp2=zone[0]-(zone[1]-zone[0]) if direction=="SELL" else zone[1]+(zone[1]-zone[0])
    rr=abs(tp2-entry)/abs(entry-sl) if entry!=sl else 0
    at_entry=abs(price-entry)<=a*0.25
    # ONE verdict
    if not htf_ok: verdict,score="⏳ WAIT - 1D bias conflict",70
    elif rr<2: verdict,score="⏳ WAIT - RR below 1:2",70
    elif at_entry and in_zone: verdict,score="🔥 ENTER NOW - ONE ENTRY",100
    else: verdict,score=f"⏳ LIMIT {direction} @ ${entry:,.2f} - wait price reach entry",90
    text=(f"🏦 V203 {symbol} ONE ENTRY {tf}\n💰 ${price:,.2f} ({src} {now}) RSI {rsi(c):.0f}\n"
          f"🎯 {direction} ONE ENTRY: ${entry:,.2f}\n"
          f"A+B: {label} + fresh FVG ${fvg['bottom']:,.2f}-${fvg['top']:,.2f} | 1D {htf}\n"
          f"⭐ {score}/100 {verdict}\n\nSL ${sl:,.2f}\nTP1 ${tp1:,.2f}\nTP2 ${tp2:,.2f}\nRR 1:{rr:.1f}")
    return {"score":score,"direction":direction,"entry":entry,"sl":sl,"in_zone":at_entry and in_zone,
            "key":f"{symbol}-{tf}-{direction}-{round(entry,2)}-{c[-1]['t']}","text":text}

def backtest(symbol="BTC"):
    c=klines("4h",symbol); wins=losses=0; seen=set()
    for i in range(80,len(c)-20):
        w=c[:i]; price=w[-1]["c"]; s=setup_b(w,price)
        if not s: continue
        direction,zone,tz,after_i,_=s
        if not tz[0]<=price<=tz[1]: continue
        fvg=find_fvg_a(w,direction,after_i,tz)
        if not fvg: continue
        key=(direction,round(fvg["mid"],2))
        if key in seen: continue
        seen.add(key)
        sl=fvg["top"]+atr(w)*0.25 if direction=="SELL" else fvg["bottom"]-atr(w)*0.25
        tp=zone[0] if direction=="SELL" else zone[1]
        for x in c[i:i+30]:
            if direction=="SELL" and x["h"]>=sl: losses+=1; break
            if direction=="SELL" and x["l"]<=tp: wins+=1; break
            if direction=="BUY" and x["l"]<=sl: losses+=1; break
            if direction=="BUY" and x["h"]>=tp: wins+=1; break
    t=wins+losses
    return f"🧪 ONE ENTRY Backtest {symbol}\nTrades {t} W{wins} L{losses} {wins/t*100:.1f}%" if t else "🧪 No completed setup"

def feat_fomo():
    try:
        v=requests.get("https://api.alternative.me/fng/?limit=1",timeout=8).json()["data"][0]
        return f"😱 Fear & Greed {v['value']}/100 {v['value_classification']}"
    except Exception: return "😱 FOMO unavailable"
def feat_whale(s):
    c=klines("4h",s); avg=sum(x["v"] for x in c[-21:-1])/20
    return f"🐋 {s} x{c[-1]['v']/avg:.2f} spike" if avg else "🐋 No volume"
def feat_trend(s):
    out=[]
    for tf in ["4h","1d"]:
        closes=[x["c"] for x in klines(tf,s)]; e50,e200=ema(closes[-100:],50),ema(closes,200)
        out.append(f"{tf} {'BULLISH' if e50>e200 else 'BEARISH'}")
    return f"📈 {s} "+" | ".join(out)+f" | 1D {bias_1d(s)}"
def feat_liquidity(s):
    p=pivots(klines("4h",s)); price,_=live_price(s)
    hi=[x[2] for x in p if x[1]=="H"][-3:]; lo=[x[2] for x in p if x[1]=="L"][-3:]
    return f"💧 {s} ${price:,.2f}\nAbove {', '.join(f'{x:,.2f}' for x in hi)}\nBelow {', '.join(f'{x:,.2f}' for x in lo)}"
def feat_killzone():
    h=datetime.now(timezone.utc).hour
    return f"⏰ {'London' if 7<=h<10 else 'New York' if 12<=h<15 else 'Asia' if h<7 else 'Off'} {h:02d}:00 UTC"

async def reply(u,fn):
    try: await u.message.reply_text(await asyncio.to_thread(fn))
    except Exception as ex: await u.message.reply_text(f"❌ {ex}")
async def start(u,ctx):
    SUBSCRIBERS.add(u.effective_chat.id); save(); s=sym(u.effective_chat.id)
    await reply(u,lambda:"🚀 V203 ONE ENTRY BOT\n\n"+analyze("4h",s)["text"])
async def price_cmd(u,ctx):
    s=sym(u.effective_chat.id); await reply(u,lambda:f"💰 {s} ${live_price(s)[0]:,.2f}\n\n"+analyze("4h",s)["text"])
async def signals_cmd(u,ctx):
    s=sym(u.effective_chat.id); await reply(u,lambda:analyze("4h",s)["text"])
async def banksetup(u,ctx):
    tf=ctx.args[0].lower() if ctx.args else "4h"; s=sym(u.effective_chat.id)
    await reply(u,lambda:analyze(tf,s)["text"])
async def symbol_cmd(u,ctx):
    v=ctx.args[0].upper() if ctx.args else ""
    if v not in PAIRS: await u.message.reply_text("/symbol BTC ETH SOL"); return
    state(u.effective_chat.id)["symbol"]=v; save(); await u.message.reply_text(f"✅ {v}")
async def analyze_cmd(u,ctx): await u.message.reply_text("📸 Send chart, bot compare live ONE ENTRY.")
async def photo_cmd(u,ctx):
    s=sym(u.effective_chat.id); await reply(u,lambda:"📸\n"+analyze("4h",s)["text"])
async def premium_cmd(u,ctx):
    if PREMIUM_IDS and u.effective_user.id not in PREMIUM_IDS:
        await u.message.reply_text("💎 Locked /pay"); return
    await signals_cmd(u,ctx)
async def pay_cmd(u,ctx): await u.message.reply_text(f"💳 250 GHS/month\n{PAY_INFO}\nID {u.effective_user.id}")
async def fomo_cmd(u,ctx): await reply(u,feat_fomo)
async def whale_cmd(u,ctx): await reply(u,lambda:feat_whale(sym(u.effective_chat.id)))
async def trend_cmd(u,ctx): await reply(u,lambda:feat_trend(sym(u.effective_chat.id)))
async def liquidity_cmd(u,ctx): await reply(u,lambda:feat_liquidity(sym(u.effective_chat.id)))
async def killzone_cmd(u,ctx): await reply(u,feat_killzone)
async def backtest_cmd(u,ctx): await reply(u,lambda:backtest(sym(u.effective_chat.id)))
async def journal_cmd(u,ctx):
    r=await asyncio.to_thread(analyze,"4h",sym(u.effective_chat.id))
    DB["journal"].append({"t":datetime.now(timezone.utc).isoformat(),"text":r["text"]}); save()
    await u.message.reply_text("📓 Saved\n\n"+r["text"])
async def stats_cmd(u,ctx): await u.message.reply_text(f"📊 Journal {len(DB['journal'])} Subs {len(SUBSCRIBERS)}")
async def alert_cmd(u,ctx):
    cid=u.effective_chat.id
    SUBSCRIBERS.discard(cid) if cid in SUBSCRIBERS else SUBSCRIBERS.add(cid); save()
    await u.message.reply_text("🔔 ON" if cid in SUBSCRIBERS else "🔕 OFF")
async def risk_cmd(u,ctx):
    try:
        bal=float(ctx.args[0]); pct=float(ctx.args[1]) if len(ctx.args)>1 else 1
        if bal<=0 or not 0<pct<=10: raise ValueError
    except Exception: await u.message.reply_text("/risk 1000 1"); return
    r=await asyncio.to_thread(analyze,"4h",sym(u.effective_chat.id))
    if "entry" not in r or r["entry"]==r["sl"]: await u.message.reply_text(r["text"]); return
    risk=bal*pct/100
    await u.message.reply_text(f"{r['text']}\n\n⚠️ Risk ${risk:,.2f} 📦 {risk/abs(r['entry']-r['sl']):.4f}")
async def autotrade_cmd(u,ctx):
    s=state(u.effective_chat.id); s["autotrade"]=not s["autotrade"]; save()
    await u.message.reply_text(f"🤖 {'ON' if s['autotrade'] else 'OFF'} lot {s['lot']} signal only")
async def lot_cmd(u,ctx):
    try:
        v=float(ctx.args[0])
        if not 0.01<=v<=5: raise ValueError
        state(u.effective_chat.id)["lot"]=v; save(); await u.message.reply_text(f"📦 Lot {v}")
    except Exception: await u.message.reply_text("/lot 0.4")
async def mt5_cmd(u,ctx): await u.message.reply_text("🏦 MT5 V203 Magic 203203 Demo first")
async def connect_cmd(u,ctx): await u.message.reply_text("🔌 MT5 demo → Algo ON → EA 4H → /lot → /autotrade")
async def help_cmd(u,ctx):
    await u.message.reply_text("❓ V203 ONE ENTRY\nA+B combine = one FVG 50% entry\nNo FVG = no entry\n"
    "/ab /entry /price /symbol /signals /sniper /bank /trend /liquidity /whale /fomo /killzone /backtest /journal /risk /alert")
async def auto_alert(ctx):
    if not SUBSCRIBERS: return
    try: r=await asyncio.to_thread(analyze,"4h","BTC")
    except Exception: return
    if r["score"]==100 and LAST_ALERT.get("key")!=r.get("key"):
        LAST_ALERT["key"]=r["key"]
        for cid in list(SUBSCRIBERS):
            try: await ctx.bot.send_message(cid,"🚨 ONE ENTRY ALERT\n"+r["text"])
            except Exception: SUBSCRIBERS.discard(cid)
        save()
async def post_init(app):
    names=["start","ab","entry","price","symbol","analyze","signals","premium","pay","fomo","bank","whale",
    "trend","liquidity","levels","sniper","killzone","backtest","journal","stats","risk","autotrade",
    "lot","mt5","connect","banksetup","alert","help"]
    await app.bot.set_my_commands([BotCommand(n,n) for n in names])
def main():
    if not TOKEN: raise SystemExit("❌ BOT_TOKEN no set")
    app=Application.builder().token(TOKEN).post_init(post_init).build()
    for n,f in [("start",start),("ab",signals_cmd),("entry",signals_cmd),("price",price_cmd),
    ("symbol",symbol_cmd),("analyze",analyze_cmd),("signals",signals_cmd),("premium",premium_cmd),
    ("pay",pay_cmd),("fomo",fomo_cmd),("bank",signals_cmd),("whale",whale_cmd),("trend",trend_cmd),
    ("liquidity",liquidity_cmd),("levels",liquidity_cmd),("sniper",signals_cmd),("killzone",killzone_cmd),
    ("backtest",backtest_cmd),("journal",journal_cmd),("stats",stats_cmd),("risk",risk_cmd),
    ("autotrade",autotrade_cmd),("lot",lot_cmd),("mt5",mt5_cmd),("connect",connect_cmd),
    ("banksetup",banksetup),("zones",banksetup),("alert",alert_cmd),("help",help_cmd)]:
        app.add_handler(CommandHandler(n,f))
    app.add_handler(MessageHandler(filters.PHOTO,photo_cmd))
    if app.job_queue: app.job_queue.run_repeating(auto_alert,interval=900,first=30)
    print("V203 ONE ENTRY LIVE"); app.run_polling()
if __name__=="__main__": main()
