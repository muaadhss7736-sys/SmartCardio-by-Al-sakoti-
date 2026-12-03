#!/usr/bin/env python3
"""SmartCardio by Al-Sakoti - backend. Run: python server.py  (open http://localhost:8000)
Import a book from the command line: python server.py --import book.pdf
Needs Python 3.9+ and either poppler 'pdftotext' or 'pip install pypdf'."""
import json, os, re, random, shutil, sqlite3, subprocess, sys, threading, time, urllib.parse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__)); WWW = ROOT; DATA = os.environ.get("SC_DATA") or os.path.join(ROOT, "data")
try: os.makedirs(DATA, exist_ok=True)
except OSError: pass
DB = os.path.join(DATA, "smartcardio.db")
LAN = os.environ.get("SC_LAN") == "1"; MAX_MB = int(os.environ.get("SC_MAX_UPLOAD_MB", "400")); MAX_UPLOAD = MAX_MB * 1048576
STATUS = {"state": "idle", "msg": "", "max_mb": MAX_MB, "pct": 0, "kind": ""}
class Bad(Exception): pass
def need(cond, msg):
    if not cond: raise Bad(msg)
def toint(v, lo, hi, name):
    try: x = int(v)
    except (TypeError, ValueError): raise Bad(name + " must be a number")
    need(lo <= x <= hi, f"{name} out of range"); return x
def log(msg):
    try:
        p = os.path.join(DATA, "server.log")
        if os.path.exists(p) and os.path.getsize(p) > 1000000: os.replace(p, p + ".old")
        open(p, "a", encoding="utf-8").write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception: pass
def db():
    c = sqlite3.connect(DB, timeout=30); c.row_factory = sqlite3.Row; c.execute("PRAGMA busy_timeout=30000"); return c
def preload(www):
    pre = os.path.join(www, "preloaded.db")
    if not os.path.exists(DB) and os.path.exists(pre): shutil.copy(pre, DB)
def init():
    try:  # corruption guard: set a damaged database aside and start again from the preloaded one
        t = sqlite3.connect(DB); ok = t.execute("PRAGMA quick_check").fetchone()[0] == "ok"; t.close()
    except sqlite3.DatabaseError: ok = False
    if not ok:
        log("database damaged, resetting"); stamp = int(time.time())
        for ext in ("", "-wal", "-shm"):
            try: os.replace(DB + ext, f"{DB}.corrupt-{stamp}" if ext == "" else DB + ext + ".x")
            except OSError: pass
        preload(WWW)
    c = db(); c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA synchronous=NORMAL"); c.executescript("""
    CREATE TABLE IF NOT EXISTS books(id INTEGER PRIMARY KEY, title TEXT, file TEXT, pages INT, offset INT);
    CREATE TABLE IF NOT EXISTS pages(book INT, printed INT, text TEXT);
    CREATE TABLE IF NOT EXISTS topics(id INTEGER PRIMARY KEY, book INT, title TEXT, cat TEXT, p1 INT, p2 INT, emerg INT, imp INT, common INT, ord INT);
    CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, topic INT, level INT, kind TEXT, data TEXT, page INT, ecg INT DEFAULT 0, auto INT DEFAULT 1);
    CREATE TABLE IF NOT EXISTS srs(item INT PRIMARY KEY, ef REAL, ivl REAL, due REAL, reps INT);
    CREATE TABLE IF NOT EXISTS log(ts REAL, day TEXT, item INT, topic INT, level INT, kind TEXT, ok INT);
    CREATE TABLE IF NOT EXISTS bm(topic INT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS notes(topic INT PRIMARY KEY, text TEXT);
    CREATE INDEX IF NOT EXISTS i_items ON items(topic, level, kind);""" + RSCHEMA)
    c.commit(); c.close()

# ---------------- PDF processing ----------------
def extract_pages(path):
    if shutil.which("pdftotext"):
        out = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True).stdout.decode("utf-8", "ignore")
        pages = out.split("\f"); return pages[:-1] if pages and not pages[-1].strip() else pages
    from pypdf import PdfReader
    r = PdfReader(path); res = []
    for i, p in enumerate(r.pages):
        STATUS["msg"] = f"reading page {i+1}/{len(r.pages)}"; res.append(p.extract_text() or "")
    return res
def clean(t): return t.replace("\xad", "").replace("\u2010", "-").replace("\u2011", "-")
def detect_offset(pages):
    votes = Counter()
    for i, p in enumerate(pages[:]):
        if i < 15: continue
        L = [l for l in clean(p).split("\n") if l.strip()][:2]
        for l in L:
            m = re.match(r"^\s*(\d{1,4})\s+\D", l) or re.search(r"\D\s(\d{1,4})\s*$", l)
            if m and 1 <= int(m.group(1)) <= i: votes[i + 1 - int(m.group(1))] += 1; break
    return votes.most_common(1)[0][0] if votes else 0
PART_RE = re.compile(r"^\s*PART\s+(\d+)\.\s+(.+?),\s*(\d{1,4})\s*$", re.I)
ENT_RE = re.compile(r"^\s{0,8}(\d{1,2})\.\s+(\S.*?),\s*(\d{1,4})\s*$")
def parse_toc(pages):
    parts, ents = [], []
    for p in pages[:30]:
        for l in clean(p).split("\n"):
            m = PART_RE.match(l)
            if m: parts.append((int(m.group(3)), re.sub(r"\s+", " ", m.group(2)).strip())); continue
            m = ENT_RE.match(l)
            m2 = re.match(r"^\s{0,4}([A-Z][^.]{6,90}?),\s*(\d{1,4})\s*$", l)
            if not m and m2 and not re.match(r"^(Questions|Appendix|Preface|Abbrev|About|Part)", m2.group(1)): ents.append((int(m2.group(2)), re.sub(r"\s+", " ", m2.group(1)).strip())); continue
            if m and not m.group(2).lower().startswith("appendix"): ents.append((int(m.group(3)), re.sub(r"\s+", " ", m.group(2)).strip()))
    seen, out = set(), []
    for pg, t in sorted(ents, key=lambda x: x[0]):
        if t.lower() not in seen: seen.add(t.lower()); out.append((pg, t))
    return sorted(set(parts)), out
CATS = [("aortic diseases|dissection|pulmonary hypertension|pulmonary embol", "Vascular, Pulmonary & Shock"), ("ecg|electrocardiograph", "ECG & Diagnostics"), ("echocardiograph|stress test|catheteriz|chest x", "ECG & Diagnostics"),
        ("coronary|myocardial infarction|acs|angina|stemi", "Coronary Artery Disease"), ("heart failure|cardiomyopath|myocarditis", "Heart Failure & Cardiomyopathy"),
        ("valv|mitral|aortic|tricuspid|pulmonic|endocarditis", "Valvular & Endocarditis"), ("arrhythm|fibrillation|flutter|tachy|brady|pacemaker|syncope|electrophys", "Arrhythmias"),
        ("pericard|tamponade", "Pericardial"), ("congenital", "Congenital"), ("hypertension|dyslipid", "Hypertension & Lipids"),
        ("pulmonary|embol|thrombo|shock|peripheral|aort|carotid|renal artery", "Vascular, Pulmonary & Shock")]
def categorize(title, part):
    t = (title + " " + part).lower()
    for rx, c in CATS:
        if re.search(rx, title.lower()): return c
    for rx, c in CATS:
        if re.search(rx, t): return c
    return "Other Cardiovascular Topics"
EMERG = [("cardiac arrest|cardiogenic shock|shock|tamponade|dissection|aortic diseases|pulmonary embolism|stemi|st-segment elevation|ventricular arrhythm|acute heart failure", 3),
         ("acute coronary|non-st|hypertensive emerg|bradyarrhythm|syncope|endocarditis|atrial fibrillation|tachyarrhythm", 2), ("chest pain|dyspnea|pericarditis|pacemaker", 1)]
COMMON = [("^hypertension$", 1), ("atrial fibrillation", 2), ("dyslipid", 3), ("coronary|non-st|st-segment", 4), ("heart failure", 5), ("chest pain|dyspnea|palpitation", 6),
          ("aortic stenosis", 7), ("peripheral arterial|lower extremity", 8), ("syncope", 9), ("mitral regurg", 10), ("pulmonary embol|deep vein", 11)]
def score(title, table, default):
    for rx, v in table:
        if re.search(rx, title.lower()): return v
    return default

# ---------------- Content generation (extractive, rule-based) ----------------
KW = {1: r"defin|is characterized|caus|risk factor|symptom|present|dyspnea|chest pain|diagnos|treat|therap|common|clinical|indicat",
      2: r"\bECG\b|echo|BNP|troponin|contraindicat|recommend|class I\b|\bmg\b|dose|complication|follow-up|management|differential|emergen|anticoag|should be|monitor",
      3: r"trial|hemodynamic|PCWP|gradient|mechanism|pressure|sensitivity|specificity|mortality|class IIa|guideline|score|invasive|\bPCI\b|CABG|pathophys|\bRR\b|hazard"}
UNIT = r"(?:%|\s?mg(?:/dl|/kg)?|\s?mmHg|\s?ml(?:/min)?|\s?bpm|\s?cm/s|\s?ms\b|\s?mm\b|\s?hours?|\s?h\b|\s?days?|\s?weeks?|\s?months?|\s?years?|\s?pg/ml|\s?mEq/L)"
NUM = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(" + UNIT + ")")
TRIAL = re.compile(r"\b([A-Z]{3,}[A-Z0-9]*(?:-[A-Z0-9]+)+)\b")
ECG_RX = re.compile(r"\bECG\b|QRS|ST[- ]segment|P wave|QT|T wave|PR interval|lead V|bundle branch|axis")
def sentences(text):
    t = re.sub(r"\s*\n\s*", " ", clean(text)); t = re.sub(r"[ \t]+", " ", t); t = re.sub(r"[•▪]", ". ", t)
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", t) if 55 <= len(s.strip()) <= 320 and s.count(" ") > 8 and not re.search(r"https?://|©|doi:", s)]
def perturb(num, unit):
    v = float(num); base = {v * 0.5, v * 2, v + (10 if v >= 20 else 1), max(v - (10 if v >= 20 else 1), 0.5), v * 1.5}
    base.discard(v); fm = lambda x: (str(int(round(x))) if v == int(v) or x > 30 else f"{x:.1f}") + unit
    return list(dict.fromkeys(fm(x) for x in base if fm(x) != num + unit))[:3]
STAGES = [("Presentation", r"present|symptom|history|chest pain|dyspnea|syncope|palpitation|signs?\b|examination"),
          ("Diagnosis", r"\bECG\b|echo|troponin|diagnos|imaging|angiograph|test|biomarker|BNP"),
          ("Management", r"treat|therap|indicat|recommend|anticoag|\bPCI\b|surgery|\bmg\b|drug|ablation|implant")]
EPI = re.compile(r"prevalence|incidence|most common|common cause|affects?\b|occurs in", re.I)
def build_items(c, tid, book, p1, p2, off, title=""):
    rows = c.execute("SELECT printed,text FROM pages WHERE book=? AND printed BETWEEN ? AND ? ORDER BY printed", (book, p1, p2)).fetchall()
    pool = {1: [], 2: [], 3: []}
    epi = None
    for r in rows:
        for s in sentences(r["text"]):
            if not epi and EPI.search(s) and re.search(r"\d", s): epi = (s, r["printed"])
            sc = {l: len(re.findall(KW[l], s, re.I)) for l in KW}
            lv = max(sc, key=lambda l: (sc[l], -l)) if max(sc.values()) else None
            if lv: pool[lv].append((sc[lv], s, r["printed"]))
    n = 0
    if epi: c.execute("INSERT INTO items(topic,level,kind,data,page,ecg) VALUES(?,?,?,?,?,0)", (tid, 1, "epi", json.dumps({"text": epi[0]}), epi[1]))
    for lv, P in pool.items():
        used, stg = set(), []
        for name, rx in STAGES:
            cand = [(len(re.findall(rx, s, re.I)), s, pg) for _, s, pg in P if s not in used and re.search(rx, s, re.I)]
            if cand:
                _, s_, pg_ = max(cand, key=lambda x: x[0]); used.add(s_); stg.append({"stage": name, "text": s_, "page": pg_})
        if len(stg) >= 2:
            c.execute("INSERT INTO items(topic,level,kind,data,page,ecg) VALUES(?,?,?,?,?,0)", (tid, lv, "case", json.dumps({"prompt": f"Case walk-through: a patient with {title}. Before each reveal, say what you would think or do.", "stages": stg}), stg[0]["page"]))
        top = sorted(sorted(P, key=lambda x: -x[0])[:40], key=lambda x: x[2])
        for _, s, pg in top[:10]:
            c.execute("INSERT INTO items(topic,level,kind,data,page,ecg) VALUES(?,?,?,?,?,?)", (tid, lv, "lesson", json.dumps({"text": s}), pg, int(bool(ECG_RX.search(s))))); n += 1
        cards = 0
        for _, s, pg in sorted(top, key=lambda x: -x[0]):
            m = NUM.search(s); tr = TRIAL.search(s)
            if m: ans, q, pre = m.group(1) + m.group(2), s[:m.start()] + "_____" + s[m.end():], m
            elif tr: ans, q, pre = tr.group(1), s.replace(tr.group(1), "_____", 1), None
            else: continue
            ecg = int(bool(ECG_RX.search(s)))
            if cards < 15:
                c.execute("INSERT INTO items(topic,level,kind,data,page,ecg) VALUES(?,?,?,?,?,?)", (tid, lv, "card", json.dumps({"front": q, "back": ans}), pg, ecg)); cards += 1
            if pre and cards <= 7:
                d = perturb(m.group(1), m.group(2))
                if len(d) >= 3:
                    opts = d + [ans]; random.shuffle(opts)
                    c.execute("INSERT INTO items(topic,level,kind,data,page,ecg) VALUES(?,?,?,?,?,?)", (tid, lv, "mcq", json.dumps({"stem": "Complete the statement from the textbook: " + q, "options": opts, "answer": opts.index(ans)}), pg, ecg))
def process(path, title=None):
    try:
        init(); STATUS.update(state="working", msg="extracting text")
        pages = extract_pages(path); off = detect_offset(pages); STATUS["msg"] = "analysing structure"
        parts, ents = parse_toc(pages)
        c = db(); name = title or os.path.splitext(os.path.basename(path))[0].replace("_", " ")
        bid = c.execute("INSERT INTO books(title,file,pages,offset) VALUES(?,?,?,?)", (name, path, len(pages), off)).lastrowid
        for i, p in enumerate(pages): c.execute("INSERT INTO pages VALUES(?,?,?)", (bid, i + 1 - off, clean(p)))
        last = len(pages) - off; n = 0; chap = ""; pcat = ""
        for k, (pg, t) in enumerate(ents):
            end = (ents[k + 1][0] - 1) if k + 1 < len(ents) else last
            if end - pg < 2: chap = t; continue
            gen = re.match(r"(definition|causes?|diagnos|treatment|management|complications|prognosis)", t.lower())
            if gen and chap: t = f"{chap}: {t}"
            part = max([x for x in parts if x[0] <= pg], default=(0, ""))[1]
            tid = c.execute("INSERT INTO topics(book,title,cat,p1,p2,emerg,imp,common,ord) VALUES(?,?,?,?,?,?,?,?,?)",
                            (bid, t, (pcat if gen and pcat else categorize(t, part)), pg, end, score(t, EMERG, 0), 0, score(t, COMMON, 99), k)).lastrowid
            pcat = c.execute("SELECT cat FROM topics WHERE id=?", (tid,)).fetchone()[0]; chap = ""
            STATUS["msg"] = f"building lessons: {t[:40]}"; build_items(c, tid, bid, pg, end, off, t); n += 1; c.commit()
        c.execute("UPDATE topics SET imp = emerg*10 + (100-common)/10 WHERE book=?", (bid,)); c.commit(); c.close()
        STATUS.update(state="done", msg=f"{n} topics extracted from {len(pages)} pages (page offset {off})")
    except Exception as e:
        log("import failed: " + repr(e))
        STATUS.update(state="error", msg="Not enough memory to read this PDF on this device. Process it on a PC with: python server.py --import book.pdf" if isinstance(e, MemoryError) else "Could not process the PDF: " + repr(e)[:150])

# ---------------- API ----------------
def api(m, path, q, body):
    c = db(); g = lambda k, d=None: q.get(k, [d])[0]
    try:
        if path == "/api/status": return STATUS
        if path == "/api/books": return [dict(r) for r in c.execute("SELECT * FROM books")]
        if path == "/api/topics":
            sort = {"book": "ord", "common": "common,ord", "importance": "imp DESC,ord", "emergency": "emerg DESC,ord"}.get(g("sort", "book"), "ord")
            rows = c.execute(f"""SELECT t.*, (SELECT COUNT(*) FROM bm WHERE topic=t.id) bm,
              (SELECT COUNT(*) FROM items WHERE topic=t.id AND kind='card') cards FROM topics t ORDER BY {sort}""").fetchall(); out = []
            for r in rows:
                d = dict(r); d["prog"] = {l: [c.execute("SELECT COUNT(DISTINCT item) FROM log WHERE topic=? AND level=? AND kind='card'", (r["id"], l)).fetchone()[0],
                                              c.execute("SELECT COUNT(*) FROM items WHERE topic=? AND level=? AND kind='card'", (r["id"], l)).fetchone()[0]] for l in (1, 2, 3)}; out.append(d)
            return out
        if path == "/api/topic":
            tid = toint(g("id"), 1, 10**9, "id"); t = c.execute("SELECT t.*,b.title book FROM topics t JOIN books b ON b.id=t.book WHERE t.id=?", (tid,)).fetchone(); need(t, "topic not found")
            its = [dict(r) | {"data": json.loads(r["data"])} for r in c.execute("SELECT * FROM items WHERE topic=? ORDER BY level,page,id", (tid,))]
            n = c.execute("SELECT text FROM notes WHERE topic=?", (tid,)).fetchone()
            return {"topic": dict(t), "items": its, "note": n["text"] if n else "", "bm": bool(c.execute("SELECT 1 FROM bm WHERE topic=?", (tid,)).fetchone())}
        if path == "/api/due":
            lv, tid, ecg = g("level"), g("topic"), g("ecg"); w, a = ["i.kind='card'"], []
            if lv: w.append("i.level=?"); a.append(int(lv))
            if tid: w.append("i.topic=?"); a.append(int(tid))
            if ecg: w.append("i.ecg=1")
            rows = c.execute(f"SELECT i.*,t.title tt FROM items i JOIN topics t ON t.id=i.topic LEFT JOIN srs s ON s.item=i.id WHERE {' AND '.join(w)} AND (s.due IS NULL OR s.due<=?) ORDER BY COALESCE(s.due,0),i.id LIMIT 30", a + [time.time()]).fetchall()
            return [dict(r) | {"data": json.loads(r["data"])} for r in rows]
        if path == "/api/review":
            it = c.execute("SELECT * FROM items WHERE id=? AND kind='card'", (toint(body.get("id"), 1, 10**9, "id"),)).fetchone(); need(it, "card not found"); r = toint(body.get("rating"), 0, 3, "rating")  # 0 again,1 hard,2 good,3 easy
            s = c.execute("SELECT * FROM srs WHERE item=?", (it["id"],)).fetchone(); ef, ivl, reps = (s["ef"], s["ivl"], s["reps"]) if s else (2.5, 0, 0)
            if r == 0: ivl, reps, ef = 0, 0, max(1.3, ef - 0.2)
            else:
                ef = max(1.3, ef + (-0.15, 0, 0.1)[r - 1]); reps += 1
                ivl = {1: 0.5, 2: 1, 3: 3}[r] if reps == 1 else max(1, ivl * (1.2 if r == 1 else ef * (1.3 if r == 3 else 1)))
            due = time.time() + (600 if r == 0 else ivl * 86400)
            c.execute("INSERT OR REPLACE INTO srs VALUES(?,?,?,?,?)", (it["id"], ef, ivl, due, reps))
            c.execute("INSERT INTO log VALUES(?,?,?,?,?,?,?)", (time.time(), time.strftime("%Y-%m-%d"), it["id"], it["topic"], it["level"], "card", int(r > 0))); c.commit(); return {"ok": 1, "next_days": round(ivl, 1)}
        if path == "/api/card":  # manual create / edit / delete
            if body.get("delete"):
                i = toint(body.get("id"), 1, 10**9, "id"); r = c.execute("DELETE FROM items WHERE id=? AND auto=0", (i,)).rowcount
                if r: c.execute("DELETE FROM srs WHERE item=?", (i,))
                c.commit(); return {"ok": 1, "deleted": r}
            front, back = str(body.get("front", "")).strip(), str(body.get("back", "")).strip()
            need(front and back and len(front) <= 2000 and len(back) <= 2000, "front and back are required (max 2000 characters)")
            lv = toint(body.get("level"), 1, 3, "level"); data = json.dumps({"front": front, "back": back})
            if body.get("id"):
                c.execute("UPDATE items SET data=?,level=? WHERE id=? AND kind='card'", (data, lv, toint(body["id"], 1, 10**9, "id"))); c.commit(); return {"ok": 1}
            tid = toint(body.get("topic"), 1, 10**9, "topic"); need(c.execute("SELECT 1 FROM topics WHERE id=?", (tid,)).fetchone(), "topic not found")
            if c.execute("SELECT 1 FROM items WHERE topic=? AND level=? AND kind='card' AND data=?", (tid, lv, data)).fetchone(): return {"ok": 1, "duplicate": True}
            pg = body.get("page"); pg = int(pg) if isinstance(pg, int) or (isinstance(pg, str) and pg.isdigit()) else None
            c.execute("INSERT INTO items(topic,level,kind,data,page,ecg,auto) VALUES(?,?,?,?,?,?,0)", (tid, lv, "card", data, pg, int(bool(ECG_RX.search(front + back))))); c.commit(); return {"ok": 1}
        if path == "/api/exam":
            lv = toint(g("level", 1), 1, 3, "level"); rows = c.execute("SELECT i.*,t.title tt FROM items i JOIN topics t ON t.id=i.topic WHERE kind='mcq' AND level=? ORDER BY RANDOM() LIMIT ?", (lv, toint(g("n", 10), 1, 50, "n"))).fetchall()
            return [dict(r) | {"data": json.loads(r["data"])} for r in rows]
        if path == "/api/answer":
            it = c.execute("SELECT * FROM items WHERE id=? AND kind='mcq'", (toint(body.get("id"), 1, 10**9, "id"),)).fetchone(); need(it, "question not found")
            c.execute("INSERT INTO log VALUES(?,?,?,?,?,?,?)", (time.time(), time.strftime("%Y-%m-%d"), it["id"], it["topic"], it["level"], "mcq", int(bool(body.get("ok"))))); c.commit(); return {"ok": 1}
        if path == "/api/search":
            term = g("q", "").strip(); need(2 <= len(term) <= 100, "query must be 2-100 characters"); rows = c.execute("SELECT printed,text FROM pages WHERE text LIKE ? LIMIT 40", (f"%{term}%",)).fetchall(); res = []
            if not rows and not c.execute("SELECT 1 FROM pages LIMIT 1").fetchone():
                rows = [{"printed": r["page"], "text": " ".join(str(v) for v in json.loads(r["data"]).values() if isinstance(v, str))} for r in c.execute("SELECT page,data FROM items WHERE data LIKE ? AND kind IN ('lesson','card','epi') LIMIT 40", (f"%{term}%",))]
            for r in rows:
                i = r["text"].lower().find(term.lower()); sn = re.sub(r"\s+", " ", r["text"][max(0, i - 80):i + 160])
                tp = c.execute("SELECT id,title FROM topics WHERE ? BETWEEN p1 AND p2 ORDER BY p1 DESC LIMIT 1", (r["printed"],)).fetchone()
                res.append({"page": r["printed"], "snippet": sn, "topic": dict(tp) if tp else None})
            return res
        if path == "/api/bookmark":
            tid = toint(body.get("topic"), 1, 10**9, "topic"); need(c.execute("SELECT 1 FROM topics WHERE id=?", (tid,)).fetchone(), "topic not found")
            if c.execute("SELECT 1 FROM bm WHERE topic=?", (tid,)).fetchone(): c.execute("DELETE FROM bm WHERE topic=?", (tid,))
            else: c.execute("INSERT INTO bm VALUES(?)", (tid,))
            c.commit(); return {"ok": 1}
        if path == "/api/note":
            tid = toint(body.get("topic"), 1, 10**9, "topic"); txt = str(body.get("text", "")); need(len(txt) <= 20000, "note too long")
            c.execute("INSERT OR REPLACE INTO notes VALUES(?,?)", (tid, txt)); c.commit(); return {"ok": 1}
        if path == "/api/backup":
            return {"app": "SmartCardio", "v": 1, "time": time.time(), "srs": [dict(r) for r in c.execute("SELECT * FROM srs")], "log": [dict(r) for r in c.execute("SELECT * FROM log")],
                    "bm": [r[0] for r in c.execute("SELECT topic FROM bm")], "notes": [dict(r) for r in c.execute("SELECT * FROM notes")],
                    "manual": [dict(r) for r in c.execute("SELECT id,topic,level,data,page,ecg FROM items WHERE auto=0")]}
        if path == "/api/restore":
            need(body.get("app") == "SmartCardio" and body.get("v") == 1, "this is not a SmartCardio backup")
            idmap, man = {}, body.get("manual", [])
            for m in man:  # re-create the user's own cards and remember their new ids
                ex = c.execute("SELECT id FROM items WHERE topic=? AND level=? AND kind='card' AND data=?", (m["topic"], m["level"], m["data"])).fetchone()
                idmap[m["id"]] = ex["id"] if ex else c.execute("INSERT INTO items(topic,level,kind,data,page,ecg,auto) VALUES(?,?,?,?,?,?,0)", (m["topic"], m["level"], "card", m["data"], m.get("page"), m.get("ecg", 0))).lastrowid
            valid = {r[0] for r in c.execute("SELECT id FROM items")}; old = set(idmap)
            fix = lambda i: idmap.get(i) if i in old else (i if i in valid else None)
            n = 0
            for x in body.get("srs", []):
                i = fix(x["item"])
                if i: c.execute("INSERT OR REPLACE INTO srs VALUES(?,?,?,?,?)", (i, x["ef"], x["ivl"], x["due"], x["reps"])); n += 1
            have = {(r[0], r[1]) for r in c.execute("SELECT ts,item FROM log")}
            for l in body.get("log", []):
                i = fix(l["item"])
                if i and (l["ts"], i) not in have: c.execute("INSERT INTO log VALUES(?,?,?,?,?,?,?)", (l["ts"], l["day"], i, l["topic"], l["level"], l["kind"], l["ok"]))
            for t in body.get("bm", []): c.execute("INSERT OR IGNORE INTO bm VALUES(?)", (t,))
            for nt in body.get("notes", []): c.execute("INSERT OR REPLACE INTO notes VALUES(?,?)", (nt["topic"], nt["text"]))
            c.commit(); return {"ok": 1, "cards_restored": n}
        if path == "/api/stats":
            days = [dict(r) for r in c.execute("SELECT day, SUM(kind='card') cards, SUM(kind='mcq') mcqs, ROUND(100.0*SUM(ok)/COUNT(*)) acc FROM log GROUP BY day ORDER BY day DESC LIMIT 14")]
            lv = {r["level"]: dict(r) for r in c.execute("SELECT level, COUNT(*) n, ROUND(100.0*SUM(ok)/COUNT(*)) acc, SUM(kind='mcq') mcq, SUM(CASE WHEN kind='mcq' THEN ok END) mcq_ok FROM log GROUP BY level")}
            tot = {r[0]: r[1] for r in c.execute("SELECT level, COUNT(*) FROM items WHERE kind='card' GROUP BY level")}
            due = c.execute("SELECT COUNT(*) FROM items i LEFT JOIN srs s ON s.item=i.id WHERE kind='card' AND (s.due IS NULL OR s.due<=?)", (time.time(),)).fetchone()[0]
            rec = {}
            for l in (1, 2):  # soft recommendation, never blocks access
                s = lv.get(l); rec[l + 1] = bool(s and (s["mcq"] or 0) >= 20 and 100.0 * (s["mcq_ok"] or 0) / s["mcq"] >= 80)
            return {"days": days, "levels": lv, "cards_total": tot, "due": due, "topics": c.execute("SELECT COUNT(*) FROM topics").fetchone()[0], "unlock": rec,
                    "bookmarks": [dict(r) for r in c.execute("SELECT t.id,t.title FROM bm JOIN topics t ON t.id=bm.topic")], "notes": [dict(r) for r in c.execute("SELECT t.id,t.title,n.text FROM notes n JOIN topics t ON t.id=n.topic WHERE n.text!=''")]}
        if path.startswith("/api/r/"): return reader_api(c, path, g, body)
        return {"error": "not found"}
    finally: c.close()


# ================= Textbook reader: full text of the user's own PDF, built on the device =================
import difflib, zlib, struct
RSCHEMA = """
CREATE TABLE IF NOT EXISTS rbooks(id INTEGER PRIMARY KEY, title TEXT, file TEXT, pdf_pages INT, offset INT, status TEXT, next_page INT, msg TEXT, nblocks INT, started REAL, finished REAL, report TEXT);
CREATE TABLE IF NOT EXISTS rtoc(id INTEGER PRIMARY KEY, rbook INT, level INT, kind TEXT, title TEXT, page INT, ord INT, parent INT, anchor INT, chapter INT);
CREATE TABLE IF NOT EXISTS rblocks(id INTEGER PRIMARY KEY, rbook INT, page INT, seq INT, kind TEXT, html TEXT, plain TEXT, meta TEXT, chapter INT, anchor INT);
CREATE TABLE IF NOT EXISTS rstate(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS rprog(chapter INT PRIMARY KEY, frac REAL, done INT, ts REAL);
CREATE TABLE IF NOT EXISTS rbm(id INTEGER PRIMARY KEY, block INT UNIQUE, chapter INT, page INT, label TEXT, ts REAL);
CREATE INDEX IF NOT EXISTS i_rb ON rblocks(rbook, chapter, seq);
CREATE INDEX IF NOT EXISTS i_rbp ON rblocks(rbook, page);
"""
# ---------- low-level: fragments -> lines ----------
def frags_of(page, imgs=None):
    out = []
    def v(text, cm, tm, fd, fs):
        if not text.strip(): return
        sz = fs * ((tm[0] ** 2 + tm[1] ** 2) ** .5) * ((cm[0] ** 2 + cm[1] ** 2) ** .5)
        if sz < 3: return                      # hidden anchor text
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]; y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        fn = str((fd or {}).get("/BaseFont", "")).split("+")[-1]
        out.append((x, y, round(sz, 1), ("Bold" in fn or "Black" in fn), ("Italic" in fn or "Oblique" in fn), text))
    def ob(op, args, cm, tm):
        if imgs is not None and op == b"Do" and args:
            imgs.append((str(args[0]), cm[4], cm[5], cm[0], cm[3]))
    page.extract_text(visitor_text=v, visitor_operand_before=ob)
    return out
def build_lines(fr, H, top=48, bottom=42):
    items, margin = [], []
    for x, y, sz, b, i, tx in fr:
        if y > H - top or y < bottom: margin.append((x, y, sz, tx)); continue
        items.append((x, y, sz, b, i, tx.replace("\n", " ").replace("\xa0", " ")))
    items.sort(key=lambda f: (-f[1], f[0])); groups = []
    for f in items:
        if groups and groups[-1][-1][1] - f[1] <= max(1.6, .4 * f[2]): groups[-1].append(f)
        else: groups.append([f])
    lines = []
    for g in groups:
        g.sort(key=lambda f: f[0]); base = max(g, key=lambda f: len(f[5].strip()))[1]; mx = max(f[2] for f in g); segs = []
        for x, y, sz, b, i, t in g:
            fl = "sup" if (sz <= .85 * mx and y - base > 1.0) else "sub" if (sz <= .85 * mx and base - y > 1.2) else ""
            segs.append((t, b, i, fl))
        lines.append({"y": base, "x0": g[0][0], "sz": mx, "segs": segs, "fr": [(f[0], f[2], f[5]) for f in g]})
    return lines, margin
def ltext(L): return re.sub(r"\s+", " ", "".join(s[0] for s in L["segs"])).strip()
def bold_frac(L):
    n = sum(len(s[0].strip()) for s in L["segs"]) or 1
    return sum(len(s[0].strip()) for s in L["segs"] if s[1]) / n
# ---------- table of contents -> tree ----------
TOC_LINE = re.compile(r"^(.*\S),\s*(\d{1,4})$")
# ---------- TOC tree (fixed wrapping) ----------
def parse_toc_tree(rd):
    rows = []; carry = None; tocpages = []
    START = re.compile(r"^(\d{1,2}\.\s|[IVX]{1,6}\.\s|PART\s|Questions|Appendix)")
    for pi in range(3, 32):
        pg = rd.pages[pi]; H = float(pg.mediabox.height); lines, _ = build_lines(frags_of(pg), H)
        page_rows = []
        for L in lines:
            t = ltext(L)
            if not t or t.lower() == "contents": continue
            if carry and not START.match(t): t = carry[1] + " " + t; x0 = carry[0]
            else: x0 = L["x0"]
            carry = None
            m = TOC_LINE.match(t)
            if m: page_rows.append((x0, m.group(1).strip(), int(m.group(2))))
            else: carry = (x0, t)
        if len(page_rows) >= 6: rows += page_rows; tocpages.append(pi)
        elif tocpages: break
    return rows, tocpages
def toc_entries(rows):
    ents = []
    for x0, t, pg in rows:
        t = re.sub(r"([,;:])(?=[A-Za-z])", r"\1 ", re.sub(r"(?<=[A-Za-z])- (?=[A-Z])", "-", t))
        if re.match(r"^PART\s+\d+\.", t): lvl, kind, title = 0, "part", re.sub(r"^PART\s+\d+\.\s*", "", t)
        elif re.match(r"^\d{1,2}\.\s", t): lvl, kind, title = (1, "chapter", t) if x0 < 63 else (2, "section", t)
        elif re.match(r"^[IVX]{1,6}\.\s", t): lvl, kind, title = 3, "sub", t
        elif t.startswith("Questions and answers"): lvl, kind, title = 2, "qa", t
        elif t.startswith("Appendix"): lvl, kind, title = 2, "appendix", t
        elif x0 < 63 and t.lower().startswith("index"): lvl, kind, title = 1, "back", t
        else: lvl, kind, title = 2, "section", t
        ents.append({"level": lvl, "kind": kind, "title": title, "page": pg})
    return ents
# ---------- page -> blocks ----------
OK_SIZES = (7.5, 8.0, 8.5, 9.5, 10.0)
CHAPTER_KEYS = set()
def std(sz): return sz >= 12 or any(abs(sz - a) <= .12 for a in OK_SIZES)
ROM = re.compile(r"^[IVX]{1,6}\.\s"); ARA = re.compile(r"^\d{1,2}\.\s"); LET = re.compile(r"^[A-Z]\.\s")
CAPT = re.compile(r"^(Table|Figure|Box)\s*\d+(\.\d+)?"); SENT_END = re.compile(r"[.!?:;)\]\u201d\"]\s*$")
def esc(t): return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
def inline(segs, plain=False):
    out = []
    for sg in segs:
        t, b, i = sg[0], sg[1], sg[2]; fl = sg[3] if len(sg) > 3 else ""
        if not t: continue
        if out and out[-1][1:] == [b, i, fl]: out[-1][0] += t
        else: out.append([t, b, i, fl])
    h = ""
    for t, b, i, fl in out:
        e = esc(t)
        if not plain and t.strip():
            if b and i: e = "<b><i>" + e + "</i></b>"
            elif b: e = "<b>" + e + "</b>"
            elif i: e = "<i>" + e + "</i>"
            if fl: e = "<%s>%s</%s>" % (fl, e, fl)
        h += e
    return re.sub(r"[ ]{2,}", " ", h).strip()
def strip_tags(h): return re.sub(r"<[^>]+>", "", h).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
def outline_txt(L):
    cs = [c["t"].strip() for c in cells_of(L)]; txt = re.sub(r"\s+", " ", " ".join(cs)).strip(); m = re.match(r"^(.*[^\d\s])\s*(\d{1,4})$", txt)
    return esc(m.group(1) + "  \u00b7\u00b7\u00b7  " + m.group(2)) if m else esc(txt)
def cells_of(L, colx=None, k=.44):
    fr = sorted(L["fr"], key=lambda f: f[0]); cells = []
    for x, sz, t in fr:
        newcol = bool(colx) and any(abs(x - c) <= 3.5 for c in colx)
        if cells and not newcol and x - cells[-1]["end"] <= 6.5: cells[-1]["t"] += t; cells[-1]["end"] = x + len(t) * sz * k
        else: cells.append({"x": x, "t": t, "end": x + len(t) * sz * k})
    return cells
def page_blocks(fr, H, outline=False, each_line=False):
    lines, margin = build_lines(fr, H)
    blocks, graphic = [], 0
    def add(kind, segs=None, html=None, meta=None, x0=0, **kw):
        h = html if html is not None else inline(segs)
        if not strip_tags(h).strip() and kind not in ("fig", "table"): return None
        b = {"kind": kind, "html": h, "plain": strip_tags(h), "meta": meta, "x0": x0}; b.update(kw); blocks.append(b); return b
    if not lines: return blocks, margin, graphic
    if each_line:
        for L in lines: add("li", segs=L["segs"], x0=L["x0"])
        return blocks, margin, graphic
    big = [L for L in lines if L["sz"] >= 12 and L["y"] > H * .62]
    tl = [re.sub(r"\s+", " ", " ".join(c["t"].strip() for c in cells_of(L))).strip() for L in big]; joined = " ".join(tl); jn = _nk(joined)
    if big and (re.match(r"^part\s*\d", joined, re.I) or any(k and k[:18] in jn for k in CHAPTER_KEYS)):       # chapter / part opener page
        ni = next((k for k, x in enumerate(tl) if re.match(r"^\d{1,2}\s+\S", x)), None)
        if ni is None: ni = 0 if not re.match(r"^part\s*\d", tl[0], re.I) else len(tl)
        if ni > 0: add("part", html=esc(" ".join(tl[:ni])))
        if ni < len(tl):
            ch = " ".join(tl[ni:]); m = re.match(r"^(\d{1,2})\s+(.*)$", ch); add("h1", html=esc((m.group(1) + ". " + m.group(2)) if m else ch))
        note = []
        for L in lines:
            if L["sz"] >= 12: continue
            if L["y"] < 110 and L["sz"] <= 7.6: note.append(ltext(L))
            else:
                cs = [c["t"].strip() for c in cells_of(L)]; txt = re.sub(r"\s+", " ", " ".join(cs[:-1] if len(cs) > 1 and cs[-1].isdigit() else cs)).strip()
                add("outline", html=outline_txt(L), x0=L["x0"], bold=bold_frac(L) > .6)
        if note: add("note", html=esc(" ".join(note)))
        return blocks, margin, graphic
    body = [L for L in lines if std(L["sz"])]
    gaps = sorted(a["y"] - b["y"] for a, b in zip(body, body[1:]) if 6 < a["y"] - b["y"] < 16)
    lead = gaps[len(gaps) // 2] if gaps else 10.4
    left = min([L["x0"] for L in body if len(ltext(L)) > 40] or [54])
    cur = None; prev = None; mode = None; table = None; capblk = None; outline_mode = outline
    def close():
        nonlocal cur, table
        if cur: add(cur["kind"], segs=cur["segs"], x0=cur["x0"], cont=cur.get("cont", False), small=cur.get("small", False)); cur = None
        if table:
            Ls = table.get("lines", []); starts = Counter()
            for L_ in Ls:
                pe = None
                for x_, sz_, t_ in sorted(L_["fr"], key=lambda f: f[0]):
                    if pe is None or x_ - pe > 10: starts[round(x_ / 3)] += 1
                    pe = x_ + len(t_) * sz_ * .44
            colx = [k_ * 3 for k_, v_ in starts.items() if v_ >= 2]
            table["rows"] = [[{"x": c["x"], "t": c["t"], "b": 1 if bold_frac(L_) > .9 else 0, "i": 0} for c in cells_of(L_, colx)] for L_ in Ls]
            rows = table["rows"]
            if rows:
                xs = sorted({round(c["x"]) for r in rows for c in r})
                cols = []
                for x in xs:
                    if cols and x - cols[-1] <= 8: continue
                    cols.append(x)
                def ci(x): return max([k for k, c in enumerate(cols) if c <= x + 8] or [0])
                out = []
                for r in rows:
                    rr = {}
                    for c in r: rr[ci(c["x"])] = (rr.get(ci(c["x"]), "") + " " + inline([(c["t"], c["b"], c["i"])])).strip()
                    out.append({"c": rr, "ind": max(0, round((r[0]["x"] - cols[0]) / 7.5))})
                multi = len(cols) >= 2 and sum(1 for r in out if len(r["c"]) >= 2) >= 2
                add("table", html="", meta={"cols": len(cols) if multi else 1, "rows": out if multi else [{"c": {0: v["c"][min(v["c"])]}, "ind": v["ind"]} if len(v["c"]) == 1 else {"c": {0: " ".join(v["c"][k] for k in sorted(v["c"]))}, "ind": v["ind"]} for v in out]}, plain=" ".join(" ".join(strip_tags(str(x)) for x in r["c"].values()) for r in out))
            table = None
    for L in lines:
        sz = L["sz"]; t = ltext(L)
        if not t: continue
        if sz >= 12:
            if L["y"] > H * .7: close(); add("h1", html=esc(t)); prev = L
            else: graphic += 1
            continue
        if not std(sz) and not (table is not None and 5.5 <= sz <= 9.2): graphic += 1; continue
        bf = bold_frac(L); first_bold = L["segs"][0][1]
        if outline_mode:
            up = sum(1 for ch in t if ch.isupper()) / max(1, sum(1 for ch in t if ch.isalpha()))
            if bf >= .9 and sz >= 9.4 and up > .8: outline_mode = False
            else:
                cs = [c["t"].strip() for c in cells_of(L)]; txt = re.sub(r"\s+", " ", " ".join(cs[:-1] if len(cs) > 1 and cs[-1].isdigit() else cs)).strip()
                add("outline", html=outline_txt(L), x0=L["x0"], bold=bf > .6); continue
        if CAPT.match(t) and first_bold and sz <= 8.0:           # table / figure caption
            if capblk: add("cap" if capblk["type"] == "table" else "fig", segs=capblk["segs"], meta={"type": capblk["type"], "y0": capblk["y0"]}); capblk = None
            close(); capblk = {"type": CAPT.match(t).group(1).lower(), "segs": list(L["segs"]), "y": L["y"], "y0": L["y"]}; mode = "cap"; prev = L; continue
        if mode == "cap":
            if L["y"] >= capblk["y"] - 1.6 * lead and sz <= 8.0 and not (bf > .9 and len(t) < 60 and capblk["type"] == "table"): capblk["segs"].append((" ", 0, 0)); capblk["segs"] += L["segs"]; capblk["y"] = L["y"]; prev = L; continue
            add("cap" if capblk["type"] == "table" else "fig", segs=capblk["segs"], meta={"type": capblk["type"], "y0": capblk["y0"]})
            mode = "table" if capblk["type"] == "table" else None; table = {"rows": [], "lines": []} if mode == "table" else None; capblk = None
        if mode == "table":
            ends = (sz >= 8.4 and bf < .5 and L["x0"] <= left + 3 and prev is not None and prev["y"] - L["y"] > 1.5 * lead) or (bf > .9 and sz >= 9.4) or (len(t) > 100 and t.endswith(".") and L["x0"] <= left + 3 and len(L["fr"]) <= 2 and bool(table["lines"]))
            if not ends:
                table["lines"].append(L); prev = L; continue
            close(); mode = None
        # headings
        if bf >= .9 and len(t) <= 160 and sz >= 8.4:
            up = sum(1 for ch in t if ch.isupper()) / max(1, sum(1 for ch in t if ch.isalpha()))
            kind = "h2" if (sz >= 9.4 and up > .8) else "h4" if ROM.match(t) else "h3" if (ARA.match(t) or sz >= 9.4) else "h5" if (LET.match(t) or sz >= 8.4) else None
            if kind:
                if cur and cur["kind"] == kind and cur.get("head") and prev is not None and prev["y"] - L["y"] <= 1.4 * lead and not (ARA.match(t) or ROM.match(t) or LET.match(t)): cur["segs"].append((" ", 0, 0)); cur["segs"] += [(q[0], 0, 0) for q in L["segs"]]; prev = L; continue
                close(); cur = {"kind": kind, "segs": [(q[0], 0, 0) for q in L["segs"]], "x0": L["x0"], "head": True}; prev = L; continue
        bullet = t[:1] in "\u2022\u25aa\u25e6" 
        gap = (prev["y"] - L["y"]) if prev is not None else 0
        newp = cur is None or cur.get("head") or bullet or gap > 1.5 * lead or (L["x0"] > prev["x0"] + 4 and SENT_END.search(ltext(prev) or "")) or (cur["kind"] == "li" and L["x0"] <= left + 2 and not bullet and SENT_END.search(ltext(prev) or ""))
        if newp:
            close(); segs = [tuple(q) for q in L["segs"]]
            if bullet: segs[0] = (segs[0][0].lstrip("\u2022\u25aa\u25e6 "), segs[0][1], segs[0][2], segs[0][3] if len(segs[0]) > 3 else "")
            cur = {"kind": "li" if bullet else "p", "segs": segs, "x0": L["x0"], "small": sz < 8.2, "cont": (prev is None and L["x0"] <= left + 2 and not bullet)}
        else: cur["segs"].append((" ", 0, 0)); cur["segs"] += L["segs"]
        prev = L
    close()
    if mode == "cap" and capblk: add("cap" if capblk["type"] == "table" else "fig", segs=capblk["segs"], meta={"type": capblk["type"], "y0": capblk["y0"]})
    return blocks, margin, graphic

def page_images(pg):
    try:
        xo = pg["/Resources"]["/XObject"].get_object(); out = {}
        for k, v in xo.items():
            o = v.get_object()
            if o.get("/Subtype") == "/Image": out[str(k)] = (int(o.get("/Width", 0)), int(o.get("/Height", 0)))
        return out
    except Exception: return {}
def detect_pdf_offset(rd):
    votes = Counter(); n = len(rd.pages)
    for pi in range(40, n - 10, max(1, (n - 50) // 28)):
        pg = rd.pages[pi]; _, margin = build_lines(frags_of(pg), float(pg.mediabox.height))
        for x, y, sz, tx in margin:
            t = tx.strip(); m = re.match(r"^(\d{1,4})\b", t) or re.search(r"\b(\d{1,4})$", t)
            if m and 1 <= int(m.group(1)) <= pi + 1: votes[pi + 1 - int(m.group(1))] += 1; break
    return votes.most_common(1)[0][0] if votes else 0
HEAD_KINDS = {"part": ("part",), "chapter": ("h1",), "section": ("h3", "h2", "h4", "h5"), "sub": ("h4", "h3", "h5", "h2"), "qa": ("h2", "h3", "h5", "h4"),
              "appendix": ("h3", "h5", "h2", "h4"), "back": ("h1", "h2", "h3", "h4", "h5", "li", "p")}
def _nk(t): return re.sub(r"[^a-z0-9]+", "", re.sub(r"^(part\s+\d+\.?\s*|\d{1,2}\.\s*|[ivx]{1,6}\.\s*|[a-z]\.\s*)", "", re.sub(r"\([^)]*\)", "", t.strip().lower())))
def link_toc(c, bid):
    ents = [dict(r) for r in c.execute("SELECT * FROM rtoc WHERE rbook=? AND ord>=0 ORDER BY ord", (bid,))]
    bl = c.execute("SELECT id,page,kind,plain FROM rblocks WHERE rbook=? ORDER BY seq", (bid,)).fetchall()
    ptr, found, approx, missing = 0, {}, 0, []
    for e in ents:
        key = _nk(e["title"]); kinds = HEAD_KINDS.get(e["kind"], HEAD_KINDS["section"]); hit = None
        for k in range(ptr, len(bl)):
            b = bl[k]
            if b["page"] > e["page"] + 6: break
            if b["page"] < e["page"] - 1 or b["kind"] not in kinds: continue
            bk = _nk(b["plain"][:len(e["title"]) + 25])
            if key and (bk.startswith(key[:30]) or difflib.SequenceMatcher(None, key, bk[:len(key) + 6]).ratio() >= .85): hit = k; break
        if hit is None:
            approx += 1; missing.append(e["title"][:60])
            for k in range(ptr, len(bl)):
                if bl[k]["page"] >= e["page"]: hit = k; break
        if hit is not None: found[e["id"]] = hit; ptr = hit
    starts = []
    for e in ents:
        if e["level"] == 1 and e["id"] in found:
            s = found[e["id"]]
            if s > 0 and bl[s - 1]["kind"] == "part": s -= 1
            starts.append((s, e["id"]))
    starts.sort()
    if bl and (not starts or starts[0][0] > 0):
        fid = c.execute("INSERT INTO rtoc(rbook,level,kind,title,page,ord,parent) VALUES(?,?,?,?,?,?,0)", (bid, 1, "front", "Front matter", bl[0]["page"], -1)).lastrowid; starts.insert(0, (0, fid))
    owner = {}
    for n_, (s, cid) in enumerate(starts):
        e_ = starts[n_ + 1][0] if n_ + 1 < len(starts) else len(bl)
        if e_ > s:
            c.execute("UPDATE rblocks SET chapter=? WHERE id>=? AND id<=?", (cid, bl[s]["id"], bl[e_ - 1]["id"]))
            for k in range(s, e_): owner[k] = cid
    for e in ents:
        k = found.get(e["id"])
        if k is None: continue
        c.execute("UPDATE rtoc SET anchor=?, chapter=? WHERE id=?", (bl[k]["id"], owner.get(k, 0), e["id"]))
        c.execute("UPDATE rblocks SET anchor=? WHERE id=?", (e["id"], bl[k]["id"]))
    return {"entries": len(ents), "approx": approx, "approx_titles": missing[:25], "blocks": len(bl)}
def ingest(path):
    try:
        from pypdf import PdfReader
        STATUS.update(state="working", kind="reader", msg="Opening the PDF...", pct=0)
        c = db(); row = c.execute("SELECT * FROM rbooks WHERE file=? ORDER BY id DESC", (path,)).fetchone()
        if row and row["status"] == "done": STATUS.update(state="done", msg="This book is already in the reader.", pct=100); return
        rd = PdfReader(open(path, "rb")); n = len(rd.pages)
        if row: bid, start, off = row["id"], row["next_page"], row["offset"]; tocpages = [int(x) for x in json.loads(row["report"] or "{}").get("tocpages", [])]
        else:
            STATUS["msg"] = "Reading the table of contents..."; off = detect_pdf_offset(rd); rows, tocpages = parse_toc_tree(rd); ents = toc_entries(rows)
            md = rd.metadata; title = (md.title if md and md.title else None) or os.path.splitext(os.path.basename(path))[0].replace("_", " ")
            bid = c.execute("INSERT INTO rbooks(title,file,pdf_pages,offset,status,next_page,started,report) VALUES(?,?,?,?,?,?,?,?)", (title, path, n, off, "ingesting", 0, time.time(), json.dumps({"tocpages": tocpages}))).lastrowid
            stack = []
            for k, e in enumerate(ents):
                while stack and stack[-1][0] >= e["level"]: stack.pop()
                tid = c.execute("INSERT INTO rtoc(rbook,level,kind,title,page,ord,parent) VALUES(?,?,?,?,?,?,?)", (bid, e["level"], e["kind"], e["title"], e["page"], k, stack[-1][1] if stack else 0)).lastrowid; stack.append((e["level"], tid))
            c.commit(); start = 0
        CHAPTER_KEYS.clear(); CHAPTER_KEYS.update(_nk(r[0]) for r in c.execute("SELECT title FROM rtoc WHERE rbook=? AND kind='chapter'", (bid,)))
        idx = c.execute("SELECT MIN(page) FROM rtoc WHERE rbook=? AND kind='back' AND lower(title) LIKE 'index%'", (bid,)).fetchone()[0] or 10 ** 9
        last = c.execute("SELECT id,kind,html,plain FROM rblocks WHERE rbook=? ORDER BY seq DESC LIMIT 1", (bid,)).fetchone()
        lastp = {"id": last["id"], "html": last["html"], "plain": last["plain"]} if last and last["kind"] == "p" and not SENT_END.search(last["plain"]) else None
        seq = c.execute("SELECT COALESCE(MAX(seq),0) FROM rblocks WHERE rbook=?", (bid,)).fetchone()[0]; opener_prev = False
        for pi in range(start, n):
            printed = pi + 1 - off
            if pi in tocpages: continue
            pg = rd.pages[pi]; H = float(pg.mediabox.height); imgs = []; fr = frags_of(pg, imgs)
            if printed >= idx:
                W = float(pg.mediabox.width); blocks = page_blocks([f for f in fr if f[0] < W / 2], H, each_line=True)[0] + page_blocks([f for f in fr if f[0] >= W / 2], H, each_line=True)[0]
            else: blocks = page_blocks(fr, H, outline=opener_prev)[0]
            opener_prev = any(b["kind"] == "h1" for b in blocks) and any(b["kind"] == "outline" for b in blocks)
            dims = page_images(pg) if imgs else {}; used = set()
            for b in blocks:                                           # attach drawn images to the figure caption just below them
                if b["kind"] == "fig":
                    best = None
                    for im in imgs:
                        if im[0] in dims and im[0] not in used and im[2] >= b["meta"]["y0"] - 4 and (best is None or im[2] < best[2]): best = im
                    if best: used.add(best[0]); b["meta"]["imgs"] = [{"n": best[0], "w": dims[best[0]][0], "h": dims[best[0]][1]}]
                    b["meta"]["pdf"] = pi
            if lastp and blocks and blocks[0]["kind"] == "p" and blocks[0].get("cont"):   # paragraph continued from the previous page
                b0 = blocks.pop(0); lastp["html"] = (lastp["html"] + " " + b0["html"]).strip(); lastp["plain"] = (lastp["plain"] + " " + b0["plain"]).strip()
                c.execute("UPDATE rblocks SET html=?, plain=? WHERE id=?", (lastp["html"], lastp["plain"], lastp["id"]))
            lastp = None
            for b in blocks:
                seq += 1; meta = b["meta"] if b["meta"] is not None else ({"x0": round(b["x0"]), "bold": b.get("bold", False)} if b["kind"] in ("outline", "li") else None)
                bid_ = c.execute("INSERT INTO rblocks(rbook,page,seq,kind,html,plain,meta) VALUES(?,?,?,?,?,?,?)", (bid, printed, seq, b["kind"], b["html"], b["plain"], json.dumps(meta) if meta is not None else None)).lastrowid
                lastp = {"id": bid_, "html": b["html"], "plain": b["plain"]} if (b is blocks[-1] and b["kind"] == "p" and not SENT_END.search(b["plain"])) else None
            if pi % 10 == 0:
                c.execute("UPDATE rbooks SET next_page=? WHERE id=?", (pi + 1, bid)); c.commit(); STATUS.update(msg=f"Reading the book: page {pi + 1} of {n}", pct=int(100 * pi / n))
        STATUS.update(msg="Linking chapters and sections...", pct=99); rep_ = link_toc(c, bid); rep_["hyphens_fixed"] = fix_hyphens(c, bid)
        c.execute("UPDATE rbooks SET status='done', next_page=?, finished=?, nblocks=?, report=? WHERE id=?", (n, time.time(), rep_["blocks"], json.dumps({"tocpages": tocpages, **rep_}), bid)); c.commit(); c.close()
        STATUS.update(state="done", msg=f"Textbook ready: {rep_['blocks']} blocks from {n} PDF pages", pct=100)
    except Exception as e:
        import traceback; log("reader ingest failed: " + traceback.format_exc()[-800:])
        STATUS.update(state="error", msg="Could not read the whole book: " + repr(e)[:150] + " (it will resume next time)")
STOPB = {"or", "and", "to", "versus", "vs", "nor", "but", "than", "for"}
def fix_hyphens(c, bid):
    pat = re.compile(r"([A-Za-z]{2,})- ([a-z]{2,})"); whole, comp = Counter(), Counter()
    rows = c.execute("SELECT id,html FROM rblocks WHERE rbook=? AND html LIKE '%- %' AND kind!='table'", (bid,)).fetchall()
    for r in c.execute("SELECT plain FROM rblocks WHERE rbook=? AND kind IN ('p','li','h3','h4','h5','cap','fig')", (bid,)):
        t = r[0]
        for w in re.findall(r"[A-Za-z]{2,}", pat.sub(" ", t)): whole[w.lower()] += 1
        for a, b in re.findall(r"([A-Za-z]{2,})-([a-z]{2,})", t): comp[(a.lower(), b)] += 1
    def dec(m):
        a, b = m.group(1), m.group(2)
        if b in STOPB: return m.group(0)
        ab = (a + b).lower(); k = comp[(a.lower(), b)]
        if k and k >= whole[ab]: return a + "-" + b
        if whole[ab]: return a + b
        if whole[a.lower()] >= 3 or a.isupper(): return a + "-" + b
        return a + b
    n = 0
    for r in rows:
        new = pat.sub(dec, re.sub(r"(?<=[A-Za-z])- (?=[A-Z])", "-", r["html"]))
        if new != r["html"]: c.execute("UPDATE rblocks SET html=?, plain=? WHERE id=?", (new, strip_tags(new), r["id"])); n += 1
    return n
def resume_ingest():
    c = db(); r = c.execute("SELECT file FROM rbooks WHERE status='ingesting' ORDER BY id DESC LIMIT 1").fetchone(); c.close()
    if r and os.path.exists(r["file"]): threading.Thread(target=ingest, args=(r["file"],), daemon=True).start()
def run_import(path):
    c = db(); has = c.execute("SELECT COUNT(*) FROM topics").fetchone()[0] > 0; c.close()
    if not has: process(path)
    ingest(path)
# ----- figures, extracted on demand from the user's PDF (no image library needed)
FIG_LOCK = threading.Lock(); FIG = {"rd": None, "path": None}
def _png(w, h, nc, data, pal=None):
    def ch(t, d): return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    raw = b"".join(b"\x00" + data[r * w * nc:(r + 1) * w * nc] for r in range(h))
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 3 if pal else (0 if nc == 1 else 2), 0, 0, 0)) + (ch(b"PLTE", pal) if pal else b"") + ch(b"IDAT", zlib.compress(raw, 6)) + ch(b"IEND", b"")
def image_bytes(o):
    flt = o.get("/Filter"); flt = str(flt[-1] if isinstance(flt, list) and flt else flt)
    w, h, bpc = int(o["/Width"]), int(o["/Height"]), int(o.get("/BitsPerComponent", 8))
    data = o.get_data()
    if "DCT" in flt or data[:2] == b"\xff\xd8": return "image/jpeg", data
    if "JPX" in flt: return "image/jp2", data
    cs = o.get("/ColorSpace"); pal = None
    if isinstance(cs, list) or hasattr(cs, "__getitem__") and not isinstance(cs, str):
        try:
            nm = str(cs[0])
            if nm == "/Indexed":
                lk = cs[3].get_object(); pal = lk.get_data() if hasattr(lk, "get_data") else bytes(lk, "latin-1") if isinstance(lk, str) else bytes(lk); nc = 1
            elif nm == "/ICCBased": nc = int(cs[1].get_object().get("/N", 3))
            else: nc = {"/DeviceGray": 1, "/CalGray": 1}.get(nm, 3)
        except Exception: return None
    else: nc = {"/DeviceGray": 1}.get(str(cs), 3)
    if bpc != 8 or nc not in (1, 3) or len(data) < w * h * nc: return None
    return "image/png", _png(w, h, nc, data, pal)
def figure(path, pdf_index, name):
    cache = os.path.join(DATA, "figs"); os.makedirs(cache, exist_ok=True); key = os.path.join(cache, f"{pdf_index}_{re.sub(r'[^A-Za-z0-9]', '', name)}")
    for ext, mt in ((".png", "image/png"), (".jpg", "image/jpeg"), (".jp2", "image/jp2")):
        if os.path.exists(key + ext): return mt, open(key + ext, "rb").read()
    with FIG_LOCK:
        from pypdf import PdfReader
        if FIG["path"] != path: FIG["rd"] = PdfReader(open(path, "rb")); FIG["path"] = path
        o = FIG["rd"].pages[pdf_index]["/Resources"]["/XObject"][name].get_object(); r = image_bytes(o)
    if r: open(key + {"image/png": ".png", "image/jpeg": ".jpg", "image/jp2": ".jp2"}[r[0]], "wb").write(r[1])
    return r
# ----- reader API
def cur_book(c): return c.execute("SELECT * FROM rbooks ORDER BY id DESC LIMIT 1").fetchone()
def reader_api(c, path, g, body):
    rb = cur_book(c)
    if path == "/api/r/toc":
        if not rb: return {"book": None, "toc": []}
        prog = {r["chapter"]: dict(r) for r in c.execute("SELECT * FROM rprog")}; cnt = {r[0]: r[1] for r in c.execute("SELECT chapter,COUNT(*) FROM rblocks WHERE rbook=? GROUP BY chapter", (rb["id"],))}; toc = []
        for r in c.execute("SELECT * FROM rtoc WHERE rbook=? ORDER BY ord", (rb["id"],)):
            d = dict(r); p = prog.get(r["id"]); d["frac"] = p["frac"] if p else 0; d["done"] = p["done"] if p else 0; d["n"] = cnt.get(r["id"], 0); toc.append(d)
        st = {r["k"]: r["v"] for r in c.execute("SELECT * FROM rstate")}; b = dict(rb); b.pop("file", None)
        return {"book": b, "toc": toc, "last": json.loads(st.get("last", "null")), "hist": json.loads(st.get("hist", "[]"))}
    need(rb, "no textbook has been read yet")
    if path == "/api/r/chapter":
        cid = toint(g("id"), 1, 10 ** 9, "id"); ch = c.execute("SELECT * FROM rtoc WHERE id=?", (cid,)).fetchone(); need(ch, "chapter not found")
        blocks = [{"id": r["id"], "page": r["page"], "kind": r["kind"], "html": r["html"], "meta": json.loads(r["meta"]) if r["meta"] else None, "anchor": r["anchor"]} for r in c.execute("SELECT id,page,kind,html,meta,anchor FROM rblocks WHERE rbook=? AND chapter=? ORDER BY seq", (rb["id"], cid))]
        secs = [dict(r) for r in c.execute("SELECT id,level,kind,title,page,anchor FROM rtoc WHERE rbook=? AND chapter=? AND level>=2 AND anchor IS NOT NULL ORDER BY ord", (rb["id"], cid))]
        chs = [r[0] for r in c.execute("SELECT id FROM rtoc WHERE rbook=? AND level=1 ORDER BY ord", (rb["id"],))]; i = chs.index(cid) if cid in chs else -1
        pr = c.execute("SELECT * FROM rprog WHERE chapter=?", (cid,)).fetchone()
        return {"chapter": dict(ch), "blocks": blocks, "sections": secs, "prev": chs[i - 1] if i > 0 else None, "next": chs[i + 1] if 0 <= i < len(chs) - 1 else None,
                "last": json.loads(({r["k"]: r["v"] for r in c.execute("SELECT * FROM rstate")}).get("last", "null")), "frac": pr["frac"] if pr else 0, "done": pr["done"] if pr else 0, "bms": [r[0] for r in c.execute("SELECT block FROM rbm WHERE chapter=?", (cid,))], "book": rb["title"]}
    if path == "/api/r/locate":
        p = toint(g("page"), -50, 10 ** 5, "page"); r = c.execute("SELECT id,chapter FROM rblocks WHERE rbook=? AND page>=? AND chapter IS NOT NULL ORDER BY seq LIMIT 1", (rb["id"], p)).fetchone(); need(r, "page not found")
        return {"block": r["id"], "chapter": r["chapter"]}
    if path == "/api/r/search":
        q = g("q", "").strip(); need(2 <= len(q) <= 100, "query must be 2-100 characters"); out = []
        for r in c.execute("SELECT b.id,b.page,b.chapter,b.plain,t.title FROM rblocks b LEFT JOIN rtoc t ON t.id=b.chapter WHERE b.rbook=? AND b.plain LIKE ? ORDER BY b.seq LIMIT 80", (rb["id"], f"%{q}%")):
            i = r["plain"].lower().find(q.lower()); out.append({"block": r["id"], "chapter": r["chapter"], "title": r["title"], "page": r["page"], "pre": r["plain"][max(0, i - 70):i], "hit": r["plain"][i:i + len(q)], "post": r["plain"][i + len(q):i + len(q) + 110]})
        return {"q": q, "results": out}
    if path == "/api/r/pos":
        cid = toint(body.get("chapter"), 1, 10 ** 9, "chapter"); fr = max(0.0, min(1.0, float(body.get("frac", 0)))); blk = body.get("block"); old = c.execute("SELECT done FROM rprog WHERE chapter=?", (cid,)).fetchone()
        c.execute("INSERT OR REPLACE INTO rprog VALUES(?,?,?,?)", (cid, fr, 1 if (old and old["done"]) or fr >= .97 else 0, time.time()))
        st = {r["k"]: r["v"] for r in c.execute("SELECT * FROM rstate")}; hist = [h for h in json.loads(st.get("hist", "[]")) if h["chapter"] != cid]; hist.insert(0, {"chapter": cid, "ts": time.time()})
        c.execute("INSERT OR REPLACE INTO rstate VALUES('last',?)", (json.dumps({"chapter": cid, "block": blk, "frac": fr, "ts": time.time()}),)); c.execute("INSERT OR REPLACE INTO rstate VALUES('hist',?)", (json.dumps(hist[:12]),)); c.commit(); return {"ok": 1}
    if path == "/api/r/done":
        cid = toint(body.get("chapter"), 1, 10 ** 9, "chapter"); d = 1 if body.get("done") else 0; old = c.execute("SELECT frac FROM rprog WHERE chapter=?", (cid,)).fetchone()
        c.execute("INSERT OR REPLACE INTO rprog VALUES(?,?,?,?)", (cid, old["frac"] if old else 0, d, time.time())); c.commit(); return {"ok": 1}
    if path == "/api/r/bm":
        bid = toint(body.get("block"), 1, 10 ** 9, "block"); r = c.execute("SELECT id,chapter,page,plain,kind FROM rblocks WHERE id=?", (bid,)).fetchone(); need(r, "block not found")
        if c.execute("SELECT 1 FROM rbm WHERE block=?", (bid,)).fetchone(): c.execute("DELETE FROM rbm WHERE block=?", (bid,)); on = False
        else: c.execute("INSERT INTO rbm(block,chapter,page,label,ts) VALUES(?,?,?,?,?)", (bid, r["chapter"], r["page"], r["plain"][:90], time.time())); on = True
        c.commit(); return {"ok": 1, "on": on}
    if path == "/api/r/bms": return [dict(r) for r in c.execute("SELECT m.*,t.title FROM rbm m LEFT JOIN rtoc t ON t.id=m.chapter ORDER BY m.ts DESC LIMIT 100")]
    return {"error": "not found"}

class H(BaseHTTPRequestHandler):
    timeout = 300
    def log_message(self, *a): pass
    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body).encode(); self.send_response(code)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b)
    def origin_ok(self):  # blocks other web pages / DNS-rebinding from talking to the local server
        host = self.headers.get("Host", ""); o = self.headers.get("Origin")
        if not LAN and host.split(":")[0] not in ("127.0.0.1", "localhost"): return False
        return not o or urllib.parse.urlparse(o).netloc == host
    def run(self, fn):
        try:
            if not self.origin_ok(): return self.send(403, {"error": "forbidden"})
            fn()
        except (BrokenPipeError, ConnectionResetError): pass
        except (Bad, ValueError, KeyError, TypeError, AttributeError) as e: self.send(400, {"error": str(e) or "bad request"})
        except Exception as e:
            log("500 " + self.path + " " + repr(e))
            try: self.send(500, {"error": "server error"})
            except Exception: pass
    def do_GET(self):
        def go():
            u = urllib.parse.urlparse(self.path)
            if u.path == "/api/r/fig":
                q = urllib.parse.parse_qs(u.query); c = db(); rb = cur_book(c); c.close(); need(rb and os.path.exists(rb["file"]), "the original PDF is not available")
                r = figure(rb["file"], toint(q.get("p", [0])[0], 0, 10 ** 5, "p"), "/" + q.get("n", [""])[0].lstrip("/"))
                if not r: return self.send(404, {"error": "figure cannot be shown"})
                return self.send(200, r[1], r[0])
            if u.path.startswith("/api/"): return self.send(200, api("GET", u.path, urllib.parse.parse_qs(u.query), {}))
            f = {"/": "index.html", "/manifest.json": "manifest.json"}.get(u.path) or (u.path[1:] if re.fullmatch(r"/icon-\d+\.png", u.path) else None)
            if f and os.path.exists(os.path.join(WWW, f)): return self.send(200, open(os.path.join(WWW, f), "rb").read(), {"html": "text/html; charset=utf-8", "json": "application/json", "png": "image/png"}[f.rsplit(".", 1)[1]])
            self.send(404, {"error": "not found"})
        self.run(go)
    def do_POST(self):
        def go():
            u = urllib.parse.urlparse(self.path); n = int(self.headers.get("Content-Length") or 0)
            if u.path == "/api/upload": return self.upload(n)
            need(0 < n <= 20 * 1048576, "bad body size")
            body = json.loads(self.rfile.read(n)); need(isinstance(body, dict), "JSON object expected")
            self.send(200, api("POST", u.path, {}, body))
        self.run(go)
    def upload(self, n):
        if STATUS["state"] == "working": return self.send(409, {"error": "Another book is being processed. Please wait."})
        if n <= 0 or n > MAX_UPLOAD:
            self.close_connection = True
            return self.send(413, {"error": f"File too large for processing on this device (max {MAX_MB} MB). Process it on a PC with: python server.py --import book.pdf"})
        name = os.path.basename(re.sub(r"[^\w.\-]", "_", urllib.parse.unquote(self.headers.get("X-Filename", "book.pdf")))) or "book.pdf"
        dest = os.path.join(DATA, name if name.lower().endswith(".pdf") else name + ".pdf")
        with open(dest, "wb") as f:
            while n > 0:
                chunk = self.rfile.read(min(n, 1 << 20))
                if not chunk: break
                f.write(chunk); n -= len(chunk)
        with open(dest, "rb") as f: is_pdf = f.read(5) == b"%PDF-"
        if n > 0 or not is_pdf:
            os.remove(dest); return self.send(400, {"error": "Upload incomplete or not a PDF file"})
        STATUS.update(state="working", kind="reader", msg="Starting to read the book...", pct=0); threading.Thread(target=run_import, args=(dest,), daemon=True).start(); self.send(200, {"ok": 1})

def serve_android(files_dir, www_dir, port=8000):
    """Called from the Android wrapper (Chaquopy)."""
    global DATA, DB, WWW
    DATA = os.path.join(files_dir, "data"); os.makedirs(DATA, exist_ok=True); DB = os.path.join(DATA, "smartcardio.db"); WWW = www_dir
    preload(WWW); init(); resume_ingest(); ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()

if __name__ == "__main__":
    preload(ROOT); init()
    if len(sys.argv) > 2 and sys.argv[1] == "--import": process(sys.argv[2]); print(STATUS); sys.exit()
    if len(sys.argv) > 2 and sys.argv[1] == "--ingest": ingest(sys.argv[2]); print(STATUS); sys.exit()
    resume_ingest()
    port = int(os.environ.get("PORT", 8000))
    print(f"SmartCardio by Al-Sakoti running: http://localhost:{port}" + ("  (LAN mode: other devices can connect)" if LAN else "  (this computer only; set SC_LAN=1 to allow phones on your Wi-Fi)"))
    ThreadingHTTPServer(("0.0.0.0" if LAN else "127.0.0.1", port), H).serve_forever()
