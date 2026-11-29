#!/usr/bin/env python3
"""SmartCardio by Al-Sakoti - backend. Run: python server.py  (open http://localhost:8000)
Import a book from the command line: python server.py --import book.pdf
Needs Python 3.9+ and either poppler 'pdftotext' or 'pip install pypdf'."""
import json, os, re, random, shutil, sqlite3, subprocess, sys, threading, time, urllib.parse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__)); DATA = os.path.join(ROOT, "data"); os.makedirs(DATA, exist_ok=True)
DB = os.path.join(DATA, "smartcardio.db"); STATUS = {"state": "idle", "msg": ""}
def db():
    c = sqlite3.connect(DB, timeout=30); c.row_factory = sqlite3.Row; return c
def preload(www):
    pre = os.path.join(www, "preloaded.db")
    if not os.path.exists(DB) and os.path.exists(pre): shutil.copy(pre, DB)
def init():
    c = db(); c.executescript("""
    CREATE TABLE IF NOT EXISTS books(id INTEGER PRIMARY KEY, title TEXT, file TEXT, pages INT, offset INT);
    CREATE TABLE IF NOT EXISTS pages(book INT, printed INT, text TEXT);
    CREATE TABLE IF NOT EXISTS topics(id INTEGER PRIMARY KEY, book INT, title TEXT, cat TEXT, p1 INT, p2 INT, emerg INT, imp INT, common INT, ord INT);
    CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, topic INT, level INT, kind TEXT, data TEXT, page INT, ecg INT DEFAULT 0, auto INT DEFAULT 1);
    CREATE TABLE IF NOT EXISTS srs(item INT PRIMARY KEY, ef REAL, ivl REAL, due REAL, reps INT);
    CREATE TABLE IF NOT EXISTS log(ts REAL, day TEXT, item INT, topic INT, level INT, kind TEXT, ok INT);
    CREATE TABLE IF NOT EXISTS bm(topic INT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS notes(topic INT PRIMARY KEY, text TEXT);
    CREATE INDEX IF NOT EXISTS i_items ON items(topic, level, kind);""")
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
            STATUS["msg"] = f"building lessons: {t[:40]}"; build_items(c, tid, bid, pg, end, off, t); n += 1
        c.execute("UPDATE topics SET imp = emerg*10 + (100-common)/10 WHERE book=?", (bid,)); c.commit(); c.close()
        STATUS.update(state="done", msg=f"{n} topics extracted from {len(pages)} pages (page offset {off})")
    except Exception as e: STATUS.update(state="error", msg=repr(e))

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
            tid = int(g("id")); t = c.execute("SELECT t.*,b.title book FROM topics t JOIN books b ON b.id=t.book WHERE t.id=?", (tid,)).fetchone()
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
            it = c.execute("SELECT * FROM items WHERE id=?", (body["id"],)).fetchone(); r = int(body["rating"])  # 0 again,1 hard,2 good,3 easy
            s = c.execute("SELECT * FROM srs WHERE item=?", (it["id"],)).fetchone(); ef, ivl, reps = (s["ef"], s["ivl"], s["reps"]) if s else (2.5, 0, 0)
            if r == 0: ivl, reps, ef = 0, 0, max(1.3, ef - 0.2)
            else:
                ef = max(1.3, ef + (-0.15, 0, 0.1)[r - 1]); reps += 1
                ivl = {1: 0.5, 2: 1, 3: 3}[r] if reps == 1 else max(1, ivl * (1.2 if r == 1 else ef * (1.3 if r == 3 else 1)))
            due = time.time() + (600 if r == 0 else ivl * 86400)
            c.execute("INSERT OR REPLACE INTO srs VALUES(?,?,?,?,?)", (it["id"], ef, ivl, due, reps))
            c.execute("INSERT INTO log VALUES(?,?,?,?,?,?,?)", (time.time(), time.strftime("%Y-%m-%d"), it["id"], it["topic"], it["level"], "card", int(r > 0))); c.commit(); return {"ok": 1, "next_days": round(ivl, 1)}
        if path == "/api/card":  # manual create / edit / delete
            if body.get("delete"): c.execute("DELETE FROM items WHERE id=? AND auto=0", (body["id"],)); c.execute("DELETE FROM srs WHERE item=?", (body["id"],))
            elif body.get("id"): c.execute("UPDATE items SET data=?,level=? WHERE id=?", (json.dumps({"front": body["front"], "back": body["back"]}), body["level"], body["id"]))
            else: c.execute("INSERT INTO items(topic,level,kind,data,page,ecg,auto) VALUES(?,?,?,?,?,?,0)", (body["topic"], body["level"], "card", json.dumps({"front": body["front"], "back": body["back"]}), body.get("page"), int(bool(ECG_RX.search(body["front"] + body["back"])))))
            c.commit(); return {"ok": 1}
        if path == "/api/exam":
            lv = int(g("level", 1)); rows = c.execute("SELECT i.*,t.title tt FROM items i JOIN topics t ON t.id=i.topic WHERE kind='mcq' AND level=? ORDER BY RANDOM() LIMIT ?", (lv, int(g("n", 10)))).fetchall()
            return [dict(r) | {"data": json.loads(r["data"])} for r in rows]
        if path == "/api/answer":
            it = c.execute("SELECT * FROM items WHERE id=?", (body["id"],)).fetchone()
            c.execute("INSERT INTO log VALUES(?,?,?,?,?,?,?)", (time.time(), time.strftime("%Y-%m-%d"), it["id"], it["topic"], it["level"], "mcq", int(body["ok"]))); c.commit(); return {"ok": 1}
        if path == "/api/search":
            term = g("q", "").strip(); rows = c.execute("SELECT printed,text FROM pages WHERE text LIKE ? LIMIT 40", (f"%{term}%",)).fetchall(); res = []
            if not rows and not c.execute("SELECT 1 FROM pages LIMIT 1").fetchone():
                rows = [{"printed": r["page"], "text": " ".join(str(v) for v in json.loads(r["data"]).values() if isinstance(v, str))} for r in c.execute("SELECT page,data FROM items WHERE data LIKE ? AND kind IN ('lesson','card','epi') LIMIT 40", (f"%{term}%",))]
            for r in rows:
                i = r["text"].lower().find(term.lower()); sn = re.sub(r"\s+", " ", r["text"][max(0, i - 80):i + 160])
                tp = c.execute("SELECT id,title FROM topics WHERE ? BETWEEN p1 AND p2 ORDER BY p1 DESC LIMIT 1", (r["printed"],)).fetchone()
                res.append({"page": r["printed"], "snippet": sn, "topic": dict(tp) if tp else None})
            return res
        if path == "/api/bookmark":
            tid = body["topic"]
            if c.execute("SELECT 1 FROM bm WHERE topic=?", (tid,)).fetchone(): c.execute("DELETE FROM bm WHERE topic=?", (tid,))
            else: c.execute("INSERT INTO bm VALUES(?)", (tid,))
            c.commit(); return {"ok": 1}
        if path == "/api/note": c.execute("INSERT OR REPLACE INTO notes VALUES(?,?)", (body["topic"], body["text"])); c.commit(); return {"ok": 1}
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
        return {"error": "not found"}
    finally: c.close()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body).encode(); self.send_response(code)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path.startswith("/api/"): return self.send(200, api("GET", u.path, urllib.parse.parse_qs(u.query), {}))
        f = {"/": "index.html", "/manifest.json": "manifest.json"}.get(u.path) or (u.path[1:] if re.fullmatch(r"/icon-\d+\.png", u.path) else None)
        if f: return self.send(200, open(os.path.join(ROOT, f), "rb").read(), {"html": "text/html; charset=utf-8", "json": "application/json", "png": "image/png"}[f.rsplit(".", 1)[1]])
        self.send(404, {"error": "nf"})
    def do_POST(self):
        u = urllib.parse.urlparse(self.path); n = int(self.headers.get("Content-Length", 0))
        if u.path == "/api/upload":
            if STATUS["state"] == "working": return self.send(409, {"error": "busy"})
            name = re.sub(r"[^\w.\-]", "_", urllib.parse.unquote(self.headers.get("X-Filename", "book.pdf"))); dest = os.path.join(DATA, name)
            with open(dest, "wb") as f:
                while n > 0: chunk = self.rfile.read(min(n, 1 << 20)); f.write(chunk); n -= len(chunk)
            threading.Thread(target=process, args=(dest,), daemon=True).start(); return self.send(200, {"ok": 1})
        body = json.loads(self.rfile.read(n) or b"{}"); self.send(200, api("POST", u.path, {}, body))

if __name__ == "__main__":
    preload(ROOT); init()
    if len(sys.argv) > 2 and sys.argv[1] == "--import": process(sys.argv[2]); print(STATUS); sys.exit()
    port = int(os.environ.get("PORT", 8000)); print(f"SmartCardio by Al-Sakoti running: http://localhost:{port}  (phones on the same Wi-Fi: http://<this-device-IP>:{port})")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
