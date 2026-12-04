import pytest
from fastapi.testclient import TestClient

from tribemap import db, importer, plans
from tribemap.web import create_app


@pytest.fixture
def client(cfg, terrain, sample_file):
    conn = db.connect(cfg.db_path)
    importer.import_report(conn, cfg, terrain, sample_file)
    importer.add_correction(conn, cfg, hex="QB 2005", kind="terrain", value="GH", source_kind="player",
                            provider="Wren", turn="906-04")
    plans.add(conn, "906-06", "0999", "move", "N")
    plans.add(conn, "906-06", "0999", "scout", "N,N,N")
    plans.add(conn, "906-06", "0999", "scout", "N")
    conn.close()
    return TestClient(create_app(cfg), base_url="http://127.0.0.1:8507")


def test_page_and_static(client):
    r = client.get("/")
    assert r.status_code == 200 and "TribeMap" in r.text
    assert client.get("/static/app.js").status_code == 200


@pytest.mark.parametrize("report_on_device", [True, False])
def test_existing_browser_map_gets_planner_fields(cfg, terrain, sample_file, report_on_device):
    raw_report = sample_file.read_bytes()
    with db.connect(cfg.db_path) as conn:
        source_id, _, _ = importer.import_report(conn, cfg, terrain, sample_file)
        importer.add_correction(conn, cfg, hex="QB 2005", kind="terrain", value="GH")
        plans.add(conn, "906-06", "0999", "move", "N")
        plans.set_unit_mover(cfg, "0999", "mounted")
        observations = conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0]
        conn.execute("UPDATE unit_turn SET carry_json = NULL, activities = NULL")

    if not report_on_device:
        sample_file.unlink()
    create_app(cfg, project_open=lambda info: None)
    if not report_on_device:
        with db.connect(cfg.db_path) as conn:
            result = importer.import_upload(conn, cfg, terrain, sample_file.name, raw_report)
            assert result["skipped"]

    with db.connect(cfg.db_path, readonly=True) as conn:
        row = conn.execute("SELECT source_id, carry_json, activities FROM unit_turn WHERE unit = '0999'").fetchone()
        assert row["source_id"] == source_id
        assert '90500' in row["carry_json"]
        assert "40 people hunted 90 provs" in row["activities"]
        assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == observations
        assert conn.execute("SELECT orders FROM plan_route WHERE turn = '906-06'").fetchone()[0] == "N"
        assert plans.unit_movers(cfg) == {"0999": "mounted"}


def test_worksheet_save_copy_and_review_snapshot(client):
    from io import BytesIO
    from openpyxl import load_workbook

    path = "/api/planner/906-06"
    order = {"rows": [["Hunting", 40, 2, {"implements": [["Trap", 10]]}]], "cap": 157000,
             "skills": ["Economics"], "gm": ["=Literal text"], "comments": ["Test note"]}
    saved = client.put(path + "/worksheet/0999", json={"revision": 0, "orders": order})
    assert saved.json() == {"revision": 1}
    assert client.put(path + "/worksheet/0999", json={"revision": 0, "orders": {}}).status_code == 400
    copy = client.post("/api/plan/906-06/copy", json={"from": "main", "to": "B"})
    assert copy.status_code == 200
    assert client.get(path + "?variant=B").json()["worksheet"]["0999"]["orders"] == order
    review = client.get(path + "/review?variant=B").json()
    assert not review["issues"]
    sheets = {sheet["name"]: sheet for sheet in review["sheets"]}
    assert sheets["Transfers"]["rows"][0][:5] == ["0999", "0999", "PROVS", 157000, "BM"]
    assert sheets["Transfers"]["provision_cap_rows"] == [0]
    assert review["skill_omissions"] == []
    assert review["new_valid_units"] == []
    assert sheets["Tribes_Activities"]["rows"][0][-2:] == ["TRAP", 10]
    result = client.post(path + "/export?variant=B", json={"digest": review["digest"]})
    assert result.status_code == 200
    workbook = load_workbook(BytesIO(result.content), read_only=True)
    try:
        assert not any("Valid Units" in str(value) for (value,) in
                       workbook["READ ME"].iter_rows(min_col=1, max_col=1, values_only=True))
        assert workbook["Transfers"]["D2"].value == 157000
        assert workbook["GM Actions"]["B2"].value == "=Literal text"
        assert workbook["GM Actions"]["B2"].data_type == "s"
    finally:
        workbook.close()
    assert client.get(path + "/review?variant=B").json()["exported_at"]
    changed = client.put(path + "/worksheet/0999?variant=B", json={"revision": 1, "orders": {**order, "cap": 160000}})
    assert changed.json() == {"revision": 2}
    assert client.get(path + "/review?variant=B").json()["changed"]
    assert client.post(path + "/export?variant=B", json={"digest": review["digest"]}).status_code == 409
    assert client.get(path).json()["worksheet"]["0999"]["orders"]["cap"] == 157000


def test_review_advises_active_tribes_and_tracks_generated_caps(client, cfg):
    base = "/api/planner/906-06"
    conn = db.connect(cfg.db_path)
    try:
        conn.executemany("INSERT INTO unit (id, kind) VALUES (?, ?)",
                         [("1999", "Tribe"), ("0999g1", "Garrison"), ("0999f1", "Fleet"), ("0999c1", "Courier")])
        plans.add(conn, "906-06", "1999", "move", "N")
        plans.add(conn, "906-06", "0999", "move", "N", variant="B")
    finally:
        conn.close()

    def save(unit, orders, revision=0):
        response = client.put(f"{base}/worksheet/{unit}", json={"revision": revision, "orders": orders})
        assert response.status_code == 200, response.text

    cap_order = {"cap": 0, "skills": ["", " "],
                 "transfers": [{"to": "0999", "good": "PROVS", "qty": 1200, "phase": "BM"}]}
    save("0999", cap_order)
    for unit in ("0999g1", "0999f1", "0999c1"):
        save(unit, {"rows": [["Hunting", 40, None]]})
    for unit in ("2999", "0999e1"):
        response = client.post(base + "/create-unit", json={"unit": unit, "from": "0999"})
        assert response.status_code == 200, response.text

    review = client.get(base + "/review").json()
    assert not review["issues"]
    assert review["skill_omissions"] == [{"unit": "0999", "confirmed": False}, {"unit": "2999", "confirmed": False}]
    transfers = next(sheet for sheet in review["sheets"] if sheet["name"] == "Transfers")
    assert transfers["rows"] == [["0999", "0999", "PROVS", 1200, "BM", None], ["0999", "0999", "PROVS", 0, "BM", None]]
    assert transfers["provision_cap_rows"] == [1]
    assert client.post(base + "/export", json={"digest": review["digest"]}).status_code == 200

    save("0999", {**cap_order, "skill_omission_confirmed": True}, revision=1)
    confirmed = client.get(base + "/review").json()
    assert confirmed["skill_omissions"] == [{"unit": "0999", "confirmed": True}, {"unit": "2999", "confirmed": False}]
    assert confirmed["sheets"] == review["sheets"]

    save("0999", {**cap_order, "skills": ["Economics"]}, revision=2)
    assert client.get(base + "/review").json()["skill_omissions"] == [{"unit": "2999", "confirmed": False}]
    move_only = client.get(base + "/review?variant=B").json()
    assert move_only["skill_omissions"] == []
    assert client.post(base + "/export?variant=B", json={"digest": move_only["digest"]}).status_code == 200


def test_planned_element_can_receive_stock_and_scout(client):
    path = "/api/planner/906-06"
    result = client.post(path + "/create-unit", json={"unit": "0999e1", "from": "0999", "name": "Supply"})
    assert result.status_code == 200, result.text
    data = client.get(path).json()
    unit = next(unit for unit in data["units"] if unit["unit"] == "0999e1")
    assert unit["new"] and unit["name"] == "Supply"
    assert unit["transfer_neighbours"]["BM"]["0999"]["kind"] == "Same hex"
    review = client.get(path + "/review").json()
    auto = next(sheet for sheet in review["sheets"] if sheet["name"] == "Auto-GM")
    assert auto["paste_at"] == "B3"
    assert auto["rows"] == [["0999", "Create Unit", "BM", "0999e1", "Current"]]
    assert review["new_valid_units"] == []


def test_valid_units_reminder_only_lists_new_ids_referenced_by_paste_in_orders(client):
    from io import BytesIO
    from openpyxl import load_workbook

    path = "/api/planner/906-06"
    for unit in ("0999e1", "1999", "2999"):
        assert client.post(path + "/create-unit", json={"unit": unit, "from": "0999"}).status_code == 200
    transfers = [{"to": unit, "good": "WARRIORS", "qty": 4, "phase": "BM"} for unit in ("0999e1", "1999")]
    assert client.put(path + "/worksheet/0999", json={"revision": 0, "orders": {"transfers": transfers}}).status_code == 200
    assert client.post("/api/plan/906-06/route", json={"draft": {
        "unit": "1999", "kind": "move", "orders": ["N"]
    }}).status_code == 200
    review = client.get(path + "/review").json()
    assert review["new_valid_units"] == ["0999e1", "1999"]
    assert not review["issues"] and all(sheet["name"] != "Valid Units" for sheet in review["sheets"])

    export = client.post(path + "/export", json={"digest": review["digest"]})
    assert export.status_code == 200, export.text
    workbook = load_workbook(BytesIO(export.content), read_only=True)
    try:
        notes = [value for (value,) in workbook["READ ME"].iter_rows(min_col=1, max_col=1, values_only=True) if value]
        assert "Optional for the orders dropdowns and TNValidator." in notes
        assert "New unit IDs 0999e1, 1999" in notes
        assert "Valid Units" not in workbook.sheetnames
        assert workbook["Transfers"]["B2"].value == "0999e1"
        assert workbook["Auto-GM"]["F3"].value == "Current"
    finally:
        workbook.close()


def test_gm_creation_reminder_and_planned_roster(client):
    from contextlib import closing
    from io import BytesIO

    from openpyxl import load_workbook

    path = "/api/planner/906-06"
    notes = ["Please create tribe 1999 before movement.", "Create tribe 2999 after movement.", "Create tribe 3999."]
    transfers = [{"to": unit, "good": "WARRIORS", "qty": 50, "phase": "BM"} for unit in ("1999", "2999")]
    assert client.put(path + "/worksheet/0999", json={"revision": 0, "orders": {
        "gm": notes, "transfers": transfers,
    }}).status_code == 200
    units = {unit["unit"]: unit for unit in client.get(path).json()["units"]}
    assert units["1999"]["creation"]["from_note"]
    assert units["1999"]["transfer_hexes"]["BM"] == units["0999"]["transfer_hexes"]["BM"]
    assert "2999" not in units  # the note does not establish a before-movement start
    response = client.post("/api/plan/906-06/route", json={
        "draft": {"unit": "1999", "kind": "move", "orders": ["N"]},
    })
    assert response.status_code == 200, response.text

    review = client.get(path + "/review").json()
    assert review["new_valid_units"] == ["1999", "2999"]
    gm = next(sheet for sheet in review["sheets"] if sheet["name"] == "GM Actions")
    assert gm["rows"] == [["0999", note] for note in notes]
    export = client.post(path + "/export", json={"digest": review["digest"]})
    assert export.status_code == 200, export.text
    with closing(load_workbook(BytesIO(export.content), read_only=True)) as workbook:
        rows = workbook["READ ME"].iter_rows(min_col=1, max_col=1, values_only=True)
        assert ("New unit IDs 1999, 2999",) in list(rows)


def test_auto_gm_review_export_and_validator(client):
    import base64
    from io import BytesIO

    from openpyxl import load_workbook

    path = "/api/planner/906-06"
    endpoint = path + "/worksheet/0999"
    auto_gm = {
        "units": [{"action": "Convert Unit", "timing": "AM", "to": "0999g1"}],
        "goods_tribe": [{"action": "Create GT Relationship", "timing": "BM", "to": "1999"}],
        "diplomacy": [{"clan": "0123", "action": ""}],
        "names": [{"name": "=Name as text"}],
        "growth": [{"action": "No Growth"}],
        "villages": [{"hex": "qb1017", "to": "1999"}],
    }
    assert client.put(endpoint, json={"revision": 0, "orders": {"auto_gm": auto_gm}}).status_code == 200
    review = client.get(path + "/review").json()
    assert [(i["section"], i["group"], i["row"]) for i in review["issues"]] == [("Auto-GM", "diplomacy", 1)]
    assert client.post(path + "/export", json={"digest": review["digest"]}).status_code == 400
    auto_gm["diplomacy"][0]["action"] = "Truce"
    assert client.put(endpoint, json={"revision": 1, "orders": {"auto_gm": auto_gm}}).status_code == 200
    assert client.post(path + "/create-unit", json={"unit": "1999", "from": "0999"}).status_code == 200
    review = client.get(path + "/review").json()
    assert not review["issues"]
    assert review["new_valid_units"] == ["1999"]
    sheets = {s.get("section", s["name"]): s for s in review["sheets"] if s["name"] == "Auto-GM"}
    assert {name: s["paste_at"] for name, s in sheets.items()} == {
        "Auto-GM": "B3", "Goods Tribe": "H3", "Diplomacy": None, "Unit names": None,
        "Population growth": None, "Village ownership": None,
    }
    assert "column M" in sheets["Diplomacy"]["instructions"]

    exported = client.post(path + "/export", json={"digest": review["digest"]})
    assert exported.status_code == 200, exported.text
    with BytesIO(exported.content) as stream:
        workbook = load_workbook(stream)
    assert workbook.sheetnames.count("Auto-GM") == 1
    assert workbook["GM Actions"]["B2"].value == "Please create tribe 1999 before movement."
    auto = workbook["Auto-GM"]
    assert tuple(cell.value for cell in auto["B3:F3"][0]) == ("0999", "Convert Unit", "AM", "0999g1", None)
    assert tuple(cell.value for cell in auto["H3:K3"][0]) == ("0999", "Create GT Relationship", "BM", "1999")
    assert auto["M3"].value == "0123" and auto["O3"].value == "Truce"
    assert auto["Q3"].value == "0999" and auto["S3"].data_type == "s"
    assert auto["S3"].value == "=Name as text"
    assert auto["U3"].value == "0999" and auto["V3"].value == "No Growth"
    assert auto["X3"].value == "QB 1017" and auto["Y3"].value == "0999" and auto["Z3"].value == "1999"
    assert auto["N3"].value is None and auto["R3"].value is None

    # A real workbook can have a different row order and prefilled reference cells.
    auto["M3"], auto["N3"], auto["O3"] = "0124", "Neutral", None
    auto["M4"], auto["N4"], auto["O4"] = "0123", "Neutral", "No Truce"
    auto["R3"] = "Existing name"
    with BytesIO() as stream:
        workbook.save(stream)
        encoded = base64.b64encode(stream.getvalue()).decode("ascii")
    workbook.close()
    for baseline in ("plan", "export"):
        response = client.post(path + "/validate-orders", json={"data": encoded, "baseline": baseline})
        assert response.status_code == 200, response.text
        result = response.json()
        assert [(d["sheet"], d["section"], d["kind"], d["cell"]) for d in result["differences"]] == [
            ("Auto-GM", "Diplomacy", "changed", "O4"),
        ]


def test_validate_orders_compares_filled_workbook_to_plan_or_last_export(client):
    import base64
    from io import BytesIO
    from openpyxl import load_workbook

    base = "/api/planner/906-06"
    original = {"cap": 1200, "skills": ["Economics"], "gm": ["Confirm the village."]}
    assert client.put(base + "/worksheet/0999", json={"revision": 0, "orders": original}).status_code == 200
    review = client.get(base + "/review").json()
    exported = client.post(base + "/export", json={"digest": review["digest"]})
    assert exported.status_code == 200
    workbook = load_workbook(BytesIO(exported.content))
    workbook["Tribe_Movement"]["A2"] = "=1+2"
    workbook["Scout_Movement"].delete_rows(2)
    workbook["Transfers"]["D2"] = 1300
    workbook["Transfers"]["E2"] = "AM"
    workbook["Skill_Attempts"].append(["0999", 1, "ECONOMICS"])
    workbook["GM Actions"].append(["0999", "An extra instruction."])
    workbook["GM Actions"]["A4"] = "0999"  # the template can prefill an owner for an empty row
    auto = workbook.create_sheet("Auto-GM")
    auto["M2"], auto["N2"], auto["O2"] = "To Clan", "Current Status", "Declaration"
    auto["M3"], auto["N3"] = "0123", "Neutral"
    auto["M4"], auto["O4"] = "0124", "TRUCE"
    file = BytesIO()
    workbook.save(file)
    workbook.close()
    encoded = base64.b64encode(file.getvalue()).decode("ascii")

    def validate(baseline):
        response = client.post(base + "/validate-orders", json={"data": encoded, "baseline": baseline})
        assert response.status_code == 200, response.text
        return response.json()

    against_export = validate("export")
    assert against_export["exported_at"]
    changes = {(x["kind"], x["sheet"], x["cell"]) for x in against_export["differences"]}
    assert ("missing", "Scout_Movement", None) in changes
    assert ("changed", "Transfers", "D2") in changes and ("changed", "Transfers", "E2") in changes
    assert ("extra", "GM Actions", "A3") in changes
    assert ("extra", "Auto-GM", "M4") in changes and ("extra", "Auto-GM", "M3") not in changes
    assert not any(x["sheet"] == "Tribe_Movement" for x in against_export["differences"])
    assert any(f["cell"] == "B3" and "priority" in f["message"] for f in against_export["findings"])

    assert client.put(base + "/worksheet/0999", json={"revision": 1, "orders": {**original, "cap": 1300}}).status_code == 200
    against_plan = validate("plan")
    assert against_plan["baseline"] == "plan"
    assert not any(x["sheet"] == "Transfers" and x["cell"] == "D2" for x in against_plan["differences"])
    assert any(x["sheet"] == "Transfers" and x["cell"] == "E2" for x in against_plan["differences"])
    assert client.post(base + "/validate-orders", json={"data": "bm90IGFuIHhsc3g="}).status_code == 400


def test_meta(client):
    m = client.get("/api/meta").json()
    assert m["latest_turn"] == "906-05" and m["turns"] == ["906-05"] and m["plan_turns"] == ["906-06"]
    assert any(t["code"] == "PR" and t["colour"] for t in m["terrain"])
    # movement cost for the hover text: where it comes from, and what can't be entered
    t = {x["code"]: x for x in m["terrain"]}
    assert t["PR"]["mp"] == 3 and t["PR"]["mp_source"] == "mandate 10.5" and not t["PR"]["impassable"]
    assert t["O"]["impassable"]
    assert m["unit_names"] == {}   # the sample tribe has no name; named units are listed {id: name}
    # the world grid: sheet rows A-V x columns A-P, each with its climate band
    w = {sh["name"]: sh for sh in m["world"]["sheets"]}
    assert len(w) == 22 * 16 and "VP" in w and "WA" not in w
    assert (w["AA"]["climate"], w["HC"]["climate"], w["LC"]["climate"], w["VA"]["climate"]) ==         ("Cold", "Tropical", "Temp", "Cool")


def test_map(client):
    m = client.get("/api/map").json()
    by = {h["id"]: h for h in m["hexes"]}
    assert by["QB 0916"]["notes"] == ["SALT"] and by["QB 0916"]["verified"]
    assert by["QB 0913"]["how"] == "glimpsed"
    assert by["QB 2005"]["verified"] is False and by["QB 2005"]["terrain"] == "GH"
    assert [u["unit"] for u in m["units"]] == ["0999"]
    assert any(s["kinds"] == ["ford", "river"] for s in m["sides"])
    assert {p["party"] for p in m["paths"]} >= {"move", "scout1"}
    assert [s["name"] for s in m["sheets"]] == ["QB"] and m["borders"] == []   # sample stays inside one sheet
    h = by["QB 1016"]
    assert isinstance(h["x"], float) and isinstance(h["y"], float)
    # as of 906-04 only Wren's 906-04 report exists: one hex plus its unknown ring, and no units yet
    early = client.get("/api/map?as_of=906-04").json()
    assert {x["terrain"] for x in early["hexes"]} == {"GH", None} and len(early["hexes"]) == 7
    assert early["units"] == []


def test_hex_and_plan(client):
    d = client.get("/api/hex/QB 0916").json()
    assert d["resources"] == ["SALT"] and d["history"]
    assert client.get("/api/hex/0999").json()["hex"] == "QB 1016"
    assert client.get("/api/hex/nowhere").status_code == 400
    p = client.get("/api/plan/906-06").json()
    names = [r["name"] for r in p["routes"]]
    assert names == ["0999 move", "0999 scout 1", "0999 scout 2"]
    assert p["routes"][1]["points"][0] == p["routes"][0]["points"][-1]   # scouts leave from the move's end
    # both parties' first step is QB 1014: shared first steps aren't flagged as overlap
    assert p["overlap"] == [] and p["coverage"]["shared_first_steps"] == 1


# --- phase 4: editing plans from the browser ------------------------------------

def preview(client, **body):
    return client.post("/api/plan/906-06/preview", json=body)


def test_preview_draft_does_not_save(client):
    r = preview(client, draft={"unit": "0999", "kind": "scout", "orders": ["S", "S"]})
    assert r.status_code == 200
    p = r.json()
    draft = [x for x in p["routes"] if x["draft"]]
    assert len(draft) == 1 and draft[0]["name"] == "0999 scout 3"     # next free party
    assert p["draft"]["party"] == 3 and len(p["draft"]["next"]) == 6
    assert len(client.get("/api/plan/906-06").json()["routes"]) == 3   # still only the saved ones


def test_preview_extend_to_and_next_costs(client):
    # scouts start after the move (QB 1015); clicking QB 1012 adds a straight line N,N,N
    p = preview(client, draft={"unit": "0999", "kind": "scout", "orders": []}, extend_to="QB 1012").json()
    assert p["draft"]["orders"] == "N,N,N"
    nxt = {n["dir"]: n for n in p["draft"]["next"]}   # route used 6+6+3 = 15: out of MP
    assert p["draft"]["next"] == [] or all(n["result"] == "mp_block" for n in nxt.values())
    p = preview(client, draft={"unit": "0999", "kind": "scout", "orders": ["N"]}).json()
    nxt = {n["dir"]: n for n in p["draft"]["next"]}
    assert nxt["N"]["hex"] == "QB 1013" and nxt["N"]["cost"] == 6 and nxt["N"]["mp_left"] == 3
    assert nxt["S"]["result"] == "ok"


def test_wagon_movement_in_saved_routes_and_preview(client, cfg):
    conn = db.connect(cfg.db_path)
    try:
        conn.execute("UPDATE unit_turn SET inventory_json = ? WHERE unit = '0999'",
                     ('{"Finished Goods": {"Wagon": 1}}',))
        conn.commit()
        importer.add_correction(conn, cfg, hex="QB 1015", kind="terrain", value="LCM")
        plans.set_unit_mover(cfg, "0999", "mounted")
    finally:
        conn.close()

    saved = client.get("/api/plan/906-06").json()["routes"]
    move = next(r for r in saved if r["kind"] == "move")
    assert (move["mover"], move["mp"], move["end"], move["stop_kind"]) == ("wagons", 18, "QB 1016", "wagon_block")
    assert "Low Conifer Mountains" in move["stop"]
    scouts = [r for r in saved if r["kind"] == "scout"]
    assert all(r["mover"] == "scout" and r["sim"]["start"] == "QB 1016" and r["sim"]["steps"][0]["result"] == "ok"
               for r in scouts)

    draft = {"unit": "0999", "kind": "move", "orders": []}
    payload = preview(client, draft=draft).json()
    assert next(n for n in payload["draft"]["next"] if n["dir"] == "N")["result"] == "wagon_block"
    payload = preview(client, draft={**draft, "mover": "mounted"}).json()
    assert next(n for n in payload["draft"]["next"] if n["dir"] == "N")["cost"] == 10

    conn = db.connect(cfg.db_path)
    try:
        importer.add_correction(conn, cfg, hex="QB 1016", kind="pass", dir="N", value="")
        conn.execute("UPDATE unit_turn SET inventory_json = '{}' WHERE unit = '0999'")
        conn.commit()
    finally:
        conn.close()
    payload = preview(client, draft={**draft, "mover": "wagons"}).json()
    north = next(n for n in payload["draft"]["next"] if n["dir"] == "N")
    assert (north["result"], north["cost"], north["mp_left"]) == ("ok", 7, 11)


def test_foot_scout_keeps_zero_horses_through_preview_copy_load_and_export(client, cfg, tmp_path):
    from io import BytesIO
    from openpyxl import load_workbook

    draft = {"unit": "0999", "kind": "scout", "orders": ["N"] * 5,
             "start": "QB 1516", "scouts": 2, "horses": 0}
    payload = preview(client, draft=draft).json()
    route = next(r for r in payload["routes"] if r["draft"])
    assert (route["horses"], route["mp"], route["end"]) == (0, 8, "QB 1514")
    assert route["sim"]["steps"][-1]["result"] == "mp_block"
    partial = preview(client, draft={**draft, "orders": ["N", "N"]}).json()
    assert next(step for step in partial["draft"]["next"] if step["dir"] == "N")["result"] == "mp_block"
    mounted = preview(client, draft={**draft, "horses": 2}).json()
    assert next(r for r in mounted["routes"] if r["draft"])["mp"] == 15

    path = "/api/plan/906-06"
    saved = client.post(path + "/route", json={"draft": draft})
    assert saved.status_code == 200, saved.text
    party = saved.json()["party"]
    assert client.post(path + "/copy", json={"from": "main", "to": "B"}).status_code == 200
    for variant in ("main", "B"):
        routes = client.get(path, params={"variant": variant}).json()["routes"]
        saved_route = next(r for r in routes if r["kind"] == "scout" and r["party"] == party)
        assert (saved_route["horses"], saved_route["mp"]) == (0, 8)

    clipboard = "/api/planner/906-06"
    review = client.get(clipboard + "/review?variant=B").json()
    result = client.post(clipboard + "/export?variant=B", json={"digest": review["digest"]})
    assert result.status_code == 200, result.text
    workbook = load_workbook(BytesIO(result.content), read_only=True)
    try:
        scout_rows = list(workbook["Scout_Movement"].values)
        assert any(row[1:4] == ("0999", 2, 0) for row in scout_rows[1:])
    finally:
        workbook.close()

    conn = db.connect(cfg.db_path)
    try:
        _, snapshot, _ = plans.export(conn, cfg, "906-06", outdir=tmp_path, variant="B")
        plans.load(conn, snapshot)
        restored = next(r for r in plans.routes(conn, "906-06", "B") if r["kind"] == "scout" and r["party"] == party)
        assert restored["horses"] == 0
    finally:
        conn.close()


def test_preview_errors(client):
    assert preview(client, draft={"unit": "nope", "kind": "scout"}).status_code == 400
    assert preview(client, draft={"unit": "0999", "kind": "scout", "orders": ["UP"]}).status_code == 400
    r = preview(client, draft={"unit": "0999", "kind": "scout", "orders": ["NW", "FRR"]}, extend_to="QB 1010")
    assert r.status_code == 400 and "follow" in r.json()["detail"]
    r = preview(client, draft={"unit": "0999", "kind": "scout", "orders": []}, extend_to="QB 1001")
    assert r.status_code == 400   # 14 steps: more than the 9 the sheet allows


def test_save_edit_replace_and_delete(client):
    r = client.post("/api/plan/906-06/route", json={"draft": {"unit": "0999", "kind": "scout", "orders": ["S"]}})
    assert r.status_code == 200 and r.json()["party"] == 3
    # editing party 3 and moving it to party 5 replaces it rather than duplicating it
    r = client.post("/api/plan/906-06/route", json={
        "draft": {"unit": "0999", "kind": "scout", "party": 5, "orders": ["S", "S"], "mission": "locate"},
        "replace": ["0999", "scout", 3]})
    assert r.status_code == 200
    routes = {x["name"]: x for x in client.get("/api/plan/906-06").json()["routes"]}
    assert "0999 scout 3" not in routes and routes["0999 scout 5"]["orders"] == "S,S"
    assert routes["0999 scout 5"]["mission"] == "LOCATE"
    r = client.delete("/api/plan/906-06/route?unit=0999&kind=scout&party=5", headers={"X-Tribemap": "1"})
    assert r.json() == {"removed": 1, "dropped_scouts": 0}
    assert client.post("/api/plan/906-06/route", json={"draft": {"unit": "0999", "kind": "move"}}).status_code == 400


def test_new_unit_in_a_new_plan(client):
    r = client.post("/api/plan/906-07/route", json={"draft": {"unit": "1999", "kind": "move", "orders": ["NE"],
                                                               "start": "qb 1016", "mover": "mounted"}})
    assert r.status_code == 200
    p = client.get("/api/plan/906-07").json()
    assert p["routes"][0]["end"] == "QB 1116" and p["routes"][0]["mp"] == 27
    assert "906-07" in client.get("/api/meta").json()["plan_turns"]


def test_map_padding_and_extra(client):
    base = len(client.get("/api/map").json()["hexes"])
    wide = client.get("/api/map?pad=3&extra=QB 2510").json()["hexes"]
    assert len(wide) > base and "QB 2510" in {h["id"] for h in wide}


def test_export_from_browser(client, cfg):
    r = client.post("/api/plan/906-06/export", json={})
    assert r.status_code == 200 and r.json()["xlsx"].endswith("0999_906_6_PlanPaste.xlsx")


def test_writes_only_from_this_page(client):
    body = {"draft": {"unit": "0999", "kind": "scout", "orders": ["S"]}}
    assert client.post("/api/plan/906-06/route", json=body,
                       headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post("/api/plan/906-06/route", content='{"draft":{}}',
                       headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.delete("/api/plan/906-06/route?unit=0999&kind=move").status_code == 403
    assert client.get("/api/meta", headers={"Host": "attacker.example"}).status_code == 403
    assert client.post("/api/plan/906-06/route", json=body,
                       headers={"Origin": "http://127.0.0.1:8507"}).status_code == 200


def test_terrain_icons(client):
    from tribemap.icons import ICONS
    from tribemap.terrain import TerrainTable
    from tribemap import config
    codes = set(TerrainTable(config.PACKAGE_DATA / "terrain.csv").by_code)
    assert codes <= set(ICONS), f"terrain codes without an icon: {codes - set(ICONS)}"
    icons = client.get("/api/meta").json()["icons"]
    for code, shapes in icons.items():
        for sh in shapes:
            pts = sh.get("pts") or [sh["c"]]
            # every icon stays inside its hex (with a margin) and clear of the terrain code at the bottom
            assert all(abs(x) < 0.9 - abs(y) / 3 ** 0.5 and -0.3 < y < 0.55 for x, y in pts), code


def test_autoscout_and_move_change_from_browser(client):
    r = client.post("/api/plan/906-06/autoscout", json={"unit": "0999"})
    assert r.status_code == 200 and len(r.json()["added"]) == 6   # 2 parties already planned
    # previewing a changed move warns how many scout routes saving would remove
    p = client.post("/api/plan/906-06/preview", json={"draft": {"unit": "0999", "kind": "move", "orders": ["S"]},
                                                      "replace": ["0999", "move", None]}).json()
    assert p["draft"]["drops_scouts"] == 8
    r = client.post("/api/plan/906-06/route", json={"draft": {"unit": "0999", "kind": "move", "orders": ["S"]},
                                                    "replace": ["0999", "move", None]})
    assert r.json()["dropped_scouts"] == 8
    assert [x["kind"] for x in client.get("/api/plan/906-06").json()["routes"]] == ["move"]


def test_import_report_from_the_page(client, cfg):
    import base64
    from conftest import SAMPLE
    newer = SAMPLE.replace("906-05 (#77)", "906-06 (#78)").replace("906-06 (#78), 18/11", "906-07 (#79), 18/12")
    body = {"filename": "0999_906_06_Results.txt", "data": base64.b64encode(newer.encode()).decode()}
    # the check reads it without changing anything
    d = client.post("/api/import", json={**body, "dry_run": True}).json()
    assert d["turn"] == "906-06" and d["new_turn"] and d["units"] == ["0999"]
    from pathlib import PureWindowsPath
    assert d["plans_to_archive"] == ["906-06 main"]
    assert PureWindowsPath(d["saved_to"]).as_posix() == "906-6/0999_906_06_Results.txt"
    assert not (cfg.game_dir / "906-6" / "0999_906_06_Results.txt").exists()
    # importing saves it in the turn folder, loads it, and archives + clears the plans
    d = client.post("/api/import", json=body).json()
    assert d["observations"] > 0 and [a["plan"] for a in d["archived"]] == ["906-06 main"]
    assert (cfg.game_dir / "906-6" / "0999_906_06_Results.txt").exists()
    assert client.get("/api/meta").json()["latest_turn"] == "906-06"
    # what happened in 906-06 becomes that turn's plan, and 906-07 starts empty
    assert client.get("/api/meta").json()["plans"] == [{"turn": "906-06", "variant": "main"},
                                                       {"turn": "906-07", "variant": "main"}]
    assert d["next_plan"] == "906-07"
    assert any("Duskholm" in u["text"] for u in d["unparsed"])     # unplaced lines come back for review
    # junk is refused
    bad = {"filename": "notes.txt", "data": base64.b64encode(b"hello").decode()}
    assert client.post("/api/import", json=bad).status_code == 400
    assert client.post("/api/import", json={"filename": "x.exe", "data": ""}).status_code == 400


def test_special_hexes_are_flagged(client):
    by = {h["id"]: h for h in client.get("/api/map").json()["hexes"]}
    # the sample's scout 5 found "Duskholm" and "Mercenary Aldo Brenn" in QB 1117
    assert by["QB 1117"]["specials"] == ["Duskholm", "Mercenary Aldo Brenn"]
    assert by["QB 1016"]["specials"] == [] and by["QB 1016"]["resources"] == ["COAL"]
    assert by["QB 0916"]["resources"] == ["SALT"]


def test_people_i_know(client, cfg):
    from tribemap.cli import main
    main(["contact", "add", "0123", "Aldric", "--email", "m@example.com", "--relation", "truce"])
    main(["contact", "at", "0123", "QB 2710", "--unit", "1123", "--turn", "906-05"])   # their word, far away
    people = {p["unit"]: p for p in client.get("/api/map").json()["people"]}
    # our report's sightings (verified) and what the contact told us (unverified), named from contacts.csv
    assert people["0123"]["verified"] and people["0123"]["name"] == "Aldric" and people["0123"]["clan"] == "0123"
    assert people["0123e1"]["name"] == "Aldric"
    assert people["1123"]["verified"] is False and people["1123"]["provider"] == "Aldric"
    assert people["1123"]["hex"] == "QB 2710" and people["1123"]["turn"] == "906-05"
    # a hex known only from their word isn't drawn as map ground (it would only stretch the view)
    assert "QB 2710" not in {h["id"] for h in client.get("/api/map").json()["hexes"]}
    # updating a contact keeps what isn't given again
    main(["contact", "add", "0123", "--discord", "aldric_tn"])
    from tribemap import queries
    assert queries.contacts(cfg)["0123"] == {"name": "Aldric", "email": "m@example.com", "discord": "aldric_tn",
                                             "relation": "truce", "truce": "", "note": ""}
    # a declared truce shows them blue on the map
    assert not people["1123"]["truce"]
    main(["contact", "add", "0123", "--truce"])
    assert all(p["truce"] for p in client.get("/api/map").json()["people"] if p["clan"] == "0123")


def test_people_positions_move_with_new_information(client, cfg, sample_file):
    from tribemap.cli import main
    where = lambda: {p["unit"]: p for p in client.get("/api/map").json()["people"]}["0123"]
    first = where()
    assert first["verified"] and first["turn"] == "906-05" and first["age"] == 0
    # an older word from them doesn't move them; a newer one does
    main(["contact", "at", "0123", "QB 1520", "--turn", "906-04"])
    assert where()["hex"] == first["hex"]
    main(["contact", "at", "0123", "QB 1520", "--turn", "906-06"])
    assert where()["hex"] == "QB 1520" and not where()["verified"]
    # a newer report of ours that sights them somewhere else moves them again (and counts as seen)
    newer = sample_file.with_name("0999_906_07_Results.txt")
    newer.write_text(sample_file.read_text(encoding="utf-8").replace("906-06 (#78), 18/11", "906-08 (#80), 18/01")
                     .replace("906-05 (#77)", "906-07 (#79)").replace("Scout 5:Scout SE-BF", "Scout 5:Scout S-BF"),
                     encoding="utf-8")
    main(["import", str(newer)])
    now = where()
    assert now["turn"] == "906-07" and now["verified"] and now["hex"] not in ("QB 1520", first["hex"])


def test_position_known_only_to_the_sheet(client):
    from tribemap.cli import main
    main(["contact", "add", "0123", "Aldric"])
    main(["contact", "at", "0123", "rb", "--unit", "2123", "--turn", "906-05"])
    p = {q["unit"]: q for q in client.get("/api/map").json()["people"]}["2123"]
    assert p["hex"] == "RB 1511" and p["approx"] and p["note"] == "somewhere on sheet RB"
    assert not {q["unit"]: q for q in client.get("/api/map").json()["people"]}["0123"]["approx"]


def test_history_tracks(client, cfg, sample_file):
    from tribemap.cli import main
    newer = sample_file.with_name("0999_906_06_Results.txt")
    newer.write_text(sample_file.read_text(encoding="utf-8").replace("906-06 (#78), 18/11", "906-07 (#79), 18/12")
                     .replace("906-05 (#77)", "906-06 (#78)").replace("QB 1016, (Previous Hex = QB 1017)",
                                                                      "QB 1015, (Previous Hex = QB 1016)"),
                     encoding="utf-8")
    main(["import", str(newer)])
    main(["contact", "at", "0123", "QB 1520", "--turn", "906-07"])   # their word, after we last saw them
    tracks = {t["unit"]: t for t in client.get("/api/history").json()["tracks"]}
    ours = tracks["0999"]
    assert ours["own"] and [(x["turn"], x["hex"]) for x in ours["turns"]] == [("906-05", "QB 1016"), ("906-06", "QB 1015")]
    assert len(ours["turns"][1]["path"]) == 2   # from the hex it left to where it ended
    theirs = tracks["0123"]
    assert not theirs["own"] and [(x["turn"], x["verified"]) for x in theirs["turns"]] ==         [("906-05", True), ("906-06", True), ("906-07", False)]
    # only the turns asked for
    tracks = {t["unit"]: t for t in client.get("/api/history?first=906-06&last=906-06").json()["tracks"]}
    assert [x["turn"] for x in tracks["0999"]["turns"]] == ["906-06"]
    assert [x["turn"] for x in tracks["0123"]["turns"]] == ["906-06"]


def test_export_as_a_download(client, cfg):
    # the browser-only version has no turn folders: the workbook comes back as a file instead
    r = client.get("/api/plan/906-06/paste-in")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert r.headers["content-disposition"] == 'attachment; filename="0999_906_6_PlanPaste.xlsx"'
    assert not (cfg.game_dir / "906-6" / "0999_906_6_PlanPaste.xlsx").exists()
