"""Read-only validation and comparison of an official TribeNet orders workbook."""
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from difflib import SequenceMatcher
from io import BytesIO
import re
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from . import planner, unitsheet, worksheet

MAX_BYTES = 20 * 1024 * 1024
MAX_ROWS = 10_000
UNIT_FIELDS = {"TRIBE", "FOLLOWTRIBE", "UNIT", "OWNINGTRIBE", "FROM", "TO", "FROMUNIT", "TOUNIT",
               "GOODSTRIBE", "SUBORDINATEUNIT", "UNITNUMBER", "CURRENTUNITOWNER", "NEWUNITOWNER"}
TEXT_FIELDS = {"NOTES", "MESSAGENOTES", "WHATDOESTHEGMNEEDTODO", "UNITNEWNAME", "UNITCURRENTNAME"}
NUMBER_FIELDS = {"PEOPLE", "SLAVES", "SPECIALISTS", "QUANTITY", "NOOFSCOUTS", "NOOFHORSES", "ORDER"}
PREFILLED_SECTIONS = {"GM Actions": "WHATDOESTHEGMNEEDTODO", "Comments": "MESSAGENOTES",
                      "Diplomacy": "DECLARATION", "Unit names": "UNITNEWNAME",
                      "Population growth": "NOGROWTH", "Village ownership": "NEWUNITOWNER"}
CREATE_NOTE = re.compile(
    r"^\s*(?:please\s+)?create\s+(?:(?:a\s+)?(?:new\s+)?(?:tribe|element|unit|garrison|fleet|courier)\s+)?"
    r"(\d{4}(?:[a-z]\d+)?)\b", re.IGNORECASE | re.MULTILINE)


def key(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


@dataclass(frozen=True)
class Sheet:
    name: str
    fields: tuple
    identity: tuple
    required: tuple
    start: int = 1
    header: int = 1
    section: str = ""


def sheet(name, fields, identity, required, **options):
    return Sheet(name, tuple(fields.split("|")), tuple(identity.split()), tuple(required.split()), **options)


SHEETS = (
    sheet("Tribe_Movement", "TRIBE|FOLLOW_TRIBE|MovementType|Hex|" +
          "|".join(f"MOVEMENT_{i}" for i in range(1, planner.MAX_ORDERS["move"] + 1)),
          "TRIBE", "TRIBE"),
    sheet("Scout_Movement", "TRIBE|No_of_Scouts|No_of_Horses|Mission|" +
          "|".join(f"Movement{i}" for i in range(1, planner.MAX_ORDERS["scout"] + 1)),
          "TRIBE", "TRIBE NOOFSCOUTS NOOFHORSES MISSION"),
    sheet("Tribes_Activities", "TRIBE|ACTIVITY|ITEM|DISTINCTION|PEOPLE|SLAVES|SPECIALISTS|JOINT|OWNING_TRIBE|Building|" +
          "|".join(f"Implement_{i}|Imp_{i}_Number" for i in range(1, 21)) + "|WHALE_SIZE|MINING_DIRECTION",
          "TRIBE ACTIVITY", "TRIBE ACTIVITY ITEM"),
    sheet("Transfers", "From|To|Item|Quantity|Transfer_Timing|Notes", "FROM TO ITEM", "FROM TO ITEM QUANTITY TRANSFERTIMING"),
    sheet("Skill_Attempts", "TRIBE|ORDER|TOPIC", "TRIBE ORDER", "TRIBE ORDER TOPIC"),
    sheet("Research_Attempts", "TRIBE|TOPIC", "TRIBE TOPIC", "TRIBE TOPIC"),
    sheet("GM Actions", "Unit|What does the GM need to do?", "UNIT", "UNIT WHATDOESTHEGMNEEDTODO"),
    sheet("Comments", "Unit|Message/Notes", "UNIT", "UNIT MESSAGENOTES"),
    sheet("Auto-GM", "From_Unit|Action|Timing|To_Unit|NewUnitDirection", "TOUNIT", "FROMUNIT ACTION TOUNIT",
          start=2, header=2),
    sheet("Auto-GM", "Goods_Tribe|Action|Timing|Subordinate_Unit", "SUBORDINATEUNIT", "GOODSTRIBE ACTION SUBORDINATEUNIT",
          start=8, header=2, section="Goods Tribe"),
    sheet("Auto-GM", "To Clan|Declaration", "TOCLAN", "TOCLAN DECLARATION",
          start=13, header=2, section="Diplomacy"),
    sheet("Auto-GM", "UnitNumber|Unit New Name", "UNITNUMBER", "UNITNUMBER UNITNEWNAME",
          start=17, header=2, section="Unit names"),
    sheet("Auto-GM", "UnitNumber|No Growth?", "UNITNUMBER", "UNITNUMBER NOGROWTH",
          start=21, header=2, section="Population growth"),
    sheet("Auto-GM", "VillageHex|CurrentUnitOwner|NewUnitOwner", "VILLAGEHEX", "VILLAGEHEX CURRENTUNITOWNER NEWUNITOWNER",
          start=24, header=2, section="Village ownership"),
)


def unit_id(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 9999 and value % 1 == 0:
        return f"{int(value):04d}"
    return str(value).strip().lower() if value is not None else None


def _value(field, value, goods, skills, spec):
    if value is None or isinstance(value, str) and not value.strip():
        if field == "DISTINCTION":
            return "NONE"
        return None
    if field in UNIT_FIELDS:
        return unit_id(value)
    if field in NUMBER_FIELDS or re.fullmatch(r"IMP\d+NUMBER", field):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value % 1 == 0:
            return int(value)
        text = str(value).strip()
        if re.fullmatch(r"[-+]?(?:\d+|\d{1,3}(?:,\d{3})+)", text) and len(text) <= 32:
            return int(text.replace(",", ""))
        return text
    text = str(value).strip().replace("\r\n", "\n")
    if field in TEXT_FIELDS:
        return text
    code = " ".join(text.upper().split())
    if field.startswith("MOVEMENT") and field != "MOVEMENTTYPE" and code == "EMPTY":
        return None
    if (spec.name == "Transfers" and field == "ITEM") or re.fullmatch(r"IMPLEMENT\d+", field):
        return goods.get(code, code)
    if spec.name == "Skill_Attempts" and field == "TOPIC":
        return skills.get(code, code)
    return code


@dataclass
class Row:
    values: dict
    number: int
    columns: dict

    def cell(self, field=None):
        column = self.columns.get(field, next(iter(self.columns.values()), 1))
        return f"{get_column_letter(column)}{self.number}" if self.number else None


def _rows(spec, records, columns, goods, skills):
    fields = tuple(map(key, spec.fields))
    rows = []
    for number, values in records:
        raw = {field: values[index - 1] for field, index in columns.items() if index <= len(values)}
        if not any(value is not None and str(value).strip() for value in raw.values()):
            continue
        parsed = {field: _value(field, raw.get(field), goods, skills, spec) for field in fields}
        action = PREFILLED_SECTIONS.get(spec.section or spec.name)
        if action and parsed.get(action) is None:
            continue
        if spec.name == "Tribe_Movement" and not any(value is not None for field, value in parsed.items() if field != "TRIBE"):
            continue
        if any(value is not None for field, value in parsed.items() if field != "DISTINCTION"):
            rows.append(Row(parsed, number, columns))
    return rows


def _open(data):
    if len(data) > MAX_BYTES:
        raise ValueError("Choose an orders workbook under 20 MB.")
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 2000 or sum(entry.file_size for entry in entries) > 120 * 1024 * 1024:
                raise ValueError("The workbook expands beyond the size supported by Planner.")
            if any(entry.flag_bits & 1 for entry in entries):
                raise ValueError("Choose an orders workbook without password protection.")
        return load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    except (BadZipFile, InvalidFileException, KeyError, OSError, SyntaxError) as error:
        raise ValueError("Could not read this file as an Excel .xlsx workbook.") from error


def _read_sheet(workbook, spec, goods, skills, findings):
    name = next((name for name in workbook.sheetnames if key(name) == key(spec.name)), None)
    if not name:
        return None
    ws = workbook[name]
    if (ws.max_row or 0) > MAX_ROWS:
        raise ValueError(f"{spec.name} exceeds the supported {MAX_ROWS:,} rows.")
    if spec.name == "Auto-GM":
        end = {2: 6, 8: 11, 13: 15, 17: 19, 21: 22, 24: 26}[spec.start]
    else:
        end = max(1, min(ws.max_column or 64, 96))
    header = next(ws.iter_rows(min_row=spec.header, max_row=spec.header, max_col=end, values_only=True), ())
    allowed = set(map(key, spec.fields))
    columns = {key(value): index for index, value in enumerate(header, 1) if index >= spec.start and key(value) in allowed}
    if not set(spec.identity) <= columns.keys():
        if not spec.section and (spec.name != "Auto-GM" or any(header[spec.start - 1:])):
            findings.append({"severity": "warning", "sheet": spec.name, "cell": f"A{spec.header}",
                             "message": "Could not recognise the order headers on this sheet."})
        return None
    records = enumerate(ws.iter_rows(min_row=spec.header + 1, max_row=ws.max_row or MAX_ROWS,
                                     max_col=end, values_only=True), spec.header + 1)
    return _rows(spec, records, columns, goods, skills)


def _plan_rows(spec, expected, goods, skills):
    source = expected.get((spec.name, spec.section))
    if not source:
        return []
    columns = {key(value): index for index, value in enumerate(source["headers"], 1)}
    return _rows(spec, ((0, values) for values in source["rows"]), columns, goods, skills)


def _identity(spec, row):
    return tuple(row.values.get(field) for field in spec.identity)


def _compare(spec, planned, actual):
    groups = defaultdict(lambda: ([], []))
    for side, rows in enumerate((planned, actual)):
        for row in rows:
            groups[_identity(spec, row)][side].append(row)
    for left, right in groups.values():
        matcher = SequenceMatcher(None, [tuple(row.values.values()) for row in left],
                                  [tuple(row.values.values()) for row in right], autojunk=False)
        for operation, i, j, m, n in matcher.get_opcodes():
            if operation == "equal":
                continue
            old, new = left[i:j], right[m:n]
            # Pair an edited row with its closest exact neighbours as anchors, so one
            # missing scout or GM action does not shift every following row.
            for expected, found in zip(old, new):
                for heading in spec.fields:
                    field = key(heading)
                    if expected.values[field] != found.values[field]:
                        yield _difference(spec, "changed", found, heading, field,
                                          expected.values[field], found.values[field])
            paired = min(len(old), len(new))
            for row in old[paired:]:
                yield _difference(spec, "missing", row, None, None, _summary(spec, row), None)
            for row in new[paired:]:
                yield _difference(spec, "extra", row, None, None, None, _summary(spec, row))


def _summary(spec, row):
    return " · ".join(f"{heading} {row.values[key(heading)]}" for heading in spec.fields
                      if row.values[key(heading)] is not None)


def _difference(spec, kind, row, heading, field, planned, workbook):
    return {"kind": kind, "sheet": spec.name, "section": spec.section, "cell": row.cell(field),
            "field": heading, "planned": planned, "workbook": workbook,
            "unit": next((row.values[f] for f in spec.identity if f in UNIT_FIELDS and row.values[f]), None)}


def _reference_rows(book, name, columns):
    if name not in book.sheetnames:
        return []
    return list(book[name].iter_rows(min_row=2, max_row=min(book[name].max_row or MAX_ROWS, MAX_ROWS),
                                    max_col=columns, values_only=True))


def _checks(spec, rows, units, clan_units, goods, skills, activities, directions, missions, unlisted):
    issues = []
    priorities, topics, attempts = set(), set(), Counter()
    activity_runs, previous_tribe = set(), None
    seen_moves = set()
    for row in rows:
        v = row.values

        def flag(field, message, severity="error"):
            issues.append({"severity": severity, "sheet": spec.name, "section": spec.section,
                           "cell": row.cell(field), "message": message})

        for field in spec.required:
            if v[field] is None:
                heading = next(label for label in spec.fields if key(label) == field)
                flag(field, f"Enter {heading.rstrip('?')}.")
        for field in UNIT_FIELDS.intersection(v):
            if v[field] is not None and not worksheet.unit_id(v[field]):
                flag(field, "Enter a valid unit ID.")
        for field, value in v.items():
            if value is not None and (field in NUMBER_FIELDS or re.fullmatch(r"IMP\d+NUMBER", field)):
                floor = 1 if field == "NOOFSCOUTS" else 0
                if not worksheet.quantity(value) or value < floor:
                    flag(field, "Enter a positive whole number." if floor else "Enter a non-negative whole number.")
        tribe, topic = v.get("TRIBE"), v.get("TOPIC")
        if tribe and units and tribe not in units and tribe not in unlisted and worksheet.unit_id(tribe):
            flag("TRIBE", f"Unit {tribe} is absent from Valid Units, the clan roster and the creation orders.")
            unlisted.add(tribe)
        if spec.name == "Transfers":
            sender, target, item = v["FROM"], v["TO"], v["ITEM"]
            if item and item not in goods:
                flag("ITEM", f"{item} is absent from the goods list.")
            if v["TRANSFERTIMING"] is not None and v["TRANSFERTIMING"] not in {"BM", "AM"}:
                flag("TRANSFERTIMING", "Use BM or AM for transfer timing.")
            if sender and target and clan_units and not ({sender, target} & clan_units):
                flag("FROM", "At least one side of the transfer must belong to this clan.")
            elif target and units and target not in units:
                flag("TO", f"Check external recipient {target}.", "warning")
            if v["QUANTITY"] == 0 and (sender != target or item != "PROVS"):
                flag("QUANTITY", "Enter a positive transfer quantity.")
        if spec.name in {"Skill_Attempts", "Research_Attempts"} and tribe and len(tribe) != 4:
            flag("TRIBE", "Skill and research attempts belong to a tribe.")
        if spec.name == "Skill_Attempts" and tribe:
            order = v["ORDER"]
            if order is not None and (not isinstance(order, int) or not 1 <= order <= 3):
                flag("ORDER", "Use a skill attempt priority from 1 to 3.")
            if topic and topic not in skills:
                flag("TOPIC", f"{topic} is absent from the skill list.")
            if topic and (tribe, topic) in topics:
                flag("TOPIC", "This tribe already has an attempt for this skill.")
            if order is not None and (tribe, order) in priorities:
                flag("ORDER", "This tribe already uses this attempt priority.")
            if topic:
                topics.add((tribe, topic))
                attempts[tribe] += 1
                if attempts[tribe] > 3:
                    flag("TOPIC", "A tribe can attempt at most three skills per turn.")
            if order is not None:
                priorities.add((tribe, order))
        if spec.name == "Tribes_Activities" and tribe:
            codes = (v["ACTIVITY"], v["ITEM"], v["DISTINCTION"])
            if all(codes) and codes not in activities:
                flag("ITEM", "This activity, item and distinction combination is absent from Valid Activity.")
            if tribe != previous_tribe and tribe in activity_runs:
                flag("TRIBE", "Keep all activities for one unit together.")
            activity_runs.add(tribe)
            previous_tribe = tribe
        if spec.name in {"Tribe_Movement", "Scout_Movement"}:
            movement = {field: code for field, code in v.items() if re.fullmatch(r"MOVEMENT\d+", field) and code}
            for field, code in movement.items():
                if code not in directions:
                    flag(field, f"Unknown movement order {code}.")
            if spec.name == "Scout_Movement":
                if not movement:
                    flag("MOVEMENT1", "Enter a scout movement order.")
                if v["MISSION"] and v["MISSION"] not in missions:
                    flag("MISSION", f"Unknown scout mission {v['MISSION']}.")
            elif tribe:
                if tribe in seen_moves:
                    flag("TRIBE", "This unit has more than one movement row.")
                seen_moves.add(tribe)
    return issues


def inspect_orders(data, sheets, known_units, clan=None):
    """Validate workbook inputs and compare them with one Planner snapshot."""
    expected = {(sheet["name"], sheet.get("section", "")): sheet for sheet in sheets}
    goods = unitsheet.transfer_goods_codes()
    skills = {alias.upper(): item["skill"].upper() for short, item in unitsheet.skill_list().items()
              for alias in (short, item["skill"])}
    findings, differences = [], []
    with closing(_open(data)) as workbook:
        valid = _reference_rows(workbook, "Valid Units", 10)
        for name, _, short, *_ in _reference_rows(workbook, "Valid Goods", 4):
            if name:
                name = str(name).strip().upper()
                goods[name] = name
                if short:
                    goods.setdefault(str(short).strip().upper(), name)
        for row in _reference_rows(workbook, "Valid_Skills", 3):
            if row[0]:
                name = str(row[0]).strip().upper()
                skills.setdefault(name, name)
                if row[2]:
                    skills.setdefault(str(row[2]).strip().upper(), name)
        activities = {(r["activity"], r["item"], r["distinction"] or "NONE") for r in unitsheet.activity_list()}
        activities.update(tuple(str(value or "NONE").strip().upper() for value in row)
                          for row in _reference_rows(workbook, "Valid Activity", 3) if row[0] and row[1])
        directions = set(planner.SCOUT_ORDERS) | {"STILL", "GOTO", "FOLLOW"}
        directions.update(str(row[5]).strip().upper() for row in valid if row[5])
        missions = {"PATROL", "LOCATE", "SPY", "RAID"}
        missions.update(str(row[9]).strip().upper() for row in valid if row[9])
        parsed = [(_read_sheet(workbook, spec, goods, skills, findings), spec) for spec in SHEETS]
        if all(rows is None for rows, _ in parsed):
            raise ValueError("No recognised TribeNet order sheets were found in this workbook.")
        creations = {row.values["TOUNIT"] for rows, spec in parsed if spec.name == "Auto-GM" and not spec.section
                     for row in rows or [] if row.values["ACTION"] == "CREATE UNIT" and row.values["TOUNIT"]}
        creations.update(match.lower() for rows, spec in parsed if spec.name == "GM Actions"
                         for row in rows or [] for match in CREATE_NOTE.findall(row.values["WHATDOESTHEGMNEEDTODO"]))
        listed = {unit_id(row[0]) for row in valid if worksheet.unit_id(unit_id(row[0]))}
        clan_units = set(known_units) | creations
        if clan:
            clan_units.update(unit for unit in listed if unit[1:4] == clan[1:4])
        units = listed | clan_units
        count = 0
        unlisted = set()
        for actual, spec in parsed:
            planned = _plan_rows(spec, expected, goods, skills)
            if actual is None and any(key(name) == key(spec.name) for name in workbook.sheetnames):
                # A malformed sheet has a diagnostic already. Its orders cannot be compared.
                continue
            actual = actual or []
            count += len(actual)
            findings.extend(_checks(spec, actual, units, clan_units, set(goods.values()),
                                    set(skills.values()), activities, directions, missions, unlisted))
            differences.extend(_compare(spec, planned, actual))
    return {"checked_orders": count, "findings": findings, "differences": differences}
