# Memory pyramid map moved unchanged from v7_core.
import logging
import os
from typing import List

logger = logging.getLogger("app.routers.v7_core")

def build_memory_map(user_id: str, step: int = 0) -> str:
    """Memory Pyramid for external agents — 4 non-overlapping layers.

    Layers (no content reuse between them):
      1. Raw      — recent dialogues WITHOUT >>> lines (those go to Critical)
      2. L1       — topic summaries from summary_l1 only
      3. L2       — user profile / map from summary_l2 only
      4. Critical — only lines containing >>> (never compressed away)

    step=0  → full map (Raw + L1 + L2 + Critical)
    step>0  → short map (L1 compact + L2 compact + Critical + agent hint)

    Char budgets (~4 chars/token):
      full:  raw[:8000], l1[:8000], l2[:40000], crit[:2000]
      short: l2[:4000], crit[:2000]
    """
    import sqlite3
    import json as _json

    AGENT_HINT = (
        "\n💡 NEED MORE DATA?\n"
        "• searchMemory tool (POST /api/v7/memory) — hybrid HNSW+FTS5 search by query\n"
        "• GET /api/v7/event/{id} — full event text by event_id from search results"
    )

    try:
        from app.account_memory import account_db_name as _adb
        db_name = _adb(user_id)
    except Exception:
        db_name = user_id.replace("@", "").replace(".", "")
    db_path = f"/data/skv/metadata_store/{db_name}.db"
    if not os.path.exists(db_path):
        db_name = user_id.replace("@", "").replace(".", "")
        db_path = f"/data/skv/metadata_store/{db_name}.db"

    if not os.path.exists(db_path):
        return "No memory yet." + AGENT_HINT

    full = step == 0
    parts: List[str] = []
    try:
        from app import memory_v2 as _mv2
        _ord = "rowid" if _mv2.config().get("legacy_rowid_order", True) else "event_id"
    except Exception:
        _ord = "event_id"

    try:
        with sqlite3.connect(db_path, timeout=10) as conn:
            cur = conn.cursor()

            # ── 4. CRITICAL first (collect set so Raw can exclude these lines) ──
            cur.execute(
                "SELECT time_str, raw_dialogue FROM event_metadata "
                "WHERE raw_dialogue LIKE '%>>>%' ORDER BY " + _ord + " DESC LIMIT 30"
            )
            crit: List[str] = []
            crit_line_set: set = set()
            for time_str, raw_text in cur.fetchall():
                if not raw_text:
                    continue
                for line in raw_text.split("\n"):
                    stripped = line.strip()
                    if ">>>" in stripped and stripped not in crit_line_set:
                        crit_line_set.add(stripped)
                        crit.append(f"[{time_str or '?'}] {stripped}")

            # ── 1. RAW (full only) — dialogues without >>> / L1-debug noise ──
            if full:
                cur.execute(
                    """SELECT essence, raw_dialogue FROM event_metadata
                       WHERE raw_dialogue IS NOT NULL
                         AND raw_dialogue NOT LIKE '%Выяснилось%'
                         AND raw_dialogue NOT LIKE '%Принято решение%'
                       ORDER BY """ + _ord + """ DESC LIMIT 40"""
                )
                raw: List[str] = []
                seen_raw: set = set()
                for essence, dialogue in cur.fetchall():
                    # Strip Critical (>>>) from BOTH essence and dialogue —
                    # >>> content lives only in the Critical layer (no overlap)
                    essence_str = "\n".join(
                        ln for ln in (essence or "").split("\n") if ">>>" not in ln
                    ).strip()
                    dialogue_lines = [
                        ln for ln in (dialogue or "").split("\n") if ">>>" not in ln
                    ]
                    dialogue_str = "\n".join(dialogue_lines).strip()
                    if not dialogue_str and not essence_str:
                        continue  # pure-Critical event → skip in Raw
                    # Tail keeps latest turn context
                    tail = dialogue_str[-800:] if len(dialogue_str) > 800 else dialogue_str
                    if essence_str and tail and essence_str not in tail:
                        text = (
                            f"{essence_str}\n…{tail}"
                            if len(dialogue_str) > 800
                            else f"{essence_str}\n{tail}"
                        )
                    else:
                        text = essence_str or tail
                    text = text.strip()
                    if text and ">>>" not in text and text not in seen_raw:
                        seen_raw.add(text)
                        raw.append(text)
                if raw:
                    parts.append("=== RECENT ACTIVITY (Raw) ===\n" + ("\n---\n".join(raw))[:8000])

            # ── 2. L1 — summaries table only, compact when step>0 ──
            if True:
                limit = 40 if full else 5
                cur.execute(
                    "SELECT topic, summary_text FROM summary_l1 ORDER BY rowid DESC LIMIT ?",
                    (limit,)
                )
                l1: List[str] = []
                seen_l1: set = set()
                for topic, summary in cur.fetchall():
                    # Skip L1 rows that are pure Critical markers
                    topic_s = (topic or "").strip()
                    summary_s = (summary or "").strip()
                    if ">>>" in topic_s or ">>>" in summary_s:
                        continue
                    line = f"## {topic_s or '?'}: {summary_s}"
                    if line not in seen_l1:
                        seen_l1.add(line)
                        l1.append(line)
                if l1:
                    parts.append("=== L1 SUMMARIES ===\n" + ("\n".join(l1))[:8000])

            # ── 3. L2 PROFILE — always (compact when step>0) ──
            l2_row = None
            try:
                cur.execute("SELECT map_json FROM summary_l2 ORDER BY last_updated DESC LIMIT 1")
                l2_row = cur.fetchone()
            except Exception:
                l2_row = None
            if l2_row and l2_row[0]:
                l2_budget = 2000 if full else 1500
                l2_raw = l2_row[0]
                if not full:
                    # Compact: themes + short profile if JSON; else truncate
                    try:
                        l2_map = _json.loads(l2_raw) if isinstance(l2_raw, str) else l2_raw
                        if isinstance(l2_map, dict):
                            compact_bits = []
                            themes = l2_map.get("main_themes") or l2_map.get("themes") or []
                            if themes:
                                compact_bits.append(
                                    "Themes: " + ", ".join(str(t) for t in themes[:8])
                                )
                            profile = l2_map.get("user_profile") or l2_map.get("profile") or ""
                            if profile:
                                compact_bits.append(f"Profile: {str(profile)[:800]}")
                            facts = l2_map.get("key_facts") or l2_map.get("facts") or []
                            if facts:
                                compact_bits.append(
                                    "Facts: " + "; ".join(str(f)[:80] for f in facts[:5])
                                )
                            l2_text = "\n".join(compact_bits) if compact_bits else str(l2_raw)[:l2_budget]
                        else:
                            l2_text = str(l2_raw)[:l2_budget]
                    except Exception:
                        l2_text = str(l2_raw)[:l2_budget]
                else:
                    l2_text = str(l2_raw)[:l2_budget]
                parts.append(f"=== L2 PROFILE ===\n{l2_text}")

            # ── 4. CRITICAL — always included (never drop) ──
            if crit:
                parts.append("=== >>> CRITICAL ===\n" + ("\n".join(crit))[:2000])

            # ── 5. Agent hint — always ──
            mode_note = (
                "\n[Memory Map: FULL — step=0]"
                if full
                else "\n[Memory Map: SHORT — step>0; call with step=0 for full Raw+L1+L2+Critical]"
            )
            parts.append(mode_note + AGENT_HINT)

    except Exception as e:
        logger.warning("[build_memory_map] %s: %s", user_id, e)
        return "No memory yet." + AGENT_HINT

    return "\n\n".join(parts) if parts else ("No memory yet." + AGENT_HINT)
