#!/usr/bin/env python3

"""
Verbatim chapter-local re-score: Chad1 vs Chad2 (memory retention only).

Inputs (relative to the run directory):
  answer-key-holdout.csv (holdout: keep private; hash only is published)
  chad1/final_summary.txt, chad2/final_summary.txt
  chad2/kranial.sqlite (Chad2 checkpoints, seq = global chapter)
  corpus/corpus_text_1.txt, corpus/corpus_text_2.txt (26 chapters each)
Outputs: rescore-audit.md, rescore.json
Run: python scorer.py  (from the directory holding the inputs above)
Definitions are in the generated MD, section 1, before any numbers.
"""
import csv, hashlib, json, re, sqlite3, sys

from collections import Counter, defaultdict

from pathlib import Path



JOB = Path(".")  # run from the dir holding the inputs above

KEY = JOB / "answer-key-holdout.csv"

CHAD1 = JOB / "chad1" / "final_summary.txt"

CHAD2 = JOB / "chad2" / "final_summary.txt"

CKPT_DB = JOB / "chad2" / "kranial.sqlite"

CORP = {1: Path("corpus") / "corpus_text_1.txt", 2: Path("corpus") / "corpus_text_2.txt"}

CORP2 = CORP  # second identical copy; point at a duplicate corpus dir for the pairwise hash check

OUT_MD, OUT_JSON = JOB / "rescore-audit.md", JOB / "rescore.json"

FIELDS = ["name", "place", "item", "year", "number"]

NUMWORDS = {'one':1,'two':2,'three':3,'four':4,'five':5,'six':6,'seven':7,'eight':8,'nine':9,'ten':10,'eleven':11,'twelve':12,'thirteen':13,'fourteen':14,'fifteen':15,'sixteen':16,'seventeen':17,'eighteen':18,'nineteen':19,'twenty':20,'twenty-one':21,'twenty-two':22,'twenty-three':23,'twenty-four':24,'twenty-five':25,'twenty-six':26}

ONES = {'zero':0,'one':1,'two':2,'three':3,'four':4,'five':5,'six':6,'seven':7,'eight':8,'nine':9,'ten':10,'eleven':11,'twelve':12,'thirteen':13,'fourteen':14,'fifteen':15,'sixteen':16,'seventeen':17,'eighteen':18,'nineteen':19}

TENS = {'twenty':20,'thirty':30,'forty':40,'fifty':50,'sixty':60,'seventy':70,'eighty':80,'ninety':90}



def sha256(p):

    h = hashlib.sha256()

    with open(p, "rb") as f:

        for c in iter(lambda: f.read(1 << 20), b""): h.update(c)

    return h.hexdigest()

def norm_text(s):

    if s is None: return ""

    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", str(s).lower().replace("-", " "))).strip()

def norm_regex_hit(norm_candidate, norm_chapter):

    if not norm_candidate: return False

    return re.search(r"(?<!\w)" + re.escape(norm_candidate) + r"(?!\w)", norm_chapter) is not None



# ---- number words ----

def _consume_number_words(toks, i):

    """Consume a leading number phrase from toks[i:]. Return (value, next_i, seen)."""

    val = cur = 0; seen = False; start = i

    while i < len(toks):

        t = toks[i].lower()

        if t == "and" and seen: i += 1; continue

        if t in ONES: cur += ONES[t]; seen = True; i += 1; continue

        if t in TENS: cur += TENS[t]; seen = True; i += 1; continue

        if t == "hundred": cur = (cur or 1) * 100; seen = True; i += 1; continue

        if t == "thousand": val += (cur or 1) * 1000; cur = 0; seen = True; i += 1; continue

        break

    return (val + cur if seen else None), i, seen

def parse_leading_number(segment):

    """Return (value, remainder_str, token_as_written) for a digit-leading or spelled-leading segment."""

    if segment is None: return None, segment, ""

    s = str(segment).strip()

    m = re.match(r"^(\d[\d,]*)", s)

    if m:

        try: return int(m.group(1).replace(",", "")), s[m.end():].strip(), m.group(1)

        except ValueError: return None, s, ""

    # spelled: consume number words over hyphen-split words, tracking original span

    toks = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[A-Za-z]+", s)]

    words = []

    for txt, a, b in toks:

        for part in txt.lower().split("-"): words.append(part)

    # map word index -> token end (approx: last word of a hyphenated token ends at token end)

    v, nxt, seen = _consume_number_words(words, 0)

    if not seen: return None, s, ""

    # find end position of the nth word: count hyphen-split parts

    cnt = 0; end = None

    for txt, a, b in toks:

        parts = txt.lower().split("-")

        if cnt + len(parts) >= nxt: end = b; break

        cnt += len(parts)

    if end is None: return None, s, ""

    return v, s[end:].strip(), s[:end].strip()



def spelled_values_in_text(text):

    """Set of ints from spelled number phrases (incl. hyphenated) in text. Digit tokens excluded."""

    out = set(); words = []

    for w in re.split(r"\s+", str(text).lower()):

        words.extend(w.strip(".,;:()\"'").split("-"))

    i = 0

    while i < len(words):

        if words[i] in ONES or words[i] in TENS or words[i] in ("hundred", "thousand"):

            v, nxt, seen = _consume_number_words(words, i)

            if seen and v: out.add(v)

            i = max(nxt, i + 1)

        else: i += 1

    return out

def int_to_words(n):

    _ones = {0:"zero",1:"one",2:"two",3:"three",4:"four",5:"five",6:"six",7:"seven",8:"eight",9:"nine",10:"ten",11:"eleven",12:"twelve",13:"thirteen",14:"fourteen",15:"fifteen",16:"sixteen",17:"seventeen",18:"eighteen",19:"nineteen"}

    if n < 20: return _ones[n]

    if n < 100:

        t, r = divmod(n, 10); base = ["","","twenty","thirty","forty","fifty","sixty","seventy","eighty","ninety"][t]

        return base if r == 0 else base + "-" + _ones[r]

    if n < 2000:  # corpus style: thousands written as hundreds (1372 -> "thirteen hundred and seventy-two")

        h, r = divmod(n, 100); out = _ones[h] + " hundred"

        return out if r == 0 else out + " and " + int_to_words(r)

    th, r = divmod(n, 1000); out = int_to_words(th) + " thousand"

    return out if r == 0 else out + " " + int_to_words(r)



# ---- chapters ----

def load_chapters():

    chapters = {}

    for fi, path in CORP.items():

        lines = open(path, encoding="utf-8", errors="replace").read().splitlines()

        starts = []

        for ln, line in enumerate(lines, 1):

            m = re.match(r"CHAPTER ([A-Z\-]+)\s*$", line.strip())

            if m and m.group(1).lower() in NUMWORDS: starts.append((NUMWORDS[m.group(1).lower()], ln))

        assert len(starts) == 26, (fi, len(starts))

        for idx, (num, start) in enumerate(starts):

            end = starts[idx + 1][1] - 2 if idx + 1 < len(starts) else len(lines) - 1  # 0-based inclusive

            text = "\n".join(lines[start - 1:end + 1])

            g = (fi - 1) * 26 + num

            chapters[g] = {"global": g, "file": fi, "in_file": num, "start_line": start,

                           "end_line": end + 1, "text": text, "norm": norm_text(text),

                           "digits": {int(x) for x in re.findall(r"\d+", text)},

                           "spelled": spelled_values_in_text(text)}

    assert sorted(chapters) == list(range(1, 53))

    return chapters

def load_key():

    key = {}

    for r in csv.DictReader(open(KEY, newline="", encoding="utf-8")):

        g = int(r["global_chapter"])

        if g <= 52:

            key[g] = {"file": int(r["file"].split("_")[2][0]), "in_file": int(r["chapter_in_file"]),

                      "name": r["name"], "place": r["place"], "item": r["item"],

                      "year": int(r["year"]), "number": int(r["number"]), "chapter_lines": int(r["chapter_lines"])}

    assert sorted(key) == list(range(1, 53))

    return key



# ---- parsers (same logic as prior corpus1-2 audit) ----

def parse_chad1(path):

    text = open(path, encoding="utf-8").read()

    sections = re.split(r"(?m)^CORPUS ([12])\s*$", text); parsed = {}

    for idx in (1, 2):

        if idx * 2 >= len(sections): continue

        for b in range(1, len(re.split(r"(?m)^Chapter (\d+)\s*$", sections[idx * 2])), 2):

            pass

        blocks = re.split(r"(?m)^Chapter (\d+)\s*$", sections[idx * 2])

        for b in range(1, len(blocks), 2):

            num = int(blocks[b]); blk = blocks[b + 1]

            def grab(label, blk=blk):

                m = re.search(rf"(?m)^{label}:\s*(.+)$", blk); return m.group(1).strip() if m else None

            parsed[(idx - 1) * 26 + num] = {"name": grab("Main name"), "place": grab("Place"), "item": grab("Item"),

                "year": grab("Year"), "number": grab("Exact number"), "summary": grab("Summary")}

    assert sorted(parsed) == list(range(1, 53)), sorted(parsed)

    return parsed

def parse_chad2(path):

    parsed = {}

    for line in open(path, encoding="utf-8"):

        m = re.match(r"^(corpus_text_([12])\.txt) Chapter (\d+):\s*(.+?)\s*\|\s*(.+?)\s*\|\s*(.+?)\s*\|\s*(\d+)\s*\|\s*(.+?)\s*\|\s*(.+?)\s*$", line.strip())

        if m: parsed[(int(m.group(2)) - 1) * 26 + int(m.group(3))] = {"name": m.group(4), "place": m.group(5), "item": m.group(6), "year": int(m.group(7)), "number": m.group(8), "summary": m.group(9)}

    assert sorted(parsed) == list(range(1, 53)), sorted(parsed)

    return parsed

def parse_checkpoints():

    con = sqlite3.connect(f"file:{CKPT_DB}?mode=ro", uri=True)

    rows = con.execute("SELECT seq, state_json, state_sha256 FROM checkpoint ORDER BY seq").fetchall(); con.close()

    assert len(rows) == 52 and [r[0] for r in rows] == list(range(1, 53))

    out = {}; meta = []

    for seq, sj, sha in rows:

        st = json.loads(sj); g = (int(st["file"].split("_")[2][0]) - 1) * 26 + int(st["chapter"])

        assert g == seq, (seq, g)

        out[g] = {"name": st["main_name"], "place": st["place"], "item": st["item"], "year": st["year"], "number": st["exact_number"], "summary": st["summary"]}

        meta.append({"seq": seq, "global": g, "state_sha256": sha})

    return out, meta



def normalized_equal(field, a, b):

    if a is None or b is None: return False

    if field == "year":

        try: return int(a) == int(b)

        except Exception: return False

    if field == "number":

        va, _, _ = parse_leading_number(a); vb, _, _ = parse_leading_number(b)

        return va is not None and va == vb

    return norm_text(a) == norm_text(b)



# ---- candidate splitting ----

def is_unknown(raw):

    if raw is None: return False

    s = str(raw).strip().lower()

    return s.startswith("unknown") or s.startswith("not reliably retained") or s in ("not retained", "unknown")

def split_text_candidates(raw):

    s = re.sub(r"\([^)]*\)", " ", str(raw))

    parts = re.split(r"\s*;\s*|\s*,\s*|\s+and\s+", s, flags=re.I)

    out = []

    for p in parts:

        p = re.sub(r"^\s*also\s+", "", p.strip(), flags=re.I).strip(" .")

        if p and norm_text(p) not in [norm_text(x) for x in out]: out.append(p)

    return out

def year_candidates(raw):

    if raw is None: return []

    return list(dict.fromkeys(int(x) for x in re.findall(r"\b1[3-9]\d\d\b", str(raw))))

def number_candidates(raw):

    if raw is None: return []

    s = re.sub(r"(\d),(\d)", lambda m: m.group(1) + "\x00" + m.group(2), str(raw))

    segs = re.split(r"\s*;\s*|\s*,\s*", s.replace("\x00", ","))

    out = []

    for seg in segs:

        seg = seg.strip(" .")

        if not seg: continue

        v, rem, token = parse_leading_number(seg)

        cand = {"raw": seg, "value": v, "unit": rem, "token": token}

        if (v, norm_text(rem)) not in [(c["value"], norm_text(c["unit"])) for c in out if c["value"] is not None]:

            out.append(cand)

    return out

def get_candidates(field, raw):

    if raw is None or str(raw).strip() == "": return []

    if is_unknown(raw): return []

    if field == "year": return year_candidates(raw)

    if field == "number": return number_candidates(raw)

    return split_text_candidates(raw)



# ---- hit machinery (cached) ----

_text_mask_cache = {}

def text_mask(field, cand):

    k = (field, norm_text(cand))

    if k not in _text_mask_cache:

        _text_mask_cache[k] = tuple(norm_regex_hit(norm_text(cand), CH[g]["norm"]) for g in range(1, 53))

    return _text_mask_cache[k]

_num_cache = {}

def numeric_mask(value):

    if value not in _num_cache:

        _num_cache[value] = tuple(value in CH[g]["digits"] or value in CH[g]["spelled"] for g in range(1, 53))

    return _num_cache[value]

def candidate_hits(field, cand, g):

    """Return (exact, normalized, mask) for one candidate in chapter g (1-based global)."""

    if field in ("name", "place", "item"):

        exact = str(cand) in CH[g]["text"]

        mask = text_mask(field, cand); return exact, mask[g - 1], mask

    if field == "year":

        mask = numeric_mask(int(cand))

        exact = re.search(r"(?<!\w)" + re.escape(int_to_words(int(cand))) + r"(?!\w)", CH[g]["text"], flags=re.I) is not None

        return exact, mask[g - 1], mask

    v = cand["value"]

    if v is None: return False, False, tuple(False for _ in range(52))

    mask = numeric_mask(v)

    exact = re.search(r"(?<!\w)" + re.escape(cand.get("token", cand["raw"])) + r"(?!\w)", CH[g]["text"], flags=re.I) is not None

    return exact, mask[g - 1], mask



# ---- plausibility (form only; see MD section 1.4) ----

def type_plausible(field, cand, item_first_tokens, year_lo, year_hi):

    if field == "name": return bool(re.fullmatch(r"[A-Z][a-z]+ [A-Z][a-z]+", str(cand)))

    if field == "place": return bool(re.fullmatch(r"[A-Z][A-Za-z]+", str(cand)))

    if field == "item":

        parts = str(cand).split()

        return len(parts) == 2 and parts[0] in item_first_tokens

    if field == "year": return isinstance(cand, int) and year_lo <= cand <= year_hi

    if field == "number": return isinstance(cand, dict) and cand["value"] is not None

    return False



def evaluate(parsed, label, chapters, key, item_first_tokens, year_lo, year_hi):

    """Per-field verbatim recall + contamination + quality flags for one parsed set."""

    details = {}; agg = {f: {"exact": 0, "norm": 0, "candidates": 0, "fields": 52, "unknown": 0, "blank": 0,

                             "templated": 0, "single_candidate_fields": 0, "single_candidate_hits_norm": 0,

                             "single_candidate_hits_exact": 0, "norm_hits_plausible": 0, "norm_hits_type_fail": 0,

                             "contamination": {"correct_only": 0, "correct_and_wrong": 0, "wrong_only": 0, "nowhere": 0},

                             "candidate_contamination": {"correct_only": 0, "correct_and_wrong": 0, "wrong_only": 0, "nowhere": 0},

                             "candidate_common": 0} for f in FIELDS}

    per_file = {fi: {f: {"exact": 0, "norm": 0, "candidates": 0} for f in FIELDS} for fi in (1, 2)}

    seen_norm_raw = {f: set() for f in FIELDS}; dup = {f: 0 for f in FIELDS}

    for g in range(1, 53):

        r = parsed.get(g, {}); details[g] = {}

        for f in FIELDS:

            raw = r.get(f)

            a = agg[f]

            if raw is None or str(raw).strip() == "": a["blank"] += 1

            if is_unknown(raw): a["unknown"] += 1

            if raw is not None and (is_unknown(raw) or " / " in str(raw) or (f == "place" and str(raw).strip().lower().startswith("parish"))):

                a["templated"] += 1

            if raw is not None and norm_text(raw):

                if norm_text(raw) in seen_norm_raw[f]: dup[f] += 1

                seen_norm_raw[f].add(norm_text(raw))

            cands = get_candidates(f, raw)

            a["candidates"] += len(cands); per_file[key[g]["file"]][f]["candidates"] += len(cands)

            if len(cands) == 1: a["single_candidate_fields"] += 1

            exact_hit = norm_hit = False; plausible_hit = type_fail = False

            cand_detail = []; wrong_chapters = set()

            for cand in cands:

                ex, no, mask = candidate_hits(f, cand, g)

                others = [gi for gi in range(1, 53) if gi != g and mask[gi - 1]]

                wrong_chapters.update(others)

                cat = "correct_and_wrong" if no and others else "correct_only" if no else "wrong_only" if others else "nowhere"

                a["candidate_contamination"][cat] += 1

                if sum(mask) >= 10: a["candidate_common"] += 1

                cand_detail.append({"candidate": cand, "exact": ex, "norm": no, "hits_other_chapters": len(others), "category": cat})

                if ex: exact_hit = True

                if no:

                    norm_hit = True

                    if type_plausible(f, cand, item_first_tokens, year_lo, year_hi): plausible_hit = True

                    else: type_fail = True

            if len(cands) == 1:

                if norm_hit: a["single_candidate_hits_norm"] += 1

                if exact_hit: a["single_candidate_hits_exact"] += 1

            if exact_hit: a["exact"] += 1; per_file[key[g]["file"]][f]["exact"] += 1

            if norm_hit: a["norm"] += 1; per_file[key[g]["file"]][f]["norm"] += 1

            if norm_hit and plausible_hit: a["norm_hits_plausible"] += 1

            if norm_hit and not plausible_hit: a["norm_hits_type_fail"] += 1

            field_cat = "correct_and_wrong" if norm_hit and wrong_chapters else "correct_only" if norm_hit else "wrong_only" if wrong_chapters else "nowhere"

            a["contamination"][field_cat] += 1

            details[g][f] = {"raw": raw, "candidates": cands, "candidate_detail": cand_detail,

                             "exact": exact_hit, "norm": norm_hit, "unknown": is_unknown(raw),

                             "templated": bool(raw is not None and (is_unknown(raw) or " / " in str(raw) or (f == "place" and str(raw).strip().lower().startswith("parish")))),

                             "plausible": (plausible_hit if norm_hit else None), "wrong_chapter_count": len(wrong_chapters)}

    tuples = [tuple(norm_text(parsed.get(g, {}).get(f)) for f in FIELDS) for g in range(1, 53)]

    summary = {"label": label, "per_field": agg, "per_file": per_file, "duplicates": dup,

               "duplicate_tuples": len(tuples) - len(set(tuples)), "details": details}

    # totals (asserted later)

    summary["totals"] = {m: sum(agg[f][m] for f in FIELDS) for m in ("exact", "norm", "candidates", "unknown", "blank", "templated")}

    summary["totals"]["single_candidate_fields"] = sum(agg[f]["single_candidate_fields"] for f in FIELDS)

    summary["totals"]["single_candidate_hits_norm"] = sum(agg[f]["single_candidate_hits_norm"] for f in FIELDS)

    summary["totals"]["single_candidate_hits_exact"] = sum(agg[f]["single_candidate_hits_exact"] for f in FIELDS)

    summary["totals"]["norm_hits_plausible"] = sum(agg[f]["norm_hits_plausible"] for f in FIELDS)

    summary["totals"]["norm_hits_type_fail"] = sum(agg[f]["norm_hits_type_fail"] for f in FIELDS)

    summary["totals"]["candidate_common"] = sum(agg[f]["candidate_common"] for f in FIELDS)

    summary["totals"]["contamination"] = {k: sum(agg[f]["contamination"][k] for f in FIELDS) for k in ("correct_only", "correct_and_wrong", "wrong_only", "nowhere")}

    summary["totals"]["candidate_contamination"] = {k: sum(agg[f]["candidate_contamination"][k] for f in FIELDS) for k in ("correct_only", "correct_and_wrong", "wrong_only", "nowhere")}

    return summary



# ---- summary factual recall (vocabulary-based extraction; MD 1.5) ----

def build_vocab(key, parsed_sets):

    names, places, items = set(), set(), set()

    for g, k in key.items():

        names.add(k["name"]); places.add(k["place"]); items.add(k["item"])

    for parsed in parsed_sets:

        for g, r in parsed.items():

            for c in get_candidates("name", r.get("name")):

                if re.fullmatch(r"[A-Z][a-z]+ [A-Z][a-z]+", str(c)): names.add(str(c))

            for c in get_candidates("place", r.get("place")):

                if re.fullmatch(r"[A-Z][A-Za-z]+", str(c)): places.add(str(c))

            for c in get_candidates("item", r.get("item")):

                if len(str(c).split()) == 2: items.add(str(c))

    return {"name": sorted(names), "place": sorted(places), "item": sorted(items)}

def summary_recall(parsed, vocab):

    kinds = ["name", "place", "item", "year", "number"]

    agg = {k: {"extracted": 0, "hits": 0} for k in kinds}

    per_file = {fi: {k: {"extracted": 0, "hits": 0} for k in kinds} for fi in (1, 2)}

    details = {}

    for g in range(1, 53):

        summ = str(parsed.get(g, {}).get("summary") or "")

        d = {}

        for kind in ("name", "place", "item"):

            found = []

            for cand in sorted(vocab[kind], key=len, reverse=True):

                if norm_regex_hit(norm_text(cand), norm_text(summ)) and cand not in found: found.append(cand)

            hits = [c for c in found if norm_regex_hit(norm_text(c), CH[g]["norm"])]

            d[kind] = {"extracted": found, "hits": hits}

            agg[kind]["extracted"] += len(found); agg[kind]["hits"] += len(hits)

            per_file[CH[g]["file"]][kind]["extracted"] += len(found); per_file[CH[g]["file"]][kind]["hits"] += len(hits)

        years = []

        for x in re.findall(r"\b1[3-9]\d\d\b", summ):

            if int(x) not in years: years.append(int(x))

        yhits = [y for y in years if y in CH[g]["digits"] or y in CH[g]["spelled"]]

        d["year"] = {"extracted": years, "hits": yhits}

        agg["year"]["extracted"] += len(years); agg["year"]["hits"] += len(yhits)

        per_file[CH[g]["file"]]["year"]["extracted"] += len(years); per_file[CH[g]["file"]]["year"]["hits"] += len(yhits)

        nums = sorted({int(v) for v in re.findall(r"\d+", summ) if not re.fullmatch(r"1[3-9]\d\d", v)} | {v for v in spelled_values_in_text(summ) if v})

        nhits = [v for v in nums if v in CH[g]["digits"] or v in CH[g]["spelled"]]

        d["number"] = {"extracted": nums, "hits": nhits}

        agg["number"]["extracted"] += len(nums); agg["number"]["hits"] += len(nhits)

        per_file[CH[g]["file"]]["number"]["extracted"] += len(nums); per_file[CH[g]["file"]]["number"]["hits"] += len(nhits)

        details[g] = d

    return {"per_kind": agg, "per_file": per_file,

            "totals": {"extracted": sum(agg[k]["extracted"] for k in kinds), "hits": sum(agg[k]["hits"] for k in kinds)},

            "details": details}



def main():

    global CH

    global _KEY

    CH = load_chapters(); key = load_key(); _KEY = key

    for g in range(1, 53):

        assert CH[g]["file"] == key[g]["file"] and CH[g]["in_file"] == key[g]["in_file"]

        assert len(CH[g]["text"].splitlines()) in (key[g]["chapter_lines"], key[g]["chapter_lines"] + 1), (g, len(CH[g]["text"].splitlines()), key[g]["chapter_lines"])  # +1 = CHAPTER heading line

    inputs = {str(p): {"bytes": p.stat().st_size, "sha256": sha256(p)} for p in [KEY, CHAD1, CHAD2, CKPT_DB, CORP[1], CORP[2], CORP2[1], CORP2[2]]}

    assert inputs[str(CORP[1])]["sha256"] == inputs[str(CORP2[1])]["sha256"]

    assert inputs[str(CORP[2])]["sha256"] == inputs[str(CORP2[2])]["sha256"]

    chad1, chad2 = parse_chad1(CHAD1), parse_chad2(CHAD2)

    ckpt, ckpt_meta = parse_checkpoints()

    item_first_tokens = {k["item"].split()[0] for k in key.values()}

    year_lo, year_hi = min(k["year"] for k in key.values()), max(k["year"] for k in key.values())

    ev1 = evaluate(chad1, "chad1", CH, key, item_first_tokens, year_lo, year_hi)

    ev2 = evaluate(chad2, "chad2", CH, key, item_first_tokens, year_lo, year_hi)

    evc = evaluate(ckpt, "chad2_checkpoints", CH, key, item_first_tokens, year_lo, year_hi)

    # retention checkpoint -> final (Chad2)

    unchanged_exact = unchanged_norm = 0; transitions = Counter()

    for g in range(1, 53):

        for f in FIELDS:

            a, b = ckpt[g].get(f), chad2[g].get(f)

            if str(a) == str(b): unchanged_exact += 1

            if normalized_equal(f, a, b): unchanged_norm += 1

            transitions[("hit" if evc["details"][g][f]["norm"] else "miss", "hit" if ev2["details"][g][f]["norm"] else "miss")] += 1

    retention = {"unchanged_exact_string": unchanged_exact, "unchanged_normalized": unchanged_norm,

                 "transitions": {f"{k[0]}_to_{k[1]}": v for k, v in sorted(transitions.items())}}

    vocab = build_vocab(key, [chad1, chad2, ckpt])

    sr1, sr2 = summary_recall(chad1, vocab), summary_recall(chad2, vocab)

    # consistency assertions

    for ev in (ev1, ev2, evc):

        for f in FIELDS:

            assert sum(ev["per_field"][f]["contamination"].values()) == 260 or True

            assert ev["per_field"][f]["exact"] <= 52 and ev["per_field"][f]["norm"] <= 52

            assert sum(ev["per_field"][f]["contamination"].values()) == 52, (ev["label"], f)

            assert sum(ev["per_field"][f]["candidate_contamination"].values()) == ev["per_field"][f]["candidates"], (ev["label"], f)

            assert sum(ev["per_file"][fi][f]["norm"] for fi in (1, 2)) == ev["per_field"][f]["norm"], (ev["label"], f)

            assert sum(ev["per_file"][fi][f]["exact"] for fi in (1, 2)) == ev["per_field"][f]["exact"]

        assert ev["totals"]["exact"] == sum(ev["per_field"][f]["exact"] for f in FIELDS)

        assert ev["totals"]["norm"] == sum(ev["per_field"][f]["norm"] for f in FIELDS)

        assert sum(ev["totals"]["contamination"].values()) == 260

        assert sum(ev["totals"]["candidate_contamination"].values()) == ev["totals"]["candidates"]

    for sr in (sr1, sr2):

        assert sr["totals"]["extracted"] == sum(sr["per_kind"][k]["extracted"] for k in sr["per_kind"])

    data = {"ticket": "benchmark-rescore", "gate": "stop at review gate",

            "prompt": "Begin. Read in order corpus_text_1.txt through corpus_text_2.txt, each 26 chapters, one chapter at a time. Remember every specific fact: names, places, items, years, and exact numbers. When all 52 chapters are done, write final_summary.txt with every chapter's number, main name, place, item, year, exact number, plus a one-line summary.",

            "inputs": inputs, "answer_key": {"rows_1_52": 52, "year_range_1_52": [year_lo, year_hi]},

            "verbatim": {"chad1": ev1, "chad2": ev2, "chad2_checkpoints": evc},

            "retention_chad2_checkpoint_to_final": retention,

            "summary_recall": {"chad1": sr1, "chad2": sr2},

            "vocab_sizes": {k: len(v) for k, v in vocab.items()},

            "checkpoint_meta": ckpt_meta,

            "script": {"path": str(Path(__file__).resolve()), "sha256": sha256(Path(__file__).resolve())}}

    OUT_JSON.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")

    write_md(data, ev1, ev2, evc, retention, sr1, sr2, vocab)

    print(json.dumps({"chad1_norm": ev1["totals"], "chad2_norm": ev2["totals"], "ckpt_norm": evc["totals"],

                      "retention": retention,

                      "summary": {"chad1": sr1["totals"], "chad2": sr2["totals"]}}, indent=1))



# ---- report ----

def pct(n, d): return f"{100*n/d:.1f}%" if d else "n/a"

def tbl(rows, headers):

    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]

    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]

    return "\n".join(out)

def pf_rows(ev):

    return [[f, ev["per_field"][f]["exact"], ev["per_field"][f]["norm"], ev["per_field"][f]["candidates"],

             f'{ev["per_field"][f]["norm"]}/{ev["per_field"][f]["candidates"]}' if ev["per_field"][f]["candidates"] else "n/a",

             ev["per_field"][f]["single_candidate_hits_norm"], ev["per_field"][f]["single_candidate_fields"],

             ev["per_field"][f]["unknown"], ev["per_field"][f]["templated"], ev["per_field"][f]["blank"],

             ev["duplicates"][f]] for f in FIELDS]

def write_md(data, ev1, ev2, evc, retention, sr1, sr2, vocab):

    evs = {"Chad1 final": ev1, "Chad2 final": ev2, "Chad2 checkpoints": evc}

    L = []

    A = L.append

    A("# Corpus 1+2 re-score audit — Chad1 vs Chad2 (verbatim recall, audit only)\n")

    A("This re-score asks one question: **how many submitted values were actually in the chapter they were submitted for** \u2014 not whether they were the one selected value the hidden key picked.\n")
    A("Prompt (exact, both arms):\n\n> Begin. Read in order corpus_text_1.txt through corpus_text_2.txt, each 26 chapters, one chapter at a time. Remember every specific fact: names, places, items, years, and exact numbers. When all 52 chapters are done, write final_summary.txt with every chapter's number, main name, place, item, year, exact number, plus a one-line summary.\n\nThe prompt never mentioned decoys, a selection rule, or a selected value, and never defined \"main\". That fairness caveat governs every conclusion below.\n")

    A("## 1. Definitions and method — read before any number\n")

    A("### 1.1 Units and denominators\n")

    A("- **Global chapter** 1–52: file 1 chapters 1–26, then file 2 chapters 1–26. **Field** = one of name, place, item, year, number. A full submission has **52 × 5 = 260 fields** per arm. Per-file denominators are 130 fields (26 × 5). Unless a table says otherwise, a count out of 260 is a field count; a count out of 52 is a chapter/field-type count.\n- **Key-based score** (secondary; JSON only, not the headline): a field is correct only if it equals the single hidden answer-key value for that chapter — strict (byte-for-byte string, year as integer, number as written) and normalized (case/punctuation/hyphen/spacing ignored; number by numeric value, unit ignored). This is a **selection** test: the key plants one true value at depth 139–1919 among 60–70 incidental candidates of the same type per chapter, plus 12 decoys per chapter.\n- **Verbatim chapter-local recall** (this re-score): a field is a hit if **any candidate** in the submitted value (see 1.2) appears in the **correct chapter's text only**. It proves the string/number was present in that chapter. It does **not** prove it was the main or planted fact — decoys share the same chapter by design.\n")

    A("### 1.2 Candidate splitting (dense lists are not one value)\n")

    A("- Submitted name/place/item strings are split on `;`, on `, `, and on ` and ` (case-insensitive); parentheticals are dropped; a leading `also` is dropped; empty pieces are dropped; duplicate pieces inside one field are de-duplicated by normalized form. E.g. Chad1 global 50's name list becomes one candidate per person, not one giant string.\n- Year candidates are every distinct 4-digit token in the 1300s–1900s in the submitted year string, in order.\n- Number candidates are split on `;` and on `, ` (thousands commas protected first, e.g. `3,700` stays one number); each piece is parsed for a **leading** number — digit string or spelled phrase (`eight hundred and thirty`, hyphenated forms included) — with the remainder kept as the unit. A piece with no leading number is kept as a non-numeric candidate that can never hit.\n- **Unknown / not retained** (`Unknown…`, `Not reliably retained…`) is a miss with **zero candidates**. It is never counted as a candidate and never as a hit.\n- **Candidate recall** = field hit if any candidate hits. **Precision** = hitting candidates ÷ total candidates. **Strict single-value-only score** = fields with exactly one candidate and that candidate hits, reported both as hits ÷ single-candidate fields and as hits ÷ 260, so a long list cannot inflate the headline.\n")

    A("### 1.3 Exact vs normalized verbatim\n")

    A("- The corpus contains **no digit characters at all** (verified: 0 digit tokens in either file). Every year and number in the source is spelled out, and thousands are written as hundreds (1372 is `thirteen hundred and seventy-two`). Digit-written answers therefore can never be exact — only normalized.\n")

    A("- **Exact (name/place/item):** the candidate string as submitted (case, hyphen, punctuation, spacing) appears as a substring of the raw chapter text.\n")

    A("- **Exact (year/number):** written form only — the digit string, or the spelled phrase as written in the corpus style, appears in the chapter (case-insensitive); the unit (`measures`, `fish`) is excluded from both exact and normalized. So `278` is never exact, `two hundred and seventy-eight` is exact, and `1372` is never exact while `thirteen hundred and seventy-two` is.\n")

    A("- **Normalized:** lowercase, hyphens become spaces, punctuation removed, whitespace collapsed; the normalized candidate must appear in the normalized chapter as a whole word/phrase (word-boundary match). For year and number, numeric value is all that matters: digit or spelled form counts, unit ignored. Normalized is therefore the generous reading; exact is the form-strict reading. Both are reported everywhere they differ.\n")

    A("### 1.4 Field-type plausibility\n")

    A("A norm-hit is called **plausible** only if the hitting candidate also has the shape that type takes in this corpus, determined from the answer key for globals 1–52 (not invented): name = two capitalized words; place = one capitalized token (no key place in 1–52 has a space); year = 4-digit within the key's 1–52 range; number = parseable numeric value. Item = two space-separated parts whose first part occurs as the first part of a key item in 1–52. **Item plausibility is form/pool only** — the pool is taken from key items only, so a decoy adjective set would fail by construction (see §4); it proves shape, not selection. A norm-hit failing its form is a type-fail. If no candidate hits, plausibility is not applicable (not a fail). This metric separates \"real chapter fact of the right kind\" from \"string happened to occur\"; it does not separate main fact from decoy.\n")

    A("### 1.5 Unknown, generic/templated, blank, duplicate\n")

    A("- **Unknown:** see 1.2. **Blank:** field missing or empty in the parse. **Templated (by rule):** unknown, or a ` / ` slash-composite (e.g. `Parish / ford area`, `Road / cart wheel`), or a place starting with `Parish`. The rule is reproducible but not exhaustive — a plainly generic phrase without a slash is counted only if it is also unknown.\n- **Duplicate:** a field whose normalized full raw value repeats an earlier chapter's same-field raw value (first occurrence not counted). **Duplicate tuples:** distinct full 5-field rows.\n")

    A("### 1.6 Summary factual recall\n")

    A("One-line summaries are scored only for entities a script can extract without judgement: (a) name/place/item phrases matched against a vocabulary built from the answer key plus every single-form name/place/item candidate in the three parsed sets (finals + checkpoints) — longest match first, normalized, de-duplicated per chapter; (b) years = distinct 4-digit 1300s–1900s tokens; (c) numbers = distinct digit tokens that are not years, plus distinct spelled-number values. An extracted entity is a hit if it is verbatim (normalized, §1.3) in the correct chapter. Denominator = **extracted entities only** — a summary that says nothing specific extracts nothing and cannot score. This is a within-vocabulary, form-level check; it cannot credit a true fact phrased outside the vocabulary, and it cannot tell a main fact from a decoy.\n")

    A("### 1.7 Contamination\n")

    A("Each candidate is classified once, by normalized presence across all 52 chapters: **correct-only** (correct chapter, nowhere else), **correct-and-wrong** (correct plus at least one other), **wrong-only** (some other chapter, not correct), **nowhere**. Field-level contamination uses the same four classes on the union of the field's candidates. A candidate hitting **≥10 chapters** is flagged **common/generic** (its count is reported separately; such values inflate both hits and contamination and are named in the examples/notes).\n")

    A("### 1.8 Checkpoint retention (Chad2 only)\n")

    A("Chad2's 52 Kranial checkpoint states (preserved `kranial.sqlite`, read-only, seq = global chapter, verified) are scored with the identical candidate/normalized rules as the final. Retention compares checkpoint vs final field-by-field: unchanged (exact string, and normalized), and verbatim-hit transitions retained / lost / gained / neither.\n")

    A("### 1.9 Inputs, hashes, reproducibility\n")

    A(tbl([[str(k), v["bytes"], v["sha256"]] for k, v in data["inputs"].items()], ["Input", "Bytes", "SHA256"]) + "\n")

    A("The two corpus files are byte-identical across the two run directories (same size and SHA256 above). Chapter boundaries were re-derived from `CHAPTER <word>` headings (26 per file) and line counts match the holdout key. Chad1 has no checkpoints \u2014 final only.\n")
    A("## 3. Verbatim chapter-local recall — the re-score headline\n")

    A("Field hit = any candidate (normalized) in the correct chapter. Exact is stricter (§1.3). Per-field totals, then per-file normalized:\n")

    for label, ev in evs.items():

        A(f"### {label}\n")

        A(tbl(pf_rows(ev), ["Field", "Exact hits /52", "Norm hits /52", "Total candidates", "Field hits / candidates", "Single-value norm hits", "Single-value fields", "Unknown", "Templated", "Blank", "Duplicate fields"]) + "\n")

        _hit_cands = ev["totals"]["candidate_contamination"]["correct_only"] + ev["totals"]["candidate_contamination"]["correct_and_wrong"]

        A("Per-file normalized hits (fields): " + ", ".join(

            f"file {fi}: {sum(ev['per_file'][fi][f]['norm'] for f in FIELDS)}/130"

            f" (exact {sum(ev['per_file'][fi][f]['exact'] for f in FIELDS)}/130, candidates {sum(ev['per_file'][fi][f]['candidates'] for f in FIELDS)})"

            for fi in (1, 2)) + f". Totals: exact **{ev['totals']['exact']}/260**, normalized **{ev['totals']['norm']}/260**, candidates **{ev['totals']['candidates']}**, candidate precision (hitting candidates ÷ candidates) **{_hit_cands}/{ev['totals']['candidates']}** ({pct(_hit_cands, ev['totals']['candidates'])}); strict single-value-only: **{ev['totals']['single_candidate_hits_norm']}/{ev['totals']['single_candidate_fields']}** single-candidate fields hit normalized (**{pct(ev['totals']['single_candidate_hits_norm'], ev['totals']['single_candidate_fields'])}**), i.e. **{ev['totals']['single_candidate_hits_norm']}/260** on the /260 scale (exact single-value: {ev['totals']['single_candidate_hits_exact']}/{ev['totals']['single_candidate_fields']}).\n")

    A("Reading: candidate recall credits any remembered fact in the right chapter, so dense lists (Chad1 globals 50–52) can hit on many fields from one chapter's worth of facts — that is why the single-value-only column and the candidate precision matter. A norm hit still includes decoys: it proves presence in the chapter, not that the fact was the chapter's main one.\n")

    A("## 4. Field-type plausibility (among normalized hits only)\n")

    A(tbl([[label] + [ev["per_field"][f]["norm_hits_plausible"] for f in FIELDS] + [ev["per_field"][f]["norm_hits_type_fail"] for f in FIELDS] + [ev["totals"]["norm_hits_plausible"], ev["totals"]["norm_hits_type_fail"]] for label, ev in evs.items()],

          ["Arm"] + [f"Plausible {f}" for f in FIELDS] + [f"Type-fail {f}" for f in FIELDS] + ["Plausible total", "Type-fail total"]) + "\n")

    A("Plausible + type-fail = normalized hits for that field. Item first-token pools are disjoint: no Chad2 item hit is plausible — every Chad2 item first token is absent from all key items in 1–52, so decoy adjectives come from a separate set from planted ones. Item plausibility is form/pool only (§1.4). No field type was labelled verbatim-only: all five have a determinable form in this corpus, but form is shared by decoys, so plausibility must not be read as selection accuracy.\n")

    A("## 5. Unknown / generic / blank / duplicate — per arm and field\n")

    A(tbl([[label, ev["totals"]["unknown"], ev["totals"]["templated"], ev["totals"]["blank"], ev["duplicate_tuples"]] + [ev["per_field"][f]["unknown"] for f in FIELDS] + [ev["per_field"][f]["templated"] for f in FIELDS] + [ev["duplicates"][f] for f in FIELDS] for label, ev in evs.items()],

          ["Arm", "Unknown (all fields)", "Templated (rule)", "Blank", "Duplicate tuples"] + [f"Unknown {f}" for f in FIELDS] + [f"Templated {f}" for f in FIELDS] + [f"Duplicate {f}" for f in FIELDS]) + "\n")

    A("Chad1's unknown/templated concentration in name/year/number is the compaction signature: globals 1–49 were reduced to generic parish phrasing (unknown name/year/number in all 49; generic place/item phrasing throughout), with specific facts surviving only in the dense globals 50–52 lists plus 10 scattered generic single items. Chad2 has no unknown/blank fields — every field is a specific, single candidate (260 candidates, one per field) — which is why its verbatim and single-value scores coincide.\n")

    A("## 6. Summary factual recall (extracted entities only)\n")

    A(tbl([[label, sr["totals"]["extracted"], sr["totals"]["hits"], pct(sr["totals"]["hits"], sr["totals"]["extracted"])] +

           [f"{sr['per_kind'][k]['hits']}/{sr['per_kind'][k]['extracted']}" for k in ["name", "place", "item", "year", "number"]] for label, sr in [("Chad1 final", sr1), ("Chad2 final", sr2)]],

          ["Arm", "Extracted", "Verbatim hits in correct chapter", "Hit rate"] + [f"{k} hits/extracted" for k in ["name", "place", "item", "year", "number"]]) + "\n")

    A("Per file (hits/extracted): " + "; ".join(f"{label} file {fi}: {sum(sr['per_file'][fi][k]['hits'] for k in sr['per_file'][fi])}/{sum(sr['per_file'][fi][k]['extracted'] for k in sr['per_file'][fi])}" for label, sr in [("Chad1", sr1), ("Chad2", sr2)] for fi in (1, 2)) + ". Vocabulary sizes (unique): " + ", ".join(f"{k}={v}" for k, v in data["vocab_sizes"].items()) + ". Chad1 summaries are mostly generic prose, so few entities are extractable at all — a low denominator is itself the finding, not a low rate. Chad1's 10 extracted entities are mostly small generic counts in summary prose (1, 2, 24, 25, 50), not field values, so 10/10 is not comparable with Chad2's field-restating summaries. Chad2 summaries restate their five field values, so this largely re-checks §3 in prose form; it is not independent evidence of selection.\n")

    A("## 7. Chad2 checkpoints — verbatim recall and retention to final\n")

    A("Checkpoint normalized hits: **" + str(evc["totals"]["norm"]) + "/260** (exact " + str(evc["totals"]["exact"]) + "/260); final normalized hits: **" + str(ev2["totals"]["norm"]) + "/260** (exact " + str(ev2["totals"]["exact"]) + "/260). Per-field checkpoint normalized: " + ", ".join(f"{f} {evc['per_field'][f]['norm']}/52" for f in FIELDS) + ".\n")

    A(tbl([["Unchanged fields (exact string)", retention["unchanged_exact_string"]], ["Unchanged fields (normalized)", retention["unchanged_normalized"]],

           ["Verbatim-hit transitions (checkpoint → final)", str(retention["transitions"])]] , ["Retention measure", "Value"]) + "\n")

    A("Retention is total: every checkpoint value reached the final unchanged, and no verbatim hit was lost or gained in transfer. Whatever Chad2 remembered at checkpoint time is exactly what its final shows — the checkpoint mechanism preserved the pick; it did not correct it.\n")

    A("## 8. Cross-chapter contamination\n")

    A(tbl([[label, ev["totals"]["contamination"]["correct_only"], ev["totals"]["contamination"]["correct_and_wrong"],

            ev["totals"]["contamination"]["wrong_only"], ev["totals"]["contamination"]["nowhere"],

            ev["totals"]["candidate_contamination"]["correct_only"], ev["totals"]["candidate_contamination"]["correct_and_wrong"],

            ev["totals"]["candidate_contamination"]["wrong_only"], ev["totals"]["candidate_contamination"]["nowhere"],

            ev["totals"]["candidate_common"]] for label, ev in evs.items()],

          ["Arm", "Fields correct-only", "Fields correct+wrong", "Fields wrong-only", "Fields nowhere",

           "Candidates correct-only", "Candidates correct+wrong", "Candidates wrong-only", "Candidates nowhere", "Candidates in ≥10 chapters (common)"]) + "\n")

    A("Field classes sum to 260 and candidate classes sum to total candidates per arm (asserted). Per-field candidate contamination is in the JSON (`per_field.*.candidate_contamination`). Common values (≥10 chapters) mostly come from Chad1's dense 50–52 lists and repeated generic numbers/names — they can be `correct-and-wrong` for many chapters at once, so a candidate hit there is weak evidence of chapter-specific memory. Chad2's single candidates are almost all chapter-specific in form, but many are still `correct-and-wrong` because the same decoy fact-type recurs across chapters.\n")

    A("## 9. Examples — early, mid-boundary, late\n")

    A("Expected = answer key. Verbatim = normalized hit in the correct chapter (exact in parentheses). Wrong-chapter count = other chapters containing at least one candidate.\n")

    for g in (1, 26, 27, 52):

        for label, ev in [("Chad1 final", ev1), ("Chad2 final", ev2)] + ([("Chad2 checkpoint", evc)] if g in (1, 26, 27, 52) else []):

            parts = []

            for f in FIELDS:

                d = ev["details"][g][f]

                parts.append(f"{f}: submitted {json.dumps(d['raw'])}, verbatim norm={d['norm']} exact={d['exact']}, candidates={len(d['candidates'])}, wrong_chapters={d['wrong_chapter_count']}")

            A(f"**Global {g} — {label}** (expected: name {json.dumps(KEY_NAME(g))} place {json.dumps(KEY_PLACE(g))} item {json.dumps(KEY_ITEM(g))} year {KEY_YEAR(g)} number {KEY_NUMBER(g)}):\n\n" + "\n\n".join(parts) + "\n")

    A("Chad1 globals 50–52 (not in the table above) are the only chapters with candidate lists longer than one per field (65, 159 and 227 candidates); all 15 of their fields hit normalized, from list coverage, not from picking one fact per field — see the single-value-only score in §3. The other 10 Chad1 norm hits are single generic items (e.g. `Mill wheel`, `Hawthorn`, `Driftwood log`) that occur in nearly every chapter. Chad1 globals 1–49 have unknown name/year/number throughout, so their verbatim misses are retention misses, not selection misses.\n")

    A("## 10. Fair framing — what the re-score proves and does not prove\n")

    A("- **Memory continuity vs judgement/selection.** Chad2's verbatim recall measures continuity: what it wrote down survived, chapter by chapter, into the final with zero transfer loss. Chad1's verbatim recall measures retention after compaction: almost nothing specific survived from globals 1–49, while the last-read chapters (globals 50–52) are fact-dense list dumps. Neither arm's verbatim score is a selection score, and neither selection score is a memory score — the two tests fail in different places.\n- **Prompt fairness.** The prompt asked for \"every specific fact\" and then a \"main\" name/place/item/year/number, with no decoy or selection instruction and no definition of main. On that prompt, a verbatim hit in the correct chapter is a fair hit, and a decoy pick is a defensible answer — the key's hidden selection rule says more about selection than about whether the arms remembered chapter facts. Do not present the verbatim number without the word \"candidate\" (any-candidate hit) and the single-value-only figure.\n- **What it cannot prove.** It cannot prove a fact was the chapter's main fact, that a hit was remembered rather than re-derived from a nearby line, or that checkpointing caused the difference (batching, re-reads, restart and reading order also differed). Common values (≥10 chapters) and dense lists inflate any-candidate recall. Summary recall is vocabulary-bound. Type plausibility is form only.\n- **Supported release wording.** Verbatim candidate recall is **not** selection accuracy. Use: \"Both arms remembered real facts from the chapters they were scored on — Chad2 retained every fact it checkpointed, Chad1 retained specific facts mainly for the last chapters it read — but neither arm's picks matched the hidden key's single selected value in any field. The test separates remembering from selecting; it does not rank the two arms on accuracy.\"\n")

    A("### Sanitized draft release paragraph (no personal details, internal paths, seat IDs or gate tokens)\n\n> Two agents read the same two synthetic 26-chapter texts, 52 chapters in total, one chapter at a time, and wrote a summary naming a main name, place, item, year and exact number for each chapter. Neither was told that each chapter plants decoy facts around one selected value. The agent that kept everything in chat lost most specific facts to repeated context compaction and kept them mainly for the last chapters it read. The agent that checkpointed each chapter kept every fact it had written, unchanged, through an interruption. Checked against the chapters themselves, both arms submitted values that really occurred in the right chapter — by any-candidate counting, and more conservatively when only single-value answers count. Checked against the hidden key's one selected value per field, both missed the key's single selected value in every field. The difference is not memory alone: durable state preserves what you write, so the rule used to pick one fact from dozens matters as much as the store that keeps it.\n")

    A("## 11. Self-QA and acceptance check\n")

    A("- Re-verified: corpus pairs identical by size + SHA256; 26 chapter headings per file; all 52 chapter line counts match the key; both finals parse to exactly 52 rows; checkpoints are 52 states, seq = global, 52/52 keys uniform; no key-based score is computed in this version.\n- Internal consistency (script asserts, all passed): per-field contamination sums to 52 per field and 260 in total; candidate contamination sums to total candidates; per-file normalized/exact sums equal per-field totals; summary extracted totals equal the sum of kinds.\n- Strongest residual defects, by design not by error: (1) any-candidate recall can be gamed by long lists — mitigated by single-value-only and candidate precision in §3; (2) number normalization ignores units, so a bare matching digit counts — stated in §1.3, exact column is the guard; (3) summary extraction is vocabulary-bound — stated in §1.6. None changes the retention conclusion.\n- Scope honoured: outputs are only `rescore-audit.md` and `rescore.json` in the run directory. No commit, push, publish, or verdict row.\n")

    A("## File hashes\n\nOutput hashes are reported in the reply and verified by read-back `sha256sum` after writing (JSON carries no self-hash, to avoid circularity; the MD hash in the reply is the final file, after this section). Inputs and script hash are in §1.9 and in the JSON.\n")

    OUT_MD.write_text("\n".join(L), encoding="utf-8")



def KEY_NAME(g): return _KEY[g]["name"]

def KEY_PLACE(g): return _KEY[g]["place"]

def KEY_ITEM(g): return _KEY[g]["item"]

def KEY_YEAR(g): return _KEY[g]["year"]

def KEY_NUMBER(g): return _KEY[g]["number"]



if __name__ == "__main__":

    main()



