import time
import random
from datetime import date
import requests
import os
from flask import Flask, render_template, redirect, url_for, request, abort, Response
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

API = "https://api.opendota.com/api"
CDN = "https://cdn.cloudflare.steamstatic.com"
CACHE = {}  # url -> (время, данные), чтобы не долбить API каждый раз
TTL = 600


def fetch(path, ttl=TTL):
    now = time.time()
    if path in CACHE and now - CACHE[path][0] < ttl:
        return CACHE[path][1]
    try:
        r = requests.get(API + path, timeout=10)
        r.raise_for_status()
        data = r.json()
    except requests.RequestException:
        return None
    CACHE[path] = (now, data)
    return data


def get_heroes():
    raw = fetch("/heroStats") or []
    heroes = []
    for h in raw:
        # суммируем игры по всем рангам (1_pick ... 8_pick)
        picks = sum(h.get(f"{i}_pick", 0) for i in range(1, 9))
        wins = sum(h.get(f"{i}_win", 0) for i in range(1, 9))
        heroes.append({
            "id": h["id"],
            "name": h["localized_name"],
            "img": CDN + h["img"],
            "attr": h["primary_attr"],
            "roles": h["roles"],
            "picks": picks,
            "winrate": round(wins / picks * 100, 2) if picks else 0,
            # винрейт по каждому рангу: от Herald до Immortal
            "ranks": [round(h.get(f"{i}_win", 0) / h[f"{i}_pick"] * 100, 1) if h.get(f"{i}_pick") else 0
                      for i in range(1, 9)],
            "pro_pick": h.get("pro_pick", 0),
            "pro_win": h.get("pro_win", 0),
        })
    return heroes


@app.template_filter("duration")
def duration(sec):
    return f"{sec // 60}:{sec % 60:02d}"


@app.template_filter("ago")
def ago(ts):
    days = int((time.time() - ts) // 86400)
    return "сегодня" if days == 0 else f"{days} дн. назад"


@app.route("/")
def index():
    heroes = get_heroes()
    if not heroes:
        abort(503)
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
        enemy = heroes.get(m["hero_id"])
        if enemy and m["games_played"] >= 50:
            wr = round(m["wins"] / m["games_played"] * 100, 1)
            matchups.append({"hero": enemy, "games": m["games_played"], "wr": wr})
    matchups.sort(key=lambda x: x["wr"])
    return render_template("hero.html", hero=heroes[hero_id],
                           hard=matchups[:8], easy=matchups[-8:][::-1])


@app.route("/search")
def search():
    q = request.args.get("q", "").strip()
    if q.isdigit():
        return redirect(url_for("player", account_id=int(q)))
    # иначе ищем по нику
    found = fetch(f"/search?q={q}") if q else []
    return render_template("search.html", q=q, players=found or [])


@app.route("/players/<int:account_id>")
def player(account_id):
    profile = fetch(f"/players/{account_id}")
    if not profile or "profile" not in profile:
        abort(404)
    wl = fetch(f"/players/{account_id}/wl") or {"win": 0, "lose": 0}
    heroes = {h["id"]: h for h in get_heroes()}
    matches = []
    for m in (fetch(f"/players/{account_id}/recentMatches") or []):
        is_radiant = m["player_slot"] < 128
        m["won"] = is_radiant == m["radiant_win"]
        m["hero"] = heroes.get(m["hero_id"])
        matches.append(m)
    total = wl["win"] + wl["lose"]
    wr = round(wl["win"] / total * 100, 1) if total else 0
    # любимые герои игрока
    top = []
    for h in (fetch(f"/players/{account_id}/heroes") or [])[:5]:
        if h["hero_id"] in heroes and h["games"]:
            top.append({"hero": heroes[h["hero_id"]], "games": h["games"],
                        "wr": round(h["win"] / h["games"] * 100)})
    # средний KDA и форма за последние матчи
    n = len(matches) or 1
    kda = round(sum(m["kills"] + m["assists"] for m in matches) /
                max(1, sum(m["deaths"] for m in matches)), 2)
    form = [m["won"] for m in matches]
    return render_template("player.html", p=profile["profile"], wl=wl, wr=wr,
                           matches=matches, top=top, kda=kda, form=form)


@app.errorhandler(404)
@app.errorhandler(503)
def oops(e):
    return render_template("error.html", code=e.code), e.code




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
    for e in chosen:
        for m in fetch(f"/heroes/{e}/matchups") or []:
            if m["games_played"] >= 50:
                # wins здесь - победы вражеского героя, поэтому инвертируем
                score.setdefault(m["hero_id"], []).append(1 - m["wins"] / m["games_played"])
    results = []
    for hid, wrs in score.items():
        if hid in by_id and hid not in chosen and len(wrs) == len(chosen):
            results.append({"hero": by_id[hid], "wr": round(sum(wrs) / len(wrs) * 100, 1)})
    results.sort(key=lambda r: -r["wr"])
    return render_template("counter.html", heroes=heroes, chosen=chosen, results=results[:10])


@app.route("/quiz")
def quiz():
    heroes = [{"name": h["name"], "img": h["img"]} for h in get_heroes()]
    return render_template("quiz.html", heroes=heroes)



@app.route("/pros")
def pros():
    raw = fetch("/proPlayers") or []
    # берём только тех, у кого есть ник и команда, иначе список раздувается
    players = [p for p in raw if p.get("name") and p.get("team_name")]
    players.sort(key=lambda p: (p["team_name"].lower(), p["name"].lower()))
    return render_template("pros.html", players=players[:400])


@app.route("/teams")
def teams():
    raw = fetch("/teams") or []
    month = 60 * 60 * 24 * 30
    # только команды, которые играли за последние ~полгода
    active = [t for t in raw if t.get("name") and time.time() - (t.get("last_match_time") or 0) < 6 * month]
    active.sort(key=lambda t: -(t.get("rating") or 0))
    return render_template("teams.html", teams=active[:50])


@app.route("/teams/<int:team_id>")
def team(team_id):
    info = next((t for t in fetch("/teams") or [] if t["team_id"] == team_id), None)
    if not info:
        abort(404)
    heroes = {h["id"]: h for h in get_heroes()}
    roster = [p for p in fetch(f"/teams/{team_id}/players") or [] if p.get("is_current_team_member")]
    signature = []
    for h in (fetch(f"/teams/{team_id}/heroes") or [])[:6]:
        if h["hero_id"] in heroes and h["games_played"]:
            signature.append({"hero": heroes[h["hero_id"]], "games": h["games_played"],
                              "wr": round(h["wins"] / h["games_played"] * 100)})
    return render_template("team.html", t=info, roster=roster, signature=signature)


@app.route("/matches")
def matches():
    return render_template("matches.html", matches=(fetch("/proMatches") or [])[:40])


def player_stats(account_id):
    prof = fetch(f"/players/{account_id}")
    if not prof or "profile" not in prof:
        return None
    wl = fetch(f"/players/{account_id}/wl") or {"win": 0, "lose": 0}
    # totals отдаёт сумму и количество матчей, считаем среднее
    t = {x["field"]: (x["sum"] / x["n"] if x["n"] else 0) for x in fetch(f"/players/{account_id}/totals") or []}
    total = wl["win"] + wl["lose"]
    k, d, a = t.get("kills", 0), t.get("deaths", 0), t.get("assists", 0)
    return {"p": prof["profile"], "games": total,
            "wr": round(wl["win"] / total * 100, 1) if total else 0,
            "k": round(k, 1), "d": round(d, 1), "a": round(a, 1),
            "kda": round((k + a) / max(d, 1), 2)}


@app.route("/compare")
def compare():
    a, b = request.args.get("a", ""), request.args.get("b", "")
    sa = sb = rows = None
    error = None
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



TIERS = [("S", 53), ("A", 51.5), ("B", 49.5), ("C", 47.5), ("D", 0)]


@app.route("/tier")
def tier():
    solid = [h for h in get_heroes() if h["picks"] > 5000]
    groups = {name: [] for name, _ in TIERS}
    for h in sorted(solid, key=lambda h: -h["winrate"]):
        for name, limit in TIERS:
            if h["winrate"] >= limit:
                groups[name].append(h)
                break
    return render_template("tier.html", groups=groups)


@app.route("/live")
def live():
    heroes = {h["id"]: h for h in get_heroes()}
    games = []
    for g in (fetch("/live", ttl=30) or [])[:20]:
        pl = g.get("players") or []
        t = max(g.get("game_time") or 0, 0)
        games.append({
            "rad": [heroes[p["hero_id"]] for p in pl[:5] if p.get("hero_id") in heroes],
            "dire": [heroes[p["hero_id"]] for p in pl[5:10] if p.get("hero_id") in heroes],
            "rs": g.get("radiant_score", 0), "ds": g.get("dire_score", 0),
            "rn": g.get("team_name_radiant") or "Radiant", "dn": g.get("team_name_dire") or "Dire",
            "lead": g.get("radiant_lead", 0), "mmr": g.get("average_mmr"),
            "spec": g.get("spectators", 0), "time": f"{t // 60}:{t % 60:02d}"})
    games.sort(key=lambda g: -g["spec"])
    return render_template("live.html", games=games)


@app.route("/duel")
def duel():
    pool = [{"name": h["name"], "img": h["img"], "wr": h["winrate"]}
            for h in get_heroes() if h["picks"] > 5000]
    return render_template("duel.html", heroes=pool)


@app.route("/favorites")
def favorites():
    # сами избранные хранятся в браузере, сервер просто отдаёт всех героев
    return render_template("favorites.html", heroes=sorted(get_heroes(), key=lambda h: h["name"]))


if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"),
            port=int(os.environ.get("PORT", 5000)), debug=True)
