#!/usr/bin/env python3
"""
Rapport de performance du portefeuille modèle, calculé avec quantstats.

Lit data/marche.json (courbe quotidienne du portefeuille, du benchmark et du fonds monétaire,
produite par maj_marche.py) et écrit :
  - data/performance.json   : indicateurs affichés sur le site ;
  - rapport/performance.html : rapport complet de quantstats (à partir de 3 mois d'historique).

Un indicateur n'est publié qu'une fois l'historique suffisant pour qu'il ait un sens :
avant, le site affiche la date à partir de laquelle il le sera.

Trois colonnes : le portefeuille, l'indice ajusté de l'exposition (chaque jour, l'indice pour la part
investie en actions la veille au soir, et le rendement réellement servi aux liquidités pour le reste),
et l'indice. L'écart avec l'indice ajusté isole l'effet de la sélection ; l'écart avec l'indice ajoute
celui de l'exposition.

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


def series(courbe: dict) -> dict[str, pd.Series | None]:
    idx = pd.to_datetime(courbe["dates"])
    mk = lambda cle: (pd.Series(courbe[cle], index=idx, dtype=float)
                      if len(courbe.get(cle) or []) == len(idx) else None)
    return {k: mk(k) for k in ("portefeuille", "benchmark", "monetaire", "exposition", "rendement_liquidites")}


def main() -> None:
    import quantstats as qs

    site, marche = lire("site.json"), lire("marche.json")
    sr = series(marche.get("courbe") or {})
    vl, bench, mm = sr["portefeuille"], sr["benchmark"], sr["monetaire"]
    if vl is None or len(vl) < 2:
        print("Courbe trop courte : rapport non calculé.")
        return

    r = vl.pct_change().dropna()
    rb = bench.pct_change().dropna().reindex(r.index).fillna(0.0) if bench is not None else None
    # Indice ajusté de l'exposition : exposition de la veille au soir appliquée à l'indice, le reste
    # rémunéré comme l'ont été les liquidités du portefeuille ce jour-là.
    ra = None
    if rb is not None and sr["exposition"] is not None:
        e = sr["exposition"].shift(1).reindex(r.index).fillna(0.0)
        rc = (sr["rendement_liquidites"].reindex(r.index).fillna(0.0)
              if sr["rendement_liquidites"] is not None else 0.0)
        ra = e * rb + (1 - e) * rc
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

    def ajouter(cle, libelle, fmt, seuil_mois, f, sur_indices=True, note=None, dispo_date=None):
        """f(x) calcule l'indicateur sur une série de rendements quotidiens x. Avec sur_indices,
        il est aussi calculé pour l'indice ajusté de l'exposition et pour l'indice."""
        date_ok = dispo_date if dispo_date is not None else (dispo_le(seuil_mois) if seuil_mois else debut)
        disponible = fin >= date_ok
        e = {"cle": cle, "libelle": libelle, "format": fmt, "disponible": disponible,
             "portefeuille": None, "ajuste": None, "benchmark": None}
        if not disponible:
            e["disponible_le"] = date_ok.strftime("%Y-%m-%d")
        if note:
            e["note"] = note
        if disponible:
            e["portefeuille"] = f(r)
            if sur_indices and ra is not None:
                e["ajuste"] = f(ra)
            if sur_indices and rb is not None:
                e["benchmark"] = f(rb)
        indicateurs.append(e)

    depuis = lambda x, d: num(((1 + x[x.index > d]).prod() - 1) * 100)
    un_mois = fin - pd.DateOffset(months=1)
    debut_annee = pd.Timestamp(year=fin.year, month=1, day=1)
    ajouter("perf_1m", "Performance sur 1 mois", "pct", 1, lambda x: depuis(x, un_mois))
    if debut_annee > debut:
        ajouter("perf_ytd", "Performance depuis le 1er janvier", "pct", 0,
                lambda x: depuis(x, debut_annee - pd.Timedelta(days=1)))
    else:
        ajouter("perf_ytd", "Performance depuis le 1er janvier", "pct", 0, lambda x: None,
                dispo_date=pd.Timestamp(year=debut.year + 1, month=1, day=1))
    ajouter("perf", "Performance depuis le lancement", "pct", 0, lambda x: num(qs.stats.comp(x) * 100))
    ajouter("cagr", "Performance annualisée", "pct", SEUIL_ANNUALISE,
            lambda x: num(qs.stats.cagr(x, periods=JOURS_AN) * 100))
    ajouter("dd", "Perte maximale", "pct", 0, lambda x: num(qs.stats.max_drawdown(x) * 100))
    ajouter("vol", "Volatilité annualisée", "pct_ns", SEUIL_RISQUE,
            lambda x: num(qs.stats.volatility(x, periods=JOURS_AN) * 100))
    if rb is not None:
        ajouter("beta", "Bêta face à l'indice", "ratio", SEUIL_RISQUE,
                lambda x: num(x.cov(rb) / rb.var()), sur_indices=False)
        ajouter("correlation", "Corrélation avec l'indice", "ratio", SEUIL_RISQUE,
                lambda x: num(x.corr(rb)), sur_indices=False)
    ref = ra if ra is not None else rb
    if ref is not None:
        cible = "l'indice ajusté de l'exposition" if ra is not None else "l'indice"
        ajouter("te", "Tracking error", "pct_ns", SEUIL_RISQUE,
                lambda x: num((x - ref).std() * math.sqrt(JOURS_AN) * 100), sur_indices=False,
                note=f"face à {cible}")
    ajouter("sharpe", "Ratio de Sharpe", "ratio", SEUIL_RATIOS,
            lambda x: num(qs.stats.sharpe(x - rf, rf=0, periods=JOURS_AN)))
    ajouter("sortino", "Ratio de Sortino", "ratio", SEUIL_RATIOS,
            lambda x: num(qs.stats.sortino(x - rf, rf=0, periods=JOURS_AN)))
    if ref is not None:
        ajouter("ir", "Ratio d'information", "ratio", SEUIL_RATIOS,
                lambda x: num((x - ref).mean() / (x - ref).std() * math.sqrt(JOURS_AN)), sur_indices=False,
                note=f"face à {cible}")

    # ----------------------------------------------------------------- calendrier mensuel
    mens = lambda x: (1 + x).groupby([x.index.year, x.index.month]).prod() - 1
    mp = mens(r)
    mb = mens(rb) if rb is not None else None
    ma = mens(ra) if ra is not None else None
    dernier_mois_complet = (fin + pd.offsets.BMonthEnd(0)).normalize() == fin.normalize()
    mensuel = []
    for (a, m), v in mp.items():
        partiel = (a, m) == (debut.year, debut.month) or ((a, m) == (fin.year, fin.month) and not dernier_mois_complet)
        mensuel.append({"annee": int(a), "mois": int(m), "portefeuille": num(v * 100),
                        "ajuste": num(ma.get((a, m)) * 100) if ma is not None and (a, m) in ma else None,
                        "benchmark": num(mb.get((a, m)) * 100) if mb is not None and (a, m) in mb else None,
                        "partiel": bool(partiel)})
    complets = [x for x in mensuel if not x["partiel"]]
    cles = {"portefeuille": r, "ajuste": ra, "benchmark": rb}
    def extreme(choix):
        def f(x):
            k = next(c for c, v in cles.items() if v is x)
            vals = [m[k] for m in complets if m[k] is not None]
            return choix(vals) if vals else None
        return f
    ajouter("pire_mois", "Pire mois complet", "pct", SEUIL_RISQUE, extreme(min))
    ajouter("meilleur_mois", "Meilleur mois complet", "pct", SEUIL_RISQUE, extreme(max))
    if ref is not None:
        kref = "ajuste" if ra is not None else "benchmark"
        ajouter("mois_surperf", "Mois meilleurs que " + cible, "pct_ns", SEUIL_RATIOS,
                lambda x: num(sum(m["portefeuille"] > m[kref] for m in complets) / len(complets) * 100, 0)
                if complets else None, sur_indices=False)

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
        "exposition_pct": sy.get("taux_deploiement_pct"),
        "nb_lignes": sy.get("nb_lignes"),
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
