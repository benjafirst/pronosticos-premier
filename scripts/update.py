#!/usr/bin/env python3
"""Actualiza los pronósticos de la Premier League.

Fuentes públicas y gratuitas (sin claves):
  - API del Fantasy Premier League: partidos, resultados, estado de cada jugador
    (lesión, % de jugar, noticia con su hora), xG y xA de cada jugador, atajadas.
  - football-data.co.uk: estadísticas por partido (remates, al arco, corners, faltas,
    tarjetas, goles del primer tiempo) y probabilidades del mercado (cuotas promedio).
  - RSS de BBC Sport: noticias recientes.

Escribe data.json (lo que muestra la página) e history.json (pronósticos guardados
antes de cada partido, para medir los aciertos).
"""
import csv
import datetime as dt
import io
import json
import math
import os
import re
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MOCK = os.environ.get("MOCK_DIR")  # solo para pruebas sin internet
UA = {"User-Agent": "Mozilla/5.0 (pronosticos-premier; GitHub Actions)"}

FPL_BOOT = "https://fantasy.premierleague.com/api/bootstrap-static/"
FPL_FIX = "https://fantasy.premierleague.com/api/fixtures/"
FD_SEASON = "https://www.football-data.co.uk/mmz4281/{}/E0.csv"
FD_FIXT = "https://www.football-data.co.uk/fixtures.csv"
RSS = ["https://feeds.bbci.co.uk/sport/football/premier-league/rss.xml"]

# Ajustes del modelo
HALF_LIFE_DAYS = 60   # un partido de hace 60 días pesa la mitad que uno de hoy
PRIOR_GAMES = 4       # cuánto se acercan los equipos al promedio con pocos partidos
RHO = -0.05           # corrección de marcadores bajos (Dixon-Coles)
SHRINK_MIN = 0.15     # cautela: mezcla mínima con los promedios de la liga
XG_WEIGHT = 0.5       # peso del xG (calidad de ocasiones) frente a los goles reales
MARKET_WEIGHT = 0.5   # peso de las probabilidades del mercado cuando existen
DAYS_AHEAD = 10
GOAL_SCALE = 1.0      # ajuste general de goles esperados
CORNERS_VAR, CORNERS_SCALE = 1.3, 1.0   # dispersión y escala de corners
CARDS_VAR, CARDS_SCALE = 1.4, 1.0       # dispersión y escala de tarjetas
DRAW_FACTOR, TEMP = 1.0, 1.0            # calibración final del 1X2
CORNERS_DOM = 0.0       # el favorito saca más corners (aprendido)
CARDS_REF, CARDS_CLOSE = 0.0, 0.0       # efecto del árbitro y de partido parejo en tarjetas
ARBITROS = {}           # tarjetas de cada árbitro vs el promedio
ESPN_EPL = "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/"

# Valores aprendidos por scripts/entrenar.py con las últimas temporadas (si existen)
PARAMS = {}
try:
    with open(os.path.join(ROOT, "modelo_params.json"), encoding="utf-8") as _f:
        PARAMS = json.load(_f)
    HALF_LIFE_DAYS = PARAMS.get("half_life", HALF_LIFE_DAYS)
    PRIOR_GAMES = PARAMS.get("prior_games", PRIOR_GAMES)
    RHO = PARAMS.get("rho", RHO)
    SHRINK_MIN = PARAMS.get("shrink_min", SHRINK_MIN)
    MARKET_WEIGHT = PARAMS.get("market_weight", MARKET_WEIGHT)
    GOAL_SCALE = PARAMS.get("goal_scale", GOAL_SCALE)
    DRAW_FACTOR = PARAMS.get("draw_factor", DRAW_FACTOR)
    TEMP = PARAMS.get("temp", TEMP)
    if PARAMS.get("corners"):
        CORNERS_VAR, CORNERS_SCALE = PARAMS["corners"]["dispersion"], PARAMS["corners"]["escala"]
        CORNERS_DOM = PARAMS["corners"].get("dominio", 0.0)
    if PARAMS.get("tarjetas"):
        CARDS_VAR, CARDS_SCALE = PARAMS["tarjetas"]["dispersion"], PARAMS["tarjetas"]["escala"]
        CARDS_REF, CARDS_CLOSE = PARAMS["tarjetas"].get("arbitro", 0.0), PARAMS["tarjetas"].get("parejo", 0.0)
        ARBITROS = PARAMS["tarjetas"].get("arbitros") or {}
except Exception:
    PARAMS = {}

NICE = {
    "Man City": "Manchester City", "Man Utd": "Manchester United", "Spurs": "Tottenham",
    "Nott'm Forest": "Nottingham Forest", "Newcastle": "Newcastle", "Wolves": "Wolverhampton",
    "Brighton": "Brighton", "West Ham": "West Ham", "Leeds": "Leeds United",
    "Ipswich": "Ipswich Town", "Coventry": "Coventry City", "Hull": "Hull City",
    "Sheffield Utd": "Sheffield United", "Leicester": "Leicester City", "Luton": "Luton Town",
}
ALIASES = {
    "Man City": ["Man City", "Manchester City"], "Man Utd": ["Man Utd", "Manchester United", "Man United"],
    "Spurs": ["Spurs", "Tottenham"], "Nott'm Forest": ["Nottingham Forest", "Forest"],
    "Wolves": ["Wolves", "Wolverhampton"], "Brighton": ["Brighton"], "Newcastle": ["Newcastle"],
}
FD_NAMES = {"manunited": "Man Utd", "tottenham": "Spurs", "nottmforest": "Nott'm Forest",
            "nottinghamforest": "Nott'm Forest", "sheffieldunited": "Sheffield Utd", "wolverhampton": "Wolves"}
POS = {1: "Arquero", 2: "Defensa", 3: "Volante", 4: "Delantero"}

TR = [
    (r"Expected back (\d{1,2}) (\w{3})", r"Vuelve aprox. el \1 \2"),
    (r"Suspended until (\d{1,2}) (\w{3})", r"Suspendido hasta el \1 \2"),
    (r"Suspended for (\w+) matches?", r"Suspendido por \1 partido(s)"),
    (r"(\d+)% chance of playing", r"\1% de probabilidad de jugar"),
    (r"\b(Hamstring|Knee|Ankle|Thigh|Calf|Groin|Foot|Hip|Shoulder|Back|Achilles|Muscle|Head|Hand|Wrist|Neck|Toe|Heel|Elbow) injury", r"Lesión (\1)"),
    (r"Unknown return date", "sin fecha de regreso"), (r"Hamstring", "isquiotibial"),
    (r"Knee", "rodilla"), (r"Ankle", "tobillo"), (r"Thigh", "muslo"), (r"Calf", "pantorrilla"),
    (r"Groin", "ingle"), (r"Foot", "pie"), (r"Hip", "cadera"), (r"Shoulder", "hombro"),
    (r"\bBack\b", "espalda"), (r"Achilles", "tendón de Aquiles"), (r"Head", "cabeza"), (r"Hand", "mano"),
    (r"Wrist", "muñeca"), (r"Neck", "cuello"), (r"Toe", "dedo del pie"), (r"Heel", "talón"), (r"Elbow", "codo"),
    (r"Illness", "Enfermedad"), (r"Knock", "Golpe"), (r"Muscle", "muscular"),
    (r"Lack of match fitness", "Falta de ritmo"), (r"injury", "lesión"), (r"Injury", "Lesión"),
    (r"Has joined .*", "Dejó el club"), (r"Personal reasons", "Motivos personales"),
]
MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
MES = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sept", "oct", "nov", "dic"]


# ------------------------------------------------------------------ utilidades
def get(url, name):
    if MOCK:
        p = os.path.join(MOCK, name)
        if not os.path.exists(p):
            raise FileNotFoundError(name)
        with open(p, encoding="utf-8") as f:
            return f.read()
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode("utf-8-sig", errors="replace")
        except Exception as e:  # reintenta
            last = e
            time.sleep(5 * (i + 1))
    raise last


def ptime(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def now_utc():
    if os.environ.get("NOW"):
        return ptime(os.environ["NOW"])
    return dt.datetime.now(dt.timezone.utc)


def tr(text):
    for a, b in TR:
        text = re.sub(a, b, text)
    for en, i in MONTHS.items():
        text = re.sub(r"\b%s\b" % en, MES[i], text)
    return text


def back_date(news, ref):
    m = re.search(r"(?:Expected back|Suspended until) (\d{1,2}) (\w{3})", news or "")
    if not m or m.group(2) not in MONTHS:
        return None
    d = dt.date(ref.year, MONTHS[m.group(2)], int(m.group(1)))
    if d < ref.date() - dt.timedelta(days=60):
        d = d.replace(year=d.year + 1)
    return d


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def pois(l, k):
    return math.exp(-l) * l ** k / math.factorial(k)


def nb_over(mean, var_ratio, line):
    """P(conteo > line) con binomial negativa (corners y tarjetas varían más que Poisson)."""
    if mean <= 0:
        return 0.0
    var = mean * var_ratio
    r = mean * mean / (var - mean)
    p = r / (r + mean)
    cdf = 0.0
    for k in range(int(math.floor(line)) + 1):
        cdf += math.exp(math.lgamma(k + r) - math.lgamma(r) - math.lgamma(k + 1) + r * math.log(p) + k * math.log(1 - p))
    return max(0.0, 1 - cdf)


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def norm(s):
    return re.sub(r"[^a-z]", "", (s or "").lower())


def ref_key(nm):
    """'Michael Oliver' y 'M Oliver' -> 'm oliver' para comparar nombres de árbitros."""
    w = re.findall(r"[a-z]+", unicodedata.normalize("NFKD", nm or "").encode("ascii", "ignore").decode().lower())
    return f"{w[0][0]} {w[-1]}" if len(w) >= 2 else ""


def ref_factor(nm):
    if not nm or not ARBITROS:
        return None
    k = ref_key(nm)
    for r, x in ARBITROS.items():
        if ref_key(r) == k:
            return x
    return None


def espn_referees(upcoming, team_id):
    """Árbitro designado de cada partido, si ESPN ya lo publicó (suele salir 2-3 días antes)."""
    out = {}
    try:
        months = sorted({f["_k"].strftime("%Y%m") for f in upcoming})
        evs = []
        for mth in months:
            evs += json.loads(get(ESPN_EPL + f"scoreboard?dates={mth}&limit=500", f"espn_epl_{mth}.json")).get("events") or []
        want = {(f["team_h"], f["team_a"]): f["id"] for f in upcoming}
        for ev in evs:
            cs = (ev.get("competitions") or [{}])[0].get("competitors") or []
            hh = next((c for c in cs if c.get("homeAway") == "home"), None)
            aa = next((c for c in cs if c.get("homeAway") == "away"), None)
            if not hh or not aa:
                continue
            key = (team_id(hh["team"].get("displayName", "")), team_id(aa["team"].get("displayName", "")))
            if key not in want:
                continue
            sm = json.loads(get(ESPN_EPL + f"summary?event={ev['id']}", f"espn_sum_{ev['id']}.json"))
            offs = (sm.get("gameInfo") or {}).get("officials") or []
            ref = next((o for o in offs if "referee" in str((o.get("position") or {}).get("name", "")).lower()
                        and "assistant" not in str((o.get("position") or {}).get("name", "")).lower()), offs[0] if offs else None)
            if ref:
                out[want[key]] = ref.get("displayName") or ref.get("fullName") or ""
    except Exception as e:
        print("árbitros no disponibles:", e)
    return out


def calibrar(p):
    """Ajuste final aprendido en el entrenamiento (empates y exceso de confianza)."""
    p = [p[0], p[1] * DRAW_FACTOR, p[2]]
    p = [max(x, 1e-9) ** (1 / TEMP) for x in p]
    s = sum(p)
    return [x / s for x in p]


def score_grid(lh, la, rho=RHO, n=11):
    grid, tot = [], 0.0
    for x in range(n):
        for y in range(n):
            p = pois(lh, x) * pois(la, y)
            if x == 0 and y == 0: p *= 1 - lh * la * rho
            elif x == 0 and y == 1: p *= 1 + lh * rho
            elif x == 1 and y == 0: p *= 1 + la * rho
            elif x == 1 and y == 1: p *= 1 - rho
            grid.append((x, y, p)); tot += p
    return [(x, y, p / tot) for x, y, p in grid]


def outcome(grid):
    h = sum(p for x, y, p in grid if x > y)
    d = sum(p for x, y, p in grid if x == y)
    return h, d, 1 - h - d


def fit_ratings(rows, teams, prior_att, prior_def, m_avg, iters=30):
    """Ataque y defensa ajustados por la fuerza del rival (rows ya traen su peso)."""
    by = {t: [] for t in teams}
    for r in rows:
        by[r[0]].append(r)
    att, de = dict(prior_att), dict(prior_def)
    for _ in range(iters):
        na, nd = {}, {}
        for t in teams:
            rs = by[t]
            na[t] = (sum(r[6] * r[2] for r in rs) + PRIOR_GAMES * prior_att[t] * m_avg) / \
                    (sum(r[6] * r[4] * de[r[1]] for r in rs) + PRIOR_GAMES * m_avg)
            nd[t] = (sum(r[6] * r[3] for r in rs) + PRIOR_GAMES * prior_def[t] * m_avg) / \
                    (sum(r[6] * r[5] * att[r[1]] for r in rs) + PRIOR_GAMES * m_avg)
        ga = math.exp(sum(math.log(v) for v in na.values()) / len(na))
        gd = math.exp(sum(math.log(v) for v in nd.values()) / len(nd))
        att = {t: v / ga for t, v in na.items()}
        de = {t: v / gd for t, v in nd.items()}
    return att, de


def market_probs(row):
    for pre in ("Avg", "B365", "PS", "Max"):
        o = [num(row.get(pre + s)) for s in ("H", "D", "A")]
        if all(o) and all(x > 1 for x in o):
            inv = [1 / x for x in o]
            s = sum(inv)
            return [v / s for v in inv]
    return None


def fmt(L):
    return str(L).replace(".", ",")


TIERS = [("segura", 0.65, 3), ("media", 0.45, 4), ("arriesgada", 0.25, 5)]


def build_combos(grid, hname, aname, corners_tot, cards_tot):
    """Combinadas de un partido. Las patas de goles y resultado se calculan juntas con la
    grilla de marcadores (están relacionadas); corners y tarjetas se suman como independientes."""
    res_o = [("1", f"Gana {hname}", lambda x, y: x > y), ("X", "Empate", lambda x, y: x == y),
             ("2", f"Gana {aname}", lambda x, y: x < y), ("1X", f"{hname} gana o empata", lambda x, y: x >= y),
             ("X2", f"{aname} gana o empata", lambda x, y: x <= y), ("12", "No hay empate", lambda x, y: x != y)]
    gol_o = [(f"+{L}", f"Más de {fmt(L)} goles", (lambda L: lambda x, y: x + y > L)(L)) for L in (1.5, 2.5, 3.5)] + \
            [(f"-{L}", f"Menos de {fmt(L)} goles", (lambda L: lambda x, y: x + y < L)(L)) for L in (1.5, 2.5, 3.5)]
    bt_o = [("BTTS", "Ambos marcan", lambda x, y: x > 0 and y > 0), ("NOBTTS", "No marcan los dos", lambda x, y: x == 0 or y == 0)]

    def single(fn):
        return sum(p for x, y, p in grid if fn(x, y))

    legs_g = []  # (tipo, cod, texto, prob individual, función)
    for t, opts in (("res", res_o), ("goles", gol_o), ("btts", bt_o)):
        for cod, txt, fn in opts:
            legs_g.append((t, cod, txt, single(fn), fn))
    side = {"corners": [], "tarjetas": []}
    if corners_tot:
        for L in (7.5, 8.5, 9.5, 10.5, 11.5):
            po = nb_over(corners_tot, CORNERS_VAR, L)
            side["corners"] += [("corners", f"+{L}", f"Más de {fmt(L)} corners", po), ("corners", f"-{L}", f"Menos de {fmt(L)} corners", 1 - po)]
    if cards_tot:
        for L in (2.5, 3.5, 4.5, 5.5):
            po = nb_over(cards_tot, CARDS_VAR, L)
            side["tarjetas"] += [("tarjetas", f"+{L}", f"Más de {fmt(L)} tarjetas", po), ("tarjetas", f"-{L}", f"Menos de {fmt(L)} tarjetas", 1 - po)]

    ok = lambda p: 0.55 <= p <= 0.95  # sin patas casi seguras (no aportan) ni flojas
    gsets = {"res": [None] + [l for l in legs_g if l[0] == "res" and ok(l[3])],
             "goles": [None] + [l for l in legs_g if l[0] == "goles" and ok(l[3])],
             "btts": [None] + [l for l in legs_g if l[0] == "btts" and ok(l[3])]}
    cs = [None] + [l for l in side["corners"] if ok(l[3])]
    ks = [None] + [l for l in side["tarjetas"] if ok(l[3])]
    cands = []
    for r in gsets["res"]:
        for g in gsets["goles"]:
            for b in gsets["btts"]:
                fs = [l[4] for l in (r, g, b) if l]
                pg = sum(p for x, y, p in grid if all(fn(x, y) for fn in fs)) if fs else 1.0
                if pg < 0.3:
                    continue
                for c in cs:
                    for k in ks:
                        legs = [l for l in (r, g, b, c, k) if l]
                        if len(legs) < 2:
                            continue
                        p = pg * (c[3] if c else 1) * (k[3] if k else 1)
                        cands.append((p, legs))
    out = {}
    for name, thr, mx in TIERS:
        best = None
        for p, legs in cands:
            if p < thr or len(legs) > mx:
                continue
            score = sum(-math.log(l[3]) for l in legs)
            if not best or score > best[0] + 1e-9 or (abs(score - best[0]) < 1e-9 and p > best[1]):
                best = (score, p, legs)
        if best:
            out[name] = dict(p=round(best[1], 3), cuota=round(1 / best[1], 2),
                             patas=[dict(tipo=l[0], cod=l[1], txt=l[2], p=round(l[3], 3)) for l in best[2]])
    singles = [l[:4] for l in legs_g] + side["corners"] + side["tarjetas"]
    return out, singles


def leg_hit(leg, hg, ag, corners=None, cards=None):
    t, c = leg["tipo"], leg["cod"]
    if t == "res":
        return {"1": hg > ag, "X": hg == ag, "2": hg < ag, "1X": hg >= ag, "X2": hg <= ag, "12": hg != ag}[c]
    if t == "btts":
        return (hg > 0 and ag > 0) == (c == "BTTS")
    val = {"goles": hg + ag, "corners": corners, "tarjetas": cards}[t]
    if val is None:
        return None
    L = float(c[1:])
    return val > L if c[0] == "+" else val < L


def main():
    NOW = now_utc()
    boot = json.loads(get(FPL_BOOT, "bootstrap.json"))
    fixtures = json.loads(get(FPL_FIX, "fixtures.json"))
    teams = {t["id"]: t for t in boot["teams"]}
    name = {i: NICE.get(t["name"], t["name"]) for i, t in teams.items()}
    events = boot.get("events", [])
    nxt = next((e["id"] for e in events if e.get("is_next")), None)
    cur = next((e for e in events if e.get("is_current")), None)
    chance_upto = cur["id"] if cur and not cur.get("finished") else nxt
    if chance_upto is None:
        chance_upto = nxt or 0

    for f in fixtures:
        f["_k"] = ptime(f.get("kickoff_time"))
    done = [f for f in fixtures if f["_k"] and f.get("team_h_score") is not None and (f.get("finished") or f.get("finished_provisional"))]
    done.sort(key=lambda f: f["_k"])

    # ---------- Nombres de football-data -> equipo FPL ----------
    lookup = {}
    for i, t in teams.items():
        for k in (t["name"], name[i], t.get("short_name", "")):
            lookup[norm(k)] = i

    def team_id(fd_name):
        n = norm(fd_name)
        if n in FD_NAMES:
            n = norm(FD_NAMES[n])
        if n in lookup:
            return lookup[n]
        for k, i in lookup.items():
            if len(k) > 3 and (n.startswith(k) or k.startswith(n)):
                return i
        return None

    # ---------- football-data: estadísticas por partido ----------
    sy = NOW.year if NOW.month >= 7 else NOW.year - 1
    code = lambda y: f"{y % 100:02d}{(y + 1) % 100:02d}"

    def read_fd(url, nm):
        try:
            rows = list(csv.DictReader(io.StringIO(get(url, nm))))
            return [r for r in rows if r.get("HomeTeam") and r.get("FTHG") not in (None, "")]
        except Exception as e:
            print("football-data no disponible:", nm, e)
            return []

    fd_cur = read_fd(FD_SEASON.format(code(sy)), "fd_cur.csv")
    fd_prev = []
    for k in (1, 2, 3):
        fd_prev += read_fd(FD_SEASON.format(code(sy - k)), f"fd_prev{k}.csv")
    try:
        fd_fix = [r for r in csv.DictReader(io.StringIO(get(FD_FIXT, "fd_fix.csv"))) if r.get("Div") == "E0"]
    except Exception as e:
        print("fixtures de football-data no disponible:", e)
        fd_fix = []

    def fd_date(r):
        try:
            d = r["Date"].strip()
            return dt.datetime.strptime(d, "%d/%m/%Y" if len(d.split("/")[-1]) == 4 else "%d/%m/%y").date()
        except Exception:
            return None

    STATS = {"corners": ("HC", "AC"), "remates": ("HS", "AS"), "al_arco": ("HST", "AST"),
             "faltas": ("HF", "AF"), "amarillas": ("HY", "AY"), "rojas": ("HR", "AR"),
             "goles_1t": ("HTHG", "HTAG"), "goles": ("FTHG", "FTAG")}
    srows = []  # (equipo, rival, local?, {stat: (a favor, en contra)})
    for r in fd_cur:
        h, a = team_id(r["HomeTeam"]), team_id(r["AwayTeam"])
        if not h or not a:
            print("sin equipo para", r["HomeTeam"], r["AwayTeam"])
            continue
        vals = {}
        for s, (ch, ca) in STATS.items():
            x, y = num(r.get(ch)), num(r.get(ca))
            if x is not None and y is not None:
                vals[s] = (x, y)
        srows.append((h, a, True, vals))
        srows.append((a, h, False, {s: (v[1], v[0]) for s, v in vals.items()}))
    print(f"football-data: {len(fd_cur)} partidos de esta temporada, {len(fd_prev)} anteriores, {len(fd_fix)} próximos")

    lg = {}  # promedios de la liga por condición
    for s in STATS:
        hv = [v[s][0] for t, o, home, v in srows if home and s in v]
        av = [v[s][0] for t, o, home, v in srows if not home and s in v]
        if hv and av:
            lg[s] = (sum(hv) / len(hv), sum(av) / len(av))
    K = 5

    def stat_ratios(s):
        if s not in lg:
            return None
        mh, ma = lg[s]
        m = (mh + ma) / 2
        out = {}
        for t in teams:
            rs = [(home, v[s]) for tt, o, home, v in srows if tt == t and s in v]
            ef = sum(mh if home else ma for home, _ in rs)
            ea = sum(ma if home else mh for home, _ in rs)
            fr = (sum(v[0] for _, v in rs) + K * m) / (ef + K * m) if m else 1
            ar = (sum(v[1] for _, v in rs) + K * m) / (ea + K * m) if m else 1
            out[t] = (fr, ar)
        return out

    ratios = {s: stat_ratios(s) for s in STATS}

    def exp_stat(s, h, a):
        rt = ratios.get(s)
        if not rt:
            return None
        mh, ma = lg[s]
        return mh * rt[h][0] * rt[a][1], ma * rt[a][0] * rt[h][1]

    # ---------- Promedios de la liga (goles) ----------
    if done:
        avg_h = sum(f["team_h_score"] for f in done) / len(done)
        avg_a = sum(f["team_a_score"] for f in done) / len(done)
        n = len(done)
        base = [sum(f["team_h_score"] > f["team_a_score"] for f in done) / n,
                sum(f["team_h_score"] == f["team_a_score"] for f in done) / n,
                sum(f["team_h_score"] < f["team_a_score"] for f in done) / n]
        base = [(b * n + p * 40) / (n + 40) for b, p in zip(base, [0.45, 0.25, 0.30])]
    else:
        avg_h, avg_a, base = 1.55, 1.25, [0.45, 0.25, 0.30]
    m_avg = (avg_h + avg_a) / 2
    first_half_share = 0.44
    if "goles_1t" in lg and "goles" in lg:
        first_half_share = (lg["goles_1t"][0] + lg["goles_1t"][1]) / max(lg["goles"][0] + lg["goles"][1], 0.1)

    # ---------- Fuerza de base (FPL, si la publica) ----------
    sa = {i: (t.get("strength_attack_home") or 0) + (t.get("strength_attack_away") or 0) for i, t in teams.items()}
    sd = {i: (t.get("strength_defence_home") or 0) + (t.get("strength_defence_away") or 0) for i, t in teams.items()}
    msa, msd = sum(sa.values()) / len(sa), sum(sd.values()) / len(sd)
    ok = msa > 0 and msd > 0 and min(sd.values()) > 0  # FPL a veces deja estos valores en 0
    prior_att = {i: (sa[i] / msa) ** 2.5 if ok else 1.0 for i in teams}
    prior_def = {i: (msd / sd[i]) ** 2.5 if ok else 1.0 for i in teams}

    def rows_until(limit, now):
        rows = []
        for f in done:
            if f["_k"] >= limit:
                break
            w = 0.5 ** ((now - f["_k"]).total_seconds() / 86400 / HALF_LIFE_DAYS)
            rows.append((f["team_h"], f["team_a"], f["team_h_score"], f["team_a_score"], avg_h, avg_a, w))
            rows.append((f["team_a"], f["team_h"], f["team_a_score"], f["team_h_score"], avg_a, avg_h, w))
        return rows

    att, de = fit_ratings(rows_until(NOW + dt.timedelta(days=1), NOW), teams, prior_att, prior_def, m_avg, 40)

    # ---------- xG de la temporada (FPL) ----------
    players = {t: [] for t in teams}
    xg_for = {t: 0.0 for t in teams}
    xg_against = {t: 0.0 for t in teams}
    for e in boot["elements"]:
        xg_for[e["team"]] = xg_for.get(e["team"], 0) + (num(e.get("expected_goals")) or 0)
        if e.get("element_type") == 1:
            xg_against[e["team"]] = xg_against.get(e["team"], 0) + (num(e.get("expected_goals_conceded")) or 0)
        if e.get("status") in ("u", "n") or e.get("minutes", 0) <= 0:
            continue
        players[e["team"]].append(e)

    # ---------- Tabla, forma, último partido ----------
    tab = {t: dict(pj=0, g=0, e=0, p=0, gf=0, gc=0, forma=[], loc=[0, 0, 0], vis=[0, 0, 0]) for t in teams}
    last = {}
    by_team = {t: [] for t in teams}
    for f in done:
        h, a, hg, ag = f["team_h"], f["team_a"], f["team_h_score"], f["team_a_score"]
        for t, gf, gc, home in ((h, hg, ag, True), (a, ag, hg, False)):
            s = tab[t]
            s["pj"] += 1; s["gf"] += gf; s["gc"] += gc
            r = "W" if gf > gc else "D" if gf == gc else "L"
            s[{"W": "g", "D": "e", "L": "p"}[r]] += 1
            s["forma"].append(r)
            (s["loc"] if home else s["vis"])["WDL".index(r)] += 1
            by_team[t].append(f)
            last[t] = dict(rival=name[a if home else h], gf=gf, gc=gc, local=home, r=r, fecha=f["_k"].isoformat())

    xg_ok = sum(xg_for.values()) > 0 and sum(xg_against.values()) > 0
    if xg_ok:
        tot_pj = sum(tab[t]["pj"] for t in teams) or 1
        mxf = sum(xg_for.values()) / tot_pj
        mxa = sum(xg_against.values()) / tot_pj
        for t in teams:
            pj = tab[t]["pj"]
            ax = ((xg_for[t] + PRIOR_GAMES * mxf) / (pj + PRIOR_GAMES)) / mxf
            dx = ((xg_against[t] + PRIOR_GAMES * mxa) / (pj + PRIOR_GAMES)) / mxa
            att[t] = att[t] ** (1 - XG_WEIGHT) * ax ** XG_WEIGHT
            de[t] = de[t] ** (1 - XG_WEIGHT) * dx ** XG_WEIGHT

    def resid(t):
        """Cómo rindió en sus últimos 3 partidos contra lo que el modelo esperaba."""
        out = []
        for f in by_team[t][-3:]:
            home = f["team_h"] == t
            o = f["team_a"] if home else f["team_h"]
            eh = (avg_h if home else avg_a) * att[t] * de[o]
            ea = (avg_a if home else avg_h) * att[o] * de[t]
            gf, gc = (f["team_h_score"], f["team_a_score"]) if home else (f["team_a_score"], f["team_h_score"])
            out.append((gf - gc) - (eh - ea))
        return sum(out) / len(out) if out else 0.0

    # ---------- Jugadores ----------
    def chance(e, fx):
        st = e.get("status", "a")
        if st == "a":
            return 1.0
        b = back_date(e.get("news"), NOW)
        if b and fx["_k"].date() >= b:
            return 1.0
        c = e.get("chance_of_playing_next_round")
        if fx.get("event") is not None and fx["event"] <= chance_upto:
            if c is None:
                return 0.0 if st in ("i", "s") else 0.5
            return c / 100
        if st == "d":
            return max(c or 50, 75) / 100
        return 0.0 if st in ("i", "s") else 1.0

    def availability(t, fx):
        ps = players[t]
        games = max(tab[t]["pj"], 1)
        xgi = {e["id"]: (num(e.get("expected_goals")) or 0) + (num(e.get("expected_assists")) or 0) for e in ps}
        txgi = sum(xgi.values()) or 1
        ah = dh = 0.0
        out, doubt = [], 0
        for e in ps:
            c = chance(e, fx)
            if c >= 1:
                continue
            miss = 1 - c
            share = min(e["minutes"] / (games * 90), 1)
            xs = xgi[e["id"]] / txgi
            ah += miss * xs * 0.6
            pos = e["element_type"]
            dh += miss * share * ({1: 0.10, 2: 0.035, 3: 0.02}.get(pos, 0) if (pos != 1 or share > 0.5) else 0)
            if 0 < c < 1:
                doubt += share
            if share >= 0.15 or xs >= 0.05:
                added = ptime(e.get("news_added"))
                out.append(dict(
                    n=e.get("web_name"), pos=POS.get(pos, ""), chance=round(c * 100),
                    titular=share >= 0.5, goles=e.get("goals_scored", 0), asist=e.get("assists", 0),
                    pj_pct=round(share * 100), xgi_pct=round(xs * 100), news=tr(e.get("news") or ""),
                    hace_h=round((NOW - added).total_seconds() / 3600) if added else None,
                ))
        out.sort(key=lambda x: (-x["titular"], -x["xgi_pct"], -x["pj_pct"]))
        return min(ah, 0.25), min(dh, 0.15), out, doubt

    def shooters(t, fx, lam, shots, sot):
        ps = players[t]
        games = max(tab[t]["pj"], 1)
        tx = sum(num(e.get("expected_goals")) or 0 for e in ps) or 1
        res = []
        for e in ps:
            if e["element_type"] == 1:
                continue
            c = chance(e, fx)
            xg = num(e.get("expected_goals")) or 0
            if c <= 0 or xg <= 0:
                continue
            share = xg / tx
            res.append(dict(n=e["web_name"], pos=POS.get(e["element_type"], ""),
                            remates=round(shots * share * c, 1) if shots else None,
                            al_arco=round(sot * share * c, 1) if sot else None,
                            marca=round(1 - math.exp(-lam * share * c), 3),
                            goles=e.get("goals_scored", 0), xg=round(xg, 1), chance=round(c * 100),
                            min_pct=round(min(e["minutes"] / (games * 90), 1) * 100)))
        res.sort(key=lambda r: -r["marca"])
        return res[:5]

    def keeper(t, fx):
        gks = [e for e in players[t] if e["element_type"] == 1 and chance(e, fx) > 0]
        if not gks:
            return None
        g = max(gks, key=lambda e: e["minutes"])
        p90 = g.get("saves", 0) / g["minutes"] * 90 if g["minutes"] else 0
        return dict(n=g["web_name"], atajadas=g.get("saves", 0), por_partido=round(p90, 1),
                    vallas=g.get("clean_sheets", 0), chance=round(chance(g, fx) * 100))

    def rest_days(t, k):
        prev = [f["_k"] for f in by_team[t] if f["_k"] < k]
        return (k - prev[-1]).days if prev else None

    # ---------- Historial entre ellos (football-data) ----------
    def h2h(h, a):
        res = []
        for r in fd_cur + fd_prev:
            th, ta = team_id(r["HomeTeam"]), team_id(r["AwayTeam"])
            if {th, ta} == {h, a}:
                d = fd_date(r)
                res.append(dict(fecha=d.isoformat() if d else "", l=name[th], v=name[ta],
                                g=[int(num(r["FTHG"]) or 0), int(num(r["FTAG"]) or 0)]))
        res.sort(key=lambda x: x["fecha"], reverse=True)
        return res[:6]

    # ---------- Mercado (cuotas promedio de football-data) ----------
    def market_for(f):
        for r in fd_fix:
            if team_id(r.get("HomeTeam")) == f["team_h"] and team_id(r.get("AwayTeam")) == f["team_a"]:
                d = fd_date(r)
                if d and abs((d - f["_k"].date()).days) <= 2:
                    return market_probs(r)
        for r in fd_cur:
            if team_id(r.get("HomeTeam")) == f["team_h"] and team_id(r.get("AwayTeam")) == f["team_a"]:
                d = fd_date(r)
                if d and abs((d - f["_k"].date()).days) <= 2:
                    return market_probs(r)
        return None

    # ---------- Noticias ----------
    news_items = []
    for i, url in enumerate(RSS):
        try:
            root = ET.fromstring(get(url, f"rss{i}.xml"))
            for it in root.iter("item"):
                pub = it.findtext("pubDate")
                try:
                    pd = dt.datetime.strptime(pub, "%a, %d %b %Y %H:%M:%S %Z").replace(tzinfo=dt.timezone.utc)
                except Exception:
                    continue
                news_items.append(dict(t=it.findtext("title") or "", d=it.findtext("description") or "",
                                       url=it.findtext("link") or "", fecha=pd))
        except Exception as e:
            print("RSS no disponible:", e)

    def team_news(t):
        keys = ALIASES.get(teams[t]["name"], [teams[t]["name"], name[t]])
        res = []
        for it in news_items:
            if not (-1 <= (NOW - it["fecha"]).days <= 4):
                continue
            txt = it["t"] + " " + it["d"]
            if any(re.search(r"\b%s\b" % re.escape(k), txt) for k in keys):
                res.append(dict(titulo=it["t"], url=it["url"] if it["url"].startswith("https://") else "",
                                hace_h=round((NOW - it["fecha"]).total_seconds() / 3600)))
        return res[:3]

    # ---------- Prueba retroactiva (qué tal habría acertado el modelo esta temporada) ----------
    bt = dict(n=0, modelo=0, mercado=0, combinado=0, n_mercado=0, brier_modelo=0.0, brier_combinado=0.0)
    for f in done:
        if sum(1 for g in done if g["_k"] < f["_k"]) < 60:
            continue
        rows = rows_until(f["_k"] - dt.timedelta(hours=2), f["_k"])
        a_, d_ = fit_ratings(rows, teams, prior_att, prior_def, m_avg, 20)
        lh = avg_h * a_[f["team_h"]] * d_[f["team_a"]]
        la = avg_a * a_[f["team_a"]] * d_[f["team_h"]]
        p = list(outcome(score_grid(lh, la, n=9)))
        p = [(1 - SHRINK_MIN) * x + SHRINK_MIN * b for x, b in zip(p, base)]
        o = 0 if f["team_h_score"] > f["team_a_score"] else 1 if f["team_h_score"] == f["team_a_score"] else 2
        bt["n"] += 1
        bt["modelo"] += p.index(max(p)) == o
        bt["brier_modelo"] += sum((x - (i == o)) ** 2 for i, x in enumerate(p))
        mk = market_for(f)
        comb = p
        if mk:
            bt["n_mercado"] += 1
            bt["mercado"] += mk.index(max(mk)) == o
            comb = [MARKET_WEIGHT * m + (1 - MARKET_WEIGHT) * x for m, x in zip(mk, p)]
        bt["combinado"] += comb.index(max(comb)) == o
        bt["brier_combinado"] += sum((x - (i == o)) ** 2 for i, x in enumerate(comb))
    if bt["n"]:
        bt["brier_modelo"] = round(bt["brier_modelo"] / bt["n"], 3)
        bt["brier_combinado"] = round(bt["brier_combinado"] / bt["n"], 3)

    # ---------- Pronósticos ----------
    hist = load_json(os.path.join(ROOT, "history.json"), {})
    start = NOW - dt.timedelta(hours=30)
    end = NOW + dt.timedelta(days=DAYS_AHEAD)
    upcoming = [f for f in fixtures if f["_k"] and start <= f["_k"] <= end]
    upcoming.sort(key=lambda f: f["_k"])
    refs = espn_referees(upcoming, team_id) if ARBITROS else {}
    out = []
    for f in upcoming:
        h, a = f["team_h"], f["team_a"]
        ahh, dhh, outh, douh = availability(h, f)
        aha, dha, outa, doua = availability(a, f)
        mh = max(-0.05, min(0.05, resid(h) * 0.03))
        ma = max(-0.05, min(0.05, resid(a) * 0.03))
        rh, ra = rest_days(h, f["_k"]), rest_days(a, f["_k"])
        fh = 0.97 if rh is not None and rh < 3 else 1.0
        fa = 0.97 if ra is not None and ra < 3 else 1.0
        AH = att[h] * (1 + mh) * (1 - ahh) * fh
        DH = de[h] * (1 - mh) * (1 + dhh) / fh
        AA = att[a] * (1 + ma) * (1 - aha) * fa
        DA = de[a] * (1 - ma) * (1 + dha) / fa
        lh, la = avg_h * AH * DA * GOAL_SCALE, avg_a * AA * DH * GOAL_SCALE

        grid = score_grid(lh, la)
        mH, mD, mA = outcome(grid)
        over = sum(p for x, y, p in grid if x + y > 2)
        btts = sum(p for x, y, p in grid if x and y)
        top = sorted(grid, key=lambda r: -r[2])[:3]

        # Cautela: más incertidumbre (poca temporada, dudas de jugadores) = más cerca del promedio
        early = max(0, 8 - min(tab[h]["pj"], tab[a]["pj"])) / 8
        unc = min(1, early * 0.6 + min(douh + doua, 2) / 2 * 0.4)
        s = SHRINK_MIN + 0.12 * unc
        model = [(1 - s) * p + s * b for p, b in zip((mH, mD, mA), base)]
        mk = market_for(f)
        final = [MARKET_WEIGHT * m + (1 - MARKET_WEIGHT) * x for m, x in zip(mk, model)] if mk else model
        final = calibrar(final)
        pH, pD, pA = final
        mx = max(final)
        gap = abs(model[final.index(mx)] - mk[final.index(mx)]) if mk else 0
        conf = "alta" if mx >= 0.6 and unc < 0.35 and gap < 0.12 else "media" if mx >= 0.45 else "baja"

        # Primer tiempo
        sh_h = sh_a = first_half_share
        rt1, rtg = ratios.get("goles_1t"), ratios.get("goles")
        if rt1 and rtg:
            sh_h = max(0.3, min(0.6, first_half_share * rt1[h][0] / rtg[h][0]))
            sh_a = max(0.3, min(0.6, first_half_share * rt1[a][0] / rtg[a][0]))
        l1h, l1a = lh * sh_h, la * sh_a
        g1 = score_grid(l1h, l1a, rho=0, n=8)
        t1 = outcome(g1)
        top1 = max(g1, key=lambda r: r[2])
        primer = dict(xg=[round(l1h, 2), round(l1a, 2)], gol=round(1 - math.exp(-(l1h + l1a)), 3),
                      mas15=round(sum(p for x, y, p in g1 if x + y >= 2), 3),
                      local_marca=round(1 - math.exp(-l1h), 3), visita_marca=round(1 - math.exp(-l1a), 3),
                      resultado=[round(v, 3) for v in t1], marcador=list(top1[:2]))

        # Corners, remates, tarjetas, faltas
        extra = {}
        c = exp_stat("corners", h, a)
        if c:
            sup = lh - la  # el favorito suele sacar más corners
            c = (c[0] * CORNERS_SCALE * math.exp(CORNERS_DOM * sup), c[1] * CORNERS_SCALE * math.exp(-CORNERS_DOM * sup))
            tot = c[0] + c[1]
            extra["corners"] = dict(l=round(c[0], 1), v=round(c[1], 1), total=round(tot, 1),
                                    lineas={str(L): round(nb_over(tot, CORNERS_VAR, L), 3) for L in (7.5, 8.5, 9.5, 10.5, 11.5)})
        sh = exp_stat("remates", h, a)
        st = exp_stat("al_arco", h, a)
        if sh:
            sh = (sh[0] * (1 - ahh * 0.5), sh[1] * (1 - aha * 0.5))
            extra["remates"] = dict(l=round(sh[0], 1), v=round(sh[1], 1))
        if st:
            st = (st[0] * (1 - ahh * 0.5), st[1] * (1 - aha * 0.5))
            extra["al_arco"] = dict(l=round(st[0], 1), v=round(st[1], 1))
        y = exp_stat("amarillas", h, a)
        rr = exp_stat("rojas", h, a)
        if y:
            arb = refs.get(f["id"])
            rf = ref_factor(arb)
            kf = CARDS_SCALE * math.exp(-CARDS_CLOSE * abs(lh - la)) * ((rf ** CARDS_REF) if rf else 1.0)
            ch, ca = (y[0] + (rr[0] if rr else 0)) * kf, (y[1] + (rr[1] if rr else 0)) * kf
            tot = ch + ca
            extra["tarjetas"] = dict(l=round(ch, 1), v=round(ca, 1), total=round(tot, 1),
                                     arbitro=arb or None, arbitro_factor=round(rf, 2) if rf else None,
                                     roja=round(1 - math.exp(-((rr[0] + rr[1]) if rr else 0)), 3),
                                     lineas={str(L): round(nb_over(tot, CARDS_VAR, L), 3) for L in (2.5, 3.5, 4.5, 5.5)})
        fo = exp_stat("faltas", h, a)
        if fo:
            extra["faltas"] = dict(l=round(fo[0], 1), v=round(fo[1], 1))

        combos, singles = build_combos(grid, name[h], name[a], extra.get("corners", {}).get("total"),
                                       extra.get("tarjetas", {}).get("total"))

        kh, ka = keeper(h, f), keeper(a, f)
        if st:
            if kh: kh["esperadas"] = round(max(st[1] - la * 0.9, 0), 1)
            if ka: ka["esperadas"] = round(max(st[0] - lh * 0.9, 0), 1)

        claves = []
        rfx = extra.get("tarjetas", {}).get("arbitro_factor")
        if rfx and abs(rfx - 1) >= 0.12:
            claves.append(f"Árbitro {extra['tarjetas']['arbitro']}: saca {'más' if rfx > 1 else 'menos'} tarjetas que el promedio ({'+' if rfx > 1 else ''}{round((rfx - 1) * 100)}%).")
        if mk and abs(model[0] - mk[0]) >= 0.1:
            claves.append(f"El modelo y el mercado no coinciden en {name[h]} ({round(model[0]*100)}% vs {round(mk[0]*100)}%): más incertidumbre de lo normal.")
        for t, mom in ((h, mh), (a, ma)):
            if abs(mom) >= 0.02:
                claves.append(f"{name[t]} viene rindiendo {'por encima' if mom > 0 else 'por debajo'} de lo esperado en sus últimos 3 partidos.")
        for t, r in ((h, rh), (a, ra)):
            if r is not None and r < 3:
                claves.append(f"{name[t]} jugó hace solo {r} día(s) en liga: posible cansancio.")
        for t, lst in ((h, outh), (a, outa)):
            tit = [p["n"] for p in lst if p["titular"] and p["chance"] == 0]
            if tit:
                claves.append(f"{name[t]} no tendría a titulares habituales: {', '.join(tit)}.")
            dud = [f"{p['n']} ({p['chance']}%)" for p in lst if 0 < p["chance"] < 100 and (p["titular"] or p["xgi_pct"] >= 10)]
            if dud:
                claves.append(f"Dudas en {name[t]}: {', '.join(dud)}.")
        ultima = [dict(equipo=name[t], **p) for t, lst in ((h, outh), (a, outa)) for p in lst
                  if p["hace_h"] is not None and p["hace_h"] <= 48]

        def tinfo(t):
            s = tab[t]
            pj = max(s["pj"], 1)
            return dict(n=name[t], c=teams[t].get("short_name", name[t][:3].upper()), forma="".join(s["forma"][-5:]), loc=s["loc"], vis=s["vis"],
                        ultimo=last.get(t), descanso=rest_days(t, f["_k"]),
                        gf_pp=round(s["gf"] / pj, 2), gc_pp=round(s["gc"] / pj, 2),
                        xg_pp=round(xg_for[t] / pj, 2) if xg_ok else None,
                        xga_pp=round(xg_against[t] / pj, 2) if xg_ok else None)

        estado = "final" if f.get("finished") or f.get("finished_provisional") else "en_juego" if f.get("started") else "pendiente"
        fid = str(f["id"])
        rec = dict(id=f["id"], f=f["_k"].isoformat(), fecha=f.get("event"), estado=estado,
                   l=tinfo(h), v=tinfo(a), pH=round(pH, 3), pD=round(pD, 3), pA=round(pA, 3),
                   modelo=[round(v, 3) for v in model], mercado=[round(v, 3) for v in mk] if mk else None,
                   over=round(over, 3), btts=round(btts, 3), xg=[round(lh, 2), round(la, 2)],
                   marcadores=[[x, y, round(p, 3)] for x, y, p in top], confianza=conf, cautela=round(s, 2),
                   claves=claves, bajas_l=outh, bajas_v=outa, ultima_hora=ultima,
                   noticias=team_news(h) + team_news(a), combinadas=combos,
                   _singles=singles,
                   completo=dict(primer_tiempo=primer, arqueros=[kh, ka],
                                 jugadores_l=shooters(h, f, lh, sh[0] if sh else None, st[0] if st else None),
                                 jugadores_v=shooters(a, f, la, sh[1] if sh else None, st[1] if st else None),
                                 h2h=h2h(h, a), mas15=round(sum(p for x, y, p in grid if x + y > 1), 3),
                                 mas35=round(sum(p for x, y, p in grid if x + y > 3), 3),
                                 valla_l=round(pois(la, 0), 3), valla_v=round(pois(lh, 0), 3), **extra),
                   score=[f.get("team_h_score"), f.get("team_a_score")])
        # El pronóstico se congela al empezar el partido (así medimos los aciertos de verdad)
        if estado == "pendiente":
            hist[fid] = dict(f=rec["f"], l=name[h], v=name[a], h=h, a=a, pH=rec["pH"], pD=rec["pD"], pA=rec["pA"],
                             marcador=list(top[0][:2]), comb=combos)
        elif fid in hist:
            rec.update(pH=hist[fid]["pH"], pD=hist[fid]["pD"], pA=hist[fid]["pA"])
            if hist[fid].get("comb"):
                rec["combinadas"] = hist[fid]["comb"]
        out.append(rec)

    # ---------- Combinada del día (una pata por partido, entre partidos del mismo día en Chile) ----------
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
        if not cand:
            continue
        b = max(cand, key=lambda l: l[3])
        k = ptime(rec["f"]).astimezone(TZ).date().isoformat()
        dias.setdefault(k, []).append(dict(partido=f'{rec["l"]["n"]} - {rec["v"]["n"]}', id=rec["id"],
                                           tipo=b[0], cod=b[1], txt=b[2], p=round(b[3], 3)))
    del_dia = {}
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
            del_dia[k] = day
    for rec in out:
        rec.pop("_singles", None)

    # ---------- Resultados de pronósticos anteriores ----------
    for f in done:
        fid = str(f["id"])
        if fid in hist:
            hist[fid]["res"] = [f["team_h_score"], f["team_a_score"]]
    def fd_actual(v):
        for r in fd_cur:
            if team_id(r.get("HomeTeam")) == v.get("h") and team_id(r.get("AwayTeam")) == v.get("a"):
                d = fd_date(r)
                if d and abs((d - ptime(v["f"]).date()).days) <= 2:
                    c = [num(r.get(x)) for x in ("HC", "AC")]
                    k = [num(r.get(x)) for x in ("HY", "AY", "HR", "AR")]
                    return (sum(c) if None not in c else None), (sum(k) if None not in k else None)
        return None, None

    comb_stats = {t[0]: [0, 0] for t in TIERS}
    for v in hist.values():
        if not v.get("res") or not v.get("comb"):
            continue
        cor, car = fd_actual(v)
        for tier, cb in v["comb"].items():
            hits_ = [leg_hit(l, v["res"][0], v["res"][1], cor, car) for l in cb["patas"]]
            if None in hits_:
                continue  # todavía no están los corners o tarjetas oficiales
            cb["ok"] = all(hits_)
            comb_stats.setdefault(tier, [0, 0])
            comb_stats[tier][0] += cb["ok"]; comb_stats[tier][1] += 1
    graded = [v for v in hist.values() if v.get("res")]
    hits = brier = exact = 0
    for v in graded:
        hg, ag = v["res"]
        o = 0 if hg > ag else 1 if hg == ag else 2
        ps = [v["pH"], v["pD"], v["pA"]]
        hits += ps.index(max(ps)) == o
        exact += list(v.get("marcador", [])) == [hg, ag]
        brier += sum((p - (i == o)) ** 2 for i, p in enumerate(ps))
    graded.sort(key=lambda v: v["f"], reverse=True)
    rend = dict(n=len(graded), aciertos=hits, exactos=exact, combinadas={k: dict(ok=a, n=b) for k, (a, b) in comb_stats.items()},
                brier=round(brier / len(graded), 3) if graded else None, ultimos=graded[:12])

    standings = sorted(teams, key=lambda t: (-(3 * tab[t]["g"] + tab[t]["e"]), -(tab[t]["gf"] - tab[t]["gc"]), -tab[t]["gf"]))
    data = dict(
        actualizado=NOW.isoformat(),
        tabla=[dict(n=name[t], pj=tab[t]["pj"], g=tab[t]["g"], e=tab[t]["e"], p=tab[t]["p"], gf=tab[t]["gf"],
                    gc=tab[t]["gc"], pts=3 * tab[t]["g"] + tab[t]["e"], forma="".join(tab[t]["forma"][-5:]))
               for t in standings],
        partidos=out, rendimiento=rend, prueba=bt, combinada_dia=del_dia,
        entrenamiento={k: PARAMS.get(k) for k in ("entrenado", "partidos", "prueba_n", "metricas", "confiabilidad")} if PARAMS else None,
        liga=dict(prom_local=round(avg_h, 2), prom_visita=round(avg_a, 2), base=[round(b, 3) for b in base],
                  partidos_fd=len(fd_cur), primer_tiempo=round(first_half_share, 3)),
    )
    with open(os.path.join(ROOT, "data.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    with open(os.path.join(ROOT, "history.json"), "w", encoding="utf-8") as fh:
        json.dump(hist, fh, ensure_ascii=False, indent=1, sort_keys=True)
    print(f"OK: {len(out)} partidos, {len(graded)} pronósticos evaluados, prueba retroactiva: {bt}")


if __name__ == "__main__":
    main()
