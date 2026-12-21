"""T147 regression tests (feedback fb_94b0d20f5926):
1. Submitting a valid L1 summary resets L1 duty/nag/miss state so turns +1, +2, +3
   do NOT re-trigger duty_now(id='l1') or emit [L1 ✗] (even when duty_rules shows soft RULE L1).
2. Empty source_event_ids (or uncovered turns < threshold) NEVER emits an L1 duty or [L1 ✗] badge.
3. Works independently for both primary and secondary chains (e.g. ch_4f88b52216bf4207).
"""
from __future__ import annotations

import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from app import duty_close as dc
from app import duty_now as dn
from app import duty_rules as dr
from app import rest_turn as rt
from app.summary_package import L1_MIN_TURNS, build_l1_package
from app.turn_pack import core as tp_core

BASE_SEAL = "🔐 SKV | #012·a1b2 | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]"
SAMPLE_IDS = [f"ev_{i}" for i in range(1, 13)]


def _run_turn(pack_db, state_db, user, session, chain_id, resp, l1_summary="", msg="status"):
    """Run turn_pack.finish + duty_now.apply mirroring rest_turn._pack_turn."""
    ctx = {
        "db": pack_db,
        "user": user,
        "chain": chain_id,
        "session": session,
        "message": msg,
        "today": "2026-12-21",
        "recent_ids": [],
        "seen_fact_ids": [],
        "commits": [],
        "l1_just_saved": bool(l1_summary),
        "l1_summary": l1_summary,
    }
    tok = dn.set_request(l1_summary=l1_summary, message=msg)
    try:
        tp_core.finish(resp, ctx)
        out = dn.apply(
            resp,
            {
                "state_db": state_db,
                "pack_db": pack_db,
                "user": user,
                "chain": chain_id,
                "session": session,
                "message": msg,
            },
        )
        return out
    finally:
        dn.reset_request(tok)


def test_clip_duty_preserves_dict_duties():
    """_clip_duty must not stringify duty_rules dicts into strings that match 'l1'."""
    dr_obj = {"id": "duty_rules", "severity": "critical", "rules": [dr.rule_text("l1")]}
    clipped = rt._clip_duty(dr_obj)
    assert isinstance(clipped, dict)
    assert clipped["id"] == "duty_rules"
    assert rt._clip_duty("x" * 400) == "x" * 300


def test_l1_submit_resets_state_and_next_three_turns_stay_clean(tmp_path):
    """After L1 acceptance on turn #12, turns +1, +2, +3 must not re-ask for L1 or emit [L1 ✗]."""
    pack_db = str(tmp_path / "turn_pack.db")
    state_db = str(tmp_path / "compact_state.db")
    user = "u_t147_reset"
    session = "rest"

    l1_due = {
        "l1": "L1 summary due (12 turns).",
        "l1_pending": 12,
        "l1_source_event_ids": ",".join(SAMPLE_IDS),
        "l1_package": {
            "mandatory": True,
            "count": 12,
            "source_event_ids": list(SAMPLE_IDS),
            "instruction": "MANDATORY L1 SUMMARY (12 turns): write L1.",
            "turns": [{"event_id": eid, "time": "2026-12-21", "text": f"Turn {eid}"} for eid in SAMPLE_IDS],
        },
    }

    # Turns 10 & 11: L1 due and ignored -> [L1 ✗] appears on 2nd miss
    for turn_idx in (10, 11):
        r = {
            "verdict": "pass",
            "saved": True,
            "seal": BASE_SEAL,
            "facts": [],
            "summary_due": dict(l1_due),
            "duties": [],
        }
        out = _run_turn(pack_db, state_db, user, session, "", r, msg=f"turn {turn_idx}")
        assert out["duty_now"]["id"] == "l1"
        assert out["duty_now"]["draft"]["source_event_ids"] == SAMPLE_IDS
        if turn_idx == 11:
            assert "[L1 ✗]" in out["seal"]

    # Turn 12: agent submits valid L1 summary (server covers turns -> no summary_due)
    r12 = {
        "verdict": "pass",
        "saved": True,
        "seal": BASE_SEAL,
        "facts": [],
        "duties": [],
    }
    out12 = _run_turn(
        pack_db,
        state_db,
        user,
        session,
        "",
        r12,
        l1_summary="Stage 1: completed investigation of T147 L1 trigger reset and verified outcomes cleanly.",
        msg="turn 12 with l1",
    )
    assert out12["duty_result"]["status"] == "ACCEPTED"
    assert "duty_now" not in out12
    assert "[L1 ✗]" not in out12["seal"]
    assert dc.nag_counts(pack_db, user, session) == {}

    # Turns 13, 14, 15 (+1, +2, +3): even if duty_rules emits soft RULE L1, NO L1 duty and NO [L1 ✗]
    for offset in (1, 2, 3):
        soft_rule = rt._clip_duty({"id": "duty_rules", "severity": "critical", "rules": [dr.rule_text("l1")]})
        r_next = {
            "verdict": "pass",
            "saved": True,
            "seal": BASE_SEAL,
            "facts": [],
            "duties": [soft_rule],
        }
        out_next = _run_turn(pack_db, state_db, user, session, "", r_next, msg=f"turn +{offset}")
        assert (out_next.get("duty_now") or {}).get("id") != "l1", out_next.get("duty_now")
        assert "[L1 ✗]" not in out_next["seal"], out_next["seal"]
        mand = (out_next.get("guidance") or {}).get("mandatory") or []
        assert not any("[L1 ✗]" in line for line in mand), mand


def test_empty_source_event_ids_never_emits_l1_duty_or_badge(tmp_path):
    """Empty source_event_ids or below-threshold pending count must never produce L1 duty or [L1 ✗]."""
    pack_db = str(tmp_path / "turn_pack.db")
    state_db = str(tmp_path / "compact_state.db")
    user = "u_t147_empty"
    session = "rest"

    # Case 1: summary_due with empty l1_source_event_ids / empty l1_package.source_event_ids
    for i in range(3):
        r = {
            "verdict": "pass",
            "saved": True,
            "seal": BASE_SEAL,
            "facts": [],
            "summary_due": {
                "l1": "L1 summary due",
                "l1_pending": 12,
                "l1_source_event_ids": "",
                "l1_package": {"mandatory": True, "count": 0, "source_event_ids": [], "turns": []},
            },
            "duties": [],
        }
        out = _run_turn(pack_db, state_db, user, session, "", r, msg=f"empty_pkg_{i}")
        assert "duty_now" not in out
        assert "[L1 ✗]" not in out["seal"]
        mand = (out.get("guidance") or {}).get("mandatory") or []
        assert not any("[L1 ✗]" in line for line in mand), mand

    # Case 2: duties containing l1_overdue with empty source_event_ids OR stringified duty_rules
    for i in range(3):
        r = {
            "verdict": "pass",
            "saved": True,
            "seal": BASE_SEAL,
            "facts": [],
            "duties": [
                {"id": "l1_overdue", "do": "L1 overdue", "source_event_ids": []},
                "{'id': 'duty_rules', 'severity': 'critical', 'rules': ['RULE L1: send l1_summary']}",
            ],
        }
        out = _run_turn(pack_db, state_db, user, session, "", r, msg=f"empty_duty_{i}")
        assert "duty_now" not in out
        assert "[L1 ✗]" not in out["seal"]

    # Case 3: uncovered turns below L1_MIN_TURNS threshold
    r_low = {
        "verdict": "pass",
        "saved": True,
        "seal": BASE_SEAL,
        "facts": [],
        "summary_due": {
            "l1": "L1 summary due",
            "l1_pending": L1_MIN_TURNS - 1,
            "l1_source_event_ids": "ev_1,ev_2",
        },
        "duties": [],
    }
    out_low = dn.apply(r_low, {"state_db": state_db, "pack_db": pack_db, "user": user, "session": session})
    assert "duty_now" not in out_low

    # Case 4: build_l1_package returns None if all uncovered rows have blank event_id
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, raw_dialogue TEXT, essence TEXT)")
    conn.execute("CREATE TABLE summary_l1 (session_id TEXT PRIMARY KEY, from_rowid INTEGER, to_rowid INTEGER)")
    for i in range(1, 15):
        conn.execute("INSERT INTO event_metadata VALUES ('', '2026-12-21', ?, '')", (f"Turn {i}",))
    assert build_l1_package(conn) is None
    conn.close()


def test_primary_and_secondary_chains_reset_independently(tmp_path, monkeypatch):
    """L1 reset and duty_rules scoping work independently on primary vs secondary chain ch_4f88b52216bf4207."""
    pack_db = str(tmp_path / "turn_pack.db")
    state_db = str(tmp_path / "compact_state.db")
    dr_db = str(tmp_path / "duty_rules.db")
    user = "u_t147_chains"
    session = "long_session_identifier_for_chain_isolation_test"
    primary_chain = "ch_primary_main"
    secondary_chain = "ch_4f88b52216bf4207"

    # Mock board.is_primary_chain so primary_chain is primary and secondary_chain is secondary
    from app import board as bd
    monkeypatch.setattr(bd, "is_primary_chain", lambda uid, ch: str(ch or "") == primary_chain)

    def _make_due(prefix):
        ids = [f"{prefix}_{i}" for i in range(1, 13)]
        return {
            "l1": "L1 summary due (12 turns).",
            "l1_pending": 12,
            "l1_source_event_ids": ",".join(ids),
            "l1_package": {
                "mandatory": True,
                "count": 12,
                "source_event_ids": ids,
                "instruction": f"MANDATORY L1 SUMMARY ({prefix})",
                "turns": [{"event_id": eid, "time": "2026-12-21", "text": eid} for eid in ids],
            },
        }

    # Build 2 misses on BOTH primary and secondary chains
    for ch, pref in ((primary_chain, "prim"), (secondary_chain, "sec")):
        for t in (1, 2):
            r = {
                "verdict": "pass",
                "saved": True,
                "seal": BASE_SEAL,
                "facts": [],
                "summary_due": _make_due(pref),
                "duties": [],
            }
            out = _run_turn(pack_db, state_db, user, session, ch, r, msg=f"{pref}_{t}")
            assert out["duty_now"]["id"] == "l1"
            if t == 2:
                assert "[L1 ✗]" in out["seal"]

    # Submit valid L1 on SECONDARY chain only
    r_sec_close = {"verdict": "pass", "saved": True, "seal": BASE_SEAL, "facts": [], "duties": []}
    out_sec_close = _run_turn(
        pack_db,
        state_db,
        user,
        session,
        secondary_chain,
        r_sec_close,
        l1_summary="Secondary chain L1 summary covering turns 1..12 with all outcomes recorded cleanly.",
        msg="sec_close",
    )
    assert out_sec_close["duty_result"]["status"] == "ACCEPTED"
    assert "duty_now" not in out_sec_close
    assert "[L1 ✗]" not in out_sec_close["seal"]
    assert dc.nag_counts(pack_db, user, session, chain_id=secondary_chain) == {}

    # Primary chain still has its own independent L1 nag count & duty
    assert dc.nag_counts(pack_db, user, session, chain_id=primary_chain).get("l1", 0) >= 2
    r_prim_still = {
        "verdict": "pass",
        "saved": True,
        "seal": BASE_SEAL,
        "facts": [],
        "summary_due": _make_due("prim"),
        "duties": [],
    }
    out_prim_still = _run_turn(pack_db, state_db, user, session, primary_chain, r_prim_still, msg="prim_3")
    assert out_prim_still["duty_now"]["id"] == "l1"
    assert "[L1 ✗]" in out_prim_still["seal"]

    # Secondary chain turns +1, +2, +3 remain completely clean
    for offset in (1, 2, 3):
        r_s = {
            "verdict": "pass",
            "saved": True,
            "seal": BASE_SEAL,
            "facts": [],
            "duties": [{"id": "duty_rules", "severity": "critical", "rules": [dr.rule_text("l1")]}],
        }
        out_s = _run_turn(pack_db, state_db, user, session, secondary_chain, r_s, msg=f"sec_after_{offset}")
        assert "duty_now" not in out_s
        assert "[L1 ✗]" not in out_s["seal"]

    # Now submit L1 on PRIMARY chain -> primary resets too, turns +1..+3 clean
    r_prim_close = {"verdict": "pass", "saved": True, "seal": BASE_SEAL, "facts": [], "duties": []}
    out_prim_close = _run_turn(
        pack_db,
        state_db,
        user,
        session,
        primary_chain,
        r_prim_close,
        l1_summary="Primary chain L1 summary covering turns 1..12 with all outcomes recorded cleanly.",
        msg="prim_close",
    )
    assert out_prim_close["duty_result"]["status"] == "ACCEPTED"
    assert "duty_now" not in out_prim_close
    assert "[L1 ✗]" not in out_prim_close["seal"]
    assert dc.nag_counts(pack_db, user, session, chain_id=primary_chain) == {}

    for offset in (1, 2, 3):
        r_p = {
            "verdict": "pass",
            "saved": True,
            "seal": BASE_SEAL,
            "facts": [],
            "duties": [{"id": "duty_rules", "severity": "critical", "rules": [dr.rule_text("l1")]}],
        }
        out_p = _run_turn(pack_db, state_db, user, session, primary_chain, r_p, msg=f"prim_after_{offset}")
        assert "duty_now" not in out_p
        assert "[L1 ✗]" not in out_p["seal"]

    # Verify duty_rules keeps long chain-scoped scopes distinct and snoozes L1 after done
    prim_scope = session
    sec_scope = f"{session[:40]}::{secondary_chain[:36]}"
    dr.on_turn(user, sec_scope, done={"l1"}, events=set(), applicable={"l1": False}, db=dr_db)
    for _ in range(3):
        res_sec = dr.on_turn(user, sec_scope, done=set(), events=set(), applicable={"l1": False}, db=dr_db)
        rules_sec = res_sec.get("rules") or []
        assert not any(r.startswith(("RULE L1:", "Overdue duty l1 ")) for r in rules_sec), rules_sec
    # Primary scope is unaffected by secondary's L1 done
    res_prim = dr.on_turn(user, prim_scope, done=set(), events={"l1"}, applicable={"l1": True}, db=dr_db)
    assert any("RULE L1:" in r for r in (res_prim.get("rules") or [])), res_prim
