"""Semantic memory index: switchable embedding model + per-user HNSW + RRF fusion.

Config (env wins over file):
  SKV_EMBED   = bge | mml12            (file /data/skv/embed_config.json {"active": ...})
  SKV_FUSION  = rrf | legacy           (file key "fusion")
Old bge index in /data/skv/hnsw is never touched by the mml12 path.
"""
import json
import os
import re
import sqlite3
import threading
import time

import numpy as np

CONFIG_PATH = "/data/skv/embed_config.json"
MODEL_CACHE = "/data/skv/models"
BASE_DIR = "/data/skv/metadata_store"
RRF_K = 60

MODELS = {
    "bge": {"name": "BAAI/bge-base-en-v1.5", "dim": 768, "dir": "/data/skv/hnsw", "table": "personal_vectors"},
    "mml12": {"name": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2", "dim": 384,
              "dir": "/data/skv/hnsw_mml12", "table": "pvec_mml12"},
    # candidate, NOT active: A/B 2026-10-19 = LoCoMo hit@10 0.726 vs mml12 0.700, RU<->EN on par,
    # but fp32 model (no -onnx-Q build in fastembed): ~1.9 GB RSS vs 0.77, 3.5x slower embeds.
    "mpnet": {"name": "sentence-transformers/paraphrase-multilingual-mpnet-base-v2", "dim": 768,
              "dir": "/data/skv/hnsw_mpnet", "table": "pvec_mpnet"},
}


def _config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def active_tag():
    tag = os.environ.get("SKV_EMBED") or _config().get("active") or "bge"
    return tag if tag in MODELS else "bge"


def fusion_mode():
    return os.environ.get("SKV_FUSION") or _config().get("fusion") or "rrf"


def account_name(user_id):
    return "".join(c for c in (user_id or "") if c.isalnum() or c in ("_", "-"))


# ---------------- model ----------------
_models = {}
_model_lock = threading.Lock()


class LocalEmbedderDisabled(RuntimeError):
    """MCP / SKV_NO_LOCAL_EMBEDDER=1 must not load FastEmbed weights in-process."""


def no_local_embedder():
    return os.environ.get("SKV_NO_LOCAL_EMBEDDER", "").strip().lower() in ("1", "true", "yes", "on")


def _tag_dim(tag=None):
    tag = tag or active_tag()
    info = MODELS.get(tag) if tag in MODELS else None
    if isinstance(info, dict) and info.get("dim"):
        return int(info["dim"])
    return 384


def get_model(tag, threads=None):
    if no_local_embedder():
        raise LocalEmbedderDisabled("SKV_NO_LOCAL_EMBEDDER=1: use skv_api HTTP /api/v7/embed")
    with _model_lock:
        if tag not in _models:
            from fastembed import TextEmbedding
            os.makedirs(MODEL_CACHE, exist_ok=True)
            kw = {"model_name": MODELS[tag]["name"], "cache_dir": MODEL_CACHE}
            if threads:
                kw["threads"] = threads
            _models[tag] = TextEmbedding(**kw)
        return _models[tag]


def _resolve_api_embed_target():
    """Return (embed_url, api_key) from env and multi-tenant mcp_skv._active_key."""
    import sys

    raw_base = (
        os.environ.get("SKV_API_BASE")
        or os.environ.get("SKV_API_URL")
        or os.environ.get("SKV_URL")
        or "http://127.0.0.1:8000/api/v7"
    ).strip().rstrip("/")
    if not raw_base.endswith("/api/v7"):
        raw_base = raw_base + "/api/v7"

    key = (os.environ.get("SKV_API_KEY") or os.environ.get("SKV_KEY") or "").strip()
    mcp_mod = sys.modules.get("mcp_skv")
    if mcp_mod is not None:
        fn = getattr(mcp_mod, "_active_key", None)
        if callable(fn):
            try:
                k = (fn() or "").strip()
                if k:
                    key = k
            except Exception:
                pass
        if not key:
            k = getattr(mcp_mod, "ENV_KEY", "") or ""
            if isinstance(k, str) and k.strip():
                key = k.strip()
    return raw_base + "/embed", key


def _embed_via_api(texts, tag=None, batch_size=16):
    import json
    import urllib.error
    import urllib.request

    tag = tag or active_tag()
    items = [str(t or "")[:1000] for t in (texts or [])]
    if not items:
        return np.zeros((0, _tag_dim(tag)), dtype=np.float32)

    try:
        bs = max(1, min(64, int(batch_size or 16)))
    except (TypeError, ValueError):
        bs = 16
    try:
        timeout = float(os.environ.get("SKV_EMBED_HTTP_TIMEOUT") or 5.0)
    except (TypeError, ValueError):
        timeout = 5.0

    url, key = _resolve_api_embed_target()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-SKV-Internal-Embed": "1",
    }
    if key:
        headers["Authorization"] = "Bearer " + key

    chunks = []
    for start in range(0, len(items), 64):
        part = items[start:start + 64]
        payload = json.dumps({"texts": part, "tag": tag, "batch_size": bs}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            raise LocalEmbedderDisabled("skv_api embed unreachable: %s" % type(exc).__name__) from exc
        arr = np.array((data or {}).get("vectors") or [], dtype=np.float32)
        if arr.ndim != 2 or arr.shape[0] != len(part):
            raise LocalEmbedderDisabled("skv_api embed bad vectors shape")
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        chunks.append(arr / norms)

    return chunks[0] if len(chunks) == 1 else np.vstack(chunks)


def embed_local(texts, tag=None, threads=None, batch_size=16):
    tag = tag or active_tag()
    items = [(t or "")[:1000] for t in (texts or [])]
    if not items:
        return np.zeros((0, _tag_dim(tag)), dtype=np.float32)
    model = get_model(tag, threads)
    vecs = np.array(list(model.embed(items, batch_size=batch_size)), dtype=np.float32)
    if vecs.ndim != 2:
        raise RuntimeError("unexpected embedding shape")
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return vecs / norms


def embed(texts, tag=None, threads=None, batch_size=16):
    if no_local_embedder():
        return _embed_via_api(texts, tag=tag, batch_size=batch_size)
    return embed_local(texts, tag=tag, threads=threads, batch_size=batch_size)


# ---------------- index ----------------
class IndexStore:
    """Per (tag, index name) HNSW with ids; reloads when the file on disk changes."""

    def __init__(self):
        self.cache = {}
        self.lock = threading.RLock()

    def _paths(self, tag, name):
        d = MODELS[tag]["dir"]
        return os.path.join(d, name + ".hnsw"), os.path.join(d, name + "_ids.npy")

    def _load(self, tag, name, create=False):
        import hnswlib
        key = (tag, name)
        hp, ip = self._paths(tag, name)
        mtime = os.path.getmtime(hp) if os.path.exists(hp) and os.path.exists(ip) else None
        cached = self.cache.get(key)
        if cached and (cached["mtime"] == mtime or cached.get("dirty")):
            return cached
        if mtime is None:
            if not create:
                return None
            index = hnswlib.Index(space="cosine", dim=MODELS[tag]["dim"])
            index.init_index(max_elements=256, ef_construction=200, M=16)
            ids = []
        else:
            index = hnswlib.Index(space="cosine", dim=MODELS[tag]["dim"])
            index.load_index(hp, max_elements=0)
            ids = [str(x) for x in np.load(ip, allow_pickle=True)]
        index.set_ef(100)
        entry = {"index": index, "ids": ids, "pos": {e: i for i, e in enumerate(ids)}, "mtime": mtime}
        self.cache[key] = entry
        if len(self.cache) > 60:
            self.cache.pop(next(iter(self.cache)))
        return entry

    def search(self, tag, name, vec, k=20):
        with self.lock:
            e = self._load(tag, name)
            if not e or not e["ids"]:
                return []
            arr = np.asarray([vec], dtype=np.float32)
            expected_dim = MODELS.get(tag, {}).get("dim")
            if arr.ndim != 2 or (expected_dim and arr.shape[1] != expected_dim):
                return []
            k = min(k, len(e["ids"]))
            labels, dists = e["index"].knn_query(arr, k=k)
            return [(e["ids"][l], float(1.0 - d)) for l, d in zip(labels[0], dists[0]) if l < len(e["ids"])]

    def add(self, tag, name, ids, vecs, save=True):
        with self.lock:
            e = self._load(tag, name, create=True)
            idx = e["index"]
            need = len(e["ids"]) + len(ids)
            if need > idx.get_max_elements():
                idx.resize_index(max(need + 256, int(idx.get_max_elements() * 1.5)))
            labels = []
            for eid in ids:
                if eid in e["pos"]:
                    labels.append(e["pos"][eid])
                else:
                    e["pos"][eid] = len(e["ids"])
                    labels.append(len(e["ids"]))
                    e["ids"].append(eid)
            idx.add_items(np.asarray(vecs, dtype=np.float32), np.array(labels))
            e["dirty"] = True
            if save:
                self.save(tag, name)

    def reset(self, tag, name):
        """Drop one index. Used for a full __chunks rebuild. The event index is a different name."""
        with self.lock:
            self.cache.pop((tag, name), None)
            hp, ip = self._paths(tag, name)
            for p in (hp, ip, hp + ".tmp", ip + ".tmp.npy"):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def save(self, tag, name):
        with self.lock:
            e = self.cache.get((tag, name))
            if not e:
                return
            hp, ip = self._paths(tag, name)
            os.makedirs(os.path.dirname(hp), exist_ok=True)
            e["index"].save_index(hp + ".tmp")
            np.save(ip + ".tmp.npy", np.array(e["ids"], dtype=object))
            os.replace(hp + ".tmp", hp)
            os.replace(ip + ".tmp.npy", ip)
            e["mtime"] = os.path.getmtime(hp)
            e["dirty"] = False


STORE = IndexStore()


# ---------------- keyword (FTS5 bm25) ----------------
_TOKEN = re.compile(r"\w+", re.UNICODE)


def fts_ranked(user_id, query, limit=30):
    """bm25-ranked FTS5 hits for any of the query tokens (rare words weigh more)."""
    try:   # search v2 (stopwords + stemmed table), switch /data/skv/search_config.json
        from app import search_v2 as _v2
        if _v2.enabled():
            return _v2.fts_ranked(user_id, query, limit)[0]
    except Exception as _e:
        print(f"[search_v2] fallback to old fts: {_e}", flush=True)
    toks = []
    for t in _TOKEN.findall(query or ""):
        if len(t) >= 3 and t.lower() not in toks:
            toks.append(t.lower())
    if not toks:
        return []
    expr = " OR ".join('"' + t.replace('"', '') + '"' for t in toks[:12])
    path = os.path.join(BASE_DIR, account_name(user_id) + ".db")
    try:
        conn = sqlite3.connect(path, timeout=10)
        try:
            rows = conn.execute(
                "SELECT event_id, bm25(events_fts) FROM events_fts WHERE events_fts MATCH ? ORDER BY bm25(events_fts) LIMIT ?",
                (expr, limit)).fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    out, seen = [], set()
    for eid, score in rows:
        if eid not in seen:
            seen.add(eid)
            out.append((eid, float(-score)))
    return out


def rrf(*ranked_lists, k=RRF_K):
    """Reciprocal Rank Fusion. Each list is [(id, score), ...] best first."""
    fused = {}
    for lst in ranked_lists:
        for rank, (eid, _s) in enumerate(lst):
            fused[eid] = fused.get(eid, 0.0) + 1.0 / (k + rank + 1)
    return sorted(fused.items(), key=lambda x: -x[1])


import contextvars as _cvq
# GB-33 core: a caller may supply the query vector (tier-1 short-message window); else embed(query).
QVEC = _cvq.ContextVar("skv_qvec", default=None)


def _core_flag(name):
    return (os.environ.get(name) or "").strip().lower() in ("1", "on", "true", "yes")


def semantic_events(user_id, query, k=20, tag=None):
    tag = tag or active_tag()
    qv = QVEC.get()
    vec = qv if qv is not None else embed([query], tag)[0]
    hits = STORE.search(tag, account_name(user_id), vec, k=k)
    if _core_flag("SKV_CORE_EVEC") and tag == "mml12":   # GB-33 core: per-event Q/A vectors, max-pool, numpy
        try:
            from app import evec as _ev
            ev = _ev.search(account_name(user_id), vec, k=k)
            if ev is not None:
                hits = _ev.merge(ev, hits, account_name(user_id), k)
        except Exception as e:
            print("[semantic] evec skipped: %s" % type(e).__name__, flush=True)
    return hits, vec


def search_l1(user_id, vec, k=3, tag=None):
    tag = tag or active_tag()
    return STORE.search(tag, account_name(user_id) + "__l1", vec, k=k)


def search_cubes(vec, k=3, tag=None):
    tag = tag or active_tag()
    return STORE.search(tag, "__cubes", vec, k=k)


# ---------------- (re)building ----------------
def _ensure_table(conn, table):
    conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (event_id TEXT PRIMARY KEY, created_at TEXT)")


# ---------------- lazy vectorization ----------------
# memory_config.json key "lazy_vectors" (defaults below):
#   enabled          true  - no vector per message; text saved, vectors made in batches
#   threshold_tokens 2000  - batch once a user's unvectorized text reaches ~2000 tokens (chars/4)
#   idle_s           600   - or once the user has been quiet 10 min (remainder never waits forever)
#   chunk_chars      300   - consecutive turns merged into ~300-char windows, one vector per window
#                            (LoCoMo check: 300 = no loss vs per-turn, 600 loses ~5-10 pts)
#   filler_max_chars 40    - "hi/ok/спасибо" turns get no vector of their own, merged into the window
LAZY_DEFAULTS = {"enabled": True, "threshold_tokens": 2000, "idle_s": 600, "chunk_chars": 300, "filler_max_chars": 40}
_LAST_WRITE = {}
_FILLER = re.compile(r"^(hi|hey|hello|ok|okay|yes|no|thanks|thank you|bye|привет|ок|окей|спасибо|пока|да|нет|понял|ясно|хорошо|угу)[\s!.?,)]*$", re.I)


def lazy_cfg():
    cfg = dict(LAZY_DEFAULTS)
    try:
        cfg.update(json.load(open("/data/skv/memory_config.json")).get("lazy_vectors") or {})
    except Exception:
        pass
    return cfg


def _is_filler(text, maxc):
    q = (text or "").split("\nA:")[0].replace("Q:", "").strip()
    return len(text or "") <= maxc * 2 and (len(q) <= 3 or bool(_FILLER.match(q)))


def _windows(rows, cfg):
    """[(event_id, text)] in order -> [(member_ids_with_vector, window_text, all_ids)]"""
    out, ids, vids, txt = [], [], [], ""
    for eid, t in rows:
        ids.append(eid); txt += (t or "") + "\n"
        if not _is_filler(t, cfg["filler_max_chars"]):
            vids.append(eid)
        if len(txt) >= cfg["chunk_chars"]:
            out.append((vids, txt, ids)); ids, vids, txt = [], [], ""
    if ids:
        out.append((vids, txt, ids))
    return out


def lazy_due(name, rows, cfg):
    if not rows:
        return False
    if sum(len(t or "") for _, t in rows) / 4 >= cfg["threshold_tokens"]:
        return True
    return time.time() - _LAST_WRITE.get(name, 0) >= cfg["idle_s"]


def build_user(tag, fname, threads=None, batch=32, progress=None, max_items=None, force=False):
    """Embed events and L1 of one account db that are missing in this model's index."""
    name = fname[:-3]
    path = os.path.join(BASE_DIR, fname)
    table = MODELS[tag]["table"]
    done = 0
    conn = sqlite3.connect(path, timeout=30)
    try:
        _ensure_table(conn, table)
        try:
            raw_rows = conn.execute(
                f"SELECT e.event_id, e.raw_dialogue, coalesce(e.essence,'') FROM event_metadata e LEFT JOIN {table} v ON e.event_id=v.event_id "
                f"WHERE v.event_id IS NULL AND e.raw_dialogue IS NOT NULL AND e.raw_dialogue != '' AND e.raw_dialogue NOT LIKE '[archived]%'").fetchall()
            from app.gloss_note import headline as _note_head, vector_text as _vector_text
            rows = [(eid, _vector_text(ess, raw) if _note_head(ess) else raw) for eid, raw, ess in raw_rows]
        except sqlite3.OperationalError:
            try:
                rows = conn.execute(
                    f"SELECT e.event_id, e.raw_dialogue FROM event_metadata e LEFT JOIN {table} v ON e.event_id=v.event_id "
                    f"WHERE v.event_id IS NULL AND e.raw_dialogue IS NOT NULL AND e.raw_dialogue != '' AND e.raw_dialogue NOT LIKE '[archived]%'").fetchall()
            except sqlite3.OperationalError:
                rows = []
        try:
            l1 = conn.execute(
                f"SELECT 'l1:' || s.rowid, coalesce(s.topic,'') || ': ' || coalesce(s.summary_text,'') FROM summary_l1 s "
                f"LEFT JOIN {table} v ON v.event_id = 'l1:' || s.rowid WHERE v.event_id IS NULL AND s.summary_text IS NOT NULL").fetchall()
        except sqlite3.OperationalError:
            l1 = []
        if max_items:
            rows = rows[:max_items]
        cfg = lazy_cfg()
        if cfg["enabled"] and rows:
            if force or lazy_due(name, rows, cfg):
                order = {e: i for i, (e, _) in enumerate(conn.execute(
                    "SELECT event_id, rowid FROM event_metadata").fetchall())}
                rows.sort(key=lambda r: order.get(r[0], 0))
                wins = _windows(rows, cfg)
                for i in range(0, len(wins), batch):
                    part = wins[i:i + batch]
                    vecs = embed([w[1] for w in part], tag, threads=threads, batch_size=batch)
                    ids, vv = [], []
                    for (vids, _t, _all), v in zip(part, vecs):
                        for e in vids:
                            ids.append(e); vv.append(v)
                    if ids:
                        STORE.add(tag, name, ids, np.array(vv), save=False)
                    conn.executemany(f"INSERT OR REPLACE INTO {table} (event_id, created_at) VALUES (?, datetime('now'))",
                                     [(e,) for w in part for e in w[2]])
                    done += len(ids)
                STORE.save(tag, name); conn.commit()
            rows = []
        for target, items in ((name, rows), (name + "__l1", l1)):
            for i in range(0, len(items), batch):
                chunk = items[i:i + batch]
                vecs = embed([t for _, t in chunk], tag, threads=threads, batch_size=batch)
                STORE.add(tag, target, [e for e, _ in chunk], vecs, save=False)
                conn.executemany(f"INSERT OR REPLACE INTO {table} (event_id, created_at) VALUES (?, datetime('now'))",
                                 [(e,) for e, _ in chunk])
                done += len(chunk)
                if done % 512 < batch:
                    STORE.save(tag, target)
                    conn.commit()
                if progress:
                    progress(name, done)
            if items:
                STORE.save(tag, target)
                conn.commit()
    finally:
        try:
            from app.search_v2 import flip_active_where_indexed
            flip_active_where_indexed(conn, table)
        except Exception:
            pass
        conn.commit()
        conn.close()
    try:
        from app import evec as _ev
        if _ev.enabled():
            _ev.append_new(name, path)
    except Exception:
        pass
    return done


def build_cubes(tag, threads=None):
    conn = sqlite3.connect(os.path.join(BASE_DIR, "shared_master.db"), timeout=30)
    try:
        rows = conn.execute(
            "SELECT cube_id, coalesce(subject_action_object,'') || '. ' || coalesce(essence,'') || '. ' || coalesce(rules_markdown,'') "
            "FROM cubes_new WHERE status != 'deprecated' AND cube_id NOT LIKE 'cube_const_%'").fetchall()
    finally:
        conn.close()
    if not rows:
        return 0
    vecs = embed([t for _, t in rows], tag, threads=threads)
    STORE.add(tag, "__cubes", [c for c, _ in rows], vecs, save=True)
    return len(rows)


def account_files():
    out = []
    for f in os.listdir(BASE_DIR):
        if f.endswith(".db") and f != "shared_master.db" and "backup" not in f:
            out.append(f)
    # small accounts first, big test archives last
    return sorted(out, key=lambda f: os.path.getsize(os.path.join(BASE_DIR, f)))


def reembed_one(user_id, event_id, text):
    """Replace one event vector. Does not rebuild the index and does not load a second model."""
    tag = active_tag()
    if tag == "bge" or os.path.exists(os.path.join(MODELS[tag]["dir"], "REBUILDING")):
        return False
    if not event_id or text is None:
        return False
    name = account_name(user_id)
    vec = embed([text], tag)
    STORE.add(tag, name, [event_id], vec, save=True)
    conn = sqlite3.connect(os.path.join(BASE_DIR, name + ".db"), timeout=30)
    try:
        _ensure_table(conn, MODELS[tag]["table"])
        conn.execute(
            f"INSERT OR REPLACE INTO {MODELS[tag]['table']} (event_id, created_at) VALUES (?, datetime('now'))",
            (event_id,),
        )
        from app.search_v2 import flip_active_where_indexed
        flip_active_where_indexed(conn, MODELS[tag]["table"])
        conn.commit()
    finally:
        conn.close()
    return True


def add_event_now(user_id, event_id, text, embed_text=None):
    """Embed one new turn right away (API process is the only writer once switched).

    Chunks are written from the full raw text even when the event vector waits.
    embed_text, when set, is the note plus a trimmed raw start. The raw side is
    what the token limit drops. A REBUILDING flag skips both.
    """
    tag = active_tag()
    if tag == "bge" or os.path.exists(os.path.join(MODELS[tag]["dir"], "REBUILDING")):
        return False
    try:
        from app.search_v2 import append_event_chunks
        append_event_chunks(user_id, event_id, text, tag=tag)
    except Exception as exc:
        print("[chunks] write skipped: %s" % type(exc).__name__, flush=True)
    vector = text if embed_text is None else embed_text
    if lazy_cfg()["enabled"]:
        _LAST_WRITE[account_name(user_id)] = time.time()
        return False   # lazy: batch vectorizer picks it up (threshold or idle)
    name = account_name(user_id)
    vec = embed([vector], tag)
    STORE.add(tag, name, [event_id], vec, save=True)
    conn = sqlite3.connect(os.path.join(BASE_DIR, name + ".db"), timeout=30)
    try:
        _ensure_table(conn, MODELS[tag]["table"])
        conn.execute(f"INSERT OR REPLACE INTO {MODELS[tag]['table']} (event_id, created_at) VALUES (?, datetime('now'))", (event_id,))
        from app.search_v2 import flip_active_where_indexed
        flip_active_where_indexed(conn, MODELS[tag]["table"])
        conn.commit()
    finally:
        conn.close()
    return True


def index_archived_bodies(user_id, tag=None):
    """Give an archived marker its vector back from event_archive. Already-purged rows are not stripped again."""
    tag = tag or active_tag()
    if tag not in MODELS:
        return 0
    name = account_name(user_id)
    path = os.path.join(BASE_DIR, name + ".db")
    if not os.path.isfile(path):
        return 0
    table = MODELS[tag]["table"]
    conn = sqlite3.connect(path, timeout=30)
    try:
        _ensure_table(conn, table)
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_archive'").fetchone():
            return 0
        rows = conn.execute(
            "SELECT e.event_id, a.body_z FROM event_metadata e "
            "JOIN event_archive a ON a.event_id=e.event_id "
            "LEFT JOIN %s v ON v.event_id=e.event_id "
            "WHERE v.event_id IS NULL AND e.raw_dialogue LIKE '[archived]%%' AND a.body_z IS NOT NULL" % table
        ).fetchall()
        from app.search_v2 import event_text, flip_active_where_indexed
        items = []
        for eid, blob in rows:
            text = event_text("[archived]", "", blob)
            if text:
                items.append((eid, text))
        if not items:
            return 0
        vecs = embed([t for _, t in items], tag)
        STORE.add(tag, name, [e for e, _ in items], vecs, save=True)
        conn.executemany(
            "INSERT OR REPLACE INTO %s (event_id, created_at) VALUES (?, datetime('now'))" % table,
            [(e,) for e, _ in items],
        )
        flip_active_where_indexed(conn, table)
        conn.commit()
        return len(items)
    finally:
        conn.close()


def build_pending_all(tag=None, force=False):
    tag = tag or active_tag()
    n = 0
    for f in account_files():
        n += build_user(tag, f, force=force)
    return n


if __name__ == "__main__":
    # python -m app.semantic [tag]  -> full (re)embed with progress file
    import sys
    tag = sys.argv[1] if len(sys.argv) > 1 else "mml12"
    d = MODELS[tag]["dir"]
    os.makedirs(d, exist_ok=True)
    flag = os.path.join(d, "REBUILDING")
    open(flag, "w").write(str(time.time()))
    prog_path = os.path.join(d, "progress.json")
    state = {"tag": tag, "started": time.strftime("%Y-%m-%d %H:%M:%S"), "accounts": {}, "status": "running"}
    t0 = time.time()

    def progress(name, done):
        state["accounts"][name] = done
        state["elapsed_s"] = round(time.time() - t0, 1)
        with open(prog_path + ".tmp", "w") as f:
            json.dump(state, f)
        os.replace(prog_path + ".tmp", prog_path)

    try:
        for f in account_files():
            n = build_user(tag, f, threads=1, progress=progress)
            progress(f[:-3], n)
            print(f"[reembed] {f}: {n}", flush=True)
        state["cubes"] = build_cubes(tag, threads=1)
        # catch turns that arrived meanwhile
        for f in account_files():
            build_user(tag, f, threads=1)
        state["status"] = "done"
    except Exception as exc:
        state["status"] = "error: " + str(exc)
        raise
    finally:
        progress("_end", 0)
        try:
            os.remove(flag)
        except OSError:
            pass


# ---------------- supersede ----------------
def _event_times(user_id, ids):
    out = {}
    if not ids:
        return out
    path = os.path.join(BASE_DIR, account_name(user_id) + ".db")
    try:
        conn = sqlite3.connect(path, timeout=10)
        q = "SELECT event_id, time_str FROM event_metadata WHERE event_id IN (%s)" % ",".join("?" * len(ids))
        for eid, ts in conn.execute(q, ids):
            out[eid] = ts or ""
        conn.close()
    except Exception:
        pass
    for eid in ids:  # remember_<ns> ids carry a precise stamp
        tail = eid.rsplit("_", 1)[-1]
        if tail.isdigit() and len(tail) >= 18:
            out[eid] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(tail) / 1e9)) + "." + tail[-9:]
    return out


def supersede(user_id, ranked_ids, threshold=0.8, window=10, tag=None):
    """Newer fact on the same subject ranks above the older one.
    Returns (new_order, {older_id: newer_id})."""
    tag = tag or active_tag()
    head = list(ranked_ids[:window])
    if len(head) < 2:
        return list(ranked_ids), {}
    vec_of = {}
    with STORE.lock:
        e = STORE._load(tag, account_name(user_id))
        if e:
            inidx = [i for i in head if i in e["pos"]]
            if inidx:
                for i, v in zip(inidx, e["index"].get_items([e["pos"][i] for i in inidx])):
                    vec_of[i] = np.asarray(v, dtype=np.float32)
    missing = [i for i in head if i not in vec_of]
    if missing:  # fresh turns not embedded yet: embed their text now (few items)
        try:
            conn = sqlite3.connect(os.path.join(BASE_DIR, account_name(user_id) + ".db"), timeout=10)
            q = "SELECT event_id, raw_dialogue FROM event_metadata WHERE event_id IN (%s)" % ",".join("?" * len(missing))
            rows = conn.execute(q, missing).fetchall()
            conn.close()
            if rows:
                for (i, _t), v in zip(rows, embed([t for _, t in rows], tag)):
                    vec_of[i] = v
        except Exception:
            pass
    have = [i for i in head if i in vec_of]
    if len(have) < 2:
        return list(ranked_ids), {}
    vecs = np.stack([vec_of[i] for i in have])
    vecs /= np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9)
    sims = vecs @ vecs.T
    times = _event_times(user_id, have)
    order = list(head)
    by = {}
    for a in range(len(have)):
        for b in range(len(have)):
            if a == b or sims[a, b] < threshold:
                continue
            older, newer = have[a], have[b]
            if times.get(older, "") and times.get(newer, "") and times[older] < times[newer]:
                by.setdefault(older, newer)
    for older, newer in by.items():
        if order.index(older) < order.index(newer):
            order.remove(older)
            order.insert(order.index(newer) + 1, older)
    return order + list(ranked_ids[window:]), by


# ---------------- forget (soft delete) ----------------
def mark_forgotten(user_id, ids, restore=False, tag=None):
    tag = tag or active_tag()
    if tag == "bge":
        return
    with STORE.lock:
        e = STORE._load(tag, account_name(user_id))
        if not e:
            return
        for i in ids:
            if i in e["pos"]:
                try:
                    if restore:
                        e["index"].unmark_deleted(e["pos"][i])
                    else:
                        e["index"].mark_deleted(e["pos"][i])
                except RuntimeError:
                    pass
        e["dirty"] = True
        STORE.save(tag, account_name(user_id))


def purge_vectors(user_id, ids):
    """Permanently drop vectors of purged events from every model's index (overwrite + delete + unmap)."""
    name = account_name(user_id)
    ids = set(ids)
    done = 0
    for tag, m in MODELS.items():
        with STORE.lock:
            try:
                e = STORE._load(tag, name)
            except Exception as exc:
                print(f"[purge] {tag} index load failed: {exc}", flush=True)
                continue
            if not e:
                continue
            filler = np.zeros((1, m["dim"]), dtype=np.float32)
            filler[0, 0] = 1.0
            hit = False
            for eid in ids:
                pos = e["pos"].pop(eid, None)
                if pos is None:
                    continue
                try:
                    e["index"].unmark_deleted(pos)
                except RuntimeError:
                    pass
                try:
                    e["index"].add_items(filler, np.array([pos]))   # overwrite the stored vector
                    e["index"].mark_deleted(pos)
                except RuntimeError:
                    pass
                e["ids"][pos] = "__purged__"
                hit = True
                done += 1
            if hit:
                e["dirty"] = True
                STORE.save(tag, name)
    return done
