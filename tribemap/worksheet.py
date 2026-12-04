"""Editable unit orders and their paste-in rows."""
import hashlib
import json
import math
import re
from datetime import datetime, timezone

from . import coords


# Columns match the official Auto-GM tab. Keyed sections have entry instructions
# because the official workbook may already have rows in a different order.
AUTO_GM_SECTIONS = {
    "units": (2, "", ("From_Unit", "Action", "Timing", "To_Unit", "NewUnitDirection"), None),
    "goods_tribe": (8, "Goods Tribe", ("Goods_Tribe", "Action", "Timing", "Subordinate_Unit"), None),
    "diplomacy": (13, "Diplomacy", ("To Clan", "Current Status", "Declaration"),
                  "Match the clan in column M and enter the declaration in O. If the clan is missing, add its ID as text in M."),
    "names": (17, "Unit names", ("UnitNumber", "Unit Current Name", "Unit New Name"),
              "Match the reported unit in column Q and enter the new name in S."),
    "growth": (21, "Population growth", ("UnitNumber", "No Growth?"),
               "Match the unit in column U or add it to an empty row. Enter No Growth in V for this turn."),
    "villages": (24, "Village ownership", ("VillageHex", "CurrentUnitOwner", "NewUnitOwner"),
                 "Match the village and current owner in columns X and Y. Enter the new owner in Z."),
}
AUTO_GM_COLUMNS = {col: (section, instructions) for col, section, _, instructions in AUTO_GM_SECTIONS.values()}

CREATE_NOTE = re.compile(
    r"^\s*(?:please\s+)?create\s+(?:(?:a\s+)?(?:new\s+)?(?:tribe|element|unit|garrison|fleet|courier)\s+)?"
    r"(\d{4}(?:[a-z]\d+)?)\b", re.IGNORECASE | re.MULTILINE)
# Only infer a starting hex for a simple pre-movement instruction. Qualified
# orders can still supply an ID for the reminder without placing a unit.
_PRE_MOVE_CREATION = re.compile(
    CREATE_NOTE.pattern + r"(?:[ \t]+(?:before movement|after activities|BM))?[ \t]*[.!]?[ \t]*",
    re.IGNORECASE)


def drafts(conn, turn, variant):
    return {row["unit"]: {"revision": row["revision"], "orders": json.loads(row["data"])}
            for row in conn.execute("SELECT unit, revision, data FROM plan_worksheet WHERE turn=? AND variant=?",
                                    (turn, variant))}


def unit_id(value):
    return isinstance(value, str) and re.fullmatch(r"\d{4}(?:[a-z]\d+)?", value)


def creation_ids(text):
    """Recognise explicit creation instructions in GM Actions."""
    return (match.lower() for match in CREATE_NOTE.findall(text or ""))


def planned_creations(saved, positions=()):
    """Read explicit plans and simple GM instructions from reported units."""
    creations = {unit: entry["orders"]["creation"] for unit, entry in saved.items()
                 if entry["orders"].get("creation")}
    mentioned = {}
    for source, entry in saved.items():
        if source not in positions:
            continue
        for note in entry["orders"].get("gm", ()):
            for line in note.splitlines():
                match = _PRE_MOVE_CREATION.fullmatch(line)
                if not match:
                    continue
                unit = match[1].lower()
                if unit not in positions and unit[1:4] == source[1:4] and (len(unit) == 4 or unit[:4] == source[:4]):
                    mentioned.setdefault(unit, set()).add(source)
    creations.update({unit: {"from": next(iter(sources)), "name": "", "from_note": True}
                      for unit, sources in mentioned.items() if len(sources) == 1 and unit not in creations})
    return creations


def quantity(n):
    # Excel preserves up to 15 significant digits in numeric cells.
    return type(n) is int and 0 <= n <= 999_999_999_999_999


def valid_estimate(value):
    return type(value) in (int, float) and 0 <= value <= 999_999_999_999_999 and math.isfinite(value)


def validate(orders):
    if not isinstance(orders, dict):
        raise ValueError("Orders must be an object")
    creation = orders.get("creation")
    if creation is not None and (not isinstance(creation, dict) or not unit_id(creation.get("from")) or
            not isinstance(creation.get("name", ""), str) or type(creation.get("via_gm", False)) is not bool):
        raise ValueError("Invalid planned unit")
    for field in ("rows", "transfers", "skills", "gm", "comments", "research"):
        if not isinstance(orders.get(field, []), list):
            raise ValueError(f"{field} must be a list")
    for row in orders.get("rows", []):
        if (not isinstance(row, list) or len(row) not in (3, 4) or not isinstance(row[0], str)
                or not quantity(row[1]) or (len(row) == 4 and not isinstance(row[3], dict))):
            raise ValueError("Invalid activity row or quantity (maximum 15 digits)")
        rate = row[2]
        if rate is not None and not valid_estimate(rate):
            raise ValueError("Invalid provision estimate")
        if len(row) == 4:
            fields = row[3]
            if any(not isinstance(fields.get(key, ""), str) for key in ("activity", "item", "distinction")):
                raise ValueError("Activity, item and distinction must be text")
            for field in ("implements", "materials"):
                pairs = fields.get(field, [])
                if not isinstance(pairs, list) or len(pairs) > 20 or any(
                    not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str)
                    or not quantity(pair[1]) for pair in pairs
                ):
                    raise ValueError(f"Invalid {field} (up to 20 per activity)")
            outputs = fields.get("outputs", [])
            if not isinstance(outputs, list) or len(outputs) > 20 or any(
                not isinstance(out, list) or len(out) != 3 or not isinstance(out[0], str)
                or not valid_estimate(out[1]) or out[2] not in ("total", "per worker") for out in outputs
            ):
                raise ValueError("Invalid output estimate")
    if orders.get("cap") is not None and not quantity(orders["cap"]):
        raise ValueError("Invalid provision cap (maximum 15 digits)")
    for row in orders.get("transfers", []):
        if (not isinstance(row, dict) or not quantity(row.get("qty")) or row.get("phase") not in ("BM", "AM")
                or row.get("external") not in (None, "send", "receive")
                or any(not isinstance(row.get(key, ""), str) for key in ("to", "good", "notes"))):
            raise ValueError("Invalid transfer row or quantity (maximum 15 digits)")
    auto_gm = orders.get("auto_gm", {})
    if not isinstance(auto_gm, dict) or auto_gm.keys() - AUTO_GM_SECTIONS.keys():
        raise ValueError("Invalid Auto-GM draft")
    for field, rows in auto_gm.items():
        if not isinstance(rows, list) or len(rows) > 100 or any(
            not isinstance(row, dict) or any(not isinstance(value, str) or len(value) > 32767 for value in row.values())
            for row in rows
        ):
            raise ValueError(f"Invalid Auto-GM {field} rows")
    if type(orders.get("skill_omission_confirmed", False)) is not bool:
        raise ValueError("Invalid skill omission confirmation")
    if len(orders.get("skills", [])) > 3:
        raise ValueError("At most three skill attempts per unit")
    for field in ("skills", "gm", "comments", "research"):
        if any(not isinstance(value, str) or len(value) > 32767 for value in orders.get(field, [])):
            raise ValueError(f"Invalid text in {field}")


class ChangedDraft(ValueError):
    pass


def save(conn, turn, variant, unit, orders, expected):
    if not unit_id(unit) or type(expected) is not int or expected < 0:
        raise ValueError("Invalid unit or draft version")
    validate(orders)
    data = json.dumps(orders, allow_nan=False)
    if len(data) > 250_000:
        raise ValueError("Unit orders are too large")
    with conn:
        conn.execute("INSERT OR IGNORE INTO plan (turn, variant) VALUES (?, ?)", (turn, variant))
        current = conn.execute("SELECT revision, data FROM plan_worksheet WHERE turn=? AND variant=? AND unit=?",
                               (turn, variant, unit)).fetchone()
        revision = current["revision"] if current else 0
        if current and json.loads(current["data"]) == orders:
            return revision
        if revision != expected:
            raise ChangedDraft("This draft changed in another tab. Reload it before saving again.")
        conn.execute(
            """INSERT INTO plan_worksheet (turn, variant, unit, data, revision) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(turn, variant, unit) DO UPDATE SET data=excluded.data, revision=excluded.revision""",
            (turn, variant, unit, data, revision + 1),
        )
    return revision + 1


def _activity_details(fields, catalogue):
    by_key = {(r["activity"], r["item"], r["distinction"]): r for r in catalogue}
    aliases = {
        "HUNTING": ("HUNTING", "PROVS", "NONE"), "FISHING": ("FISHING", "PROVS", "NONE"),
        "FURRIER": ("FURRIER", "FURRIER", "NONE"), "HERDING": ("HERDING", "ANIMALS", "NONE"),
        "WOODWORK · CLUBS": ("WOODWORK", "CLUB", "FOREST"), "WOODWORK · WAGONS": ("WOODWORK", "WAGON", "NONE"),
        "FORESTRY": ("FORESTRY", "LOG", "NONE"), "CURING": ("CURING", "SKIN", "NONE"),
        "TANNING": ("TANNING", "SKIN", "NONE"),
    }
    for activity, item, distinction in by_key:
        label = " · ".join(v for i, v in enumerate((activity, item, distinction))
                           if v and v != "NONE" and (i == 0 or v != activity))
        aliases.setdefault(label, (activity, item, distinction))
    for row in fields:
        label, workers, _ = row[:3]
        extra = row[3] if len(row) > 3 else {}
        codes = tuple(extra.get(key, "").strip().upper() for key in ("activity", "item", "distinction"))
        codes = (codes[0], codes[1], codes[2] or "NONE") if any(codes) else aliases.get(label.strip().upper())
        yield label, workers, codes, extra.get("implements", [])


def tribe_creation_action(unit):
    return f"Please create tribe {unit} before movement."


def _auto_gm_values(field, unit, row):
    action, timing = row.get("action", ""), row.get("timing", "")
    target = row.get("to", "").strip().lower()
    if field == "units":
        direction = row.get("direction", "") or ("Current" if action == "Create Unit" else None)
        if (action not in ("Create Unit", "Convert Unit", "Absorb Unit") or timing not in ("BM", "AM")
                or not unit_id(target) or target == unit or direction not in (None, "Current", *coords.DIRS)):
            raise ValueError("Choose an action, BM or AM and a different, valid target unit ID.")
        if action == "Create Unit" and len(target) == 4:
            raise ValueError("Use GM Actions for new tribes so you can include skill transfers.")
        return [unit, action, timing, target, direction]
    if field == "goods_tribe":
        if (action not in ("Create GT Relationship", "Dissolve GT Relationship") or timing not in ("BM", "AM")
                or not unit_id(target) or target == unit):
            raise ValueError("Choose a relationship action, BM or AM and a different subordinate unit.")
        return [unit, action, timing, target]
    if field == "diplomacy":
        clan = row.get("clan", "").strip()
        if not re.fullmatch(r"[0-9]{3,4}", clan) or action not in ("Truce", "No Truce", "WAR"):
            raise ValueError("Enter a 3- or 4-digit clan ID and choose a declaration.")
        return [clan, None, action]
    if field == "names":
        name = row.get("name", "").strip()
        if not name:
            raise ValueError("Enter a new name.")
        return [unit, None, name]
    if field == "growth":
        if action != "No Growth":
            raise ValueError("Select No Growth for this turn or remove this row.")
        return [unit, action]
    hex_pos = coords.try_parse(row.get("hex", ""))
    if hex_pos is None or not unit_id(target) or target == unit:
        raise ValueError("Enter a village hex and a different, valid new owner.")
    return [coords.label(hex_pos), unit, target]


def _auto_gm_blocks(saved, issues):
    blocks = {field: [] for field in AUTO_GM_SECTIONS}
    seen = set()

    def add(field, unit, index, values):
        one_per = {"diplomacy": 0, "names": 0, "growth": 0, "villages": 0}.get(field)
        if field == "units" and values[1] == "Create Unit":
            one_per = 3
        if one_per is not None:
            key = field, values[one_per]
            if key in seen:
                issues.append({"unit": unit, "section": "Auto-GM", "row": index, "group": field,
                               "message": f"Auto-GM already has a {field.replace('_', ' ')} order for {key[1]}."})
                return
            seen.add(key)
        first = AUTO_GM_SECTIONS[field][0]
        blocks[field].append([None] * (first - 1) + values)

    for unit, draft in sorted(saved.items()):
        orders = draft["orders"]
        creation = orders.get("creation")
        if creation and not creation.get("via_gm"):
            add("units", unit, None, [creation["from"], "Create Unit", "BM", unit, "Current"])
        for field, rows in orders.get("auto_gm", {}).items():
            for index, row in enumerate(rows, 1):
                try:
                    if creation and field == "names":
                        raise ValueError("Name a unit created this turn through GM Actions.")
                    values = _auto_gm_values(field, unit, row)
                except ValueError as exc:
                    issues.append({"unit": unit, "section": "Auto-GM", "row": index, "group": field, "message": str(exc)})
                    continue
                add(field, unit, index, values)
    return [("Auto-GM", [""] * (col - 1) + list(headers), blocks[field], col)
            for field, (col, _, headers, _) in AUTO_GM_SECTIONS.items()]


def blocks(saved, routes, catalogue, goods_codes, skills):
    """The editable worksheet ranges, incomplete orders and generated cap row indices."""
    activities, transfers, attempts, gm, comments, research, issues = [], [], [], [], [], [], []
    for unit, entry in sorted(saved.items()):
        creation = entry["orders"].get("creation")
        if creation and creation.get("via_gm"):
            gm.append([creation["from"], tribe_creation_action(unit)])
    cap_rows = []
    scout_counts = {}
    for r in routes:
        if r["kind"] == "scout":
            scout_counts[r["unit"]] = scout_counts.get(r["unit"], 0) + r["scouts"]
    for unit in sorted(set(saved) | (set(scout_counts) if saved else set())):
        orders = saved.get(unit, {}).get("orders", {})
        for i, (label, workers, codes, implements) in enumerate(_activity_details(orders.get("rows", []), catalogue), 1):
            if not codes or not all(codes) or codes[0] == "SCOUTING" or not workers:
                issues.append({"unit": unit, "section": "Activities", "row": i,
                               "message": f"{label}: enter activity and item codes and a positive quantity."})
                continue
            row = [None, unit, *codes, workers, *([None] * 5)]
            if any(not code.strip() or not qty for code, qty in implements):
                issues.append({"unit": unit, "section": "Activities", "row": i,
                               "message": f"{label}: give each implement a code and a positive quantity."})
            for code, qty in implements:
                row.extend((goods_codes.get(code.strip().upper(), code.strip().upper()), qty))
            activities.append(row)
        if scout_counts.get(unit):
            activities.append([None, unit, "SCOUTING", "SCOUTING", "NONE", scout_counts[unit]])
        for i, r in enumerate(orders.get("transfers", []), 1):
            if not unit_id(r.get("to")) or not r.get("good", "").strip() or not r["qty"]:
                issues.append({"unit": unit, "section": "Transfers", "row": i,
                               "message": "Choose a recipient, good and positive quantity."})
                continue
            good = r["good"].strip().upper()
            sender, recipient = (r["to"], unit) if r.get("external") == "receive" else (unit, r["to"])
            transfers.append([sender, recipient, goods_codes.get(good, good), r["qty"], r["phase"], r.get("notes", "") or None])
        if orders.get("cap") is not None:
            cap_rows.append(len(transfers))
            transfers.append([unit, unit, "PROVS", orders["cap"], "BM", None])
        for i, topic in enumerate(orders.get("skills", []), 1):
            if topic.strip():
                name = skills.get(topic, {}).get("skill", topic)
                attempts.append([unit, i, name.strip().upper()])
        for field, output in (("gm", gm), ("comments", comments), ("research", research)):
            output.extend([unit, value.strip()] for value in orders.get(field, []) if value.strip())
    result = [
        ("Tribes_Activities", ["UnitName", "TRIBE", "ACTIVITY", "ITEM", "DISTINCTION", "PEOPLE", "SLAVES",
                               "SPECIALISTS", "JOINT", "OWNING_TRIBE", "Building"] +
         [label for i in range(1, 21) for label in (f"Implement_{i}", f"Imp_{i}_Number")], activities, 2),
        ("Transfers", ["From", "To", "Item", "Quantity", "Transfer_Timing", "Notes"], transfers, 1),
        ("Skill_Attempts", ["TRIBE", "ORDER", "TOPIC"], attempts, 1),
        ("GM Actions", ["Unit", "What does the GM need to do?"], sorted(gm, key=lambda row: row[0]), 1),
        ("Comments", ["Unit", "Message/Notes"], comments, 1),
        ("Research_Attempts", ["TRIBE", "TOPIC"], research, 1),
    ] + _auto_gm_blocks(saved, issues)
    # Paste only through the last populated column; formula columns are excluded.
    return [(name, headers[:max(len(r) for r in data)], data, col)
            for name, headers, data, col in result if data], issues, cap_rows


def record_export(conn, turn, variant, snapshot):
    encoded = json.dumps(snapshot, sort_keys=True, ensure_ascii=False)
    digest = fingerprint(snapshot["plan"])
    conn.execute("INSERT INTO plan_export VALUES (?, ?, ?, ?, ?) ON CONFLICT(turn, variant, digest)"
                 " DO UPDATE SET exported_at=excluded.exported_at",
                 (turn, variant, digest, datetime.now(timezone.utc).isoformat(), encoded))
    conn.commit()
    return digest


def fingerprint(snapshot):
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def last_export(conn, turn, variant):
    row = conn.execute("SELECT digest, exported_at, snapshot FROM plan_export WHERE turn=? AND variant=?"
                       " ORDER BY exported_at DESC, rowid DESC LIMIT 1", (turn, variant)).fetchone()
    return dict(row) if row else None


def previous_export(conn, turn, variant):
    row = conn.execute("SELECT turn, variant, snapshot FROM plan_export WHERE turn < ? "
                       "ORDER BY turn DESC, variant = ? DESC, exported_at DESC LIMIT 1", (turn, variant)).fetchone()
    if not row:
        return None
    snapshot = json.loads(row["snapshot"])
    plan = snapshot["plan"]
    return {"turn": row["turn"], "variant": row["variant"], "worksheet": plan.get("worksheet", {}) if isinstance(plan, dict) else {},
            "estimates": snapshot.get("estimates", {})}
