"""Small fictional PDF fixtures, generated without additional dependencies."""
import zlib


LAYOUT_CONTENT = b"""BT /F1 18 Tf 1 0 0 1 30 350 Tm (FICTIONAL ARCHIVE) Tj ET
0.4 0.4 0.4 rg
BT /F1 16 Tf 0 1 -1 0 60 125 Tm (VERTICAL LEFT) Tj ET
BT /F1 16 Tf 0 -1 1 0 275 260 Tm (RIGHT LABEL) Tj ET
0 0 0 rg BT /F1 12 Tf 1 0 0 1 95 225 Tm (Amount USD 12.50) Tj ET
0.95 0.55 0 rg 190 295 40 20 re f
0.3 0.65 0.2 rg 190 290 m 210 270 l 230 290 l h f
q 15 0 0 15 235 295 cm /Im1 Do Q
0.6 0.8 0.8 RG 15 90 280 240 re S
"""


def make_pdf(content=LAYOUT_CONTENT, rotation=0, crop=None, image_only=False):
    image = zlib.compress(bytes([220, 20, 70, 10, 160, 210, 240, 190, 20, 35, 60, 180]))
    if image_only:
        content = b"q 300 0 0 400 0 0 cm /Im1 Do Q"
    page_options = f" /Rotate {rotation}" + (f" /CropBox [{' '.join(map(str, crop))}]" if crop else "")
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               ("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 400]" + page_options
                + " /Resources << /Font << /F1 4 0 R >> /XObject << /Im1 6 0 R >> >> /Contents 5 0 R >>").encode(),
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
               (f"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length {len(image)} >>\nstream\n").encode() + image + b"\nendstream"]
    output, offsets = b"%PDF-1.7\n", [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    start = len(output)
    output += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    output += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    return output + f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()


def financial_pdf(offset=False, small_header=False):
    """Two separately arranged development layouts; no independent holdout."""
    def text(x, y, value, size=10):
        return f"BT /F1 {size} Tf 1 0 0 1 {x} {y} Tm ({value}) Tj ET\n"
    content = text(24, 370, "North Star Traders", 16)
    content += text(210 if offset else 24, 346, "RECEIPT" if offset else "INVOICE", 11)
    content += text(24, 324, "Receipt no: B-091" if offset else "Invoice no: A-052")
    content += text(180 if offset else 24, 306, "Currency: USD")
    content += text(24, 287, "Issued: 18 Nov 2026")
    xs = (30, 165, 207, 264) if offset else (24, 160, 200, 260)
    top = 242 if offset else 250
    for x, label in zip(xs, ("Description", "Qty" if small_header else "Quantity", "Unit price", "Amount")):
        content += text(x, top, label, 8 if small_header else 9)
    for y, description, quantity, price, amount in ((top-24, "Paper clips", "2", "3.50", "7.00"),
                                                  (top-49, "Notebooks", "1", "5.00", "5.00")):
        for x, value in zip(xs, (description, quantity, price, amount)):
            content += text(x+3 if x != xs[0] else x, y, value, 9)
    for y, label, value in ((145, "Subtotal", "12.00"), (124, "Tax", "1.80"), (103, "Total", "13.80")):
        content += text(170, y, label, 9) + text(264, y, value, 9)
    content += text(24, 65, "Tax is separately stated.", 9)
    content += text(24, 43, "Fictional development data.", 8)
    return make_pdf(content.encode("ascii"))
