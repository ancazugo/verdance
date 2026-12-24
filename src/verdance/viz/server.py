"""Local HTTP server for the dashboard: static page, JSON API and vector tiles.

Routes:
    /                                 index.html
    /static/<file>                    front-end assets
    /api/catalog?lang=es-CO,en        layers, metrics, bounds and texts, in the first language there is
    /api/stats/<layer>/<metric>       legend stats (breaks, histogram)
    /api/feature/<layer>/<id>         all attributes of one building or unit
    /api/pixel/<lon>/<lat>            every satellite value at one place
    /tiles/<layer>/<metric>/<z>/<x>/<y>.pbf   (metric "_" for none, e.g. trees)
    /raster/<band>/<z>/<x>/<y>.png?c=&b=&m=&lo=&hi=   satellite pixels in the colours sent
"""

import mimetypes
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

from loguru import logger

from .explain import GROUPS, explain_study_canopy, level_label, present
from .raster_tiles import parse_ramp
from .store import _dumps_json
from .texts import LANGUAGES, pick_language, texts
from .tiles import MIN_ZOOM, TileStore

STATIC_DIR = Path(__file__).parent / "static"
_TILE = re.compile(r"^/tiles/([^/]+)/([^/]+)/(\d+)/(\d+)/(\d+)\.pbf$")
_STATS = re.compile(r"^/api/stats/([^/]+)/([^/]+)$")
_RASTER = re.compile(r"^/raster/([^/]+)/(\d+)/(\d+)/(\d+)\.png$")
_PIXEL = re.compile(r"^/api/pixel/(-?\d+(?:\.\d+)?)/(-?\d+(?:\.\d+)?)$")
_FEATURE = re.compile(r"^/api/feature/([^/]+)/(.+)$")


def _catalog_payload(store: TileStore, language: str) -> dict:
    """What the page needs to start: the store's facts, put into words in one language."""
    meta, t = store.meta, texts(language)
    t3_metric, spectral = meta.get("t3_metric"), meta.get("spectral")

    def worded(metrics: list[dict], record: dict | None = spectral) -> list[dict]:
        return [present(m, record, t3_metric, t) for m in metrics]

    layers = {
        name: {"label": t("ui.buildings") if name == "buildings" else level_label(name, info["label"], t), "metrics": worded(info["metrics"])}
        for name, info in meta["layers"].items()
    }
    satellite = meta.get("satellite")
    summary = meta.get("summary")
    if summary:
        canopy = summary["canopy_cover"]
        summary = summary | {"medians": worded(summary["medians"]), "canopy_cover": canopy and canopy | {
            "label": t("label.study_canopy"), "explain": explain_study_canopy(layers[canopy["layer"]]["label"], t),
        }}
    return {
        "language": language,
        "languages": LANGUAGES,
        "region": t("language.region"),
        "texts": t.page(),
        "study_area_name": meta["study_area_name"],
        "bounds": meta["bounds"],
        "layers": layers,
        "trees": meta.get("trees"),
        "parks": meta.get("parks"),
        "satellite": {"metrics": worded(satellite["metrics"], satellite["spectral"]), "bounds": satellite["bounds"]} if satellite else None,
        "groups": [t(f"group.{g}") for g in GROUPS],
        "summary": summary,
        "min_zoom": MIN_ZOOM,
    }


def make_handler(store: TileStore) -> type[BaseHTTPRequestHandler]:
    """Create a request handler class bound to `store`."""
    catalogs = {language: _dumps_json(_catalog_payload(store, language)).encode() for language in LANGUAGES}

    class Handler(BaseHTTPRequestHandler):
        server_version = "verdance-viz"

        def log_message(self, fmt, *args):  # route access logs through loguru at debug level
            logger.debug("dashboard: " + fmt % args)

        def _send(self, status: int, body: bytes = b"", ctype: str = "application/json", extra: dict | None = None):
            self.send_response(status)
            if body:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj) -> None:
            body = obj.encode() if isinstance(obj, str) else _dumps_json(obj).encode()
            self._send(200, body)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            raw_path, _, query = self.path.partition("?")
            try:
                if "\x00" in unquote(raw_path):
                    return self._send(400)
                if m := _TILE.match(raw_path):
                    layer, metric, z, x, y = m.groups()
                    self._tile(unquote(layer), unquote(metric), z, x, y)
                elif m := _RASTER.match(raw_path):
                    self._raster(unquote(m.group(1)), *(int(v) for v in m.groups()[1:]), query)
                elif m := _PIXEL.match(raw_path):
                    values = store.raster.pixel(float(m.group(1)), float(m.group(2))) if store.raster else None
                    self._json(values) if values is not None else self._send(404)
                elif raw_path == "/api/catalog":
                    wanted = parse_qs(query).get("lang", [""])[0]
                    self._send(200, catalogs[pick_language(wanted)])
                elif m := _STATS.match(raw_path):
                    layer, metric = (unquote(g) for g in m.groups())
                    stats = store.stats(layer, metric)
                    self._json(stats) if stats is not None else self._send(404)
                elif m := _FEATURE.match(raw_path):
                    layer, fid = (unquote(g) for g in m.groups())
                    if layer not in store.meta["layers"]:
                        return self._send(404)
                    feature = store.feature(layer, fid)
                    self._json(feature) if feature is not None else self._send(404)
                else:
                    self._static(unquote(raw_path))
            except KeyError:
                self._send(404)
            except ValueError:
                self._send(400)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:  # keep serving other requests
                logger.exception(f"dashboard: error serving {raw_path}: {e}")
                self._send(500)

        def _tile(self, layer, metric, z, x, y):
            if not store.has_layer(layer):
                return self._send(404)
            data = store.tile(layer, None if metric == "_" else metric, int(z), int(x), int(y))
            if data is None:
                return self._send(204)
            self._send(200, data, "application/vnd.mapbox-vector-tile", {"Content-Encoding": "gzip"})

        def _raster(self, band, z, x, y, query):
            if store.raster is None:
                return self._send(404)
            data = store.raster.tile(band, z, x, y, parse_ramp(query))
            self._send(200, data, "image/png") if data is not None else self._send(204)

        def _static(self, path):
            rel = "index.html" if path in ("", "/") else path.removeprefix("/static/")
            file = (STATIC_DIR / rel).resolve()
            if not file.is_relative_to(STATIC_DIR.resolve()) or not file.is_file():
                return self._send(404, b"not found", "text/plain")
            ctype = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            self._send(200, file.read_bytes(), ctype, {"Cache-Control": "no-cache"})

    return Handler


def serve(store: TileStore, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    """Serve the dashboard until interrupted."""
    try:
        httpd = ThreadingHTTPServer((host, port), make_handler(store))
    except OSError as e:
        raise SystemExit(
            f"dashboard: cannot bind {host}:{port} ({e}) — choose another with --port, or --port 0 to auto-pick a free one"
        ) from e
    httpd.daemon_threads = True
    url = f"http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{httpd.server_address[1]}/"
    logger.info(f"verdance viz running at {url} (Ctrl+C to stop)")
    timer = None
    if open_browser:
        timer = threading.Timer(0.5, webbrowser.open, [url])
        timer.start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("dashboard: stopped")
    finally:
        if timer is not None:
            timer.cancel()
        httpd.server_close()
        store.close()
