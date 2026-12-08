import os
import time
import random
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone

import requests
from flask import Flask, render_template, redirect, url_for, request, abort, Response
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
# за прокси хостинга (Render и т.п.) иначе ссылки будут http вместо https
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

API = "https://api.opendota.com/api"
CDN = "https://cdn.cloudflare.steamstatic.com"
API_KEY = os.environ.get("OPENDOTA_KEY")  # необязательно, но снимает лимиты запросов
STEAM64 = 76561197960265728
T1_COUNT, T2_COUNT = 16, 24  # сколько лучших команд считаем Tier 1 и Tier 2
CACHE = {}  # ключ -> (время, данные), чтобы не долбить API каждый раз
TTL = 600


def fetch(path, params=None, ttl=TTL):
    params = dict(params or {})
    key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    now = time.time()
    hit = CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    if API_KEY:
        params["api_key"] = API_KEY
    try:
        r = requests.get(API + path, params=params, timeout=20)
        r.raise_for_status()
        data = r.json()
    except (requests.RequestException, ValueError):
        # API лёг: лучше показать устаревшие данные, чем ошибку
        return hit[1] if hit else None
    if len(CACHE) > 500:
        CACHE.clear()
    CACHE[key] = (now, data)
    return data


def fetch_all(*paths):
    """Несколько запросов параллельно, так страницы грузятся заметно быстрее."""
    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(fetch, paths))


def get_heroes(strict=True):
    raw = fetch("/heroStats") or []
    if not raw and strict:
        abort(503)
    heroes = []
    for h in raw:
        # суммируем игры по всем рангам (1_pick ... 8_pick)
        picks = sum(h.get(f"{i}_pick") or 0 for i in range(1, 9))
        wins = sum(h.get(f"{i}_win") or 0 for i in range(1, 9))
        heroes.append({
            "id": h["id"],
            "name": h.get("localized_name") or h.get("name") or f"Hero {h['id']}",
            "img": CDN + (h.get("img") or ""),
            "attr": h.get("primary_attr") or "all",
            "roles": h.get("roles") or [],
            "picks": picks,
            "winrate": round(wins / picks * 100, 2) if picks else 0,
            # винрейт по каждому рангу: от Herald до Immortal
            "ranks": [round((h.get(f"{i}_win") or 0) / h[f"{i}_pick"] * 100, 1) if h.get(f"{i}_pick") else 0
                      for i in range(1, 9)],
            "pro_pick": h.get("pro_pick") or 0,
            "pro_win": h.get("pro_win") or 0,
        })
    return heroes


# ---------- фильтры для шаблонов ----------
@app.template_filter("duration")
def duration(sec):
    sec = int(sec or 0)
    return f"{sec // 60}:{sec % 60:02d}"


@app.template_filter("ago")
def ago(ts):
    secs = max(time.time() - (ts or 0), 0)
    if secs < 3600:
        return "только что"
    if secs < 86400:
        return f"{int(secs // 3600)} ч. назад"
    return f"{int(secs // 86400)} дн. назад"


@app.template_filter("pname")
def pname(profile):
    """Имя игрока: про-ник, иначе ник из Steam, иначе просто ID."""
    profile = profile or {}
    return profile.get("name") or profile.get("personaname") or f"Игрок {profile.get('account_id', '')}".strip()


@app.template_filter("flag")
def flag(code):
    if not code or len(code) != 2 or not code.isalpha():
        return ""
    return "".join(chr(127397 + ord(c)) for c in code.upper())


# ---------- команды и тиры ----------
def ranked_teams():
    """Активные команды по рейтингу. У OpenDota нет официальных тиров,
    поэтому Tier 1 и Tier 2 считаем по месту в рейтинге."""
    limit = time.time() - 90 * 86400
    teams = [t for t in fetch("/teams") or []
             if t.get("name") and (t.get("last_match_time") or 0) > limit]
    teams.sort(key=lambda t: -(t.get("rating") or 0))
    out = []
    for i, t in enumerate(teams):
        tier = 1 if i < T1_COUNT else 2 if i < T1_COUNT + T2_COUNT else 0
        out.append(dict(t, rank=i + 1, tier=tier))
    return out


def played_recently(p, days=150):
    s = p.get("last_match_time")
    if not s:
        return True
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).days < days


# ---------- страницы ----------
@app.route("/")
def index():
    heroes = get_heroes()
    # герой дня меняется раз в сутки и одинаков для всех
    ordered = sorted(heroes, key=lambda h: h["id"])
    today = ordered[date.today().toordinal() % len(ordered)]
    solid = [h for h in heroes if h["picks"] > 5000]
    stats = {"total": len(heroes),
             "matches": f"{sum(h['picks'] for h in heroes) // 10:,}".replace(",", " "),
             "best": max(solid or heroes, key=lambda h: h["winrate"]),
             "popular": max(heroes, key=lambda h: h["picks"])}
    return render_template("index.html", heroes=heroes, today=today, stats=stats)


@app.route("/heroes/<int:hero_id>")
def hero(hero_id):
    heroes = {h["id"]: h for h in get_heroes()}
    if hero_id not in heroes:
        abort(404)
    matchups = []
    for m in fetch(f"/heroes/{hero_id}/matchups") or []:
        enemy = heroes.get(m.get("hero_id"))
        games = m.get("games_played") or 0
        if enemy and games >= 50:
            matchups.append({"hero": enemy, "games": games, "wr": round((m.get("wins") or 0) / games * 100, 1)})
    matchups.sort(key=lambda x: x["wr"])
    return render_template("hero.html", hero=heroes[hero_id],
                           hard=matchups[:8], easy=matchups[-8:][::-1])


@app.route("/search")
def search():
    q = request.args.get("q", "").strip()[:60]
    if not q:
        return redirect(url_for("index"))
    if q.isdigit():
        n = int(q)
        # Steam64 ID превращаем в обычный Account ID
        return redirect(url_for("player", account_id=n - STEAM64 if n > STEAM64 else n))
    found = fetch("/search", params={"q": q})
    return render_template("search.html", q=q, players=found if isinstance(found, list) else [])


@app.route("/players/<int:account_id>")
def player(account_id):
    profile, wl, recent, top_raw = fetch_all(
        f"/players/{account_id}", f"/players/{account_id}/wl",
        f"/players/{account_id}/recentMatches", f"/players/{account_id}/heroes")
    if not profile or not profile.get("profile"):
        abort(404)
    wl = wl if isinstance(wl, dict) else {}
    win, lose = wl.get("win") or 0, wl.get("lose") or 0
    heroes = {h["id"]: h for h in get_heroes(strict=False)}
    matches = []
    for m in recent if isinstance(recent, list) else []:
        is_radiant = (m.get("player_slot") or 0) < 128
        matches.append(dict(m, won=is_radiant == m.get("radiant_win"), hero=heroes.get(m.get("hero_id"))))
    # любимые герои игрока
    top = []
    for h in (top_raw if isinstance(top_raw, list) else [])[:5]:
        if h.get("hero_id") in heroes and h.get("games"):
            top.append({"hero": heroes[h["hero_id"]], "games": h["games"],
                        "wr": round((h.get("win") or 0) / h["games"] * 100)})
    # средний KDA и форма за последние матчи
    kda = round(sum((m.get("kills") or 0) + (m.get("assists") or 0) for m in matches) /
                max(1, sum(m.get("deaths") or 0 for m in matches)), 2)
    wr = round(win / (win + lose) * 100, 1) if win + lose else 0
    return render_template("player.html", p=profile["profile"], wl={"win": win, "lose": lose}, wr=wr,
                           matches=matches, top=top, kda=kda, form=[m["won"] for m in matches])


@app.route("/random")
def random_hero():
    return redirect(url_for("hero", hero_id=random.choice(get_heroes())["id"]))


@app.route("/meta")
def meta():
    heroes = get_heroes()
    # героев с маленькой выборкой не берём, там винрейт врёт
    solid = [h for h in heroes if h["picks"] > 5000]
    return render_template("meta.html",
                           best=sorted(solid, key=lambda h: -h["winrate"])[:10],
                           worst=sorted(solid, key=lambda h: h["winrate"])[:10],
                           popular=sorted(heroes, key=lambda h: -h["picks"])[:10])


@app.route("/counter")
def counter():
    """Подбор контрпика: выбираешь до 5 вражеских героев, получаешь лучших ответов."""
    heroes = sorted(get_heroes(), key=lambda h: h["name"])
    by_id = {h["id"]: h for h in heroes}
    chosen = [int(x) for x in request.args.getlist("e") if x.isdigit() and int(x) in by_id][:5]
    score = {}
    for data in fetch_all(*[f"/heroes/{e}/matchups" for e in chosen]) if chosen else []:
        for m in data or []:
            games = m.get("games_played") or 0
            if games >= 50:
                # wins здесь - победы вражеского героя, поэтому инвертируем
                score.setdefault(m["hero_id"], []).append(1 - (m.get("wins") or 0) / games)
    results = []
    for hid, wrs in score.items():
        if hid in by_id and hid not in chosen and len(wrs) == len(chosen):
            results.append({"hero": by_id[hid], "wr": round(sum(wrs) / len(wrs) * 100, 1)})
    results.sort(key=lambda r: -r["wr"])
    return render_template("counter.html", heroes=heroes, chosen=chosen, results=results[:10])


SHARES = [("S", .08), ("A", .20), ("B", .34), ("C", .26), ("D", .12)]


@app.route("/tier")
def tier():
    """Тиры считаем относительно друг друга: сверху лучшие 8%, снизу худшие 12%."""
    solid = sorted([h for h in get_heroes() if h["picks"] > 5000], key=lambda h: -h["winrate"])
    groups, start, acc = {}, 0, 0
    for name, share in SHARES:
        acc += share
        end = round(len(solid) * acc)
        groups[name] = solid[start:end]
        start = end
    return render_template("tier.html", groups=groups)


@app.route("/pros")
def pros():
    tiers = {t["team_id"]: t for t in ranked_teams() if t["tier"]}
    players = []
    for p in fetch("/proPlayers") or []:
        t = tiers.get(p.get("team_id"))
        if t and p.get("name") and played_recently(p):
            players.append(dict(p, tier=t["tier"], rank=t["rank"], team_name=t["name"]))
    players.sort(key=lambda p: (p["rank"], p["name"].lower()))
    return render_template("pros.html", players=players)


@app.route("/teams")
def teams():
    return render_template("teams.html", teams=ranked_teams()[:50])


@app.route("/teams/<int:team_id>")
def team(team_id):
    info = next((t for t in ranked_teams() if t["team_id"] == team_id), None)
    if not info:
        raw = next((t for t in fetch("/teams") or [] if t.get("team_id") == team_id), None)
        if not raw:
            abort(404)
        info = dict(raw, rank=None, tier=0)
    heroes = {h["id"]: h for h in get_heroes(strict=False)}
    players, heroes_raw = fetch_all(f"/teams/{team_id}/players", f"/teams/{team_id}/heroes")
    roster = [p for p in players or [] if p.get("is_current_team_member") and p.get("account_id")]
    signature = []
    for h in (heroes_raw or [])[:6]:
        if h.get("hero_id") in heroes and h.get("games_played"):
            signature.append({"hero": heroes[h["hero_id"]], "games": h["games_played"],
                              "wr": round((h.get("wins") or 0) / h["games_played"] * 100)})
    return render_template("team.html", t=info, roster=roster, signature=signature)


@app.route("/matches")
def matches():
    return render_template("matches.html", matches=(fetch("/proMatches") or [])[:40])


@app.route("/live")
def live():
    heroes = {h["id"]: h for h in get_heroes(strict=False)}
    games = []
    for g in (fetch("/live", ttl=30) or [])[:20]:
        pl = g.get("players") or []
        t = max(g.get("game_time") or 0, 0)
        games.append({
            "rad": [heroes[p["hero_id"]] for p in pl[:5] if p.get("hero_id") in heroes],
            "dire": [heroes[p["hero_id"]] for p in pl[5:10] if p.get("hero_id") in heroes],
            "rs": g.get("radiant_score") or 0, "ds": g.get("dire_score") or 0,
            "rn": g.get("team_name_radiant") or "Radiant", "dn": g.get("team_name_dire") or "Dire",
            "lead": g.get("radiant_lead") or 0, "mmr": g.get("average_mmr"),
            "spec": g.get("spectators") or 0, "time": f"{t // 60}:{t % 60:02d}"})
    games.sort(key=lambda g: -g["spec"])
    return render_template("live.html", games=games)


def player_stats(account_id):
    prof, wl, totals = fetch_all(f"/players/{account_id}", f"/players/{account_id}/wl",
                                 f"/players/{account_id}/totals")
    if not prof or not prof.get("profile"):
        return None
    wl = wl if isinstance(wl, dict) else {}
    # totals отдаёт сумму и количество матчей, считаем среднее
    t = {x.get("field"): (x["sum"] / x["n"] if x.get("n") else 0) for x in totals if isinstance(x, dict)} \
        if isinstance(totals, list) else {}
    win, lose = wl.get("win") or 0, wl.get("lose") or 0
    k, d, a = t.get("kills", 0), t.get("deaths", 0), t.get("assists", 0)
    return {"p": prof["profile"], "games": win + lose,
            "wr": round(win / (win + lose) * 100, 1) if win + lose else 0,
            "k": round(k, 1), "d": round(d, 1), "a": round(a, 1),
            "kda": round((k + a) / max(d, 1), 2)}


@app.route("/compare")
def compare():
    a, b = request.args.get("a", "").strip(), request.args.get("b", "").strip()
    sa = sb = rows = error = None
    if a.isdigit() and b.isdigit():
        sa, sb = player_stats(int(a)), player_stats(int(b))
        if not sa or not sb:
            error = "Не нашёл одного из игроков. Проверь ID."
        else:
            # последний флаг: True - чем меньше, тем лучше
            rows = [("Матчей", sa["games"], sb["games"], False),
                    ("Винрейт, %", sa["wr"], sb["wr"], False),
                    ("Убийств за матч", sa["k"], sb["k"], False),
                    ("Смертей за матч", sa["d"], sb["d"], True),
                    ("Помощи за матч", sa["a"], sb["a"], False),
                    ("KDA", sa["kda"], sb["kda"], False)]
    return render_template("compare.html", a=a, b=b, sa=sa, sb=sb, rows=rows, error=error)


@app.route("/quiz")
def quiz():
    heroes = [{"name": h["name"], "img": h["img"]} for h in get_heroes()]
    return render_template("quiz.html", heroes=heroes)


@app.route("/duel")
def duel():
    pool = [{"name": h["name"], "img": h["img"], "wr": h["winrate"]}
            for h in get_heroes() if h["picks"] > 5000]
    return render_template("duel.html", heroes=pool)


@app.route("/favorites")
def favorites():
    # сами избранные хранятся в браузере, сервер просто отдаёт всех героев
    return render_template("favorites.html", heroes=sorted(get_heroes(), key=lambda h: h["name"]))


@app.route("/robots.txt")
def robots():
    body = ("User-agent: *\nDisallow: /search\nDisallow: /random\nAllow: /\n\n"
            f"Sitemap: {request.url_root}sitemap.xml\n")
    return Response(body, mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap():
    base = request.url_root.rstrip("/")
    paths = ["/", "/meta", "/pros", "/teams", "/matches", "/counter", "/compare", "/quiz", "/tier", "/live", "/duel"]
    paths += [f"/heroes/{h['id']}" for h in get_heroes()]
    urls = "".join(f"<url><loc>{base}{p}</loc></url>" for p in paths)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>')
    return Response(xml, mimetype="application/xml")


@app.errorhandler(Exception)
def oops(e):
    code = e.code if isinstance(e, HTTPException) else 500
    if code == 500:
        app.logger.exception(e)
    return render_template("error.html", code=code), code


if __name__ == "__main__":
    # HOST=0.0.0.0 открывает сайт для других устройств в твоей Wi-Fi сети
    app.run(host=os.environ.get("HOST", "127.0.0.1"),
            port=int(os.environ.get("PORT", 5000)), debug=True)
