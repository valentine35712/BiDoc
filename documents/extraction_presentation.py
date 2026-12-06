"""Read-only financial candidates; source evidence always uses its own raster."""
from documents.extraction import FIELDS, VERSION, box
from documents.recognition.evidence import RecognitionError

LABELS = {"supplier": "Supplier", "document_number": "Document number", "document_date": "Document date",
          "currency": "Currency", "subtotal": "Subtotal", "tax": "Tax", "total": "Total",
          "description": "Description", "quantity": "Quantity", "unit_price": "Unit price", "amount": "Amount"}
STATES = {"PRESENT": "Detected", "MISSING": "Missing", "UNREADABLE": "Unreadable",
          "AMBIGUOUS": "Needs confirmation", "UNSUPPORTED": "Unsupported", "INVALID": "Check value"}


def minor_text(value):
    sign = "-" if value < 0 else ""
    whole, fraction = divmod(abs(value), 100)
    return f"{sign}{whole}.{fraction:02d}"


def financial_context(payload, report, evidence, raster):
    from documents.llm.schema import VERSION as HOSTED_VERSION
    if payload.get("extraction_version") not in (VERSION, HOSTED_VERSION):
        return None
    tokens = {token["id"]: token for token in evidence["tokens"]}

    def source_box(field):
        for ref in field["evidence"]:
            if ref["raster_id"] != str(raster.id) or ref["raster_sha256"] != raster.sha256:
                raise RecognitionError("SOURCE_INTEGRITY")
            selected = [tokens[identity] for identity in ref["token_ids"]]
            if not selected or ref["box"] != box(selected):
                raise RecognitionError("OCR_INVALID_OUTPUT")
        return field["evidence"][0]["box"] if field["evidence"] else None

    def display(name, field):
        state, value = field["state"], field["value"]
        if state not in STATES or (value is not None and type(value) not in (str, int)):
            raise RecognitionError("OCR_INVALID_OUTPUT")
        origin = field.get("origin", "LOCAL_RULE")
        result = {"key": name, "label": LABELS[name], "state": state,
                  "state_label": ("Your declaration" if origin == "USER_DECLARED" else "Saved correction") if state == "PRESENT" and origin in ("USER", "USER_DECLARED") else STATES[state],
                  "origin": origin, "raw_label": "Your entry" if origin in ("USER", "USER_DECLARED") else "Source text",
                  "value": minor_text(value) if type(value) is int and name in ("subtotal", "tax", "total", "amount") else value,
                  "raw": field["raw"], "reason": field["reason"], "box": source_box(field), "candidates": []}
        if origin == "LLM_SUGGESTION":
            result.update(state_label="Hosted suggestion" if state == "PRESENT" else STATES[state], raw_label="Quoted OCR text")
        for candidate in field.get("candidates", []):
            result["candidates"].append({"raw": candidate["raw"], "box": source_box(candidate)})
        return result

    fields = [display(name, payload["fields"][name]) for name in FIELDS]
    rows = [{"id": row["id"], "number": index,
             "cells": [display(name, row[name]) for name in ("description", "quantity", "unit_price", "amount")]}
            for index, row in enumerate(payload["rows"], 1)]
    names = {"header.subtotal_tax_total/v1": "Subtotal + tax against total", "rows.sum_subtotal/v1": "Row amounts against subtotal"}
    for row in rows:
        names["row.quantity_price_amount/v1:"+row["id"]] = f"Row {row['number']}: quantity × unit price"
    check_labels = {"EXACT": "Matches", "WITHIN_TOLERANCE": "Within tolerance",
                    "DISCREPANCY": "Check discrepancy", "NOT_CHECKABLE": "Not checked"}
    checks = [{"label": names.get(check["id"], "Amount relationship"), "status": check["status"],
               "status_label": check_labels[check["status"]], "reason": check["reason"],
               "difference": minor_text(check["difference_minor"]) if check["difference_minor"] is not None else None}
              for check in report["checks"]]
    return {"version": payload["extraction_version"], "fields": fields, "rows": rows, "row_status": payload["row_status"],
            "row_status_label": {"COMPLETE": "All cells detected", "PARTIAL": "Partially extracted",
                                 "UNSUPPORTED": "Unsupported layout", "UNREADABLE": "Unreadable rows", "NOT_PRESENT": "No rows found"}[payload["row_status"]],
            "row_reason": payload["row_reason"], "checks": checks,
            "tax_presentation": {"EXCLUSIVE": "Exclusive tax indicated", "INCLUSIVE": "Tax included in total", "UNKNOWN": "Tax treatment unresolved"}[payload["tax_presentation"]]}
