"""Shared recall_later storage, progress, and LLM helpers. Bodies moved unchanged."""
import json, re, secrets, threading, time
from app import shelves as _sh
from app.memory_v2 import clip, config, est_tokens, mask_text, norm_date

_LOCK = threading.Lock()

def _conn(uid):
    c = _sh.connect(uid)
    c.execute("""CREATE TABLE IF NOT EXISTS recall_later (
                 job_id TEXT PRIMARY KEY, query TEXT, status TEXT, created_at REAL,
                 created_n INTEGER, ready_at REAL, delivered_at REAL, lines_json TEXT,
                 expanded_json TEXT, cost_rub REAL, error TEXT)""")
    c.execute("CREATE TABLE IF NOT EXISTS recall_later_state (id INTEGER PRIMARY KEY CHECK (id=1), n INTEGER)")
    cols = {r[1] for r in c.execute("PRAGMA table_info(recall_later)")}
    for col, decl in (
        ("report_json", "TEXT"),
        ("steps_json", "TEXT"),
        ("progress", "TEXT"),
        ("steps_n", "INTEGER"),
        ("search_as_json", "TEXT"),
        ("cost_cap", "REAL"),
        ("since", "TEXT"),
        ("until", "TEXT"),
        ("exclude_event", "TEXT"),
    ):
        if col not in cols:
            c.execute(f"ALTER TABLE recall_later ADD COLUMN {col} {decl}")
    c.commit()
    return c


def _n(c):
    r = c.execute("SELECT n FROM recall_later_state WHERE id=1").fetchone()
    return r[0] if r else 0


def _llm(messages, max_tokens):
    from app import memory_v2_llm as L
    import os, urllib.request
    cfg = config()
    model = cfg.get("recall_later_model") or cfg.get("llm_model") or "meta-llama/llama-3.1-8b-instruct"
    mode = str(cfg.get("recall_later_reasoning", "retry") or "retry").lower()
    total = 0.0
    for attempt in (0, 1):
        body = {"model": model, "messages": messages, "temperature": 0.1, "max_tokens": max_tokens}
        if mode == "off" or attempt == 1:
            body["reasoning"] = {"enabled": False}
        req = urllib.request.Request(
            L.URL,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + os.environ.get("POLZA_KEY", "")},
        )
        try:
            with urllib.request.urlopen(req, timeout=float(cfg.get("recall_later_llm_timeout", 60) or 60)) as r:
                d = json.loads(r.read())
        except Exception as e:
            # v3: a slow reasoning call (timeout) is retried once with reasoning disabled (recall_later_timeout_retry)
            if attempt == 0 and str(cfg.get("recall_later_timeout_retry", True)).lower() not in ("0", "false", "off", "no") \
                    and ("timed out" in str(e).lower() or "timeout" in type(e).__name__.lower()):
                print(f"[recall_later] llm timeout, retry without reasoning", flush=True)
                continue
            raise
        u = d.get("usage") or {}
        cost = u.get("cost_rub", d.get("cost_rub", u.get("cost", d.get("cost")))) or 0
        total += float(cost or 0)
        L._log({"ts": time.time(), "job": "recall_later", "model": model,
                "prompt": u.get("prompt_tokens", 0), "completion": u.get("completion_tokens", 0),
                "cost_rub": cost, "attempt": attempt})
        ch = d["choices"][0]
        content = (ch.get("message") or {}).get("content") or ""
        # Reasoning models can burn all max_tokens on hidden reasoning -> empty content.
        # mode "retry" (default): repeat once with reasoning disabled; "legacy": old behaviour.
        if content.strip() or mode != "retry" or attempt == 1:
            return content, total, model
    return content, total, model


def _json(s):
    if not s:
        return {}
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    a, b = s.find("{"), s.rfind("}")
    if a >= 0 and b > a:
        chunk = s[a:b + 1]
        try:
            return json.loads(chunk)
        except Exception:
            m2 = re.search(r"\{[\s\S]*?\"action\"[\s\S]*?\}", chunk)
            if m2:
                try:
                    return json.loads(m2.group(0))
                except Exception:
                    pass
    return {}


def _set_progress(uid, jid, text, **extra):
    c = _conn(uid)
    try:
        c.execute("UPDATE recall_later SET progress=? WHERE job_id=?", (str(text)[:240], jid))
        if "steps_n" in extra:
            c.execute("UPDATE recall_later SET steps_n=? WHERE job_id=?", (int(extra["steps_n"]), jid))
        c.commit()
    finally:
        c.close()


def _clip_obs(obs, budget=3500):
    """Keep newest observations within a token budget for the agent prompt."""
    kept, used = [], 0
    for o in reversed(obs):
        t = est_tokens(o)
        if kept and used + t > budget:
            break
        kept.append(o)
        used += t
    kept.reverse()
    return kept


def _fmt_lens(out, cap=1200):
    """Compact lens/search result for the agent."""
    if not out:
        return "пусто"
    clusters = out.get("clusters") or []
    lines = [f"terms={out.get('terms')}; hits={out.get('total_hits')}; clusters={out.get('clusters_total')}; more={out.get('more_cursor')}"]
    for i, cl in enumerate(clusters[:5]):
        center = cl.get("center") or cl.get("event") or {}
        eid = center.get("event_id") or cl.get("event_id") or ""
        date = norm_date(center.get("date") or center.get("time_str") or cl.get("period") or "")[:10]
        preview = mask_text(clip(center.get("text") or cl.get("preview") or cl.get("summary") or "", 70))
        l1 = mask_text(clip(cl.get("l1") or "", 40))
        l2 = mask_text(clip(cl.get("l2") or "", 40))
        mt = center.get("match_type") or cl.get("match_type") or ""
        lines.append(f"C{i+1} [{mt}] {date} id={eid} :: {preview}")
        if l1:
            lines.append(f"  L1: {l1}")
        if l2:
            lines.append(f"  L2: {l2}")
        for side in ("before", "after"):
            for n in (cl.get(side) or [])[:2]:
                lines.append(
                    f"  {side}: {norm_date(n.get('date') or n.get('time_str') or '')[:10]} "
                    f"{n.get('event_id','')} :: {mask_text(clip(n.get('text') or '', 40))}"
                )
    return clip("\n".join(lines), max(200, cap // 4))


def _collect_ids(obs_text):
    return set(re.findall(r"[\w.+@-]+::[\w.:-]+", obs_text or "")) | set(
        re.findall(r"\bid=([\w.+@-]+::[\w.:-]+)", obs_text or "")
    )


def _lens_search(uid, query, cursor=0, focus_event_id=None):
    from app import memory_v2_lens as lens
    budget = int(config().get("budgets", {}).get("lens", 1500) or 1500)
    return lens.lens(uid, query, budget=budget, focus_event_id=focus_event_id,
                     radius=2, offset=int(cursor or 0))

def _job_cost_cap(row_cap, cap):
    """A per-job cap (the recall component) can only lower the account cap. NULL keeps the account cap."""
    if row_cap is None:
        return cap
    try:
        return min(float(cap), float(row_cap))
    except (TypeError, ValueError):
        return cap

