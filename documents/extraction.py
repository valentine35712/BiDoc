"""Bounded geometric/label extraction from OCR evidence only.

No filenames, fixture annotations, supplier templates, inferred arithmetic values,
database access or network calls enter this adapter.
"""
from dataclasses import dataclass
import math
import json
import re
from statistics import median
import uuid

from documents.financial_checks import check_record
from documents.financial_values import CURRENCY_MARK, date_value, decimal_value
from documents.recognition.evidence import RecognitionError

VERSION = "geometry-labels/v3"
FIELDS = ("supplier", "document_number", "document_date", "currency", "subtotal", "tax", "total")
ROW_NAMESPACE = uuid.UUID("46c96557-942e-4f53-8fd1-7f251b62c064")
LABELS = {
    "document_number": re.compile(r"^(?:(?:invoice|receipt|document)\s*(?:(?:number\b|no\.?(?=\s|[:#]|$)|\#|ref(?:erence)?\.?(?=\s|[:#]|$))\s*[:#]?|:)|(?:reference|ref)\b\s*[:#]?)\s*", re.I),
    "document_date": re.compile(r"^(?:invoice\s+date|receipt\s+date|document\s+date|issue(?:d)?(?:\s+date)?|created(?:\s+date)?|date)\b\s*:?\s*", re.I),
    "subtotal": re.compile(r"^(?:net\s+)?sub[ -]?total\b\s*[:=]?\s*", re.I),
    "tax": re.compile(r"^(?:tax|vat)\b(?:\s+amount)?(?:\s*\(?\d+(?:\.\d+)?\s*%\)?)?(?:\s*\(?incl(?:uded|usive)?\)?)?\s*[:=]?\s*", re.I),
    "total": re.compile(r"^(?:grand\s+total|total)\b\s*[:=]?\s*", re.I),
}
COLUMN_ALIASES = {
    "description": (("description",), ("item",), ("product",), ("details",)),
    "quantity": (("qty",), ("quantity",)),
    "unit_price": (("unit", "price"), ("unitprice",), ("each",), ("price",), ("rate",)),
    "amount": (("line", "total"), ("amount",), ("value",), ("total",)),
}


def box(tokens):
    x = min(t["box"][0] for t in tokens)
    y = min(t["box"][1] for t in tokens)
    return [x, y, max(t["box"][0]+t["box"][2] for t in tokens)-x,
            max(t["box"][1]+t["box"][3] for t in tokens)-y]


@dataclass
class Line:
    tokens: list

    @property
    def text(self):
        return " ".join(t["text"] for t in self.tokens)

    @property
    def bounds(self):
        return box(self.tokens)


def geometric_lines(tokens):
    """Join detached OCR columns by source height, independent of TSV order."""
    groups = []
    for token in sorted(tokens, key=lambda t: (t["box"][1]+t["box"][3]/2, t["box"][0])):
        x, y, width, height = token["box"]
        centre = y+height/2
        candidates = [g for g in groups[-16:] if abs(g[0]-centre) <= max(2, .55*min(g[1], height))]
        if candidates:
            group = min(candidates, key=lambda g: abs(g[0]-centre))
            group[2].append(token)
            if len(group[2]) <= 32:
                group[0] = median(t["box"][1]+t["box"][3]/2 for t in group[2])
                group[1] = median(t["box"][3] for t in group[2])
        else:
            groups.append([centre, height, [token]])
    return sorted([Line(sorted(g[2], key=lambda t: t["box"][0])) for g in groups], key=lambda line: line.bounds[1])


class Extractor:
    def __init__(self, evidence):
        self.raster = evidence["raster"]
        self.tokens = evidence["tokens"]
        if len(self.tokens) > 20_000:
            raise RecognitionError("OCR_OUTPUT_LIMIT")
        self.lines = geometric_lines(self.tokens)
        self.local_lines=[]
        for line in self.lines:
            current=[]
            for token in line.tokens:
                if current:
                    previous=current[-1]['box'];rect=token['box']
                    if rect[0]-previous[0]-previous[2]>max(.12*self.raster['width'],3*min(previous[3],rect[3])):
                        self.local_lines.append(Line(current));current=[]
                current.append(token)
            if current:self.local_lines.append(Line(current))

    def heading_labels(self,line):
        words=tuple(token['text'].lower().strip('.:()') for token in line.tokens)
        found=set()
        for name,aliases in COLUMN_ALIASES.items():
            if any(tuple(words[index:index+len(alias)])==alias for alias in aliases for index in range(len(words)-len(alias)+1)):found.add(name)
        return found

    def below_label(self,line):
        bounds=line.bounds
        candidates=[other for other in self.local_lines if other.bounds[1]>=bounds[1]+bounds[3]
                    and other.bounds[1]-bounds[1]-bounds[3]<=2*bounds[3]
                    and abs(other.bounds[0]-bounds[0])<=max(4,bounds[3])
                    and not any(pattern.match(other.text) for pattern in LABELS.values())
                    and len(self.heading_labels(other))<2]
        return min(candidates,key=lambda other:other.bounds[1]) if candidates else None

    def reference(self, tokens):
        if not tokens:
            return []
        return [{"raster_id": self.raster["id"], "raster_sha256": self.raster["sha256"],
                 "attempt_id": self.raster.get("attempt_id"), "page": 1,
                 "token_ids": [t["id"] for t in tokens], "box": box(tokens)}]

    def field(self, tokens=(), raw=None, value=None, state="MISSING", reason="No supported source candidate was found."):
        return {"raw": " ".join(t["text"] for t in tokens) if raw is None else raw,
                "value": value, "state": state, "origin": "LOCAL_RULE",
                "evidence": self.reference(tokens), "reason": reason, "candidates": []}

    def choose(self, candidates):
        if not candidates:
            return self.field()
        if len(candidates) == 1:
            return candidates[0]
        retained = candidates[:8]
        return {**self.field(raw=" | ".join(c["raw"] for c in retained), state="AMBIGUOUS",
                            reason="Multiple source candidates need inspection; no value was selected."),
                "evidence": [ref for candidate in retained for ref in candidate["evidence"]],
                "candidates": retained}

    def number_candidate(self, tokens, raw, places=2, money=True):
        value, state, reason = decimal_value(raw, places, money=money, allow_currency=places == 4)
        return self.field(tokens, raw, value, state, reason)

    def labelled(self, name):
        candidates = [];specific=[]
        local=name in ('document_number','document_date')
        for line in self.local_lines if local else self.lines:
            match = LABELS[name].match(line.text)
            if not match:
                continue
            tail = line.text[match.end():].strip()
            used=line.tokens
            if not tail and name=='document_number' and re.match(r'^(?:invoice|receipt|document)\b',line.text,re.I):
                below=self.below_label(line)
                if below is not None:tail=below.text;used=line.tokens+below.tokens
            if not tail or len(tail) > 4096:
                continue
            if name in ("subtotal", "tax", "total"):
                # Notes, percentage-only labels, cash/change and amount-due
                # labels cannot become a printed grand total or tax amount.
                financial = re.sub(rf"^{CURRENCY_MARK}\s*", "", tail, flags=re.I)
                if not re.match(r"^(?:[\d+.(\-]|NaN\b|Infinity\b)", financial, re.I) or "%" in financial:
                    continue
                candidate = self.number_candidate(used, tail)
            elif name == "document_date":
                value, state, reason = date_value(tail)
                candidate = self.field(used, tail, value, state, reason)
            else:
                if tail.lower() in ("none", "not printed", "n/a", "not applicable"):
                    candidate = self.field(used, tail, reason="The source indicates no document identifier.")
                elif len(tail) <= 128 and re.fullmatch(r"[\w][\w ./#:-]*", tail):
                    candidate = self.field(used, tail, tail, "PRESENT", "Printed identifier candidate; punctuation was retained.")
                else:
                    candidate = self.field(used, tail, state="UNREADABLE", reason="The identifier could not be read within the supported format.")
            candidates.append(candidate)
            if name=='document_number' and re.match(r'^(?:invoice|receipt|document)\b',line.text,re.I):specific.append(candidate)
            if len(candidates) == 9:
                break
        if name=='document_date' and not candidates:
            for line in self.local_lines:
                if line.bounds[1]>.36*self.raster['height']:continue
                value,state,reason=date_value(line.text)
                if state=='PRESENT':candidates.append(self.field(line.tokens,line.text,value,state,'Unlabelled header-date candidate; confirm its role against the source.'))
                if len(candidates)==9:break
        return self.choose(specific or candidates)

    def currency(self):
        evidence_by_code, dollar = {}, []
        codes = re.compile(r"(?<![A-Za-z])(?:USD|ZWG|ZiG|US\$|ZWL|RTGS|Z\$|EUR|GBP|ZAR|€|£)(?![A-Za-z])", re.I)
        for token in self.tokens:
            for match in codes.finditer(token["text"]):
                raw = match[0]
                code = {"ZIG": "ZWG", "US$": "USD", "€": "EUR", "£": "GBP"}.get(raw.upper(), raw.upper())
                evidence_by_code.setdefault(code, token)
            if "$" in token["text"]:
                dollar.append(token)
        candidates = [self.field([token], token["text"], code if code in ("USD", "ZWG") else None,
                                 "PRESENT" if code in ("USD", "ZWG") else "UNSUPPORTED",
                                 "Explicit currency candidate; not reviewed." if code in ("USD", "ZWG") else "This printed currency is outside USD and ZiG/ZWG support.")
                      for code, token in evidence_by_code.items()]
        if candidates:
            return self.choose(candidates)
        if dollar:
            return self.field(dollar[:8], state="AMBIGUOUS", reason="A dollar symbol alone does not establish USD or ZiG/ZWG.")
        for line in self.local_lines:
            if re.match(r"^currency\s*:", line.text, re.I):
                return self.field(line.tokens, state="UNSUPPORTED", reason="The currency label is unrecognised; no supported currency was assumed.")
        return self.field(reason="No explicit supported currency was found.")

    def supplier(self):
        explicit = []
        for line in self.local_lines:
            match = re.match(r"^(?:supplier|seller|vendor|from)\b\s*:?\s*(.*)$", line.text, re.I)
            if match:
                tail=match[1];used=line.tokens
                below=self.below_label(line) if not tail else None
                if below is not None:tail=below.text;used=line.tokens+below.tokens
            if match and tail and len(tail) <= 200:
                explicit.append(self.field(used,tail,tail,"PRESENT","Explicit supplier-label candidate; not reviewed."))
                if len(explicit) == 9:
                    break
        if explicit:
            return self.choose(explicit)
        boundary = self.raster["height"] * .36
        table_words=set()
        for line in self.lines:
            if len(self.heading_labels(line))>=2:
                boundary = min(boundary, line.bounds[1])
                table_words.update(token['id'] for token in line.tokens)
        candidates = []
        for line in self.local_lines:
            text = line.text
            if line.bounds[1] >= boundary or len(text) > 200:
                continue
            if all(token['id'] in table_words for token in line.tokens):continue
            if any(pattern.match(text) for pattern in LABELS.values()):continue
            if (not re.search(r"[A-Za-z]", text) or re.search(r"\d|@|https?://", text, re.I)
                    or re.search(r"\b(?:invoices?|receipts?|documents?|payment|currency|customer|receiver|bill to|ship to|issued|tax|date)\b", text, re.I)
                    or re.fullmatch(r"\([^)]*\)", text)
                    or re.search(r"\b(?:invented|sample|portfolio|not for|transaction details)\b", text, re.I)):
                continue
            candidates.append(line)
        if not candidates:
            return self.field(reason="No unambiguous printed supplier name was found; logo artwork is not guessed as text.")
        companies=[line for line in candidates if re.search(r'\b(?:inc\.?|llp|llc|ltd\.?|limited|corp\.?|corporation)\s*$',line.text,re.I)]
        if len(companies)>1:
            return self.choose([self.field(line.tokens,value=line.text,state='PRESENT',reason='Multiple printed company names; supplier role needs source confirmation.') for line in companies[:9]])
        prominent = max(median(t["box"][3] for t in line.tokens) for line in candidates)
        selected = [line for line in candidates if median(t["box"][3] for t in line.tokens) >= prominent * .85]
        return self.choose([self.field(line.tokens, value=line.text, state="PRESENT",
                                       reason="Prominent header-name candidate; confirm it is the supplier.") for line in selected[:9]])

    def header_matches(self, line):
        words = [t["text"].lower().strip(".:()") for t in line.tokens]
        found = {}
        for name, aliases in COLUMN_ALIASES.items():
            for alias in aliases:
                for index in range(len(words)-len(alias)+1):
                    if tuple(words[index:index+len(alias)]) == alias:
                        found[name] = line.tokens[index:index+len(alias)]
                        break
                if name in found:
                    break
        return found

    def column_header(self, line):
        found=self.header_matches(line)
        if len(found) != 4:
            return None
        anchors = [box(found[name])[0] + box(found[name])[2]/2 for name in COLUMN_ALIASES]
        return (found, anchors) if all(a < b for a, b in zip(anchors, anchors[1:])) else None

    def row_header(self,line):
        exact=self.column_header(line)
        if exact:return (*exact,False)
        found=self.header_matches(line)
        if len(found)!=3:return None
        missing=next(name for name in COLUMN_ALIASES if name not in found)
        used={token['id'] for tokens in found.values() for token in tokens};candidates={}
        for alias in COLUMN_ALIASES[missing]:
            for start in range(len(line.tokens)-len(alias)+1):
                tokens=line.tokens[start:start+len(alias)]
                if any(token['id'] in used for token in tokens):continue
                words=' '.join(token['text'].lower().strip('.:()') for token in tokens)
                if not all(char.isalpha() or char==' ' for char in words):continue
                try:confidence=[float(token['confidence']) for token in tokens]
                except (KeyError,TypeError,ValueError):continue
                if any(not math.isfinite(value) or not 0<=value<=100 for value in confidence) or min(confidence)>=60:continue
                target=' '.join(alias)
                if abs(len(words)-len(target))>1:continue
                if len(words)==len(target):near=sum(a!=b for a,b in zip(words,target))==1
                else:
                    long,short=(words,target) if len(words)>len(target) else (target,words)
                    near=any(long[:index]+long[index+1:]==short for index in range(len(long)))
                if near:candidates[tuple(token['id'] for token in tokens)]=tokens
        if len(candidates)!=1:return None
        found[missing]=next(iter(candidates.values()))
        anchors=[box(found[name])[0]+box(found[name])[2]/2 for name in COLUMN_ALIASES]
        if not all(a<b for a,b in zip(anchors,anchors[1:])):return None
        return found,anchors,True

    def rows(self):
        headers = [(index, self.row_header(line)) for index, line in enumerate(self.lines)]
        headers = [(index, header) for index, header in headers if header]
        if len(headers) != 1:
            state = "NOT_PRESENT" if not self.tokens else "UNSUPPORTED"
            return [], state, "No text was found." if not self.tokens else "Requires one explicit Description / Quantity / Unit price / Amount table header.", []
        start, (_, anchors, uncertain_heading) = headers[0]
        _, quantity, price, amount = anchors
        edges = [max(0, quantity-(price-quantity)/2), (quantity+price)/2, (price+amount)/2]
        rows, suspect, all_tokens, excess = [], uncertain_heading, list(self.lines[start].tokens) if uncertain_heading else [], False
        for line in self.lines[start+1:]:
            if any(pattern.match(line.text) for pattern in LABELS.values()):
                # A named summary with one amount (or no amount) ends the table.
                # A description beginning "Total ..." with three numeric cells
                # still belongs to the row class.
                numeric = sum(bool(re.fullmatch(r"\d+(?:[.,]\d+)?", t["text"])) for t in line.tokens)
                if numeric < 3:
                    break
            if re.match(r"^(?:cash|change|discount|shipping|delivery|rounding|thank|terms|currency|printed tax|synthetic|invented|all amounts)\b", line.text, re.I):
                break
            cells = [[] for _ in range(4)]
            alignment = False
            for token in line.tokens:
                x, y, width, height = token["box"]
                centre = x+width/2
                column = sum(centre >= edge for edge in edges)
                cells[column].append(token)
                if any(x+2 < edge < x+width-2 for edge in edges):
                    alignment = True
            if not any(cells):
                continue
            all_tokens.extend(line.tokens)
            if len(rows) == 10:
                excess = True
                break
            description = self.field(cells[0], value=" ".join(t["text"] for t in cells[0]) if cells[0] else None,
                                     state="PRESENT" if cells[0] else "MISSING", reason="Printed single-line description candidate." if cells[0] else "The description cell is missing.")
            values = [self.number_candidate(tokens, " ".join(t["text"] for t in tokens), places, money) if tokens else self.field(reason="The numeric cell is missing.")
                      for tokens, places, money in zip(cells[1:], (3, 4, 2), (False, False, True))]
            row = {"id": str(uuid.uuid5(ROW_NAMESPACE, self.raster["id"]+":"+",".join(t["id"] for t in line.tokens))),
                   "description": description, **dict(zip(("quantity", "unit_price", "amount"), values)),
                   "evidence": self.reference(line.tokens), "alignment_uncertain": alignment}
            rows.append(row)
            suspect |= alignment or any(row[name]["state"] != "PRESENT" for name in COLUMN_ALIASES)
        if excess:
            status, reason = "UNSUPPORTED", "More than ten candidate rows; only the first ten are retained for inspection."
        elif not rows:
            status, reason = "UNREADABLE", "A table header was found but no readable rows followed."
        elif suspect:
            status = "PARTIAL"
            reason = ("An OCR column heading is uncertain; inspect it and every row against the source. Missing cells, wrapped text or alignment may also need correction."
                      if uncertain_heading else "Missing cells, wrapped text or uncertain column alignment need inspection.")
        else:
            status, reason = "COMPLETE", "All four cells found in each extracted single-line row; inspect the source for omissions."
        return rows, status, reason, self.reference(all_tokens)

    def extract(self):
        fields = {name: self.labelled(name) for name in ("document_number", "document_date", "subtotal", "tax", "total")}
        fields.update(supplier=self.supplier(), currency=self.currency())
        text = "\n".join(line.text.lower() for line in self.lines)
        inclusive = bool(re.search(r"(?:tax|vat)\s+(?:is\s+)?incl|incl(?:uding|usive of)\s+(?:tax|vat)", text))
        exclusive = bool(re.search(r"(?:tax|vat)\s+(?:is\s+)?(?:excl|separately stated)|excl(?:uding|usive of)\s+(?:tax|vat)", text))
        kinds = {kind for kind in ("INVOICE", "RECEIPT") if any(re.search(r"\b"+kind+r"\b", line.text, re.I) for line in self.lines if line.bounds[1] < self.raster["height"]*.4)}
        rows, status, reason, row_evidence = self.rows()
        record = {"schema_version": 1, "extraction_version": VERSION,
                  "document_kind": next(iter(kinds)) if len(kinds) == 1 else "UNKNOWN",
                  "fields": {name: fields[name] for name in FIELDS},
                  "tax_presentation": "INCLUSIVE" if inclusive and not exclusive else "EXCLUSIVE" if exclusive and not inclusive else "UNKNOWN",
                  "rows": rows, "row_status": status, "row_reason": reason, "row_evidence": row_evidence,
                  "rows_confirmed": False,
                  "adjustments_detected": any(re.match(r"^(?:discount|shipping|delivery|rounding|service charge)\b", line.text, re.I) for line in self.lines)}
        return {"version": VERSION, "raster": self.raster, "record": record, "check_report": check_record(record)}


def extract(evidence):
    return Extractor(evidence).extract()


def validate_extraction(extraction, evidence):
    # Recompute a bounded, deterministic result from verified OCR. Unknown
    # values, fabricated evidence and approval keys cannot cross publication.
    try:
        actual = json.dumps(extraction, sort_keys=True, allow_nan=False, ensure_ascii=False)
        expected = json.dumps(extract(evidence), sort_keys=True, allow_nan=False, ensure_ascii=False)
    except (TypeError, ValueError):
        raise RecognitionError("OCR_INVALID_OUTPUT") from None
    if actual != expected:
        raise RecognitionError("OCR_INVALID_OUTPUT")
    return extraction
