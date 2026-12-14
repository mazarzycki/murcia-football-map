#!/usr/bin/env python3
"""Upgrade approximate pins in clubs.json to real ground locations, using OpenStreetMap.

For every club whose pin is an approximate locality, this script asks the public
Nominatim geocoder (https://nominatim.openstreetmap.org) for:

  1. the ground by name, e.g. "Nicolás de las Peñas, Bullas"
  2. the ground's street address, when clubs.json has one

and keeps the best answer:

  ground  an OSM sports feature (stadium, pitch, sports centre)  -> applied
  house   an exact address point or building                     -> applied
  street  only the street (common with "s/n" addresses)          -> applied with --include-street

A match is held back for review when the ground's name doesn't match well, the OSM
place is clearly not a football ground (a swimming pool, a bullring, tennis courts...)
or the point is far from the current pin. Review rows are listed in the report with an
OSM link, and you can apply them by club id with --accept.

Applied clubs become exact pins:  precision: "stadium"  and  coordinateSource: <OSM
object link>, so the source link shows the pin came from OpenStreetMap.

Nominatim usage policy: https://operations.osmfoundation.org/policies/nominatim/
  - at most 1 request per second, single thread (this script waits 1.1 s)
  - a User-Agent that identifies the app: the script sends its own, with the repo link.
    An email is optional: --contact adds one so the operators can reach you, which the
    API docs suggest for large numbers of requests
  - cache results (every answer is stored in the cache file; reruns are free)
  - small one-off jobs only: don't schedule this or run it on every deploy
  - results are OSM data (ODbL): keep the OpenStreetMap attribution on the map

Usage (from the repo root):
  python3 tools/geocode_grounds.py                                       # dry run + report
  python3 tools/geocode_grounds.py --write                               # apply confident matches
  python3 tools/geocode_grounds.py --offline --write --accept 16,70      # also apply reviewed rows, from cache
  python3 tools/geocode_grounds.py --contact you@example.com             # optional: include a contact email

Standard library only, Python 3.9+.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENDPOINT = "https://nominatim.openstreetmap.org/search"
APP = "murcia-football-map-geocoder/1.0"
APP_URL = "https://github.com/mazarzycki/murcia-football-map"
# Region of Murcia, with a margin: left,top,right,bottom (lon,lat,lon,lat)
VIEWBOX = "-2.40,38.80,-0.60,37.30"
MIN_INTERVAL = 1.1  # seconds between live requests

SPORT_TYPES = {"stadium", "pitch", "sports_centre", "sports_hall", "track"}
KIND_RANK = {"ground": 0, "house": 1, "street": 2}
# Words that don't identify a particular ground
GENERIC = {
    "campo", "estadio", "municipal", "polideportivo", "complejo", "deportivo", "deportiva",
    "ciudad", "futbol", "de", "del", "la", "el", "los", "las", "y",
}
# Words in an OSM name that mean the place is some other kind of venue, even when OSM
# tags it as a stadium or sports centre: 'Plaza de Toros La Caverina', 'Piscina municipal'
NOT_FOOTBALL = {
    "piscina", "piscinas", "toros", "tenis", "padel", "pabellon", "fronton", "golf",
    "petanca", "skate", "baloncesto", "gimnasio",
}
ABBREVIATIONS =[(r"\bAvda\.?\s", "Avenida "), (r"\bCtra\.?\s", "Carretera "), (r"\bC/\s*", "Calle ")]


# ---------- text and geometry helpers ----------

def fold(text: str) -> str:
    """Lowercase and strip accents: 'Peñas' -> 'penas'."""
    decomposed = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn").lower()


def tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", fold(text)))


def name_score(stadium: str, osm_name: str) -> float:
    """Share of the ground's distinctive words found in the OSM name (0..1).

    A generic ground name like 'Polideportivo Municipal' has no distinctive words, scores 0
    and so always goes to review.
    """
    wanted = tokens(stadium) - GENERIC
    if not wanted:
        return 0.0
    return len(wanted & tokens(osm_name)) / len(wanted)


def km_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def name_variants(stadium: str) -> list[str]:
    """'Polideportivo Municipal / Las Colonias' -> both halves; drop '(nicknames)'."""
    out: list[str] = []
    for part in re.split(r"\s+/\s+", stadium or ""):
        part = re.sub(r"\s*\([^)]*\)", "", part).strip()
        if part and part not in out:
            out.append(part)
    return out


def clean_address(address: str, locality: str) -> str:
    first = re.split(r"\s+/\s+", address)[0]          # 'Avda. X / Carril Y, Z' -> 'Avda. X'
    if "," not in first and "," in address:
        first += address[address.index(","):]
    text = re.sub(r"\bs/?n\b\.?", "", first, flags=re.I)  # 'sin número' only confuses the geocoder
    for pattern, full in ABBREVIATIONS:
        text = re.sub(pattern, full, text)
    text = re.sub(r"\s+,", ",", re.sub(r"\s{2,}", " ", text)).strip(" ,")
    if fold(locality) not in fold(text):
        text += f", {locality}"
    return text


def classify(result: dict) -> str | None:
    category, kind = result.get("category"), result.get("type")
    if (category == "leisure" and kind in SPORT_TYPES) or (category == "building" and kind in SPORT_TYPES):
        return "ground"
    if kind == "house" or category == "building" or result.get("addresstype") in {"house", "building"}:
        return "house"
    if category == "highway":
        return "street"
    return None  # a village, district or area: no better than the current pin


def user_agent(contact: str | None) -> str:
    """'app/1.0 (+repo link)', with '; email' inside the brackets when one is given."""
    return f"{APP} (+{APP_URL}" + (f"; {contact}" if contact else "") + ")"


def osm_link(result: dict) -> str | None:
    kind, oid = result.get("osm_type"), result.get("osm_id")
    if kind in {"node", "way", "relation"} and oid:
        return f"https://www.openstreetmap.org/{kind}/{oid}"
    return None


# ---------- Nominatim client with cache and rate limit ----------

class Nominatim:
    def __init__(self, cache_path: Path, contact: str | None, offline: bool):
        self.cache_path = cache_path
        self.cache: dict[str, list] = json.loads(cache_path.read_text("utf-8")) if cache_path.exists() else {}
        self.contact = contact
        self.offline = offline
        self.last_request = 0.0
        self.live_requests = 0
        self.missing = 0

    def search(self, q: str) -> list[dict]:
        params = {"q": q, "format": "jsonv2", "countrycodes": "es", "viewbox": VIEWBOX,
                  "bounded": 1, "limit": 5, "accept-language": "es"}
        key = f"{ENDPOINT}?{urllib.parse.urlencode(params)}"  # cache key leaves out your email
        url = f"{key}&{urllib.parse.urlencode({'email': self.contact})}" if self.contact else key
        if key in self.cache:
            return self.cache[key]
        if self.offline:
            self.missing += 1
            return []
        results = self.fetch(url)
        if results is not None:
            self.cache[key] = results
            self.cache_path.write_text(json.dumps(self.cache, ensure_ascii=False, indent=1) + "\n", "utf-8")
        return results or []

    def fetch(self, url: str) -> list[dict] | None:
        wait = MIN_INTERVAL - (time.monotonic() - self.last_request)
        if wait > 0:
            time.sleep(wait)
        self.last_request = time.monotonic()
        self.live_requests += 1
        request = urllib.request.Request(url, headers={"User-Agent": user_agent(self.contact)})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as err:
            if err.code in {403, 429}:
                sys.exit(f"Nominatim refused the request (HTTP {err.code}). Stop and check the usage policy: "
                         "https://operations.osmfoundation.org/policies/nominatim/ . Answers so far are cached.")
            print(f"  ! HTTP {err.code} for {url}", file=sys.stderr)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            print(f"  ! {err} for {url}", file=sys.stderr)
        return None  # not cached, so a rerun tries again


# ---------- matching ----------

def candidates_for(club: dict, api: Nominatim) -> list[dict]:
    locality = club.get("pinLocality") or club.get("city") or club["municipality"]
    found: list[dict] = []
    queries = [(f"{variant}, {locality}", "name") for variant in name_variants(club.get("stadium") or "")]
    if club.get("address"):
        queries.append((clean_address(club["address"], locality), "address"))
    for query, source in queries:
        for result in api.search(query):
            kind = classify(result)
            if kind is None or (source == "name" and kind != "ground"):
                continue  # a name search that lands on 'Calle Juan Cayuela' is not the ground
            lat, lon = float(result["lat"]), float(result["lon"])
            found.append({
                "kind": kind, "query": query, "lat": round(lat, 6), "lon": round(lon, 6),
                "km": km_between(club["lat"], club["lon"], lat, lon),
                "score": name_score(club.get("stadium") or "", result.get("name") or ""),
                "osm": osm_link(result), "osm_name": result.get("name") or "",
                "display": result.get("display_name") or "",
            })
    return found


def judge(match: dict, max_km: float) -> list[str]:
    flags = []
    if match["km"] > max_km:
        flags.append(f"far ({match['km']:.1f} km)")
    if match["kind"] == "ground" and match["score"] < 0.5:
        flags.append("name differs" if match["osm_name"] else "unnamed in OSM")
    if tokens(match["osm_name"]) & NOT_FOOTBALL:
        flags.append("not a football ground")
    if not match["osm"]:
        flags.append("no OSM id")
    return flags


def best(found: list[dict], max_km: float) -> dict | None:
    for match in found:
        match["flags"] = judge(match, max_km)
    found.sort(key=lambda m: (len(m["flags"]) > 0, KIND_RANK[m["kind"]], -m["score"], m["km"]))
    return found[0] if found else None


# ---------- main ----------

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--contact", help="optional email sent to Nominatim so its operators can reach you")
    ap.add_argument("--write", action="store_true", help="update clubs.json (default: dry run)")
    ap.add_argument("--include-street", action="store_true", help="also apply street-only matches")
    ap.add_argument("--accept", default="", help="club ids to apply even though flagged for review, e.g. 16,70")
    ap.add_argument("--max-km", type=float, default=5.0, help="flag matches farther than this from the current pin")
    ap.add_argument("--offline", action="store_true", help="use cached answers only, no requests")
    ap.add_argument("--data", type=Path, default=HERE.parent / "clubs.json")
    ap.add_argument("--cache", type=Path, default=HERE / "nominatim-cache.json")
    ap.add_argument("--report", type=Path, default=HERE / "geocode-report.csv")
    args = ap.parse_args()
    if args.contact is not None and "@" not in args.contact:
        ap.error("--contact must be an email address, e.g. --contact you@example.com (or leave it out)")
    accept = {int(x) for x in re.findall(r"\d+", args.accept)}
    allowed = {"ground", "house"} | ({"street"} if args.include_street else set())

    clubs = json.loads(args.data.read_text("utf-8"))
    api = Nominatim(args.cache, args.contact, args.offline)
    todo = [c for c in clubs if c.get("precision") == "locality"]
    print(f"{len(todo)} clubs have an approximate pin. Cached answers are reused; new requests run at 1 per second.")

    rows, applied = [], 0
    for n, club in enumerate(todo, 1):
        print(f"[{n}/{len(todo)}] {club['name']} · {club.get('stadium')}", flush=True)
        match = best(candidates_for(club, api), args.max_km)
        if match is None:
            decision = "no match"
        elif club["id"] in accept or (match["kind"] in allowed and not match["flags"]):
            decision = "apply"
        else:
            decision = "review"
        if decision == "apply" and args.write:
            club.update(lat=match["lat"], lon=match["lon"], precision="stadium", coordinateSource=match["osm"])
            applied += 1
        m = match or {}
        rows.append({
            "id": club["id"], "club": club["name"], "ground": club.get("stadium"), "decision": decision,
            "kind": m.get("kind", ""), "flags": "; ".join(m.get("flags", [])),
            "km_from_old_pin": f"{m['km']:.2f}" if m else "", "osm_name": m.get("osm_name", ""),
            "osm_link": m.get("osm", ""), "lat": m.get("lat", ""), "lon": m.get("lon", ""),
            "osm_address": m.get("display", ""), "query": m.get("query", ""),
        })

    with args.report.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]) if rows else ["id"])
        writer.writeheader()
        writer.writerows(rows)

    counts = {d: sum(r["decision"] == d for r in rows) for d in ("apply", "review", "no match")}
    print(f"\nLive requests: {api.live_requests}" + (f" · not in cache: {api.missing}" if args.offline else ""))
    print(f"Ready to apply: {counts['apply']} · to review: {counts['review']} · no match: {counts['no match']}")
    for r in rows:
        if r["decision"] == "review":
            print(f"  review id {r['id']:>3}  {r['club']}: {r['kind']}, {r['flags'] or 'street only'}  {r['osm_link']}")
    print(f"Report: {args.report}")

    if args.write and applied:
        tmp = args.data.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(clubs, ensure_ascii=False, indent=2) + "\n", "utf-8")
        tmp.replace(args.data)
        print(f"Updated {applied} clubs in {args.data}")
    elif not args.write:
        print("Dry run: clubs.json not changed. Add --write to apply.")


if __name__ == "__main__":
    main()
