#!/usr/bin/env python3
"""Actualiza los pronósticos de la Premier League.

Fuentes públicas y gratuitas (sin claves):
  - API del Fantasy Premier League: partidos, resultados, estado de cada jugador
    (lesión, % de probabilidad de jugar y noticia con su hora).
  - RSS de BBC Sport (Premier League): noticias recientes.

Escribe data.json (lo que muestra la página) e history.json (pronósticos guardados
antes de cada partido, para medir los aciertos).
"""
import datetime as dt
import json
import math
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MOCK = os.environ.get("MOCK_DIR")  # solo para pruebas sin internet
UA = {"User-Agent": "Mozilla/5.0 (pronosticos-premier; GitHub Actions)"}

FPL_BOOT = "https://fantasy.premierleague.com/api/bootstrap-static/"
FPL_FIX = "https://fantasy.premierleague.com/api/fixtures/"
RSS = ["https://feeds.bbci.co.uk/sport/football/premier-league/rss.xml"]

# Ajustes del modelo
HALF_LIFE_DAYS = 60   # un partido de hace 60 días pesa la mitad que uno de hoy
PRIOR_GAMES = 4       # cuánto pesa la fuerza "de base" (FPL) al inicio de la temporada
RHO = -0.05           # corrección de marcadores bajos (Dixon-Coles)
SHRINK_MIN = 0.18     # cautela: mezcla mínima con los promedios de la liga
DAYS_AHEAD = 10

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


def get(url, name):
    if MOCK:
        with open(os.path.join(MOCK, name), encoding="utf-8") as f:
            return f.read()
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode("utf-8")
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

    # ---------- Promedios de la liga ----------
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

    # ---------- Fuerza de base (FPL) ----------
    sa = {i: (t.get("strength_attack_home") or 0) + (t.get("strength_attack_away") or 0) for i, t in teams.items()}
    sd = {i: (t.get("strength_defence_home") or 0) + (t.get("strength_defence_away") or 0) for i, t in teams.items()}
    msa, msd = sum(sa.values()) / len(sa), sum(sd.values()) / len(sd)
    ok = msa > 0 and msd > 0 and min(sd.values()) > 0  # FPL a veces deja estos valores en 0
    prior_att = {i: (sa[i] / msa) ** 2.5 if ok else 1.0 for i in teams}
    prior_def = {i: (msd / sd[i]) ** 2.5 if ok else 1.0 for i in teams}

    # ---------- Ataque y defensa con peso por fecha y ajuste por rival ----------
    rows = []  # (equipo, rival, goles a favor, en contra, promedio a favor de la condición, peso)
    for f in done:
        w = 0.5 ** ((NOW - f["_k"]).total_seconds() / 86400 / HALF_LIFE_DAYS)
        rows.append((f["team_h"], f["team_a"], f["team_h_score"], f["team_a_score"], avg_h, avg_a, w))
        rows.append((f["team_a"], f["team_h"], f["team_a_score"], f["team_h_score"], avg_a, avg_h, w))
    att = dict(prior_att)
    de = dict(prior_def)
    for _ in range(40):
        na, nd = {}, {}
        for t in teams:
            rs = [r for r in rows if r[0] == t]
            num_a = sum(r[6] * r[2] for r in rs) + PRIOR_GAMES * prior_att[t] * m_avg
            den_a = sum(r[6] * r[4] * de[r[1]] for r in rs) + PRIOR_GAMES * m_avg
            num_d = sum(r[6] * r[3] for r in rs) + PRIOR_GAMES * prior_def[t] * m_avg
            den_d = sum(r[6] * r[5] * att[r[1]] for r in rs) + PRIOR_GAMES * m_avg
            na[t], nd[t] = num_a / den_a, num_d / den_d
        ga = math.exp(sum(math.log(v) for v in na.values()) / len(na))
        gd = math.exp(sum(math.log(v) for v in nd.values()) / len(nd))
        att = {t: v / ga for t, v in na.items()}
        de = {t: v / gd for t, v in nd.items()}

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
    players = {t: [] for t in teams}
    for e in boot["elements"]:
        if e.get("status") in ("u", "n") or e.get("minutes", 0) <= 0:
            continue
        players[e["team"]].append(e)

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
        xgi = {e["id"]: float(e.get("expected_goals") or 0) + float(e.get("expected_assists") or 0) for e in ps}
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

    def rest_days(t, k):
        prev = [f["_k"] for f in by_team[t] if f["_k"] < k]
        return (k - prev[-1]).days if prev else None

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

    # ---------- Pronósticos ----------
    hist = load_json(os.path.join(ROOT, "history.json"), {})
    start = NOW - dt.timedelta(hours=30)
    end = NOW + dt.timedelta(days=DAYS_AHEAD)
    upcoming = [f for f in fixtures if f["_k"] and start <= f["_k"] <= end]
    upcoming.sort(key=lambda f: f["_k"])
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
        lh, la = avg_h * AH * DA, avg_a * AA * DH

        grid, tot = [], 0
        for x in range(11):
            for y in range(11):
                p = pois(lh, x) * pois(la, y)
                if x == 0 and y == 0: p *= 1 - lh * la * RHO
                elif x == 0 and y == 1: p *= 1 + lh * RHO
                elif x == 1 and y == 0: p *= 1 + la * RHO
                elif x == 1 and y == 1: p *= 1 - RHO
                grid.append((x, y, p)); tot += p
        pH = pD = pA = over = btts = 0
        for x, y, p in grid:
            p /= tot
            if x > y: pH += p
            elif x == y: pD += p
            else: pA += p
            if x + y > 2: over += p
            if x and y: btts += p
        top = sorted(((x, y, p / tot) for x, y, p in grid), key=lambda r: -r[2])[:3]

        # Cautela: más incertidumbre (poca temporada, dudas de jugadores) = más cerca del promedio
        early = max(0, 8 - min(tab[h]["pj"], tab[a]["pj"])) / 8
        unc = min(1, early * 0.6 + min(douh + doua, 2) / 2 * 0.4)
        s = SHRINK_MIN + 0.12 * unc
        pH, pD, pA = [(1 - s) * p + s * b for p, b in zip((pH, pD, pA), base)]
        mx = max(pH, pD, pA)
        conf = "alta" if mx >= 0.6 and unc < 0.35 else "media" if mx >= 0.45 else "baja"

        claves = []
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
            return dict(n=name[t], forma="".join(s["forma"][-5:]), loc=s["loc"], vis=s["vis"],
                        ultimo=last.get(t), descanso=rest_days(t, f["_k"]),
                        ataque=round(att[t], 2), defensa=round(de[t], 2))

        estado = "final" if f.get("finished") or f.get("finished_provisional") else "en_juego" if f.get("started") else "pendiente"
        fid = str(f["id"])
        rec = dict(id=f["id"], f=f["_k"].isoformat(), fecha=f.get("event"), estado=estado,
                   l=tinfo(h), v=tinfo(a), pH=round(pH, 3), pD=round(pD, 3), pA=round(pA, 3),
                   over=round(over, 3), btts=round(btts, 3), xg=[round(lh, 2), round(la, 2)],
                   marcadores=[[x, y, round(p, 3)] for x, y, p in top], confianza=conf, cautela=round(s, 2),
                   claves=claves, bajas_l=outh, bajas_v=outa, ultima_hora=ultima,
                   noticias=team_news(h) + [n for n in team_news(a)],
                   score=[f.get("team_h_score"), f.get("team_a_score")])
        # El pronóstico se congela al empezar el partido (así medimos los aciertos de verdad)
        if estado == "pendiente":
            hist[fid] = dict(f=rec["f"], l=name[h], v=name[a], pH=rec["pH"], pD=rec["pD"], pA=rec["pA"],
                             marcador=top[0][:2])
        elif fid in hist:
            rec.update(pH=hist[fid]["pH"], pD=hist[fid]["pD"], pA=hist[fid]["pA"])
        out.append(rec)

    # ---------- Resultados de pronósticos anteriores ----------
    for f in done:
        fid = str(f["id"])
        if fid in hist:
            hist[fid]["res"] = [f["team_h_score"], f["team_a_score"]]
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
    rend = dict(n=len(graded), aciertos=hits, exactos=exact,
                brier=round(brier / len(graded), 3) if graded else None, ultimos=graded[:12])

    standings = sorted(teams, key=lambda t: (-(3 * tab[t]["g"] + tab[t]["e"]), -(tab[t]["gf"] - tab[t]["gc"]), -tab[t]["gf"]))
    data = dict(
        actualizado=NOW.isoformat(),
        tabla=[dict(n=name[t], pj=tab[t]["pj"], g=tab[t]["g"], e=tab[t]["e"], p=tab[t]["p"], gf=tab[t]["gf"],
                    gc=tab[t]["gc"], pts=3 * tab[t]["g"] + tab[t]["e"], forma="".join(tab[t]["forma"][-5:]))
               for t in standings],
        partidos=out, rendimiento=rend,
        liga=dict(prom_local=round(avg_h, 2), prom_visita=round(avg_a, 2), base=[round(b, 3) for b in base]),
    )
    with open(os.path.join(ROOT, "data.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    with open(os.path.join(ROOT, "history.json"), "w", encoding="utf-8") as fh:
        json.dump(hist, fh, ensure_ascii=False, indent=1, sort_keys=True)
    print(f"OK: {len(out)} partidos, {len(graded)} pronósticos evaluados")


if __name__ == "__main__":
    main()
