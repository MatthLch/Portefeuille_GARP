#!/usr/bin/env python3
"""
Met à jour data/marche.json à partir de data/site.json et data/portfolio.json.

- Télécharge les cours de clôture bruts et les dividendes via yfinance. Les dividendes
  sont crédités en cash à leur date de détachement (montant brut, sans retenue à la source),
  de sorte que les cours d'exécution et les PRU publiés ne changent jamais après coup.
- À partir de la date fixée dans site.json (bloc « monetaire »), les liquidités sont placées
  dans le fonds monétaire indiqué : elles suivent sa valeur de clôture jour après jour. Les achats
  d'actions sont financés par la vente de parts, les ventes réinvesties en parts, sans frais
  supplémentaires (les frais courants du fonds sont déjà dans son cours).
- Convertit chaque ligne dans la devise du portefeuille (EUR par défaut).
- Recalcule la valeur liquidative jour par jour : chaque ligne est exécutée au
  cours de clôture RÉEL du jour d'exécution (pas au cours saisi à la main),
  avec les frais simulés. C'est ce qui rend le suivi vérifiable.

Usage :
    python scripts/maj_marche.py            # données réelles (GitHub Action)
    python scripts/maj_marche.py --exemple  # données synthétiques de démonstration
"""
from __future__ import annotations

import json
import math
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

# Les actions cotées à Londres sont cotées en pence (GBX) : 1 GBP = 100 GBX.
DIVISEUR = {"GBX": 100.0}
DEVISE_REELLE = {"GBX": "GBP"}

# Ordres de grandeur utilisés uniquement par le mode --exemple.
FX_EXEMPLE = {"USD": 1.12, "CAD": 1.55, "GBP": 0.85, "CHF": 0.94, "SEK": 11.2,
              "DKK": 7.46, "NOK": 11.7, "JPY": 168.0}


def lire(nom: str) -> dict:
    return json.loads((DATA / nom).read_text(encoding="utf-8"))


def devise_reelle(d: str) -> str:
    return DEVISE_REELLE.get(d, d)


def ticker_fx(devise: str, base: str) -> str:
    """Ticker Yahoo donnant le nombre d'unités de `devise` pour 1 unité de `base`."""
    return f"{base}{devise}=X"


# --------------------------------------------------------------------------- #
# Sources de cours
# --------------------------------------------------------------------------- #
def _colonne(df: pd.DataFrame, champ: str, tickers: list[str]) -> pd.DataFrame:
    if champ not in df.columns.get_level_values(0):
        return pd.DataFrame(index=df.index)
    out = df[champ]
    if isinstance(out, pd.Series):
        out = out.to_frame(tickers[0])
    out = out.copy()
    out.index = pd.to_datetime(out.index).tz_localize(None).normalize()
    return out


# Dividendes par action (en devise de cotation) indexés par date de détachement.
# Rempli par telecharger() ; lu par calculer().
DIVIDENDES = pd.DataFrame()


def telecharger(tickers: list[str], debut: str) -> pd.DataFrame:
    """Cours de clôture BRUTS (non ajustés des dividendes) + dividendes détachés.

    Les cours ajustés de Yahoo sont recalculés rétroactivement à chaque détachement :
    les cours d'exécution et les PRU publiés changeraient alors tout seuls et ne
    correspondraient plus au journal. On garde donc les cours réels et on crédite
    les dividendes en cash à leur date de détachement."""
    global DIVIDENDES
    import yfinance as yf

    df = yf.download(tickers, start=debut, auto_adjust=False, actions=True, progress=False,
                     threads=False, group_by="column")  # en parallèle, le cache de yfinance se verrouille
    closes = _colonne(df, "Close", tickers)
    divs = _colonne(df, "Dividends", tickers).fillna(0.0)
    divs = divs.loc[:, (divs != 0).any()] if not divs.empty else divs
    DIVIDENDES = divs if DIVIDENDES.empty else \
        DIVIDENDES.drop(columns=divs.columns, errors="ignore").join(divs, how="outer").fillna(0.0)
    return closes


# Fuseau et heure de clôture (locale) par place, d'après le suffixe Yahoo.
PLACES = {
    ".T": ("Asia/Tokyo", "15:30"), ".L": ("Europe/London", "16:35"), ".ST": ("Europe/Stockholm", "17:30"),
    ".CO": ("Europe/Copenhagen", "17:00"), ".OL": ("Europe/Oslo", "16:25"), ".HE": ("Europe/Helsinki", "18:30"),
    ".SW": ("Europe/Zurich", "17:30"), ".TO": ("America/Toronto", "16:00"), "=X": ("Europe/London", "23:59"),
}
EURONEXT_XETRA = ("Europe/Paris", "17:35")  # .PA, .AS, .DE, .MI, .MC, .BR, .LS, .IR
US = ("America/New_York", "16:00")


def place(ticker: str) -> tuple[str, str]:
    for suf, v in PLACES.items():
        if ticker.endswith(suf):
            return v
    return EURONEXT_XETRA if "." in ticker else US


def sans_seance_en_cours(closes: pd.DataFrame) -> pd.DataFrame:
    """Efface la ligne du jour pour les places dont la séance n'est pas encore close :
    sinon un cours intrajournalier serait pris pour une clôture."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    closes = closes.copy()
    for t in closes.columns:
        tz, h = place(t)
        maintenant = datetime.now(ZoneInfo(tz))
        jour = pd.Timestamp(maintenant.date())
        hh, mm = map(int, h.split(":"))
        if jour in closes.index and (maintenant.hour, maintenant.minute) < (hh, mm + 20 if mm + 20 < 60 else 59):
            closes.loc[jour, t] = np.nan
    return closes.dropna(how="all")


def completer_dernieres_clotures(closes: pd.DataFrame) -> pd.DataFrame:
    """Yahoo laisse parfois vide la clôture de la dernière séance dans l'historique, alors que
    le dernier cours de la séance est connu. On reprend alors ce dernier cours, uniquement si
    la séance correspondante est terminée et que la case est vide."""
    import requests
    from datetime import datetime
    from zoneinfo import ZoneInfo
    closes = closes.copy()
    for t in closes.columns:
        try:
            r = requests.get(f"https://query2.finance.yahoo.com/v8/finance/chart/{t}",
                             params={"range": "5d", "interval": "1d"},
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            meta = r.json()["chart"]["result"][0]["meta"]
            prix, quand = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
            if prix is None or quand is None:
                continue
            tz, h = place(t)
            moment = datetime.fromtimestamp(quand, ZoneInfo(tz))
            maintenant = datetime.now(ZoneInfo(tz))
            hh, mm = map(int, h.split(":"))
            fini = moment.date() < maintenant.date() or (maintenant.hour, maintenant.minute) >= (hh, min(mm + 20, 59))
            jour = pd.Timestamp(moment.date())
            if fini and (jour not in closes.index or pd.isna(closes.loc[jour, t])):
                closes.loc[jour, t] = float(prix)
                print(f"{t} : clôture du {jour.date()} absente de l'historique, reprise du dernier cours ({prix}).")
        except Exception as e:  # noqa: BLE001
            print(f"{t} : dernier cours indisponible ({e}).")
    return closes.sort_index()


def synthetique(tickers: list[str], debut: str, ancrages: dict[str, tuple[str, float]],
                base: str) -> pd.DataFrame:
    """Marche aléatoire déterministe, recalée pour passer par le cours d'entrée saisi."""
    rng = np.random.default_rng(7)
    dates = pd.bdate_range(debut, date.today())
    out = {}
    for t in tickers:
        if t.endswith("=X"):
            dev = t[len(base):-2]
            r = rng.normal(0, 0.003, len(dates))
            out[t] = FX_EXEMPLE.get(dev, 1.0) * np.exp(np.cumsum(r))
            continue
        # Lignes : volatilité d'une action ; benchmark (non ancré) : celle d'un indice.
        r = rng.normal(0.0006, 0.013, len(dates)) if t in ancrages else rng.normal(0.0003, 0.007, len(dates))
        serie = 100 * np.exp(np.cumsum(r))
        if t in ancrages:
            d0, prix0 = ancrages[t]
            i0 = dates.searchsorted(pd.Timestamp(d0))
            i0 = min(i0, len(dates) - 1)
            serie = serie / serie[i0] * prix0
        out[t] = serie
    return pd.DataFrame(out, index=dates)


# --------------------------------------------------------------------------- #
# Calcul
# --------------------------------------------------------------------------- #
def premier_jour(index: pd.DatetimeIndex, d: str) -> pd.Timestamp | None:
    i = index.searchsorted(pd.Timestamp(d))
    return index[i] if i < len(index) else None


def calculer(site: dict, portefeuille: dict, closes: pd.DataFrame,
             dividendes: pd.DataFrame | None = None) -> dict:
    base = site.get("devise_portefeuille", "EUR")
    dividendes = DIVIDENDES if dividendes is None else dividendes
    capital = float(site["capital_initial"])
    frais = float(site.get("frais_transaction_pct", 0.1)) / 100
    bench = site["benchmark_ticker"]
    lancement = pd.Timestamp(site["date_lancement"])
    avertissements: list[str] = []
    mm = site.get("monetaire") or {}
    mm_ticker = mm.get("ticker")
    mm_debut = pd.Timestamp(mm["date_debut"]) if mm.get("date_debut") else None

    # Date de la dernière vraie cotation de chaque titre, avant tout report du cours précédent.
    derniere_cotation = {t: closes[t].last_valid_index() for t in closes.columns}
    # Jours où chaque titre a réellement coté : un ordre ne s'exécute qu'à une vraie clôture,
    # jamais à un cours reporté de la veille (séance pas encore close, jour férié local).
    jours_cotes = {t: closes[t].dropna().index for t in closes.columns}
    jours = pd.bdate_range(min(lancement, closes.index.min()), closes.index.max())
    closes = closes.reindex(closes.index.union(jours)).sort_index().ffill()
    closes = closes.loc[closes.index >= lancement]
    closes = closes.loc[closes.index.isin(jours)]
    idx = closes.index

    def vers_base(p: dict, s: pd.Series) -> pd.Series | None:
        """Convertit une série en devise de cotation vers la devise du portefeuille."""
        s = s / DIVISEUR.get(p["devise"], 1.0)
        dev = devise_reelle(p["devise"])
        if dev != base:
            fx = ticker_fx(dev, base)
            if fx not in closes:
                return None
            s = s / closes[fx]
        return s

    def prix_base(p: dict) -> pd.Series | None:
        t = p["ticker"]
        if t not in closes or closes[t].isna().all():
            return None
        return vers_base(p, closes[t])

    positions = [p for p in portefeuille.get("positions", []) if p.get("ticker")]
    # Événements : achat initial, renforcements, allègements, sortie totale.
    # Ordre dans une même séance : ventes (0) avant achats (1).
    evenements = []  # (jour, ordre, type, position, quantité, cours saisi, date saisie)
    series = {}
    for p in positions:
        t = p["ticker"]
        s = prix_base(p)
        if s is None:
            avertissements.append(f"Pas de cours pour {t} : ligne ignorée.")
            continue
        series[t] = s
        jc = jours_cotes.get(t, idx)
        j = premier_jour(jc[jc.isin(idx)], p["date_entree"])
        if j is None:
            avertissements.append(f"{t} : entrée en attente de la clôture du {p['date_entree']}.")
            continue
        evenements.append((j, 1, "achat", p, float(p.get("poids_cible") or 4.5), p.get("cours_entree"), "Entrée"))
        for m in p.get("mouvements") or []:
            if not m.get("date"):
                continue
            jm = premier_jour(jc[jc.isin(idx)], m["date"])
            if jm is None:
                avertissements.append(f"{t} : mouvement du {m['date']} en attente de la clôture.")
                continue
            if m.get("type") == "Renforcement":
                evenements.append((jm, 1, "achat", p, float(m.get("poids_pct") or 0), m.get("cours"), "Renforcement"))
            elif m.get("type") == "Allègement":
                evenements.append((jm, 0, "vente", p, float(m.get("poids_pct") or 0), m.get("cours"), "Allègement"))
        if p.get("statut") == "cloturee" and p.get("date_sortie"):
            js = premier_jour(jc[jc.isin(idx)], p["date_sortie"])
            if js is not None:
                evenements.append((js, 0, "vente", p, 100.0, p.get("cours_sortie"), "Sortie"))
    evenements.sort(key=lambda e: (e[0], e[1]))

    # Dividendes par action, convertis dans la devise du portefeuille au change du jour de détachement.
    div_base: dict[str, pd.Series] = {}
    for p in positions:
        t = p["ticker"]
        if t in series and t in dividendes.columns:
            d = dividendes[t].reindex(idx).fillna(0.0)
            # Garde-fou : un dividende supérieur à 15 % du cours trahit presque toujours une erreur
            # d'unité de Yahoo (livres au lieu de pence, par exemple). On l'ignore et on le signale.
            ratio = d / closes[t].replace(0, np.nan)
            for jour_div in d.index[(ratio > 0.15).fillna(False)]:
                avertissements.append(f"{t} : dividende du {jour_div.date()} ({d.loc[jour_div]:g}) supérieur à 15 % "
                                      f"du cours, ignoré par précaution (erreur d'unité probable).")
                d.loc[jour_div] = 0.0
            if (d != 0).any():
                div_base[t] = vers_base(p, d).fillna(0.0)
    total_dividendes = 0.0

    # Fonds monétaire : rendement quotidien appliqué aux liquidités détenues la veille au soir.
    rend_mm = None
    if mm_ticker and mm_debut is not None:
        if mm_ticker in closes and closes[mm_ticker].notna().any():
            rend_mm = closes[mm_ticker].ffill().pct_change().fillna(0.0)
        else:
            avertissements.append(f"Pas de cours pour le fonds monétaire {mm_ticker} : liquidités non rémunérées.")
    revenus_mm = 0.0

    cash = capital
    titres: dict[str, float] = {}
    infos: dict[str, dict] = {}
    vl = pd.Series(index=idx, dtype=float)
    expo = pd.Series(index=idx, dtype=float)      # part investie en actions, en fin de séance
    rend_cash = pd.Series(0.0, index=idx)         # rendement effectivement servi aux liquidités
    k = 0
    for jour in idx:
        # Liquidités placées au soir de la date de début : le rendement court à partir de la séance suivante.
        if rend_mm is not None and jour > mm_debut:
            rend_cash.loc[jour] = float(rend_mm.loc[jour])
            gain_mm = cash * float(rend_mm.loc[jour])
            cash += gain_mm
            revenus_mm += gain_mm
        # Le dividende revient aux titres détenus à la veille du détachement : crédit avant les ordres du jour.
        for t, n in titres.items():
            if t in div_base:
                montant_div = n * float(div_base[t].loc[jour])
                if montant_div:
                    cash += montant_div
                    total_dividendes += montant_div
                    infos[t]["dividendes"] = infos[t].get("dividendes", 0.0) + montant_div
        while k < len(evenements) and evenements[k][0] == jour:
            _, _, typ, p, qte, saisi, libelle = evenements[k]
            t = p["ticker"]
            px = float(series[t].loc[jour])
            loc = float(closes[t].loc[jour])
            inf = infos.setdefault(t, {"achats": 0.0, "ventes": 0.0, "cout_base": 0.0, "cout_local": 0.0,
                                       "mouvements": []})
            if saisi and float(saisi) and abs(float(saisi) / loc - 1) > 0.02:
                avertissements.append(f"{t} ({libelle.lower()}) : cours saisi ({saisi}) éloigné de plus de 2 % "
                                      f"de la clôture réelle ({loc:.2f}).")
            if typ == "achat":
                montant = min(capital * qte / 100, cash)
                n = montant * (1 - frais) / px
                titres[t] = titres.get(t, 0.0) + n
                cash -= montant
                inf["achats"] += montant
                inf["cout_base"] += montant
                inf["cout_local"] += n * loc
                inf.setdefault("jour_execution", jour.strftime("%Y-%m-%d"))
                inf.setdefault("cours_execution", round(loc, 4))
                inf["mouvements"].append({"date": jour.strftime("%Y-%m-%d"), "type": libelle,
                                          "cours": round(loc, 4), "poids_pct": round(qte, 2)})
            else:
                detenu = titres.get(t, 0.0)
                if detenu <= 0:
                    avertissements.append(f"{t} : {libelle.lower()} sans position ouverte, ignoré.")
                    k += 1
                    continue
                f = min(max(qte, 0.0), 100.0) / 100
                vendu = detenu * f
                produit = vendu * px * (1 - frais)
                cash += produit
                inf["ventes"] += produit
                inf["cout_base"] *= (1 - f)
                inf["cout_local"] *= (1 - f)
                titres[t] = detenu - vendu
                if titres[t] <= 1e-9 or f >= 1:
                    titres.pop(t, None)
                    inf["cours_sortie_marche"] = round(loc, 4)
                    inf["jour_sortie"] = jour.strftime("%Y-%m-%d")
                inf["mouvements"].append({"date": jour.strftime("%Y-%m-%d"), "type": libelle,
                                          "cours": round(loc, 4), "part_vendue_pct": round(f * 100, 1)})
            k += 1
        vl.loc[jour] = cash + sum(n * series[t].loc[jour] for t, n in titres.items())
        expo.loc[jour] = 1 - cash / vl.loc[jour]

    dernier = idx[-1]
    valeur = float(vl.iloc[-1])
    sortie_lignes = {}
    for p in positions:
        t = p["ticker"]
        if t not in infos or "jour_execution" not in infos[t]:
            continue
        inf = infos[t]
        ouverte = t in titres
        n = titres.get(t, 0.0)
        valeur_ligne = n * float(series[t].loc[dernier]) if ouverte else 0.0
        cours_actuel = float(closes[t].loc[dernier])
        # Prix de revient unitaire (méthode du coût moyen), en devise de cotation.
        pru = inf["cout_local"] / n if ouverte and n else None
        if pru is None:
            achats_loc = [m for m in inf["mouvements"] if m["type"] in ("Entrée", "Renforcement")]
            pru = sum(m["cours"] * m["poids_pct"] for m in achats_loc) / max(sum(m["poids_pct"] for m in achats_loc), 1e-9)
        fin_loc = cours_actuel if ouverte else inf.get("cours_sortie_marche", pru)
        gain = valeur_ligne + inf["ventes"] + inf.get("dividendes", 0.0) - inf["achats"]
        sortie_lignes[t] = {
            "jour_execution": inf["jour_execution"],
            "cours_execution": inf["cours_execution"],
            "pru": round(pru, 4),
            "nb_mouvements": len(inf["mouvements"]),
            "mouvements": inf["mouvements"],
            **({"cours_sortie_marche": inf["cours_sortie_marche"], "jour_sortie": inf["jour_sortie"]}
               if not ouverte and "jour_sortie" in inf else {}),
            "cours_actuel": round(cours_actuel, 4),
            "date_cours": derniere_cotation[t].strftime("%Y-%m-%d") if derniere_cotation.get(t) is not None else None,
            "perf_locale_pct": round((fin_loc / pru - 1) * 100, 2) if pru else None,
            "perf_base_pct": round(gain / inf["achats"] * 100, 2) if inf["achats"] else None,
            "contribution_pct": round(gain / capital * 100, 2),
            "investi_pct": round(inf["achats"] / capital * 100, 2),
            "valeur": round(valeur_ligne, 2),
            "dividendes": round(inf.get("dividendes", 0.0), 2),
            "poids_actuel_pct": round(valeur_ligne / valeur * 100, 2) if ouverte else 0.0,
        }

    b = closes[bench] if bench in closes else None
    if b is not None:
        # Séance manquante ou cours absent le jour du lancement : on reprend le cours connu le plus proche.
        b = b.ffill().bfill()
        if b.isna().all():
            b = None
    if b is None:
        avertissements.append(f"Pas de cours pour le benchmark {bench}.")
    rend = vl.pct_change().dropna()
    vol = float(rend.std() * math.sqrt(252)) if len(rend) > 5 else None
    dd = float((vl / vl.cummax() - 1).min())
    nb_jours = (dernier - idx[0]).days
    perf = valeur / capital - 1
    perf_b = float(b.iloc[-1] / b.iloc[0] - 1) if b is not None else None

    return {
        "exemple": False,
        "maj": dernier.strftime("%Y-%m-%d"),
        "devise": base,
        "synthese": {
            "valeur": round(valeur, 2),
            "perf_pct": round(perf * 100, 2),
            "perf_benchmark_pct": round(perf_b * 100, 2) if perf_b is not None else None,
            "volatilite_pct": round(vol * 100, 2) if vol is not None else None,
            "drawdown_max_pct": round(dd * 100, 2),
            "cash_pct": round(cash / valeur * 100, 2),
            "taux_deploiement_pct": round((1 - cash / valeur) * 100, 2),
            "monetaire_actif": rend_mm is not None and dernier >= mm_debut,
            "revenus_monetaire": round(revenus_mm, 2),
            "dividendes_encaisses": round(total_dividendes, 2),
            "nb_lignes": len(titres),
            "jours": nb_jours,
        },
        "positions": sortie_lignes,
        "courbe": {
            "dates": [d.strftime("%Y-%m-%d") for d in idx],
            "portefeuille": [round(v / capital * 100, 3) for v in vl],
            "benchmark": [round(float(v / b.iloc[0] * 100), 3) for v in b] if b is not None else [],
            # Fonds monétaire (base 100) : sert de taux sans risque au rapport de performance.
            "monetaire": [round(float(v) * 100, 4) for v in (1 + rend_mm.reindex(idx).fillna(0.0)).cumprod()]
            if rend_mm is not None else [],
            # Exposition actions de fin de séance et rendement servi aux liquidités : permettent de
            # construire un indice ajusté de l'exposition, qui isole l'effet de la sélection.
            "exposition": [round(float(v), 5) for v in expo],
            "rendement_liquidites": [round(float(v), 7) for v in rend_cash],
        },
        "avertissements": avertissements,
    }


def main() -> None:
    exemple = "--exemple" in sys.argv
    site = lire("site.json")
    portefeuille = lire("portfolio.json")
    base = site.get("devise_portefeuille", "EUR")
    positions = [p for p in portefeuille.get("positions", []) if p.get("ticker")]

    mm_ticker = (site.get("monetaire") or {}).get("ticker")
    tickers = sorted({p["ticker"] for p in positions} | {site["benchmark_ticker"]} | ({mm_ticker} if mm_ticker else set()))
    devises = sorted({devise_reelle(p["devise"]) for p in positions} - {base})
    tickers += [ticker_fx(d, base) for d in devises]
    debut = min([site["date_lancement"]] + [p["date_entree"] for p in positions])
    debut = (pd.Timestamp(debut) - pd.Timedelta(days=10)).strftime("%Y-%m-%d")

    if exemple:
        ancrages = {p["ticker"]: (p["date_entree"], float(p["cours_entree"])) for p in positions}
        closes = synthetique(tickers, debut, ancrages, base)
    else:
        closes = sans_seance_en_cours(completer_dernieres_clotures(telecharger(tickers, debut)))
        # Yahoo renvoie parfois une colonne vide lors d'un téléchargement groupé : on retente seul.
        dernier = closes.index.max()
        retard = lambda t: closes[t].last_valid_index() is not None and \
            len(pd.bdate_range(closes[t].last_valid_index(), dernier)) > 2
        # Historique tronqué : un téléchargement raté peut ne laisser que le dernier cours (repris par
        # completer_dernieres_clotures). La position serait alors exécutée à tort ce jour-là.
        debut_attendu = pd.Timestamp(debut) + pd.offsets.BDay(8)
        tronque = lambda t: closes[t].first_valid_index() is not None and closes[t].first_valid_index() > debut_attendu
        vides = [t for t in tickers if t not in closes or closes[t].isna().all() or retard(t) or tronque(t)]
        for t in vides:
            try:
                c1 = sans_seance_en_cours(telecharger([t], debut))
                if t in c1 and c1[t].notna().any() and (t not in closes or closes[t].last_valid_index() is None
                                                        or c1[t].last_valid_index() >= closes[t].last_valid_index()
                                                        or c1[t].first_valid_index() < closes[t].first_valid_index()):
                    ancien = closes[t] if t in closes else None
                    closes = closes.drop(columns=[t], errors="ignore").join(c1[[t]], how="outer")
                    if ancien is not None:  # garde un dernier cours repris si le second essai ne l'a pas
                        closes[t] = closes[t].combine_first(ancien)
                    print(f"{t} : cours récupérés au second essai.")
                else:
                    print(f"{t} : toujours aucun cours au second essai.")
            except Exception as e:  # noqa: BLE001
                print(f"{t} : échec du second essai ({e}).")

        # Garde-fou : on ne publie pas si l'historique d'une position reste incomplet. Le site garde
        # alors les derniers chiffres publiés, et l'échec de l'action GitHub signale le problème.
        manquants = [p["ticker"] for p in positions if p["ticker"] not in closes
                     or closes[p["ticker"]].first_valid_index() is None or tronque(p["ticker"])]
        if manquants:
            sys.exit(f"Historique incomplet pour {', '.join(sorted(set(manquants)))} : rien n'est publié.")

    resultat = calculer(site, portefeuille, closes)
    resultat["exemple"] = exemple
    def propre(o):
        """Remplace NaN et infinis par null : le navigateur refuse un JSON qui en contient."""
        if isinstance(o, dict):
            return {k: propre(v) for k, v in o.items()}
        if isinstance(o, list):
            return [propre(v) for v in o]
        if isinstance(o, float) and not math.isfinite(o):
            return None
        return o

    resultat = propre(resultat)
    (DATA / "marche.json").write_text(json.dumps(resultat, ensure_ascii=False, indent=1, allow_nan=False),
                                      encoding="utf-8")
    s = resultat["synthese"]
    print(f"Mis à jour au {resultat['maj']} : performance {s['perf_pct']} % "
          f"(benchmark {s['perf_benchmark_pct']} %), {s['nb_lignes']} lignes.")
    for a in resultat["avertissements"]:
        print("AVERTISSEMENT :", a)


if __name__ == "__main__":
    main()
