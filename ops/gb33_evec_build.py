"""GB-33 step 1 (eval build): per-event mml12 vectors, separate Q (user) and A (agent, up to 3 x 450-char parts).
Reads the DB COPY read-only, writes /tmp/evec.npz only. Max-pool happens at query time."""
import os, sys, re, sqlite3, time, numpy as np
sys.path.insert(0, os.environ.get("ROOT", "/app"))
from app import semantic as S
DB = "/data/skv/metadata_store/" + os.environ.get("ACCT", "denizchavdarovgmailcom") + ".db"
ro = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
rows = ro.execute("SELECT event_id, raw_dialogue FROM event_metadata WHERE raw_dialogue IS NOT NULL AND raw_dialogue != '' "
                  "AND raw_dialogue NOT LIKE '[archived]%' ORDER BY rowid").fetchall()
def split(raw):
    m = re.match(r"\s*(?:Q|User|U):\s*(.*?)\n\s*(?:A|Assistant|Agent):\s*(.*)$", raw, re.S)
    if m: return m.group(1).strip(), m.group(2).strip()
    return raw.strip(), ""
texts, own, kind = [], [], []
for i, (e, raw) in enumerate(rows):
    q, a = split(raw)
    texts.append(q[:600] or raw[:600]); own.append(i); kind.append(0)
    a = re.sub(r"\s+", " ", a)
    for j in range(0, min(len(a), 1350), 450):
        part = a[j:j + 450].strip()
        if len(part) >= 20: texts.append(part); own.append(i); kind.append(1)
print("events", len(rows), "vectors", len(texts), flush=True)
t = time.time(); out = []
CH = 640
for c0 in range(0, len(texts), CH):
    fp = "/tmp/evec_part_%05d.npy" % (c0 // CH)
    if os.path.exists(fp):
        out.append(np.load(fp)); continue
    vs = [S.embed(texts[b:b + 32], threads=1, batch_size=8) for b in range(c0, min(c0 + CH, len(texts)), 32)]
    v = np.vstack(vs).astype(np.float16); np.save(fp, v); out.append(v)
    print(c0 + CH, round(time.time() - t), flush=True); time.sleep(0.5)
M = np.vstack(out).astype(np.float16)
np.savez("/tmp/evec.npz", ids=np.array([r[0] for r in rows], dtype=object), M=M, own=np.array(own, dtype=np.int32), kind=np.array(kind, dtype=np.int8))
print("done", M.shape, round(time.time() - t), "s", flush=True)
