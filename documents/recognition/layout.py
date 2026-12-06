"""Derived PDF layout, built only in the bounded serial recognition child.

The original is never rewritten. Native text and source artwork remain distinct
from the OCR evidence and from any financial corrections.
"""
import ctypes
import math
import re

from documents.recognition.evidence import RecognitionError

PROFILE = "native-text-and-artwork/v3"
REASONS = {"not_pdf", "no_visible_native_text", "complex_pdf", "text_visibility", "render_mismatch"}
RUN_ID = re.compile(r"native-[0-9]{6}\Z")
COLOUR = re.compile(r"#[0-9a-f]{6}\Z")


def layout_plain_text(layout):
    """Copyable text only; page geometry, artwork and original stay separate."""
    runs = sorted(layout["runs"], key=lambda run: (min(p[1] for p in run["quad"]), min(p[0] for p in run["quad"])))
    return "".join(run["text"] + "\n" for run in runs)


def validate_layout(layout, raster, source, max_runs=20_000):
    if (not isinstance(layout, dict) or type(layout.get('schema_version')) is not int
            or layout.get('schema_version') not in (1,2,3)
            or layout.get('profile')!=f"native-text-and-artwork/v{layout.get('schema_version')}"
            or layout.get("raster") != raster or layout.get("source") != source):
        raise RecognitionError("SOURCE_INTEGRITY")
    runs = layout.get("runs")
    if not isinstance(runs, list) or len(runs) > max_runs:
        raise RecognitionError("OCR_INVALID_OUTPUT")
    if layout.get("state") == "OCR_ONLY":
        if runs or layout.get("graphics") is not None or layout.get("reason") not in REASONS:
            raise RecognitionError("OCR_INVALID_OUTPUT")
        return layout
    if layout.get("state") != "NATIVE" or not runs:
        raise RecognitionError("OCR_INVALID_OUTPUT")
    graphics = layout.get("graphics", {})
    if (not isinstance(graphics, dict) or graphics.get("width") != raster["width"] or graphics.get("height") != raster["height"]
            or not isinstance(graphics.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", graphics["sha256"])):
        raise RecognitionError("OCR_INVALID_OUTPUT")
    seen, characters = set(), 0
    for run in runs:
        if not isinstance(run, dict):
            raise RecognitionError("OCR_INVALID_OUTPUT")
        identity, text, quad = run.get("id"), run.get("text"), run.get("quad")
        if (not isinstance(identity, str) or not RUN_ID.fullmatch(identity) or identity in seen
                or not isinstance(text, str) or not text.strip() or len(text) > 4096
                or any(ord(c) < 32 for c in text) or not isinstance(run.get("fill"), str)
                or not COLOUR.fullmatch(run["fill"])
                or not isinstance(quad, list) or len(quad) != 4):
            raise RecognitionError("OCR_INVALID_OUTPUT")
        seen.add(identity)
        characters += len(text)
        if characters > 1_048_576:
            raise RecognitionError("OCR_OUTPUT_LIMIT")
        for point in quad:
            if (not isinstance(point, list) or len(point) != 2
                    or any(type(v) not in (int, float) or not math.isfinite(v) for v in point)
                    or not 0 <= point[0] <= raster["width"] or not 0 <= point[1] <= raster["height"]):
                raise RecognitionError("OCR_INVALID_OUTPUT")
        tl, tr, br, bl = quad
        if (math.dist(tl, tr) < .1 or math.dist(tl, bl) < .1
                or abs((tr[0]-tl[0])*(bl[1]-tl[1]) - (tr[1]-tl[1])*(bl[0]-tl[0])) < .01
                or math.dist(br, [tr[0]+bl[0]-tl[0], tr[1]+bl[1]-tl[1]]) > .1):
            raise RecognitionError("OCR_INVALID_OUTPUT")
    if layout['schema_version'] in (2,3):
        verification=layout.get('verification')
        keys={'method','text_ink_pixels','different_pixels_over_16','verified_characters','clip_proofs'}
        if layout['schema_version']==3:keys|={'top_level_objects','graphic_forms'}
        if (type(verification) is not dict or set(verification)!=keys
                or verification['method']!=f"native-character-visibility/v{layout['schema_version']}"):
            raise RecognitionError('OCR_INVALID_OUTPUT')
        if layout['schema_version']==3:
            from documents.recognition.forms import FormProofError,validate_form_proofs
            try:validate_form_proofs(verification['graphic_forms'],verification['top_level_objects'])
            except FormProofError:raise RecognitionError('OCR_INVALID_OUTPUT') from None
        for key in ('text_ink_pixels','different_pixels_over_16','verified_characters'):
            if type(verification[key]) is not int or not 0<=verification[key]<=20_000_000:raise RecognitionError('OCR_INVALID_OUTPUT')
        if verification['verified_characters']!=sum(len(''.join(run['text'].split())) for run in runs):raise RecognitionError('OCR_INVALID_OUTPUT')
        if type(verification['clip_proofs']) is not list or len(verification['clip_proofs'])>32:raise RecognitionError('OCR_INVALID_OUTPUT')
        proved=set();by_id={run['id']:run for run in runs}
        for proof in verification['clip_proofs']:
            if (type(proof) is not dict or set(proof)!={'run_id','rectangles_pdf','checked_characters','solid_ink_pixels','antialias_coverage_changed_pixels'}
                    or type(proof['run_id']) is not str or proof['run_id'] not in by_id or proof['run_id'] in proved):raise RecognitionError('OCR_INVALID_OUTPUT')
            proved.add(proof['run_id'])
            if proof['checked_characters']!=len(''.join(by_id[proof['run_id']]['text'].split())):raise RecognitionError('OCR_INVALID_OUTPUT')
            for key in ('checked_characters','solid_ink_pixels','antialias_coverage_changed_pixels'):
                if type(proof[key]) is not int or not 0<=proof[key]<=20_000_000:raise RecognitionError('OCR_INVALID_OUTPUT')
            if not proof['checked_characters'] or not proof['solid_ink_pixels']:raise RecognitionError('OCR_INVALID_OUTPUT')
            if type(proof['rectangles_pdf']) is not list or not 1<=len(proof['rectangles_pdf'])<=8:raise RecognitionError('OCR_INVALID_OUTPUT')
            for rect in proof['rectangles_pdf']:
                if (type(rect) is not list or len(rect)!=4 or any(type(v) not in (int,float) or not math.isfinite(v) for v in rect)
                        or rect[0]>=rect[2] or rect[1]>=rect[3]):raise RecognitionError('OCR_INVALID_OUTPUT')
    return layout


def build_pdf_layout(source_path, raster_path, raster, source, limits, graphics_path):
    """Conservative native-text subset; unsupported pages keep the OCR view.

    Native text must be visible, opaque fill at the top page level. Bounded
    nested Form groups must contain vector paths only. Simple text clips
    require invariant solid glyph ink and per-character source visibility.
    Recomposition is checked against the exact prepared raster to
    catch occlusion/stacking changes. A graphic-only layer contains no native
    text objects. No document-specific words, regions or coordinates are used.
    """
    from PIL import Image, ImageChops
    from documents.recognition.tesseract import file_hash
    from documents.recognition.visibility import VisibilityError,rect_clips,verify_clips,verify_character_visibility
    from documents.recognition.forms import FormProofError,prove_vector_forms

    base = {"schema_version": 3, "profile": PROFILE, "raster": raster, "source": source,
            "state": "OCR_ONLY", "runs": [], "graphics": None, "reason": "not_pdf"}
    if source["mime_type"] != "application/pdf":
        return base
    if file_hash(source_path) != source["sha256"]:
        raise RecognitionError("SOURCE_INTEGRITY")
    import pypdfium2 as pdfium
    from pypdfium2 import raw

    class Unsupported(Exception):
        pass

    def render(page, transparent=False):
        bitmap = page.render(scale=2, fill_color=(0, 0, 0, 0) if transparent else (255, 255, 255, 255))
        try:
            return bitmap.to_pil().convert("RGBA" if transparent else "RGB")
        finally:
            bitmap.close()

    try:
        with pdfium.PdfDocument(source_path) as pdf:
            if len(pdf) != 1 or raw.FPDF_GetSecurityHandlerRevision(pdf) != -1:
                raise Unsupported("complex_pdf")
            page = pdf[0]
            try:
                if raw.FPDFPage_GetAnnotCount(page):
                    raise Unsupported("complex_pdf")
                width, height = raster["width"], raster["height"]
                pw, ph = page.get_size()
                if (math.ceil(pw * 2), math.ceil(ph * 2)) != (width, height) or width * height > limits["max_pixels"]:
                    raise RecognitionError("SOURCE_INTEGRITY")
                objects = []
                for obj in page.get_objects(max_depth=0):
                    objects.append(obj)
                    if len(objects) > 20_000:
                        raise Unsupported("complex_pdf")
                form_proofs=prove_vector_forms(objects)
                texts = [o for o in objects if o.type == raw.FPDF_PAGEOBJ_TEXT]
                graphics = [o for o in objects if o.type != raw.FPDF_PAGEOBJ_TEXT]
                if not texts:
                    raise Unsupported("no_visible_native_text")

                # PDFium supplies the display mapping, including page rotation
                # and crop/media intersection. Sample exact page corners to keep
                # the resulting affine map at floating-point raster precision.
                left, bottom, right, top = page.get_bbox()
                def device(x, y):
                    dx, dy = ctypes.c_int(), ctypes.c_int()
                    if not raw.FPDF_PageToDevice(page, 0, 0, width, height, 0, x, y, dx, dy):
                        raise Unsupported("complex_pdf")
                    return dx.value, dy.value
                origin, horizontal, vertical = device(left, bottom), device(right, bottom), device(left, top)
                def mapped(point):
                    u, v = (point[0]-left)/(right-left), (point[1]-bottom)/(top-bottom)
                    return [round(origin[i] + u*(horizontal[i]-origin[i]) + v*(vertical[i]-origin[i]), 6) for i in (0, 1)]

                runs = [];clip_candidates=[];character_boxes=[]
                textpage = page.get_textpage()
                try:
                    if textpage.count_chars() > 1_048_576:
                        raise Unsupported("complex_pdf")
                    lookup={};characters={}
                    for obj in texts:
                        obj.textpage = textpage
                        active = ctypes.c_int()
                        if (not raw.FPDFPageObj_GetIsActive(obj, active) or not active.value
                                or raw.FPDFTextObj_GetTextRenderMode(obj) != 0
                                or raw.FPDFPageObj_HasTransparency(obj)):
                            raise Unsupported("text_visibility")
                        colour = [ctypes.c_uint() for _ in range(4)]
                        if not raw.FPDFPageObj_GetFillColor(obj, *colour) or colour[3].value != 255:
                            raise Unsupported("text_visibility")
                        text = obj.extract().strip()
                        if not text:
                            continue
                        bl, br, tr, tl = obj.get_quad_points()
                        runs.append({"id": f"native-{len(runs)+1:06d}", "text": text,
                                     "quad": list(map(mapped, (tl, tr, br, bl))),
                                     "fill": "#" + "".join(f"{v.value:02x}" for v in colour[:3])})
                        pointer=ctypes.cast(obj.raw,ctypes.c_void_p).value;lookup[pointer]=len(runs)-1;characters[pointer]=[]
                        rectangles=rect_clips(obj)
                        if rectangles:
                            clip_candidates.append({'object_index':next(i for i,o in enumerate(objects) if o is obj),'run_id':runs[-1]['id'],
                                                    'rectangles':rectangles,'quad':runs[-1]['quad'],'pointer':pointer})
                            if len(clip_candidates)>32:raise Unsupported('complex_pdf')
                    for index in range(textpage.count_chars()):
                        obj=raw.FPDFText_GetTextObject(textpage,index);pointer=ctypes.cast(obj,ctypes.c_void_p).value if obj else None
                        if pointer not in lookup:continue
                        code=raw.FPDFText_GetUnicode(textpage,index)
                        if not 0<code<=0x10ffff:raise Unsupported('complex_pdf')
                        char=chr(code)
                        if char.isspace():continue
                        l,b,r,t=textpage.get_charbox(index);points=[mapped(point) for point in ((l,b),(r,b),(r,t),(l,t))]
                        characters[pointer].append((char,points));character_boxes.append(points)
                    for pointer,index in lookup.items():
                        if ''.join(char for char,_ in characters[pointer])!=''.join(runs[index]['text'].split()):raise Unsupported('complex_pdf')
                    for candidate in clip_candidates:candidate['characters']=[points for _,points in characters[candidate['pointer']]]
                finally:
                    textpage.close()
                if not runs:
                    raise Unsupported("no_visible_native_text")
                clip_proofs=verify_clips(source_path,clip_candidates,width,height)
                for obj in texts:
                    if not raw.FPDFPageObj_SetIsActive(obj, False):
                        raise Unsupported("complex_pdf")
                artwork = render(page)
                for obj in texts:
                    raw.FPDFPageObj_SetIsActive(obj, True)
                for obj in graphics:
                    if not raw.FPDFPageObj_SetIsActive(obj, False):
                        raise Unsupported("complex_pdf")
                text_image = render(page, transparent=True)
                combined = Image.alpha_composite(artwork.convert("RGBA"), text_image).convert("RGB")
                with Image.open(raster_path, formats=["PNG"]) as original:
                    if original.size != artwork.size:
                        raise RecognitionError("SOURCE_INTEGRITY")
                    difference = ImageChops.difference(combined, original.convert("RGB"))
                    maximum = ImageChops.lighter(ImageChops.lighter(*difference.split()[:2]), difference.split()[2])
                    significant = sum(maximum.histogram()[17:])
                    ink = sum(text_image.getchannel("A").histogram()[1:])
                    if not ink or significant > max(2, ink * .01):
                        raise Unsupported("render_mismatch")
                    visible = ImageChops.difference(original.convert("RGB"), artwork)
                    visible_max=ImageChops.lighter(ImageChops.lighter(*visible.split()[:2]),visible.split()[2])
                    verify_character_visibility(character_boxes,text_image,maximum,visible_max,width,height)
                    for run in runs:
                        xs, ys = zip(*run["quad"])
                        box = (math.floor(min(xs)), math.floor(min(ys)), math.ceil(max(xs)), math.ceil(max(ys)))
                        if not visible.crop(box).getbbox():
                            raise Unsupported("text_visibility")
                artwork.save(graphics_path, format="PNG")
                layout = {**base, "state": "NATIVE", "reason": None, "runs": runs,
                          "graphics": {"width": width, "height": height, "sha256": file_hash(graphics_path)},
                          "verification": {"method": "native-character-visibility/v3",
                                           "text_ink_pixels": ink, "different_pixels_over_16": significant,
                                           "verified_characters":len(character_boxes),'clip_proofs':clip_proofs,
                                           'top_level_objects':len(objects),'graphic_forms':form_proofs}}
                try:
                    validate_layout(layout, raster, source, limits["max_words"])
                except RecognitionError as exc:
                    if exc.code == "SOURCE_INTEGRITY":
                        raise
                    raise Unsupported("complex_pdf") from None
                return layout
            finally:
                page.close()
    except Unsupported as exc:
        graphics_path.unlink(missing_ok=True)
        return {**base, "reason": str(exc)}
    except VisibilityError:
        graphics_path.unlink(missing_ok=True)
        return {**base,'reason':'text_visibility'}
    except FormProofError:
        graphics_path.unlink(missing_ok=True)
        return {**base,'reason':'complex_pdf'}
    except pdfium.PdfiumError:
        graphics_path.unlink(missing_ok=True)
        return {**base, "reason": "complex_pdf"}
