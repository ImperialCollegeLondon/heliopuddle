"""The M6 UI against the built image: Overview, Files with the inspector, the file page,
typeahead search, a run with JavaScript off, and screenshots at desktop and phone widths.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Locator, Page, Route, expect

from heliopuddle.client import HelioPuddleClient

from .conftest import GAP_FILE
from .harness import REPORTS, HpContainer

SHOTS = REPORTS / "screenshots"
DESKTOP = {"width": 1440, "height": 900}
PHONE = {"width": 390, "height": 844}


def shoot(page: Page, name: str) -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)


def no_page_scroll(page: Page) -> None:
    """Wide content scrolls in its own box, never the page (UI-09)."""
    width = page.evaluate("document.documentElement.scrollWidth")
    viewport = page.evaluate("window.innerWidth")
    assert width <= viewport, (width, viewport)


def add(client: HelioPuddleClient, tmp_path: Path, path: str, text: str) -> int:
    local = tmp_path / Path(path).name
    local.write_text(text)
    return client.add_file(local, path).id


@pytest.mark.req("UI-01", "UI-09", "UI-11")
def test_home_redirects_to_the_overview_with_the_shell_and_figures(
    hp_container: HpContainer, hp_client: HelioPuddleClient, browser: Browser, tmp_path: Path
) -> None:
    add(hp_client, tmp_path, "e2e/ui/overview/listed.csv", "a,b\n1,2\n")
    for name, viewport in (("m6-overview", DESKTOP), ("m6-overview-phone", PHONE)):
        page = browser.new_page(viewport=viewport)
        try:
            page.goto(f"{hp_container.base_url}/")
            if page.locator(".project-grid").count():  # more than one project: pick ours
                page.locator(f'a.project-card[href$="/projects/{hp_container.project}"]').click()
            expect(page).to_have_url(re.compile(rf"/projects/{hp_container.project}$"))
            expect(page.get_by_role("heading", name="Overview")).to_be_visible()
            expect(page.locator("table.heatmap")).to_contain_text("primary")
            expect(page.get_by_text("listed.csv").first).to_be_visible(timeout=15_000)
            tabs = page.get_by_role("navigation", name="Project")
            for tab in ("Overview", "Files", "Storage", "Rules"):
                expect(tabs.get_by_role("link", name=tab)).to_be_visible()
            expect(page.locator(".ptabs a[aria-current=page]")).to_have_text("Overview")
            no_page_scroll(page)
        finally:
            shoot(page, name)
            page.close()


@pytest.mark.req("UI-02", "UI-06", "UI-12")
def test_files_views_filters_and_the_inspector(
    hp_container: HpContainer, hp_client: HelioPuddleClient, browser: Browser, tmp_path: Path
) -> None:
    add(hp_client, tmp_path, "e2e/ui/inspect/detail_v001.csv", "a,b\n1,2\n")
    second = add(hp_client, tmp_path, "e2e/ui/inspect/detail_v002.csv", "a,b\n3,4\n")
    base = f"{hp_container.base_url}/projects/{hp_container.project}"
    page = browser.new_page(viewport=DESKTOP)
    try:
        page.goto(f"{base}/files?path=e2e/ui/inspect/**")
        chips = page.locator(".chips")
        expect(chips.get_by_role("link", name=re.compile("Remove filter Path"))).to_be_visible()
        rows = page.locator("table.ft tbody tr")
        expect(rows).to_have_count(2)
        expect(page.locator("table.ft thead")).to_contain_text("primary")

        page.locator(".vtabs a", has_text="Latest").click()
        expect(page).to_have_url(re.compile(r"view=latest"))
        expect(rows).to_have_count(1)

        # with JavaScript, choosing a row opens the inspector without a reload
        rows.first.locator("td").nth(2).click()
        inspector = page.locator("#inspector")
        expect(inspector).to_be_visible()
        expect(inspector).to_contain_text("detail_v002.csv")
        expect(page).to_have_url(re.compile(rf"file={second}"))
        expect(inspector.locator(".timeline li")).to_have_count(2)
        expect(inspector.locator(".copy-card")).to_contain_text("primary")
        shoot(page, "m6-files-inspector")

        # the inspector closes in place too
        inspector.locator("[data-close]").click()
        expect(inspector).to_be_hidden()
        expect(page).not_to_have_url(re.compile(r"file="))

        # the path link opens the inspector; "Open page" goes to the file page
        page.get_by_role("link", name="e2e/ui/inspect/detail_v002.csv").click()
        expect(inspector).to_be_visible()
        inspector.get_by_role("link", name=re.compile("Open page")).click()
        expect(page.locator("h1")).to_contain_text("detail_v002.csv")
        history = page.locator("table.versions")
        expect(history.get_by_role("link", name="e2e/ui/inspect/detail_v001.csv")).to_be_visible()
        expect(history.locator("tr.current")).to_contain_text("latest")
        shoot(page, "m6-file-page")
    finally:
        page.close()


@pytest.mark.req("UI-12", "UI-09")
def test_files_with_inspector_at_phone_width(
    hp_container: HpContainer, hp_client: HelioPuddleClient, browser: Browser, tmp_path: Path
) -> None:
    file_id = add(hp_client, tmp_path, "e2e/ui/phone/narrow.csv", "x\n")
    page = browser.new_page(viewport=PHONE)
    try:
        page.goto(f"{hp_container.base_url}/projects/{hp_container.project}/files?file={file_id}")
        expect(page.locator("#inspector")).to_contain_text("narrow.csv")
        no_page_scroll(page)
    finally:
        shoot(page, "m6-files-phone")
        page.close()


@pytest.mark.req("UI-12")
def test_the_path_column_can_be_resized_and_keeps_the_file_name(
    hp_container: HpContainer, hp_client: HelioPuddleClient, browser: Browser, tmp_path: Path
) -> None:
    folder = "e2e/ui/wide/" + "/".join(f"level-{n:02d}-with-a-long-folder-name" for n in range(6))
    name = "a_file_name_that_should_stay_readable_v001.csv"
    add(hp_client, tmp_path, f"{folder}/{name}", "x\n")
    page = browser.new_page(viewport=DESKTOP)
    width = lambda: page.eval_on_selector("th.col-path", "e => e.getBoundingClientRect().width")  # noqa: E731
    clipped = lambda part: page.eval_on_selector(  # noqa: E731
        f"table.ft tbody .path-link .{part}", "e => e.scrollWidth > e.clientWidth"
    )
    try:
        page.goto(
            f"{hp_container.base_url}/projects/{hp_container.project}/files?path=e2e/ui/wide/**"
        )
        expect(page.get_by_role("link", name=f"{folder}/{name}", exact=True)).to_be_visible()
        assert clipped("dir") and not clipped("name")  # the folder shortens first

        handle = page.get_by_role("separator", name="Path column width")
        box = handle.bounding_box()
        assert box is not None
        before = width()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        page.mouse.move(box["x"] - 200, box["y"] + box["height"] / 2, steps=5)
        page.mouse.up()
        assert width() < before - 150

        handle.dblclick()  # fits the longest path
        assert not clipped("dir") and not clipped("name")
        fitted = width()
        page.reload()
        assert abs(width() - fitted) < 2  # remembered

        handle.focus()
        page.keyboard.press("ArrowLeft")
        assert width() < fitted
    finally:
        page.close()


@pytest.mark.req("UI-14")
def test_typeahead_shows_matches_as_you_type(
    hp_container: HpContainer, hp_client: HelioPuddleClient, browser: Browser, tmp_path: Path
) -> None:
    file_id = add(hp_client, tmp_path, "e2e/ui/search/typeahead_target.csv", "t\n")
    page = browser.new_page(viewport=DESKTOP)
    try:
        page.goto(f"{hp_container.base_url}/projects/{hp_container.project}/files")
        box = page.locator("#hp-search")
        box.click()
        box.press_sequentially("typeahead_tar", delay=30)
        suggestions = page.locator("#hp-suggest")
        expect(suggestions).to_be_visible()
        option = suggestions.get_by_role("option").first
        expect(option).to_contain_text("typeahead_target.csv")
        shoot(page, "m6-typeahead")
        box.press("ArrowDown")
        box.press("Enter")
        expect(page).to_have_url(re.compile(rf"/files/{file_id}$"))
        # submitting the box goes to the results page, grouped by project
        page.locator("#hp-search").fill("typeahead_target")
        page.locator("#hp-search").press("Enter")
        expect(page).to_have_url(re.compile(r"/search\?q=typeahead_target"))
        expect(page.locator(".result-group")).to_contain_text(hp_container.project)
    finally:
        page.close()


@pytest.mark.req("UI-09", "UI-06", "UI-14")
def test_the_basics_work_with_javascript_off(
    hp_container: HpContainer, hp_client: HelioPuddleClient, browser: Browser, tmp_path: Path
) -> None:
    file_id = add(hp_client, tmp_path, "e2e/ui/nojs/plain.csv", "p\n")
    context = browser.new_context(java_script_enabled=False, viewport=DESKTOP)
    page = context.new_page()
    base = f"{hp_container.base_url}/projects/{hp_container.project}"
    try:
        page.goto(f"{base}/files")
        # a filter chip is a <details> with a GET form
        page.locator("summary", has_text="+ Path").click()
        page.locator('input[name="path"]').fill("e2e/ui/nojs/*")
        page.get_by_role("button", name="Apply").first.click()
        expect(page).to_have_url(re.compile(r"path=e2e%2Fui%2Fnojs%2F"))
        expect(page.locator("table.ft tbody tr")).to_have_count(1)
        # without JavaScript the path goes to the file page
        page.get_by_role("link", name="e2e/ui/nojs/plain.csv").click()
        expect(page).to_have_url(re.compile(rf"/files/{file_id}$"))
        # ?file= renders the inspector on the server
        page.goto(f"{base}/files?file={file_id}")
        expect(page.locator("#inspector")).to_contain_text("plain.csv")
        # the header search is a plain form
        page.locator("#hp-search").fill("plain.csv")
        page.locator("#hp-search").press("Enter")
        expect(page.locator(".result-group")).to_contain_text("plain.csv")
        # menus are <details> and open without JavaScript
        page.goto(base)
        page.locator("summary", has_text="Actions").click()
        expect(page.get_by_role("button", name="Reconcile now")).to_be_visible()
        shoot(page, "m6-no-javascript")
    finally:
        context.close()


@pytest.mark.req("UI-13", "UI-07")
def test_storage_pages(hp_container: HpContainer, browser: Browser) -> None:
    for name, viewport in (("m6-storage", DESKTOP), ("m6-storage-phone", PHONE)):
        page = browser.new_page(viewport=viewport)
        try:
            page.goto(f"{hp_container.base_url}/projects/{hp_container.project}/storage")
            page.locator('a[href$="/storage/archive"]').first.click()
            expect(page.get_by_role("heading", name="archive", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="Index now")).to_be_visible()
            expect(page.get_by_text("Rules touching archive")).to_be_visible()
            no_page_scroll(page)
        finally:
            shoot(page, name)
            page.close()


def _status_fragment(label: str, problems: int = 40) -> str:
    items = "".join(f"<li>file {i}</li>" for i in range(problems))
    return (
        '<div class="ix" id="index-of-primary" data-name="primary" data-refresh="2" '
        'data-live="/projects/e2e/index-status?storage_location=primary">'
        f'<p class="ix-line"><span class="pill">{label}</span></p>'
        f'<details><summary>problems</summary><ul style="height:60px;overflow:auto">{items}</ul>'
        "</details></div>"
    )


@pytest.mark.req("UI-17")
def test_index_status_refreshes_itself(hp_container: HpContainer, browser: Browser) -> None:
    page = browser.new_page(viewport=DESKTOP)
    page.clock.install()  # so that the test does not sit out the intervals
    state: dict[str, object] = {"text": "indexing 10%", "status": 200}

    def answer(route: Route) -> None:
        if state["status"] == "signed out":
            route.fulfill(status=302, headers={"Location": "/login"})
        elif state["status"] == 200:
            body = _status_fragment(str(state["text"]))
            route.fulfill(status=200, content_type="text/html", body=body)
        else:
            route.fulfill(status=500, body="broken")

    def wait_for(locator: Locator, text: str) -> None:
        """Let five minutes (the longest interval) pass at a time until ``text`` is shown."""
        deadline = time.monotonic() + 20
        while text not in ((locator.text_content() or "") if locator.count() else ""):
            assert time.monotonic() < deadline, f"{text!r} was not shown"
            page.clock.fast_forward(360_000)
            page.wait_for_timeout(50)

    page.route("**/index-status?*", answer)
    try:
        page.goto(f"{hp_container.base_url}/projects/{hp_container.project}/storage/primary")
        pill = page.locator("#index-of-primary .pill")
        wait_for(pill, "indexing 10%")
        # A reader's place in the list of problems survives the refresh.
        page.locator("#index-of-primary summary").click()
        page.locator("#index-of-primary ul").evaluate("list => { list.scrollTop = 200; }")
        state["text"] = "indexing 20%"
        wait_for(pill, "indexing 20%")
        expect(page.locator("#index-of-primary summary")).to_be_focused()
        assert page.locator("#index-of-primary ul").evaluate("list => list.scrollTop") == 200
        state["text"] = "indexed"
        wait_for(pill, "indexed")
        expect(page.get_by_role("status")).to_have_text("primary: indexed")
        state["status"] = 500
        note = page.locator("#index-of-primary .ix-note")
        wait_for(note, "Not updated since")
        state["status"] = "signed out"
        wait_for(note, "You are signed out")
        assert page.url.endswith("/storage/primary")
    finally:
        page.close()


@pytest.mark.req("UI-18", "ANA-07")
def test_a_file_with_a_gap_is_found_and_explained(
    hp_container: HpContainer, hp_client: HelioPuddleClient, browser: Browser
) -> None:
    # The file was there before the server started: nobody asks for the analysis.
    deadline = time.monotonic() + 150
    while not (found := hp_client.find(path=GAP_FILE, analysis="gaps").items):
        assert time.monotonic() < deadline, hp_client.project_analysis()
        time.sleep(1)
    page = browser.new_page(viewport=DESKTOP)
    try:
        page.goto(f"{hp_container.base_url}/projects/{hp_container.project}/analysis")
        expect(page.locator("#analysis-status .pill")).to_have_text("up to date", timeout=30_000)
        expect(page.locator(".an-day.an-bad")).to_have_attribute(
            "title", "2026-01-01: 1 file, 1 with bad data, 1 with gaps"
        )
        no_page_scroll(page)
        shoot(page, "m8-analysis")
        page.get_by_role("link", name="power_20260101.csv").click()
        expect(page).to_have_url(re.compile(rf"/files/{found[0].id}#analysis"))
        mark = page.locator(".an-mark.an-gap")
        expect(mark).to_have_attribute(
            "title", "2026-01-01 00:30:00 to 2026-01-01 01:00:00 UTC, 30 min"
        )
        card = page.locator("#analysis")
        expect(card).to_contain_text("1 out of range")
        shoot(page, "m8-file")
        page.set_viewport_size(PHONE)
        no_page_scroll(page)
        card.get_by_role("button", name="Analyse again").click()
        expect(page.get_by_text("File analysis submitted")).to_be_visible()
    finally:
        page.close()


@pytest.mark.req("UI-19", "UI-20")
def test_the_rows_and_the_period_of_the_analysis_page_are_chosen(
    hp_container: HpContainer, hp_client: HelioPuddleClient, browser: Browser
) -> None:
    page = browser.new_page(viewport=DESKTOP)
    url = f"{hp_container.base_url}/projects/{hp_container.project}/analysis"
    try:
        page.goto(url)
        page.get_by_role("link", name="Edit rows").click()
        page.get_by_role("button", name="Add a row").click()
        page.get_by_label("Name").last.fill("The file with a gap")
        page.get_by_label("Paths, one per line").last.fill(GAP_FILE)
        page.get_by_label("Latest versions only").last.check()
        page.get_by_role("button", name="Count matching files").click()
        expect(
            page.get_by_text("Matches 1 analysed file, older versions left out.")
        ).to_be_visible()
        no_page_scroll(page)
        page.get_by_role("button", name="Save for everyone").click()
        expect(page).to_have_url(url)
        expect(page.get_by_role("link", name="The file with a gap")).to_be_visible()
        expect(page.get_by_text("latest only", exact=True)).to_be_visible()
        page.get_by_label("From").fill("2026-01-01")
        page.get_by_label("to", exact=True).fill("2026-01-31")
        page.get_by_role("button", name="Show", exact=True).click()
        page.locator(".an-day.an-bad").last.click()
        expect(page).to_have_url(re.compile("data_from=2026-01-01&data_to=2026-01-01"))
        expect(page).to_have_url(re.compile("latest_only=1"))
        expect(
            page.get_by_role("link", name=re.compile("power_20260101.csv")).first
        ).to_be_visible()
        page.set_viewport_size(PHONE)
        page.goto(f"{url}?range=all")
        no_page_scroll(page)
    finally:
        page.close()
        hp_client.set_analysis_rows([])


def write_cdf(path: Path, records: int) -> None:
    """A small CDF: an epoch, a 3-vector and a global attribute."""
    import cdflib
    import numpy as np
    from cdflib import cdfwrite

    cdf = cdfwrite.CDF(str(path), delete=True)
    cdf.write_globalattrs({"Project": {0: "Preview e2e"}, "Descriptor": {0: "MAG>Magnetometer"}})
    start = cdflib.cdfepoch.compute_tt2000([2026, 1, 1, 0, 0, 0, 0, 0, 0])
    epoch = start + np.arange(records, dtype=np.int64) * 1_000_000_000
    cdf.write_var(
        {
            "Variable": "Epoch",
            "Data_Type": cdfwrite.CDF.CDF_TIME_TT2000,
            "Num_Elements": 1,
            "Rec_Vary": True,
            "Dim_Sizes": [],
        },
        var_attrs={"FIELDNAM": "Time"},
        var_data=epoch,
    )
    cdf.write_var(
        {
            "Variable": "B_GSE",
            "Data_Type": cdfwrite.CDF.CDF_REAL4,
            "Num_Elements": 1,
            "Rec_Vary": True,
            "Dim_Sizes": [3],
        },
        var_attrs={"UNITS": "nT", "DEPEND_0": "Epoch"},
        var_data=np.ones((records, 3), dtype=np.float32),
    )
    cdf.close()


@pytest.mark.req("UI-15")
def test_file_page_previews_a_csv_and_a_cdf(
    hp_container: HpContainer, hp_client: HelioPuddleClient, browser: Browser, tmp_path: Path
) -> None:
    rows = "\n".join(f"{i},{i * 0.5},row {i}" for i in range(250))
    csv_id = add(hp_client, tmp_path, "e2e/ui/preview/table.csv", f"n,half,label\n{rows}\n")
    cdf_local = tmp_path / "mag.cdf"
    write_cdf(cdf_local, 500)
    cdf_id = hp_client.add_file(cdf_local, "e2e/ui/preview/mag.cdf").id
    base = f"{hp_container.base_url}/projects/{hp_container.project}"
    page = browser.new_page(viewport=DESKTOP)
    try:
        # with JavaScript the preview is fetched after the page and swapped in
        page.goto(f"{base}/files/{csv_id}")
        preview = page.locator("#preview")
        table = preview.locator("table.pv-table")
        expect(table.locator("tbody tr")).to_have_count(100, timeout=15_000)
        expect(table.locator("thead")).to_contain_text("half")
        expect(preview.locator(".pv-caption")).to_contain_text("first 100")
        expect(table.locator("tbody tr").first).to_contain_text("row 0")
        shoot(page, "m6-preview-csv")

        page.goto(f"{base}/files/{cdf_id}#preview")
        attrs = preview.locator("details.pv-attrs")
        expect(attrs).to_contain_text("Global attributes", timeout=15_000)
        attrs.locator("summary").click()
        expect(attrs).to_contain_text("Preview e2e")
        expect(preview).to_contain_text("500 records")
        expect(preview.locator("table.pv-table").first.locator("tbody tr")).to_have_count(100)
        shoot(page, "m6-preview-cdf")
    finally:
        page.close()

    # without JavaScript, "Show preview" renders it in the page
    context = browser.new_context(java_script_enabled=False, viewport=DESKTOP)
    page = context.new_page()
    try:
        page.goto(f"{base}/files/{csv_id}")
        page.get_by_role("link", name="Show preview").click()
        expect(page).to_have_url(re.compile(r"preview=1"))
        expect(page.locator("#preview table.pv-table tbody tr")).to_have_count(100)
    finally:
        context.close()
