"""Exact, conservative value parsing. No currency/date defaults or OCR repair."""
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
import re

MAX_MINOR = 2**63 - 1
CURRENCY_MARK = r"(?:USD|US\$|ZWG|ZiG|\$|EUR|GBP|ZAR|ZWL|RTGS|Z\$|€|£)"
MONTHS = {name: index for index, names in enumerate([
    ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
    ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
    ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"), ("dec", "december"),
], 1) for name in names}


def decimal_value(raw, places, money=False, allow_currency=False):
    text = raw.strip()
    if money or allow_currency:
        text = re.sub(rf"^{CURRENCY_MARK}\s*", "", text, flags=re.I)
        text = re.sub(rf"\s*{CURRENCY_MARK}$", "", text, flags=re.I).strip()
    if len(text) > 80:
        return None, "INVALID", "The printed number exceeds the supported digit limit."
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", text):
        text = text.replace(",", "")
    elif "," in text:
        return None, "AMBIGUOUS", "The numeric separator convention is unresolved."
    if not re.fullmatch(r"\d+(?:\.\d+)?", text):
        return None, "INVALID", "Expected a nonnegative decimal; no character repairs or inferred digits were applied."
    whole, _, fraction = text.partition(".")
    if len(fraction) > places or len((whole+fraction).lstrip("0")) > 24:
        return None, "INVALID", "The printed number exceeds the supported precision."
    try:
        with localcontext() as context:
            context.prec = 64
            number = Decimal(text)
            if money:
                minor = int(number * 100)
                if minor > MAX_MINOR:
                    return None, "INVALID", "The amount exceeds the supported integer range."
                return minor, "PRESENT", "Candidate transcribed from the source; not reviewed."
            canonical = format(number, "f")
            if "." in canonical:
                canonical = canonical.rstrip("0").rstrip(".")
            return str(int(whole)) + ("." + canonical.split(".", 1)[1] if "." in canonical else ""), "PRESENT", "Candidate transcribed from the source; not reviewed."
    except (InvalidOperation, ValueError):
        return None, "INVALID", "The printed number could not be represented exactly."


def date_value(raw):
    text = raw.strip().replace(",", " ")
    components = None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        components = tuple(map(int, text.split("-")))
    else:
        match = re.fullmatch(r"(\d{1,2})[ /.-]+([A-Za-z]+)[ /.-]+(\d{4})", text)
        reverse = re.fullmatch(r"([A-Za-z]+)[ /.-]+(\d{1,2})[ /.-]+(\d{4})", text)
        if match and match[2].lower() in MONTHS:
            components = int(match[3]), MONTHS[match[2].lower()], int(match[1])
        elif reverse and reverse[1].lower() in MONTHS:
            components = int(reverse[3]), MONTHS[reverse[1].lower()], int(reverse[2])
        else:
            numeric = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", text)
            if numeric:
                first, second, year = map(int, numeric.groups())
                if 1 <= first <= 12 and 1 <= second <= 12 and first != second:
                    return None, "AMBIGUOUS", "Day/month order needs confirmation; no date convention was assumed."
                components = (year, second, first) if first > 12 else (year, first, second)
    if components:
        try:
            return date(*components).isoformat(), "PRESENT", "Unambiguous printed date candidate; not reviewed."
        except ValueError:
            pass
    return None, "INVALID", "The printed date is invalid or outside the supported date formats."
