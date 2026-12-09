#!/usr/bin/env python3
"""Pre-Print Desk signal engine.

Reads inputs.json, pulls public indicators from FRED (free API key), lets each
indicator vote on whether the coming release will beat (+1) or miss (-1) the
consensus, and writes signals.json for the web page.

Usage:
  python engine.py run            # live: needs FRED_API_KEY in the environment
  python engine.py run --demo     # sample indicator values, clearly marked as demo
  python engine.py grade EVENT_ID ACTUAL   # record the real result and score the call
Optional alerts: set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID.
Run `run` on a schedule (cron or GitHub Actions), for example hourly.
"""
import json, os, sys, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
P = lambda n: os.path.join(HERE, n)

# Rule-of-thumb reaction when a release is hotter/stronger (+1) than expected.
REACT = {"US dollar": 1, "Treasury yields": 1, "Gold": -1, "Nasdaq / US tech": -1}

# Sample indicator readings for --demo only. Not real market data.
DEMO = {"gas_change_pct": 3.1, "claims_change_pct": -4.0, "adp_change": 85.0,
        "payroll_avg3": 70.0, "cpi_last_mom": 0.35, "unrate_change_3m": 0.2}


def load(name, default):
    try:
        with open(P(name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(name, data):
    with open(P(name), "w") as f:
        json.dump(data, f, indent=2)


def fred(series, key, n):
    q = urllib.parse.urlencode({"series_id": series, "api_key": key, "file_type": "json",
                                "sort_order": "desc", "limit": n})
    with urllib.request.urlopen("https://api.stlouisfed.org/fred/series/observations?" + q, timeout=20) as r:
        obs = json.load(r)["observations"]
    return [float(o["value"]) for o in obs if o["value"] != "."]


def pct(a, b):
    return (a - b) / b * 100 if b else 0.0


def live_indicators(key):
    out = {}
    def safe(name, fn):
        try:
            out[name] = fn()
        except Exception as e:  # one failed series should not stop the rest
            print("warn: %s unavailable (%s)" % (name, e), file=sys.stderr)
    def gas():
        x = fred("GASREGW", key, 8); return pct(sum(x[:4]) / 4, sum(x[4:8]) / 4)
    def claims():
        x = fred("ICSA", key, 8); return pct(sum(x[:4]) / 4, sum(x[4:8]) / 4)
    def adp():
        x = fred("ADPMNUSNERSA", key, 2); return x[0] - x[1]
    def pay():
        x = fred("PAYEMS", key, 4); return sum(x[i] - x[i + 1] for i in range(3)) / 3
    def cpi():
        x = fred("CPIAUCSL", key, 2); return pct(x[0], x[1])
    def unrate():
        x = fred("UNRATE", key, 4); return x[0] - x[3]
    safe("gas_change_pct", gas); safe("claims_change_pct", claims); safe("adp_change", adp)
    safe("payroll_avg3", pay); safe("cpi_last_mom", cpi); safe("unrate_change_3m", unrate)
    return out


def vote(sign, why):
    return {"vote": sign, "why": why}


def votes_for(ev, ind):
    t, c, v = ev["type"], ev.get("consensus"), []
    if t == "cpi":
        if ev.get("nowcast") is not None and c is not None:
            g = ev["nowcast"] - c
            v.append(vote(1 if g >= 0.05 else -1 if g <= -0.05 else 0,
                          "Nowcast %.2f vs consensus %.2f" % (ev["nowcast"], c)))
        if "gas_change_pct" in ind:
            g = ind["gas_change_pct"]
            v.append(vote(1 if g > 2 else -1 if g < -2 else 0, "Gasoline %+.1f%% (4-week average vs prior 4)" % g))
        if "cpi_last_mom" in ind and c is not None:
            d = ind["cpi_last_mom"] - c
            v.append(vote(1 if d > 0.1 else -1 if d < -0.1 else 0,
                          "Last CPI %.2f%% vs consensus %.2f%% (persistence)" % (ind["cpi_last_mom"], c)))
    elif t == "nfp":
        if "adp_change" in ind and c is not None:
            d = ind["adp_change"] - c
            v.append(vote(1 if d > 30 else -1 if d < -30 else 0, "ADP %+.0fk vs consensus %.0fk" % (ind["adp_change"], c)))
        if "claims_change_pct" in ind:
            g = ind["claims_change_pct"]
            v.append(vote(1 if g < -3 else -1 if g > 3 else 0, "Jobless claims %+.1f%% (falling claims support jobs)" % g))
        if "payroll_avg3" in ind and c is not None:
            d = c - ind["payroll_avg3"]
            v.append(vote(-1 if d > 30 else 1 if d < -30 else 0,
                          "Consensus %.0fk vs 3-month average %.0fk (a high bar is harder to beat)" % (c, ind["payroll_avg3"])))
    elif t == "fomc":
        if ev.get("tone") in ("hawkish", "dovish", "neutral"):
            v.append(vote({"hawkish": 1, "dovish": -1, "neutral": 0}[ev["tone"]], "Recent Fed speeches read as " + ev["tone"]))
        if "cpi_last_mom" in ind:
            g = ind["cpi_last_mom"]
            v.append(vote(1 if g >= 0.3 else -1 if g <= 0.1 else 0, "Latest CPI %.2f%% m/m" % g))
        if "unrate_change_3m" in ind:
            g = ind["unrate_change_3m"]
            v.append(vote(-1 if g >= 0.2 else 1 if g <= -0.1 else 0, "Unemployment rate %+.1f pt over 3 months" % g))
    return v


def make_signal(ev, ind):
    v = votes_for(ev, ind)
    total, n = sum(x["vote"] for x in v), len(v)
    if n < 2:
        return {"direction": "none", "confidence": "none", "score": 0, "votes": v,
                "summary": "Not enough data for a signal. Fill in the consensus and add a FRED key."}
    direction = "hot" if total > 0 else "cool" if total < 0 else "neutral"
    agree = abs(total) / n
    conf = "high" if agree >= 0.99 and n >= 3 else "medium" if agree >= 0.5 else "low"
    s = {"hot": 1, "cool": -1, "neutral": 0}[direction]
    word = {"cpi": ("Hotter than consensus", "Cooler than consensus"),
            "nfp": ("Stronger than consensus", "Weaker than consensus"),
            "fomc": ("More hawkish than priced", "More dovish than priced")}[ev["type"]]
    text = word[0] if s > 0 else word[1] if s < 0 else "No clear lean"
    return {"direction": direction, "confidence": conf, "score": total, "votes": v, "summary": text,
            "lean": {k: s * m for k, m in REACT.items()}}


def telegram(msg):
    tok, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (tok and chat):
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
    urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % tok, data, timeout=20)
    return True


def run(demo):
    inputs = load("inputs.json", {"events": []})
    key = os.environ.get("FRED_API_KEY")
    if demo:
        ind, mode = dict(DEMO), "demo"
    elif key:
        ind, mode = live_indicators(key), "live"
    else:
        sys.exit("Set FRED_API_KEY (free at fred.stlouisfed.org) or use --demo")
    now = datetime.now(timezone.utc)
    state = load("state.json", {"alerted": []})
    out = []
    for ev in inputs["events"]:
        if demo:  # demo also fills in sample consensus values so every signal can form
            ev = dict(ev, **{k: val for k, val in {"consensus": {"cpi": 0.3, "nfp": 100, "fomc": 20}[ev["type"]],
                                                 "nowcast": 0.4}.items() if ev.get(k) is None})
        when = datetime.fromisoformat(ev["time"].replace("Z", "+00:00"))
        sig = make_signal(ev, ind)
        sig.update({"id": ev["id"], "title": ev["title"], "time": ev["time"], "type": ev["type"],
                    "consensus": ev.get("consensus"), "generated_at": now.isoformat(timespec="seconds")})
        out.append(sig)
        soon = timedelta(0) < when - now <= timedelta(hours=24)
        if soon and sig["direction"] != "none" and ev["id"] not in state["alerted"] and mode == "live":
            if telegram("%s in under 24h\nSignal: %s (confidence %s)" % (ev["title"], sig["summary"], sig["confidence"])):
                state["alerted"].append(ev["id"])
    save("signals.json", {"mode": mode, "generated_at": now.isoformat(timespec="seconds"),
                          "indicators": ind, "signals": out})
    save("state.json", state)
    print("wrote signals.json (%s mode, %d events)" % (mode, len(out)))


def grade(event_id, actual):
    sigs = load("signals.json", {"signals": []})
    sig = next((s for s in sigs["signals"] if s["id"] == event_id), None)
    if not sig or sig.get("consensus") is None or sig["direction"] in ("none", "neutral"):
        sys.exit("No gradable signal for " + event_id)
    beat = "hot" if actual > sig["consensus"] else "cool" if actual < sig["consensus"] else "neutral"
    hist = load("history.json", {"calls": []})
    hist["calls"] = [c for c in hist["calls"] if c["id"] != event_id]
    hist["calls"].append({"id": event_id, "title": sig["title"], "called": sig["direction"],
                          "confidence": sig["confidence"], "consensus": sig["consensus"], "actual": actual,
                          "result": "hit" if beat == sig["direction"] else "miss" if beat != "neutral" else "push"})
    save("history.json", hist)
    print(hist["calls"][-1]["result"])


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["run"]:
        run("--demo" in a)
    elif a[:1] == ["grade"] and len(a) == 3:
        grade(a[1], float(a[2]))
    else:
        print(__doc__)
