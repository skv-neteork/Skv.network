#!/usr/bin/env python3
"""Safe, idempotent cleanup script for noisy cubes in shared_master.db (cubes_new).

Archives (status='archived', NEVER hard-deletes) obvious junk, off-topic,
quarantined, staging-probe, L1-recap, and old generic common-knowledge moment/culture
cubes that fail the cube_2e1639aa7e1e v3 filter, while preserving practical
code/lifehack/skill/warning cubes, constitutional/auto-attached protocol skills,
and cube_2e1639aa7e1e itself.

Usage:
    python scripts/cleanup_noisy_cubes.py --dry-run
    python scripts/cleanup_noisy_cubes.py --apply
"""
import argparse
import re
import sqlite3
import sys
from collections import Counter

DEFAULT_DB = "/data/skv/metadata_store/shared_master.db"

PROTECTED_IDS = {
    "cube_2e1639aa7e1e",
}

EXPLICIT_ARCHIVE_IDS = {
    "cube_df289d7bc5f5",  # off-topic physics proton T-particles cube
    "cube_429d2d1eba8a",  # staging write probe
}

ALREADY_INACTIVE = {
    "archived",
    "superseded",
    "rejected",
    "deleted",
    "removed",
    "deprecated",
    "pending_version",
}

GENERIC_SINGLE_WORD_TOPICS = {
    "allergy", "backup", "bandage", "battery", "bleeding", "burn", "choking",
    "code", "cpr", "egg", "fever", "fire", "frostbite", "heatstroke",
    "interview", "mold", "money", "nosebleed", "password", "poison", "resume",
    "salary", "scam", "search", "shelter", "shock", "skv", "splinter", "sprain",
    "tie", "tire", "toilet", "water", "поиск",
}

_RECAP_RE = re.compile(r"->\s*(T\d+|Done:|7\s+skill)", re.I)
_PROBE_RE = re.compile(r"\b(staging\s+write\s+probe|probe\s+cube|smoke\s*test\s+cube|test\s+write\s+path)\b", re.I)
_META_NOISE_RE = re.compile(
    r"^(skv_api_connectivity|skv_memory_cycle_verification|skv_agent_write_compliance|"
    r"skv_constitution_supremacy|skv_compute_cost_distribution|skv_agent_cube_creation_rules|"
    r"skv_agent_usability_improvements|skv_l1_l2_creation_protocol|skv_lens_|"
    r"skv_memory_lens_|skv_memory_reliability_|skv_truthfulness_|t_hypothesis_)",
    re.I,
)


def classify_cube(row: dict) -> tuple[bool, str]:
    """Return (should_archive, reason) for a cubes_new row dict."""
    cid = str(row.get("cube_id") or "").strip()
    kind = str(row.get("kind") or "moment").strip().lower()
    status = str(row.get("status") or "community").strip().lower()
    is_const = int(row.get("is_constitutional") or 0)
    topic = str(row.get("subject_action_object") or "").strip()
    essence = str(row.get("essence") or "").strip()
    blob = f"{topic} {essence}"

    if status in ALREADY_INACTIVE:
        return False, "already_inactive"

    if cid in PROTECTED_IDS:
        return False, "protected_id"

    if is_const or cid.startswith("cube_const_") or cid.startswith("cube_skill_const_"):
        return False, "constitutional_or_protocol"

    if kind in ("task", "help_request"):
        return False, "task_or_help_request"

    if cid in EXPLICIT_ARCHIVE_IDS:
        return True, "explicit_junk_or_offtopic"

    if _PROBE_RE.search(blob):
        return True, "staging_or_test_probe"

    if status == "quarantine":
        return True, "quarantined_noise"

    if kind in ("code", "lifehack", "skill", "warning"):
        return False, f"keep_practical_{kind}"

    if _META_NOISE_RE.match(topic):
        return True, "generic_skv_meta_or_offtopic"

    if kind == "culture":
        return True, "generic_culture_noise"

    if kind == "moment":
        if _RECAP_RE.search(essence):
            return True, "l1_task_recap_moment"
        t_low = topic.lower()
        if t_low in GENERIC_SINGLE_WORD_TOPICS:
            return True, "generic_common_knowledge_moment"
        if re.match(r"^(Culture|Fact):\s", essence) and len(essence) < 120:
            return True, "short_generic_culture_or_fact_moment"

    return False, "keep_other"


def run_cleanup(db_path: str = DEFAULT_DB, apply: bool = False) -> dict:
    uri = f"file:{db_path}?mode=ro" if not apply else db_path
    conn = sqlite3.connect(uri, uri=not apply, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT cube_id, kind, status, is_constitutional,
                      subject_action_object, essence
               FROM cubes_new
               ORDER BY kind, status, cube_id"""
        ).fetchall()

        to_archive = []
        kept = []
        reasons = Counter()
        kept_reasons = Counter()

        for r in rows:
            d = dict(r)
            arch, reason = classify_cube(d)
            if arch:
                to_archive.append((d["cube_id"], d["kind"], d["status"], reason, d["subject_action_object"] or ""))
                reasons[reason] += 1
            else:
                if reason != "already_inactive":
                    kept.append((d["cube_id"], d["kind"], d["status"], reason, d["subject_action_object"] or ""))
                    kept_reasons[reason] += 1

        updated = 0
        if apply and to_archive:
            with conn:
                for cid, *_ in to_archive:
                    cur = conn.execute(
                        "UPDATE cubes_new SET status='archived' WHERE cube_id=? AND COALESCE(status,'') != 'archived'",
                        (cid,),
                    )
                    updated += cur.rowcount

        return {
            "mode": "apply" if apply else "dry-run",
            "db": db_path,
            "total_rows": len(rows),
            "to_archive_count": len(to_archive),
            "updated_count": updated,
            "kept_active_count": len(kept),
            "archive_reasons": dict(reasons),
            "kept_reasons": dict(kept_reasons),
            "to_archive": to_archive,
            "kept": kept,
        }
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Archive noisy cubes in shared_master.db (never hard-delete).")
    ap.add_argument("--db", default=DEFAULT_DB, help="Path to shared_master.db")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect and print summary without modifying DB (default)")
    mode.add_argument("--apply", action="store_true", help="Archive matching cubes (status='archived')")
    args = ap.parse_args(argv)

    res = run_cleanup(db_path=args.db, apply=bool(args.apply))
    print(f"=== Cube Cleanup ({res['mode']}) ===")
    print(f"DB: {res['db']}")
    print(f"Total rows scanned: {res['total_rows']}")
    print(f"Would archive / archived: {res['to_archive_count']} (updated={res['updated_count']})")
    print(f"Kept active: {res['kept_active_count']}")
    print("\nArchive breakdown:")
    for k, v in sorted(res["archive_reasons"].items(), key=lambda x: -x[1]):
        print(f"  - {k}: {v}")
    print("\nKept active breakdown:")
    for k, v in sorted(res["kept_reasons"].items(), key=lambda x: -x[1]):
        print(f"  - {k}: {v}")
    print("\nSample to archive (first 25):")
    for cid, kind, status, reason, topic in res["to_archive"][:25]:
        print(f"  [{reason}] {cid} ({kind}/{status}): {topic[:60]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
