"""T146: Strict chain_id isolation across step_zero, turn, memory, L1/L2, board, profile, and seals.

Verifies that:
- A renamed primary chain (name='Грок', not 'main') still resolves as primary and keeps 100%
  backward compatibility with legacy untagged rows and existing seal counter (#2653 -> #2654).
- A brand-new API key bound to a non-primary chain_id sees ZERO primary chain events, L1, L2,
  critical facts, board items, profile rules/duties, or seal numbers.
- Secondary chain starts at seal #1, writes only to its own chain, does not bundle primary
  turns into L1/L2 packages, and primary chain sees ZERO secondary chain turns/rules/board items.
"""
import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    uid = "alice@example.com"
    acct = "aliceexamplecom"
    store_dir = tmp_path / "metadata_store"
    store_dir.mkdir()
    shared_db = str(store_dir / "shared_master.db")
    user_db = str(store_dir / f"{acct}.db")
    seal_db = str(store_dir / "seal_counter.db")

    from app import api_keys as ak
    from app import board as bd
    from app import memory_lines as ml
    from app import memory_pack888 as mp
    from app import profile as prof
    from app import rest_turn as rt
    from app import shelves as sh
    from app import step_zero_lite as szl

    primary_chain = "ch_primary_001"
    secondary_chain = "ch_secondary_002"
    primary_key = "sk_primary_test_key_0000000001"
    secondary_key = "sk_secondary_test_key_00000002"

    # Build shared_master.db with a RENAMED primary line ('Грок', not 'main') + new secondary line
    sc = sqlite3.connect(shared_db)
    sc.executescript(
        """
        CREATE TABLE user_api_keys (
            user_id TEXT, api_key TEXT, is_active INTEGER, created_at TEXT,
            expires_at TEXT, key_prefix TEXT, label TEXT, chain_id TEXT, kind TEXT, name TEXT
        );
        CREATE TABLE event_lines (
            event_id TEXT PRIMARY KEY, user_id TEXT, chain_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE summary_lines (
            user_id TEXT, tbl TEXT, skey TEXT, chain_id TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(user_id, tbl, skey)
        );
        CREATE TABLE profile_flags (
            user_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, updated_at TEXT
        );
        """
    )
    sc.execute(
        "INSERT INTO user_api_keys VALUES (?,?,1,'2026-10-19 11:00:00',NULL,'sk_prim','Грок',?,'agent','Грок')",
        (uid, ak.hash_key(primary_key), primary_chain),
    )
    sc.execute(
        "INSERT INTO user_api_keys VALUES (?,?,1,'2026-12-21 16:45:00',NULL,'sk_960c','Грок-шиномонтаж',?,'agent','Грок-шиномонтаж')",
        (uid, ak.hash_key(secondary_key), secondary_chain),
    )
    sc.execute("INSERT INTO profile_flags VALUES (?, 1, '2026-12-21 00:00:00')", (uid,))

    # Build user account DB with rich primary chain history (legacy empty chain_id + tagged)
    uc = sqlite3.connect(user_db)
    uc.executescript(
        """
        CREATE TABLE event_metadata (
            event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT,
            kind TEXT DEFAULT 'dialogue', chain_id TEXT DEFAULT ''
        );
        CREATE TABLE critical_auto (
            key TEXT PRIMARY KEY, kind TEXT, value TEXT, context TEXT,
            event_id TEXT, time_str TEXT, hits INTEGER DEFAULT 1
        );
        CREATE TABLE summary_l1 (
            session_id TEXT PRIMARY KEY, user_id TEXT, topic TEXT, summary_text TEXT,
            summary_json TEXT, message_count INTEGER, created_at TEXT, from_rowid INTEGER, to_rowid INTEGER
        );
        CREATE TABLE summary_l2_blocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, period_key TEXT,
            period_from TEXT, period_to TEXT, from_rowid INTEGER, to_rowid INTEGER,
            text TEXT, created_at TEXT
        );
        CREATE TABLE board_items (
            item_id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, status TEXT,
            updated_at TEXT, removed INTEGER DEFAULT 0, priority INTEGER DEFAULT 2,
            parent_id TEXT, waiting_for TEXT, result TEXT, created_at TEXT, chain_id TEXT DEFAULT ''
        );
        """
    )
    prof.ensure(uc)

    # 12 primary turns (rows 1..12): legacy chain_id='', seals up to #2653
    for i in range(1, 13):
        eid = f"{uid}::remember_179780000{i:02d}"
        seal_n = 2641 + i  # 2642..2653
        raw = (
            f"Q: Primary discussion topic number {i} about SKV architecture\n"
            f"A: Primary answer {i} with secret primary detail PRIM_FACT_{i}\n"
            f">>> PRIM_CRIT_{i}: primary critical decision {i}\n"
            f"🔐 SKV | #{seal_n} · abcd | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]"
        )
        uc.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, kind, chain_id) VALUES (?,?,?,?,?,?)",
            (eid, f"2026-12-20 10:{i:02d}:00", f"Primary essence {i}", raw, "dialogue", ""),
        )
        if i >= 7:
            sc.execute("INSERT INTO event_lines (event_id, user_id, chain_id) VALUES (?,?,?)", (eid, uid, primary_chain))

    # Critical auto linked to primary event 1
    uc.execute(
        "INSERT INTO critical_auto VALUES ('k1','rule','PRIM_AUTO_KEY','Primary auto context',?,'2026-12-20 10:01:00',3)",
        (f"{uid}::remember_17978000001",),
    )
    # Primary L1 covering rows 1..5 and primary L2 covering rows 1..3
    uc.execute(
        "INSERT INTO summary_l1 VALUES ('l1_prim_1', ?, 'skv', 'Primary L1 summary covering SKV rollout', '{}', 5, '2026-12-20 12:00:00', 1, 5)",
        (uid,),
    )
    uc.execute(
        "INSERT INTO summary_l2_blocks (source, period_key, period_from, period_to, from_rowid, to_rowid, text, created_at) "
        "VALUES ('agent', '2026-12-01..2026-12-19', '2026-12-01', '2026-12-19', 1, 3, 'Primary L2 milestone summary from Oct-Dec', '2026-12-19 23:00:00')"
    )
    # Primary board items (one legacy chain_id='', one explicit primary chain_id)
    uc.execute(
        "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, priority, created_at, chain_id) "
        "VALUES ('b_prim_legacy', 'task', 'Primary SKV board task legacy', 'Primary body', 'doing', '2026-12-21 10:00:00', 0, 1, '2026-12-20 10:00:00', '')"
    )
    uc.execute(
        "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, priority, created_at, chain_id) "
        "VALUES ('b_prim_tagged', 'task', 'Primary SKV board task tagged', 'Primary body 2', 'open', '2026-12-21 11:00:00', 0, 2, '2026-12-20 11:00:00', ?)",
        (primary_chain,),
    )
    # Primary profile rules (legacy chain_id='') and an open duty
    uc.execute(
        "INSERT INTO profile_rows (id, kind, text, scope, status, source_event_ids, author, confidence, priority, created_at, updated_at, chain_id) "
        "VALUES ('p_prim_1', 'rule', 'Always deploy SKV only after Deniz approves', 'global', 'active', '[\"unlinked\"]', 'agent', 0.9, 1, '2026-12-01 00:00:00', '2026-12-01 00:00:00', '')"
    )
    uc.execute(
        "INSERT INTO profile_duties (id, kind, event_id, signal, ref_ids, opened_turn, status, chain_id) "
        "VALUES ('pd_prim_1', 'profile_candidate', ?, 'rule', NULL, 1, 'open', '')",
        (f"{uid}::remember_17978000001",),
    )
    uc.commit()
    uc.close()
    sc.commit()
    sc.close()

    # Seed seal_counter.db with primary user at 2653
    cc = sqlite3.connect(seal_db)
    cc.execute("CREATE TABLE ctr (user TEXT PRIMARY KEY, n INTEGER)")
    cc.execute("INSERT INTO ctr VALUES (?, 2653)", (uid,))
    cc.commit()
    cc.close()

    # Point all modules at our temp directory (never touching /data/skv)
    monkeypatch.setattr(ak, "MASTER_DB", shared_db)
    monkeypatch.setattr(ml, "MASTER", shared_db)
    monkeypatch.setattr(ml, "STORE", str(store_dir) + "/")
    monkeypatch.setattr(mp, "SHARED_DB", shared_db)
    monkeypatch.setattr(mp, "USER_DB_DIR", str(store_dir))
    monkeypatch.setattr(prof, "SHARED_DB", shared_db)
    monkeypatch.setattr(sh, "BASE_DIR", str(store_dir))
    monkeypatch.setattr(rt, "SEAL_CTR_DB", seal_db)
    monkeypatch.setattr(szl, "_udb_for", lambda u: sqlite3.connect(f"file:{user_db}?mode=ro", uri=True, timeout=5) if u == uid else None)

    return {
        "uid": uid,
        "shared_db": shared_db,
        "user_db": user_db,
        "seal_db": seal_db,
        "primary_chain": primary_chain,
        "secondary_chain": secondary_chain,
        "primary_key": primary_key,
        "secondary_key": secondary_key,
    }


def test_key_info_and_read_paths_renamed_primary(isolated_env):
    from app import memory_lines as ml

    assert "/api/v7/session/step_zero" in ml.READ_PATHS
    assert "/api/v7/agent/step_zero" in ml.READ_PATHS

    ki_prim = ml.key_info(isolated_env["primary_key"])
    ki_sec = ml.key_info(isolated_env["secondary_key"])
    assert ki_prim["chain_id"] == isolated_env["primary_chain"]
    assert ki_prim["main_chain"] == isolated_env["primary_chain"]
    assert ki_sec["chain_id"] == isolated_env["secondary_chain"]
    assert ki_sec["main_chain"] == isolated_env["primary_chain"]


def test_memory_pack888_and_step_zero_rest_strict_isolation(isolated_env):
    from app import memory_pack888 as mp
    from app import step_zero_rest as szr

    uid = isolated_env["uid"]
    udb = isolated_env["user_db"]
    sdb = isolated_env["shared_db"]

    # Secondary chain sees ZERO primary data
    sec_pack = mp.load_pack(uid, user_db=udb, shared_db=sdb, chain_id=isolated_env["secondary_chain"])
    assert sec_pack["layers"]["raw"]["included"] == []
    assert sec_pack["layers"]["l1"]["included"] == []
    assert sec_pack["layers"]["l2"]["included"] == []
    assert sec_pack["critical"] == []
    assert sec_pack["open_items"] == []
    assert sec_pack["profile"] == []

    sec_pages = szr.build_pages(uid, user_db=udb, shared_db=sdb, chain_id=isolated_env["secondary_chain"])
    assert sec_pages["ok"] is True
    joined_sec = "\n".join(sec_pages["pages"])
    assert "PRIM_FACT_" not in joined_sec
    assert "Primary L1 summary" not in joined_sec
    assert "Primary L2 milestone" not in joined_sec
    assert "Primary SKV board task" not in joined_sec
    assert "Always deploy SKV only after Deniz approves" not in joined_sec

    # Primary chain remains 100% intact
    prim_pack = mp.load_pack(uid, user_db=udb, shared_db=sdb, chain_id=isolated_env["primary_chain"])
    assert len(prim_pack["layers"]["raw"]["included"]) == 12
    assert len(prim_pack["critical"]) >= 1
    assert len(prim_pack["open_items"]) == 2
    assert len(prim_pack["profile"]) == 1


def test_step_zero_lite_and_light_and_step_one_strict_isolation(isolated_env):
    from app import step_one_pack as s1
    from app import step_zero_light as szlight
    from app import step_zero_lite as szl

    uid = isolated_env["uid"]
    prim_ch = isolated_env["primary_chain"]
    sec_ch = isolated_env["secondary_chain"]

    # step_zero_lite
    sec_lite = szl.build(uid, chain_id=sec_ch)
    assert sec_lite["seal"] == 0
    assert sec_lite["items"] == []
    assert "PRIM_FACT_" not in sec_lite["memory"]
    assert "Always deploy SKV" not in sec_lite["profile"]
    assert "(0 active)" in sec_lite["profile"]

    prim_lite = szl.build(uid, chain_id=prim_ch)
    assert prim_lite["seal"] == 2653
    assert len(prim_lite["items"]) > 0
    assert "Always deploy SKV" in prim_lite["profile"]

    # step_zero_light
    uc = sqlite3.connect(isolated_env["user_db"])
    try:
        sec_light = szlight.build_light_pack(uc, uid=uid, chain_id=sec_ch)
        assert "(0 active)" in sec_light["text"]
        assert "Always deploy SKV" not in sec_light["text"]
        assert "Primary L1 summary" not in sec_light["text"]
        assert "Primary L2 milestone" not in sec_light["text"]
        assert "Primary SKV board task" not in sec_light["text"]
        assert "pd_prim_1" not in sec_light["text"]

        prim_light = szlight.build_light_pack(uc, uid=uid, chain_id=prim_ch)
        assert "Always deploy SKV" in prim_light["text"]
        assert "Primary SKV board task" in prim_light["text"]
    finally:
        uc.close()

    # step_one_pack
    sec_s1 = s1.build_step_one_package(uid, chain_id=sec_ch, events_db=isolated_env["user_db"])
    assert sec_s1["raw_turns"] == []
    assert sec_s1["l1_summaries"] == []
    assert sec_s1["l2_summaries"] == []
    assert sec_s1["profile"] == []

    prim_s1 = s1.build_step_one_package(uid, chain_id=prim_ch, events_db=isolated_env["user_db"])
    assert len(prim_s1["raw_turns"]) == 10
    assert len(prim_s1["profile"]) == 1


def test_seal_counter_isolated_per_chain(isolated_env, monkeypatch):
    from app import rest_turn as rt

    uid = isolated_env["uid"]
    prim_k = isolated_env["primary_key"]
    sec_k = isolated_env["secondary_key"]

    # Stub _last_seal to avoid HTTP call during unit test (returns 2653 for primary, 0 for secondary)
    monkeypatch.setattr(rt, "_last_seal", lambda k: 2653 if k == prim_k else 0)

    # Secondary starts at #1, then #2
    assert rt._next_seal(sec_k, uid, same=False) == 1
    assert rt._next_seal(sec_k, uid, same=False) == 2

    # Primary stays untouched and continues 2654 -> 2655
    assert rt._next_seal(prim_k, uid, same=False) == 2654
    assert rt._next_seal(prim_k, uid, same=False) == 2655


def test_profile_and_l1_l2_and_bidirectional_turn_isolation(isolated_env):
    from app import memory_pack888 as mp
    from app import profile as prof
    from app import summary_package as sp

    uid = isolated_env["uid"]
    prim_ch = isolated_env["primary_chain"]
    sec_ch = isolated_env["secondary_chain"]
    udb = isolated_env["user_db"]
    sdb = isolated_env["shared_db"]

    # Secondary adds its own profile rule
    res = prof.apply(
        uid,
        f"{uid}::remember_sec_1",
        user_msg="Always quote tire mounting prices in RUB",
        answer="Got it",
        ops=[{"op": "add", "kind": "rule", "text": "Always quote tire mounting prices in RUB", "ev": ["unlinked"], "unlinked_reason": "Standing tire shop pricing rule"}],
        chain_id=sec_ch,
    )
    assert len(res.get("profile_applied") or []) == 1

    # Secondary sees ONLY its own rule, ZERO primary rules or primary duties
    sec_rel = prof.relevant(uid, q="tire prices SKV Deniz", session="s_sec", chain_id=sec_ch)
    assert any("tire mounting prices" in x for x in (sec_rel.get("profile") or []))
    assert not any("Deniz" in x for x in (sec_rel.get("profile") or []))
    assert not any(d.get("id") == "pd_prim_1" for d in (sec_rel.get("profile_duties") or []))

    # Primary sees ONLY primary rules, ZERO secondary rules
    prim_lines = prof.all_active_lines(uid, chain_id=prim_ch)
    assert any("Deniz" in x for x in prim_lines)
    assert not any("tire mounting prices" in x for x in prim_lines)

    # Secondary writes 2 turns into event_metadata with its own chain_id
    uc = sqlite3.connect(udb)
    sc = sqlite3.connect(sdb)
    for j in (1, 2):
        eid = f"{uid}::remember_179790000{j:02d}"
        raw = f"Q: Tire shop client question {j}\nA: Tire shop reply {j} SEC_ONLY_{j}\n🔐 SKV | #{j:03d} · 1111 | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]"
        uc.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, kind, chain_id) VALUES (?,?,?,?,?,?)",
            (eid, f"2026-12-21 19:5{j}:00", f"Tire shop {j}", raw, "dialogue", sec_ch),
        )
        sc.execute("INSERT INTO event_lines (event_id, user_id, chain_id) VALUES (?,?,?)", (eid, uid, sec_ch))
    uc.commit()
    sc.commit()

    # L1/L2 packages: secondary has only 2 uncovered turns -> NO L1/L2 package (never bundles primary!)
    sec_uncov = sp.find_uncovered_l1_rows(uc, chain_id=sec_ch, user_id=uid, shared_conn=sc)
    assert len(sec_uncov) == 2
    assert all("remember_179790000" in r[1] for r in sec_uncov)
    assert sp.build_l1_package(uc, chain_id=sec_ch, user_id=uid, shared_conn=sc) is None
    assert sp.build_l2_package(uc, chain_id=sec_ch, user_id=uid, shared_conn=sc) is None

    # Primary uncovered L1 rows contain ZERO secondary turns
    prim_uncov = sp.find_uncovered_l1_rows(uc, chain_id=prim_ch, user_id=uid, shared_conn=sc)
    assert len(prim_uncov) == 7  # rows 6..12 (rows 1..5 covered by l1_prim_1)
    assert not any("remember_179790000" in r[1] for r in prim_uncov)
    uc.close()
    sc.close()

    # Bidirectional pack check: primary sees ZERO secondary turns, secondary sees ONLY its 2 turns
    prim_pack = mp.load_pack(uid, user_db=udb, shared_db=sdb, chain_id=prim_ch)
    prim_ids = [r["id"] for r in prim_pack["layers"]["raw"]["included"]]
    assert not any("remember_179790000" in x for x in prim_ids)

    sec_pack = mp.load_pack(uid, user_db=udb, shared_db=sdb, chain_id=sec_ch)
    sec_ids = [r["id"] for r in sec_pack["layers"]["raw"]["included"]]
    assert len(sec_ids) == 2
    assert all("remember_179790000" in x for x in sec_ids)


def test_t146b_workdesk_helpers_source_links_isolation(isolated_env):
    from app import board as bd
    from app import source_links as sl
    from app import step_zero_light as szlight
    from app import workdesk as wd

    uid = isolated_env["uid"]
    prim_ch = isolated_env["primary_chain"]
    sec_ch = isolated_env["secondary_chain"]
    udb = isolated_env["user_db"]

    # Seed primary folders (inbox, skv) and ensure primary helpers exist
    uc = sqlite3.connect(udb)
    try:
        cols = {r[1] for r in uc.execute("PRAGMA table_info(board_items)")}
        if "project" not in cols:
            uc.execute("ALTER TABLE board_items ADD COLUMN project TEXT DEFAULT 'inbox'")
        if "pinned" not in cols:
            uc.execute("ALTER TABLE board_items ADD COLUMN pinned INTEGER DEFAULT 0")
        if "important" not in cols:
            uc.execute("ALTER TABLE board_items ADD COLUMN important INTEGER DEFAULT 0")
        if "expires_at" not in cols:
            uc.execute("ALTER TABLE board_items ADD COLUMN expires_at TEXT DEFAULT ''")
        uc.execute(
            "INSERT OR IGNORE INTO board_items (item_id, kind, title, body, status, updated_at, removed, priority, created_at, chain_id, project) "
            "VALUES ('F_INBOX', 'folder', 'Inbox', '', 'open', '2026-12-21 10:00:00', 0, 2, '2026-12-20 10:00:00', '', 'inbox')"
        )
        uc.execute(
            "INSERT OR IGNORE INTO board_items (item_id, kind, title, body, status, updated_at, removed, priority, created_at, chain_id, project) "
            "VALUES ('F_SKV', 'folder', 'SKV Network', '', 'open', '2026-12-21 10:00:00', 0, 2, '2026-12-20 10:00:00', '', 'skv')"
        )
        wd.ensure_helpers(uc)
        uc.commit()

        # 1) Secondary chain page_one_block & light_sections have ZERO primary WORKDESK projects and ZERO primary HELPERS
        sec_p1 = wd.page_one_block(uid, chain_id=sec_ch, conn=uc)
        assert sec_p1 == ""
        for leaked in ("inbox", "skv", "SKV Network", "Build", "Gemini CLI", "Gemini web", "Polza", "Graphify"):
            assert leaked not in sec_p1

        sec_light = szlight.build_light_pack(uc, uid=uid, chain_id=sec_ch)
        for leaked in ("=== WORKDESK ===", "=== HELPERS", "SKV Network", "Gemini CLI", "Graphify"):
            assert leaked not in sec_light["text"]

        # 2) Primary chain still sees its own WORKDESK projects and HELPERS
        prim_p1 = wd.page_one_block(uid, chain_id=prim_ch, conn=uc)
        assert "=== WORKDESK ===" in prim_p1
        assert "skv" in prim_p1
        assert "inbox" in prim_p1
        assert "=== HELPERS" in prim_p1
        assert "Build" in prim_p1
        assert "Gemini CLI" in prim_p1
        assert "Graphify" in prim_p1

        # 3) Secondary chain source_links index & resolve have ZERO primary links
        sec_idx = sl.short_index(uc, user_id=uid, chain_id=sec_ch)
        assert sec_idx == []
        assert "error" in sl.resolve(uc, "board:b_prim_legacy", user_id=uid, chain_id=sec_ch)
        assert "error" in sl.resolve(uc, "l1:l1_prim_1", user_id=uid, chain_id=sec_ch)
        assert "error" in sl.resolve(uc, "crit:k1", user_id=uid, chain_id=sec_ch)

        # Primary chain still sees all its source_links
        prim_idx = sl.short_index(uc, user_id=uid, chain_id=prim_ch)
        prim_oids = {x["id"] for x in prim_idx}
        assert "board:b_prim_legacy" in prim_oids
        assert "board:b_prim_tagged" in prim_oids
        assert "l1:l1_prim_1" in prim_oids
        assert "crit:k1" in prim_oids
        assert sl.resolve(uc, "l1:l1_prim_1", user_id=uid, chain_id=prim_ch).get("id") == "l1:l1_prim_1"

        # 4) Secondary chain adding its own folder, helper, and board item sees ONLY its own; primary sees ZERO of them
        uc.execute(
            "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, priority, created_at, chain_id, project) "
            "VALUES ('F_TIRES', 'folder', 'Tire Shop', '', 'open', '2026-12-21 19:00:00', 0, 2, '2026-12-21 19:00:00', ?, 'tires')",
            (sec_ch,),
        )
        uc.execute(
            "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, priority, created_at, chain_id, project) "
            "VALUES ('B_SEC_1', 'task', 'Order winter tires', 'Stock R17', 'open', '2026-12-21 19:05:00', 0, 1, '2026-12-21 19:05:00', ?, 'tires')",
            (sec_ch,),
        )
        uc.execute(
            "INSERT INTO workdesk_helpers(helper_id,name,where_path,capabilities,run_cmd,limits_note,best_for,status,updated_at,chain_id) "
            "VALUES ('tire_bot','TireBot','crm','booking','book()','none','tire booking','active','2026-12-21 19:00:00',?)",
            (sec_ch,),
        )
        uc.commit()

        sec_p1_after = wd.page_one_block(uid, chain_id=sec_ch, conn=uc)
        assert "tires" in sec_p1_after
        assert "TireBot" in sec_p1_after
        assert "skv" not in sec_p1_after
        assert "Build" not in sec_p1_after

        prim_p1_after = wd.page_one_block(uid, chain_id=prim_ch, conn=uc)
        assert "tires" not in prim_p1_after
        assert "TireBot" not in prim_p1_after

        sec_idx_after = sl.short_index(uc, user_id=uid, chain_id=sec_ch)
        sec_oids_after = {x["id"] for x in sec_idx_after}
        assert "board:B_SEC_1" in sec_oids_after
        assert "board:b_prim_legacy" not in sec_oids_after
        assert "l1:l1_prim_1" not in sec_oids_after

        prim_idx_after = sl.short_index(uc, user_id=uid, chain_id=prim_ch)
        prim_oids_after = {x["id"] for x in prim_idx_after}
        assert "board:B_SEC_1" not in prim_oids_after
    finally:
        uc.close()


def test_t146b_answer_check_strict_chain_isolation(isolated_env):
    from app import turn_layer as tl

    uid = isolated_env["uid"]
    prim_ch = isolated_env["primary_chain"]
    sec_ch = isolated_env["secondary_chain"]
    udb = isolated_env["user_db"]

    # Add a primary unexpired TTL note to test Tier 3 as well
    uc = sqlite3.connect(udb)
    try:
        cols = {r[1] for r in uc.execute("PRAGMA table_info(board_items)")}
        if "expires_at" not in cols:
            uc.execute("ALTER TABLE board_items ADD COLUMN expires_at TEXT DEFAULT ''")
        if "pinned" not in cols:
            uc.execute("ALTER TABLE board_items ADD COLUMN pinned INTEGER DEFAULT 0")
        uc.execute(
            "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, priority, created_at, chain_id, expires_at, pinned) "
            "VALUES ('TTL_PRIM_1', 'note', 'Primary Rollout Window', 'SKV rollout window opens Monday', 'open', '2026-12-21 10:00:00', 0, 2, '2026-12-21 10:00:00', '', '2099-12-31 23:59:59', 0)"
        )
        uc.commit()
    finally:
        uc.close()

    # Fresh secondary chain gets ZERO primary L1s, ZERO primary facts, ZERO primary TTL notes
    sec_hits = tl.compute_answer_check(
        user=uid,
        user_message="Status check?",
        answer="Checking SKV architecture rollout PRIM_FACT_1 details now.",
        db_path=udb,
        chain_id=sec_ch,
    )
    assert sec_hits == []

    # shape_second_turn must omit answer_check for fresh secondary chain
    resp_sec = tl.shape_second_turn(
        {"ok": True, "saved": True, "facts": ["ignored"]},
        user=uid,
        user_message="Status check?",
        answer="Checking SKV architecture rollout PRIM_FACT_1 details now.",
        db_path=udb,
        chain_id=sec_ch,
    )
    assert "answer_check" not in resp_sec

    # Primary chain still gets its own L1 / TTL note / facts in answer_check
    prim_hits = tl.compute_answer_check(
        user=uid,
        user_message="Status check?",
        answer="Checking SKV architecture rollout PRIM_FACT_1 details now.",
        db_path=udb,
        chain_id=prim_ch,
    )
    assert len(prim_hits) >= 1
    prim_evs = {h["ev"] for h in prim_hits}
    assert any(ev.startswith("l1_") or ev == "TTL_PRIM_1" for ev in prim_evs)

    # When secondary chain adds its own event + L1, it sees ONLY its own and primary sees ZERO of secondary's
    uc = sqlite3.connect(udb)
    try:
        uc.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, kind, chain_id) "
            "VALUES (?, '2026-12-21 20:00:00', 'Tire balancing price', 'Q: Balancing?\nA: Balancing costs 1500 RUB for R17 Michelin.', 'dialogue', ?)",
            (f"{uid}::remember_sec_ac_1", sec_ch),
        )
        sec_rid = uc.execute("SELECT rowid FROM event_metadata WHERE event_id=?", (f"{uid}::remember_sec_ac_1",)).fetchone()[0]
        uc.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, summary_json, message_count, created_at, from_rowid, to_rowid) "
            "VALUES ('l1_sec_1', ?, 'tires', 'Michelin R17 tire balancing summary', '{}', 1, '2026-12-21 20:01:00', ?, ?)",
            (uid, sec_rid, sec_rid),
        )
        uc.commit()
    finally:
        uc.close()

    sec_hits_after = tl.compute_answer_check(
        user=uid,
        user_message="Price?",
        answer="Michelin balancing rollout SKV architecture",
        db_path=udb,
        chain_id=sec_ch,
    )
    assert len(sec_hits_after) >= 1
    assert all("Michelin" in h["fact"] for h in sec_hits_after)
    assert not any("SKV rollout" in h["fact"] or "Primary" in h["fact"] for h in sec_hits_after)

    prim_hits_after = tl.compute_answer_check(
        user=uid,
        user_message="Price?",
        answer="Michelin balancing",
        db_path=udb,
        chain_id=prim_ch,
    )
    assert prim_hits_after == []


def test_t146c_turn_l1_draft_strict_chain_isolation(isolated_env, tmp_path):
    """T146c: secondary chain turn l1_draft must never leak primary chain events, L1/L2, or sidecar lines."""
    from app import duty_close as dc
    from app.turn_pack import core as tp_core

    uid = isolated_env["uid"]
    prim_ch = isolated_env["primary_chain"]
    sec_ch = isolated_env["secondary_chain"]
    udb = isolated_env["user_db"]
    pack_db = str(tmp_path / "turn_pack_t146c.db")

    # Seed primary chain events (including T99/T143/T144 Chrome extension) and secondary chain event
    prim_eid = f"{uid}::ev_prim_t144_chrome"
    sec_eid = f"{uid}::ev_sec_tire_booking"
    uc = sqlite3.connect(udb)
    try:
        uc.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, kind, chain_id) "
            "VALUES (?, '2026-12-21 12:00:00', 'T144 Chrome extension fix', 'Q: T99/T143/T144 Chrome extension status?\nA: Fixed Chrome extension.', 'dialogue', ?)",
            (prim_eid, prim_ch),
        )
        uc.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, kind, chain_id) "
            "VALUES (?, '2026-12-21 19:30:00', 'Winter tire booking R17', 'Q: Book R17 winter tires?\nA: Booked Michelin R17 slot for Friday.', 'dialogue', ?)",
            (sec_eid, sec_ch),
        )
        uc.commit()
    finally:
        uc.close()

    # 1) Primary chain populates tp_draft_line, tp_duty_nag, and tp_l1_freeze under session="mcp"
    prim_resp = {
        "verdict": "pass",
        "saved": True,
        "facts": [{"ev": "ev_prim_t144_chrome", "fact": "T99/T143/T144 Chrome extension rollout complete"}],
        "summary_due": {
            "l1": "L1 due (10 uncovered).",
            "l1_pending": 10,
            "l1_source_event_ids": "ev_prim_t144_chrome",
        },
        "duties": [],
    }
    prim_ctx = {
        "db": pack_db,
        "events_db": udb,
        "user": uid,
        "session": "mcp",
        "chain": prim_ch,
        "message": "Check Chrome extension T144",
        "draft_summary": "Checked T99/T143/T144 Chrome extension rollout and sealed status.",
        "note_event_id": "ev_prim_t144_chrome",
        "source_event_ids": "ev_prim_t144_chrome",
    }
    tp_core.finish(prim_resp, prim_ctx)
    assert "l1_draft" in prim_resp
    assert "Chrome extension" in prim_resp["l1_draft"]

    # 2) Secondary chain with SAME (user, session="mcp") must NEVER leak primary l1_draft,
    #    even if primary event IDs or primary facts/rows are present in resp/ctx or sidecar DB.
    sec_resp = {
        "verdict": "pass",
        "saved": True,
        "facts": [
            {"ev": "ev_prim_t144_chrome", "fact": "T99/T143/T144 Chrome extension rollout complete"},
            {"ev": "l1_1", "fact": "Primary L1 summary about SKV architecture"},
        ],
        "summary_due": {
            "l1": "L1 due (10 uncovered).",
            "l1_pending": 10,
            "l1_source_event_ids": "ev_prim_t144_chrome",
        },
        "duties": [],
    }
    sec_ctx = {
        "db": pack_db,
        "events_db": udb,
        "user": uid,
        "session": "mcp",
        "chain": sec_ch,
        "message": "Check tire shop status",
        "draft_rows": [{"event_id": "ev_prim_t144_chrome", "text": "Primary T144 Chrome extension leaked row"}],
    }
    tp_core.finish(sec_resp, sec_ctx)
    sec_draft = str(sec_resp.get("l1_draft") or "")
    assert "Chrome extension" not in sec_draft
    assert "T144" not in sec_draft
    assert "T99" not in sec_draft
    assert "Primary" not in sec_draft
    assert "SKV architecture" not in sec_draft
    assert sec_draft == ""

    # 3) Secondary chain with its OWN event gets ONLY its own l1_draft, and primary stays isolated
    sec_own_resp = {
        "verdict": "pass",
        "saved": True,
        "facts": [
            {"ev": "ev_prim_t144_chrome", "fact": "T99/T143/T144 Chrome extension rollout complete"},
            {"ev": "ev_sec_tire_booking", "fact": "Booked Michelin R17 winter tire slot for Friday."},
        ],
        "summary_due": {
            "l1": "L1 due (5 uncovered).",
            "l1_pending": 5,
            "l1_source_event_ids": "ev_prim_t144_chrome,ev_sec_tire_booking",
        },
        "duties": [],
    }
    sec_own_ctx = {
        "db": pack_db,
        "events_db": udb,
        "user": uid,
        "session": "mcp",
        "chain": sec_ch,
        "message": "Confirm winter tire booking",
        "draft_summary": "Confirmed Michelin R17 winter tire booking for Friday.",
        "note_event_id": "ev_sec_tire_booking",
    }
    dc.settle(sec_own_resp, sec_own_ctx, pack_db, uid, "mcp", 2)
    own_draft = str(sec_own_resp.get("l1_draft") or "")
    assert "Michelin R17" in own_draft
    assert "Chrome extension" not in own_draft
    assert "T144" not in own_draft


def test_t146d_secondary_chain_auto_creates_folder_on_add_and_pin_isolated(isolated_env):
    """T146d: secondary chain adding/pinning project='chizh-shina' auto-creates chain-scoped folder,
    never raises 'no folder', stays invisible to primary chain, and does not touch primary session/folders."""
    from app import board as _bd

    uid = isolated_env["uid"]
    prim_ch = isolated_env["primary_chain"]
    sec_ch = "ch_4f88b52216bf4207"

    # Seed primary chain with 'skv' folder + pinned primary session 'mcp'
    _bd.act(uid, "", "add", "SKV core folder", "folder", "SKV Network", project="skv", chain_id=prim_ch)
    prim_pin = _bd.act(uid, "", "pin", project="skv", session_id="mcp", chain_id=prim_ch)
    assert prim_pin["pinned"] is True
    assert prim_pin["project"] == "skv"

    # 1) Secondary chain creates a task and a note in project='chizh-shina' (no prior folder)
    t_res = _bd.act(
        uid, "", "add", "Order winter tires batch", "task", "Winter tires batch",
        project="chizh-shina", session_id="mcp", chain_id=sec_ch,
    )
    assert t_res["id"]
    n_res = _bd.act(
        uid, "", "add", "Chizh-Shina shop map and bay schedule details", "note", "Shop map",
        project="chizh-shina", session_id="mcp", chain_id=sec_ch,
    )
    assert n_res["id"]

    # Folder was auto-created on secondary chain
    assert _bd._folder_exists(uid, "chizh-shina", chain_id=sec_ch) is True
    # Folder is completely invisible to primary chain
    assert _bd._folder_exists(uid, "chizh-shina", chain_id=prim_ch) is False

    # 2) Secondary chain pins 'chizh-shina' on same session_id='mcp' -> succeeds (no 422 'no folder')
    sec_pin = _bd.act(uid, "", "pin", project="chizh-shina", session_id="mcp", chain_id=sec_ch)
    assert sec_pin["pinned"] is True
    assert sec_pin["project"] == "chizh-shina"

    # Primary chain session 'mcp' remains pinned to 'skv' and untouched
    assert _bd.session_project(uid, "mcp", chain_id=prim_ch) == "skv"
    assert _bd.session_project(uid, "mcp", chain_id=sec_ch) == "chizh-shina"

    # 3) Secondary chain pinning a brand-new slug directly also auto-creates its folder
    direct_pin = _bd.act(uid, "", "pin", project="brand-new-shop", session_id="mcp2", chain_id=sec_ch)
    assert direct_pin["pinned"] is True
    assert direct_pin["project"] == "brand-new-shop"
    assert direct_pin["folder_created"] is True
    assert _bd._folder_exists(uid, "brand-new-shop", chain_id=sec_ch) is True
    assert _bd._folder_exists(uid, "brand-new-shop", chain_id=prim_ch) is False

    # 4) Explicit create_folder action inside board works and is idempotent + chain-isolated
    cf1 = _bd.act(uid, "", "create_folder", "Tire operations", title="Tire Ops", project="tire-ops", chain_id=sec_ch)
    assert cf1["action"] == "create_folder"
    assert cf1["project"] == "tire-ops"
    assert cf1["created"] is True
    cf2 = _bd.act(uid, "", "create_folder", project="tire-ops", chain_id=sec_ch)
    assert cf2["created"] is False
    assert cf2["idempotent"] is True
    assert cf2["id"] == cf1["id"]
    assert _bd._folder_exists(uid, "tire-ops", chain_id=prim_ch) is False

    # 5) Invalid slug still raises ValueError (maps to HTTP 422)
    with pytest.raises(ValueError):
        _bd.act(uid, "", "pin", project="bad slug!", session_id="mcp", chain_id=sec_ch)
    with pytest.raises(ValueError):
        _bd.act(uid, "", "create_folder", project="../escape", chain_id=sec_ch)

    # 6) Cross-chain slug collision ('skv') creates chain-scoped folder without touching primary P_SKV
    sec_skv = _bd.act(uid, "", "create_folder", "Secondary SKV", title="Sec SKV", project="skv", chain_id=sec_ch)
    assert sec_skv["created"] is True
    assert sec_skv["id"] != "P_SKV"
    prim_items = _bd.items(uid, include_closed=True, chain_id=prim_ch)
    prim_projects = {i.get("project") for i in prim_items}
    assert "chizh-shina" not in prim_projects
    assert "brand-new-shop" not in prim_projects
    assert "tire-ops" not in prim_projects
    prim_skv_folders = [i for i in prim_items if i.get("kind") == "folder" and i.get("project") == "skv"]
    assert len(prim_skv_folders) == 1
    assert prim_skv_folders[0]["title"] == "SKV Network"

    # 7) Secondary chain turn with note='pin chizh-shina' also succeeds without 'no folder'
    turn_res = _bd.apply_turn(
        uid,
        user_message="Pin chizh-shina project",
        note="pin chizh-shina",
        draft="Pinned chizh-shina.",
        session_id="mcp",
        chain_id=sec_ch,
    )
    assert turn_res["verdict"] == "pass"
    assert turn_res["active_project"] == "chizh-shina"
    assert turn_res["pinned"] is True


