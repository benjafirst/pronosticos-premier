#!/usr/bin/env python3
"""Pronósticos para cualquier competición que publique ESPN (Champions, Europa League,
Libertadores, ligas nacionales...). La Premier sigue usando update.py, que tiene más datos.

PARA AGREGAR UNA COMPETICIÓN NUEVA: suma una línea en LIGAS (abajo) y listo.
La página la muestra sola en el selector de arriba.

Fuentes públicas y gratuitas (sin claves):
  - API pública de ESPN: calendario, resultados, estadísticas por partido (corners, remates,
    al arco, faltas, tarjetas, goles por tiempo), cuotas (DraftKings), últimos 5 partidos de
    cada equipo en TODAS las competiciones, alineaciones y noticias.
  - ClubElo (api.clubelo.com): fuerza de cada club europeo según todos sus partidos, sirve
    para comparar equipos de ligas distintas.

Para no tardar: los partidos ya jugados se guardan en cache_<id>.json y cada hora solo se
piden los últimos días y los próximos; los detalles de cada partido se bajan en paralelo.
"""
import csv
import datetime as dt
import difflib
import io
import json
import math
import os
import re
import sys
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import update as U  # reutiliza el modelo de la Premier (Poisson, combinadas, etc.)

ROOT = U.ROOT

# ------------------------------------------------------------------ configuración
# espn: código de la competición en ESPN. Ejemplos para el futuro:
#   "uefa.europa" (Europa League), "uefa.europa.conf" (Conference), "conmebol.libertadores",
#   "esp.1" (LaLiga), "ita.1" (Serie A), "ger.1" (Bundesliga), "fra.1" (Ligue 1), "chi.1" (Chile)
# elo: True solo para clubes europeos (ClubElo no cubre Sudamérica).
# inicio: mes en que empieza la temporada (7 = julio; 1 para ligas que van de enero a diciembre).
LIGAS = [
    dict(id="champions", nombre="Champions League", corto="Champions", espn="uefa.champions",
         elo=True, inicio=7, tabla="Tabla de la fase liga"),
]

ESPN = "https://site.api.espn.com/apis/site/v2/sports/soccer/{}/"
ELO = "http://api.clubelo.com/{}"
DAYS_AHEAD = 10
ELO_WEIGHT = 0.65     # cuánto pesa ClubElo frente a lo jugado en la competición
HFA_ELO = 65          # ventaja de local en puntos Elo
MARKET_WEIGHT = U.MARKET_WEIGHT
SHRINK_MIN = U.SHRINK_MIN

RONDAS = {"knockout-round-playoffs": "Playoff", "round-of-32": "16avos", "round-of-16": "Octavos",
          "quarterfinals": "Cuartos de final", "semifinals": "Semifinal", "final": "Final"}

# ESPN -> ClubElo cuando el nombre no se parece lo suficiente
ELO_ALIAS = {
    "parissaintgermain": "Paris SG", "bayernmunich": "Bayern", "manchestercity": "Man City",
    "manchesterunited": "Man United", "internazionale": "Inter", "atleticomadrid": "Atletico",
    "borussiadortmund": "Dortmund", "bayerleverkusen": "Leverkusen", "eintrachtfrankfurt": "Frankfurt",
    "borussiamonchengladbach": "Gladbach", "vfbstuttgart": "Stuttgart", "psveindhoven": "PSV",
    "clubbrugge": "Brugge", "redbullsalzburg": "Salzburg", "rbsalzburg": "Salzburg",
    "feyenoordrotterdam": "Feyenoord", "slaviaprague": "Slavia Praha", "spartaprague": "Sparta Praha",
    "fccopenhagen": "FC Kobenhavn", "bodoglimt": "Bodoe/Glimt", "olympiacos": "Olympiakos",
    "athleticclub": "Bilbao", "athleticbilbao": "Bilbao", "realsociedad": "Sociedad", "realbetis": "Betis",
    "newcastleunited": "Newcastle", "tottenhamhotspur": "Tottenham", "westhamunited": "West Ham",
    "nottinghamforest": "Forest", "brightonhovealbion": "Brighton", "wolverhamptonwanderers": "Wolves",
    "shakhtardonetsk": "Shakhtar", "dinamozagreb": "Dinamo Zagreb", "redstarbelgrade": "Crvena Zvezda",
    "crvenazvezda": "Crvena Zvezda", "unionstgilloise": "St Gillis", "unionsaintgilloise": "St Gillis",
    "qarabagfk": "Karabakh Agdam", "qarabag": "Karabakh Agdam", "kairatalmaty": "Kairat",
    "aekathens": "AEK", "paokthessaloniki": "PAOK", "sportingcp": "Sporting", "fcporto": "Porto",
    "slbenfica": "Benfica", "asmonaco": "Monaco", "olympiquemarseille": "Marseille",
    "olympiquelyonnais": "Lyon", "ogcnice": "Nice", "staderennais": "Rennes", "rclens": "Lens",
    "lasklinz": "LASK", "sturmgraz": "Sturm Graz", "slovanbratislava": "Slovan Bratislava",
    "ferencvarosi": "Ferencvaros", "ferencvaros": "Ferencvaros", "youngboys": "Young Boys",
    "bscyoungboys": "Young Boys", "galatasaray": "Galatasaray", "fenerbahce": "Fenerbahce",
    "besiktas": "Besiktas", "acmilan": "Milan", "asroma": "Roma", "sslazio": "Lazio", "sscnapoli": "Napoli",
}
STOP = {"fc", "cf", "ac", "as", "sc", "fk", "sk", "cp", "sl", "afc", "ssc", "club", "de", "the", "calcio", "bk"}


def ascii_(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


def norm(s):
    return re.sub(r"[^a-z]", "", ascii_(s).lower())


def toks(s):
    return [t for t in re.findall(r"[a-z]+", ascii_(s).lower()) if t not in STOP]


def num(x):
    try:
        return float(str(x).replace("%", ""))
    except (TypeError, ValueError):
        return None


def ptime(s):
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    if re.match(r".*T\d\d:\d\d\+", s):  # ESPN a veces omite los segundos
        s = s.replace("+", ":00+", 1)
    return dt.datetime.fromisoformat(s)


def getj(url, name):
    try:
        return json.loads(U.get(url, name))
    except Exception as e:
        print("no disponible:", name, e)
        return None


# ------------------------------------------------------------------ ESPN
def american(o):
    v = num(o)
    if v is None or v == 0:
        return None
    return 100 / (v + 100) if v > 0 else -v / (-v + 100)


def parse_odds(comp):
    """Probabilidades 1X2 del mercado (sin margen) y línea de goles, si ESPN las trae."""
    for od in comp.get("odds") or []:
        if not isinstance(od, dict):
            continue
        pr = None
        ml = od.get("moneyline") or {}
        try:
            pick = lambda side: (ml.get(side) or {}).get("close", {}).get("odds") or (ml.get(side) or {}).get("open", {}).get("odds")
            pr = [american(pick("home")), american(pick("draw")), american(pick("away"))]
        except AttributeError:
            pr = None
        if not pr or None in pr:
            pr = [american((od.get("homeTeamOdds") or {}).get("moneyLine")),
                  american((od.get("drawOdds") or {}).get("moneyLine")),
                  american((od.get("awayTeamOdds") or {}).get("moneyLine"))]
        if None in pr:
            pr = None
        else:
            s = sum(pr)
            pr = [x / s for x in pr]
        ou = num(od.get("overUnder"))
        over = None
        tot = od.get("total") or {}
        try:
            o = american(((tot.get("over") or {}).get("close") or {}).get("odds"))
            u = american(((tot.get("under") or {}).get("close") or {}).get("odds"))
            if o and u:
                over = o / (o + u)
        except AttributeError:
            pass
        if pr or ou:
            return pr, ou, over
    return None, None, None


def first_num(s):
    m = re.match(r"\s*(\d+)", s or "")
    return int(m.group(1)) if m else None


def compact(ev, fases):
    """Deja solo lo que usamos de cada partido de ESPN."""
    comp = (ev.get("competitions") or [{}])[0]
    cs = comp.get("competitors") or []
    home = next((c for c in cs if c.get("homeAway") == "home"), None)
    away = next((c for c in cs if c.get("homeAway") == "away"), None)
    if not home or not away:
        return None, {}
    st = (ev.get("status") or comp.get("status") or {}).get("type") or {}
    state = "final" if st.get("completed") or st.get("state") == "post" else "en_juego" if st.get("state") == "in" else "pendiente"
    if st.get("name") in ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_ABANDONED"):
        state = "suspendido"
    slug = ((ev.get("season") or {}).get("slug") or "").lower()
    teams = {}
    for c in (home, away):
        t = c.get("team") or {}
        col = t.get("color") or ""
        teams[str(t.get("id"))] = dict(n=t.get("shortDisplayName") or t.get("displayName") or "?", full=t.get("displayName") or "",
                                       c=(t.get("abbreviation") or "")[:4], col=("#" + col) if re.fullmatch(r"[0-9a-fA-F]{6}", col) else None)
    h, a = str(home["team"]["id"]), str(away["team"]["id"])
    r = dict(id=str(ev.get("id")), f=ev.get("date") or comp.get("date"), h=h, a=a, estado=state, fase=slug,
             neutral=bool(comp.get("neutralSite")), hg=num(home.get("score")), ag=num(away.get("score")))
    if state != "final" and state != "en_juego":
        r["hg"] = r["ag"] = None
    if state == "final":
        stats = {}
        for key, nm in (("corners", "wonCorners"), ("remates", "totalShots"), ("al_arco", "shotsOnTarget"), ("faltas", "foulsCommitted")):
            x = next((num(s.get("displayValue")) for s in home.get("statistics") or [] if s.get("name") == nm), None)
            y = next((num(s.get("displayValue")) for s in away.get("statistics") or [] if s.get("name") == nm), None)
            if x is not None and y is not None and (x or y):
                stats[key] = [x, y]
        det = comp.get("details") or []
        if det:
            cards = [0, 0]
            g1 = [0, 0]
            for d in det:
                tid = str((d.get("team") or {}).get("id"))
                side = 0 if tid == h else 1 if tid == a else None
                if side is None:
                    continue
                if d.get("yellowCard") or d.get("redCard"):
                    cards[side] += 1
                if d.get("scoringPlay") and not d.get("shootout"):
                    mnt = first_num((d.get("clock") or {}).get("displayValue"))
                    if mnt is not None and mnt <= 45:
                        g1[side] += 1
            stats["tarjetas"] = cards
            stats["goles_1t"] = g1
        stats["goles"] = [r["hg"], r["ag"]]
        r["stats"] = stats
    else:
        pr, ou, over = parse_odds(comp)
        if pr:
            r["mercado"] = pr
        if ou:
            r["linea"] = [ou, over]
    fases.add(slug)
    return r, teams


def fetch_events(slug, start, end):
    """ESPN no acepta rangos de fechas: se pide mes por mes (dates=AAAAMM)."""
    evs = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        url = ESPN.format(slug) + f"scoreboard?dates={y}{m:02d}&limit=500"
        j = getj(url, f"sb_{slug}_{y}{m:02d}.json")
        if j is None:
            raise RuntimeError("ESPN no respondió")
        for ev in j.get("events") or []:
            d = ptime(ev.get("date"))
            if d and start <= d.date() <= end:
                evs.append(ev)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return evs


def summary(slug, eid):
    return getj(ESPN.format(slug) + f"summary?event={eid}", f"sum_{eid}.json") or {}


# ------------------------------------------------------------------ ClubElo
def load_elo(date, cache):
    """ClubElo una vez al día; si no responde rápido se usa el último guardado (hasta 10 días)."""
    old = cache.get("elo") or {}
    if old.get("fecha") == date.isoformat() and old.get("v"):
        return old["v"]
    for url in (ELO.format(date.isoformat()), ELO.replace("http://", "https://").format(date.isoformat())):
        try:
            if U.MOCK:
                txt = U.get(url, "elo.csv")
            else:
                req = urllib.request.Request(url, headers=U.UA)
                with urllib.request.urlopen(req, timeout=12) as r:
                    txt = r.read().decode("utf-8-sig", errors="replace")
            rows = list(csv.DictReader(io.StringIO(txt)))
            v = {r["Club"]: float(r["Elo"]) for r in rows if r.get("Club") and r.get("Elo")}
            if v:
                cache["elo"] = dict(fecha=date.isoformat(), v=v)
                return v
        except Exception as e:
            print("ClubElo no disponible:", url, e, flush=True)
    if old.get("v") and (date - dt.date.fromisoformat(old["fecha"])).days <= 10:
        print("usando ClubElo guardado del", old["fecha"])
        return old["v"]
    return {}


def match_elo(team, elo):
    if not elo:
        return None
    by_norm = {norm(k): k for k in elo}
    for nm in (team["full"], team["n"]):
        n = norm(nm)
        if n in ELO_ALIAS and ELO_ALIAS[n] in elo:
            return ELO_ALIAS[n]
        if n in by_norm:
            return by_norm[n]
    tk = toks(team["full"]) or toks(team["n"])
    if tk:
        j = "".join(tk)
        if j in by_norm:
            return by_norm[j]
        cands = [k for k in elo if all(t in norm(k) or norm(k) in t for t in tk[:1])]
        if len(cands) == 1:
            return cands[0]
    best = difflib.get_close_matches(norm(team["full"]), list(by_norm), n=1, cutoff=0.8)
    return by_norm[best[0]] if best else None


def sup_from_we(we, T):
    """Ventaja en goles que hace que P(gana)+P(empate)/2 sea igual a la expectativa Elo."""
    lo, hi = -T * 0.9, T * 0.9
    for _ in range(28):
        s = (lo + hi) / 2
        hh, dd, _a = U.outcome(U.score_grid((T + s) / 2, (T - s) / 2, n=9))
        if hh + dd / 2 < we:
            lo = s
        else:
            hi = s
    return (lo + hi) / 2


def total_from_line(line, p_over):
    """Total de goles que implica la línea de goles del mercado."""
    lo, hi = 0.8, 6.0
    for _ in range(30):
        T = (lo + hi) / 2
        po = 1 - sum(U.pois(T, k) for k in range(int(math.floor(line)) + 1))
        if po < p_over:
            lo = T
        else:
            hi = T
    return (lo + hi) / 2


# ------------------------------------------------------------------ una competición
def run(L, NOW):
    cid, slug = L["id"], L["espn"]
    sy = NOW.year if NOW.month >= L["inicio"] else NOW.year - 1
    season_start = dt.date(sy, L["inicio"], 1)
    cpath = os.path.join(ROOT, f"cache_{cid}.json")
    cache = U.load_json(cpath, {})
    if cache.get("temporada") != sy:
        cache = dict(temporada=sy, eventos={}, equipos={})
    ev_c, team_c = cache["eventos"], cache["equipos"]

    # Solo pedimos desde unos días antes del último partido guardado (ahorra tiempo)
    done_dates = [ptime(e["f"]).date() for e in ev_c.values() if e["estado"] == "final"]
    start = max(season_start, (max(done_dates) - dt.timedelta(days=4)) if done_dates else season_start)
    end = (NOW + dt.timedelta(days=DAYS_AHEAD)).date()
    fases = set()
    fresh = {}
    for ev in fetch_events(slug, start, end):
        r, tm = compact(ev, fases)
        if r:
            fresh[r["id"]] = r
            team_c.update(tm)
    for k in [k for k, e in ev_c.items() if e["estado"] != "final"]:
        ev_c.pop(k)  # los pendientes se reemplazan por lo recién bajado
    ev_c.update(fresh)
    print(f"{cid}: {len(fresh)} partidos bajados ({start} a {end}), {len(ev_c)} en total")

    evs = sorted(ev_c.values(), key=lambda e: e["f"])
    for e in evs:
        e["_k"] = ptime(e["f"])
    done = [e for e in evs if e["estado"] == "final" and e["hg"] is not None]
    teams = sorted(team_c)
    T = {t: team_c[t] for t in teams}

    # ---------- jornadas ----------
    lp = lambda e: not e.get("fase") or "league" in e["fase"] or "regular" in e["fase"]
    weeks = sorted({tuple(e["_k"].isocalendar()[:2]) for e in evs if lp(e)})

    def ronda(e):
        if lp(e):
            return f"Jornada {weeks.index(tuple(e['_k'].isocalendar()[:2])) + 1}"
        return RONDAS.get(e.get("fase"), (e.get("fase") or "").replace("-", " ").capitalize())

    # ---------- promedios ----------
    if done:
        n = len(done)
        avg_h = sum(e["hg"] for e in done) / n
        avg_a = sum(e["ag"] for e in done) / n
        avg_h, avg_a = (avg_h * n + 1.6 * 30) / (n + 30), (avg_a * n + 1.25 * 30) / (n + 30)
        base = [sum(e["hg"] > e["ag"] for e in done) / n, sum(e["hg"] == e["ag"] for e in done) / n,
                sum(e["hg"] < e["ag"] for e in done) / n]
        base = [(b * n + p * 40) / (n + 40) for b, p in zip(base, [0.45, 0.25, 0.30])]
    else:
        avg_h, avg_a, base = 1.6, 1.25, [0.45, 0.25, 0.30]
    m_avg = (avg_h + avg_a) / 2

    # ---------- fuerza en la competición (ajustada por rival) ----------
    def rows_until(limit):
        rows = []
        for e in done:
            if e["_k"] >= limit:
                break
            w = 0.5 ** ((NOW - e["_k"]).total_seconds() / 86400 / 120)
            rows.append((e["h"], e["a"], e["hg"], e["ag"], avg_h, avg_a, w))
            rows.append((e["a"], e["h"], e["ag"], e["hg"], avg_a, avg_h, w))
        return rows
    one = {t: 1.0 for t in teams}
    att, de = U.fit_ratings(rows_until(NOW + dt.timedelta(days=1)), teams, one, one, m_avg, 40) if teams else ({}, {})

    # ---------- ClubElo ----------
    elo = load_elo((NOW - dt.timedelta(days=1)).date(), cache) if L.get("elo") else {}
    elo_of = {}
    for t in teams:
        k = match_elo(T[t], elo)
        if k:
            elo_of[t] = elo[k]
        elif elo:
            print("sin Elo para", T[t]["full"])

    # ---------- estadísticas por equipo ----------
    STATS = ("corners", "remates", "al_arco", "faltas", "tarjetas", "goles_1t", "goles")
    srows = []
    for e in done:
        for s, v in (e.get("stats") or {}).items():
            if v[0] is None or v[1] is None:
                continue
            srows.append((s, e["h"], True, v[0], v[1]))
            srows.append((s, e["a"], False, v[1], v[0]))
    lg = {}
    for s in STATS:
        hv = [x for ss, t, home, x, y in srows if ss == s and home]
        av = [x for ss, t, home, x, y in srows if ss == s and not home]
        if len(hv) >= 8:
            lg[s] = (sum(hv) / len(hv), sum(av) / len(av))
    ratios = {}
    for s in lg:
        mh, ma = lg[s]
        m = (mh + ma) / 2
        out = {}
        for t in teams:
            rs = [(home, x, y) for ss, tt, home, x, y in srows if ss == s and tt == t]
            ef = sum(mh if home else ma for home, _, _ in rs)
            ea = sum(ma if home else mh for home, _, _ in rs)
            out[t] = ((sum(x for _, x, _ in rs) + 3 * m) / (ef + 3 * m) if m else 1,
                      (sum(y for _, _, y in rs) + 3 * m) / (ea + 3 * m) if m else 1)
        ratios[s] = out

    def exp_stat(s, h, a):
        if s not in ratios:
            return None
        mh, ma = lg[s]
        return mh * ratios[s][h][0] * ratios[s][a][1], ma * ratios[s][a][0] * ratios[s][h][1]

    fhs = 0.44
    if "goles_1t" in lg and "goles" in lg:
        fhs = sum(lg["goles_1t"]) / max(sum(lg["goles"]), 0.1)

    # ---------- tabla ----------
    tab = {t: dict(pj=0, g=0, e=0, p=0, gf=0, gc=0, forma=[], loc=[0, 0, 0], vis=[0, 0, 0]) for t in teams}
    for e in done:
        for t, gf, gc, home in ((e["h"], e["hg"], e["ag"], True), (e["a"], e["ag"], e["hg"], False)):
            s = tab[t]
            if lp(e):
                s["pj"] += 1; s["gf"] += gf; s["gc"] += gc
                s[{"W": "g", "D": "e", "L": "p"}["W" if gf > gc else "D" if gf == gc else "L"]] += 1
            r = "W" if gf > gc else "D" if gf == gc else "L"
            s["forma"].append(r)
            (s["loc"] if home else s["vis"])["WDL".index(r)] += 1
    gp = {t: sum(1 for e in done if t in (e["h"], e["a"])) for t in teams}

    # ---------- noticias ----------
    news = []
    nj = getj(ESPN.format(slug) + "news?limit=50", f"news_{slug}.json") or {}
    for art in nj.get("articles") or []:
        pd = ptime(art.get("published"))
        if pd and (NOW - pd).days <= 4:
            news.append(dict(t=(art.get("headline") or "") + " " + (art.get("description") or ""), titulo=art.get("headline") or "",
                             url=((art.get("links") or {}).get("web") or {}).get("href") or "", fecha=pd))

    def team_news(t):
        keys = {T[t]["n"], T[t]["full"]} - {""}
        res = []
        for it in news:
            if any(re.search(r"\b%s\b" % re.escape(k), it["t"]) for k in keys):
                res.append(dict(titulo=it["titulo"], url=it["url"] if it["url"].startswith("https://") else "",
                                hace_h=round((NOW - it["fecha"]).total_seconds() / 3600)))
        return res[:3]

    # ---------- partidos a mostrar ----------
    show = [e for e in evs if NOW - dt.timedelta(hours=30) <= e["_k"] <= NOW + dt.timedelta(days=DAYS_AHEAD) and e["estado"] != "suspendido"]
    with ThreadPoolExecutor(8) as ex:
        sums = dict(zip([e["id"] for e in show], ex.map(lambda e: summary(slug, e["id"]) if e["estado"] != "final" else {}, show)))

    hist_path = os.path.join(ROOT, f"history_{cid}.json")
    hist = U.load_json(hist_path, {})
    out = []
    for e in show:
        h, a, sm = e["h"], e["a"], sums.get(e["id"]) or {}

        # Últimos 5 en todas las competiciones (incluye su liga local)
        l5 = {}
        for blk in sm.get("lastFiveGames") or []:
            tid = str((blk.get("team") or {}).get("id"))
            gs = []
            for g in blk.get("events") or []:
                res = (g.get("gameResult") or "").upper()[:1]
                gd = ptime(g.get("gameDate"))
                if res in ("W", "D", "L", "G", "E", "P") and gd:
                    gs.append(dict(r={"G": "W", "E": "D", "P": "L"}.get(res, res), fecha=gd, score=g.get("score") or "",
                                   rival=((g.get("opponent") or {}).get("displayName") or (g.get("opponent") or {}).get("shortDisplayName") or ""),
                                   local=(g.get("atVs") or "vs") != "@", liga=g.get("leagueName") or g.get("leagueAbbreviation") or ""))
            gs = sorted([g for g in gs if g["fecha"] < e["_k"]], key=lambda g: g["fecha"])
            l5[tid] = gs[-5:]

        # Lesionados (si ESPN los publica) y alineaciones confirmadas
        inj = {h: [], a: []}
        for blk in sm.get("injuries") or []:
            tid = str((blk.get("team") or {}).get("id"))
            for it in blk.get("injuries") or []:
                ath = it.get("athlete") or {}
                stt = (it.get("status") or (it.get("type") or {}).get("description") or "").lower()
                det = it.get("details") or {}
                if tid in inj:
                    inj[tid].append(dict(n=ath.get("displayName") or ath.get("shortName") or "?",
                                         pos=(ath.get("position") or {}).get("displayName") or "",
                                         chance=0 if stt in ("out", "injured", "suspended", "suspension") or "out" in stt else 50,
                                         titular=False, news=U.tr(" ".join(str(x) for x in (det.get("type"), det.get("detail")) if x) or stt),
                                         hace_h=None))
        xi = {}
        for ro in sm.get("rosters") or []:
            tid = str((ro.get("team") or {}).get("id"))
            st = [p for p in ro.get("roster") or [] if p.get("starter")]
            if len(st) >= 11:
                xi[tid] = [(p.get("athlete") or {}).get("displayName") for p in st]

        # ---- goles esperados ----
        lh_r = avg_h * att.get(h, 1) * de.get(a, 1)
        la_r = avg_a * att.get(a, 1) * de.get(h, 1)
        if e["neutral"]:  # final en cancha neutral: sin ventaja de local
            lh_r, la_r = lh_r * (m_avg / avg_h), la_r * (m_avg / avg_a)
        Tm = 0.5 * (lh_r + la_r) + 0.5 * (avg_h + avg_a)
        line = e.get("linea")
        if line and line[0] and line[1]:
            Tm = 0.5 * Tm + 0.5 * total_from_line(line[0], line[1])
        lh, la = lh_r, la_r
        elo_txt = None
        if h in elo_of and a in elo_of:
            dr = elo_of[h] - elo_of[a] + (0 if e["neutral"] else HFA_ELO)
            we = 1 / (1 + 10 ** (-dr / 400))
            s_ = sup_from_we(we, Tm)
            lh = ELO_WEIGHT * (Tm + s_) / 2 + (1 - ELO_WEIGHT) * lh_r
            la = ELO_WEIGHT * (Tm - s_) / 2 + (1 - ELO_WEIGHT) * la_r
            elo_txt = (round(elo_of[h]), round(elo_of[a]))

        def rest(t):
            prev = [g["fecha"] for g in l5.get(t, [])] + [x["_k"] for x in done if t in (x["h"], x["a"]) and x["_k"] < e["_k"]]
            return (e["_k"] - max(prev)).days if prev else None
        rh, ra = rest(h), rest(a)
        if rh is not None and rh < 3: lh *= 0.97; la *= 1.02
        if ra is not None and ra < 3: la *= 0.97; lh *= 1.02
        lh, la = max(lh * U.GOAL_SCALE, 0.15), max(la * U.GOAL_SCALE, 0.15)

        grid = U.score_grid(lh, la)
        mH, mD, mA = U.outcome(grid)
        early = max(0, 4 - min(gp.get(h, 0), gp.get(a, 0))) / 4
        unc = early * (0.4 if elo_txt else 0.8)
        s = SHRINK_MIN + 0.12 * unc
        model = [(1 - s) * p + s * b for p, b in zip((mH, mD, mA), base)]
        mk = e.get("mercado")
        mw = MARKET_WEIGHT if elo_txt else max(MARKET_WEIGHT, 0.7)  # sin ClubElo el modelo sabe menos: pesa más el mercado
        final = U.calibrar([mw * m + (1 - mw) * x for m, x in zip(mk, model)] if mk else model)
        pH, pD, pA = final
        mx = max(final)
        gap = abs(model[final.index(mx)] - mk[final.index(mx)]) if mk else 0
        conf = "alta" if mx >= 0.6 and unc < 0.35 and gap < 0.12 else "media" if mx >= 0.45 else "baja"
        top = sorted(grid, key=lambda r: -r[2])[:3]

        # ---- primer tiempo ----
        sh_h = sh_a = fhs
        if "goles_1t" in ratios and "goles" in ratios:
            sh_h = max(0.3, min(0.6, fhs * ratios["goles_1t"][h][0] / ratios["goles"][h][0]))
            sh_a = max(0.3, min(0.6, fhs * ratios["goles_1t"][a][0] / ratios["goles"][a][0]))
        l1h, l1a = lh * sh_h, la * sh_a
        g1 = U.score_grid(l1h, l1a, rho=0, n=8)
        top1 = max(g1, key=lambda r: r[2])
        primer = dict(xg=[round(l1h, 2), round(l1a, 2)], gol=round(1 - math.exp(-(l1h + l1a)), 3),
                      mas15=round(sum(p for x, y, p in g1 if x + y >= 2), 3),
                      local_marca=round(1 - math.exp(-l1h), 3), visita_marca=round(1 - math.exp(-l1a), 3),
                      resultado=[round(v, 3) for v in U.outcome(g1)], marcador=list(top1[:2]))

        extra = {}
        c = exp_stat("corners", h, a)
        if c:
            c = (c[0] * U.CORNERS_SCALE * math.exp(U.CORNERS_DOM * (lh - la)), c[1] * U.CORNERS_SCALE * math.exp(-U.CORNERS_DOM * (lh - la)))
            tot = c[0] + c[1]
            extra["corners"] = dict(l=round(c[0], 1), v=round(c[1], 1), total=round(tot, 1),
                                    lineas={str(Lx): round(U.nb_over(tot, U.CORNERS_VAR, Lx), 3) for Lx in (7.5, 8.5, 9.5, 10.5, 11.5)})
        sh, st = exp_stat("remates", h, a), exp_stat("al_arco", h, a)
        if sh:
            extra["remates"] = dict(l=round(sh[0], 1), v=round(sh[1], 1))
        if st:
            extra["al_arco"] = dict(l=round(st[0], 1), v=round(st[1], 1))
        y = exp_stat("tarjetas", h, a)
        if y:
            kf = U.CARDS_SCALE * math.exp(-U.CARDS_CLOSE * abs(lh - la))
            y = (y[0] * kf, y[1] * kf)
            tot = y[0] + y[1]
            extra["tarjetas"] = dict(l=round(y[0], 1), v=round(y[1], 1), total=round(tot, 1), roja=None,
                                     lineas={str(Lx): round(U.nb_over(tot, U.CARDS_VAR, Lx), 3) for Lx in (2.5, 3.5, 4.5, 5.5)})
        fo = exp_stat("faltas", h, a)
        if fo:
            extra["faltas"] = dict(l=round(fo[0], 1), v=round(fo[1], 1))
        combos, singles = U.build_combos(grid, T[h]["n"], T[a]["n"], extra.get("corners", {}).get("total"),
                                         extra.get("tarjetas", {}).get("total"))

        # ---- claves ----
        claves = []
        if elo_txt:
            d_ = elo_txt[0] - elo_txt[1]
            if abs(d_) >= 40:
                fav = T[h]["n"] if d_ > 0 else T[a]["n"]
                claves.append(f"Por su nivel en todas sus competiciones (ClubElo), {fav} es el equipo más fuerte ({elo_txt[0]} vs {elo_txt[1]} puntos).")
            else:
                claves.append(f"Equipos de nivel parecido según ClubElo ({elo_txt[0]} vs {elo_txt[1]} puntos).")
        if mk and abs(model[0] - mk[0]) >= 0.1:
            claves.append(f"El modelo y el mercado no coinciden en {T[h]['n']} ({round(model[0]*100)}% vs {round(mk[0]*100)}%): más incertidumbre de lo normal.")
        for t, r_ in ((h, rh), (a, ra)):
            if r_ is not None and r_ < 3:
                claves.append(f"{T[t]['n']} jugó hace solo {r_} día(s): posible cansancio o rotaciones.")
        for t in (h, a):
            g5 = l5.get(t) or []
            if len(g5) >= 4:
                pts = sum(3 if g["r"] == "W" else 1 if g["r"] == "D" else 0 for g in g5)
                if pts >= 12 or pts <= 4:
                    claves.append(f"{T[t]['n']} suma {pts} de {3*len(g5)} puntos en sus últimos {len(g5)} partidos (todas las competiciones).")
        if xi.get(h) and xi.get(a):
            claves.append("Alineaciones confirmadas: ya se conocen los titulares.")
        if e["neutral"]:
            claves.append("Se juega en cancha neutral: sin ventaja de local.")

        def tinfo(t, local):
            s_ = tab[t]
            g5 = l5.get(t) or []
            lastg = g5[-1] if g5 else None
            ult = None
            if lastg:
                sc = [int(x) for x in re.findall(r"\d+", lastg["score"])[:2]] or [0, 0]
                gf, gc = (sc[0], sc[1]) if len(sc) == 2 else (0, 0)
                if lastg["r"] == "W" and gf < gc or lastg["r"] == "L" and gf > gc:
                    gf, gc = gc, gf
                ult = dict(rival=lastg["rival"], gf=gf, gc=gc, local=lastg["local"], r=lastg["r"], fecha=lastg["fecha"].isoformat(), liga=lastg["liga"])
            pj = max(gp.get(t, 0), 1)
            return dict(n=T[t]["n"], c=T[t]["c"], col=T[t]["col"],
                        forma="".join(g["r"] for g in g5) or "".join(s_["forma"][-5:]),
                        forma_todas=bool(g5), loc=s_["loc"], vis=s_["vis"], ultimo=ult, descanso=rest(t),
                        gf_pp=round(sum(x["hg"] if x["h"] == t else x["ag"] for x in done if t in (x["h"], x["a"])) / pj, 2),
                        gc_pp=round(sum(x["ag"] if x["h"] == t else x["hg"] for x in done if t in (x["h"], x["a"])) / pj, 2),
                        xg_pp=None, xga_pp=None, elo=round(elo_of[t]) if t in elo_of else None,
                        xi=xi.get(t))

        h2h = []
        for x in done:
            if {x["h"], x["a"]} == {h, a}:
                h2h.append(dict(fecha=x["_k"].date().isoformat(), l=T[x["h"]]["n"], v=T[x["a"]]["n"], g=[int(x["hg"]), int(x["ag"])]))

        fid = e["id"]
        rec = dict(id=fid, f=e["_k"].isoformat(), fecha=None, ronda=ronda(e), estado=e["estado"],
                   l=tinfo(h, True), v=tinfo(a, False), pH=round(pH, 3), pD=round(pD, 3), pA=round(pA, 3),
                   modelo=[round(v, 3) for v in model], mercado=[round(v, 3) for v in mk] if mk else None,
                   over=round(sum(p for x, y, p in grid if x + y > 2), 3), btts=round(sum(p for x, y, p in grid if x and y), 3),
                   xg=[round(lh, 2), round(la, 2)], marcadores=[[x, y, round(p, 3)] for x, y, p in top],
                   confianza=conf, cautela=round(s, 2), claves=claves,
                   bajas_l=inj[h] if sm.get("injuries") is not None else None,
                   bajas_v=inj[a] if sm.get("injuries") is not None else None,
                   ultima_hora=[], noticias=team_news(h) + team_news(a), combinadas=combos, _singles=singles,
                   completo=dict(primer_tiempo=primer, h2h=sorted(h2h, key=lambda g: g["fecha"], reverse=True)[:6],
                                 mas15=round(sum(p for x, y, p in grid if x + y > 1), 3),
                                 mas35=round(sum(p for x, y, p in grid if x + y > 3), 3),
                                 valla_l=round(U.pois(la, 0), 3), valla_v=round(U.pois(lh, 0), 3), **extra),
                   score=[None if e["hg"] is None else int(e["hg"]), None if e["ag"] is None else int(e["ag"])])
        if e["estado"] == "pendiente":
            hist[fid] = dict(f=rec["f"], l=T[h]["n"], v=T[a]["n"], h=h, a=a, pH=rec["pH"], pD=rec["pD"], pA=rec["pA"],
                             marcador=list(top[0][:2]), comb=combos)
        elif fid in hist:
            rec.update(pH=hist[fid]["pH"], pD=hist[fid]["pD"], pA=hist[fid]["pA"])
            if hist[fid].get("comb"):
                rec["combinadas"] = hist[fid]["comb"]
        else:
            rec["sin_previo"] = True  # no había pronóstico guardado antes del partido: no se califica
        out.append(rec)

    del_dia = combinada_dia(out)

    # ---------- aciertos ----------
    fin = {e["id"]: e for e in done}
    comb_stats = {t[0]: [0, 0] for t in U.TIERS}
    for fid, v in hist.items():
        e = fin.get(fid)
        if not e:
            continue
        v["res"] = [int(e["hg"]), int(e["ag"])]
        stt = e.get("stats") or {}
        cor = sum(stt["corners"]) if "corners" in stt else None
        car = sum(stt["tarjetas"]) if "tarjetas" in stt else None
        for tier, cb in (v.get("comb") or {}).items():
            hits_ = [U.leg_hit(l, v["res"][0], v["res"][1], cor, car) for l in cb["patas"]]
            if None in hits_:
                continue
            cb["ok"] = all(hits_)
            comb_stats.setdefault(tier, [0, 0])
            comb_stats[tier][0] += cb["ok"]; comb_stats[tier][1] += 1
    graded = sorted([v for v in hist.values() if v.get("res")], key=lambda v: v["f"], reverse=True)
    hits = exact = 0
    brier = 0.0
    for v in graded:
        hg, ag = v["res"]
        o = 0 if hg > ag else 1 if hg == ag else 2
        ps = [v["pH"], v["pD"], v["pA"]]
        hits += ps.index(max(ps)) == o
        exact += list(v.get("marcador", [])) == [hg, ag]
        brier += sum((p - (i == o)) ** 2 for i, p in enumerate(ps))
    rend = dict(n=len(graded), aciertos=hits, exactos=exact, combinadas={k: dict(ok=x, n=y) for k, (x, y) in comb_stats.items()},
                brier=round(brier / len(graded), 3) if graded else None, ultimos=graded[:12])

    lp_teams = [t for t in teams if tab[t]["pj"]]
    standings = sorted(lp_teams, key=lambda t: (-(3 * tab[t]["g"] + tab[t]["e"]), -(tab[t]["gf"] - tab[t]["gc"]), -tab[t]["gf"]))
    data = dict(
        competicion=dict(id=cid, nombre=L["nombre"], corto=L["corto"]), actualizado=NOW.isoformat(),
        tabla_titulo=L.get("tabla", "Tabla"),
        tabla=[dict(n=T[t]["n"], pj=tab[t]["pj"], g=tab[t]["g"], e=tab[t]["e"], p=tab[t]["p"], gf=tab[t]["gf"],
                    gc=tab[t]["gc"], pts=3 * tab[t]["g"] + tab[t]["e"], forma="".join(tab[t]["forma"][-5:])) for t in standings],
        partidos=out, rendimiento=rend, prueba={}, combinada_dia=del_dia,
        liga=dict(prom_local=round(avg_h, 2), prom_visita=round(avg_a, 2), base=[round(b, 3) for b in base],
                  partidos=len(done), con_elo=len(elo_of), equipos=len(teams)),
        metodo=[
            "<b>Fuerza de cada equipo.</b> Se mezcla su nivel en todas sus competiciones (ClubElo, que permite comparar clubes de ligas distintas) con lo que ha hecho en esta competición, ajustado por la fuerza de cada rival.",
            "<b>Momento.</b> Últimos 5 partidos en todas las competiciones, incluida su liga, y días de descanso (si jugó hace menos de 3 días baja un poco).",
            "<b>Mercado.</b> Cuando hay cuotas publicadas, el resultado mezcla mitad modelo y mitad mercado (70% mercado si ClubElo no respondió), sin el margen de las casas. La línea de goles del mercado también ajusta cuántos goles se esperan.",
            "<b>Corners, remates y tarjetas.</b> Lo que hace cada equipo y lo que le hacen sus rivales en esta competición. Con pocos partidos jugados, se acercan al promedio.",
            "<b>Combinadas.</b> Igual que en la Premier: se prueban miles de combinaciones por partido y se elige la que tiene más patas manteniendo la probabilidad sobre el mínimo de cada nivel.",
            "<b>Cautela.</b> Todo se mezcla con los promedios de la competición. Los lesionados se muestran cuando ESPN los publica, pero no se descuentan como en la Premier porque no hay datos de minutos por jugador.",
            f"<span style=\"font-size:13px\">Datos: ESPN y ClubElo. Se actualiza cada hora. Es un análisis estadístico, no una apuesta segura.</span>",
        ],
    )
    for e in evs:
        e.pop("_k", None)
    with open(os.path.join(ROOT, f"data_{cid}.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, default=str)
    with open(hist_path, "w", encoding="utf-8") as fh:
        json.dump(hist, fh, ensure_ascii=False, indent=1, sort_keys=True)
    with open(cpath, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    print(f"OK {cid}: {len(out)} partidos, {len(elo_of)}/{len(teams)} equipos con Elo, {len(graded)} pronósticos evaluados")


def combinada_dia(out):
    """Una pata por partido, entre partidos del mismo día en Chile (igual que la Premier)."""
    try:
        from zoneinfo import ZoneInfo
        TZ = ZoneInfo("America/Santiago")
    except Exception:
        TZ = dt.timezone(dt.timedelta(hours=-3))
    dias = {}
    for rec in out:
        if rec["estado"] != "pendiente":
            continue
        cand = [l for l in rec["_singles"] if 0.70 <= l[3] <= 0.90]
        if cand:
            b = max(cand, key=lambda l: l[3])
            k = ptime(rec["f"]).astimezone(TZ).date().isoformat()
            dias.setdefault(k, []).append(dict(partido=f'{rec["l"]["n"]} - {rec["v"]["n"]}', id=rec["id"],
                                               tipo=b[0], cod=b[1], txt=b[2], p=round(b[3], 3)))
    res = {}
    for k, legs in dias.items():
        legs.sort(key=lambda l: -l["p"])
        day = {}
        for nm, thr, mx in (("segura", 0.60, 3), ("arriesgada", 0.30, 5)):
            sel, p = [], 1.0
            for l in legs:
                if len(sel) >= mx or p * l["p"] < thr:
                    break
                sel.append(l); p *= l["p"]
            if len(sel) >= 2:
                day[nm] = dict(p=round(p, 3), cuota=round(1 / p, 2), patas=sel)
        if "arriesgada" in day and "segura" in day and len(day["arriesgada"]["patas"]) == len(day["segura"]["patas"]):
            day.pop("arriesgada")
        if day:
            res[k] = day
    for rec in out:
        rec.pop("_singles", None)
    return res


def main():
    NOW = U.now_utc()
    comps = [dict(id="premier", nombre="Premier League", corto="Premier", archivo="data.json")]
    fallos = 0
    for L in LIGAS:
        try:
            run(L, NOW)
        except Exception as e:  # una competición que falla no bota a las demás
            fallos += 1
            print(f"ERROR en {L['id']}:", repr(e))
        if os.path.exists(os.path.join(ROOT, f"data_{L['id']}.json")):
            comps.append(dict(id=L["id"], nombre=L["nombre"], corto=L["corto"], archivo=f"data_{L['id']}.json"))
    with open(os.path.join(ROOT, "competiciones.json"), "w", encoding="utf-8") as fh:
        json.dump(comps, fh, ensure_ascii=False, indent=1)
    if fallos == len(LIGAS):
        sys.exit(1)


if __name__ == "__main__":
    main()
