#!/usr/bin/env python3
"""Entrena el modelo con las últimas temporadas de la Premier (football-data.co.uk).

Simula cada fecha como si fuera en vivo: con lo que se sabía ANTES de cada partido calcula
el pronóstico, lo compara con lo que pasó, y busca los ajustes que dan probabilidades más
realistas (no solo más aciertos). Guarda el resultado en modelo_params.json, que usan
update.py (Premier) y liga_espn.py (Champions y otras).

Se reentrena solo una vez por semana (o si cambia este archivo). Para forzarlo: FORZAR=1.
"""
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import update as U

ROOT = U.ROOT
OUT = os.path.join(ROOT, "modelo_params.json")
SEASONS = 4          # temporada actual + 3 anteriores
WARMUP_DAYS = 75     # la primera temporada sirve solo para "calentar" el modelo


def need_training(now):
    old = U.load_json(OUT, {})
    me = hashlib.sha256(open(__file__, "rb").read()).hexdigest()[:12]
    if os.environ.get("FORZAR") or old.get("version") != me:
        return me
    last = old.get("entrenado")
    if not last or (now - dt.datetime.fromisoformat(last)).days >= 7:
        return me
    print("Modelo entrenado hace menos de 7 días: no se reentrena.")
    return None


def load_matches(now):
    sy = now.year if now.month >= 7 else now.year - 1
    rows = []
    for k in range(SEASONS):
        y = sy - k
        code = f"{y % 100:02d}{(y + 1) % 100:02d}"
        try:
            txt = U.get(U.FD_SEASON.format(code), f"fd_train_{code}.csv")
        except Exception as e:
            print("sin temporada", code, e)
            continue
        for r in csv.DictReader(io.StringIO(txt)):
            if not r.get("HomeTeam") or r.get("FTHG") in (None, ""):
                continue
            d = (r.get("Date") or "").strip()
            try:
                d = dt.datetime.strptime(d, "%d/%m/%Y" if len(d.split("/")[-1]) == 4 else "%d/%m/%y")
            except ValueError:
                continue
            n = lambda *ks: next((U.num(r.get(x)) for x in ks if U.num(r.get(x)) is not None), None)
            m = dict(d=d, h=r["HomeTeam"].strip(), a=r["AwayTeam"].strip(), hg=int(n("FTHG")), ag=int(n("FTAG")),
                     mk=U.market_probs(r), c=None, k=None)
            o, u = n("Avg>2.5", "B365>2.5"), n("Avg<2.5", "B365<2.5")
            m["ov"] = (1 / o) / (1 / o + 1 / u) if o and u and o > 1 and u > 1 else None
            c = [n("HC"), n("AC")]
            if None not in c:
                m["c"] = c
            k = [n("HY"), n("AY"), n("HR"), n("AR")]
            if None not in k:
                m["k"] = [k[0] + k[2], k[1] + k[3]]
            rows.append(m)
    rows.sort(key=lambda m: m["d"])
    print(f"{len(rows)} partidos de {SEASONS} temporadas")
    return rows


def rolling(ms, half_life, prior_games, stats=False):
    """Pronóstico 'en vivo' de cada partido evaluado, refit semana a semana."""
    U.PRIOR_GAMES = prior_games
    start = ms[0]["d"] + dt.timedelta(days=WARMUP_DAYS)
    weeks = {}
    for i, m in enumerate(ms):
        if m["d"] >= start:
            weeks.setdefault(m["d"].isocalendar()[:2], []).append(i)
    out = []
    for wk in sorted(weeks):
        idx = weeks[wk]
        cut = ms[idx[0]]["d"] - dt.timedelta(hours=1)
        past = [m for m in ms if cut - dt.timedelta(days=730) <= m["d"] < cut]
        if len(past) < 100:
            continue
        last = past[-380:]
        avg_h = sum(m["hg"] for m in last) / len(last)
        avg_a = sum(m["ag"] for m in last) / len(last)
        base = [sum(m["hg"] > m["ag"] for m in last) / len(last), sum(m["hg"] == m["ag"] for m in last) / len(last)]
        base.append(1 - sum(base))
        rows, seen = [], {}
        for m in past:
            w = 0.5 ** ((cut - m["d"]).days / half_life)
            rows.append((m["h"], m["a"], m["hg"], m["ag"], avg_h, avg_a, w))
            rows.append((m["a"], m["h"], m["ag"], m["hg"], avg_a, avg_h, w))
            if (cut - m["d"]).days <= 365:
                seen[m["h"]] = seen.get(m["h"], 0) + 1
                seen[m["a"]] = seen.get(m["a"], 0) + 1
        teams = sorted({r[0] for r in rows} | {ms[i]["h"] for i in idx} | {ms[i]["a"] for i in idx})
        # Equipos recién ascendidos parten más débiles que el promedio
        pa = {t: 1.0 if seen.get(t, 0) >= 10 else 0.8 for t in teams}
        pd = {t: 1.0 if seen.get(t, 0) >= 10 else 1.2 for t in teams}
        att, de = U.fit_ratings(rows, teams, pa, pd, (avg_h + avg_a) / 2, 15)
        # Corners y tarjetas: promedio a favor/en contra del último año
        st = {}
        for key in (("c", "k") if stats else ()):
            ok = [m for m in past if m[key] and (cut - m["d"]).days <= 365]
            if len(ok) < 80:
                continue
            mh = sum(m[key][0] for m in ok) / len(ok)
            ma = sum(m[key][1] for m in ok) / len(ok)
            r_ = {}
            for t in teams:
                fh = [m[key][0] for m in ok if m["h"] == t] + [m[key][1] * mh / ma for m in ok if m["a"] == t]
                ah = [m[key][1] for m in ok if m["h"] == t] + [m[key][0] * ma / mh for m in ok if m["a"] == t]
                r_[t] = ((sum(fh) + 5 * mh) / (len(fh) + 5) / mh, (sum(ah) + 5 * ma) / (len(ah) + 5) / ma)
            st[key] = (mh, ma, r_)
        for i in idx:
            m = ms[i]
            e = dict(lh=avg_h * att[m["h"]] * de[m["a"]], la=avg_a * att[m["a"]] * de[m["h"]], base=base,
                     o=0 if m["hg"] > m["ag"] else 1 if m["hg"] == m["ag"] else 2, g=m["hg"] + m["ag"],
                     bt=m["hg"] > 0 and m["ag"] > 0, mk=m["mk"], ov=m["ov"], d=m["d"])
            for key in ("c", "k"):
                if key in st and m[key]:
                    mh, ma, r_ = st[key]
                    e[key + "_exp"] = mh * r_[m["h"]][0] * r_[m["a"]][1] + ma * r_[m["a"]][0] * r_[m["h"]][1]
                    e[key + "_real"] = sum(m[key])
            out.append(e)
    return out


def calib(p, df, t):
    p = [p[0], p[1] * df, p[2]]
    p = [max(x, 1e-9) ** (1 / t) for x in p]
    s = sum(p)
    return [x / s for x in p]


def probs(e, rho, gs, shrink, mw, df=1.0, t=1.0):
    g = U.score_grid(e["lh"] * gs, e["la"] * gs, rho=rho, n=10)
    p = U.outcome(g)
    p = [(1 - shrink) * x + shrink * b for x, b in zip(p, e["base"])]
    if e["mk"] and mw:
        p = [mw * m + (1 - mw) * x for m, x in zip(e["mk"], p)]
    if df != 1.0 or t != 1.0:
        p = calib(p, df, t)
    over = sum(q for x, y, q in g if x + y > 2)
    btts = sum(q for x, y, q in g if x and y)
    return p, over, btts


def ll(p):
    return -math.log(max(p, 1e-6))


def score(ev, rho=U.RHO, gs=1.0, shrink=U.SHRINK_MIN, mw=U.MARKET_WEIGHT, df=1.0, t=1.0):
    tot = br = hits = 0.0
    for e in ev:
        p, _, _ = probs(e, rho, gs, shrink, mw, df, t)
        tot += ll(p[e["o"]])
        br += sum((x - (i == e["o"])) ** 2 for i, x in enumerate(p))
        hits += p.index(max(p)) == e["o"]
    n = len(ev)
    return tot / n, br / n, hits / n


def nb_ll(k, mean, v):
    if v <= 1.0001:
        return -(-mean + k * math.log(mean) - math.lgamma(k + 1))
    r = mean / (v - 1)
    p = r / (r + mean)
    return -(math.lgamma(k + r) - math.lgamma(r) - math.lgamma(k + 1) + r * math.log(p) + k * math.log(1 - p))


def main():
    now = U.now_utc()
    ver = need_training(now)
    if not ver:
        return
    t0 = time.time()
    ms = load_matches(now)
    if len(ms) < 600:
        print("Muy pocos partidos para entrenar; se mantiene el modelo anterior.")
        return

    antes = dict(half_life=U.HALF_LIFE_DAYS, prior_games=U.PRIOR_GAMES, rho=U.RHO, shrink=U.SHRINK_MIN, mw=U.MARKET_WEIGHT,
                 gs=U.GOAL_SCALE, df=U.DRAW_FACTOR, t=U.TEMP)
    # 1) Memoria del modelo: cuánto pesan los partidos recientes y cuánto se acerca al promedio
    best = None
    cache = {}
    for hl in (45, 90, 150, 270, 400, 650, 1000):
        for pg in (2, 4, 8, 12):
            ev = rolling(ms, hl, pg)
            cache[(hl, pg)] = ev
            s = score(ev, shrink=0, mw=0)[0]
            print(f"  memoria {hl} días, prior {pg}: log-loss {s:.4f}")
            if not best or s < best[0]:
                best = (s, hl, pg)
    _, hl, pg = best
    ev = rolling(ms, hl, pg, stats=True)
    ev_old = cache.get((min((45, 90, 150, 270, 400, 650, 1000), key=lambda x: abs(x - antes["half_life"])),
                        min((2, 4, 8, 12), key=lambda x: abs(x - antes["prior_games"]))))
    # Partimos en dos: se ajusta con lo antiguo y se comprueba con lo más reciente (sin trampa)
    cut = int(len(ev) * 0.7)
    fit, test = ev[:cut], ev[cut:]

    # 2) Empates, goles totales, cautela y peso del mercado
    # Escala de goles: la que mejor explica cuántos goles hubo en total (afecta más/menos de 2,5)
    gs = min((0.85, 0.88, 0.92, 0.96, 1.0, 1.04, 1.08, 1.12, 1.15),
             key=lambda g: sum(nb_ll(e["g"], (e["lh"] + e["la"]) * g, 1.0) for e in fit))
    rho = min((-0.15, -0.10, -0.05, 0.0, 0.05), key=lambda r: score(fit, r, gs, 0, 0)[0])
    best = None
    for sh in (0.0, 0.05, 0.10, 0.15, 0.20, 0.30):
        for mw in (0.0, 0.2, 0.35, 0.5, 0.65, 0.8, 0.9, 1.0):
            s = score(fit, rho, gs, sh, mw)[0]
            if not best or s < best[0]:
                best = (s, sh, mw)
    _, sh, mw = best
    # Calibración final: empates (el modelo de goles suele subestimarlos) y "temperatura"
    best = None
    for df in (0.9, 1.0, 1.05, 1.1, 1.15, 1.2, 1.3):
        for t in (0.85, 0.9, 0.95, 1.0, 1.05, 1.1, 1.2):
            s = score(fit, rho, gs, sh, mw, df, t)[0]
            if not best or s < best[0]:
                best = (s, df, t)
    _, df, t = best

    # Seguridad: si lo nuevo no es mejor en partidos que no usó para ajustar, se queda lo anterior
    new_t = score(test, rho, gs, sh, mw, df, t)
    old_test = (ev_old or ev)[cut:] if ev_old and len(ev_old) == len(ev) else test
    old_t = score(old_test, antes["rho"], antes["gs"], antes["shrink"], antes["mw"], antes["df"], antes["t"])
    mk_only = [e for e in test if e["mk"]]
    mk_t = score(mk_only, rho, gs, 0, 1.0) if mk_only else None
    print(f"prueba (partidos más recientes, {len(test)}): antes {old_t}, ahora {new_t}, solo mercado {mk_t}")
    if new_t[0] > old_t[0]:
        print("El ajuste no mejoró en la prueba: se mantienen los valores anteriores.")
        hl, pg, rho, gs, sh, mw = antes["half_life"], antes["prior_games"], antes["rho"], antes["gs"], antes["shrink"], antes["mw"]
        df, t = antes["df"], antes["t"]
        new_t = old_t

    # 3) Corners y tarjetas: escala y dispersión
    extra = {}
    for key, nm in (("c", "corners"), ("k", "tarjetas")):
        xs = [(e[key + "_exp"], e[key + "_real"]) for e in ev if key + "_exp" in e]
        if len(xs) < 200:
            continue
        best = None
        for sc in (0.92, 0.96, 1.0, 1.04, 1.08):
            for v in (1.0, 1.15, 1.3, 1.45, 1.6, 1.8, 2.0):
                s = sum(nb_ll(int(r), m * sc, v) for m, r in xs) / len(xs)
                if not best or s < best[0]:
                    best = (s, sc, v)
        extra[nm] = dict(escala=best[1], dispersion=max(best[2], 1.05), n=len(xs))

    # 4) Confiabilidad: cuando el modelo dice X%, ¿cuántas veces pasó?
    cal = {}
    for e in test:
        p, over, btts = probs(e, rho, gs, sh, mw, df, t)
        for i, x in enumerate(p):
            b = min(int(x * 10), 8) * 10
            c = cal.setdefault(b, [0, 0, 0.0])
            c[0] += 1; c[1] += e["o"] == i; c[2] += x
    calib = [dict(rango=f"{b}-{b + 10}%", n=c[0], dice=round(c[2] / c[0], 3), paso=round(c[1] / c[0], 3))
             for b, c in sorted(cal.items()) if c[0] >= 20]
    ov_hits = [(probs(e, rho, gs, sh, mw)[1], e["g"] > 2) for e in test]

    res = dict(
        version=ver, entrenado=now.isoformat(), partidos=len(ms), evaluados=len(ev), prueba_n=len(test),
        half_life=hl, prior_games=pg, rho=rho, goal_scale=gs, shrink_min=sh, market_weight=mw, draw_factor=df, temp=t,
        corners=extra.get("corners"), tarjetas=extra.get("tarjetas"),
        metricas=dict(antes=dict(logloss=round(old_t[0], 4), brier=round(old_t[1], 4), aciertos=round(old_t[2], 3)),
                      ahora=dict(logloss=round(new_t[0], 4), brier=round(new_t[1], 4), aciertos=round(new_t[2], 3)),
                      mercado=dict(logloss=round(mk_t[0], 4), brier=round(mk_t[1], 4), aciertos=round(mk_t[2], 3)) if mk_t else None,
                      over25=dict(dice=round(sum(p for p, _ in ov_hits) / len(ov_hits), 3), paso=round(sum(h for _, h in ov_hits) / len(ov_hits), 3))),
        confiabilidad=calib, segundos=round(time.time() - t0),
    )
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False, indent=1)
    print("OK entrenamiento:", json.dumps({k: v for k, v in res.items() if k != "confiabilidad"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
