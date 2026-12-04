"""Browser test of the plan editor: drives Microsoft Edge (already on Windows) through Playwright.

Skipped when Playwright or Edge isn't available. Uses the made-up sample data, never the real DB.
"""
import socket
import threading
import time

import pytest

from conftest import SAMPLE
from tribemap import db, importer, plans

playwright = pytest.importorskip("playwright.sync_api")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(cfg, terrain, sample_file):
    import uvicorn

    from tribemap.web import create_app
    conn = db.connect(cfg.db_path)
    importer.import_report(conn, cfg, terrain, sample_file)
    conn.execute("UPDATE unit_turn SET skills_json = json_set(skills_json, '$.For', 10, '$.Tan', 1) WHERE unit = '0999'")
    plans.add(conn, "906-06", "0999", "move", "N")
    conn.close()
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(create_app(cfg), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(5)


@pytest.fixture
def page(server):
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="msedge", headless=True)
        except Exception as e:  # no Edge on this machine
            pytest.skip(f"Edge not available: {e}")
        page = browser.new_page(viewport={"width": 1500, "height": 950}, accept_downloads=True)
        page.set_default_timeout(8000)   # the page answers in well under a second; don't sit 30 s on a stuck one
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.errors = errors   # a test expecting an error (e.g. a refused file) removes it
        page.goto(server + "/?plan=906-06")
        try:
            page.wait_for_selector('polygon[data-id="QB 1016"]')
        except playwright.TimeoutError:
            browser.close()
            # a script error stops the map drawing: say so rather than just "timed out"
            pytest.fail(f"the map didn't draw; page errors: {errors or 'none'}")
        yield page
        browser.close()
        assert not errors, errors


def orders(page):
    return page.input_value("#eOrders")


def test_draw_save_edit_delete_a_scout_route(page):
    assert page.is_hidden("#newPlan")
    page.click("#newScout")
    page.wait_for_selector("#editForm", state="visible")
    page.wait_for_function("document.querySelectorAll('#gEdit circle').length >= 6")   # next-step costs

    # the scout leaves from the move's end (QB 1015); clicking QB 1013 adds a straight line N,N
    page.click('polygon[data-id="QB 1013"]')
    page.wait_for_function("document.querySelector('#eOrders').value === 'N,N'")
    assert "0999 scout 1" in page.inner_text("#eStatus")
    assert page.locator("#eSteps tr").count() == 3   # header + 2 steps

    page.click('.pad button[data-dir="NE"]')
    page.wait_for_function("document.querySelector('#eOrders').value === 'N,N,NE'")
    page.click("#eUndo")
    page.wait_for_function("document.querySelector('#eOrders').value === 'N,N'")

    page.click("#editForm button[type=submit]")
    page.wait_for_selector("#editForm", state="hidden")
    page.wait_for_selector('tr.route[data-route="0999 scout 1"]')

    page.click('button[data-edit="0999 scout 1"]')
    page.wait_for_selector("#eDelete", state="visible")
    assert orders(page) == "N,N"
    page.click("#eDelete")
    assert "again" in page.inner_text("#eDelete")
    page.click("#eDelete")
    page.wait_for_selector("#editForm", state="hidden")
    assert page.locator('tr.route[data-route="0999 scout 1"]').count() == 0


def test_usually_mounted(page):
    page.click('button[data-edit="0999 move"]')
    page.wait_for_selector("#eUsual", state="visible")
    assert not page.is_checked("#eUsual") and "foot (unit's usual)" in page.inner_text("#eMover")
    page.check("#eUsual")
    page.wait_for_selector("#planMsg:has-text('0999 usually moves mounted')")
    page.wait_for_function("document.querySelector('#eStatus').innerText.includes('27')")
    assert "mounted (unit's usual)" in page.inner_text("#eMover")
    page.uncheck("#eUsual")
    page.wait_for_selector("#planMsg:has-text('0999 moves on foot')")


def test_new_plan_and_picked_start(page):
    page.select_option("#plan", "__new")
    page.fill("#newPlanTurn", "906-07")
    page.click("#newPlan button[type=submit]")
    page.wait_for_selector("#editTurn:has-text('906-07')")
    page.click("#newMove")
    page.select_option("#eUnitPick", "__other")
    page.fill("#eUnit", "1999")
    page.click("#ePick")
    page.click('polygon[data-id="QB 1016"]')
    page.wait_for_function("document.querySelector('#eStart').value === 'QB 1016'")
    page.select_option("#eMover", "mounted")
    page.click('.pad button[data-dir="NE"]')
    page.wait_for_function("document.querySelector('#eStatus').innerText.includes('27')")
    page.select_option("#eMover", "wagons")
    page.wait_for_function("document.querySelector('#eStatus').innerText.includes('of 18 MP used (wagons)')")
    page.click("#editForm button[type=submit]")
    page.wait_for_selector('tr.route[data-route="1999 move"]')


def test_one_tribe_selected_at_a_time(page):
    # a second tribe with a scout party, so there is something to switch between
    page.evaluate("""async () => {
        const post = (draft) => fetch('/api/plan/906-06/route', {method: 'POST',
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify({draft})});
        await post({unit: '0999', kind: 'scout', orders: ['S']});
        await post({unit: '1999', kind: 'scout', orders: ['N'], start: 'QB 1016'});
    }""")
    page.evaluate("loadAll(true)")
    page.wait_for_selector('tr.route[data-route="1999 scout 1"]')
    assert page.is_visible("#unitPicker")
    # exactly one unit selected; the other tribe is faded
    assert page.locator("#unitPicker .pick.on").count() == 1
    page.click('#unitPicker button[data-select="0999"]')
    page.wait_for_selector('tr.route.faded[data-route="1999 scout 1"]')
    assert page.locator('tr.route.faded[data-route="0999 scout 1"]').count() == 0
    page.click('#unitPicker button[data-select="1999"]')
    page.wait_for_selector('tr.route.faded[data-route="0999 scout 1"]')
    assert page.locator('tr.route.faded[data-route="1999 scout 1"]').count() == 0
    # editing a faded tribe's route selects that tribe
    page.click('button[data-edit="0999 scout 1"]')
    page.wait_for_selector('#unitPicker button.on[data-select="0999"]')


def test_move_arrows_follow_tribe_and_element_selection(page):
    page.evaluate("""async () => {
        for (const [unit, direction] of [['0999e1', 'S'], ['1999', 'NE']]) {
            const response = await fetch('/api/plan/906-06/route', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({draft: {unit, kind: 'move', orders: [direction], start: 'QB 1016'}}),
            });
            if (!response.ok) throw new Error(await response.text());
        }
        await loadAll(true);
    }""")
    arrows = page.locator("#gPlan polyline[marker-end]")
    assert arrows.count() == 3

    def assert_selected(unit):
        assert arrows.locator(f'xpath=self::*[@data-unit="{unit}"]').get_attribute("opacity") == "1"
        background = arrows.locator(f'xpath=self::*[not(@data-unit="{unit}")]').evaluate_all(
            "(arrows) => arrows.map((arrow) => Number(getComputedStyle(arrow).opacity))")
        assert len(background) == 2 and all(0 < opacity < 1 for opacity in background)

    for unit in ("0999", "0999e1", "1999"):
        page.click(f'#unitPicker button[data-select="{unit}"]')
        assert_selected(unit)

    page.click('tr.route[data-route="0999e1 move"] td:nth-child(2)')
    page.locator("#map").hover(position={"x": 5, "y": 5})
    assert_selected("0999e1")


def test_auto_plan_button(page):
    page.click("#autoScout")
    page.wait_for_selector("#planMsg:has-text('Auto-planned')")
    page.wait_for_function("document.querySelectorAll('tr.route').length === 9")   # the move + 8 parties


def test_auto_plan_per_tribe_and_element(page):
    # an element moving too: Auto on each move row plans that unit, sharing the tribe's 8 parties
    page.evaluate("""async () => {
        await fetch('/api/plan/906-06/route', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({draft: {unit: '0999e1', kind: 'move', orders: ['S'], start: 'QB 1016'}})});
    }""")
    page.evaluate("loadAll(true)")
    page.click('button[data-auto="0999e1"]')
    page.wait_for_selector("#planMsg:has-text('Auto-planned 4 scout parties for 0999e1')")
    assert page.inner_text("#autoScout") == "Auto-plan 0999e1 scouts"      # it selected the element
    page.wait_for_selector('tr.route[data-route="0999e1 scout 4"]')
    assert page.locator('tr.route[data-route^="0999 scout"]').count() == 0
    page.click('button[data-auto="0999"]')
    page.wait_for_selector("#planMsg:has-text('for 0999:')")
    page.wait_for_function("document.querySelectorAll('tr.route[data-route*=\" scout \"]').length === 8")


def test_clicking_a_table_row_selects_its_tribe(page):
    page.evaluate("""async () => {
        await fetch('/api/plan/906-06/route', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({draft: {unit: '1999', kind: 'scout', orders: ['N'], start: 'QB 1016'}})});
    }""")
    page.evaluate("loadAll(true)")
    page.wait_for_selector('tr.route[data-route="1999 scout 1"]')
    page.click('tr.route[data-route="1999 scout 1"] td:nth-child(2)')
    page.wait_for_selector('#unitPicker button.on[data-select="1999"]')
    page.click('tr.route[data-route="0999 move"] td:nth-child(2)')
    page.wait_for_selector('#unitPicker button.on[data-select="0999"]')


def test_new_plan_is_a_variant_of_the_next_turn(page):
    # the sample's latest report is 906-05, so plans are for 906-06; its main plan exists (a move N)
    page.select_option("#plan", "__new")
    assert page.input_value("#newPlanTurn") == "906-06" and page.input_value("#newPlanName") == "B"
    assert page.is_checked("#newPlanCopy")
    page.click("#newPlan button[type=submit]")
    page.wait_for_selector("#planMsg:has-text('a copy of 906-06')")
    page.wait_for_selector("#planTitle:has-text('906-06 · B')")
    page.wait_for_selector('tr.route[data-route="0999 move"]')        # the copied move
    # the same name again is refused, and a bad turn is caught
    page.select_option("#plan", "__new")
    page.fill("#newPlanName", "B")
    page.click("#newPlan button[type=submit]")
    page.wait_for_selector("#newPlanErr:has-text('already exists')")
    page.fill("#newPlanTurn", "906-13")
    page.click("#newPlan button[type=submit]")
    assert "month" in page.inner_text("#newPlanErr") and page.is_visible("#newPlan")
    # delete the variant (two clicks)
    page.click("#newPlanCancel")
    page.click("#deletePlan")
    page.click("#deletePlan")
    page.wait_for_selector("#planMsg:has-text('Deleted plan 906-06 · B')")


def test_delete_button_on_rows(page):
    page.evaluate("""async () => {
        await fetch('/api/plan/906-06/route', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({draft: {unit: '0999', kind: 'scout', orders: ['S']}})});
    }""")
    page.evaluate("loadAll(true)")
    page.wait_for_selector('button[data-del="0999 scout 1"]')
    page.click('button[data-del="0999 scout 1"]')
    assert page.inner_text('button[data-del="0999 scout 1"]') == "Delete?"
    page.click('button[data-del="0999 scout 1"]')
    page.wait_for_selector("#planMsg:has-text('Deleted 0999 scout 1')")
    page.wait_for_selector('tr.route[data-route="0999 scout 1"]', state="detached")
    # the MP column says how much is used, with no "out of MP" notes cluttering the table
    assert "out of MP" not in page.inner_text("#planSummary")


def test_delete_all_scouting_in_a_group(page):
    page.evaluate("""async () => {
        for (const orders of [['S'], ['N']]) {
            await fetch('/api/plan/906-06/route', {method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({draft: {unit: '0999', kind: 'scout', orders}})});
        }
    }""")
    page.evaluate("loadAll(true)")
    page.wait_for_selector('button[data-delgroup="0999"]')
    page.click('button[data-delgroup="0999"]')
    assert page.inner_text('button[data-delgroup="0999"]') == "Delete all?"
    page.click('button[data-delgroup="0999"]')
    page.wait_for_selector("#planMsg:has-text(\"Deleted 2 of 0999's scout routes\")")
    page.wait_for_function("!document.querySelector('tr.route[data-route*=\" scout \"]')")
    assert page.query_selector('tr.route[data-route="0999 move"]')   # the unit's move stays


def test_clicking_the_route_shortens_it(page):
    page.click("#newScout")
    page.wait_for_selector("#editForm", state="visible")
    # the scout leaves from the move's end, QB 1015
    page.click('polygon[data-id="QB 1012"]')
    page.wait_for_function("document.querySelector('#eOrders').value === 'N,N,N'")
    page.click('polygon[data-id="QB 1012"]')     # its last hex: that step goes
    page.wait_for_function("document.querySelector('#eOrders').value === 'N,N'")
    page.click('polygon[data-id="QB 1014"]')     # an earlier hex: cut back to there
    page.wait_for_function("document.querySelector('#eOrders').value === 'N'")
    page.click('polygon[data-id="QB 1013"]')     # off the route: extends again
    page.wait_for_function("document.querySelector('#eOrders').value === 'N,N'")
    page.click('polygon[data-id="QB 1015"]')     # the start: clears it
    page.wait_for_function("document.querySelector('#eOrders').value === ''")


def test_old_map_style(page):
    assert not page.is_checked('input[data-layer="old"]')          # off unless asked for
    assert page.is_hidden("#compass")
    page.check('input[data-layer="old"]')
    page.wait_for_selector("#map.old")
    assert page.is_visible("#compass") and page.is_visible("#cartoucheBox") and page.is_hidden("#gUnits")
    assert page.locator('#gText use[href^="#ink-"]').count() > 0    # the known land is drawn in ink symbols
    assert page.locator("#gText .lbl").count() == 0                 # no hex labels or codes
    box = page.locator('polygon[data-id]').first.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    assert page.is_hidden("#tip")                                    # no hover details on the picture
    page.uncheck('input[data-layer="old"]')
    page.wait_for_selector("#map:not(.old)")
    assert page.locator('#gText use[href^="#ink-"]').count() == 0


def test_layers_left_out_of_the_browser_version(page):
    # the browser-only version holds just the player's own reports: these layers aren't offered
    layers = page.eval_on_selector_all("#layers input", "is => is.map(i => i.dataset.layer)")
    assert "terrain" in layers and not {"others", "people"} & set(layers) and "old" in layers
    assert "Unverified" not in page.inner_text("#legend")


def test_save_the_map_as_shown(page):
    with page.expect_download(timeout=60000) as dl:
        page.click("#zsave")
    d = dl.value
    assert d.suggested_filename.startswith("tribemap-") and d.suggested_filename.endswith(".png")
    assert open(d.path(), "rb").read(4) == bytes([0x89]) + b"PNG"   # a PNG file
    assert page.inner_text("#zsave") == "Save"


def test_bulk_import_is_automatic_and_in_turn_order(page):
    # given newest first, plus a file that isn't a report: imported at once, oldest turn first, no confirm step
    t7 = SAMPLE.replace("Current Turn 906-05 (#77)", "Current Turn 906-07 (#79)").replace(
        "Next Turn 906-06 (#78)", "Next Turn 906-08 (#80)")
    t6 = SAMPLE.replace("Current Turn 906-05 (#77)", "Current Turn 906-06 (#78)").replace(
        "Next Turn 906-06 (#78)", "Next Turn 906-07 (#79)")
    page.set_input_files("#importFile", [
        {"name": "0999_906_07_Results.txt", "mimeType": "text/plain", "buffer": t7.encode()},
        {"name": "notes.txt", "mimeType": "text/plain", "buffer": b"hello"},
        {"name": "0999_906_06_Results.txt", "mimeType": "text/plain", "buffer": t6.encode()},
    ])
    page.wait_for_selector("#importDone", state="visible")
    items = page.locator("ul.imports > li").all_inner_texts()
    assert len(items) == 3
    assert "notes.txt" in items[0] and "turn report" in items[0]
    assert items[1].startswith("0999_906_06_Results.txt: turn 906-06")
    assert items[2].startswith("0999_906_07_Results.txt: turn 906-07") and "plan 906-08 ready" in items[2]
    page.wait_for_function("[...document.querySelectorAll('#asof option')].some((o) => o.value === '906-07')")
    page.errors.remove("Failed to load resource: the server responded with a status of 400 (Bad Request)")


def test_history_range(page, sample_file):
    assert page.is_hidden("#historyBox")   # one turn: nothing to look back over
    newer = sample_file.with_name("0999_906_06_Results.txt")
    newer.write_text(SAMPLE.replace("906-06 (#78), 18/11", "906-07 (#79), 18/12").replace("906-05 (#77)", "906-06 (#78)")
                     .replace("QB 1016, (Previous Hex = QB 1017)", "QB 1015, (Previous Hex = QB 1016)"), encoding="utf-8")
    page.set_input_files("#importFile", str(newer))
    page.wait_for_selector("#importDone", state="visible")
    page.click("#importDone")
    page.wait_for_selector("#historyBox", state="visible")
    assert page.inner_text("#histLabel") == "906-05 to 906-06 (2 turns)"
    dots = lambda: page.eval_on_selector_all("#gHistory circle title", "ts => ts.map(t => t.textContent)")
    assert dots() == []
    assert not page.is_checked("#histOn")   # off each time the page opens
    page.check("#histOn")
    page.wait_for_function("document.querySelectorAll('#gHistory circle').length > 0")
    assert "0999 906-05: QB 1016" in dots() and "0999 906-06: QB 1015" in dots()
    # dragging the first handle past the second pushes it along: just the last turn
    page.fill("#histFrom", "1")
    page.wait_for_selector("#histLabel:has-text('Turn 906-06')")
    page.wait_for_function("![...document.querySelectorAll('#gHistory circle title')].some(t => t.textContent.includes('906-05'))")
    assert "0999 906-06: QB 1015" in dots() and page.input_value("#histTo") == "1"
    page.reload()
    page.wait_for_selector("#historyBox", state="visible")
    assert not page.is_checked("#histOn") and page.inner_text("#histLabel") == "Turn 906-06"   # the range is kept


def test_import_a_whole_folder(page, tmp_path):
    # the reports anywhere inside it, oldest first; orders, news and Word's lock files are left alone
    t6 = SAMPLE.replace("Current Turn 906-05 (#77)", "Current Turn 906-06 (#78)").replace(
        "Next Turn 906-06 (#78)", "Next Turn 906-07 (#79)")
    top = tmp_path / "TribeNet"
    (top / "906-7" / "old").mkdir(parents=True)
    (top / "906-7" / "0999_906_06_Results.txt").write_text(t6, encoding="utf-8")
    (top / "906-7" / "old" / "0999_906_05_Results.txt").write_text(SAMPLE, encoding="utf-8")
    (top / "906-7" / "06 906 Tribe News.txt").write_text("news", encoding="utf-8")
    (top / "906-7" / "~$999_906_06_Results.txt").write_text("lock", encoding="utf-8")
    (top / "0999_906_7_Orders.xlsx").write_bytes(b"PK")
    page.set_input_files("#importDir", str(top))
    page.wait_for_selector("#importDone", state="visible")
    items = page.locator("ul.imports > li").all_inner_texts()
    assert len(items) == 2
    assert items[0] == "0999_906_05_Results.txt: already imported; nothing changed"   # the fixture imported it
    assert items[1].startswith("0999_906_06_Results.txt: turn 906-06")


def test_a_new_route_is_for_the_selected_unit(page):
    page.evaluate("""() => fetch('/api/plan/906-06/route', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({draft: {unit: '1999', kind: 'scout', orders: ['N'], start: 'QB 1016'}})})""")
    page.evaluate("loadAll(true)")
    page.click('#unitPicker button[data-select="1999"]')
    page.click("#newMove")
    page.wait_for_selector("#editForm", state="visible")
    # every unit is offered (not just those matching what's filled in), the selected one first choice
    assert page.input_value("#eUnitPick") == "1999" and page.input_value("#eUnit") == "1999"
    assert page.eval_on_selector_all("#eUnitPick option", "os => os.map(o => o.value)") == ["0999", "1999", "__other"]
    page.select_option("#eUnitPick", "0999")
    assert page.input_value("#eUnit") == "0999" and page.is_hidden("#eUnit")


def test_go_to_a_hex_or_unit(page):
    page.fill("#gotoText", "qb1016")
    page.press("#gotoText", "Enter")
    page.wait_for_selector("#detail:has-text('QB 1016')")
    page.fill("#gotoText", "0999")
    page.press("#gotoText", "Enter")
    page.wait_for_selector("#detail:has-text('QB 1016')")
    assert "?" not in page.url.split("/")[-1].replace("?plan=906-06", "")   # the page wasn't reloaded by the form


def test_layers_and_legend_fold_away(page):
    assert page.is_visible("#layers") and page.is_visible("#legend")
    page.click("#layersFold summary")
    page.click("#legendFold summary")
    assert page.is_hidden("#layers") and page.is_hidden("#legend")
    page.reload()
    page.wait_for_selector('polygon[data-id="QB 1016"]')
    assert page.is_hidden("#layers") and page.is_hidden("#legend")   # remembered
    page.click("#layersFold summary")
    assert page.is_visible("#layers")
    assert page.locator("details#historyFold.fold").count() == 1   # History folds the same way


def test_planner_tab(page):
    assert page.is_visible("#gotoText")
    page.click("#tabPlanner")
    row = page.locator('#planner tr[data-plunit="0999"]')
    row.wait_for()
    assert "QB 1016" in row.inner_text() and page.locator("#mapWrap").is_hidden()
    assert page.locator("#layersFold").is_hidden()   # map-only panels step aside
    assert page.is_hidden("#gotoText")
    assert page.locator("#planner svg.planmap polyline").count() == 1   # the planned move, drawn
    side = page.locator("#plSide").inner_text()
    assert "Group B" in side and "Diplomacy" in side and "Goat" in side   # skills by group, full names; goods
    assert "Elements" in page.locator('#plSide .skill[title*="Elements"]').get_attribute("title")
    assert "Herded 1 per 20" in page.locator('#plSide .skill[title^="Goat"]').get_attribute("title")
    page.click('#planner a.go[data-hex="QB 1016"]')   # back to the map, on that hex
    page.locator("#mapWrap").wait_for(state="visible")
    assert page.locator("#tabMap").get_attribute("class") == "on"
    assert page.is_visible("#gotoText")


def test_planner_picks_next_turn_and_retains_plan_across_tabs(page):
    picker = page.locator("#plan")
    picker.select_option("")
    page.click("#tabPlanner")
    page.wait_for_selector("#planner .plhead .title:text-is('Plan 906-06')")
    assert picker.input_value() == "906-06|main"
    page.click("#tabMap")
    assert picker.input_value() == "906-06|main"
    assert page.is_visible("#planBox")

    picker.select_option("__new")
    page.fill("#newPlanName", "B")
    page.locator("#newPlan button[type=submit]").click()
    page.wait_for_selector("#planTitle:text-is('906-06 · B')")
    page.click("#tabPlanner")
    page.wait_for_selector("#planner .plhead .title:text-is('Plan 906-06 · B')")
    page.evaluate("history.replaceState(null, '', location.pathname)")
    page.reload()
    page.wait_for_selector("#planner .plhead .title:text-is('Plan 906-06 · B')")
    assert picker.input_value() == "906-06|B"

    with page.expect_response(lambda response: response.url.endswith("/api/planner/906-06?variant=B")):
        page.set_input_files("#importFile", {
            "name": "0999_906_05_Results.txt", "mimeType": "text/plain", "buffer": SAMPLE.encode(),
        })
    page.locator("#importDone").click()
    assert picker.input_value() == "906-06|B"

    later = SAMPLE.replace("Next Turn 906-06 (#78)", "Next Turn 906-07 (#79)").replace(
        "Current Turn 906-05 (#77)", "Current Turn 906-06 (#78)")
    page.set_input_files("#importFile", {
        "name": "0999_906_06_Results.txt", "mimeType": "text/plain", "buffer": later.encode(),
    })
    page.locator("#importDone").click()
    page.wait_for_selector("#planner .plhead .title:text-is('Plan 906-07')")
    assert picker.input_value() == "906-07|main"


def test_planner_calendar_explains_events(page):
    page.click("#tabPlanner")
    page.locator('#planner [data-ev="Seeking"]').click()
    box = page.locator("#planner .evinfo")
    assert "4263" in box.inner_text() and "month 1" in box.inner_text()
    page.locator("#planner .evclose").click()
    assert page.locator("#planner .evinfo").count() == 0


def test_review_checks_scout_mounts_after_valid_bm_and_am_transfers(page, cfg):
    conn = db.connect(cfg.db_path)
    try:
        conn.execute("UPDATE unit_turn SET inventory_json = json_set(inventory_json, '$.Animals.Horse', 4)")
        conn.commit()
    finally:
        conn.close()
    page.evaluate("""async () => {
      const planner = "/api/planner/906-06";
      await api(planner + "/create-unit", {json: {unit: "1999", from: "0999"}});
      const route = (draft) => api("/api/plan/906-06/route", {json: {draft: {unit: "1999", orders: ["N"], ...draft}}});
      await route({kind: "move"});
      for (const horses of [2, 2, 0]) await route({kind: "scout", scouts: 2, horses});
    }""")
    page.click("#tabPlanner")
    page.evaluate("loadPlanner()")
    nav = page.locator(".pl-order-nav")
    nav.get_by_role("button", name="Review", exact=True).click()
    warning = page.locator(".pl-review-unit").filter(has_text="1999").get_by_text("Scouting requests 4 horses.")
    playwright.expect(warning).to_contain_text("0 available after transfers")
    reminder = page.get_by_text("Optional for dropdowns and TNValidator.", exact=False)
    playwright.expect(reminder).to_contain_text("Valid Units")
    playwright.expect(reminder).to_contain_text("1999")
    page.get_by_role("button", name="Review transfers", exact=True).click()
    assert nav.get_by_role("button", name="Transfers", exact=True).get_attribute("aria-current") == "true"
    assert page.locator("tr.unit.on").get_attribute("data-plunit") == "1999"
    nav.get_by_role("button", name="Review", exact=True).click()

    def transfers(bm, am):
        page.evaluate("""async ([bm, am]) => {
          const planner = "/api/planner/906-06";
          const data = await api(planner);
          const previous = data.worksheet["0999"];
          const transfers = [["BM", bm], ["AM", am]].map(([phase, qty]) => ({
            to: "1999", good: "Horse", phase, qty
          }));
          await api(planner + "/worksheet/0999", {method: "PUT", json: {
            revision: previous?.revision || 0, orders: {...previous?.orders, transfers}
          }});
          await loadPlanner();
        }""", [bm, am])

    transfers(2, 3)
    playwright.expect(warning).to_contain_text("2 available after transfers")
    transfers(2, 2)
    page.get_by_role("button", name="Download paste-in workbook", exact=True).wait_for()
    playwright.expect(warning).to_have_count(0)


def test_review_forecasts_food_for_tribe_created_in_gm_actions(page, cfg):
    with db.connect(cfg.db_path) as conn:
        conn.execute("UPDATE unit_turn SET inventory_json = json_set(inventory_json, '$.Finished Goods', json(?))",
                     ('{"Provs":500}',))
    page.click("#tabPlanner")
    nav = page.locator(".pl-order-nav")
    page.evaluate("""async () => {
      const path = "/api/planner/906-06";
      const transfers = [["Warriors", 50], ["Actives", 50], ["Provs", 60]].map(([good, qty]) =>
        ({to: "1999", good, qty, phase: "BM"}));
      await api(path + "/worksheet/0999", {method:"PUT", json:{revision:0, orders:{transfers}}});
      await api(path + "/worksheet/1999", {method:"PUT", json:{revision:0, orders:{skills:["Hunting","Diplomacy"]}}});
      await loadPlanner();
    }""")
    nav.get_by_role("button", name="GM Actions", exact=True).click()
    page.get_by_role("button", name="+ Add GM action", exact=True).click()
    page.get_by_label("GM action 1", exact=True).fill("Please create tribe 1999 before movement.")
    nav.get_by_role("button", name="Review", exact=True).click()
    recipient = page.locator(".pl-review-unit").filter(has=page.get_by_role("heading", name="1999", exact=True))
    playwright.expect(recipient).to_contain_text("Estimated shortfall of 40 provisions this turn.")
    playwright.expect(page.get_by_text("Optional for dropdowns and TNValidator.", exact=False)).to_contain_text("1999")
    playwright.expect(page.get_by_role("button", name="Download paste-in workbook")).to_be_enabled()

    page.evaluate("""async () => {
      const path = "/api/planner/906-06";
      const sender = (await api(path)).worksheet["0999"];
      sender.orders.transfers[2].qty = 150;
      await api(path + "/worksheet/0999", {method:"PUT", json:sender});
      await loadPlanner();
    }""")
    playwright.expect(recipient).to_contain_text("50 provisions after eating")
    playwright.expect(recipient).to_contain_text("0.5 further turns")
    playwright.expect(recipient).to_contain_text("Estimated reserve covers less than one further turn.")
    page.evaluate("""async () => {
      const path = "/api/planner/906-06";
      const recipient = (await api(path)).worksheet["1999"];
      recipient.orders.cap = 120;
      await api(path + "/worksheet/1999", {method:"PUT", json:recipient});
      await loadPlanner();
    }""")
    playwright.expect(recipient).to_contain_text("20 provisions after eating")

    # A reported Goods Tribe feeds both units from the same pool.
    page.evaluate("""() => {
      const plan = state.planner;
      state.planner = {...plan, units: plan.units.map(unit => unit.unit === "1999"
        ? {...unit, goods_tribe: "0999"} : unit)};
      renderPlanner();
    }""")
    holder = page.locator(".pl-review-unit").filter(has=page.get_by_role("heading", name="0999", exact=True))
    playwright.expect(holder).to_contain_text("Goods Tribe food forecast")
    playwright.expect(holder).to_contain_text("3,200 eaters")
    playwright.expect(holder).to_contain_text("shortfall of 2,700 provisions")
    playwright.expect(recipient).to_contain_text("Food reserve is included under Goods Tribe 0999.")
    assert "shortfall" not in recipient.inner_text()
    assert not page.errors


def test_planner_auto_gm_saves_and_reviews_orders(page):
    page.click("#tabPlanner")
    nav = page.locator(".pl-order-nav")
    nav.get_by_role("button", name="Auto-GM", exact=True).click()
    page.get_by_role("button", name="Plan a new unit").last.click()
    assert page.locator("#plCreateUnit").is_visible()
    page.get_by_role("button", name="+ Add declaration", exact=True).click()
    page.get_by_label("Other clan ID").fill("0123")
    review = nav.get_by_role("button", name="Review", exact=True)
    review.click()
    page.get_by_text("Enter a 3- or 4-digit clan ID and choose a declaration.").wait_for()
    page.get_by_role("button", name="0999 · Auto-GM · row 1").click()
    assert page.get_by_label("Other clan ID").evaluate("(input) => input === document.activeElement")
    page.get_by_label("Declaration", exact=True).select_option("Truce")
    page.get_by_label("No growth this turn").check()
    nav.get_by_role("button", name="Activities", exact=True).click()
    nav.get_by_role("button", name="Auto-GM", exact=True).click()
    assert page.get_by_label("Other clan ID").input_value() == "0123"
    review.click()
    section = page.locator('[data-pl-review-sheet="Auto-GM · Diplomacy"]')
    section.locator("summary").click()
    assert section.get_by_text("0123", exact=True).is_visible()
    assert section.get_by_text("Truce", exact=True).is_visible()
    assert section.get_by_text("Match the clan in column M", exact=False).is_visible()
    assert page.locator('[data-pl-review-sheet="Auto-GM · Population growth"]').is_visible()
    assert not page.errors


def test_sidebar_exports_orders_from_the_planner(page):
    from io import BytesIO
    from openpyxl import load_workbook

    assert page.is_visible("#exportWxx")
    assert page.is_hidden("#exportOrders")
    page.click("#tabPlanner")
    assert page.is_hidden("#exportWxx")
    page.locator(".pl-order-nav").get_by_role("button", name="Transfers").click()
    page.get_by_role("spinbutton", name="Provision cap").fill("157321")
    review = page.locator(".pl-order-nav").get_by_role("button", name="Review", exact=True)
    review.click()
    page.locator(".pl-export-sheet summary").filter(has_text="Transfers").click()
    assert page.get_by_text("Keep at most 157,321 provisions before movement", exact=True).is_visible()
    reminder = page.get_by_text("No skill attempts entered for this tribe.")
    reminder.wait_for()
    assert page.get_by_role("button", name="Download paste-in workbook").is_enabled()
    page.get_by_role("button", name="Omit this turn").click()
    page.get_by_text("Skill attempts intentionally omitted.").wait_for()
    page.evaluate("loadAll(true)")
    page.get_by_text("Skill attempts intentionally omitted.").wait_for()
    page.get_by_role("button", name="Restore reminder").click()
    reminder.wait_for()
    page.get_by_role("button", name="Open Skills").click()
    page.get_by_label("Attempt 1").select_option("Economics")
    review.click()
    page.get_by_role("button", name="Download paste-in workbook").wait_for()
    assert reminder.count() == 0
    with page.expect_download() as result:
        page.get_by_role("button", name="Export Orders (.xlsx)", exact=True).click()
    download = result.value
    assert download.suggested_filename == "0999_906_6_PlanPaste.xlsx"
    with BytesIO(download.path().read_bytes()) as data:
        workbook = load_workbook(data, read_only=True)
        try:
            assert [cell.value for cell in workbook["Transfers"][2][:5]] == ["0999", "0999", "PROVS", 157321, "BM"]
            assert workbook["Tribe_Movement"]["F2"].value == "N"
        finally:
            workbook.close()
    page.wait_for_selector("#exportOrdersStatus:has-text('Downloaded')")
    page.click("#tabMap")
    assert page.is_visible("#exportWxx")
    assert page.is_hidden("#exportOrders")


def test_gm_actions_tab_links_to_other_units_and_keeps_ownership(page):
    page.click("#tabPlanner")
    page.locator(".pl-order-nav").get_by_role("button", name="GM Actions", exact=True).click()
    assert page.get_by_text("No GM actions entered in this plan.", exact=True).is_visible()

    page.evaluate("""async () => {
      const planner = "/api/planner/906-06";
      await api(planner + "/create-unit", {json: {unit: "1999", from: "0999", name: "Supply"}});
      const data = await api(planner);
      const worksheet = data.worksheet["1999"];
      await api(planner + "/worksheet/1999", {method: "PUT", json: {
        revision: worksheet.revision,
        orders: {...worksheet.orders, gm: ["Confirm the meeting house.", " ", "Send the Fair prices."]}
      }});
      await api(planner + "/worksheet/2999", {method: "PUT", json: {
        revision: 0, orders: {gm: ["Check the trade offer."]}
      }});
      await loadPlanner();
    }""")
    assert page.get_by_text("Please create tribe 1999 before movement.", exact=True).is_visible()
    assert page.locator('textarea[data-pl-text="gm"]').count() == 0
    page.get_by_role("button", name="1999 \u00b7 2 GM actions", exact=True).click()
    action = page.get_by_role("textbox", name="GM action 1", exact=True)
    assert action.input_value() == "Confirm the meeting house."
    assert page.locator("tr.unit.on").get_attribute("data-plunit") == "1999"
    action.fill("Confirm the completed meeting house.")
    page.get_by_role("button", name="2999 \u00b7 1 GM action", exact=True).click()
    gm_sheet = page.locator('details[data-pl-review-sheet="GM Actions"]')
    gm_sheet.locator("tbody").wait_for()
    assert gm_sheet.get_attribute("open") is not None
    assert gm_sheet.locator("tbody tr").all_text_contents() == [
        "0999Please create tribe 1999 before movement.",
        "1999Confirm the completed meeting house.", "1999Send the Fair prices.", "2999Check the trade offer."
    ]


def test_validate_orders_button_reports_workbook_differences(page):
    from io import BytesIO
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Tribe_Movement"
    ws.append(["UnitName", "TRIBE", "FOLLOW_TRIBE", "MovementType", "Hex", "MOVEMENT_1"])
    ws.append(["=1+2", "0999", None, None, None, "S"])
    output = BytesIO()
    wb.save(output)
    wb.close()

    toolbar = page.locator("header .hbtns")
    button = toolbar.get_by_role("button", name="Validate Orders (.xlsx)", exact=True)
    assert button.is_hidden()
    page.click("#tabPlanner")
    assert toolbar.get_by_role("button", name="Export Orders (.xlsx)", exact=True).is_visible()
    assert button.is_visible()
    with page.expect_file_chooser() as chooser:
        button.click()
    chooser.value.set_files({"name": "orders.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             "buffer": output.getvalue()})
    panel = page.locator("#plOrderValidation")
    panel.get_by_text("Tribe_Movement!F2", exact=True).wait_for()
    row = panel.locator("tr").filter(has_text="Tribe_Movement!F2")
    assert row.locator("td").all_text_contents()[-2:] == ["N", "S"]
    assert "MOVEMENT_1" in row.inner_text()
    assert panel.get_by_text("1 workbook order checked against the current plan.").is_visible()
    assert page.locator('.pl-order-nav [data-pl-section="Review"]').get_attribute("aria-current") == "true"
    with page.expect_file_chooser() as chooser:
        panel.get_by_role("button", name="Choose workbook", exact=True).click()
    chooser.value.set_files([])


def test_transfer_buttons_add_draft_rows_without_recipients(page):
    page.click("#tabPlanner")
    page.locator(".pl-order-nav").get_by_role("button", name="Transfers").click()
    for timing, phase in (("BM", "Before movement"), ("AM", "After movement")):
        page.get_by_role("button", name=f"+ Add {timing} transfer", exact=True).click()
        recipient = page.get_by_role("combobox", name=f"{phase} transfer 1 recipient")
        assert recipient.input_value() == ""
        assert recipient.locator("option").all_text_contents() == ["No clan recipient in range"]
        assert page.get_by_role("spinbutton", name=f"{phase} transfer 1 quantity").is_visible()
    page.click("#exportOrders")
    page.wait_for_selector("#exportOrdersStatus:has-text('incomplete orders')")
    assert page.locator('.pl-order-nav [data-pl-section="Review"]').get_attribute("aria-current") == "true"


def test_planner_worker_shortcuts_respect_shared_skill_limit(page):
    page.click("#tabPlanner")

    def add_tanning():
        page.locator("#plAddActivity").fill("Tanning")
        page.get_by_role("button", name="Add activity", exact=True).click()

    add_tanning()
    add_tanning()
    fields = page.get_by_role("spinbutton", name="Tanning workers", exact=True)
    halves = page.get_by_role("button", name="Tanning: Add half the remaining workers", exact=True)
    max_buttons = page.get_by_role("button", name="Tanning: Fill up to the worker and skill limits", exact=True)
    halves.first.click()
    assert fields.first.input_value() == "5"
    max_buttons.last.click()
    assert fields.last.input_value() == "5" and max_buttons.first.is_disabled()
    plus = page.get_by_role("button", name="Tanning: Add one worker", exact=True).first
    plus.click()
    assert fields.first.input_value() == "6"
    limit = page.locator("[data-pl-worker-limit]").first
    assert "11 / 10 workers" in limit.inner_text()
    assert limit.evaluate("(node) => getComputedStyle(node).color") == "rgb(160, 51, 27)"
    report_warning = page.locator("#plReportChecks li.warn").get_by_text("Tanning 1 allows 10 workers", exact=False)
    assert report_warning.is_visible()
    page.get_by_role("button", name="Tanning: Remove one worker", exact=True).first.click()
    assert "10 / 10 workers" in limit.inner_text()
    assert "pl-flag" not in (limit.get_attribute("class") or "")
    assert not report_warning.count()

    fields.first.fill("1000")
    assert "1,005 / 10 workers" in limit.inner_text()
    assert report_warning.is_visible()
    assert page.locator("#plDraftChecks").get_by_text("Tanning 1 allows 10 workers", exact=False).is_visible()
    max_buttons.first.click()
    assert fields.first.input_value() == "5" and fields.last.input_value() == "5"
    assert not report_warning.count()
    assert not page.locator("#plDraftChecks").get_by_text("Tanning 1 allows 10 workers", exact=False).count()


def test_planner_worker_shortcuts_and_output_estimate(page):
    page.click("#tabPlanner")
    page.locator("#plAddActivity").fill("Forestry")
    page.get_by_role("button", name="Add activity", exact=True).click()
    workers = page.get_by_role("spinbutton", name="Forestry workers")
    page.get_by_role("button", name="Forestry: Add one worker").click()
    page.get_by_role("button", name="Forestry: Add one worker").click()
    page.get_by_role("button", name="Forestry: Remove one worker").click()
    assert workers.input_value() == "1"
    page.get_by_role("button", name="Forestry: Add half the remaining workers").click()
    assert workers.input_value() == "1050"
    page.get_by_role("button", name="Forestry: Fill up to the worker and skill limits").click()
    assert workers.input_value() == "2100"
    workers.fill("20")
    row = page.locator(".pl-activity-output")
    row.locator("summary").click()
    row.get_by_role("button", name="Add output", exact=True).click()
    row.get_by_role("combobox", name="Forestry output 1 basis").select_option("per worker")
    row.get_by_role("spinbutton", name="Forestry output 1 amount").fill("4")
    assert row.locator("summary").inner_text() == "80 Log"
