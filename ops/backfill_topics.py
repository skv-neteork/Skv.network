#!/usr/bin/env python3
"""T93-TOPICS offline backfill: stamp topics on existing events of ONE shelf database.

Run it on a COPY of the shelf db first. Default is a dry run (nothing is written).

  PYTHONPATH=src python3 ops/backfill_topics.py --db /tmp/copy.db                 # dry run, rules + links only
  PYTHONPATH=src python3 ops/backfill_topics.py --db /tmp/copy.db --apply         # write to the copy
  ... --llm-api deepseek --confirm-send                                           # pass 2, sends redacted snippets to the API

Pass 1 (no network): folder triggers from board_items (the same rule as board._trigger_project) and one round of
propagation over event_links. Pass 2 (only with --llm-api and --confirm-send): batch labelling of the rest through
an external API. The API key is read from an environment variable (--key-env) and is never printed or stored.
No ML runs here. Refuses to touch /data/skv/metadata_store unless --allow-prod is given.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.request
from collections import Counter, defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

PROD_DIR = "/data/skv/metadata_store"
DEFAULT_TOPICS = ("skv", "tires", "rims", "surgery", "personal")
SKIP_PREFIX = ("cube_const_", "CUBE_")
PROVIDERS = {
    "deepseek": {"url": "https://api.deepseek.com/chat/completions", "model": "deepseek-chat", "key_env": "DEEPSEEK_API_KEY"},
    "gemini": {"url": "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent", "model": "gemini-2.0-flash", "key_env": "GEMINI_API_KEY"},
}
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_LONGNUM = re.compile(r"\d[\d\s().-]{8,}\d")
_SECRET = re.compile(r"\b(?:sk|pk|ghp|xox[bap]|AIza)[-_A-Za-z0-9]{12,}\b")
_URL = re.compile(r"https?://\S+")


def redact(text):
    s = _EMAIL.sub("<email>", text or "")
    s = _SECRET.sub("<key>", s)
    s = _URL.sub("<url>", s)
    return _LONGNUM.sub("<num>", s)


def _cols(conn, table):
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.Error:
        return set()


def folder_tables(conn):
    """slug -> trigger tokens, the same sources board._trigger_project uses."""
    try:
        from app import board
        trig_of = board._triggers_of
        skv_t, tire_t = list(getattr(board, "_SKV_TRIGGERS", ())), list(getattr(board, "_TIRE_TRIGGERS", ()))
    except Exception:
        trig_of, skv_t, tire_t = (lambda body: ()), [], []
    tables = {}
    if not _cols(conn, "board_items"):
        return tables
    for slug, body in conn.execute(
        "SELECT project, body FROM board_items WHERE kind='folder' AND coalesce(removed,0)=0"
    ):
        slug = (slug or "").strip().lower()
        if not slug:
            continue
        toks = list(trig_of(body or ""))
        if slug == "skv":
            toks += skv_t
        if slug == "tires":
            toks += tire_t
        tables[slug] = toks
    return tables


def rule_topic(text, tables):
    low = (text or "").lower()
    best = []
    for slug, toks in tables.items():
        paths = [t for t in toks if t.startswith("/")]
        keys = [t for t in toks if not t.startswith("/")]
        ph = sum(1 for p in paths if p.lower() in low)
        kh = sum(1 for k in keys if k.lower() in low)
        if ph >= 1 or kh >= 2:
            best.append((ph * 10 + kh, slug))
    if not best:
        return ""
    best.sort(reverse=True)
    if len(best) > 1 and best[0][0] == best[1][0]:
        return ""
    return best[0][1]


def propagate(conn, assigned, pending):
    """One round: an unassigned event takes the topic its event_links neighbours agree on (>= 2 votes, unique top)."""
    if not _cols(conn, "event_links"):
        return {}
    known = dict(assigned)
    try:
        for eid, raw in conn.execute("SELECT event_id, topics_json FROM event_metadata WHERE turn_mode IS NOT NULL"):
            vals = [v for v in json.loads(raw or "[]") if isinstance(v, str) and v and v != "general"]
            if vals:
                known.setdefault(eid, vals[0])
    except Exception:
        pass
    votes = defaultdict(Counter)
    want = set(pending)
    cols = _cols(conn, "event_links")
    ncol = "coalesce(n,1)" if "n" in cols else "1"
    for src, dst, n in conn.execute("SELECT src, dst, %s FROM event_links" % ncol):
        if src in want and dst in known:
            votes[src][known[dst]] += max(1, int(n or 1))
        if dst in want and src in known:
            votes[dst][known[src]] += max(1, int(n or 1))
    out = {}
    for eid, cnt in votes.items():
        top = cnt.most_common(2)
        if top[0][1] >= 2 and (len(top) == 1 or top[0][1] > top[1][1]):
            out[eid] = top[0][0]
    return out


def build_prompt(batch, topics):
    lines = ["Label each event with exactly one topic from: %s, general." % ", ".join(topics),
             "Answer with ONE JSON object mapping the event number to the topic, nothing else.", ""]
    for i, (_eid, text) in enumerate(batch, 1):
        lines.append("%d: %s" % (i, redact(text)[:400].replace("\n", " ")))
    return "\n".join(lines)


def llm_complete(provider, key, prompt, model=""):
    """One chat call. Returns the answer text. Network only; the key goes in a header and is never logged."""
    cfg = PROVIDERS[provider]
    model = model or cfg["model"]
    if provider == "gemini":
        req = urllib.request.Request(
            cfg["url"] % model,
            data=json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode(),
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode())
        return data["candidates"][0]["content"]["parts"][0]["text"]
    req = urllib.request.Request(
        cfg["url"],
        data=json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0}).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read().decode())
    return data["choices"][0]["message"]["content"]


def parse_labels(answer, batch, allowed):
    m = re.search(r"\{.*\}", answer or "", re.S)
    if not m:
        return {}
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return {}
    out = {}
    for k, v in obj.items():
        try:
            idx = int(str(k).strip().rstrip(":")) - 1
        except ValueError:
            continue
        t = str(v or "").strip().lower().lstrip("#")
        if 0 <= idx < len(batch) and t in allowed and t != "general":
            out[batch[idx][0]] = t
    return out


def load_untagged(conn, limit):
    has_mode = "turn_mode" in _cols(conn, "event_metadata")
    where = "turn_mode IS NULL AND " if has_mode else ""
    sql = ("SELECT event_id, coalesce(essence,''), coalesce(raw_dialogue,'') FROM event_metadata WHERE " + where +
           "coalesce(raw_dialogue,'') != '' ORDER BY rowid")
    rows = []
    for eid, essence, raw in conn.execute(sql):
        if str(eid).startswith(SKIP_PREFIX) or "::cube_" in str(eid):
            continue
        rows.append((eid, (essence + "\n" + raw)[:1500]))
        if limit and len(rows) >= limit:
            break
    return rows


def run(args, complete=None):
    complete = complete or llm_complete
    path = os.path.abspath(args.db)
    if path.startswith(PROD_DIR) and not args.allow_prod:
        print("refused: %s is the production store; run on a copy or pass --allow-prod" % PROD_DIR)
        return {"error": "prod_refused"}
    if not os.path.isfile(path):
        print("no such db: %s" % path)
        return {"error": "no_db"}
    uri = "file:%s?mode=%s" % (path, "rw" if args.apply else "ro")
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    report = {"db": os.path.basename(path), "apply": bool(args.apply), "untagged": 0, "rules": 0, "links": 0, "llm": 0,
              "llm_candidates": 0, "by_topic": {}, "llm_sent": False}
    try:
        if args.apply:
            from app import topics
            topics.ensure_schema(conn)
            conn.commit()
        rows = load_untagged(conn, args.limit)
        report["untagged"] = len(rows)
        tables = folder_tables(conn)
        allowed = set(DEFAULT_TOPICS) | set(tables)
        assigned, source = {}, {}
        for eid, text in rows:
            t = rule_topic(text, tables)
            if t:
                assigned[eid], source[eid] = t, "rule"
        report["rules"] = len(assigned)
        pending = [eid for eid, _ in rows if eid not in assigned]
        linked = propagate(conn, assigned, pending)
        for eid, t in linked.items():
            assigned[eid], source[eid] = t, "link"
        report["links"] = len(linked)
        rest = [(eid, text) for eid, text in rows if eid not in assigned]
        report["llm_candidates"] = len(rest)
        if args.llm_api and rest:
            if not args.confirm_send:
                print("pass 2 skipped: %d events would be sent to %s; add --confirm-send to send redacted snippets" % (len(rest), args.llm_api))
            else:
                key = os.environ.get(args.key_env or PROVIDERS[args.llm_api]["key_env"], "")
                if not key:
                    print("pass 2 skipped: environment variable for the API key is empty")
                else:
                    report["llm_sent"] = True
                    todo = rest[: args.max_llm]
                    for i in range(0, len(todo), args.batch):
                        batch = todo[i:i + args.batch]
                        try:
                            ans = complete(args.llm_api, key, build_prompt(batch, sorted(allowed)), args.model)
                        except Exception as exc:
                            print("batch %d failed: %s" % (i // args.batch, type(exc).__name__))
                            continue
                        for eid, t in parse_labels(ans, batch, allowed).items():
                            assigned[eid], source[eid] = t, "llm"
                            report["llm"] += 1
        report["by_topic"] = dict(Counter(assigned.values()))
        report["sample"] = [{"event_id": e, "topic": t, "via": source[e]} for e, t in list(assigned.items())[:10]]
        if args.apply and assigned:
            from app import topics
            n = 0
            for eid, t in assigned.items():
                if topics.stamp_event(conn, eid, "work", [t], "", False):
                    n += 1
                    if args.learn_lexicon and source[eid] != "link":
                        text = dict(rows).get(eid, "")
                        topics.learn_topics("", text, [t], conn=conn)
                if n % 200 == 0:
                    conn.commit()
            conn.commit()
            report["stamped"] = n
    finally:
        conn.close()
    print(json.dumps({k: v for k, v in report.items() if k != "sample"}, ensure_ascii=False))
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", required=True, help="shelf database file (use a copy)")
    ap.add_argument("--apply", action="store_true", help="write stamps; default is a dry run")
    ap.add_argument("--limit", type=int, default=0, help="max untagged events to look at (0 = all)")
    ap.add_argument("--llm-api", choices=sorted(PROVIDERS), default="", help="pass 2 provider")
    ap.add_argument("--confirm-send", action="store_true", help="really send redacted snippets to the API")
    ap.add_argument("--key-env", default="", help="environment variable holding the API key")
    ap.add_argument("--model", default="")
    ap.add_argument("--batch", type=int, default=20)
    ap.add_argument("--max-llm", type=int, default=2000, help="cap on events sent in pass 2")
    ap.add_argument("--learn-lexicon", action="store_true", help="also learn topic_lexicon tokens from rule/LLM labels")
    ap.add_argument("--allow-prod", action="store_true")
    ap.add_argument("--report", default="", help="write the JSON report here")
    args = ap.parse_args(argv)
    res = run(args)
    return 2 if res.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
