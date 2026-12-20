"""Delayed recall ('вспомнилось позже' / deep_search).

POST /memory/recall_later {user_id, query} queues a background job:
  cheap LLM agent on the server runs 5–30 lens/search/focus steps,
  writes a report WITH sources (ids, dates, notes), stores it,
  delivers once later in /memory as 'remembered' (after recall_later_delay),
  and is always available via GET /memory/recall_later/{job_id}.

Trigger: agent requests deep_search, or fast /search returns no_confident_match.

Config: recall_later_enabled, recall_later_tokens (400), recall_later_delay (3),
recall_later_model (falls back to llm_model), recall_later_max_cost_rub (3.0),
recall_later_max_steps (15, clamped 5..30), recall_later_min_steps (5),
recall_later_format ('substrate' default: report = ranked evidence events with verbatim
text, ids, dates, neighbour turns, why/missing notes, no answer; 'answer' = legacy _run_answer),
recall_later_plan / recall_later_q2s_seed / recall_later_agent_steps (6) / recall_later_min_agent_steps (1) /
recall_later_evidence_k (8) / recall_later_context_radius (1) for substrate mode,
recall_later_reasoning ('retry' default: on empty LLM content retry once with
reasoning disabled; 'off': always disable reasoning; 'legacy': no handling).
"""
import json, re, secrets, threading, time
from app import shelves as _sh
from app.memory_v2 import clip, config, est_tokens, mask_text, norm_date
from .store import (
    _LOCK, _conn, _n, _llm, _json, _set_progress, _clip_obs, _fmt_lens,
    _collect_ids, _lens_search, _job_cost_cap,
)
from .answer import _SYSTEM, _seed_searches, _report_from_obs, _run_answer, _finalize_report
from .substrate import (
    keep_agent_forms, _SUB_SYSTEM, _PLAN_SYSTEM, _PLAN_SYSTEM_V2,
    _LANG_TXT, _lang, _cfg_bool, _plan,
    _q2s_list, _lens_ids, _preview_rows, _LNAME,
    _ML, _mem_langs, _base_qs, _base_q,
    _QUOTE_RX, _verbatim_scan, _RECENT_RX, _by_recency,
    _recent_scan, _recency_lists, _Pool, _INFER_RX,
    _no_infer, _win, _cap_evidence, judge_keep_direct,
    _job_allow, _substrate, _run_substrate, _substrate_block,
)











def _sa_clean(search_as, query=""):
    """Agent statement forms. q2s.sanitize plus mask only. The model must not rewrite them."""
    try:
        from app import q2s
        fs = q2s.sanitize(search_as, query)
    except Exception:
        fs = []
    return [mask_text(f)[:160] for f in fs if f][:3]






def submit(uid, query, search_as=None, cost_cap=None, since=None, until=None, exclude_event=None):
    # mask_text misses "password is <token>". Scrub before the row is written.
    try:
        from app.spontaneous_recall import scrub
        query = scrub(query)
        if search_as:
            search_as = [scrub(x) if isinstance(x, str) else x for x in search_as]
    except Exception:
        pass
    query = mask_text((query or "").strip())[:500]
    if len(query) < 2:
        raise ValueError("query required")
    sa = _sa_clean(search_as, query) if search_as else []
    cap_v = None
    if cost_cap is not None and cost_cap != "":
        try:
            cap_v = float(cost_cap)
        except (TypeError, ValueError):
            cap_v = None
    jid = "rl_" + secrets.token_hex(8)
    c = _conn(uid)
    try:
        if c.execute(
            "SELECT COUNT(*) FROM recall_later WHERE status IN ('queued','running') AND created_at > ?",
            (time.time() - 900,),
        ).fetchone()[0] >= 3:
            raise OverflowError("too many recall_later jobs running")
        since_v = str(since or "").strip()[:10] or None
        until_v = str(until or "").strip()[:10] or None
        if since_v and not until_v:
            until_v = since_v
        if until_v and not since_v:
            since_v = until_v
        ex_v = str(exclude_event or "").strip()[:120] or None
        c.execute(
            "INSERT INTO recall_later (job_id, query, status, created_at, created_n, progress, steps_n, search_as_json, cost_cap, since, until, exclude_event) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (jid, query, "queued", time.time(), _n(c), "queued", 0, json.dumps(sa, ensure_ascii=False) if sa else None, cap_v, since_v, until_v, ex_v),
        )
        c.commit()
    finally:
        c.close()
    threading.Thread(target=run, args=(uid, jid), daemon=True).start()
    return jid






def get(uid, jid):
    c = _conn(uid)
    try:
        cols = ("job_id", "query", "status", "created_at", "ready_at", "delivered_at",
                "lines_json", "expanded_json", "cost_rub", "error", "report_json",
                "steps_json", "progress", "steps_n", "search_as_json")
        r = c.execute(
            "SELECT %s FROM recall_later WHERE job_id=?" % ",".join(cols), (jid,)
        ).fetchone()
        if not r:
            return None
        d = dict(zip(cols, r))
        try:
            d["search_as"] = json.loads(d.pop("search_as_json") or "[]")
        except Exception:
            d["search_as"] = []
        if not d["search_as"]:
            d.pop("search_as")
        for k in ("lines_json", "expanded_json", "report_json", "steps_json"):
            try:
                d[k.replace("_json", "")] = json.loads(d.pop(k) or ("[]" if "steps" in k or "lines" in k or "expanded" in k else "{}"))
            except Exception:
                d[k.replace("_json", "")] = d.pop(k)
        return d
    finally:
        c.close()


def for_recall(uid, cfg):
    """Called on every /memory recall: counts recalls, returns a 'remembered' section for ready jobs past the delay."""
    if not cfg.get("recall_later_enabled", True):
        return ""
    delay = int(cfg.get("recall_later_delay", 3))
    budget = int(cfg.get("recall_later_tokens", 400) or 400)
    with _LOCK:
        c = _conn(uid)
        try:
            n = _n(c) + 1
            c.execute("INSERT OR REPLACE INTO recall_later_state (id, n) VALUES (1, ?)", (n,))
            rows = c.execute(
                "SELECT job_id, query, lines_json, report_json FROM recall_later "
                "WHERE status='done' AND delivered_at IS NULL AND ? - created_n >= ? ORDER BY created_at",
                (n, delay),
            ).fetchall()
            L, used, sent = [], 0, []
            for jid, q, lj, rj in rows:
                try:
                    rep = json.loads(rj or "{}")
                except Exception:
                    rep = {}
                if rep.get("format") == "substrate":
                    block = _substrate_block(q, rep, budget - used)
                    cost_t = est_tokens("\n".join(block))
                    if L and used + cost_t > budget:
                        break
                    L += block
                    used += cost_t
                    sent.append(jid)
                    continue
                ls = rep.get("lines") or json.loads(lj or "[]")
                summary = (rep.get("summary") or "").strip()
                block = [f"Вспомнилось по запросу «{clip(q, 20)}»:"]
                if summary:
                    block.append(summary)
                block += ([f"- {l.get('text')} [{l.get('id')}]" for l in ls if l.get("text")]
                          or (["- ничего надёжного не нашлось"] if not summary else []))
                srcs = rep.get("sources") or []
                if srcs:
                    block.append("источники: " + ", ".join(
                        f"{s.get('id')} ({s.get('date') or '?'})" for s in srcs[:5]
                    ))
                cost_t = est_tokens("\n".join(block))
                if L and used + cost_t > budget:
                    break
                L += block
                used += cost_t
                sent.append(jid)
            for jid in sent:
                c.execute("UPDATE recall_later SET delivered_at=? WHERE job_id=?", (time.time(), jid))
            c.commit()
        finally:
            c.close()
    return clip("\n".join(L), budget) if L else ""


def jobs(uid, limit=20):
    c = _conn(uid)
    try:
        cols = ("job_id", "query", "status", "created_at", "ready_at", "delivered_at",
                "lines_json", "expanded_json", "cost_rub", "error", "report_json",
                "progress", "steps_n")
        out = []
        for r in c.execute(
            "SELECT %s FROM recall_later ORDER BY created_at DESC LIMIT ?" % ",".join(cols),
            (limit,),
        ):
            d = dict(zip(cols, r))
            for k in ("lines_json", "expanded_json", "report_json"):
                key = k.replace("_json", "")
                try:
                    d[key] = json.loads(d.pop(k) or ("[]" if key != "report" else "{}"))
                except Exception:
                    d[key] = d.pop(k)
            out.append(d)
        return out
    finally:
        c.close()


# ---------------- 2026-11-02 SUBSTRATE mode ----------------
# Deferred search returns evidence for the calling agent, never an answer.


def run(uid, jid):
    fmt = str(config().get("recall_later_format", "substrate") or "substrate").lower()
    if fmt == "answer":
        return _run_answer(uid, jid)
    return _run_substrate(uid, jid)


