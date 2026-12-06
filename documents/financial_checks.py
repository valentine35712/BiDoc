"""Versioned Decimal checks; findings never rewrite extracted values."""
from decimal import Decimal, ROUND_HALF_UP, localcontext

from documents.financial_values import MAX_MINOR

VERSION = "financial-checks/v1"


def check_record(record):
    fields, rows = record["fields"], record["rows"]
    checks = []
    currency_ready = fields["currency"]["state"] == "PRESENT"
    adjustments = record.get("adjustments_detected", False)

    def present(field):
        return field["value"] if field["state"] == "PRESENT" else None

    def relationship(identity, values, expected, printed, applicable, reason):
        result = {"id": identity, "inputs": values, "status": "NOT_CHECKABLE", "reason": reason,
                  "expected_minor": None, "printed_minor": printed, "difference_minor": None}
        if applicable and currency_ready and not adjustments and expected is not None and printed is not None:
            if not 0 <= expected <= MAX_MINOR:
                result["reason"] = "The calculated relationship exceeds the supported integer range."
            else:
                difference = printed - expected
                status = "EXACT" if difference == 0 else "WITHIN_TOLERANCE" if abs(difference) <= 1 else "DISCREPANCY"
                result.update(status=status, expected_minor=expected, difference_minor=difference,
                              reason="Printed values agree." if status == "EXACT" else
                              "Within the one-minor-unit tolerance." if status == "WITHIN_TOLERANCE" else
                              "Printed values differ; source values have been retained.")
        elif not currency_ready:
            result["reason"] = "Currency is unresolved."
        elif adjustments:
            result["reason"] = "Discounts or additional adjustments are outside this arithmetic class."
        checks.append(result)

    subtotal, tax, total = [present(fields[name]) for name in ("subtotal", "tax", "total")]
    relationship("header.subtotal_tax_total/v1", {"subtotal": subtotal, "tax": tax, "total": total},
                 subtotal + tax if subtotal is not None and tax is not None else None, total,
                 record["tax_presentation"] == "EXCLUSIVE", "Requires explicit exclusive-tax semantics and all three amounts.")
    for row in rows:
        quantity, unit, amount = [present(row[name]) for name in ("quantity", "unit_price", "amount")]
        expected = None
        if quantity is not None and unit is not None:
            with localcontext() as context:
                context.prec = 64
                expected = int((Decimal(quantity) * Decimal(unit) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        relationship("row.quantity_price_amount/v1:" + row["id"],
                     {"quantity": quantity, "unit_price": unit, "amount": amount}, expected, amount, True,
                     "Requires a readable quantity, unit price and printed row amount.")
    amounts = [present(row["amount"]) for row in rows]
    relationship("rows.sum_subtotal/v1", {"row_amounts": amounts, "subtotal": subtotal},
                 sum(amounts) if amounts and all(x is not None for x in amounts) else None, subtotal,
                 record["row_status"] == "COMPLETE", "Requires complete extracted rows and a printed subtotal.")
    unresolved = [name for name, field in fields.items() if field["state"] != "PRESENT"]
    return {"version": VERSION, "rounding": "ROUND_HALF_UP", "tolerance_minor": 1,
            "review_eligible": False, "export_eligible": False,
            "reasons": ["not_human_reviewed"] + ([] if record.get("rows_confirmed") else ["rows_not_confirmed"])
                       + ["unresolved:" + name for name in unresolved], "checks": checks}
