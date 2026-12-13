#!/usr/bin/env python3
"""polycombo - find Polymarket markets and price multi-leg combos with live order-book data.

Two exchanges (pick with --exchange / -x, default: us):
  us     Polymarket US (CFTC-regulated, for US residents). Has real combo orders;
         priced here from the legs' live order books plus the official combo fee.
  intl   Polymarket international. No combo order: you buy leg 1 and roll the winnings.

Read-only: uses public market-data endpoints only. No API key, no wallet, never places orders.

Commands
  search <words>              find open markets
  top [--tag nba]             open markets (intl: busiest; us: by volume)
  show <market>               one market with live bid/ask for every outcome
  combo <leg> <leg> ...       price a combo; leg = <market>:<outcome>
  suggest                     propose a combo from legs in a probability range

Legs:  us:   aec-nba-bos-bkn-2026-12-13:Celtics      (market slug : outcome)
       intl: 7442252:Celtics                        (market id or slug : outcome)
Outcome is its name (case-insensitive) or its position (0, 1, ...).
"""
import argparse, json, re, sys, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN

UA = {"User-Agent": "polycombo/2.0", "Accept": "application/json"}

# Polymarket US fee schedule (docs.polymarket.us/fees.md, read 2026-12-13)
US_THETA_APP_TIER1 = 0.11      # app/web taker, under $10k trailing 30-day taker volume
US_THETA_API = 0.0695          # API taker trades
US_API_REBATE = 0.70           # 70% API taker rebate, through 2026-12-31
US_API_REBATE_END = datetime(2027, 1, 1, 5, 0, tzinfo=timezone.utc)      # midnight ET
US_COMBO_TERM_START = datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc)  # 1:00 PM ET Dec 17
US_COMBO_MAX_LEGS = 10         # app limit from the Combos FAQ (the API allows up to 50)


def get(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return []
    return v or []


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def cents(x):
    """Round to the cent with banker's rounding, as Polymarket US does for fees."""
    return float(D(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


# A normalized market:
#   {ref, question, end, volume, open, combo_ok, event, event_title, theta,
#    outcomes: [{name, price (to buy), key}]}
# A book for one outcome: {ask, bid, ask_size, asks: [(price, shares) cheapest first]}


class Intl:
    name = "Polymarket (international)"
    GAMMA = "https://gamma-api.polymarket.com"
    CLOB = "https://clob.polymarket.com"

    def norm(self, m):
        ev = (m.get("events") or [{}])[0]
        names, prices, tokens = jl(m.get("outcomes")), jl(m.get("outcomePrices")), jl(m.get("clobTokenIds"))
        return {
            "ref": str(m["id"]), "question": m.get("question", ""), "end": m.get("endDate"),
            "volume": f(m.get("volume24hr")) or 0,
            "open": bool(m.get("active") and not m.get("closed") and m.get("enableOrderBook", True)),
            "combo_ok": True, "event": str(ev.get("id") or m["id"]), "event_title": ev.get("title") or m.get("question"),
            "outcomes": [{"name": n, "price": f(prices[i]) if i < len(prices) else None,
                          "key": tokens[i] if i < len(tokens) else None} for i, n in enumerate(names)],
        }

    def search(self, q, limit):
        res = get(f"{self.GAMMA}/public-search", {"q": q, "limit_per_type": limit, "events_status": "active"})
        return [self.norm(m) for e in res.get("events", []) for m in e.get("markets", [])]

    def top(self, tag, limit):
        p = {"limit": limit, "active": "true", "closed": "false", "order": "volume24hr", "ascending": "false"}
        if tag:
            return [self.norm(m) for e in get(f"{self.GAMMA}/events", p | {"tag_slug": tag}) for m in e.get("markets", [])]
        return [self.norm(m) for m in get(f"{self.GAMMA}/markets", p)]

    def market(self, ref):
        if ref.isdigit():
            return self.norm(get(f"{self.GAMMA}/markets/{ref}"))
        res = get(f"{self.GAMMA}/markets", {"slug": ref})
        if not res:
            sys.exit(f"No market '{ref}' on {self.name}. Use the id or slug from `search`.")
        return self.norm(res[0])

    def book(self, m, o):
        try:
            b = get(f"{self.CLOB}/book", {"token_id": o["key"]})
        except Exception:
            return None
        asks = sorted((float(a["price"]), float(a["size"])) for a in b.get("asks", []))
        bids = [float(a["price"]) for a in b.get("bids", [])]
        return {"ask": asks[0][0] if asks else None, "ask_size": asks[0][1] if asks else 0,
                "bid": max(bids) if bids else None, "asks": asks}

    def upcoming(self, hours, tag):
        now = datetime.now(timezone.utc)
        p = {"limit": 300, "active": "true", "closed": "false", "order": "volume24hr", "ascending": "false",
             "end_date_min": iso(now), "end_date_max": iso(now + timedelta(hours=hours))}
        if tag:
            return [self.norm(m) for e in get(f"{self.GAMMA}/events", p | {"tag_slug": tag, "limit": 100})
                    for m in e.get("markets", [])]
        return [self.norm(m) for m in get(f"{self.GAMMA}/markets", p)]


class US:
    name = "Polymarket US"
    G = "https://gateway.polymarket.us"

    @staticmethod
    def event_key(slug):
        # Market slugs are "<type>-<event slug>[-<detail>]", e.g. aec-nba-bos-bkn-2026-12-13.
        # The event slug ends at its date, so cut there.
        parts = slug.split("-")[1:]
        for i in range(len(parts) - 2):
            a, b, c = parts[i:i + 3]
            if len(a) == 4 and a.isdigit() and len(b) == 2 and b.isdigit() and len(c) == 2 and c.isdigit():
                return "-".join(parts[:i + 3])
        return "-".join(parts)

    def norm(self, m, event_title=None):
        bid, ask = f((m.get("bestBidQuote") or {}).get("value")), f((m.get("bestAskQuote") or {}).get("value"))
        sides = sorted(m.get("marketSides") or [], key=lambda s: not s.get("long"))  # long (Yes) first
        outs = []
        for s in sides:
            long_ = bool(s.get("long"))
            price = ask if long_ else (1 - bid if bid is not None else None)
            outs.append({"name": s.get("description") or ("Yes" if long_ else "No"), "price": price, "key": long_})
        q = m.get("question") or m.get("title") or m["slug"]
        short = re.search(r"event (.+?) scheduled", q)
        return {
            "ref": m["slug"], "question": short.group(1) if short else q,
            "end": m.get("gameStartTime") if (m.get("gameStartTime") or "") > iso(datetime.now(timezone.utc)) else m.get("endDate"),
            "volume": None, "open": bool(m.get("active") and not m.get("closed") and m.get("status", "").endswith("OPEN")),
            "combo_ok": bool(m.get("comboEnabled")), "event": self.event_key(m["slug"]),
            "event_title": event_title or m.get("question"), "theta": f(m.get("feeCoefficient")),
            "outcomes": outs, "bid": bid, "ask": ask,
        }

    def from_events(self, events):
        return [self.norm(m, e.get("title")) for e in events for m in (e.get("markets") or [])]

    def search(self, q, limit):
        return self.from_events(get(f"{self.G}/v1/search", {"query": q, "limit": limit}).get("events", []))

    def top(self, tag, limit):
        if tag:
            ev = get(f"{self.G}/v1/events", {"active": "true", "closed": "false", "limit": limit, "tagSlug": tag})
            return self.from_events(ev.get("events", []))
        ms = get(f"{self.G}/v1/markets", {"active": "true", "closed": "false", "limit": limit,
                                          "orderBy": "volume", "orderDirection": "desc"})
        return [self.norm(m) for m in ms.get("markets", [])]

    def market(self, ref):
        try:
            return self.norm(get(f"{self.G}/v1/market/slug/{urllib.parse.quote(ref)}")["market"])
        except urllib.error.HTTPError:
            sys.exit(f"No market '{ref}' on {self.name}. Use the market slug from `search` (not the event slug).")

    def book(self, m, o):
        try:
            d = get(f"{self.G}/v1/markets/{urllib.parse.quote(m['ref'])}/book")["marketData"]
        except Exception:
            return None
        lvl = lambda xs: [(float(x["px"]["value"]), float(x["qty"])) for x in xs or []]
        bids, offers = lvl(d.get("bids")), lvl(d.get("offers"))
        if o["key"]:  # buying Yes / first team: lift the offers
            asks, opp = sorted(offers), [p for p, _ in bids]
            bid = max(opp) if opp else None
        else:         # buying No / second team = selling Yes into the bids, at 1 - bid
            asks = sorted((round(1 - p, 6), q) for p, q in bids)
            bid = (1 - min(p for p, _ in offers)) if offers else None
        return {"ask": asks[0][0] if asks else None, "ask_size": asks[0][1] if asks else 0, "bid": bid, "asks": asks}

    def upcoming(self, hours, tag):
        now = datetime.now(timezone.utc)
        p = {"active": "true", "closed": "false", "limit": 100,
             "startTimeMin": iso(now), "startTimeMax": iso(now + timedelta(hours=hours)), "tagSlug": tag}
        return self.from_events(get(f"{self.G}/v1/events", p).get("events", []))


# ---------- fees (Polymarket US) ----------
def D(v):
    return Decimal(str(v))


def us_combo_fee(C, p, theta, when):
    C, p, theta = D(round(C, 2)), D(round(p, 4)), D(theta)
    fee = C * p * (theta * (1 - p) + D("0.06") * (1 - p) ** 4)
    if when >= US_COMBO_TERM_START:
        fee += D("0.60") * p ** 8 * C * p * (1 - p)
    return cents(fee)


def us_straight_fee(C, p, theta):
    C, p = D(round(C, 2)), D(round(p, 4))
    return cents(D(theta) * C * p * (1 - p))


# ---------- helpers ----------
def pct(p):
    return "  -  " if p is None else f"{p*100:5.1f}%"


def money(x):
    return f"${x:,.2f}"


def ends(d):
    if not d:
        return ""
    try:
        t = datetime.fromisoformat(d.replace("Z", "+00:00"))
    except ValueError:
        return d[:10]
    h = (t - datetime.now(timezone.utc)).total_seconds() / 3600
    return "ended" if h < 0 else f"in {h:.0f}h" if h < 48 else f"in {h/24:.0f}d" if h < 24 * 60 else t.strftime("%Y-%m-%d")


def fill_price(asks, dollars):
    """Average price to spend `dollars` walking up the asks; None if the book is too thin."""
    spent = shares = 0.0
    for p, s in asks:
        take = min(s * p, dollars - spent)
        spent += take
        shares += take / p
        if spent >= dollars - 1e-9:
            return spent / shares
    return None


def print_markets(ms, limit):
    ms = [m for m in ms if m["open"]]
    if not ms:
        print("No open markets found.")
        return
    ms.sort(key=lambda m: -(m["volume"] or 0))
    for m in ms[:limit]:
        outs = "  ".join(f"{o['name']} {pct(o['price']).strip()}" for o in m["outcomes"])
        extra = f"24h vol {money(m['volume'])}" if m["volume"] is not None else ("combo ok" if m["combo_ok"] else "no combos")
        print(f"{m['ref']}\n    {m['question'][:78]}\n    {outs}   | {extra} | {ends(m['end'])}")


# ---------- commands ----------
def cmd_search(x, a):
    print_markets(x.search(" ".join(a.words), a.limit), a.limit * 4)


def cmd_top(x, a):
    print_markets(x.top(a.tag, a.limit), a.limit)


def cmd_show(x, a):
    m = x.market(a.market)
    print(f"{m['question']}\n{m['ref']}  {ends(m['end'])}" + ("" if m["combo_ok"] else "  (not available in combos)") + "\n")
    print(f"  {'#':>2}  {'outcome':<28}{'sell':>7}{'buy':>7}  {'$ at best':>10}")
    for i, o in enumerate(m["outcomes"]):
        b = x.book(m, o)
        if b:
            print(f"  {i:>2}  {o['name'][:27]:<28}{pct(b['bid'])}{pct(b['ask'])}  {money(b['ask_size']*(b['ask'] or 0)):>10}")
        else:
            print(f"  {i:>2}  {o['name'][:27]:<28}  no order book")


def resolve_leg(x, spec):
    if ":" not in spec:
        sys.exit(f"Leg '{spec}' needs an outcome, like {spec}:Yes")
    ref, want = (s.strip() for s in spec.rsplit(":", 1))
    m = x.market(ref)
    outs = m["outcomes"]
    if want.isdigit() and int(want) < len(outs):
        return m, outs[int(want)]
    match = [o for o in outs if o["name"].lower() == want.lower()]
    if not match:
        sys.exit(f"'{want}' is not an outcome of {m['ref']}. Choices: {', '.join(o['name'] for o in outs)}")
    return m, match[0]


def price_combo(x, legs, stake, mine=None, theta=None, rebate=0.0):
    us = isinstance(x, US)
    with ThreadPoolExecutor(8) as ex:
        books = list(ex.map(lambda l: x.book(*l), legs))
    rows, warn, seen = [], [], {}
    p_fair = p_buy = 1.0
    roll = stake  # intl: rolling the winnings leg by leg
    for i, ((m, o), b) in enumerate(zip(legs, books)):
        n = i + 1
        if not m["open"]:
            warn.append(f"Leg {n} market is closed or not trading.")
        if us and not m["combo_ok"]:
            warn.append(f"Leg {n} is not available in combos on Polymarket US.")
        ask = b["ask"] if b and b["ask"] is not None else None
        if ask is None:
            warn.append(f"Leg {n} has no sellers right now; using the listed price.")
            ask = o["price"] or 0
        mid = (b["bid"] + b["ask"]) / 2 if b and b["bid"] is not None and b["ask"] is not None else ask
        paid = ask
        if not us and b and b["asks"]:
            fp = fill_price(b["asks"], roll)
            if fp is None:
                warn.append(f"Leg {n}: the book is too thin to fill {money(roll)}.")
            paid = fp or ask
        if b and b["bid"] is not None and b["ask"] is not None and b["ask"] - b["bid"] > 0.04:
            warn.append(f"Leg {n}: wide spread ({pct(b['bid']).strip()} / {pct(b['ask']).strip()}); you pay well above fair.")
        if ask >= 0.97:
            warn.append(f"Leg {n} at {pct(ask).strip()} adds risk for almost no extra payout.")
        same = [r["leg"] for r in rows if r["ref"] == m["ref"]]
        if same:
            warn.append(f"Legs {same[0]} and {n} are in the same market" +
                        (": Polymarket US rejects duplicate markets." if us else ": they cannot both win."))
        elif m["event"] in seen:
            warn.append(f"Legs {seen[m['event']]} and {n} are in the same event; their results are linked, "
                        "so the combined chance assumes independence it doesn't have.")
        seen.setdefault(m["event"], n)
        p_fair *= mid
        p_buy *= paid
        if paid:
            roll /= paid
        rows.append({"ref": m["ref"], "leg": n, "pick": o["name"], "market": m["question"],
                     "fair": mid, "pay": paid, "ends": ends(m["end"])})
    r = {"exchange": x.name, "rows": rows, "warnings": warn, "p_fair": p_fair, "stake": stake}
    if us:
        if len(legs) > US_COMBO_MAX_LEGS:
            warn.append(f"The Polymarket US app allows up to {US_COMBO_MAX_LEGS} legs per combo.")
        now = datetime.now(timezone.utc)
        p = p_buy  # estimated combo price: product of the legs' buy prices
        # contracts C such that C*p + fee = stake
        C = stake / (p + (us_combo_fee(1000, p, theta, now) / 1000)) if p else 0
        for _ in range(3):  # settle C so that C*p + fee after rebate = stake
            fee = us_combo_fee(C, p, theta, now)
            C = (stake - fee * (1 - rebate)) / p if p else 0
        net_fee = fee * (1 - rebate)
        # the rebate is paid back daily win or lose, so it counts as a lower fee
        r.update({"p_combo": p, "contracts": C, "fee": fee, "fee_net": net_fee, "payout": C,
                  "theta": theta, "rebate": rebate, "fee_term": now >= US_COMBO_TERM_START})
        # comparison: buying the legs as straights and rolling the winnings
        roll2 = stake
        for row in rows:
            q = row["pay"]
            if not q:
                roll2 = 0
                break
            roll2 = roll2 / (q + theta * q * (1 - q) * (1 - rebate))  # contracts bought; each pays $1
        r["roll_payout"] = roll2
    else:
        r.update({"p_combo": p_buy, "payout": roll})
    if mine:
        pm = 1.0
        for q in mine:
            pm *= q
        r["p_mine"] = pm
        r["ev"] = pm * r["payout"] - stake
    return r


def print_combo(r):
    us = "fee" in r
    print(f"\n  {r['exchange']}")
    print(f"  {'leg':<4}{'pick':<22}{'fair':>7}{'buy at':>8}  when     market")
    for x in r["rows"]:
        print(f"  {x['leg']:<4}{x['pick'][:21]:<22}{pct(x['fair'])} {pct(x['pay'])}  {x['ends']:<8} {x['market'][:50]}")
    s, pf = r["stake"], r["p_fair"]
    print()
    if pf:
        print(f"  Chance all legs win (market view):   {pct(pf).strip()}   about 1 in {1/pf:.1f}")
    if us:
        print(f"  Estimated combo price:               {r['p_combo']:.3f}  (product of the legs' buy prices)")
        rb = f", {r['rebate']*100:.0f}% rebated" if r["rebate"] else ""
        print(f"  Combo taker fee (theta {r['theta']}{rb}):  {money(r['fee'])}" +
              (f" -> {money(r['fee_net'])} after rebate" if r["rebate"] else ""))
        print(f"  {money(s)} buys {r['contracts']:.2f} contracts; pays {money(r['payout'])} if all win  ({r['payout']/s:.2f}x)")
        print(f"  Same legs bought one by one, rolling the winnings: {money(r['roll_payout'])}")
    else:
        print(f"  {money(s)} rolled through every leg pays {money(r['payout'])} if all win  ({r['payout']/s:.2f}x)")
    if pf:
        print(f"  Cost vs a fair combo (spreads{' + fees' if us else ''}):  {(1 - pf * r['payout'] / s) * 100:.1f}% of stake")
    if "p_mine" in r:
        print(f"  Your estimate of all winning:        {pct(r['p_mine']).strip()}")
        print(f"  Expected value at your estimates:    {'+' if r['ev'] >= 0 else '-'}{money(abs(r['ev']))}"
              f"  ({'positive' if r['ev'] > 0 else 'negative'})")
    for w in r["warnings"]:
        print(f"  ! {w}")
    if us:
        print("\n  Combo prices come from market makers, so the quote in the app can differ from this estimate."
              + ("" if r["fee_term"] else "\n  From Dec 17, 1:00 PM ET, combo fees rise slightly for high-priced combos."))
    else:
        print("\n  No combo order here: buy leg 1, and when it wins buy the next with the payout.")


def theta_for(a):
    if a.exchange != "us":
        return None, 0.0
    if a.theta is not None:
        return a.theta, (a.rebate or 0) / 100
    if a.api:
        reb = US_API_REBATE if datetime.now(timezone.utc) < US_API_REBATE_END else 0.0
        return US_THETA_API, reb
    return US_THETA_APP_TIER1, (a.rebate or 0) / 100


def cmd_combo(x, a):
    with ThreadPoolExecutor(8) as ex:
        legs = list(ex.map(lambda s: resolve_leg(x, s), a.legs))
    mine = None
    if a.mine:
        mine = [float(v) / (100 if float(v) > 1 else 1) for v in a.mine.split(",")]
        if len(mine) != len(legs):
            sys.exit("--mine needs one probability per leg, e.g. --mine 70,55,80")
    theta, rebate = theta_for(a)
    r = price_combo(x, legs, a.stake, mine, theta, rebate)
    print(json.dumps(r, indent=1)) if a.json else print_combo(r)


def cmd_suggest(x, a):
    cands, used = [], set()
    for m in x.upcoming(a.hours, a.tag):
        if not m["open"] or (isinstance(x, US) and not m["combo_ok"]):
            continue
        if m["volume"] is not None and m["volume"] < a.min_volume:
            continue
        for o in m["outcomes"]:
            if o["price"] is not None and a.min_prob <= o["price"] <= a.max_prob:
                spread = (m["ask"] - m["bid"]) if m.get("ask") is not None and m.get("bid") is not None else 0
                cands.append((-(m["volume"] or 0), spread, m, o))
    cands.sort(key=lambda c: (c[0], c[1]))
    legs = []
    for _, _, m, o in cands:
        if m["event"] in used:
            continue  # one leg per event keeps legs independent
        used.add(m["event"])
        legs.append((m, o))
        if len(legs) == a.legs:
            break
    if len(legs) < 2:
        sys.exit("Not enough qualifying legs. Try a wider --hours, a lower --min-prob or another --tag.")
    print(f"Suggested {len(legs)}-leg combo: legs from {pct(a.min_prob).strip()} to {pct(a.max_prob).strip()}, "
          f"one per event, within {a.hours}h.")
    theta, rebate = theta_for(a)
    print_combo(price_combo(x, legs, a.stake, None, theta, rebate))
    flag = "" if a.exchange == "us" else " -x intl"
    print(f"\n  Re-price or edit:  polycombo.py{flag} combo " + " ".join(f'{m["ref"]}:"{o["name"]}"' for m, o in legs))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-x", "--exchange", choices=["us", "intl"], default="us")
    sub = p.add_subparsers(dest="cmd", required=True)

    def fees(s):
        s.add_argument("--stake", type=float, default=10)
        s.add_argument("--api", action="store_true", help="US: price fees as an API trader (theta 0.0695, 70%% rebate to Dec 31)")
        s.add_argument("--theta", type=float, help="US: your taker fee coefficient (app tiers 0.11 / 0.10 / 0.09 / 0.0695)")
        s.add_argument("--rebate", type=float, help="US: your taker rebate in %%")

    s = sub.add_parser("search", help="find open markets")
    s.add_argument("words", nargs="+")
    s.add_argument("--limit", type=int, default=5)
    s.set_defaults(fn=cmd_search)
    s = sub.add_parser("top", help="open markets")
    s.add_argument("--tag", help="e.g. sports, nba, nfl, soccer, politics, crypto")
    s.add_argument("--limit", type=int, default=15)
    s.set_defaults(fn=cmd_top)
    s = sub.add_parser("show", help="one market with live prices")
    s.add_argument("market")
    s.set_defaults(fn=cmd_show)
    s = sub.add_parser("combo", help="price a combo")
    s.add_argument("legs", nargs="+", help="<market>:<outcome>")
    s.add_argument("--mine", help="your own win chances per leg, e.g. 70,55,80")
    s.add_argument("--json", action="store_true")
    fees(s)
    s.set_defaults(fn=cmd_combo)
    s = sub.add_parser("suggest", help="propose a combo")
    s.add_argument("--legs", type=int, default=3)
    s.add_argument("--min-prob", type=float, default=0.60)
    s.add_argument("--max-prob", type=float, default=0.85)
    s.add_argument("--hours", type=int, default=36, help="US: games starting within; intl: markets ending within")
    s.add_argument("--tag", help="e.g. nba, nfl, soccer")
    s.add_argument("--min-volume", type=float, default=5000, help="intl: minimum 24h volume in $")
    fees(s)
    s.set_defaults(fn=cmd_suggest)

    a = p.parse_args()
    x = US() if a.exchange == "us" else Intl()
    try:
        a.fn(x, a)
    except urllib.error.URLError as e:
        sys.exit(f"Could not reach {x.name}: {e}")


if __name__ == "__main__":
    main()
