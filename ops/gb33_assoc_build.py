import sys, re, sqlite3, json, numpy as np; sys.path.insert(0, "/app")
from app import context_assembler as CA, search_v2 as V2, evec as EV
DB = "/data/skv/metadata_store/denizchavdarovgmailcom.db"
print("assoc", CA.build_assoc("denizchavdarovgmailcom", DB))
print("fts_qa rows", V2.build_fts_qa(DB))          # NEW table in the COPY only; reversible: DROP TABLE events_fts_qa
# dedup threshold calibration (mml12 per-event Q rows): random pairs vs explicit retellings ([revision of ev:X])
e = EV.load("denizchavdarovgmailcom"); own = e["own"]; first = {}
for r in range(len(own)): first.setdefault(int(own[r]), r)
pos = {x.split("::")[-1]: i for i, x in enumerate(e["ids"])}
V = lambda i: e["M"][first[i]]
rng = np.random.default_rng(3); a = rng.integers(0, len(pos), 5000); b = rng.integers(0, len(pos), 5000)
rnd = np.array([float(V(x) @ V(y)) for x, y in zip(a, b) if x != y])
ro = sqlite3.connect("file:%s?mode=ro" % DB, uri=True); ret = []
for eid, raw in ro.execute("select event_id, raw_dialogue from event_metadata where raw_dialogue like '%[revision of ev:%' or raw_dialogue like '%[recap%ev:%'"):
    m = re.search(r"ev:(remember_\d+|profile_[0-9a-f]+|grokexp_[0-9a-f]+)", raw or "")
    i, j = pos.get(eid.split("::")[-1]), (pos.get(m.group(1)) if m else None)
    if i is not None and j is not None and i != j: ret.append(float(V(i) @ V(j)))
ret = np.array(ret)
q = lambda x, p: round(float(np.quantile(x, p)), 3) if len(x) else None
print("dup_calib", json.dumps({"random": {"p50": q(rnd, .5), "p99": q(rnd, .99), "p995": q(rnd, .995), "p999": q(rnd, .999)},
      "retellings": {"n": int(len(ret)), "p10": q(ret, .1), "p25": q(ret, .25), "p50": q(ret, .5)}}))
