"""SmartDrip-Solar - Mesures du scénario S1 (Cloud), à lancer depuis le PC passerelle.

  python cloud/mesure_s1.py https://MON-SERVICE.onrender.com             -> latence (100 requêtes)
  python cloud/mesure_s1.py https://MON-SERVICE.onrender.com --coupure   -> test sans Internet

Aucune bibliothèque à installer. Les entrées sont celles de ia/edge/test_data.h (jeu de test).
Résultats dans cloud/resultats/ : un CSV (une ligne par requête) et un résumé JSON.

Définitions :
  total     = de l'envoi de la requête à la réception complète de la réponse, vu du PC
  inférence = durée de model.predict(), mesurée par le serveur
  réseau    = total - inférence (transport, proxy de l'hébergeur, décodage JSON)
Les octets comptés sont HTTP (en-têtes + corps), sans le surcoût TLS/TCP/IP.
"""
import argparse
import csv
import http.client
import json
import math
import re
import statistics
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
TEST_DATA = HERE.parent / "ia" / "edge" / "test_data.h"
OUT = HERE / "resultats"
FEATURES = ["soil_moisture", "soil_moisture_delta_1h", "soil_moisture_delta_3h",
            "soil_moisture_delta_6h", "soil_moisture_std_3h", "soil_temp_c", "air_temp_c",
            "air_temp_delta_1h", "hour_sin", "hour_cos"]
NUMBER = re.compile(r"-?\d+\.?\d*(?:e[+-]?\d+)?", re.I)


def read_array(text, name):
    body = re.search(name + r"\[SD_N_TEST\](?:\[10\])?\s*=\s*\{(.*?)\};", text, re.S).group(1)
    return [float(v) for v in NUMBER.findall(body)]


def load_examples():
    text = TEST_DATA.read_text(encoding="latin-1")
    flat = read_array(text, "SD_X_TEST")
    truth = read_array(text, "SD_Y_TEST")
    rows = [flat[i:i + 10] for i in range(0, len(flat), 10)]
    assert len(rows) == len(truth) == 200, "test_data.h illisible"
    return [dict(zip(FEATURES, r)) for r in rows], truth


class Client:
    """Client HTTP minimal : garde la connexion ouverte, comme une vraie passerelle."""

    def __init__(self, url, timeout):
        parts = urlsplit(url if "://" in url else "https://" + url)
        cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        self.host, self.path = parts.netloc, parts.path.rstrip("/") + "/predict"
        self.conn = cls(parts.netloc, timeout=timeout)

    def predict(self, features):
        """Renvoie (réponse JSON, total ms, octets envoyés, octets reçus)."""
        body = json.dumps(features).encode()
        headers = {"Host": self.host, "Content-Type": "application/json",
                   "Content-Length": str(len(body))}
        sent = len(f"POST {self.path} HTTP/1.1\r\n") + 2 + len(body) + sum(
            len(k) + len(v) + 4 for k, v in headers.items())
        t0 = time.perf_counter()
        try:
            self.conn.putrequest("POST", self.path, skip_host=True, skip_accept_encoding=True)
            for k, v in headers.items():
                self.conn.putheader(k, v)
            self.conn.endheaders(body)
            resp = self.conn.getresponse()
            data = resp.read()
        except Exception:
            self.conn.close()     # la prochaine requête rouvrira une connexion
            raise
        total_ms = (time.perf_counter() - t0) * 1000
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}: {data[:200].decode(errors='replace')}")
        received = len(f"HTTP/1.1 {resp.status} {resp.reason}\r\n") + 2 + len(data) + sum(
            len(k) + len(v) + 4 for k, v in resp.getheaders())
        return json.loads(data), total_ms, sent, received


def stats(values):
    ordered = sorted(values)
    return {"moyenne": round(statistics.mean(values), 3),
            "ecart_type": round(statistics.stdev(values), 3),
            "p95": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
            "min": round(ordered[0], 3), "max": round(ordered[-1], 3)}


def save(name, rows, summary=None):
    OUT.mkdir(exist_ok=True)
    stem = OUT / f"{name}_{datetime.now():%Y%m%d_%H%M%S}"
    with open(f"{stem}.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    if summary:
        Path(f"{stem}.json").write_text(
            json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nFichiers enregistrés : {stem}.csv" + (" et .json" if summary else ""))


def wake_up(url):
    """Le service gratuit s'endort : on attend son réveil avant de mesurer."""
    print("Réveil du serveur (jusqu'à 2 min)...", flush=True)
    features = load_examples()[0][0]
    t0 = time.perf_counter()
    while True:
        try:
            Client(url, 90).predict(features)
            break
        except Exception as error:
            if time.perf_counter() - t0 > 150:
                raise SystemExit(f"Serveur injoignable : {error}")
            time.sleep(3)
    wake_s = round(time.perf_counter() - t0, 1)
    print(f"Serveur prêt après {wake_s} s")
    return wake_s


def run_latency(url, n, pause):
    examples, truth = load_examples()
    wake_s = wake_up(url)
    client = Client(url, 30)
    client.predict(examples[0])      # ouverture de la connexion, non comptée
    rows, errors = [], 0
    for i in range(n):
        k = i % len(examples)
        try:
            answer, total, sent, received = client.predict(examples[k])
        except Exception as error:
            errors += 1
            print(f"{i + 1:4d}/{n} échec : {error}")
            continue
        inference = answer["inference_ms"]
        rows.append({"n": i + 1, "total_ms": round(total, 3), "inference_ms": inference,
                     "reseau_ms": round(total - inference, 3), "octets_envoyes": sent,
                     "octets_recus": received, "prediction": answer["soil_pred_6h"],
                     "valeur_reelle": truth[k]})
        if (i + 1) % 10 == 0:
            print(f"{i + 1:4d}/{n}  total {total:7.1f} ms  inférence {inference:.3f} ms", flush=True)
        time.sleep(pause)
    if len(rows) < 2:
        raise SystemExit("Pas assez de réponses pour calculer les statistiques.")
    gaps = [r["prediction"] - r["valeur_reelle"] for r in rows]
    sent = statistics.mean(r["octets_envoyes"] for r in rows)
    received = statistics.mean(r["octets_recus"] for r in rows)
    summary = {
        "date": datetime.now().isoformat(timespec="seconds"), "url": url,
        "requetes_reussies": len(rows), "echecs": errors,
        "premiere_reponse_apres_s": wake_s,
        "total_ms": stats([r["total_ms"] for r in rows]),
        "inference_ms": stats([r["inference_ms"] for r in rows]),
        "reseau_ms": stats([r["reseau_ms"] for r in rows]),
        "octets_http_par_requete": {"envoyes": round(sent), "recus": round(received),
                                    "total": round(sent + received)},
        "controle_MAE_pts": round(100 * statistics.mean(abs(g) for g in gaps), 3),
        "controle_RMSE_pts": round(100 * math.sqrt(statistics.mean(g * g for g in gaps)), 3),
    }
    print(f"\n=== Scénario S1 (Cloud) : {len(rows)} réponses, {errors} échec(s) ===")
    print(f"{'(ms)':<12}{'moyenne':>10}{'écart-type':>12}{'p95':>10}{'min':>10}{'max':>10}")
    for label, key in (("total", "total_ms"), ("inférence", "inference_ms"), ("réseau", "reseau_ms")):
        s = summary[key]
        print(f"{label:<12}{s['moyenne']:>10}{s['ecart_type']:>12}{s['p95']:>10}{s['min']:>10}{s['max']:>10}")
    print(f"Octets HTTP par requête : {sent:.0f} envoyés + {received:.0f} reçus = {sent + received:.0f}")
    print(f"Contrôle qualité sur ces exemples : MAE {summary['controle_MAE_pts']} pts, "
          f"RMSE {summary['controle_RMSE_pts']} pts")
    save("latence", rows, summary)


def run_outage(url, duration, period):
    features = load_examples()[0][0]
    wake_up(url)
    print(f"\nTest de coupure pendant {duration} s, une requête toutes les {period} s.")
    print(">>> Coupez le Wi-Fi vers 30 s, puis remettez-le vers 90 s. <<<\n")
    client, rows, start = Client(url, 5), [], time.perf_counter()
    while (elapsed := time.perf_counter() - start) < duration:
        t0 = time.perf_counter()
        try:
            _, total, _, _ = client.predict(features)
            ok, detail = True, f"{total:.0f} ms"
        except Exception as error:
            ok, detail = False, f"{type(error).__name__}: {error}"
        rows.append({"t_s": round(elapsed, 1), "heure": f"{datetime.now():%H:%M:%S}",
                     "ok": int(ok), "detail": detail})
        print(f"t={elapsed:5.0f} s  {'OK   ' if ok else 'ÉCHEC'}  {detail}", flush=True)
        time.sleep(max(0, period - (time.perf_counter() - t0)))
    failed = [r["t_s"] for r in rows if not r["ok"]]
    summary = {"url": url, "requetes": len(rows), "echecs": len(failed),
               "premier_echec_s": failed[0] if failed else None,
               "dernier_echec_s": failed[-1] if failed else None}
    print(f"\n=== {len(failed)} échec(s) sur {len(rows)} requêtes ===")
    if failed:
        print(f"Aucune prédiction Cloud entre t={failed[0]:.0f} s et t={failed[-1]:.0f} s environ.")
    save("coupure", rows, summary)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Mesures S1 (Cloud)")
    p.add_argument("url")
    p.add_argument("-n", type=int, default=100, help="nombre de requêtes (100)")
    p.add_argument("--pause", type=float, default=0.5, help="secondes entre deux requêtes (0.5)")
    p.add_argument("--coupure", action="store_true", help="test sans Internet")
    p.add_argument("--duree", type=int, default=150, help="durée du test de coupure en s (150)")
    a = p.parse_args()
    if a.n < 2:
        p.error("-n doit valoir au moins 2")
    if a.coupure:
        run_outage(a.url, a.duree, 5)
    else:
        run_latency(a.url, a.n, a.pause)
