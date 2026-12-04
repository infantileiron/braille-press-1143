import math


MAX_SHEETS = 20
MAX_BATCHES = 8
MAX_CONFIRM_SHEETS = 40
NODE_BUDGET = 250_000


def committed_pages(vendor):
    return sum(job["pages"] for job in vendor["commitments"])


def free_minute(vendor, now):
    return max([now, vendor["ready_minute"], *(job["ready"] for job in vendor["commitments"])])


def capable(vendor, sheet):
    return sheet["language"] in vendor["languages"] and (not sheet["duplex"] or vendor["duplex"])


def schedule(vendor, sheets, config, now):
    """Queue new sheets behind locked commitments in earliest-deadline-first order.

    Returns None when the sheets exceed the vendor's remaining daily capacity.
    """
    if committed_pages(vendor) + sum(sheet["pages"] for sheet in sheets) > vendor["daily_pages"]:
        return None
    cursor = free_minute(vendor, now)
    placements = []
    for sheet in sorted(sheets, key=lambda item: (item["deadline"], item["ticket"])):
        ready = cursor + config["setup_minutes"] + math.ceil(60 * sheet["pages"] / vendor["pages_per_hour"])
        placements.append({"sheet": sheet, "start": cursor, "ready": ready})
        cursor = ready
    return placements


def _on_time(placements):
    return all(row["ready"] <= row["sheet"]["deadline"] for row in placements)


def plan(sheets, records, config, now, previous=None):
    """Assign whole sheets to vendors, maximizing the number of on-time sheets.

    A sheet is never split across vendors. With a previous assignment, ties on
    the on-time count are broken by the fewest vendor switches, then by the
    lowest ranking cost, so a replan after another order locked capacity stays
    as close to the original assignment as possible.
    """
    vendors = list(records)
    tickets = {sheet["ticket"] for sheet in sheets}
    previous = {ticket: owner for ticket, owner in (previous or {}).items() if ticket in tickets}
    options = []
    for sheet in sheets:
        fits = [index for index, vendor in enumerate(vendors)
                if capable(vendor, sheet) and committed_pages(vendor) + sheet["pages"] <= vendor["daily_pages"]]
        options.append(fits)
    todo = sorted(range(len(sheets)),
                  key=lambda i: (len(options[i]), sheets[i]["deadline"], sheets[i]["ticket"]))
    assigned = [[] for _ in vendors]
    placement = {}
    best = {"key": None, "placement": None}
    nodes = [0]

    def leaf_key(switches):
        total = 0.0
        for index, group in enumerate(assigned):
            if group:
                total += sum((row["ready"] - now) * config["time_weight"]
                             + (1 - vendors[index]["on_time_ratio"]) * config["on_time_weight"]
                             for row in schedule(vendors[index], group, config, now))
        ids = tuple(placement.get(sheet["ticket"], "~") for sheet in sheets)
        return (-len(placement), switches, round(total, 6), ids)

    def visit(position, switches):
        nodes[0] += 1
        if nodes[0] > NODE_BUDGET:
            return
        if best["key"] is not None:
            bound = len(placement) + len(todo) - position
            if bound < -best["key"][0] or (bound == -best["key"][0] and switches > best["key"][1]):
                return
        if position == len(todo):
            key = leaf_key(switches)
            if best["key"] is None or key < best["key"]:
                best["key"] = key
                best["placement"] = dict(placement)
            return
        sheet = sheets[todo[position]]
        ticket = sheet["ticket"]
        trials = []
        for index in options[todo[position]]:
            placements = schedule(vendors[index], [*assigned[index], sheet], config, now)
            if placements is not None and _on_time(placements):
                mine = next(row for row in placements if row["sheet"] is sheet)
                penalty = 0 if previous.get(ticket) in (None, vendors[index]["id"]) else 1
                trials.append((penalty, mine["ready"], vendors[index]["id"], index))
        trials.sort()
        for penalty, _, _, index in trials:
            assigned[index].append(sheet)
            placement[ticket] = vendors[index]["id"]
            visit(position + 1, switches + penalty)
            del placement[ticket]
            assigned[index].pop()
        visit(position + 1, switches + (1 if ticket in previous else 0))

    visit(0, 0)
    chosen = best["placement"] or {}
    by_id = {vendor["id"]: vendor for vendor in vendors}
    grouped = {}
    for sheet in sheets:
        owner = chosen.get(sheet["ticket"])
        if owner is not None:
            grouped.setdefault(owner, []).append(sheet)
    ready = {}
    for owner, group in grouped.items():
        for row in schedule(by_id[owner], group, config, now):
            ready[row["sheet"]["ticket"]] = row
    assignments, unassigned = [], []
    for sheet in sheets:
        row = ready.get(sheet["ticket"])
        if row is None:
            unassigned.append({"ticket": sheet["ticket"]})
        else:
            assignments.append({"ticket": sheet["ticket"], "id": chosen[sheet["ticket"]],
                                "start": row["start"], "ready": row["ready"], "deadline": sheet["deadline"]})
    switches = sum(1 for ticket, owner in previous.items() if chosen.get(ticket) != owner)
    return {"assignments": assignments, "unassigned": unassigned,
            "on_time": len(assignments), "total": len(sheets), "switches": switches}


def confirm(batches, records, config, now):
    """Lock a planned assignment atomically: every sheet on time, or no page locked.

    Sheets already committed with identical details are reported as
    already_locked instead of being deducted a second time, so retrying the
    same plan after a confirmation timeout is safe.
    """
    vendors = {vendor["id"]: vendor for vendor in records}
    planned = []
    seen = set()
    for batch in batches:
        for sheet in batch["sheets"]:
            if sheet["ticket"] in seen:
                raise ValueError("proof ticket appears twice in confirmation")
            seen.add(sheet["ticket"])
            planned.append((batch.get("batch"), sheet))
    owners = {}
    for vendor in records:
        for job in vendor["commitments"]:
            if job["ticket"] in seen:
                owners[job["ticket"]] = (vendor, job)
    already, fresh = [], {}
    for batch_name, sheet in planned:
        vendor = vendors.get(sheet["id"])
        if vendor is None:
            raise ValueError("unknown proof vendor")
        if not capable(vendor, sheet):
            raise ValueError("selected vendor cannot meet language or duplex requirements")
        saved = owners.get(sheet["ticket"])
        if saved is not None:
            owner, job = saved
            if owner["id"] == sheet["id"] and all(job[key] == sheet[key]
                                                  for key in ("language", "duplex", "pages", "deadline")):
                already.append({"batch": batch_name, "ticket": sheet["ticket"], "id": sheet["id"],
                                "start": job["start"], "ready": job["ready"]})
                continue
            raise ValueError("proof ticket already has a different commitment")
        fresh.setdefault(sheet["id"], []).append(sheet)
    batch_of = {sheet["ticket"]: batch_name for batch_name, sheet in planned}
    problems, additions = [], {}
    for vendor_id, group in fresh.items():
        placements = schedule(vendors[vendor_id], group, config, now)
        if placements is None:
            problems.append({"id": vendor_id, "reason": "capacity",
                             "tickets": [sheet["ticket"] for sheet in group]})
            continue
        for row in placements:
            sheet = row["sheet"]
            if row["ready"] > sheet["deadline"]:
                problems.append({"ticket": sheet["ticket"], "id": vendor_id, "reason": "deadline",
                                 "ready": row["ready"], "deadline": sheet["deadline"]})
            else:
                additions.setdefault(vendor_id, []).append(row)
    already.sort(key=lambda row: row["ticket"])
    if problems:
        return {"changes": [], "response": {"status": "not_locked", "total": len(planned),
                                            "locked": [], "already_locked": already, "problems": problems}}
    changes, locked = [], []
    for vendor_id, rows in additions.items():
        vendor = vendors[vendor_id]
        orders = []
        for row in rows:
            sheet = row["sheet"]
            orders.append({"ticket": sheet["ticket"], "language": sheet["language"],
                           "duplex": sheet["duplex"], "pages": sheet["pages"],
                           "deadline": sheet["deadline"], "start": row["start"], "ready": row["ready"]})
            locked.append({"batch": batch_of[sheet["ticket"]], "ticket": sheet["ticket"], "id": vendor_id,
                           "start": row["start"], "ready": row["ready"]})
        changes.append({**vendor, "commitments": [*vendor["commitments"], *orders]})
    locked.sort(key=lambda row: row["ticket"])
    return {"changes": changes, "response": {"status": "locked", "total": len(planned),
                                            "locked": locked, "already_locked": already}}
