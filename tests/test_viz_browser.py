"""The dashboard in a real browser. Skipped unless Playwright and its Chromium are installed.

    PYTHONPATH=<playwright site-packages> PLAYWRIGHT_BROWSERS_PATH=<browsers> pytest tests/test_viz_browser.py

Nothing leaves the machine: requests to other hosts get an empty picture.
"""

import base64
import re
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

pytest.importorskip("duckdb")
sync_api = pytest.importorskip("playwright.sync_api")

from verdance.viz.catalog import build_catalog
from verdance.viz.server import make_handler
from verdance.viz.store import connect, ensure_store, read_meta
from verdance.viz.texts import LANGUAGES, texts
from verdance.viz.tiles import TileStore
from viz_fixtures import make_config, make_outputs, make_satellite, make_trees

PIXEL = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
AREA_GROUPS = ["Measured across the area", "Average of its buildings", "Share of its buildings"]
COLOURED = {"Buildings": "gp-buildings", "Areas": "gp-units-fill", "Satellite": "gp-satellite"}


def _serve(tmp_path_factory, satellite):
    base = tmp_path_factory.mktemp("viz")
    make_outputs(base, merged=True)
    if satellite:
        make_satellite(base)
    path = ensure_store(build_catalog(make_config(base, trees=make_trees(base / "trees.gpkg"))))
    con = connect(path, read_only=True)
    store = TileStore(path, read_meta(con))
    con.close()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/", server=server, store=store)


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    s = _serve(tmp_path_factory, satellite=True)
    yield s
    s.server.shutdown()
    s.store.close()


@pytest.fixture(scope="module")
def site_without_raster(tmp_path_factory):
    s = _serve(tmp_path_factory, satellite=False)
    yield s
    s.server.shutdown()
    s.store.close()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(args=["--use-gl=swiftshader", "--enable-unsafe-swiftshader"])
        except sync_api.Error as e:
            pytest.skip(f"no browser: {e}")
        yield b
        b.close()


def _open(browser, url, script=None, **options):
    context = browser.new_context(**{"viewport": {"width": 1440, "height": 900}, "locale": "en-GB", **options})
    if script:
        context.add_init_script(script)
    page = context.new_page()
    page.set_default_timeout(10_000)
    page.problems, page.asked = [], []
    page.on("console", lambda m: m.type in ("error", "warning") and "GPU stall" not in m.text and page.problems.append(m.text))
    page.on("pageerror", lambda e: page.problems.append(str(e)))
    page.on("request", lambda r: page.asked.append(r.url))

    def local_only(route):
        if route.request.url.startswith(url.split("?")[0]):
            route.continue_()
        else:
            route.fulfill(status=200, body=PIXEL, content_type="image/png")

    page.route("**/*", local_only)
    page.goto(url)
    _settle(page)
    return page


def _settle(page):
    # until the page's script has run, `map` is the element with that id
    page.wait_for_function("typeof map !== 'undefined' && map && typeof map.loaded === 'function' && map.loaded() && map.areTilesLoaded()")


@pytest.fixture
def page(browser, site):
    p = _open(browser, site.url)
    yield p
    p.context.close()


def _show(page, what):
    page.get_by_role("button", name=what, exact=True).click()
    _settle(page)


def _coloured(page):
    return [name for name, layer in COLOURED.items()
            if page.evaluate("id => !!map.getLayer(id) && map.getLayoutProperty(id, 'visibility') !== 'none'", layer)]


def _open_picker(page):
    page.locator("#metric-picker button").first.click()
    return page.get_by_role("listbox")


def _pick(page, label):
    _open_picker(page).get_by_role("option", name=label, exact=True).click()
    _settle(page)


def _click_map(page, dx=0, dy=0):
    box = page.locator("#map").bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2 + dx, box["y"] + box["height"] / 2 + dy)


def _tip(page):
    return page.get_by_role("tooltip")


def test_opens_on_areas_with_openstreetmap(page):
    assert page.locator("#show button[aria-pressed=true]").inner_text() == "Areas"
    assert page.locator("#unit-layer").input_value() == "TRACT"  # the finest census level
    assert page.locator("#basemap").input_value() == "osm"
    assert any("tile.openstreetmap.org" in u for u in page.asked)
    assert _coloured(page) == ["Areas"]


def test_only_the_shown_layer_is_coloured(page):
    for what in ("Satellite", "Buildings", "Areas"):
        _show(page, what)
        assert _coloured(page) == [what]
        assert page.locator("#unit-layer").is_visible() == (what == "Areas")
        assert page.locator("#panel .legend").count() == 1


def test_area_metrics_are_in_three_groups(page):
    box = _open_picker(page)
    assert box.locator(".picker-group").all_inner_texts() == AREA_GROUPS
    share = box.get_by_role("group", name=AREA_GROUPS[2]).get_by_role("option")
    assert share.count() == 4 and all("%" in t for t in share.all_inner_texts())


def test_bookkeeping_is_not_offered_but_is_under_more_figures(page):
    figure = page.evaluate("state.catalog.layers.TRACT.metrics.find(m => m.hidden).label")
    assert _open_picker(page).get_by_role("option", name=figure, exact=True).count() == 0
    page.keyboard.press("Escape")
    _click_map(page)
    details = page.locator("#details")
    details.locator("table").first.wait_for()
    assert details.locator(".group").all_inner_texts() == AREA_GROUPS
    more = details.locator("details", has_text="More figures")
    assert not more.get_by_text(figure, exact=True).is_visible()
    more.locator("summary").click()
    assert more.get_by_text(figure, exact=True).is_visible()


@pytest.mark.parametrize("how", ["hover", "focus", "tap"])
def test_metric_name_explains_itself(browser, site, how):
    page = _open(browser, site.url, has_touch=how == "tap")
    name = page.locator("#panel .legend-title .explained")
    assert not _tip(page).is_visible()
    {"hover": name.hover, "focus": name.focus, "tap": name.tap}[how]()
    _tip(page).wait_for()
    text = _tip(page).inner_text()
    expected = page.evaluate("metricInfo(state.units.layer, state.units.metric).explain")
    for part in ("what", "how", "source", "read"):
        assert expected[part] in text
    page.keyboard.press("Escape")
    assert not _tip(page).is_visible()
    page.context.close()


def test_a_tapped_explanation_stays_until_a_tap_elsewhere(browser, site):
    page = _open(browser, site.url, has_touch=True, viewport={"width": 390, "height": 844})
    page.locator("#panel .legend-title .explained").tap()
    _tip(page).wait_for()
    page.wait_for_timeout(600)
    box = _tip(page).bounding_box()
    assert box["x"] >= 0 and box["y"] >= 0 and box["x"] + box["width"] <= 390 and box["y"] + box["height"] <= 844
    page.locator("#masthead").tap()
    _tip(page).wait_for(state="hidden")
    page.context.close()


def test_names_are_explained_in_the_summary_and_the_popup(page):
    for name in ("Canopy cover", "3 · trees", "300 · park"):
        page.locator("#summary").get_by_text(name, exact=True).hover()
        _tip(page).wait_for()
        assert "study" in _tip(page).inner_text().lower()
        page.mouse.move(700, 700)
        _tip(page).wait_for(state="hidden")
    _click_map(page)
    page.locator("#details .explained").first.hover()
    _tip(page).wait_for()


def test_the_closed_picker_says_what_kind_of_number_is_shown(page):
    """An area's own canopy and its buildings' average must be told apart without hovering."""
    kind = page.locator("#metric-kind")
    _pick(page, page.evaluate("metricInfo('TRACT', 'canopy_cover').label"))
    assert kind.inner_text().lower() == "measured across the area"
    share = page.evaluate("metricInfo('TRACT', 'pct_meets_3_30_300').label")
    _pick(page, share)
    assert kind.inner_text().lower() == "share of its buildings"
    _show(page, "Satellite")
    assert kind.count() == 0  # every satellite figure is of one kind


def test_picker_works_by_keyboard(page):
    button = page.locator("#metric-picker button").first
    before = button.inner_text()
    button.focus()
    page.keyboard.press("Enter")
    page.get_by_role("listbox").wait_for()
    page.keyboard.press("Home")
    first = page.evaluate("document.getElementById(document.activeElement.getAttribute('aria-activedescendant')).textContent")
    _tip(page).wait_for()  # the highlighted option explains itself beside the list
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Escape")
    assert page.get_by_role("listbox").count() == 0 and button.inner_text() == before
    assert not _tip(page).is_visible()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Home")
    page.keyboard.press("Enter")
    page.wait_for_function("t => document.querySelector('#metric-picker button').textContent.includes(t)", arg=first)
    assert page.evaluate("document.activeElement === document.querySelector('#metric-picker button')")


@pytest.mark.parametrize("width, beside", [(1440, True), (390, False)])
def test_the_list_explains_its_current_metric_without_being_covered(browser, site, width, beside):
    page = _open(browser, site.url, viewport={"width": width, "height": 420})
    box = _open_picker(page)
    page.wait_for_timeout(300)  # the list scrolls to the current metric as it opens
    assert box.evaluate("e => e.scrollHeight > e.clientHeight")
    assert _tip(page).is_visible() == beside
    if beside:
        lst, tip = box.bounding_box(), _tip(page).bounding_box()
        assert tip["x"] >= lst["x"] + lst["width"] or tip["x"] + tip["width"] <= lst["x"]
    page.context.close()


def test_changing_level_keeps_the_metric_if_the_new_level_has_it(page):
    _pick(page, page.evaluate("metricInfo('TRACT', 'canopy_cover').label"))
    page.select_option("#unit-layer", "DIST")
    page.wait_for_function("state.units.layer === 'DIST' && state.units.stats && state.units.stats.n === 1")
    assert page.evaluate("state.units.metric") == "canopy_cover"


def test_satellite_palette_change_requests_new_colours(page):
    _show(page, "Satellite")
    asked = [u for u in page.asked if "/raster/NDVI/" in u]
    assert asked and "10 m squares" in page.locator("#panel .legend").inner_text()
    with page.expect_response(lambda r: "/raster/NDVI/" in r.url and "440154" in r.url) as r:
        _pick_palette(page, "Viridis")
    assert r.value.status in (200, 204)


BREWER = {
    "Sequential": "Blues Greens Greys Oranges Purples Reds BuGn BuPu GnBu OrRd PuBu PuBuGn PuRd RdPu YlGn YlGnBu YlOrBr YlOrRd".split(),
    "Diverging": "BrBG PiYG PRGn PuOr RdBu RdGy RdYlBu RdYlGn Spectral".split(),
    "Qualitative": "Accent Dark2 Paired Pastel1 Pastel2 Set1 Set2 Set3".split(),
}


def _open_palettes(page):
    if not page.locator("#palette-button").is_visible():
        page.locator("#panel summary", has_text="Colours and classes").click()
    page.locator("#palette-button").click()
    return page.get_by_role("listbox", name="Palette")


def _pick_palette(page, name):
    _open_palettes(page).get_by_role("option", name=name, exact=True).click()


def test_every_colorbrewer_palette_is_offered_with_its_colours(page):
    box = _open_palettes(page)
    offered = {g.get_attribute("aria-label"): g.get_by_role("option").all_inner_texts() for g in box.get_by_role("group").all()}
    offered["Sequential"] = [n for n in offered["Sequential"] if n not in ("Viridis", "Magma", "Cividis")]
    assert offered == BREWER
    assert box.locator(".picker-option .ramp-preview").count() == 38


def test_every_palette_has_a_colour_for_every_class(page):
    """ColorBrewer has a list of its own for each number of classes, and some stop at eight."""
    wrong = page.evaluate("""() => {
        const stats = { domain: [0, 100], pcts: Array.from({ length: 101 }, (_, i) => i), quantile: [], n: 101, null: 0 };
        const wrong = [];
        for (const name of Object.keys(PALETTES)) for (const better of ["high", "low", null]) for (const reverse of [false, true]) {
            const s = { ...target(1), palette: name, diverging: name, reverse };
            for (let k = 3; k <= 9; k++) for (const method of ["quantile", "equal", "jenks", "log"]) {
                const c = classify({ better, threshold: null }, stats, { ...s, method, k });
                const asked = Math.min(k, mostClasses(name));
                const own = colorbrewer[name] && colorbrewer[name][asked];
                const flipped = (better === "low") !== reverse;
                if (c.colors.length !== c.breaks.length + 1 || new Set(c.colors).size !== c.colors.length
                    || (method === "equal" && (c.colors.length !== asked || (own && String(flipped ? own.slice().reverse() : own) !== String(c.colors))))) wrong.push([name, better, reverse, k, method]);
            }
            for (const threshold of [1, 30, 99]) {
                const c = classify({ better, threshold }, stats, { ...s, method: "rule" });
                if (c.colors.length !== c.breaks.length + 1 || c.colors.some(x => !/^#[0-9a-f]{6}$/.test(x))) wrong.push([name, better, reverse, threshold]);
            }
            const c = classify({ better, threshold: null }, stats, { ...s, method: "rank" });
            if (c.stops.length !== c.colors.length) wrong.push([name, "rank"]);
        }
        return wrong;
    }""")
    assert wrong == []


def test_a_chosen_palette_colours_the_map_and_is_remembered(page):
    _pick(page, page.evaluate("metricInfo('TRACT', 'canopy_cover').label"))
    page.get_by_text("Colours and classes").click()
    page.get_by_label("How values are split into classes").select_option("equal")
    _pick_palette(page, "Set2")
    colours = page.evaluate("JSON.stringify(map.getPaintProperty('gp-units-fill', 'fill-color'))")
    assert page.evaluate("colorbrewer.Set2[3][0]") in colours
    assert page.evaluate("document.activeElement.id") == "palette-button"  # the keyboard stays where it was
    assert "no order" in page.locator("#panel").inner_text()
    assert page.get_by_label("Number of classes").locator("option").all_inner_texts()[-1] == "8"
    page.reload()
    _settle(page)
    assert page.evaluate("state.units.palette") == "Set2"


def test_opacity_is_set_and_remembered_for_each_layer(page):
    def set_to(value):
        page.get_by_role("slider", name="Opacity").evaluate("(e, v) => { e.value = v; e.dispatchEvent(new Event('input')); e.dispatchEvent(new Event('change')); }", value)

    painted = {"Areas": ("gp-units-fill", "fill-opacity"), "Buildings": ("gp-buildings", "fill-opacity"), "Satellite": ("gp-satellite", "raster-opacity")}
    values = {"Areas": 25, "Buildings": 50, "Satellite": 0}
    for show, value in values.items():
        _show(page, show)
        assert page.evaluate("([id, p]) => map.getPaintProperty(id, p)", painted[show]) == page.evaluate("state[shownTarget()].opacity")
        set_to(value)
        assert page.locator("#panel output").inner_text() == f"{value}%"
        assert page.evaluate("([id, p]) => map.getPaintProperty(id, p)", painted[show]) == value / 100
    page.reload()
    _settle(page)
    for show, value in values.items():
        _show(page, show)
        assert page.get_by_role("slider", name="Opacity").input_value() == str(value)
        assert page.evaluate("([id, p]) => map.getPaintProperty(id, p)", painted[show]) == value / 100
    assert page.problems == []


def test_the_opacity_slider_works_from_the_keyboard(page):
    slider = page.get_by_role("slider", name="Opacity")
    before = int(slider.input_value())
    slider.focus()
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("ArrowLeft")
    assert int(slider.input_value()) == before - 10 and page.evaluate("state[shownTarget()].opacity") == (before - 10) / 100


@pytest.mark.parametrize("method", ["quantile", "equal", "jenks", "log", "rank"])
def test_every_classification_draws_satellite_tiles(page, method):
    _show(page, "Satellite")
    page.locator("#panel summary", has_text="Colours and classes").click()
    page.get_by_label("How values are split into classes").select_option(method)
    page.wait_for_timeout(300)
    _settle(page)
    assert page.problems == []


def test_clicking_a_satellite_pixel_shows_its_values(page):
    _show(page, "Satellite")
    _click_map(page, dx=100)
    details = page.locator("#details")
    details.locator("table").first.wait_for()
    text = details.inner_text()
    assert "0.600" in text or "0.200" in text
    assert page.evaluate("state.catalog.satellite.metrics.every(m => document.querySelector('#details').textContent.includes(m.label))")


def test_without_a_raster_satellite_is_disabled_and_says_why(browser, site_without_raster):
    page = _open(browser, site_without_raster.url)
    assert page.get_by_role("button", name="Satellite", exact=True).is_disabled()
    assert page.get_by_text("This study has no satellite maps yet").is_visible()
    assert page.problems == []
    page.context.close()


def test_the_view_is_remembered_and_the_old_one_is_not(page):
    page.evaluate("localStorage.setItem('verdance-viz-view', JSON.stringify({area: 'Testville', basemap: 'esri', buildings: true}))")
    page.reload()
    _settle(page)
    assert page.locator("#basemap").input_value() == "osm"
    _show(page, "Satellite")
    _pick(page, "Open water (NDWI)")
    page.reload()
    _settle(page)
    assert _coloured(page) == ["Satellite"]
    assert "NDWI" in page.locator("#metric-picker button").first.inner_text()


def test_filtering_the_legend_fades_satellite_values_outside_it(page):
    _show(page, "Satellite")
    page.locator("#panel .hist").scroll_into_view_if_needed()
    box = page.locator("#panel .hist").bounding_box()
    with page.expect_response(lambda r: "/raster/NDVI/" in r.url and "lo=" in r.url) as r:
        page.mouse.move(box["x"] + box["width"] * 0.6, box["y"] + 20)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.95, box["y"] + 20)
        page.mouse.up()
    assert r.value.ok


def test_no_console_errors_while_switching_everything(page):
    for what in ("Buildings", "Areas", "Satellite"):
        _show(page, what)
        names = _open_picker(page).get_by_role("option").all_inner_texts()
        page.keyboard.press("Escape")
        for name in names:
            _pick(page, name)
    page.locator("summary", has_text="Map layers").click()
    page.check("#show-parks")
    page.check("#show-trees")
    page.locator("#outlines input").first.check()
    page.select_option("#basemap", "paper")
    _show(page, "Buildings")
    # the new basemap brings the layers back with it, a moment after the old map says it is ready
    page.wait_for_function("map.getLayer('gp-buildings') && map.getLayoutProperty('gp-buildings', 'visibility') !== 'none'")
    assert _coloured(page) == ["Buildings"]
    assert page.problems == []


ENGLISH_ONLY = re.compile(r"\b(the|of|with|buildings?|areas|trees?|meets?|parks?|within|from|no data|colours?)\b", re.I)


def _every_view(page, t):
    """Walk through the dashboard, stopping with each list, pop-up and explanation open."""
    page.locator("#map-layers summary").click()
    page.check("#show-parks")
    page.check("#show-trees")
    for what, layers in (("ui.buildings", ["gp-buildings", "gp-parks", "gp-trees"]), ("ui.areas", ["gp-units-fill"]), ("ui.satellite", [])):
        _show(page, t(what))
        page.locator("#panel summary").click() if what == "ui.buildings" else None
        _open_picker(page)
        yield what, "list"
        page.keyboard.press("Escape")
        page.locator("#palette-button").click()
        yield what, "palettes"
        page.keyboard.press("Escape")
        for layer in layers or ["pixel"]:
            page.evaluate("""l => l === "pixel" ? showPixel({lng: -0.126, lat: 51.504})
                : showDetails(map.queryRenderedFeatures({layers: [l]})[0])""", layer)
            page.locator("#details table").first.wait_for()
            if page.locator("#details details summary").count():
                page.locator("#details details summary").click()
            if page.locator("#details .explained").count():
                row = page.locator("#details .explained").first
                row.scroll_into_view_if_needed()  # scrolling closes an explanation, so let it finish
                page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
                row.hover()
                _tip(page).wait_for()
            yield what, layer
            page.mouse.move(5, 5)
            page.locator("#details-close").click()


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("language", [x for x in LANGUAGES if x != "en"])
def test_every_view_is_in_the_chosen_language_and_fits(browser, site, language, width):
    page = _open(browser, f"{site.url}?lang={language}", viewport={"width": width, "height": 900})
    t = texts(language)
    assert page.evaluate("document.documentElement.lang") == language
    for view in _every_view(page, t):
        shown = page.evaluate("""() => {
            const own = [...document.querySelectorAll('body *:not(script):not(option):not(.maplibregl-ctrl-attrib *)')].filter(e => e.offsetParent || e.closest('#tip:not([hidden])'));
            const words = own.flatMap(e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).concat(e.title || [], e.getAttribute('aria-label') || []));
            const clipped = [...document.querySelectorAll('button, .label, .bars > span, .rule-head > span, .picker-option, #details td, .legend-foot span, dt, summary')]
              .filter(e => e.offsetParent && e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).display !== 'inline').map(e => e.textContent);
            const wide = ['#sidebar', '#summary', '#details'].filter(s => { const e = document.querySelector(s); return e.offsetParent && e.scrollWidth > e.clientWidth + 1; });
            return { words, clipped, wide };
        }""")
        left = [w for w in shown["words"] if ENGLISH_ONLY.search(w) and "Big Park" not in w]
        assert not left, (view, left)
        assert not shown["clipped"] and not shown["wide"], (view, shown["clipped"], shown["wide"])
    assert page.problems == []
    page.context.close()


def test_the_browsers_language_is_used_and_another_can_be_chosen(browser, site):
    page = _open(browser, site.url, locale="pt-BR")
    assert page.locator("#language").input_value() == "pt"
    _show(page, "Edifícios")
    page.locator("#map-layers summary").click()
    page.select_option("#basemap", "paper")
    place = page.evaluate("map.jumpTo({center: [-0.12, 51.503], zoom: 15}), location.hash")
    with page.expect_navigation():
        page.select_option("#language", "it")
    _settle(page)
    assert page.locator("#show button[aria-pressed=true]").inner_text() == "Edifici"
    assert page.locator("#basemap").input_value() == "paper" and page.evaluate("location.hash") == place
    page.goto(site.url)
    _settle(page)
    assert page.locator("#language").input_value() == "it"  # remembered
    page.context.close()


def test_a_link_can_name_the_language_without_changing_the_readers_choice(browser, site):
    page = _open(browser, site.url)
    with page.expect_navigation():
        page.select_option("#language", "fr")
    page.goto(f"{site.url}?lang=es")
    _settle(page)
    assert page.locator("#language").input_value() == "es"
    with page.expect_navigation():
        page.select_option("#language", "it")
    assert "lang=" not in page.url
    page.context.close()


def test_the_language_can_be_changed_when_the_browser_remembers_nothing(browser, site):
    blocked = "Object.defineProperty(window, 'localStorage', { get() { throw new Error('blocked'); } })"
    page = _open(browser, site.url, script=blocked)
    for code in ("es", "it"):  # the second choice replaces the first in the address
        with page.expect_navigation():
            page.select_option("#language", code)
        _settle(page)
        assert page.locator("#language").input_value() == code
    page.context.close()


def test_a_bar_says_how_many_buildings_meet_that_part(browser, site):
    page = _open(browser, site.url)
    title = page.locator("#summary .bar").first.get_attribute("title")
    assert re.fullmatch(r"Meet it: \d+ of the \d+ buildings with a result", title), title
    page.context.close()


@pytest.mark.parametrize("locale, language, number, share", [
    ("en-GB", "en", "12,345.6", "41.0%"), ("es-CO", "es", "12.345,6", "41,0%"), ("es-MX", "es", "12,345.6", "41.0%"), ("fr-FR", "fr", "12\u202f345,6", "41,0\u00a0%"),
    ("de-DE", "en", "12,345.6", "41.0%"), ("pt-BR", "pt", "12.345,6", "41,0%"), ("it-IT", "it", "12.345,6", "41,0%"),
])
def test_numbers_are_written_as_the_reader_writes_them(browser, site, locale, language, number, share):
    page = _open(browser, site.url, locale=locale)
    assert page.locator("#language").input_value() == language
    assert page.evaluate("fixed(12345.6, 1)") == number
    assert page.evaluate("percent(41)") == share
    page.context.close()
