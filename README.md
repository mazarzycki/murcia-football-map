# Murcia Football Atlas

Interactive static website covering the 101 teams in the supplied Murcia 2026/27 football directory. Includes 80 first teams and 21 reserve teams. All original directory fields are retained in the data.

## Run locally

Serve this directory over HTTP so the page can load `clubs.json`. Run `python3 -m http.server 8080` in this directory and open `http://localhost:8080`. Opening `index.html` as a local file will not load the club directory.

## Host on a server

Copy `index.html`, `editor.html`, `clubs.json`, and the `vendor` folder into the same directory on any static web root (Nginx, Apache, GitHub Pages or another static host). No build step, database, API key or backend required. The page loads club records from `clubs.json`. Leaflet 1.9.4 and Leaflet.markercluster 1.5.3 are stored in `vendor`, and the map uses OpenStreetMap raster tiles. Map tiles need an internet connection. Club details remain available if the map fails to load, as long as `clubs.json` is served with the page. For substantial public traffic, use a suitable tile provider and comply with its terms; see https://operations.osmfoundation.org/policies/tiles/.

## Data and limitations

- `clubs.json`: club directory, including coordinates and source URLs. The map reads this file on load.
- `editor.html`: add, change, duplicate, or delete clubs in the browser, then download `clubs.json` and replace the file here. The editor keeps unsaved work in the browser and does not change the published file by itself. It is not linked from the map. Open it at `http://localhost:8080/editor.html`.
- `index.html`: static site in English and Spanish. Division filters and the map legend are built from the levels in `clubs.json`. A legend row filters that division. A link can open one club (`#club=2`) or one division (`#level=5`).
- `vendor`: Leaflet and Leaflet.markercluster, so the map libraries load with the site.
- Pins come in two kinds (`precision` in `clubs.json`). A `stadium` pin is the ground's exact location, and `coordinateSource` says where it came from: a page that published the stadium's coordinates, or the OpenStreetMap object found by `tools/geocode_grounds.py`. Stadium pins are used only when such a source is on record. Other pins are `locality`: approximate localities, including some grounds outside a club's home locality, and many are not independently verified. Several teams can share one ground; clustered pins separate at high zoom. The map search link is a search query, not a verified navigation endpoint.
- Addresses are stored when a published source was found. Grounds without that source have no street address. Websites and notes are kept only when they were in the original directory. Only senior men's teams from that directory are included.
- Season snapshot: 2026/27, based on the spreadsheet prepared 12 December 2026. No automatic updates or geocoding requests.

## Upgrading approximate pins

`tools/geocode_grounds.py` looks up each approximate pin's ground in OpenStreetMap through the public Nominatim geocoder, by ground name and by street address. Python 3.9+, standard library only.

```
python3 tools/geocode_grounds.py                                    # dry run, writes tools/geocode-report.csv
python3 tools/geocode_grounds.py --write                            # apply confident matches to clubs.json
python3 tools/geocode_grounds.py --offline --write --accept 16,70   # also apply reviewed rows, from the cache
```

Confident matches (an OSM sports ground with a matching name, or an exact address point, close to the old pin) are applied: they become `stadium` pins with the OSM link as `coordinateSource`. Street-only matches, name mismatches, places that are not football grounds (a swimming pool, a bullring) and far-away points are listed for review with an OSM link; apply them by club id with `--accept`, or street-only matches with `--include-street`.

To check the held-back matches, serve this folder (see "Run locally") and open `http://localhost:8080/tools/review.html`. It reads `tools/geocode-report.csv` and shows each flagged ground on a small map next to the current pin, with links to the OSM object, a satellite view and a ground search. Mark each one Accept or Skip; the page builds the `--accept` command for the ones you accepted and keeps your choices in the browser.

Follow the [Nominatim usage policy](https://operations.osmfoundation.org/policies/nominatim/): the script sends at most one request per second, identifies itself with a User-Agent that names the app and links this repository, and caches every answer in `tools/nominatim-cache.json`, so reruns send no requests. An email is optional: `--contact you@example.com` adds one so Nominatim's operators can reach you, which their API docs suggest for large numbers of requests. The email is not stored in the cache. The script is for small one-off runs, not for scheduled jobs or every deploy. Results are OpenStreetMap data (ODbL), so keep the OSM attribution on the map.
