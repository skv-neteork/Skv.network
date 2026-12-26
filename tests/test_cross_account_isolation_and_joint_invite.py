"""Comprehensive end-to-end security & QA test suite:
1. Strict cross-account isolation (Account A vs Account B) across:
   - ASGI V7AuthMiddleware (user_id query/body override, /event/{id} cross-account 404, 401 without key)
   - Memory (events, FTS5, L1/L2, lines=all, direct event_id, chain_id spoofing, MultiTenantMetadataStore)
   - Board (tasks, notes, project folders, pin, cleanup)
   - Drive (T177: drive_files + drive_chunks + FTS5)
   - Vault & Connections (T179: service_connections, /v/setup/<token>, vault_inject, Mode B opt-in)
   - Full Memory Export (T180: build_export_zip + create_export_download + resolve_export_download owner-binding)
   - Feedback (T178: feedback_store list_feedback & triage_feedback owner-only boundaries)
2. Joint Project cross-account invite flow (joint_projects):
   - Create -> Invite Account B -> Accept -> Shared collaboration (both read/write project memory)
   - Strict boundary enforcement while active (Account B cannot read A's personal memory, board, drive, vault, export)
   - Instant revocation (revoke & leave -> immediate 403/404 and hidden contributions)
"""
from __future__ import annotations

import ast
import base64
import json
import os
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

ACCOUNT_A = "alice_sec@example.com"
ACCOUNT_B = "bob_sec@example.com"
ACCOUNT_C = "carol_sec@example.com"
OWNER_EMAIL = "denizchavdarov@gmail.com"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Isolated multi-account SKV environment with real SQLite DBs, real API keys, Vault key, and V7AuthMiddleware."""
    store_dir = tmp_path / "metadata_store"
    store_dir.mkdir(parents=True, exist_ok=True)
    shared_db = store_dir / "shared_master.db"
    export_dir = tmp_path / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)

    # Vault master key (32 bytes base64)
    key_file = tmp_path / "vault.key"
    key_file.write_text(base64.b64encode(os.urandom(32)).decode(), encoding="utf-8")

    from app import (
        account_memory,
        api_keys,
        drive_files,
        joint_projects as jp,
        memory_export as me,
        memory_v2,
        semantic,
        shelves,
        vault,
        v7_auth,
    )

    monkeypatch.setattr(v7_auth, "KEYS_DB", str(shared_db))
    monkeypatch.setattr(api_keys, "MASTER_DB", str(shared_db))
    monkeypatch.setattr(vault, "MASTER_DB", str(shared_db))
    monkeypatch.setattr(vault, "KEY_FILE", str(key_file))
    monkeypatch.setattr(vault, "_aead", None)
    monkeypatch.setattr(jp, "MASTER", str(shared_db))
    monkeypatch.setattr(jp, "STORE", str(store_dir) + "/")
    monkeypatch.setattr(jp, "_RATE", {})
    monkeypatch.setattr(drive_files, "META_BASE", str(store_dir))
    monkeypatch.setattr(shelves, "BASE_DIR", str(store_dir))
    monkeypatch.setattr(memory_v2, "BASE_DIR", str(store_dir))
    monkeypatch.setattr(semantic, "BASE_DIR", str(store_dir))
    monkeypatch.setattr(me, "TMP_EXPORT_DIR", str(export_dir))
    monkeypatch.setattr(me, "_DOWNLOAD_TOKENS", {})
    account_memory._SCHEMA_DONE.clear()

    # Issue real API keys in isolated shared_master.db
    conn = sqlite3.connect(str(shared_db))
    conn.execute("""CREATE TABLE IF NOT EXISTS user_api_keys (
        api_key TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        is_active INTEGER DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    api_keys.ensure_schema(conn)
    key_a_info = api_keys.issue_named(ACCOUNT_A, "main-a", conn=conn)
    key_b_info = api_keys.issue_named(ACCOUNT_B, "main-b", conn=conn)
    key_c_info = api_keys.issue_named(ACCOUNT_C, "main-c", conn=conn)
    key_owner_info = api_keys.issue_named(OWNER_EMAIL, "owner-main", conn=conn)
    conn.commit()
    conn.close()

    # Initialize per-user DBs
    for uid in (ACCOUNT_A, ACCOUNT_B, ACCOUNT_C, OWNER_EMAIL):
        account_memory.ensure_user_db(uid, base_dir=str(store_dir))

    # Minimal Starlette ASGI app wrapped in real V7AuthMiddleware to test HTTP auth/scoping boundary
    async def echo_auth(request):
        body = {}
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            try:
                body = await request.json()
            except Exception:
                body = {}
        return JSONResponse({
            "state_user": getattr(request.state, "user_id", None),
            "query_user": request.query_params.get("user_id"),
            "body_user": body.get("user_id") if isinstance(body, dict) else None,
            "path": request.url.path,
        })

    asgi_app = Starlette(routes=[
        Route("/api/v7/search", echo_auth, methods=["POST"]),
        Route("/api/v7/board", echo_auth, methods=["GET", "POST"]),
        Route("/api/v7/connections", echo_auth, methods=["GET", "POST"]),
        Route("/api/v7/memory/export", echo_auth, methods=["POST"]),
        Route("/api/v7/memory/export/{token}", echo_auth, methods=["GET"]),
        Route("/api/v7/event/{event_id:path}", echo_auth, methods=["GET"]),
    ])
    asgi_app.add_middleware(v7_auth.V7AuthMiddleware)
    client = TestClient(asgi_app)

    return {
        "client": client,
        "store_dir": store_dir,
        "shared_db": shared_db,
        "export_dir": export_dir,
        "key_a": key_a_info["api_key"],
        "chain_a": key_a_info["chain_id"],
        "key_b": key_b_info["api_key"],
        "chain_b": key_b_info["chain_id"],
        "key_c": key_c_info["api_key"],
        "chain_c": key_c_info["chain_id"],
        "key_owner": key_owner_info["api_key"],
    }


def _hdr(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _seed_account_a_memory(env) -> dict:
    """Populate Account A's DB with personal events, FTS5, L1, L2."""
    from app import account_memory

    store_dir = str(env["store_dir"])
    ev_id = f"{ACCOUNT_A}::ev_alpha_secret_1"
    account_memory.queue_turn(
        store_dir,
        ACCOUNT_A,
        ev_id,
        "What is Alice's top-secret project code?",
        "ALPHA_SECRET_MARKER_9911 is Alice's private launch code.",
        source="chat",
        topic="alpha-secret",
        chain_id=env["chain_a"],
    )
    db_a = os.path.join(store_dir, account_memory.account_db_name(ACCOUNT_A) + ".db")
    c = sqlite3.connect(db_a)
    c.execute(
        "INSERT OR REPLACE INTO summary_l1 (session_id, user_id, topic, summary_text, message_count) VALUES (?,?,?,?,?)",
        ("sess_a1", ACCOUNT_A, "alpha", "ALPHA_L1_SUMMARY_8822 private summary", 3),
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS summary_l2_blocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT, text TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    c.execute(
        "INSERT INTO summary_l2_blocks (session_id, text) VALUES (?,?)",
        ("sess_a1", "ALPHA_L2_BLOCK_7733 private l2 architecture"),
    )
    c.commit()
    c.close()
    return {"event_id": ev_id, "db_a": db_a}


# ===========================================================================
# PART 1: STRICT CROSS-ACCOUNT ISOLATION (Account A vs Account B)
# ===========================================================================

def test_v7_auth_middleware_enforces_account_isolation(env):
    """V7AuthMiddleware rejects unauthenticated calls, overwrites spoofed user_id, and blocks cross-account /event/."""
    client = env["client"]

    # 1. Missing or invalid key -> 401
    assert client.post("/api/v7/search", json={"user_id": ACCOUNT_A, "query_text": "test"}).status_code == 401
    assert client.post("/api/v7/search", headers=_hdr("sk_invalid_0000"), json={"user_id": ACCOUNT_A}).status_code == 401

    # 2. Account B spoofing user_id=ACCOUNT_A in JSON body and query string -> overwritten to ACCOUNT_B
    r = client.post(
        "/api/v7/search",
        params={"user_id": ACCOUNT_A},
        headers=_hdr(env["key_b"]),
        json={"user_id": ACCOUNT_A, "query_text": "secret", "lines": "all"},
    )
    assert r.status_code == 200
    d = r.json()
    assert d["state_user"] == ACCOUNT_B
    assert d["query_user"] == ACCOUNT_B
    assert d["body_user"] == ACCOUNT_B

    # 3. Account B trying to read Account A's direct event_id or bare event tail -> 404
    assert client.get(f"/api/v7/event/{ACCOUNT_A}::ev_alpha_secret_1", headers=_hdr(env["key_b"])).status_code == 404
    assert client.get("/api/v7/event/ev_alpha_secret_1", headers=_hdr(env["key_b"])).status_code == 404

    # 4. Account A CAN access its own event path
    r_a = client.get(f"/api/v7/event/{ACCOUNT_A}::ev_alpha_secret_1", headers=_hdr(env["key_a"]))
    assert r_a.status_code == 200
    assert r_a.json()["state_user"] == ACCOUNT_A


def test_cross_account_memory_isolation(env):
    """Account B cannot search or read Account A's memory via FTS5, text_search, L1/L2, or MultiTenantMetadataStore."""
    from app import memory_v2_windows as mvw, search_text as st, semantic as sem
    from app.multi_tenant_store import MultiTenantMetadataStore

    seeded = _seed_account_a_memory(env)

    # Account A finds its own secret via FTS5
    fts_a = sem.fts_ranked(ACCOUNT_A, "Alice private launch code", limit=5)
    assert any(eid == seeded["event_id"] for eid, _ in fts_a)

    # Account B searching via FTS5 and text_search (source='all') -> 0 hits
    assert sem.fts_ranked(ACCOUNT_B, "Alice private launch code", limit=10) == []
    hits_b = st.text_search(ACCOUNT_B, "Alice private launch code", top_k=10, source="all")
    assert hits_b == []

    # Account B reading L2 blocks -> 0 blocks from Account A
    l2_b = mvw.list_l2_blocks(ACCOUNT_B, 50)
    assert all("ALPHA_L2_BLOCK_7733" not in json.dumps(b) for b in l2_b)

    # MultiTenantMetadataStore direct isolation check
    mts = MultiTenantMetadataStore(base_dir=str(env["store_dir"]))
    assert mts.batch_get_metadata(ACCOUNT_B, [seeded["event_id"]]) == {}
    assert mts.get_full_dialogue(ACCOUNT_B, seeded["event_id"]) is None
    assert seeded["event_id"] in mts.batch_get_metadata(ACCOUNT_A, [seeded["event_id"]])


def test_cross_account_board_isolation(env):
    """Account B cannot read, update, close, pin, or cleanup Account A's board items/folders."""
    from app import board

    # Account A creates folder, task, note
    board.act(ACCOUNT_A, "", "create_folder", "", "folder", "Alice Secret Folder", 2, "", "", "", "", "", "", "", None, "agent", env["chain_a"], "", project="secret_proj_a")
    res_task = board.act(ACCOUNT_A, "", "add", "Deploy confidential module", "task", "ALICE_BOARD_TASK_4411", 1, "", "", "", "", "", "", "", None, "agent", env["chain_a"], "", project="secret_proj_a")
    task_id_a = res_task["item"]["item_id"]
    board.act(ACCOUNT_A, "", "add", "Private note body", "note", "ALICE_BOARD_NOTE_5522", 2, "", "", "", "", "", "", "", None, "agent", env["chain_a"], "", project="secret_proj_a")

    # Account B lists board (even guessing Account A's chain_id) -> 0 items from Account A
    items_b = board.items(ACCOUNT_B, include_closed=True)
    assert all(i.get("item_id") != task_id_a for i in items_b)
    assert "ALICE_BOARD_TASK_4411" not in json.dumps(items_b)
    assert "ALICE_BOARD_NOTE_5522" not in json.dumps(items_b)

    # Account B attempts done / remove on Account A's task_id -> KeyError/ValueError (not found in B's DB)
    for action in ("done", "remove"):
        with pytest.raises((KeyError, ValueError)):
            board.act(ACCOUNT_B, task_id_a, action, "HACKED_BY_B", "task", "", 2, "", "", "hacked", "", "", "", "", None, "agent", env["chain_a"], "", project="secret_proj_a")
    # Account B calling update with Account A's task_id only writes into B's own DB, never touching A's DB
    board.act(ACCOUNT_B, task_id_a, "update", "HACKED_BY_B", "task", "", 2, "", "", "", "", "", "", "", None, "agent", env["chain_a"], "", project="secret_proj_a")

    # Account B runs cleanup on project name 'secret_proj_a' -> must NOT affect Account A
    try:
        board.act(ACCOUNT_B, "", "cleanup", "", "task", "", 2, "", "", "", "", "", "", "", None, "agent", env["chain_b"], "", project="secret_proj_a")
    except (KeyError, ValueError):
        pass

    # Verify Account A's board is completely untouched
    items_a = board.items(ACCOUNT_A, include_closed=True)
    assert any(i.get("item_id") == task_id_a and i.get("title") == "ALICE_BOARD_TASK_4411" for i in items_a)
    assert "HACKED_BY_B" not in json.dumps(items_a)


def test_cross_account_drive_t177_isolation(env):
    """T177: Account B cannot list, search (drive_chunks + FTS5), or read Account A's Drive files."""
    from app import drive_files, drive_indexer

    file_id_a = "gd_alice_file_9001"
    conn, own = drive_files._open(ACCOUNT_A)
    try:
        conn.execute(
            """INSERT OR REPLACE INTO drive_files
               (drive_file_id, chain_id, name, size, mime, web_link, description, status, media_kind, index_status, tags)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                file_id_a,
                env["chain_a"],
                "alice_blueprint.py",
                256,
                "text/x-python",
                "https://drive.google.com/file/d/gd_alice_file_9001/view",
                "Alice confidential blueprint",
                "live",
                "code",
                "ready",
                "secret",
            ),
        )
        drive_indexer.index_file(
            conn,
            env["chain_a"],
            file_id_a,
            name="alice_blueprint.py",
            mime="text/x-python",
            size=72,
            content=b"# DRIVE_CONFIDENTIAL_BLUEPRINT_5544\ndef secret_launch(): return 42\n",
            description="Alice confidential blueprint",
        )
        conn.commit()
    finally:
        if own:
            conn.close()

    # Account A sees its own file via FTS5 chunk search
    hits_a = drive_files.search(ACCOUNT_A, env["chain_a"], "DRIVE_CONFIDENTIAL_BLUEPRINT_5544")
    assert len(hits_a) >= 1

    # Account B list / search (even guessing Account A's chain_id!) -> 0 files, 0 hits
    assert drive_files.list_files(ACCOUNT_B, env["chain_b"]).get("files", []) == []
    assert drive_files.list_files(ACCOUNT_B, env["chain_a"]).get("files", []) == []
    assert drive_files.search(ACCOUNT_B, env["chain_b"], "DRIVE_CONFIDENTIAL_BLUEPRINT_5544") == []
    assert drive_files.search(ACCOUNT_B, env["chain_a"], "DRIVE_CONFIDENTIAL_BLUEPRINT_5544") == []

    # Account B read by Account A's file_id (even guessing chain_a) -> not_found
    rd_b = drive_files.read_file(ACCOUNT_B, env["chain_a"], file_id_a)
    assert rd_b["ok"] is False and rd_b["error"] == "not_found"


def test_cross_account_vault_and_connections_t179_isolation(env):
    """T179: Account B cannot see, call, disable, or inject Account A's connections/secrets or replay /v/setup."""
    from app import connections as conn_mod, vault_inject

    # Account A registers Mode A connection and completes /v/setup/<token>
    reg = conn_mod.register_connection(
        ACCOUNT_A,
        env["chain_a"],
        conn_id="linear_a",
        service="Linear",
        base_url="https://api.linear.app",
        protocol="rest",
        auth_type="bearer",
        purpose="Alice issues",
    )
    assert reg["ok"] is True and reg["status"] == "pending_secret"
    setup_token = reg["setup_url"].rsplit("/", 1)[-1]

    done = conn_mod.complete_setup_token(setup_token, "lin_api_ALICE_SUPERSECRET_999")
    assert done["ok"] is True and done["status"] == "active"

    # Setup token is burned (cannot be replayed/hijacked)
    assert conn_mod.peek_setup_token(setup_token) is None
    with pytest.raises(ValueError):
        conn_mod.complete_setup_token(setup_token, "attacker_value")

    # Account B lists connections (even guessing Account A's chain_id) -> empty
    assert conn_mod.list_connections(ACCOUNT_B, env["chain_b"]) == []
    assert conn_mod.list_connections(ACCOUNT_B, env["chain_a"]) == []

    # Account B cannot call Account A's connection -> KeyError (404)
    with pytest.raises(KeyError):
        vault_inject.inject_connection(ACCOUNT_B, env["chain_a"], "linear_a", "steal data", path="/graphql")

    # Account B cannot disable Account A's connection -> KeyError (404)
    with pytest.raises(KeyError):
        conn_mod.disable_connection(ACCOUNT_B, env["chain_a"], "linear_a")

    # Account B cannot inject Account A's vault secret directly -> fail (no such secret)
    inj = vault_inject.inject(
        ACCOUNT_B,
        "linear_a",
        "steal secret",
        "GET",
        "https://api.linear.app/graphql",
        headers={"Authorization": "Bearer [vault:linear_a]"},
    )
    assert inj["status"] == "fail" and "no such secret" in inj["reason"]

    # Mode B setting for Account B does not affect Account A
    conn_mod.set_chat_direct_enabled(ACCOUNT_B, True)
    assert conn_mod.get_chat_direct_enabled(ACCOUNT_B) is True
    assert conn_mod.get_chat_direct_enabled(ACCOUNT_A) is False


def test_cross_account_memory_export_t180_isolation(env):
    """T180: Account B's export ZIP has 0 data of Account A AND download token is strictly bound to owner user_id."""
    from app import account_memory, memory_export as me

    seeded = _seed_account_a_memory(env)
    db_a = seeded["db_a"]
    db_b = os.path.join(str(env["store_dir"]), account_memory.account_db_name(ACCOUNT_B) + ".db")

    # Account A creates export download token
    exp_a = me.create_export_download(ACCOUNT_A, db_a, out_dir=str(env["export_dir"]))
    assert exp_a["ok"] is True
    token_a = exp_a["token"]

    # CRITICAL IDOR CHECK: resolve_export_download MUST enforce owner user_id when passed,
    # AND v7_memory.memory_export_download MUST pass authenticated user_id!
    assert me.resolve_export_download(token_a, user_id=ACCOUNT_B) is None, (
        "IDOR VULNERABILITY: Account B resolved Account A's export download token!"
    )
    rec_a = me.resolve_export_download(token_a, user_id=ACCOUNT_A)
    assert rec_a is not None and rec_a["user_id"] == ACCOUNT_A

    # Verify v7_memory.py route memory_export_download enforces _key_line + user_id=uid
    v7_mem_src = (SRC / "app" / "routers" / "v7_memory.py").read_text(encoding="utf-8")
    tree = ast.parse(v7_mem_src)
    fn_node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "memory_export_download")
    fn_src = ast.get_source_segment(v7_mem_src, fn_node) or ""
    assert "_key_line" in fn_src and "user_id=" in fn_src, (
        "IDOR VULNERABILITY: memory_export_download does not bind token resolution to authenticated user_id!"
    )

    # Account B's own export ZIP contains strictly 0 data of Account A
    exp_b = me.build_export_zip(ACCOUNT_B, db_b, out_dir=str(env["export_dir"]), include_connections=True)
    assert exp_b["ok"] is True
    with zipfile.ZipFile(exp_b["zip_path"], "r") as zfb:
        all_b = "\n".join(zfb.read(n).decode("utf-8", "replace") for n in zfb.namelist())
        assert "ALPHA_SECRET_MARKER_9911" not in all_b
        assert "ALPHA_L1_SUMMARY_8822" not in all_b
        assert ACCOUNT_A not in all_b


def test_cross_account_feedback_t178_isolation(env):
    """T178: Non-owner Account B sees only own feedback and gets PermissionError (403) on triage."""
    from app import feedback_store as fs

    db_path = str(env["shared_db"])
    fa = fs.save_feedback(db_path, user_id=ACCOUNT_A, fb_type="bug", title="Alice bug", description="FEEDBACK_SECRET_ISSUE_A_3322")
    fb = fs.save_feedback(db_path, user_id=ACCOUNT_B, fb_type="bug", title="Bob bug", description="FEEDBACK_ISSUE_B_4411")

    # Non-owner Account B sees ONLY Bob's feedback
    list_b = fs.list_feedback(db_path, user_id=ACCOUNT_B, is_owner=False)
    assert any(r["id"] == fb["feedback_id"] for r in list_b)
    assert all(r["id"] != fa["feedback_id"] for r in list_b)
    assert "FEEDBACK_SECRET_ISSUE_A_3322" not in json.dumps(list_b)

    # Non-owner Account B cannot triage Account A's feedback -> PermissionError (403)
    with pytest.raises(PermissionError):
        fs.triage_feedback(db_path, fa["feedback_id"], is_owner=False, status="fixed", resolution_note="spoofed")

    # Owner CAN see both and triage
    list_own = fs.list_feedback(db_path, user_id=OWNER_EMAIL, is_owner=True)
    assert any(r["id"] == fa["feedback_id"] for r in list_own)
    triaged = fs.triage_feedback(db_path, fa["feedback_id"], is_owner=True, status="triaged", resolution_note="owner ack")
    assert triaged["status"] == "triaged"


# ===========================================================================
# PART 2: JOINT PROJECT INVITE, BOUNDARY ISOLATION & REVOCATION
# ===========================================================================

def test_joint_project_cross_account_invite_boundaries_and_revoke(env):
    """Full joint project lifecycle across two separate accounts:
    1. Account A creates project -> invites Account B -> Account B accepts -> both share project memory.
    2. While active: Account B sees ONLY joint project events; NEVER A's personal memory, board, drive, vault, export.
    3. Instant revocation (revoke & leave): immediate 403/404 and contributions hidden.
    """
    from app import (
        account_memory,
        board,
        connections as conn_mod,
        drive_files,
        drive_indexer,
        joint_projects as jp,
        memory_export as me,
        search_text as st,
        vault_inject,
    )

    store_dir = str(env["store_dir"])

    # Seed Account A's private assets (memory, board, drive, vault/connection, export)
    seeded = _seed_account_a_memory(env)
    board.act(ACCOUNT_A, "", "add", "Alice private work", "task", "ALICE_PRIVATE_TASK_7788", 1, "", "", "", "", "", "", "", None, "agent", env["chain_a"], "", project="private_a")
    conn_d, own_d = drive_files._open(ACCOUNT_A)
    try:
        conn_d.execute(
            """INSERT OR REPLACE INTO drive_files
               (drive_file_id, chain_id, name, size, mime, web_link, description, status, media_kind, index_status, tags)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            ("gd_a_priv_1", env["chain_a"], "priv_a.txt", 64, "text/plain", "https://drive.google.com/file/d/gd_a_priv_1/view", "Private A", "live", "text", "ready", ""),
        )
        drive_indexer.index_file(
            conn_d,
            env["chain_a"],
            "gd_a_priv_1",
            name="priv_a.txt",
            mime="text/plain",
            size=24,
            content=b"ALICE_PRIVATE_DRIVE_6677",
            description="Private A",
        )
        conn_d.commit()
    finally:
        if own_d:
            conn_d.close()
    reg_a = conn_mod.register_connection(ACCOUNT_A, env["chain_a"], conn_id="priv_svc_a", service="Stripe", base_url="https://api.stripe.com", auth_type="bearer")
    conn_mod.complete_setup_token(reg_a["setup_url"].rsplit("/", 1)[-1], "sk_live_ALICE_PRIVATE_STRIPE_1111")
    exp_a = me.create_export_download(ACCOUNT_A, seeded["db_a"], out_dir=str(env["export_dir"]))
    export_token_a = exp_a["token"]

    # --- STEP 1: Account A creates Joint Project ---
    cr = jp.create(env["key_a"], "Joint Rocket Launch")
    assert cr["ok"] is True
    pid = cr["project_id"]
    proj_key_a = cr["project_key"]

    # --- STEP 2: Account A invites Account B ---
    inv = jp.invite(env["key_a"], pid, ACCOUNT_B)
    assert inv["ok"] is True

    # Account B sees pending invite
    invs_b = jp.invites(env["key_b"])
    assert any(i["project_id"] == pid for i in invs_b["invites"])

    # --- STEP 3: Account B accepts invite -> receives its own project_key_B ---
    acc = jp.accept(env["key_b"], pid)
    assert acc["ok"] is True
    proj_key_b = acc["project_key"]
    assert proj_key_b != proj_key_a

    # Verify project_key_B belongs to Account B (NOT Account A)
    uid_pb, ch_pb, _, _ = jp.caller(proj_key_b)
    uid_pa, ch_pa, _, _ = jp.caller(proj_key_a)
    assert uid_pb == ACCOUNT_B and uid_pa == ACCOUNT_A

    # --- STEP 4: Both A and B write to the joint project & search shared events ---
    ev_proj_a = f"{ACCOUNT_A}::jp_ev_a1"
    ev_proj_b = f"{ACCOUNT_B}::jp_ev_b1"
    account_memory.queue_turn(
        store_dir, ACCOUNT_A, ev_proj_a,
        "Joint launch milestone?", "JOINT_ROCKET_DECISION_A_101: engine test Friday",
        source="agent", topic="joint", chain_id=ch_pa,
    )
    assert jp.record(proj_key_a, [ev_proj_a]) == 1

    account_memory.queue_turn(
        store_dir, ACCOUNT_B, ev_proj_b,
        "Telemetry status?", "JOINT_ROCKET_TELEMETRY_B_202: all sensors green",
        source="agent", topic="joint", chain_id=ch_pb,
    )
    assert jp.record(proj_key_b, [ev_proj_b]) == 1

    # Account B searches joint project -> sees Account A's shared project event
    sb = jp.search(proj_key_b, "JOINT_ROCKET_DECISION_A_101", pid=pid)
    assert sb["ok"] is True and len(sb["hits"]) == 1
    assert "JOINT_ROCKET_DECISION_A_101" in sb["hits"][0]["text"]
    assert sb["hits"][0]["member"] == ACCOUNT_A

    # Account A searches joint project -> sees Account B's shared project event
    sa = jp.search(proj_key_a, "JOINT_ROCKET_TELEMETRY_B_202", pid=pid)
    assert sa["ok"] is True and len(sa["hits"]) == 1
    assert "JOINT_ROCKET_TELEMETRY_B_202" in sa["hits"][0]["text"]
    assert sa["hits"][0]["member"] == ACCOUNT_B

    # Project info shows both active members and intact hash-chained audit log
    info_b = jp.info(proj_key_b, pid)
    assert info_b["ok"] is True and info_b["audit_chain_ok"] is True

    # --- STEP 5: STRICT BOUNDARIES WHILE INVITE IS ACTIVE ---
    # 5a. Joint search NEVER returns Account A's personal memory
    assert jp.search(proj_key_b, "ALPHA_SECRET_MARKER_9911", pid=pid)["hits"] == []

    # 5b. Account B's project key resolves to ACCOUNT_B in V7AuthMiddleware -> cannot access A's /event/{id}
    assert env["client"].get(f"/api/v7/event/{seeded['event_id']}", headers=_hdr(proj_key_b)).status_code == 404
    assert st.text_search(uid_pb, "ALPHA_SECRET_MARKER_9911", top_k=10, source="all") == []

    # 5c. Account B cannot see Account A's board
    assert "ALICE_PRIVATE_TASK_7788" not in json.dumps(board.items(uid_pb, include_closed=True))

    # 5d. Account B cannot see Account A's Drive
    assert drive_files.search(uid_pb, ch_pb, "ALICE_PRIVATE_DRIVE_6677") == []

    # 5e. Account B cannot see or call Account A's Vault/Connections
    assert conn_mod.list_connections(uid_pb, ch_pb) == []
    with pytest.raises(KeyError):
        vault_inject.inject_connection(uid_pb, ch_pb, "priv_svc_a", "leak")

    # 5f. Account B cannot resolve Account A's export download token
    assert me.resolve_export_download(export_token_a, user_id=uid_pb) is None

    # --- STEP 6: INSTANT REVOCATION (revoke) ---
    rev = jp.revoke(env["key_a"], pid, ACCOUNT_B)
    assert rev["ok"] is True

    # Immediately after revoke:
    # - Account B gets 403 on joint search
    with pytest.raises(jp.JPError) as ei_search:
        jp.search(proj_key_b, "JOINT_ROCKET_DECISION_A_101", pid=pid)
    assert ei_search.value.code == 403

    # - Account B gets 404 on project info
    with pytest.raises(jp.JPError) as ei_info:
        jp.info(proj_key_b, pid)
    assert ei_info.value.code == 404

    # - Account B's project key is immediately unbound and cannot record new events
    assert jp.bound_project(proj_key_b) is None
    assert jp.record(proj_key_b, [f"{ACCOUNT_B}::jp_ev_b_after_revoke"]) == 0

    # - Account A no longer sees revoked Account B's contributions
    assert jp.search(proj_key_a, "JOINT_ROCKET_TELEMETRY_B_202", pid=pid)["hits"] == []

    # --- STEP 7: LEAVE flow (Account C joins and leaves -> instant 403/404) ---
    assert jp.invite(env["key_a"], pid, ACCOUNT_C)["ok"] is True
    acc_c = jp.accept(env["key_c"], pid)
    proj_key_c = acc_c["project_key"]
    assert jp.search(proj_key_c, "JOINT_ROCKET_DECISION_A_101", pid=pid)["ok"] is True

    lv = jp.leave(env["key_c"], pid)
    assert lv["ok"] is True and lv["left"] is True

    with pytest.raises(jp.JPError) as ei_c_search:
        jp.search(proj_key_c, "JOINT_ROCKET_DECISION_A_101", pid=pid)
    assert ei_c_search.value.code == 403

    with pytest.raises(jp.JPError) as ei_c_info:
        jp.info(proj_key_c, pid)
    assert ei_c_info.value.code == 404
