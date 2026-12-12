"""Parsers for non-USYD laboratory reports (VetLab @ The Animal Hospital, IDEXX).

Usage from app.py:

    from lab_parsers import detect_lab, parse_external_report

    lab = detect_lab(pdf_bytes)
    if lab in ("vetlab", "idexx"):
        records, notes = parse_external_report(pdf_bytes, lab)
    else:
        ...existing USYD path, unchanged...

Every record is one isolate and never carries owner, patient or clinician names.
Drug results are keyed by a canonical lowercase drug name (see DRUG_SYNONYMS),
with values S / I / R / INTR, so app.py can map them to its own codes.
"""
import io
import re

import pdfplumber

import hashlib

try:  # OCR is only needed for scanned reports (IDEXX printouts)
    import pytesseract
except Exception:  # pragma: no cover
    pytesseract = None

_OCR_READY = False


def ocr_available():
    """True once the Tesseract program can be run. Checked when needed, not at import,
    so the app can start while Tesseract is still being installed in the background."""
    global _OCR_READY
    if _OCR_READY:
        return True
    if pytesseract is None:
        return False
    try:
        pytesseract.get_tesseract_version()
        _OCR_READY = True
    except Exception:
        pass
    return _OCR_READY


# OCR of a page is slow, so the result is kept while one file is being processed:
# the page read to identify the lab is not read a second time by the parser.
_OCR_CACHE = {}

OCR_DPI = 300
LOW_QUALITY_CONF = 80  # mean OCR word confidence below this adds a "poor scan" note

# MIC values come in fixed dilution steps; anything else on a scan is a misread
_MIC_STEPS = {round(2.0 ** e, 3) for e in range(-7, 11)} | {0.03, 0.06, 0.12, 0.016, 0.032, 0.064,
                                                         10, 20, 40, 80, 160, 320, 1.5, 3, 6, 12, 24, 48}

# ----------------------------------------------------------------------------
# Drug names: every spelling seen on a report -> one canonical name
# ----------------------------------------------------------------------------
DRUG_SYNONYMS = {
    "amikacin": "amikacin",
    "amoxycillin/ampicillin": "ampicillin",
    "amoxicillin/ampicillin": "ampicillin",
    "ampicillin": "ampicillin",
    "amoxycillin": "amoxicillin",
    "amoxicillin": "amoxicillin",
    "amoxycillin clavulanate": "amoxicillin-clavulanate",
    "amoxicillin clavulanate": "amoxicillin-clavulanate",
    "amoxycillin-clavulanate": "amoxicillin-clavulanate",
    "amoxicillin-clavulanate": "amoxicillin-clavulanate",
    "clavulox": "amoxicillin-clavulanate",
    "amoxicillin/clavulanic acid": "amoxicillin-clavulanate",
    "amoxycillin/clavulanic acid": "amoxicillin-clavulanate",
    "amoxicillin/clavulanate": "amoxicillin-clavulanate",
    "amoxyclav": "amoxicillin-clavulanate",
    "cefazolin": "cefazolin",
    "cephazolin": "cefazolin",
    "cefpodoxime": "cefpodoxime",
    "florfenicol": "florfenicol",
    "minocycline": "minocycline",
    "orbifloxacin": "orbifloxacin",
    "streptomycin": "streptomycin",
    "ticarcillin": "ticarcillin",
    "ticarcillin/clavulanic acid": "ticarcillin-clavulanate",
    "vancomycin": "vancomycin",
    "trimethoprim/sulphamethoxazole": "trimethoprim-sulfamethoxazole",
    "trimethoprim/sulfamethoxazole": "trimethoprim-sulfamethoxazole",
    "trimethoprim sulphamethoxazole": "trimethoprim-sulfamethoxazole",
    "cefovecin": "cefovecin",
    "cefoxitin": "cefoxitin",
    "ceftazidime": "ceftazidime",
    "ceftiofur": "ceftiofur",
    "cephalexin": "cephalexin",
    "cefalexin": "cephalexin",
    "cephalothin": "cephalothin",
    "chloramphenicol": "chloramphenicol",
    "ciprofloxacin": "ciprofloxacin",
    "clindamycin": "clindamycin",
    "doxycycline": "doxycycline",
    "enrofloxacin": "enrofloxacin",
    "erythromycin": "erythromycin",
    "fusidic acid": "fusidic acid",
    "sodium fusidate": "fusidic acid",
    "mupirocin": "mupirocin",
    "gentamicin": "gentamicin",
    "imipenem": "imipenem",
    "marbofloxacin": "marbofloxacin",
    "neomycin": "neomycin",
    "nitrofurantoin": "nitrofurantoin",
    "norfloxacin": "norfloxacin",
    "oxacillin": "oxacillin",
    "penicillin": "penicillin",
    "polymyxin b": "polymyxin b",
    "pradofloxacin": "pradofloxacin",
    "rifampicin": "rifampicin",
    "tetracycline": "tetracycline",
    "tobramycin": "tobramycin",
    "sulphatrimethoprim": "trimethoprim-sulfamethoxazole",
    "trimethoprim/sulph": "trimethoprim-sulfamethoxazole",
    "trimethoprim/sulpha": "trimethoprim-sulfamethoxazole",
    "trimethoprim sulpha": "trimethoprim-sulfamethoxazole",
    "trimethoprim-sulfamethoxazole": "trimethoprim-sulfamethoxazole",
}

INTERP_WORDS = {
    "susceptible": "S", "sensitive": "S", "intermediate": "I", "resistant": "R",
    "intrinsic resistance": "INTR", "intrinsically resistant": "INTR",
}

MIC_RE = re.compile(r"^(<=|>=|<|>)?(0|[1-9]\d*)(\.\d+)?(/(0|[1-9]\d*)(\.\d+)?)?$")

GENUS_ABBREV = {
    "e": "Escherichia", "s": "Staphylococcus", "staph": "Staphylococcus",
    "k": "Klebsiella", "p": "Pseudomonas", "strep": "Streptococcus",
}


def valid_mic(mic):
    if not MIC_RE.match(mic or ""):
        return False
    return all(float(p) in _MIC_STEPS for p in re.sub(r"^[<>=]+", "", mic).split("/"))


def canon_drug(name, fuzzy=False):
    """Canonical drug name, or None. fuzzy=True tolerates one or two OCR slips."""
    key = re.sub(r"\s+", " ", (name or "").strip().lower()).strip(" .:*")
    if key in DRUG_SYNONYMS or not fuzzy or len(key) < 6:
        return DRUG_SYNONYMS.get(key)
    import difflib
    close = difflib.get_close_matches(key, list(DRUG_SYNONYMS), n=2, cutoff=0.88)
    if close and len({DRUG_SYNONYMS[c] for c in close}) == 1:
        return DRUG_SYNONYMS[close[0]]
    return None


def _date(s):
    """DD-MM-YYYY or DD/MM/YYYY -> YYYYMMDD (same form as app.py's dates)."""
    m = re.search(r"(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})", s or "")
    if not m:
        return "NA"
    d, mo, y = m.groups()
    y = "20" + y if len(y) == 2 else y
    return f"{y}{int(mo):02d}{int(d):02d}"


def _age(s):
    s = (s or "").lower()
    y = re.search(r"(\d+)\s*(?:years?|yrs?|y)\b", s)
    m = re.search(r"(\d+)\s*(?:months?|mos?|m)\b", s)
    if not y and not m:
        return "NA"
    return f"{int(y.group(1)) if y else 0}Y {int(m.group(1)) if m else 0}M"


def _sex(s):
    s = (s or "").lower()
    sex = "Female" if "female" in s else "Male" if "male" in s else "NA"
    if re.search(r"neuter|spay|desex|castrat", s):
        neut = "Yes"
    elif re.search(r"entire|intact", s):
        neut = "No"
    else:
        neut = "NA"
    return sex, neut


_MR = r"meth\w*\s*[/(]?\s*(?:oxacillin)?\s*\)?\s*[- ]*(?:resistant|r\b)"


def clean_organism(raw):
    """'Mixed growth including light growth of:ESBL producing E.coli' -> ('Escherichia coli', 'ESBL').
    'Meth/oxacillin resistant S. pseudintermedius' -> ('Staphylococcus pseudintermedius', 'MR').
    'Methicillin R Staph pseudintermedius/intermedius*' -> ('Staphylococcus pseudintermedius', 'MR')."""
    s = re.sub(r"\s+", " ", (raw or "").replace("*", " ")).strip()
    s = re.sub(r"^[^A-Za-z]+", "", s)
    marker = []
    if re.search(r"\bESBL\b", s, re.I):
        marker.append("ESBL")
    if re.search(_MR + r"|\bMRS[AP]?\b", s, re.I):
        marker.append("MR")
    # the growth description comes first and ends with a colon ("Few colonies of:", "Heavy growth:")
    if ":" in s and re.search(r"growth|colon", s.split(":", 1)[0], re.I):
        s = s.split(":", 1)[1]
    s = re.sub(r"^(mixed growth including\s+)?(a\s+)?(few colonies|(scanty|light|moderate|heavy|profuse|pure|mixed)?\s*(mixed\s+)?growth)\s*(of)?\s*:?\s*",
               "", s.strip(), flags=re.I)
    s = re.sub(r"\bESBL[- ]producing\b|\bESBL\b", "", s, flags=re.I)
    s = re.sub(_MR, "", s, flags=re.I)
    s = re.sub(r"/intermedius\b", "", s, flags=re.I)
    toks = re.sub(r"\s+", " ", s).strip(" :.-").split()
    while len(toks) > 1 and not re.search(r"[A-Za-z]{3}", toks[-1]) and toks[-1].lower().strip(".") not in ("sp", "spp"):
        toks.pop()  # OCR junk after the name
    s = " ".join(toks)
    m = re.match(r"^([A-Za-z]+)\.\s*([a-z].*)$", s) or re.match(r"^(Staph|Strep)\s+([a-z].*)$", s, re.I)
    if m and m.group(1).lower() in GENUS_ABBREV:
        abbrev, species = m.group(1).lower(), m.group(2)
        # "S." is only expanded when the species is a known staphylococcus
        if abbrev != "s" or species.split()[0].lower() in STAPH_SPECIES:
            s = f"{GENUS_ABBREV[abbrev]} {species}"
    return (s or "NA"), "/".join(marker)


def _new_record(lab):
    return {
        "Lab": lab, "Lab Reference": "NA", "Arrival Date": "NA", "Report Date": "NA",
        "Clinic": "NA", "Species": "NA", "Breed": "NA", "Age": "NA", "Sex": "NA",
        "Neutered": "NA", "Sample Type": "NA", "Site": "NA", "Purity": "NA",
        "Isolate": "NA", "Resistance Marker": "", "results": {}, "mic": {},
    }


# ----------------------------------------------------------------------------
# Lab detection
# ----------------------------------------------------------------------------
def _deskew(gray):
    """Straighten a tilted scan: pick the small rotation that makes text rows sharpest."""
    import cv2
    import numpy as np
    arr = np.asarray(gray)
    k = 800.0 / arr.shape[1]
    small = cv2.resize(arr, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    ink = (small < 160).astype("float32")
    h, w = ink.shape
    best, best_score = 0.0, -1.0
    for a in np.arange(-3.0, 3.01, 0.1):
        m = cv2.getRotationMatrix2D((w / 2, h / 2), float(a), 1.0)
        score = float(np.var(cv2.warpAffine(ink, m, (w, h)).sum(axis=1)))
        if score > best_score:
            best, best_score = float(a), score
    if abs(best) < 0.05:
        return gray
    from PIL import Image
    return gray.rotate(best, resample=Image.BICUBIC, fillcolor=255)


def _ocr_page(page, key=None):
    """OCR one page -> (image, lines); each line is a list of word dicts
    (text, x0, x1, top, bottom) in pixels at OCR_DPI."""
    if key is not None and key in _OCR_CACHE:
        return _OCR_CACHE[key]
    result = _ocr_page_uncached(page)
    if key is not None and key[1] == 0:   # only the page used to identify the lab is kept
        _OCR_CACHE[key] = result
    return result


def _ocr_page_uncached(page):
    import cv2
    import numpy as np
    from PIL import Image
    img = page.to_image(resolution=OCR_DPI).original.convert("L")
    img = _deskew(Image.fromarray(cv2.medianBlur(np.asarray(img), 3)))  # despeckle, then straighten
    d = pytesseract.image_to_data(img, config="--psm 6", output_type=pytesseract.Output.DICT)
    words = []
    for i, txt in enumerate(d["text"]):
        txt = txt.strip()
        if not txt or d["height"][i] < OCR_DPI * 0.03:  # under ~2 pt tall: a speck, not text
            continue
        words.append({"text": txt, "x0": d["left"][i], "x1": d["left"][i] + d["width"][i],
                      "top": d["top"][i], "bottom": d["top"][i] + d["height"][i],
                      "conf": float(d["conf"][i])})
    # group words into lines by vertical centre (more reliable than OCR line ids on scans)
    words.sort(key=lambda w: (w["top"] + w["bottom"]) / 2)
    tol = OCR_DPI * 0.055
    lines = []
    for w in words:
        yc = (w["top"] + w["bottom"]) / 2
        if lines and abs(yc - lines[-1]["yc"]) < tol:
            ln = lines[-1]
            ln["words"].append(w)
            ln["yc"] += (yc - ln["yc"]) / len(ln["words"])
        else:
            lines.append({"yc": yc, "words": [w]})
    edge = img.width * 0.9
    out = []
    for ln in lines:
        ws = sorted(ln["words"], key=lambda w: w["x0"])
        while ws and len(ws[-1]["text"]) <= 2 and ws[-1]["x0"] > edge:  # right-margin scanner marks
            ws.pop()
        if ws:
            out.append(ws)
    return img, out


def _text_lines(page):
    """Same line structure as _ocr_page, from a PDF that has a real text layer."""
    words = sorted(page.extract_words(keep_blank_chars=False), key=lambda w: (w["top"], w["x0"]))
    out = []
    for w in words:
        item = {"text": w["text"], "x0": w["x0"], "x1": w["x1"], "top": w["top"], "bottom": w["bottom"]}
        if out and abs(out[-1][0]["top"] - w["top"]) < 3:
            out[-1].append(item)
        else:
            out.append([item])
    return [sorted(ws, key=lambda w: w["x0"]) for ws in out]


def _page_lines(page, key=None):
    """(image or None, lines, pixels-per-point). OCR only when the page has no text."""
    if len((page.extract_text() or "").strip()) >= 50:
        return None, _text_lines(page), 1.0
    img, lines = _ocr_page(page, key)
    return img, lines, OCR_DPI / 72.0


def _line_text(ws):
    return " ".join(w["text"] for w in ws)


def detect_lab(pdf_bytes):
    """Return 'vetlab', 'idexx', 'usyd' or 'scan'.
    'usyd' is the default: any digital report not recognised as another lab goes down
    the existing USYD path, so current behaviour is unchanged. 'scan' means a scanned
    report that could not be identified (unknown lab, or no OCR on this machine)."""
    scanned = False
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        text = "\n".join((p.extract_text() or "") for p in pdf.pages[:2])
        if len(text.strip()) < 50 and pdf.pages:
            scanned = True
            if ocr_available():
                _OCR_CACHE.clear()
                _, lines = _ocr_page(pdf.pages[0], key=(hashlib.md5(pdf_bytes).hexdigest(), 0))
                text = "\n".join(_line_text(ws) for ws in lines)
    low = text.lower()
    if re.search(r"our ref[:.]?\s*(cp\s*)?\d{2}-\d{4,5}|veterinary pathology diagnostic|university of sydney", low):
        return "usyd"
    if "idexx" in low and re.search(r"lab enquiries|idexx-anz|idexx laboratories|idexx services|samples received", low):
        return "idexx"
    if re.search(r"vet\s*lab\s*@\s*the animal hospital|accession number:\s*vl\d", low):
        return "vetlab"
    return "scan" if scanned else "usyd"


# ----------------------------------------------------------------------------
# VetLab @ The Animal Hospital (digital PDF, drawn tables)
# ----------------------------------------------------------------------------
def parse_vetlab(pdf_bytes):
    notes, isolates = [], []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        text = "\n".join((p.extract_text() or "") for p in pdf.pages)
        cur = None  # kept across tables so a table split over two pages stays with its isolate
        for page in pdf.pages:
            for tb in sorted(page.find_tables(), key=lambda t: t.bbox[1]):
                rows = tb.extract()
                for row in rows:
                    cells = [(c or "").strip() for c in row]
                    if len(cells) < 3 or not (canon_drug(cells[1]) or INTERP_WORDS.get(cells[-1].lower())):
                        if len(cells) >= 3 and cells[1] and cells[-1]:
                            notes.append(f"Unrecognised row '{cells[1]} / {cells[-1]}'")
                        continue
                    drug, interp = canon_drug(cells[1]), INTERP_WORDS.get(cells[-1].lower())
                    if cells[0] and (drug or interp):
                        org, marker = clean_organism(cells[0])
                        cur = {"Isolate": org, "Resistance Marker": marker, "results": {}, "mic": {}}
                        isolates.append(cur)
                    if cur is None or not cells[1]:
                        continue
                    if not drug:
                        notes.append(f"Unrecognised drug name '{cells[1]}'")
                        continue
                    if not interp:
                        notes.append(f"No interpretation read for {cells[1]}")
                        continue
                    cur["results"].setdefault(drug, interp)
                    mic = "".join(cells[2:-1]).replace(" ", "")
                    if mic:
                        cur["mic"][drug] = mic

    base = _new_record("VetLab @ The Animal Hospital")
    m = re.search(r"Accession Number:\s*(\S+)", text)
    if m:
        base["Lab Reference"] = m.group(1)
    m = re.search(r"Date Received:\s*([\d/-]+)", text)
    base["Arrival Date"] = _date(m.group(1)) if m else "NA"
    m = re.search(r"Report Date:\s*([\d/-]+)", text)
    base["Report Date"] = _date(m.group(1)) if m else "NA"
    m = re.search(r"Client:\s*(.+)", text)
    if m:
        base["Clinic"] = m.group(1).strip()
    # "Animal ID: <name> Dog, Domestic :: Australian Kelpie / Female Spayed / 4 yrs 1 mo"
    spec = re.search(r"Specimen:\s*(.*?)\s*::\s*(.*?)\s*(?:Collection Date:.*)?$", text, re.M)
    name = spec.group(1).strip() if spec else ""
    if spec:
        base["Site"] = spec.group(2).strip() or "NA"
    m = re.search(r"Animal ID:\s*(.+)", text)
    if m:
        line = m.group(1).strip()
        if name and line.lower().startswith(name.lower()):
            line = line[len(name):].strip()  # drop the patient's name
        parts = [p.strip() for p in line.split("/")]
        sp_breed = parts[0].split("::")
        base["Species"] = sp_breed[0].split(",")[0].strip() or "NA"
        if len(sp_breed) > 1:
            base["Breed"] = sp_breed[1].strip() or "NA"
        if len(parts) > 1:
            base["Sex"], base["Neutered"] = _sex(parts[1])
        if len(parts) > 2:
            base["Age"] = _age(parts[2])

    records = []
    for iso in isolates:
        rec = dict(base)
        rec.update(iso)
        rec["Purity"] = "Pure" if len(isolates) == 1 else "Mixed"
        records.append(rec)
    if not re.search(r"FINAL REPORT", text):
        notes.append(f"{base['Lab Reference']}: interim (not final) report")
    if not records:
        rec = dict(base)
        rec["Isolate"] = "No growth" if re.search(r"no (significant )?growth", text, re.I) else "NA"
        records.append(rec)
        notes.append(f"{base['Lab Reference']}: no susceptibility table found")
    return records, notes


# ----------------------------------------------------------------------------
# IDEXX (scanned printouts: OCR with column positions)
# ----------------------------------------------------------------------------
def _ocr_cell(img, box, whitelist):
    """Re-read one table cell on its own; used when the page pass missed it."""
    x0, y0, x1, y1 = box
    crop = img.crop((max(x0, 0), max(y0, 0), x1, y1))
    crop = crop.resize((crop.width * 3, crop.height * 3))
    cfg = f"--psm 7 -c tessedit_char_whitelist={whitelist}"
    return pytesseract.image_to_string(crop, config=cfg).strip()


def _has_bar(img, rx, yc, left=30, right=75):
    """A lone capital I is often dropped or read as '|' by OCR, and a stray mark can
    read the same way. Confirm it from the pixels: the result cell must hold exactly
    one mark, and it must be a narrow stroke the height of a capital letter."""
    import cv2
    import numpy as np
    u = OCR_DPI / 300.0
    x0, y0 = int(rx - left * u), int(yc - 23 * u)
    cell = np.asarray(img.crop((x0, y0, int(rx + right * u), int(yc + 23 * u))))
    n, _, stats, _ = cv2.connectedComponentsWithStats((cell < 150).astype("uint8"), connectivity=8)
    marks = [st for st in stats[1:] if st[cv2.CC_STAT_AREA] >= 12 * u * u]
    if len(marks) != 1:
        return False
    w, h = marks[0][cv2.CC_STAT_WIDTH], marks[0][cv2.CC_STAT_HEIGHT]
    return w <= 12 * u and 20 * u <= h <= 38 * u


def _result_letter(tok):
    """Normalise an OCR token from the Result column. 'I?' means it looks like an I
    but must be confirmed from the pixels, because a stray mark reads the same way."""
    t = re.sub(r"[^A-Za-z0-9|$§]", "", tok)
    if t == "I":
        return "I"
    if re.fullmatch(r"[^RrSs]{0,2}[Ss5$§]{1,2}", t):  # 'S', 'Ss', 'cS', 'iS': OCR doubling the curve
        return "S"
    if re.fullmatch(r"[Rr]", t):
        return "R"
    if re.fullmatch(r"[Il1|i]", t):
        return "I?"
    return None


STAPH_SPECIES = {"pseudintermedius", "intermedius", "aureus", "schleiferi", "coagulans", "felis",
                 "epidermidis", "haemolyticus", "hyicus", "delphini", "sciuri", "saprophyticus"}

SAMPLE_WORDS = ("swab", "urine", "tissue", "fluid", "biopsy", "blood", "faeces", "feces", "milk",
                "aspirate", "hair", "nail", "implant", "wash", "lavage")


def _field_run(ws, label, scale, page_w):
    """Words that follow a label at the start of a line ('BREED: POODLE, TOY').
    On IDEXX reports the next column holds the owner and clinic details, so only
    words that start inside the left-hand column are read and nothing from the
    next column is kept."""
    if not ws or not re.fullmatch(label + r"\W*", ws[0]["text"]):
        return None
    run, prev = [], ws[0]
    for nxt in ws[1:]:
        gap_ok = nxt["x0"] - prev["x1"] <= (40 if run else 30) * scale / 1.0 * (1 if run else 1.4)
        if nxt["x0"] >= page_w * 0.315 or not gap_ok:
            break
        run.append(nxt["text"])
        prev = nxt
    return " ".join(run).strip(" :;,.") or None


def _idexx_page_meta(img, lines, scale, page_w):
    """Header details of one IDEXX page (no owner, clinic or vet names)."""
    texts = [_line_text(ws) for ws in lines]
    whole = " ".join(texts)

    def grab(pat):
        for t in texts:
            m = re.search(pat, t, re.I)
            if m:
                return m.group(1).strip()
        return None

    def field(label):
        for ws in lines:
            if ws and ws[0]["x0"] < page_w * 0.12:
                v = _field_run(ws, label, scale, page_w)
                if v:
                    return v
        return None

    meta = {}
    meta["Lab Reference"] = grab(r"LAB\s*\S{0,3}\s*:?\s*(\d{8,12})")
    meta["Arrival Date"] = grab(r"RECEIVED\W*(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})")
    meta["Report Date"] = grab(r"REPORTED\W*(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})")
    species = field("SPECIES")
    meta["Species"] = species.split()[0] if species and re.fullmatch(r"[A-Za-z]{3,}", species.split()[0]) else None
    breed = field("BREED")
    meta["Breed"] = breed if breed and re.fullmatch(r"[A-Z][A-Z ,./'()-]+", breed) and len(breed) >= 3 else None
    sex = field("GENDER")
    meta["Sex"] = sex if sex and re.search(r"male", sex, re.I) else None
    age = field("AGE")
    meta["Age"] = age if age and re.search(r"\d", age) else None
    meta["Sample Type"] = grab(r"SAMPLES RECEIVED\W*([A-Za-z].+)")
    page_of = re.search(r"Page\s*(\d+)\s*of\s*(\d+)", whole, re.I)
    meta["_page_of"] = int(page_of.group(1)) if page_of else None
    meta["_words"] = len(whole.split())
    meta["_idexx"] = bool(meta["Lab Reference"] or re.search(
        r"idexx|lab enquiries|samples received|microbiology|isolate\s*\d", whole, re.I))
    if re.search(r"\bno (significant )?(bacterial )?growth\b|no bacteria isolated|no aerobic bacteria", whole, re.I):
        meta["No Growth"] = True
    return meta


def _read_idexx_table(img, lines, j, iso, scale, notes, pno):
    """Read the susceptibility rows under the header line at index j into iso.
    Returns the index of the first line after the table."""
    org = iso["Isolate"]
    hdr = {re.sub(r"[^a-z]", "", w["text"].lower()): w["x0"] for w in lines[j]}
    rx, mx = hdr.get("result"), hdr.get("mic")
    if rx is None:
        notes.append(f"Page {pno}: table columns not found under '{org}', check the report")
        return j + 1
    if mx is None:
        mx = rx + 70 * scale
    sx = next((x for key, x in hdr.items() if key.startswith("sensitiv")), None)
    if sx is None:
        sx = mx + 55 * scale
    pad = 9.6 * scale
    name_edge = rx - 36 * scale  # anything left of this is the drug name
    k = j + 1
    rows_read = skipped = 0
    while k < len(lines):
        ws = lines[k]
        name_ws = [w for w in ws if w["x0"] < name_edge and re.search(r"[A-Za-z]{3}", w["text"])]
        res_toks = [w["text"] for w in ws if name_edge <= w["x0"] < mx - pad]
        mic_toks = [w["text"] for w in ws if mx - pad <= w["x0"] < sx - pad]
        name = " ".join(w["text"] for w in name_ws)
        if not name_ws:  # dashed rule under the header, or a blank/speck line
            k += 1
            continue
        drug = canon_drug(name, fuzzy=img is not None)
        if not drug:
            letters = [r for r in map(_result_letter, res_toks) if r]
            if len(name_ws) <= 3 and letters and len(ws) <= 6:
                notes.append(f"Page {pno}: row '{name}' under {org} is not a drug name the tool knows, check the report")
                k += 1
                continue
            if rows_read == 0 and skipped < 2 and k + 1 < len(lines) and canon_drug(
                    " ".join(w["text"] for w in lines[k + 1] if w["x0"] < name_edge and re.search(r"[A-Za-z]{3}", w["text"])),
                    fuzzy=img is not None):
                skipped += 1   # the dashed rule under the header, read as junk letters
                k += 1
                continue
            break  # prose or the next section: the table has ended
        rows_read += 1
        tidy = min(ws, key=lambda w: abs((w["bottom"] - w["top"]) - 27 * scale))
        yc = (tidy["top"] + tidy["bottom"]) / 2
        top, bot = yc - 26 * scale, yc + 26 * scale
        letter = next((r for r in map(_result_letter, res_toks) if r), None)
        if img is not None and letter in (None, "I", "I?"):
            letter = "I" if _has_bar(img, rx, yc) else None  # a lone I must be backed by the pixels
        elif letter == "I?":
            letter = None
        if drug in iso["results"]:
            if iso["results"][drug] != (letter or "CHECK"):
                notes.append(f"Page {pno}: {name} appears twice under {org} with different results, first value kept")
            k += 1
            continue
        if letter:
            iso["results"][drug] = letter
        else:
            iso["results"][drug] = "CHECK"
            notes.append(f"Page {pno}: result for {name} ({org}) could not be read, check the report")
        mic = "".join(mic_toks).replace(" ", "")
        if mic and not re.search(r"\d", mic):
            mic = ""  # scanner speck, not a value
        if mic and not (MIC_RE.match(mic) if img is None else valid_mic(mic)):
            again = "" if img is None else _ocr_cell(img, (mx - pad, top, sx - pad, bot), "0123456789<>=./").replace(" ", "")
            if valid_mic(again) and re.sub(r"\D", "", again) == re.sub(r"\D", "", mic):
                mic = again  # same digits, cleaner operator
            else:
                notes.append(f"Page {pno}: MIC for {name} ({org}) read as '{mic}', check the report")
                mic = mic + " ?"
        if mic:
            iso["mic"][drug] = mic
        k += 1
    return k


def _parse_idexx_tables(img, lines, scale, notes, pno, carry=None, where=None):
    """Isolates and their susceptibility tables on one page.
    carry is the last isolate of the previous page of the same report: a table that
    starts (or continues) at the top of this page, before any new isolate line,
    belongs to it. Returns (new isolates on this page, last isolate)."""
    texts = [_line_text(ws) for ws in lines]
    isolates, cur = [], carry
    where = where if where is not None else {}
    site, source = where.get("site"), where.get("source")
    i = 0
    while i < len(lines):
        t = texts[i]
        m = re.match(r"^\W*Site(?:\s*\d+)?\s*:\s*([A-Za-z][A-Za-z _/-]*)", t, re.I)
        if m:
            site = m.group(1).replace("_", " ").strip()
        m = re.match(r"^\W*Source\s*:\s*([A-Za-z][A-Za-z _/-]*)", t, re.I)
        if m:
            source = m.group(1).replace("_", " ").strip()
        m = re.match(r"^\W*Collection Method\W*([A-Za-z][A-Za-z _/-]*)", t, re.I)
        if m and not site:
            site = m.group(1).replace("_", " ").strip()
        m = re.match(r"^(?:\S+\s+){0,2}?\W*Isolate\s*\d+\s+(.*)$", t, re.I)
        if m:
            raw = m.group(1)
            # a long name can wrap onto the next line ("...resistant S." / "pseudintermedius")
            if i + 1 < len(lines) and re.search(r"(\b[A-Z][a-z]*\.|resistant|producing|of:?)\s*$", raw) \
                    and re.fullmatch(r"[a-z]{4,}(\s[a-z]+)?", texts[i + 1].strip()):
                raw = raw + " " + texts[i + 1].strip()
                i += 1
            org, marker = clean_organism(raw)
            cur = {"Isolate": org, "Resistance Marker": marker, "results": {}, "mic": {},
                   "Site": site, "Source": source,
                   "_mixed": bool(re.search(r"mixed growth", raw, re.I))}
            isolates.append(cur)
            where["n_iso"] = where.get("n_iso", 0) + 1
            where["extended"] = False
            i += 1
            continue
        # Some reports add later results as plain lines under an "addendum" heading:
        #   Extended antibiotic sensitivities below:
        #   Nitrofurantoin - S
        if re.search(r"extended antibiotic sensitivit|addendum report", t, re.I):
            where["extended"] = True
        elif where.get("extended") and cur is not None:
            ws = lines[i]
            name_ws = [w for w in ws if re.search(r"[A-Za-z]{3}", w["text"])]
            rest = [w for w in ws if w not in name_ws and not re.fullmatch(r"[-–—:=.,]+", w["text"])]
            drug = canon_drug(" ".join(w["text"] for w in name_ws), fuzzy=img is not None) if name_ws else None
            if drug and len(rest) == 1 and len(ws) <= 5:
                tok = rest[0]
                letter = _result_letter(tok["text"])
                if img is not None and letter in ("I", "I?"):
                    # the dash before the letter sits just to the left, so look only at the letter itself
                    letter = "I" if _has_bar(img, tok["x0"], (tok["top"] + tok["bottom"]) / 2, left=6, right=40) else None
                elif letter == "I?":
                    letter = None
                if where.get("n_iso", 0) > 1:
                    notes.append(f"Page {pno}: extended result for {drug.capitalize()} could not be matched to one isolate, check the report")
                elif drug not in cur["results"]:
                    cur["results"][drug] = letter or "CHECK"
                    if not letter:
                        notes.append(f"Page {pno}: extended result for {drug.capitalize()} ({cur['Isolate']}) could not be read, check the report")
        if re.search(r"Antibiotic.*Result", t, re.I):
            if cur is None:
                notes.append(f"Page {pno}: a susceptibility table has no isolate name above it, check the report")
                i += 1
            else:
                i = _read_idexx_table(img, lines, i, cur, scale, notes, pno)
            continue
        i += 1
    where["site"], where["source"] = site, source
    return isolates, cur


def parse_idexx(pdf_bytes, progress=None):
    """One PDF may hold many IDEXX reports. Pages are grouped into reports using the
    'Page x of y' footer and the LAB number, so a page whose number could not be read
    still joins the right report, and a table that runs onto the next page stays with
    its isolate. progress(page_number, page_count) is called after each page."""
    notes, foreign = [], []
    segments = []          # one per report copy: {"refs": [...], "meta": {}, "isolates": [], "where": {}}
    seg, carry, prev_page_of = None, None, None
    digest = hashlib.md5(pdf_bytes).hexdigest()
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        total = len(pdf.pages)
        for pno, page in enumerate(pdf.pages, 1):
            if len((page.extract_text() or "").strip()) < 50 and not ocr_available():
                notes.append(f"Page {pno} is a scan and needs OCR (Tesseract), which is not installed")
                continue
            img, lines, scale = _page_lines(page, key=(digest, pno - 1))
            page_w = img.width if img is not None else float(page.width)
            if img is not None:
                confs = [w["conf"] for ws in lines for w in ws if len(w["text"]) > 2]
                if confs and sum(confs) / len(confs) < LOW_QUALITY_CONF:
                    notes.append(f"Page {pno}: poor scan quality, check every value on this page against the report")
            meta = _idexx_page_meta(img, lines, scale, page_w)
            if not meta["_idexx"]:
                if meta["_words"] >= 15:   # not blank, but not an IDEXX page
                    foreign.append(pno)
            else:
                ref, page_of = meta.get("Lab Reference"), meta.get("_page_of")
                seg_refs = set(seg["refs"]) if seg else set()
                new_report = (
                    seg is None
                    or page_of == 1
                    or (page_of is not None and prev_page_of is not None and page_of <= prev_page_of)
                    or (page_of is None and ref is not None and seg_refs and ref not in seg_refs)
                )
                if new_report:
                    seg = {"refs": [], "meta": {}, "isolates": [], "where": {}}
                    segments.append(seg)
                    carry = None
                if ref:
                    seg["refs"].append(ref)
                prev_page_of = page_of
                for k, v in meta.items():
                    if v and not k.startswith("_") and not seg["meta"].get(k):
                        seg["meta"][k] = v
                found, carry = _parse_idexx_tables(img, lines, scale, notes, pno, carry, seg["where"])
                seg["isolates"].extend(found)
            # Free this page's image and layout data straight away: a long scanned file
            # would otherwise hold every page in memory until the end. Nothing is written
            # to disk or kept after the run.
            _OCR_CACHE.pop((digest, pno - 1), None)
            try:
                page.flush_cache()
                page.close()
            except Exception:
                pass
            if progress is not None:
                progress(pno, total)

    # One lab number per report: the one read most often on its pages (so a single
    # misread digit on one page cannot split or mislabel a report).
    groups, order = {}, []
    for seg in segments:
        ref = max(set(seg["refs"]), key=seg["refs"].count) if seg["refs"] else "NA"
        if ref == "NA":
            notes.append("IDEXX: lab number could not be read for one report")
        if ref not in groups:
            groups[ref] = {"meta": {}, "isolates": [], "copies": 0}
            order.append(ref)
        g = groups[ref]
        g["copies"] += 1
        for k, v in seg["meta"].items():
            g["meta"].setdefault(k, v)
        g["isolates"].extend(seg["isolates"])

    if foreign:
        shown = ", ".join(map(str, foreign[:12])) + (" and more" if len(foreign) > 12 else "")
        notes.append(f"{len(foreign)} page{'s' if len(foreign) != 1 else ''} in this file ({shown}) "
                     f"did not look like IDEXX report pages and were not read")

    records = []
    for ref in order:
        g = groups[ref]
        m = g["meta"]
        # The same report included twice: isolates that are identical in organism, site
        # and every result are merged. Anything that differs is kept as its own row.
        seen, unique = set(), []
        for iso in g["isolates"]:
            sig = (iso["Isolate"], iso.get("Site"), tuple(sorted(iso["results"].items())))
            if sig not in seen:
                seen.add(sig)
                unique.append(iso)
        g["isolates"] = unique
        if g["copies"] > 1 and ref != "NA":
            notes.append(f"{ref} appears {g['copies']} times in this file")

        base = _new_record("IDEXX")
        base["Lab Reference"] = ref
        base["Arrival Date"] = _date(m.get("Arrival Date"))
        base["Report Date"] = _date(m.get("Report Date"))
        base["Species"] = m["Species"].title() if m.get("Species") else "NA"
        base["Breed"] = m["Breed"].title() if m.get("Breed") else "NA"
        base["Age"] = _age(m.get("Age"))
        base["Sex"], base["Neutered"] = _sex(m.get("Sex"))
        received = m.get("Sample Type") or ""
        kind = next((w for w in re.findall(r"[a-z]+", received.lower()) if w in SAMPLE_WORDS), None)
        sample_type = kind.title() if kind else (received.title() if received else "NA")
        if not g["isolates"]:
            rec = dict(base)
            rec["Isolate"] = "No growth" if m.get("No Growth") else "NA"
            rec["Sample Type"] = sample_type
            records.append(rec)
            notes.append(f"{ref}: no isolates with susceptibility results")
        site_counts = {}
        for iso in g["isolates"]:
            key = (iso.get("Site") or iso.get("Source") or "").title() or "NA"
            site_counts[key] = site_counts.get(key, 0) + 1
        for iso in g["isolates"]:
            iso = dict(iso)
            rec = dict(base)
            src, site, mixed = iso.pop("Source"), iso.pop("Site"), iso.pop("_mixed", False)
            rec["Sample Type"] = sample_type
            rec["Site"] = (site or src).title() if (site or src) else "NA"
            rec.update(iso)
            rec["Purity"] = "Mixed" if (mixed or site_counts.get(rec["Site"], 1) > 1) else "Pure"
            records.append(rec)
    return records, notes


def parse_external_report(pdf_bytes, lab=None, progress=None):
    lab = lab or detect_lab(pdf_bytes)
    if lab == "vetlab":
        return parse_vetlab(pdf_bytes)
    if lab == "idexx":
        try:
            return parse_idexx(pdf_bytes, progress)
        finally:
            _OCR_CACHE.clear()  # page images are large; do not keep them between files
    raise ValueError("Not a VetLab or IDEXX report; use the USYD parser")


if __name__ == "__main__":
    import json
    import sys
    for path in sys.argv[1:]:
        data = open(path, "rb").read()
        lab = detect_lab(data)
        print("==", path, "->", lab)
        if lab != "usyd":
            recs, notes = parse_external_report(data, lab)
            print(json.dumps(recs, indent=1))
            print("NOTES:", notes)
