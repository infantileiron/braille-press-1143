import re

from . import batch
from .capacity import LANGUAGES, minute_for, forecast, integer, requirements, settings


TICKET = re.compile(r"[A-Z0-9-]{3,40}")


def _vendor(records, identity):
    row = next((vendor for vendor in records if vendor["id"] == identity), None)
    if row is None:
        raise ValueError("unknown proof vendor")
    return row


def _sheet(raw, now, need_vendor=False):
    if not isinstance(raw, dict):
        raise ValueError("proof sheet must be an object")
    ticket = raw.get("ticket")
    if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
        raise ValueError("invalid proof ticket")
    language, duplex = raw.get("language"), raw.get("duplex")
    if language not in LANGUAGES or type(duplex) is not bool:
        raise ValueError("language must be zh or en; duplex must be boolean")
    sheet = {"ticket": ticket, "language": language, "duplex": duplex,
             "pages": integer(raw.get("pages"), 1, 500, "pages"),
             "deadline": integer(raw.get("deadline"), now + 1, 1440, "deadline")}
    if need_vendor:
        owner = raw.get("id")
        if not isinstance(owner, str) or not 1 <= len(owner) <= 80:
            raise ValueError("proof sheet needs a vendor id")
        sheet["id"] = owner
    return sheet


def _sheets(raw, now, need_vendor=False):
    if not isinstance(raw, list) or not 1 <= len(raw) <= batch.MAX_SHEETS:
        raise ValueError(f"supply between 1 and {batch.MAX_SHEETS} proof sheets")
    sheets = [_sheet(item, now, need_vendor) for item in raw]
    if len({sheet["ticket"] for sheet in sheets}) != len(sheets):
        raise ValueError("proof ticket appears twice in the batch")
    return sheets


def _previous(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("previous assignment must be an object")
    result = {}
    for ticket, owner in raw.items():
        if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
            raise ValueError("invalid proof ticket in previous assignment")
        if not isinstance(owner, str) or not 1 <= len(owner) <= 80:
            raise ValueError("previous assignment needs vendor ids")
        result[ticket] = owner
    return result


def _batches(raw, now):
    if not isinstance(raw, list) or not 1 <= len(raw) <= batch.MAX_BATCHES:
        raise ValueError(f"supply between 1 and {batch.MAX_BATCHES} batches")
    batches = []
    total = 0
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("batch must be an object")
        name = item.get("batch")
        if name is not None and (not isinstance(name, str) or not TICKET.fullmatch(name)):
            raise ValueError("invalid batch name")
        sheets = _sheets(item.get("sheets"), now, need_vendor=True)
        total += len(sheets)
        if total > batch.MAX_CONFIRM_SHEETS:
            raise ValueError(f"supply at most {batch.MAX_CONFIRM_SHEETS} proof sheets in total")
        batches.append({"batch": name, "sheets": sheets})
    return batches


def apply(command, payload, records, policy, context):
    config = settings(policy)
    if command == "record_delivery_metric":
        vendor = _vendor(records, payload.get("id"))
        sample = integer(payload.get("sample_size"), 10, 10000, "sample_size")
        ontime = integer(payload.get("on_time_count"), 0, sample, "on_time_count")
        ratio = round(ontime / sample, 6)
        return {"changes": [{**vendor, "on_time_ratio": ratio}],
                "response": {"id": vendor["id"], "on_time_ratio": ratio, "sample_size": sample}}
    if command == "plan_batch":
        now = minute_for(payload, context)
        return {"response": batch.plan(_sheets(payload.get("sheets"), now), records, config, now,
                                       _previous(payload.get("previous")))}
    if command == "confirm_batch":
        now = minute_for(payload, context)
        return batch.confirm(_batches(payload.get("batches"), now), records, config, now)
    if command not in ("commit_proof", "release_proof"):
        raise ValueError("unknown proof command")
    ticket = payload.get("ticket")
    if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
        raise ValueError("invalid proof ticket")
    owners = [(vendor, commitment) for vendor in records for commitment in vendor["commitments"]
              if commitment["ticket"] == ticket]
    if len(owners) > 1:
        raise ValueError("proof ticket has conflicting owners")
    if command == "commit_proof":
        vendor = _vendor(records, payload.get("id"))
        language, duplex, pages, now, deadline = requirements(payload, context)
        order = {"ticket": ticket, "language": language, "duplex": duplex, "pages": pages, "deadline": deadline}
        if owners:
            owner, saved = owners[0]
            if owner["id"] == vendor["id"] and all(saved[key] == value for key, value in order.items()):
                return {"response": {"id": vendor["id"], "status": "already_committed", **saved}}
            raise ValueError("proof ticket already has a different commitment")
        result = forecast(vendor, (language, duplex, pages, now, deadline), config)
        if result is None:
            raise ValueError("selected vendor cannot meet capability, available capacity, or deadline")
        order.update(start=result["start"], ready=result["ready"])
        return {"changes": [{**vendor, "commitments": [*vendor["commitments"], order]}],
                "response": {"id": vendor["id"], "status": "committed", **order}}
    if not owners:
        raise ValueError("unknown proof commitment")
    vendor, saved = owners[0]
    now = minute_for(payload, context)
    if now >= saved["start"]:
        raise ValueError("started proof cannot be released")
    return {"changes": [{**vendor, "commitments": [row for row in vendor["commitments"] if row["ticket"] != ticket]}],
            "response": {"id": vendor["id"], "ticket": ticket, "status": "released", "returned_pages": saved["pages"]}}
