import copy
from pathlib import Path
from uuid import UUID

from django.test import SimpleTestCase

from documents.extraction import extract, validate_extraction
from documents.financial_values import MAX_MINOR, date_value, decimal_value
from documents.financial_checks import check_record
from documents.extraction_presentation import financial_context
from types import SimpleNamespace
from documents.recognition.evidence import RecognitionError, parse_tsv


def evidence_for(lines):
    tokens = []
    for y, cells in lines:
        for x, text in cells:
            for word in text.split():
                width = max(6, len(word)*8)
                tokens.append({"id": f"word-{len(tokens)+1:06d}", "text": word, "box": [x, y, width, 20],
                               "confidence": "95", "page": 1, "block": 1, "paragraph": 1, "line": 1, "word": len(tokens)+1})
                x += width+8
    return {"raster": {"id": "e0758158-1dd5-4d92-b1da-5e21fbdf1031", "attempt_id": "recognition-raster",
                        "sha256": "a"*64, "width": 1200, "height": 1500, "page": 1}, "tokens": tokens}


def invoice(extra=(), row_count=2):
    lines = [(35, [(45, "Supplier: North Star Traders")]), (85, [(45, "INVOICE")]),
             (125, [(45, "Invoice no: Z-052")]), (165, [(45, "Issued: 18 Nov 2026")]),
             (205, [(45, "Currency: USD")]),
             (310, [(45, "Description"), (620, "Qty"), (760, "Unit price"), (1000, "Amount")])]
    for index in range(row_count):
        lines.append((355+index*40, [(45, "Office paper"), (630, "2"), (790, "3.50"), (1010, "7.00")]))
    end = 400+row_count*40
    lines.extend([(end, [(650, "Subtotal"), (1010, "14.00")]),
                  (end+40, [(650, "Tax"), (1010, "2.10")]),
                  (end+80, [(650, "Total"), (1010, "16.10")]),
                  (end+140, [(45, "Tax is separately stated.")])])
    lines.extend(extra)
    return evidence_for(lines)


class ExactFinancialValueTests(SimpleTestCase):
    def test_money_zero_grouping_and_integer_boundary(self):
        for raw, value in (("0.00", 0), ("USD 1,234.56", 123456), ("$ 16.50", 1650),
                           ("92233720368547758.07", MAX_MINOR)):
            with self.subTest(raw=raw):
                self.assertEqual(decimal_value(raw, 2, money=True)[:2], (value, "PRESENT"))
        for raw in ("-1.00", "1.001", "NaN", "Infinity", "1e2", "92233720368547758.08", "1O.00", "1 000.00"):
            self.assertEqual(decimal_value(raw, 2, money=True)[1], "INVALID", raw)
        self.assertEqual(decimal_value("1.234,56", 2, money=True)[1], "AMBIGUOUS")

    def test_quantities_and_unit_prices_keep_bounded_exact_decimal_strings(self):
        self.assertEqual(decimal_value("0002.500", 3)[0], "2.5")
        self.assertEqual(decimal_value("0.0001", 4)[0], "0.0001")
        self.assertEqual(decimal_value("1.0001", 3)[1], "INVALID")
        self.assertEqual(decimal_value("1"*25, 4)[1], "INVALID")
        self.assertEqual(decimal_value("USD 2", 3)[1], "INVALID")

    def test_dates_require_unambiguous_calendar_values(self):
        for raw, value in (("2026-11-18", "2026-11-18"), ("18 Nov 2026", "2026-11-18"),
                           ("November 18, 2026", "2026-11-18"), ("18/11/2026", "2026-11-18"),
                           ("11/11/2026", "2026-11-11")):
            self.assertEqual(date_value(raw)[:2], (value, "PRESENT"))
        self.assertEqual(date_value("03/04/2026")[1], "AMBIGUOUS")
        for raw in ("2026-02-30", "00/11/2026", "18/11/26"):
            self.assertEqual(date_value(raw)[1], "INVALID")


class FinancialExtractionTests(SimpleTestCase):
    def test_fields_rows_checks_and_exact_evidence_from_detached_columns(self):
        evidence = invoice()
        before = copy.deepcopy(evidence)
        # A PSM may put every amount at the end of the stream. Geometry still
        # determines cell association; neither ordering nor filenames answer it.
        evidence["tokens"].sort(key=lambda token: token["box"][0])
        result = extract(evidence)
        record = result["record"]
        self.assertEqual(record["fields"]["supplier"]["value"], "North Star Traders")
        self.assertEqual(record["fields"]["document_number"]["value"], "Z-052")
        self.assertEqual(record["fields"]["document_date"]["value"], "2026-11-18")
        self.assertEqual(record["fields"]["total"]["value"], 1610)
        self.assertEqual(record["tax_presentation"], "EXCLUSIVE")
        self.assertEqual(record["row_status"], "COMPLETE")
        self.assertEqual(len(record["rows"]), 2)
        self.assertEqual(record["rows"][0]["quantity"]["value"], "2")
        self.assertEqual(record["rows"][0]["unit_price"]["value"], "3.5")
        self.assertEqual(record["rows"][0]["amount"]["value"], 700)
        UUID(record["rows"][0]["id"])
        self.assertFalse(record["rows_confirmed"])
        self.assertTrue(all(check["status"] == "EXACT" for check in result["check_report"]["checks"]))
        self.assertFalse(result["check_report"]["review_eligible"])
        self.assertFalse(result["check_report"]["export_eligible"])
        ref = record["fields"]["total"]["evidence"][0]
        self.assertEqual(ref["raster_id"], evidence["raster"]["id"])
        self.assertTrue(set(ref["token_ids"]) <= {t["id"] for t in evidence["tokens"]})
        self.assertEqual(sorted(evidence["tokens"], key=lambda t: t["id"]), before["tokens"])

    def test_cash_change_due_date_and_notes_do_not_replace_semantic_fields(self):
        evidence = evidence_for([(40, [(30, "RECEIPT")]), (90, [(30, "Date: 03/04/2026")]),
            (130, [(30, "Due date: 2026-12-01")]), (300, [(600, "Total"), (950, "11.00")]),
            (340, [(600, "Cash tendered"), (950, "20.00")]), (380, [(600, "Change"), (950, "9.00")]),
            (420, [(600, "Amount due"), (950, "8.00")]),
            (600, [(30, "Tax is included in total; no subtotal is printed.")]), (650, [(30, "Currency: $")])])
        fields = extract(evidence)["record"]["fields"]
        self.assertEqual(fields["total"]["value"], 1100)
        self.assertEqual(fields["subtotal"]["state"], "MISSING")
        self.assertEqual(fields["document_number"]["state"], "MISSING")
        self.assertEqual(fields["document_date"]["state"], "AMBIGUOUS")
        self.assertEqual(fields["currency"]["state"], "AMBIGUOUS")
        self.assertIsNone(fields["currency"]["value"])

    def test_conflicting_currencies_and_totals_remain_unresolved(self):
        for extra, name in (([(900, [(45, "ZWG 2.00")])], "currency"),
                            ([(900, [(650, "Grand total"), (1010, "99.00")])], "total")):
            field = extract(invoice(extra))["record"]["fields"][name]
            self.assertEqual(field["state"], "AMBIGUOUS")
            self.assertIsNone(field["value"])
            self.assertEqual(len(field["candidates"]), 2)
        unsupported = extract(evidence_for([(100, [(50, "Currency: ZWL")])]))["record"]["fields"]["currency"]
        self.assertEqual(unsupported["state"], "UNSUPPORTED")

    def test_complete_label_aliases_and_attached_values_preserve_identifiers(self):
        for label in ("Invoice number:", "Document no:", "Receipt reference:", "Reference:", "Invoice #"):
            fields = extract(evidence_for([(100, [(50, label+" AB-009")])]))["record"]["fields"]
            self.assertEqual(fields["document_number"]["value"], "AB-009", label)
        result = extract(evidence_for([(100, [(50, "Total:13.80")])]))
        self.assertEqual(result["record"]["fields"]["total"]["value"], 1380)
        result = extract(evidence_for([(100, [(50, "Document note: not a reference")])]))
        self.assertEqual(result["record"]["fields"]["document_number"]["state"], "MISSING")

    def test_generic_plural_document_heading_is_not_a_supplier(self):
        evidence = evidence_for([(30, [(50, "PRINTABLE RECEIPTS")]), (100, [(50, "Date:")])])
        self.assertEqual(extract(evidence)["record"]["fields"]["supplier"]["state"], "MISSING")

    def test_partial_wrapped_excess_and_wrong_column_order_are_not_complete(self):
        evidence = invoice()
        evidence["tokens"] = [t for t in evidence["tokens"] if not (t["box"][1] == 355 and t["box"][0] == 1010)]
        record = extract(evidence)["record"]
        self.assertEqual(record["row_status"], "PARTIAL")
        self.assertIsNone(record["rows"][0]["amount"]["value"])
        wrapped = invoice([(380, [(45, "Wrapped continuation")])])
        self.assertEqual(extract(wrapped)["record"]["row_status"], "PARTIAL")
        excess = extract(invoice(row_count=11))["record"]
        self.assertEqual(excess["row_status"], "UNSUPPORTED")
        self.assertEqual(len(excess["rows"]), 10)
        wrong = invoice()
        for token in wrong["tokens"]:
            if token["box"][1] == 310 and token["text"] in ("Qty", "Amount"):
                token["box"][0] = 1000 if token["text"] == "Qty" else 620
        self.assertEqual(extract(wrong)["record"]["row_status"], "UNSUPPORTED")

    def test_precision_and_arithmetic_do_not_repair_printed_amounts(self):
        evidence = invoice()
        for token in evidence["tokens"]:
            if token["text"] == "16.10":
                token["text"] = "18.10"
        result = extract(evidence)
        self.assertEqual(result["record"]["fields"]["total"]["value"], 1810)
        self.assertEqual(result["check_report"]["checks"][0]["status"], "DISCREPANCY")
        self.assertEqual(result["check_report"]["checks"][0]["difference_minor"], 200)
        for token in evidence["tokens"]:
            if token["box"][1] == 355 and token["text"] == "7.00":
                token["text"] = "700"
        result = extract(evidence)
        self.assertEqual(result["record"]["rows"][0]["amount"]["value"], 70000)
        self.assertEqual(result["check_report"]["checks"][1]["status"], "DISCREPANCY")

    def test_inclusive_unknown_adjusted_and_one_minor_tolerance(self):
        for phrase, expected in (("Tax is included in total", "NOT_CHECKABLE"),
                                 ("Tax is separately stated", "WITHIN_TOLERANCE"),
                                 ("Tax meaning unknown", "NOT_CHECKABLE")):
            evidence = invoice()
            # Keep the actual evidence text consistent with its changed tokens.
            for token in evidence["tokens"]:
                if token["text"] == "16.10": token["text"] = "16.11"
            evidence["tokens"] = [t for t in evidence["tokens"] if t["box"][1] != 620]
            added = evidence_for([(620, [(45, phrase)])])["tokens"]
            for index, token in enumerate(added, len(evidence["tokens"])+1): token["id"] = f"word-{index:06d}"
            evidence["tokens"].extend(added)
            self.assertEqual(extract(evidence)["check_report"]["checks"][0]["status"], expected)
        adjusted = extract(invoice([(900, [(45, "Discount 1.00")])]))
        self.assertEqual(adjusted["check_report"]["checks"][0]["status"], "NOT_CHECKABLE")

    def test_fabricated_evidence_values_boolean_amounts_and_approval_are_rejected(self):
        evidence = invoice()
        for mutate in (lambda r: r["record"]["fields"]["total"].update(value=999),
                       lambda r: r["record"]["fields"]["total"]["evidence"][0].update(raster_id="different"),
                       lambda r: r["record"]["rows"][0]["quantity"].update(value=True),
                       lambda r: r["check_report"].update(export_eligible=True)):
            result = extract(evidence)
            mutate(result)
            with self.assertRaises(RecognitionError): validate_extraction(result, evidence)

    def test_decimal_rounding_and_product_overflow_are_explicit(self):
        record = extract(invoice())["record"]
        row = record["rows"][0]
        row["quantity"]["value"], row["unit_price"]["value"], row["amount"]["value"] = "0.001", "5", 1
        self.assertEqual(check_record(record)["checks"][1]["status"], "EXACT")
        row["quantity"]["value"] = "9"*24
        row["unit_price"]["value"] = "9"*24
        check = check_record(record)["checks"][1]
        self.assertEqual(check["status"], "NOT_CHECKABLE")
        self.assertIn("integer range", check["reason"])

    def test_presentation_formats_zero_and_rejects_another_rasters_highlights(self):
        evidence = invoice()
        result = extract(evidence)
        raster = SimpleNamespace(id=evidence["raster"]["id"], sha256=evidence["raster"]["sha256"])
        result["record"]["fields"]["tax"]["value"] = 0
        presented = financial_context(result["record"], result["check_report"], evidence, raster)
        self.assertEqual(next(f for f in presented["fields"] if f["key"] == "tax")["value"], "0.00")
        raster.id = "another-raster"
        with self.assertRaises(RecognitionError):
            financial_context(result["record"], result["check_report"], evidence, raster)

    def test_seen_pilot_semantic_cases_use_raw_geometry_without_reference_answers(self):
        base = Path(__file__).resolve().parents[1] / "docs/initiation/evidence"
        def saved(path):
            raw = path.read_text()
            width, height = map(int, raw.splitlines()[1].split("\t")[8:10])
            tokens = parse_tsv(raw, width, height)
            return {"raster": {"id": "seen-development-only", "sha256": "c"*64, "width": width, "height": height}, "tokens": tokens}
        for name in ("P03", "P04", "P05", "P06"):
            record = extract(saved(base / f"pilot-v0.1/results/text/{name}-psm3.tsv"))["record"]
            if name in ("P03", "P06"):
                self.assertEqual(record["fields"]["currency"]["state"], "AMBIGUOUS")
            if name == "P03": self.assertEqual(record["fields"]["document_number"]["state"], "MISSING")
            if name == "P04": self.assertEqual(record["fields"]["total"]["value"], 4800)
            if name == "P05":
                self.assertEqual(record["fields"]["subtotal"]["state"], "MISSING")
                self.assertEqual(record["tax_presentation"], "INCLUSIVE")
            if name == "P06": self.assertIsNone(record["fields"]["total"]["value"])
        receipt = extract(saved(base / "layout-check-v0.1/P07-psm6.tsv"))["record"]
        self.assertEqual(receipt["fields"]["total"]["value"], 1100)
        self.assertEqual(receipt["fields"]["currency"]["value"], "USD")
        self.assertEqual(receipt["fields"]["document_date"]["value"], "2026-11-16")
