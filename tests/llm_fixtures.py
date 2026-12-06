"""Protocol fixtures derived from OCR rules; never a live-provider evidence claim."""
import copy
from documents.extraction import extract
from documents.llm.config import MODEL, canonical


def suggestions(evidence):
    record = extract(evidence)["record"]
    tokens = {token["id"]: token for token in evidence["tokens"]}
    order = {identity: index for index, identity in enumerate(tokens)}

    def candidate(field):
        ids = sorted({identity for ref in field["evidence"] for identity in ref["token_ids"]}, key=order.get)
        state = field["state"] if field["state"] in ("PRESENT", "MISSING", "AMBIGUOUS", "UNREADABLE", "UNSUPPORTED") else "UNREADABLE"
        return {"state": state, "text": field["raw"], "token_ids": ids, "quote": " ".join(tokens[identity]["text"] for identity in ids)}

    kind_ids = [token["id"] for token in tokens.values() if token["text"].upper() == record["document_kind"]][:1]
    return {"schema_version": 1, "fields": {name: candidate(field) for name, field in record["fields"].items()},
            "document_kind": {"value": record["document_kind"], "token_ids": kind_ids, "quote": " ".join(tokens[identity]["text"] for identity in kind_ids)},
            "tax_presentation": {"value": "UNKNOWN", "token_ids": [], "quote": ""},
            "row_status": record["row_status"], "row_reason": "Fictional protocol fixture; all cells still need source review.",
            "rows": [{name: candidate(row[name]) for name in ("description", "quantity", "unit_price", "amount")} for row in record["rows"]]}


def message(result, **changes):
    value = {"type": "message", "id": "msg_fictional", "role": "assistant", "model": MODEL,
             "stop_reason": "end_turn", "content": [{"type": "text", "text": canonical(result).decode()}],
             "usage": {"input_tokens": 123, "output_tokens": 456}}
    value.update(changes)
    return canonical(value)
