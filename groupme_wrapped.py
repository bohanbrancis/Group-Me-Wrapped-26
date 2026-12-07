#!/usr/bin/env python3
"""
GroupMe Wrapped: pulls a year of messages from your GroupMe chats and builds a
Spotify-Wrapped-style slideshow you can open in a browser and present.

SETUP (one time)
  1. Go to https://dev.groupme.com, log in with your GroupMe account,
     click "Access Token" in the top right, and copy it.
     Treat it like a password: it gives full access to your account.
  2. Put it in an environment variable:
       Mac/Linux:  export GROUPME_TOKEN=paste_token_here
       Windows:    set GROUPME_TOKEN=paste_token_here

USAGE
  python groupme_wrapped.py --list                      # find your chat IDs
  python groupme_wrapped.py --groups 12345 67890        # build wrapped.html
  python groupme_wrapped.py --groups 12345 67890 --labels "Main Chat" "Pledge Class"
  python groupme_wrapped.py --demo                      # fake data preview

USEFUL OPTIONS
  --year 2026            which year to wrap (default: this year)
  --exclude "Name" 123   leave people out entirely (name or user ID); use for anyone who opts out
  --blocked-words f.txt  words (one per line) to keep off the word slides
  --hide-text            never show actual message text (for a cleaner crowd)
  --refresh              re-download instead of using the local cache

Needs Python 3.9+ and nothing else. Keep wrapped_template.html in the same folder.
"""
import argparse
import json
import math
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API = "https://api.groupme.com/v3"
HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "wrapped_template.html"
CACHE_DIR = HERE / ".groupme_cache"
REVIVE_GAP_HOURS = 12  # a message after this much silence counts as "reviving" the chat

STOPWORDS = set("""
a about above after again against all am an and any are aren't as at be because been before being below
between both but by can can't cannot could couldn't did didn't do does doesn't doing don't down during each
few for from further had hadn't has hasn't have haven't having he he'd he'll he's her here here's hers herself
him himself his how how's i i'd i'll i'm i've if in into is isn't it it's its itself let's me more most mustn't
my myself no nor not of off on once only or other ought our ours ourselves out over own same shan't she she'd
she'll she's should shouldn't so some such than that that's the their theirs them themselves then there there's
these they they'd they'll they're they've this those through to too under until up very was wasn't we we'd
we'll we're we've were weren't what what's when when's where where's which while who who's whom why why's
with won't would wouldn't you you'd you'll you're you've your yours yourself yourselves
im ill ive id dont doesnt didnt cant wont isnt arent wasnt thats whats theres youre theyre hes shes lets
u ur r ya yall y'all yeah yea yes ok okay k like just get got go going gonna gotta wanna one also really
know think thing things still even much well now back way see want need make time good lol lmao lmfao haha
hahaha lmaoo lmaooo ha oh guys guy will would could shall may might us bro man dude
""".split())

EMOJI_RE = re.compile("[\U0001F300-\U0001F3FA\U0001F400-\U0001FAFF\u2600-\u27BF]")
WORD_RE = re.compile(r"[a-z][a-z']+")
URL_RE = re.compile(r"https?://\S+")


# ----------------------------------------------------------------------------- API

def api_get(path, token, params=None):
    url = f"{API}{path}?{urlencode(params or {})}"
    req = Request(url, headers={"X-Access-Token": token, "User-Agent": "groupme-wrapped"})
    for attempt in range(6):
        try:
            with urlopen(req, timeout=30) as r:
                body = r.read()
                return json.loads(body)["response"] if body else None
        except HTTPError as e:
            if e.code == 304:  # GroupMe's way of saying "no more messages"
                return None
            if e.code == 401:
                sys.exit("401 Unauthorized: your token is wrong or expired. Grab a fresh one at dev.groupme.com.")
            if e.code == 429 or e.code >= 500:
                time.sleep(2 ** attempt)
                continue
            sys.exit(f"GroupMe returned HTTP {e.code} for {path}.")
        except URLError:
            time.sleep(2 ** attempt)
    sys.exit(f"Gave up on {path} after several retries. Check your internet connection.")


def list_groups(token):
    groups, page = [], 1
    while True:
        res = api_get("/groups", token, {"page": page, "per_page": 100, "omit": "memberships"})
        if not res:
            break
        groups += res
        page += 1
    return groups


def fetch_group(token, group_id):
    info = api_get(f"/groups/{group_id}", token)
    if not info:
        sys.exit(f"Couldn't load group {group_id}. Run --list to check the ID.")
    return info


def fetch_messages(token, group_id, start_ts, year, refresh=False):
    CACHE_DIR.mkdir(exist_ok=True)
    cache = CACHE_DIR / f"group_{group_id}_{year}.json"
    if cache.exists() and not refresh:
        print(f"  using cached messages ({cache.name}); pass --refresh to re-download")
        return json.loads(cache.read_text(encoding="utf-8"))

    msgs, before = [], None
    while True:
        params = {"limit": 100}
        if before:
            params["before_id"] = before
        res = api_get(f"/groups/{group_id}/messages", token, params)
        if not res or not res.get("messages"):
            break
        batch = res["messages"]
        msgs += batch
        before = batch[-1]["id"]
        oldest = batch[-1]["created_at"]
        print(f"\r  {len(msgs):>7,} messages, back to {datetime.fromtimestamp(oldest):%b %d %Y}", end="", flush=True)
        if oldest < start_ts:
            break
        time.sleep(0.1)
    print()
    cache.write_text(json.dumps(msgs), encoding="utf-8")
    return msgs


# ----------------------------------------------------------------------------- helpers

def make_tz(name):
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        print(f"Couldn't load time zone '{name}' (on Windows: pip install tzdata). Using your computer's time zone.")
        return None


def local(ts, tz):
    return datetime.fromtimestamp(ts, tz) if tz else datetime.fromtimestamp(ts)


def year_bounds(year, tz):
    a = datetime(year, 1, 1, tzinfo=tz) if tz else datetime(year, 1, 1)
    b = datetime(year + 1, 1, 1, tzinfo=tz) if tz else datetime(year + 1, 1, 1)
    return a.timestamp(), b.timestamp()


def hour_label(h):
    return "12am" if h == 0 else f"{h}am" if h < 12 else "12pm" if h == 12 else f"{h - 12}pm"


def short_date(dt):
    return f"{dt:%a}, {dt:%b} {dt.day}"


def clock(dt):
    return f"{(dt.hour % 12) or 12}:{dt.minute:02d}{'am' if dt.hour < 12 else 'pm'}"


def trim(text, limit=280):
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def tokenize(text, blocked):
    text = URL_RE.sub(" ", text.lower())
    out = []
    for w in WORD_RE.findall(text):
        w = w.strip("'")
        if len(w) < 3 or w in STOPWORDS or w in blocked or w.replace("'", "") in STOPWORDS:
            continue
        out.append(w)
    return out


# ----------------------------------------------------------------------------- analysis

def analyze(info, messages, label, year, tz, opts):
    start, end = year_bounds(year, tz)
    exclude = {e.lower() for e in opts.exclude}
    blocked = opts.blocked

    names = {}
    for mem in info.get("members") or []:
        names[str(mem.get("user_id"))] = mem.get("nickname") or mem.get("name") or "Unknown"
    # people who left the chat: use the most recent name they posted under
    for m in sorted(messages, key=lambda m: m.get("created_at", 0), reverse=True):
        names.setdefault(str(m.get("user_id") or m.get("sender_id")), m.get("name") or "Unknown")

    excluded_ids = {u for u, nm in names.items() if u.lower() in exclude or nm.lower() in exclude}
    name = lambda u: names.get(u, "Unknown")

    msgs = []
    for m in messages:
        if m.get("system") or m.get("sender_type") != "user":
            continue
        ts = m.get("created_at", 0)
        uid = str(m.get("user_id") or m.get("sender_id"))
        if start <= ts < end and uid not in excluded_ids:
            m["_uid"] = uid
            msgs.append(m)
    msgs.sort(key=lambda m: m["created_at"])
    if not msgs:
        print(f"  no messages from {year} in {label}; skipping")
        return None

    P = defaultdict(Counter)
    words_by, all_words, emoji = defaultdict(Counter), Counter(), Counter()
    given, pairs, mentioned = Counter(), Counter(), Counter()
    hours, days, day_user = [0] * 24, Counter(), Counter()
    night_latest, candidates = {}, []

    for m in msgs:
        uid, dt = m["_uid"], local(m["created_at"], tz)
        text = m.get("text") or ""
        likers = {str(x) for x in (m.get("favorited_by") or [])} - excluded_ids
        others = likers - {uid}
        p = P[uid]
        p["msgs"] += 1
        p["likes"] += len(others)
        p["self"] += uid in likers
        p["zero"] += not others
        for liker in others:
            given[liker] += 1
            pairs[(liker, uid)] += 1

        hours[dt.hour] += 1
        days[dt.date()] += 1
        day_user[(dt.date(), uid)] += 1
        if 1 <= dt.hour < 5:
            p["night"] += 1
            score = dt.hour * 60 + dt.minute
            if text.strip() and (uid not in night_latest or score > night_latest[uid][0]):
                night_latest[uid] = (score, dt, text)

        clean, image = text, None
        for a in m.get("attachments") or []:
            kind = a.get("type")
            if kind == "image":
                p["media"] += 1
                image = image or a.get("url")
            elif kind == "video":
                p["media"] += 1
            elif kind == "mentions":
                for u in a.get("user_ids") or []:
                    u = str(u)
                    if u != uid and u in names and u not in excluded_ids:
                        mentioned[u] += 1
                        m.setdefault("_mentions", set()).add(u)
                try:  # blank out "@Name" so names don't take over the word stats
                    for s, ln in sorted(a.get("loci") or [], reverse=True):
                        clean = clean[:s] + " " * ln + clean[s + ln:]
                except (TypeError, ValueError):
                    pass

        if text.strip():
            p["text_msgs"] += 1
            p["chars"] += len(text)
            p["words"] += len(text.split())
            toks = tokenize(clean, blocked)
            words_by[uid].update(toks)
            all_words.update(toks)
            emoji.update(EMOJI_RE.findall(text))
        candidates.append((len(others), -m["created_at"], uid, text, image, dt))
        m.update(_others=len(others), _likers=others, _self=uid in likers, _dt=dt, _image=image)

    # silences and revivals
    longest = (0, None)
    for i in range(1, len(msgs)):
        gap = msgs[i]["created_at"] - msgs[i - 1]["created_at"]
        if gap >= REVIVE_GAP_HOURS * 3600:
            P[msgs[i]["_uid"]]["revives"] += 1
            msgs[i]["_revive"] = True
        if gap > longest[0]:
            longest = (gap, i)

    total = len(msgs)
    active = [u for u in P if P[u]["msgs"]]
    min_msgs = max(10, round(total * 0.01))
    qualified = [u for u in active if P[u]["msgs"] >= min_msgs] or active
    first_day = local(start, tz).date()
    span = (local(msgs[-1]["created_at"], tz).date() - first_day).days + 1
    per_day = lambda c: round(c / span, 1)
    top_or_none = lambda pool, key: max(pool, key=key) if pool else None

    A = {}
    u = top_or_none(active, lambda u: P[u]["msgs"])
    A["yapper"] = {"name": name(u), "msgs": P[u]["msgs"], "per_day": per_day(P[u]["msgs"])}

    u = top_or_none(qualified, lambda u: P[u]["likes"] / P[u]["msgs"])
    A["ratio"] = {"name": name(u), "ratio": round(P[u]["likes"] / P[u]["msgs"], 2), "msgs": P[u]["msgs"]}

    u = top_or_none(qualified, lambda u: (P[u]["zero"] / P[u]["msgs"], P[u]["zero"]))
    A["void"] = {"name": name(u), "zero": P[u]["zero"], "pct": round(100 * P[u]["zero"] / P[u]["msgs"])}

    simp = top_or_none(list(given), lambda u: given[u])
    A["simp"] = {"name": name(simp), "given": given[simp]} if simp else None

    lurkers = [u for u in set(given) | set(active) if given[u] >= 10 and u != simp]
    u = top_or_none(lurkers, lambda u: given[u] / (P[u]["msgs"] + 1))
    A["ghost"] = {"name": name(u), "msgs": P[u]["msgs"], "given": given[u]} if u else None

    def simple(key, field="count"):
        u = top_or_none([u for u in active if P[u][key]], lambda u: P[u][key])
        return {"name": name(u), field: P[u][key]} if u else None

    A["self"] = simple("self")
    A["night"] = simple("night")
    if A["night"]:
        u = next(u for u in active if name(u) == A["night"]["name"])
        if u in night_latest:
            _, dt, text = night_latest[u]
            A["night"]["latest"] = {"time": clock(dt), "date": short_date(dt),
                                    "text": None if opts.hide_text else trim(text, 160)}
    A["meme"] = simple("media")
    A["necro"] = simple("revives")

    u = top_or_none(list(mentioned), lambda u: mentioned[u])
    A["wanted"] = {"name": name(u), "count": mentioned[u]} if u else None

    if pairs:
        (fan, idol), c = pairs.most_common(1)[0]
        A["ride"] = {"fan": name(fan), "idol": name(idol), "count": c}
    else:
        A["ride"] = None

    talkers = [u for u in active if P[u]["text_msgs"] >= min_msgs]
    u = top_or_none(talkers, lambda u: P[u]["words"] / P[u]["text_msgs"])
    A["novelist"] = {"name": name(u), "avg": round(P[u]["words"] / P[u]["text_msgs"], 1)} if u else None
    u = min(talkers, key=lambda u: P[u]["chars"] / P[u]["text_msgs"]) if talkers else None
    A["caveman"] = {"name": name(u), "avg": round(P[u]["chars"] / P[u]["text_msgs"], 1)} if u else None

    # ---- the actual messages behind each award
    def has(m):
        return bool((m.get("text") or "").strip() or m.get("_image"))

    def ex(m, context, show_author=False):
        if not m:
            return None
        return {"context": context, "author": name(m["_uid"]), "show_author": show_author,
                "text": None if opts.hide_text else trim(m.get("text") or "", 220),
                "image": None if opts.hide_text else m.get("_image"),
                "likes": m["_others"], "date": short_date(m["_dt"]), "hidden": opts.hide_text}

    by_user = defaultdict(list)
    for m in msgs:
        if has(m):
            by_user[m["_uid"]].append(m)
    texty = lambda u: [m for m in by_user[u] if (m.get("text") or "").strip()]
    best_of = lambda ms, key: max(ms, key=key) if ms else None
    most_liked = lambda u: best_of(by_user[u], lambda m: (m["_others"], m["created_at"]))
    uid_of = {}
    for u in list(active) + list(given):
        uid_of.setdefault(name(u), u)

    def night_ex(u):
        m = best_of([m for m in texty(u) if 1 <= m["_dt"].hour < 5], lambda m: (m["_dt"].hour, m["_dt"].minute))
        return ex(m, f"Sent at {clock(m['_dt'])}") if m else None

    def simp_ex(u):  # something only he liked
        m = best_of([m for m in msgs if m["_likers"] == {u} and (m.get("text") or "").strip()],
                    lambda m: len(m["text"]))
        return ex(m, "He was the only one who liked this", show_author=True)

    def wanted_ex(u):
        m = best_of([m for m in msgs if u in m.get("_mentions", ()) and has(m)], lambda m: (m["_others"], m["created_at"]))
        return ex(m, "Exhibit A", show_author=True)

    finders = {
        "yapper": lambda u: ex(most_liked(u), "His greatest hit"),
        "ratio": lambda u: ex(most_liked(u), "Exhibit A"),
        "void": lambda u: ex(best_of([m for m in texty(u) if not m["_others"]], lambda m: len(m["text"])), "Nobody liked this"),
        "ghost": lambda u: ex(most_liked(u), "One of his rare words"),
        "self": lambda u: ex(best_of([m for m in by_user[u] if m["_self"]], lambda m: (-m["_others"], m["created_at"])),
                             "He liked this himself"),
        "night": night_ex,
        "simp": simp_ex,
        "meme": lambda u: ex(best_of([m for m in by_user[u] if m["_image"]], lambda m: (m["_others"], m["created_at"])), "His finest work"),
        "wanted": wanted_ex,
        "necro": lambda u: ex(best_of([m for m in by_user[u] if m.get("_revive")], lambda m: (m["_others"], m["created_at"])),
                              "How he raised the chat from the dead"),
        "novelist": lambda u: ex(best_of(texty(u), lambda m: len(m["text"])), "An excerpt"),
        "caveman": lambda u: ex(best_of(texty(u), lambda m: (-len(m["text"].strip()), m["_others"])), "Peak eloquence"),
    }
    for key, find in finders.items():
        a = A.get(key)
        if a and a.get("name") in uid_of:
            e = find(uid_of[a["name"]])
            if e:
                a["example"] = e
    if A.get("ride"):
        (fan, idol), _ = pairs.most_common(1)[0]
        m = best_of([m for m in by_user[idol] if fan in m["_likers"]], lambda m: (-m["_others"], m["created_at"]))
        if m:
            A["ride"]["example"] = ex(m, f"{name(fan)} liked this", show_author=True)

    # busiest day
    bday, bcount = days.most_common(1)[0]
    top_u = max((x for (d, x) in day_user if d == bday), key=lambda x: day_user[(bday, x)])
    busiest = {"date": short_date(datetime(bday.year, bday.month, bday.day)), "count": bcount,
               "top_name": name(top_u), "top_count": day_user[(bday, top_u)]}

    # longest silence
    dead = None
    if longest[1]:
        i = longest[1]
        a, b = local(msgs[i - 1]["created_at"], tz), local(msgs[i]["created_at"], tz)
        dead = {"days": round(longest[0] / 86400, 1), "start": short_date(a), "end": short_date(b),
                "broken_by": name(msgs[i]["_uid"]),
                "text": None if opts.hide_text else trim(msgs[i].get("text") or "", 160)}

    # signature words (TF-IDF across members)
    n_people = max(1, len(words_by))
    df = Counter(w for c in words_by.values() for w in c)
    signature = []
    for u in sorted(active, key=lambda u: -P[u]["msgs"])[:10]:
        wc, tot = words_by.get(u), sum(words_by.get(u, Counter()).values())
        if not wc or tot < 30:
            continue
        scored = [(c / tot * math.log((1 + n_people) / (1 + df[w])), w) for w, c in wc.items() if c >= 3]
        if scored:
            signature.append({"name": name(u), "word": max(scored)[1]})

    # most liked messages
    candidates.sort(reverse=True)
    top_messages = []
    for likes, _, uid, text, image, dt in candidates[:3]:
        top_messages.append({"name": name(uid), "likes": likes, "date": short_date(dt),
                             "text": None if opts.hide_text else trim(text),
                             "image": None if opts.hide_text else image,
                             "hidden": opts.hide_text})

    members = info.get("members") or []
    mia = [name(str(m["user_id"])) for m in members
           if str(m["user_id"]) not in excluded_ids
           and not P[str(m["user_id"])]["msgs"] and not given[str(m["user_id"])]]

    peak = max(range(24), key=lambda h: hours[h])
    total_likes = sum(P[u]["likes"] for u in active)
    return {
        "label": label,
        "total": total,
        "per_day": per_day(total),
        "active": len(active),
        "members": len(members),
        "total_likes": total_likes,
        "likes_per_msg": round(total_likes / total, 2),
        "night_total": sum(P[u]["night"] for u in active),
        "media_total": sum(P[u]["media"] for u in active),
        "self_total": sum(P[u]["self"] for u in active),
        "hours": hours,
        "peak_hour": peak,
        "peak_label": hour_label(peak),
        "busiest": busiest,
        "leaderboard": [{"name": name(u), "msgs": P[u]["msgs"]}
                        for u in sorted(active, key=lambda u: -P[u]["msgs"])[:5]],
        "awards": A,
        "dead": dead,
        "top_words": [{"word": w, "count": c} for w, c in all_words.most_common(10)],
        "top_emoji": [{"emoji": e, "count": c} for e, c in emoji.most_common(5)],
        "signature": signature,
        "top_messages": top_messages,
        "mia": {"count": len(mia), "names": mia[:8]} if mia else None,
    }


# ----------------------------------------------------------------------------- demo data

def demo_chats(year):
    rnd = random.Random(7)
    people = [  # nickname, posting weight, like generosity, night owl, meme rate, self-like rate, verbosity
        ("Big Mike", 30, 0.30, 0.05, 0.05, 0.00, 6), ("Tank", 12, 0.95, 0.02, 0.02, 0.00, 5),
        ("Sully", 18, 0.40, 0.25, 0.06, 0.00, 7), ("Dumpster", 10, 0.30, 0.10, 0.45, 0.01, 3),
        ("Pope", 8, 0.35, 0.03, 0.03, 0.12, 9), ("Chipper", 15, 0.45, 0.05, 0.05, 0.00, 2),
        ("Gator", 6, 0.40, 0.04, 0.04, 0.00, 22), ("Turbo", 1, 0.85, 0.00, 0.00, 0.00, 4),
        ("Moose", 9, 0.35, 0.08, 0.10, 0.00, 6), ("Wheels", 7, 0.30, 0.06, 0.05, 0.00, 6),
    ]
    lines = ["who has the aux tonight", "brother where are you", "chapter is MANDATORY gents",
             "someone left a fish in the freezer and I want names", "W", "L", "lmao",
             "pregame at the house or what", "who took my hoodie", "risk manager is watching this chat btw",
             "dues are due friday i am begging", "that was the worst decision of my life and i'd do it again",
             "who invited the guy from the other frat", "bro fell asleep in the bathtub again",
             "the couch is wet. why is the couch wet", "need a ride to the airport at 5am anyone",
             "rush recap: we are cooked", "mixer theme ideas go", "the toilet on 2nd floor is a crime scene",
             "can someone check on sully", "i'm never drinking again", "formal tickets go live tomorrow",
             "intramural team just lost 41-0", "found a raccoon in the basement. he lives here now",
             "whoever ate my leftovers, i will find you", "who parked in the lawn"]
    bangers = ["the raccoon has been elected social chair", "just saw the dean at the mixer. we are so back",
               "breaking: the couch was beer. we think"]

    def build(gid, label, members, n_msgs, dead_stretch):
        uids = {nm: str(1000 + i) for i, (nm, *_) in enumerate(people)}
        roster = [p for p in people if p[0] in members]
        info = {"id": gid, "name": label,
                "members": [{"user_id": uids[p[0]], "nickname": p[0]} for p in roster] +
                           [{"user_id": "9001", "nickname": "Kevin"}, {"user_id": "9002", "nickname": "The Other Kevin"}]}
        start = datetime(year, 1, 1)
        end = min(datetime(year, 12, 31, 23), datetime.now())
        span = (end - start).days
        hot_days = [rnd.randrange(span) for _ in range(4)]
        hour_w = [6, 5, 4, 2, 1, 1, 1, 1, 2, 3, 4, 5, 6, 6, 6, 6, 7, 8, 9, 10, 11, 12, 12, 9]
        msgs, mid = [], 10_000_000
        for _ in range(n_msgs):
            day = rnd.choice(hot_days) if rnd.random() < 0.06 else rnd.randrange(span)
            if dead_stretch[0] <= day < dead_stretch[1]:
                continue
            who = rnd.choices(roster, weights=[p[1] for p in roster])[0]
            nm, _, _, night, meme, selfr, verb = who
            hour = rnd.randrange(1, 5) if rnd.random() < night else rnd.choices(range(24), weights=hour_w)[0]
            dt = start + timedelta(days=day, hours=hour, minutes=rnd.randrange(60))
            text = rnd.choice(lines)
            if verb > 15:
                text = " ".join([text] + rnd.sample(lines, 3)) + ". thoughts?"
            elif verb < 3:
                text = rnd.choice(["W", "L", "lmao", "ok", "real", "bet"])
            atts = []
            if rnd.random() < meme:
                atts.append({"type": "image", "url": "https://i.groupme.com/demo.jpeg"})
                text = rnd.choice(["", "", "this is us", "lmaooo"])
            if rnd.random() < 0.04:
                target = "Sully" if rnd.random() < 0.6 and "Sully" in members else rnd.choice(roster)[0]
                tag = f"@{target} "
                text = tag + text
                atts.append({"type": "mentions", "user_ids": [uids[target]], "loci": [[0, len(tag) - 1]]})
            quality = 2.6 if nm == "Gator" else 1.0
            likers = [uids[p[0]] for p in roster
                      if p[0] != nm and rnd.random() < p[2] * 0.22 * quality]
            if rnd.random() < selfr:
                likers.append(uids[nm])
            mid += 1
            msgs.append({"id": str(mid), "created_at": int(dt.timestamp()), "user_id": uids[nm], "name": nm,
                         "sender_type": "user", "system": False, "text": text,
                         "favorited_by": likers, "attachments": atts})
        for i, text in enumerate(bangers):
            day = rnd.randrange(span)
            if dead_stretch[0] <= day < dead_stretch[1]:
                day = dead_stretch[1] + 3
            dt = start + timedelta(days=day, hours=22)
            mid += 1
            author = rnd.choice(roster)
            msgs.append({"id": str(mid), "created_at": int(dt.timestamp()), "user_id": uids[author[0]],
                         "name": author[0], "sender_type": "user", "system": False, "text": text,
                         "favorited_by": [uids[p[0]] for p in roster if p[0] != author[0]][: 9 - i],
                         "attachments": []})
        return info, msgs

    names = [p[0] for p in people]
    return [build("demo1", "The Main Chat", names, 9000, (185, 196)),
            build("demo2", "Pledge Class", names[:2] + names[3:8], 3500, (200, 224))]


# ----------------------------------------------------------------------------- main

def render(data, out):
    if not TEMPLATE.exists():
        sys.exit(f"Can't find {TEMPLATE.name}. Keep it in the same folder as this script.")
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8").replace("/*__WRAPPED_DATA__*/null", payload)
    Path(out).write_text(html, encoding="utf-8")
    print(f"\nDone. Open {Path(out).resolve()} in Chrome, press F for full screen, and use arrow keys or a clicker.")


def main():
    ap = argparse.ArgumentParser(description="GroupMe Wrapped")
    ap.add_argument("--token", default=os.environ.get("GROUPME_TOKEN"))
    ap.add_argument("--list", action="store_true", help="list your chats and their IDs")
    ap.add_argument("--groups", nargs="+", help="chat IDs to wrap")
    ap.add_argument("--labels", nargs="+", help="display names for the chats, same order as --groups")
    ap.add_argument("--year", type=int, default=datetime.now().year)
    ap.add_argument("--title", default="GroupMe Wrapped")
    ap.add_argument("--out", default="wrapped.html")
    ap.add_argument("--tz", help="time zone like America/New_York (default: your computer's)")
    ap.add_argument("--exclude", nargs="+", default=[], help="names or user IDs to leave out")
    ap.add_argument("--blocked-words", help="text file of words to keep off the word slides")
    ap.add_argument("--hide-text", action="store_true", help="never show message text")
    ap.add_argument("--refresh", action="store_true", help="ignore cached downloads")
    ap.add_argument("--demo", action="store_true", help="build with fake data")
    opts = ap.parse_args()

    opts.blocked = set()
    if opts.blocked_words:
        opts.blocked = {w.strip().lower() for w in Path(opts.blocked_words).read_text().splitlines() if w.strip()}
    tz = make_tz(opts.tz)

    if opts.demo:
        chats = [analyze(info, msgs, info["name"], opts.year, None, opts) for info, msgs in demo_chats(opts.year)]
        render({"title": opts.title, "year": opts.year, "chats": [c for c in chats if c]},
               opts.out if opts.out != "wrapped.html" else "wrapped_demo.html")
        return

    if not opts.token:
        sys.exit("No token. Set GROUPME_TOKEN or pass --token (get one at dev.groupme.com).")

    if opts.list or not opts.groups:
        print(f"\n{'ID':<12} {'MESSAGES':>9}  NAME")
        for g in list_groups(opts.token):
            print(f"{g['id']:<12} {g.get('messages', {}).get('count', 0):>9,}  {g['name']}")
        print("\nNow run: python groupme_wrapped.py --groups ID1 ID2")
        return

    start, _ = year_bounds(opts.year, tz)
    chats = []
    for i, gid in enumerate(opts.groups):
        info = fetch_group(opts.token, gid)
        label = opts.labels[i] if opts.labels and i < len(opts.labels) else info.get("name", f"Chat {i + 1}")
        print(f"\nPulling {label} ...")
        msgs = fetch_messages(opts.token, gid, start, opts.year, opts.refresh)
        stats = analyze(info, msgs, label, opts.year, tz, opts)
        if stats:
            chats.append(stats)
    if not chats:
        sys.exit("Nothing to wrap.")
    render({"title": opts.title, "year": opts.year, "chats": chats}, opts.out)


if __name__ == "__main__":
    main()
