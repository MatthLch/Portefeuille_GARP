#!/usr/bin/env python3
"""
Rapport de performance du portefeuille modèle, calculé avec quantstats.

Lit data/marche.json (courbe quotidienne du portefeuille, du benchmark et du fonds monétaire,
produite par maj_marche.py) et écrit :
  - data/performance.json   : indicateurs affichés sur le site ;
  - rapport/performance.html : rapport complet de quantstats (à partir de 3 mois d'historique).

Un indicateur n'est publié qu'une fois l'historique suffisant pour qu'il ait un sens :
avant, le site affiche la date à partir de laquelle il le sera.

Taux sans risque : rendement réel du fonds monétaire de site.json (bloc « monetaire »),
jour après jour ; à défaut, taux fixe « taux_sans_risque_pct » de site.json (2 % par défaut).

Usage : python scripts/rapport_perf.py
"""
from __future__ import annotations

import json
import logging
import math
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)

RACINE = Path(__file__).resolve().parent.parent
DATA = RACINE / "data"
SORTIE_HTML = RACINE / "rapport" / "performance.html"
JOURS_AN = 252

# Historique minimal, en mois calendaires, avant de publier chaque famille d'indicateurs.
SEUIL_RISQUE = 3        # volatilité, bêta, corrélation, tracking error, rapport complet
SEUIL_RATIOS = 6        # Sharpe, Sortino, ratio d'information, mois de surperformance
SEUIL_ANNUALISE = 12    # rendements annualisés


def lire(nom: str) -> dict:
    return json.loads((DATA / nom).read_text(encoding="utf-8"))


def num(x, d=2):
    """Arrondi JSON-compatible (None pour NaN / infini)."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return round(x, d) if math.isfinite(x) else None


def series(courbe: dict) -> tuple[pd.Series, pd.Series | None, pd.Series | None]:
    idx = pd.to_datetime(courbe["dates"])
    mk = lambda cle: (pd.Series(courbe[cle], index=idx, dtype=float)
                      if len(courbe.get(cle) or []) == len(idx) else None)
    return mk("portefeuille"), mk("benchmark"), mk("monetaire")


def main() -> None:
    import quantstats as qs

    site, marche = lire("site.json"), lire("marche.json")
    vl, bench, mm = series(marche.get("courbe") or {})
    if vl is None or len(vl) < 2:
        print("Courbe trop courte : rapport non calculé.")
        return

    r = vl.pct_change().dropna()
    rb = bench.pct_change().dropna().reindex(r.index).fillna(0.0) if bench is not None else None
    taux_fixe = float(site.get("taux_sans_risque_pct", 2.0)) / 100
    if mm is not None:
        rf = mm.pct_change().dropna().reindex(r.index).fillna(0.0)
        source_rf = f"rendement du fonds monétaire {(site.get('monetaire') or {}).get('nom', '')}".strip()
    else:
        rf = pd.Series((1 + taux_fixe) ** (1 / JOURS_AN) - 1, index=r.index)
        source_rf = f"taux fixe de {taux_fixe * 100:.1f} %"

    debut, fin = vl.index[0], vl.index[-1]
    dispo_le = lambda mois: debut + pd.DateOffset(months=mois)
    ok = lambda mois: fin >= dispo_le(mois)
    jours = (fin - debut).days

    # ----------------------------------------------------------------- indicateurs
    indicateurs = []

    def ajouter(cle, libelle, fmt, seuil_mois, f_port, f_bench=None, note=None):
        disponible = seuil_mois == 0 or ok(seuil_mois)
        e = {"cle": cle, "libelle": libelle, "format": fmt, "disponible": disponible,
             "portefeuille": None, "benchmark": None}
        if seuil_mois:
            e["disponible_le"] = dispo_le(seuil_mois).strftime("%Y-%m-%d")
        if note:
            e["note"] = note
        if disponible:
            e["portefeuille"] = f_port()
            if f_bench is not None and rb is not None:
                e["benchmark"] = f_bench()
        indicateurs.append(e)

    excess = r - rf
    excess_b = (rb - rf) if rb is not None else None

    ajouter("perf", "Performance depuis le lancement", "pct", 0,
            lambda: num(qs.stats.comp(r) * 100), lambda: num(qs.stats.comp(rb) * 100))
    ajouter("cagr", "Performance annualisée", "pct", SEUIL_ANNUALISE,
            lambda: num(qs.stats.cagr(r, periods=JOURS_AN) * 100),
            lambda: num(qs.stats.cagr(rb, periods=JOURS_AN) * 100))
    ajouter("dd", "Perte maximale", "pct", 0,
            lambda: num(qs.stats.max_drawdown(r) * 100), lambda: num(qs.stats.max_drawdown(rb) * 100))

    def duree_dd(x):
        det = qs.stats.drawdown_details(qs.stats.to_drawdown_series(x))
        return int(det["days"].max()) if det is not None and len(det) else 0
    ajouter("dd_duree", "Plus longue période sous le plus haut", "jours", 0,
            lambda: duree_dd(r), lambda: duree_dd(rb), note="en jours calendaires")
    ajouter("vol", "Volatilité annualisée", "pct_ns", SEUIL_RISQUE,
            lambda: num(qs.stats.volatility(r, periods=JOURS_AN) * 100),
            lambda: num(qs.stats.volatility(rb, periods=JOURS_AN) * 100))
    if rb is not None:
        ajouter("beta", "Bêta face au benchmark", "ratio", SEUIL_RISQUE,
                lambda: num(r.cov(rb) / rb.var()))
        ajouter("correlation", "Corrélation avec le benchmark", "ratio", SEUIL_RISQUE,
                lambda: num(r.corr(rb)))
        ajouter("te", "Tracking error", "pct_ns", SEUIL_RISQUE,
                lambda: num((r - rb).std() * math.sqrt(JOURS_AN) * 100))
    ajouter("sharpe", "Ratio de Sharpe", "ratio", SEUIL_RATIOS,
            lambda: num(qs.stats.sharpe(excess, rf=0, periods=JOURS_AN)),
            (lambda: num(qs.stats.sharpe(excess_b, rf=0, periods=JOURS_AN))) if excess_b is not None else None)
    ajouter("sortino", "Ratio de Sortino", "ratio", SEUIL_RATIOS,
            lambda: num(qs.stats.sortino(excess, rf=0, periods=JOURS_AN)),
            (lambda: num(qs.stats.sortino(excess_b, rf=0, periods=JOURS_AN))) if excess_b is not None else None)
    if rb is not None:
        ajouter("ir", "Ratio d'information", "ratio", SEUIL_RATIOS,
                lambda: num((r - rb).mean() / (r - rb).std() * math.sqrt(JOURS_AN)))

    # ----------------------------------------------------------------- calendrier mensuel
    mens = lambda x: (1 + x).groupby([x.index.year, x.index.month]).prod() - 1
    mp = mens(r)
    mb = mens(rb) if rb is not None else None
    dernier_mois_complet = (fin + pd.offsets.BMonthEnd(0)).normalize() == fin.normalize()
    mensuel = []
    for (a, m), v in mp.items():
        partiel = (a, m) == (debut.year, debut.month) or ((a, m) == (fin.year, fin.month) and not dernier_mois_complet)
        mensuel.append({"annee": int(a), "mois": int(m), "portefeuille": num(v * 100),
                        "benchmark": num(mb.get((a, m)) * 100) if mb is not None and (a, m) in mb else None,
                        "partiel": bool(partiel)})
    complets = [x for x in mensuel if not x["partiel"]]
    if complets:
        meilleur = max(complets, key=lambda x: x["portefeuille"])
        pire = min(complets, key=lambda x: x["portefeuille"])
    ajouter("pire_mois", "Pire mois complet", "pct", SEUIL_RISQUE, lambda: pire["portefeuille"] if complets else None,
            (lambda: min(x["benchmark"] for x in complets) if complets else None) if rb is not None else None)
    ajouter("meilleur_mois", "Meilleur mois complet", "pct", SEUIL_RISQUE, lambda: meilleur["portefeuille"] if complets else None,
            (lambda: max(x["benchmark"] for x in complets) if complets else None) if rb is not None else None)
    if rb is not None:
        ajouter("mois_surperf", "Mois où le portefeuille fait mieux que le benchmark", "pct_ns", SEUIL_RATIOS,
                lambda: num(sum(x["portefeuille"] > x["benchmark"] for x in complets) / len(complets) * 100, 0)
                if complets else None)

    # ----------------------------------------------------------------- rapport complet
    rf_annuel = (1 + rf).prod() ** (JOURS_AN / len(rf)) - 1
    rapport = None
    if ok(SEUIL_RISQUE):
        SORTIE_HTML.parent.mkdir(exist_ok=True)
        try:
            qs.reports.html(r.rename("Portefeuille modèle"),
                            benchmark=rb.rename(site.get("benchmark_nom", "Benchmark")) if rb is not None else None,
                            rf=float(rf_annuel), periods_per_year=JOURS_AN, output=str(SORTIE_HTML),
                            title="Portefeuille modèle · rapport de performance", download_filename=str(SORTIE_HTML))
            rapport = SORTIE_HTML.relative_to(RACINE).as_posix()
        except Exception as e:  # noqa: BLE001
            print(f"Rapport complet non généré : {e}")

    sy = marche.get("synthese") or {}
    out = {
        "maj": fin.strftime("%Y-%m-%d"),
        "debut": debut.strftime("%Y-%m-%d"),
        "seances": int(len(r)),
        "jours": int(jours),
        "taux_deploiement_pct": sy.get("taux_deploiement_pct"),
        "benchmark_nom": site.get("benchmark_nom"),
        "taux_sans_risque": source_rf,
        "taux_sans_risque_annualise_pct": num(rf_annuel * 100),
        "seuils_mois": {"risque": SEUIL_RISQUE, "ratios": SEUIL_RATIOS, "annualise": SEUIL_ANNUALISE},
        "indicateurs": indicateurs,
        "mensuel": mensuel,
        "rapport": rapport,
    }
    (DATA / "performance.json").write_text(json.dumps(out, ensure_ascii=False, indent=1, allow_nan=False),
                                            encoding="utf-8")
    dispo = [i["libelle"] for i in indicateurs if i["disponible"]]
    print(f"Performance au {out['maj']} ({out['seances']} séances) : {len(dispo)}/{len(indicateurs)} indicateurs publiés"
          f"{', rapport complet généré' if rapport else ''}.")


if __name__ == "__main__":
    main()
