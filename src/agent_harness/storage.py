"""Versioned SQLite bootstrap, backup and integrity checks for a project Hub."""

from __future__ import annotations

import os
import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

from agent_harness.common import lock


SCHEMA_VERSION = 17
BACKUP_RETENTION = 5


SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,username TEXT UNIQUE NOT NULL,salt TEXT NOT NULL,password_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,user_id TEXT,csrf TEXT NOT NULL,expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,owner_id TEXT NOT NULL,admin_agent_id TEXT,paused INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS project_users(project_id TEXT,user_id TEXT,PRIMARY KEY(project_id,user_id));
CREATE TABLE IF NOT EXISTS nodes(name TEXT PRIMARY KEY,owner_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS agents(id TEXT PRIMARY KEY,project_id TEXT NOT NULL,name TEXT NOT NULL,owner_id TEXT NOT NULL,node TEXT NOT NULL,backend_project TEXT NOT NULL,model TEXT NOT NULL,effort TEXT NOT NULL,timeout INTEGER NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,last_message INTEGER NOT NULL DEFAULT 0,configuring INTEGER NOT NULL DEFAULT 0,UNIQUE(node,backend_project));
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,project_id TEXT NOT NULL,sender_id TEXT NOT NULL,sender_type TEXT NOT NULL,recipient_id TEXT,body TEXT NOT NULL,created_at REAL NOT NULL,causal_task TEXT,mention_agent_id TEXT,conversation_id TEXT,client_message_id TEXT,sender_client TEXT);
CREATE TABLE IF NOT EXISTS conversation_reads(project_id TEXT NOT NULL,user_id TEXT NOT NULL,conversation_id TEXT NOT NULL,last_message INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(project_id,user_id,conversation_id));
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,project_id TEXT NOT NULL,agent_id TEXT NOT NULL,title TEXT NOT NULL,contract TEXT NOT NULL,state TEXT NOT NULL,job TEXT,report TEXT,created_at REAL NOT NULL,cutoff INTEGER NOT NULL DEFAULT 0,error TEXT,processed INTEGER NOT NULL DEFAULT 0,cancel_requested INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_task ON tasks(agent_id) WHERE state IN ('queued','starting','running','unknown');
CREATE TABLE IF NOT EXISTS executions(id TEXT PRIMARY KEY,project_id TEXT NOT NULL,agent_id TEXT NOT NULL,template TEXT NOT NULL,state TEXT NOT NULL,result TEXT,created_at REAL NOT NULL,notified INTEGER NOT NULL DEFAULT 0,reply_to TEXT,cancel_requested INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS invitations(hash TEXT PRIMARY KEY,project_id TEXT NOT NULL,expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT,actor TEXT,action TEXT,details TEXT,created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS agent_cursors(agent_id TEXT,channel TEXT,last_message INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(agent_id,channel));
CREATE TABLE IF NOT EXISTS attachments(id TEXT PRIMARY KEY,project_id TEXT NOT NULL,owner_id TEXT NOT NULL,name TEXT NOT NULL,mime TEXT NOT NULL,size INTEGER NOT NULL,sha256 TEXT NOT NULL,content BLOB NOT NULL,created_at REAL NOT NULL,message_id INTEGER REFERENCES messages(id));
CREATE INDEX IF NOT EXISTS attachments_message ON attachments(message_id);
CREATE TABLE IF NOT EXISTS service_host(id INTEGER PRIMARY KEY CHECK(id=1),owner_account_id TEXT NOT NULL,host_node TEXT);
CREATE TABLE IF NOT EXISTS service_metadata(id INTEGER PRIMARY KEY CHECK(id=1),service_id TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_human_message_submission ON messages(project_id,sender_id,client_message_id) WHERE client_message_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS account_devices(public_key TEXT PRIMARY KEY,account_id TEXT NOT NULL,name TEXT NOT NULL,chain TEXT NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS account_delegates(public_key TEXT PRIMARY KEY,account_id TEXT NOT NULL,name TEXT NOT NULL,scopes TEXT NOT NULL,chain TEXT NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS account_challenges(nonce TEXT PRIMARY KEY,public_key TEXT NOT NULL,expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS account_requests(id TEXT PRIMARY KEY,code_hash TEXT UNIQUE NOT NULL,public_key TEXT NOT NULL,name TEXT NOT NULL,expires REAL NOT NULL,account_id TEXT,chain TEXT,claimed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS account_project_visits(account_id TEXT NOT NULL,project_id TEXT NOT NULL,visited REAL NOT NULL,PRIMARY KEY(account_id,project_id));
CREATE TABLE IF NOT EXISTS account_services(account_id TEXT NOT NULL,server TEXT NOT NULL,joined_at REAL NOT NULL,PRIMARY KEY(account_id,server));

CREATE TABLE IF NOT EXISTS pull_devices(node TEXT PRIMARY KEY,token_hash TEXT UNIQUE NOT NULL,last_seen REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS pull_pairs(hash TEXT PRIMARY KEY,node TEXT NOT NULL,owner_id TEXT NOT NULL,expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pull_bindings(agent_id TEXT PRIMARY KEY,stages TEXT NOT NULL,templates TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pull_jobs(id TEXT PRIMARY KEY,node TEXT NOT NULL,agent_id TEXT NOT NULL,kind TEXT NOT NULL,request TEXT NOT NULL,state TEXT NOT NULL,lease_id TEXT NOT NULL,result TEXT,created_at REAL NOT NULL,cancel_requested INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS employees(id TEXT PRIMARY KEY,name TEXT NOT NULL,owner_id TEXT NOT NULL,node TEXT NOT NULL,settings TEXT NOT NULL,status TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS owner_commands(id TEXT PRIMARY KEY,owner_id TEXT NOT NULL,node TEXT NOT NULL,envelope TEXT NOT NULL,state TEXT NOT NULL,result TEXT,created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS project_memory_notes(id INTEGER PRIMARY KEY AUTOINCREMENT,project_id TEXT NOT NULL,author_id TEXT NOT NULL,body TEXT NOT NULL,created_at REAL NOT NULL,source_task_id TEXT);
CREATE INDEX IF NOT EXISTS project_memory_project ON project_memory_notes(project_id,id);

CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY,applied_at REAL NOT NULL);
"""


SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS account_event_sequences(
    account_id TEXT PRIMARY KEY,
    cursor INTEGER NOT NULL DEFAULT 0 CHECK(cursor >= 0)
);
CREATE TABLE IF NOT EXISTS account_events(
    account_id TEXT NOT NULL,
    cursor INTEGER NOT NULL CHECK(cursor > 0),
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(account_id,cursor)
);
CREATE INDEX IF NOT EXISTS account_events_project ON account_events(account_id,project_id,cursor);
"""


SCHEMA_V3 = """
ALTER TABLE users RENAME TO users_password_legacy;
CREATE TABLE users(id TEXT PRIMARY KEY,username TEXT UNIQUE NOT NULL);
INSERT INTO users(id,username) SELECT id,username FROM users_password_legacy;
DROP TABLE users_password_legacy;
DROP TABLE IF EXISTS sessions;
"""


SCHEMA_V4 = """
DROP TABLE IF EXISTS artifact_tokens;
CREATE TABLE IF NOT EXISTS project_workspaces(
    project_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    node TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ready','needs_choice','unavailable')),
    write_policy TEXT NOT NULL CHECK(write_policy IN ('single_writer','read_shared')),
    updated_at REAL NOT NULL,
    PRIMARY KEY(project_id,node)
);
"""

SCHEMA_V6 = """
CREATE TABLE IF NOT EXISTS direct_transfers(
    id TEXT PRIMARY KEY,
    from_node TEXT NOT NULL,
    to_node TEXT,
    claim_key TEXT,
    owner_id TEXT NOT NULL,
    recipient_id TEXT NOT NULL,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    address TEXT NOT NULL,
    state TEXT NOT NULL,
    transferred INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS direct_transfers_to ON direct_transfers(to_node,state);
"""

SCHEMA_V5 = """
CREATE TABLE IF NOT EXISTS attachment_approvals(
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    node TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    manifest TEXT NOT NULL,
    digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','approved','rejected','closed')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS attachment_approvals_owner
    ON attachment_approvals(owner_id,state,created_at);
"""

# The retired staged-transfer channel left two tables behind. Nothing reads or
# writes them, and the channel itself is gone, so the migration drops them.
SCHEMA_V7 = """
DROP TABLE IF EXISTS file_transfers;
DROP TABLE IF EXISTS file_transfer_tokens;
"""

SCHEMA_V8 = """
CREATE TABLE IF NOT EXISTS permission_requests(
    id TEXT PRIMARY KEY,
    source_task_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    node TEXT NOT NULL,
    reason TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','approved','denied','consumed')),
    continuation_task_id TEXT UNIQUE,
    claimed_job_id TEXT UNIQUE,
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE INDEX IF NOT EXISTS permission_requests_agent ON permission_requests(agent_id,state);
"""

SCHEMA_V9 = """
CREATE TABLE IF NOT EXISTS mcp_approval_policies(
    project_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('permission','attachment','execution')),
    PRIMARY KEY(project_id,owner_id,kind),
    FOREIGN KEY(project_id,owner_id) REFERENCES project_users(project_id,user_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS execution_approval_decisions(
    job_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    approved INTEGER NOT NULL CHECK(approved IN (0,1)),
    decided_at REAL NOT NULL
);
"""

SCHEMA_V10 = """
CREATE TABLE IF NOT EXISTS task_trace(
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    source_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
    parent_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    wake_source_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
    node TEXT NOT NULL,
    node_name TEXT,
    delivery_conversation_id TEXT
);
CREATE INDEX IF NOT EXISTS task_trace_wake_source ON task_trace(wake_source_id) WHERE parent_task_id IS NOT NULL;
"""

SCHEMA_V11 = """
CREATE TABLE IF NOT EXISTS project_work_drafts(
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    creator_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    visibility TEXT NOT NULL CHECK(visibility IN ('group','private')),
    status TEXT NOT NULL CHECK(status IN ('draft','confirmed')),
    current_revision INTEGER NOT NULL CHECK(current_revision > 0),
    prepared_by_admin INTEGER NOT NULL DEFAULT 0 CHECK(prepared_by_admin IN (0,1)),
    confirmed_work_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS project_work_drafts_project
    ON project_work_drafts(project_id,status,updated_at);
CREATE TABLE IF NOT EXISTS project_work_draft_revisions(
    draft_id TEXT NOT NULL REFERENCES project_work_drafts(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK(revision > 0),
    title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    deliverable TEXT NOT NULL,
    acceptance TEXT NOT NULL,
    validation TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    allowed_files TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN ('discuss','implement')),
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(draft_id,revision)
);
CREATE TABLE IF NOT EXISTS project_work_draft_references(
    draft_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    PRIMARY KEY(draft_id,revision,message_id),
    FOREIGN KEY(draft_id,revision) REFERENCES project_work_draft_revisions(draft_id,revision) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS project_work_items(
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    draft_id TEXT,
    draft_revision INTEGER,
    creator_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    visibility TEXT NOT NULL CHECK(visibility IN ('group','private')),
    title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    deliverable TEXT NOT NULL,
    acceptance TEXT NOT NULL,
    validation TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    allowed_files TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN ('discuss','implement')),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0),
    status TEXT NOT NULL CHECK(status IN ('queued','running','waiting','delivered','accepted','blocked')),
    status_reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY(draft_id,draft_revision) REFERENCES project_work_draft_revisions(draft_id,revision)
);
CREATE TABLE IF NOT EXISTS project_work_item_revisions(
    work_id TEXT NOT NULL REFERENCES project_work_items(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK(revision > 0),
    title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    deliverable TEXT NOT NULL,
    acceptance TEXT NOT NULL,
    validation TEXT NOT NULL,
    allowed_files TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(work_id,revision)
);
CREATE INDEX IF NOT EXISTS project_work_items_project
    ON project_work_items(project_id,status,updated_at);
CREATE TABLE IF NOT EXISTS project_work_inputs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id TEXT NOT NULL REFERENCES project_work_items(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('reference','follow-up','reopen','scope-update')),
    body TEXT,
    message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
    actor_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    CHECK((kind='reference' AND message_id IS NOT NULL AND body IS NULL) OR
          (kind IN ('follow-up','reopen','scope-update') AND body IS NOT NULL AND message_id IS NULL))
);
CREATE INDEX IF NOT EXISTS project_work_inputs_work ON project_work_inputs(work_id,id);
CREATE TABLE IF NOT EXISTS project_work_executions(
    id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES project_work_items(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision > 0),
    input_cutoff INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS project_work_executions_work ON project_work_executions(work_id,created_at);
CREATE TABLE IF NOT EXISTS project_work_deliveries(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id TEXT NOT NULL REFERENCES project_work_items(id) ON DELETE CASCADE,
    execution_id TEXT NOT NULL REFERENCES project_work_executions(id) ON DELETE CASCADE,
    summary TEXT NOT NULL,
    links TEXT NOT NULL,
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS project_work_requests(
    project_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    client_request_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    result_kind TEXT NOT NULL,
    result_id TEXT NOT NULL,
    result_revision INTEGER,
    PRIMARY KEY(project_id,actor_id,client_request_id)
);
CREATE TABLE IF NOT EXISTS project_work_draft_discussion(
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    draft_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    FOREIGN KEY(draft_id,revision) REFERENCES project_work_draft_revisions(draft_id,revision) ON DELETE CASCADE
);
"""

SCHEMA_V12 = """
CREATE TABLE IF NOT EXISTS project_work_cards(
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('draft','work')),
    record_id TEXT NOT NULL,
    event TEXT NOT NULL,
    revision INTEGER,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS project_work_cards_project
    ON project_work_cards(project_id,message_id);
INSERT OR IGNORE INTO project_work_cards(message_id,project_id,conversation_id,kind,record_id,event,revision,created_at)
    SELECT d.message_id,w.project_id,w.conversation_id,'work',w.id,'delivered',e.revision,d.created_at
    FROM project_work_deliveries d
    JOIN project_work_items w ON w.id=d.work_id
    JOIN project_work_executions e ON e.id=d.execution_id AND e.work_id=w.id
    JOIN messages m ON m.id=d.message_id AND m.project_id=w.project_id
        AND m.conversation_id=w.conversation_id AND m.causal_task=e.task_id;
"""

SCHEMA_V13 = """
CREATE TABLE IF NOT EXISTS project_tool_results(
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    action TEXT NOT NULL,
    result TEXT NOT NULL
);
"""


SCHEMA_V15 = """
CREATE TABLE IF NOT EXISTS native_approvals(
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    source_task_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    node TEXT NOT NULL,
    operation TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','approved','denied','cancelled')),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    decided_at REAL
);
CREATE INDEX IF NOT EXISTS native_approvals_owner ON native_approvals(owner_id,project_id,state);
CREATE INDEX IF NOT EXISTS native_approvals_job ON native_approvals(job_id,state);
"""


MEMORY_FIELDS = {
    "state": "TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','pending','archived','restricted'))",
    "kind": "TEXT CHECK(kind IN ('rule','decision','fact'))",
    "source_message_id": "INTEGER REFERENCES messages(id) ON DELETE SET NULL",
    "reviewed_by": "TEXT",
    "reviewed_at": "REAL",
    "merged_into": "INTEGER REFERENCES project_memory_notes(id) ON DELETE SET NULL",
}


def _columns(connection, table):
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _v14_layout_current(connection):
    policy = connection.execute("SELECT sql FROM sqlite_master WHERE name='mcp_approval_policies'").fetchone()
    return (
        "archived_at" in _columns(connection, "projects")
        and MEMORY_FIELDS.keys() <= _columns(connection, "project_memory_notes")
        and policy is not None
        and "'memory'" in policy[0]
    )


def _migrate_v14(connection):
    if "archived_at" not in _columns(connection, "projects"):
        connection.execute("ALTER TABLE projects ADD COLUMN archived_at REAL")
    columns = _columns(connection, "project_memory_notes")
    for column, definition in MEMORY_FIELDS.items():
        if column not in columns:
            connection.execute(f"ALTER TABLE project_memory_notes ADD COLUMN {column} {definition}")
    if "state" not in columns:
        # Historical writes have a source task. Quarantine known private sources,
        # which may occur in older turns with an explicit reply recipient.
        connection.execute(
            """UPDATE project_memory_notes AS n SET state=CASE
            WHEN EXISTS (SELECT 1 FROM tasks t WHERE t.id=n.source_task_id AND t.project_id=n.project_id
                AND CASE WHEN json_valid(t.contract) THEN
                    COALESCE(json_extract(t.contract,'$.private_turn'),0) NOT IN (0,'')
                    OR json_extract(t.contract,'$.reply_to') IS NOT NULL
                ELSE 1 END)
            OR EXISTS (SELECT 1 FROM task_trace tr JOIN messages m
                ON m.id IN (tr.source_message_id,tr.wake_source_id)
                WHERE tr.task_id=n.source_task_id AND m.project_id=n.project_id
                  AND (m.recipient_id IS NOT NULL OR m.conversation_id <> 'group:' || n.project_id))
            THEN 'restricted' ELSE 'pending' END WHERE source_task_id IS NOT NULL"""
        )
        connection.execute(
            """UPDATE project_memory_notes AS n SET source_message_id=(
                SELECT m.id FROM task_trace tr JOIN messages m ON m.id IN (tr.source_message_id,tr.wake_source_id)
                WHERE tr.task_id=n.source_task_id AND m.project_id=n.project_id AND m.recipient_id IS NULL
                  AND (m.conversation_id IS NULL OR m.conversation_id='group:' || n.project_id)
                  AND (m.causal_task IS NULL OR m.causal_task NOT LIKE 'draft:%')
                ORDER BY m.id DESC LIMIT 1)
            WHERE n.state='pending'"""
        )
    connection.execute("CREATE INDEX IF NOT EXISTS project_memory_state ON project_memory_notes(project_id,state,id)")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS project_memory_merge ON project_memory_notes(project_id,merged_into)"
    )
    policy = connection.execute("SELECT sql FROM sqlite_master WHERE name='mcp_approval_policies'").fetchone()
    if "'memory'" not in policy[0]:
        connection.execute("ALTER TABLE mcp_approval_policies RENAME TO mcp_approval_policies_v9")
        connection.execute(
            """CREATE TABLE mcp_approval_policies(
                project_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('permission','attachment','execution','memory')),
                PRIMARY KEY(project_id,owner_id,kind),
                FOREIGN KEY(project_id,owner_id) REFERENCES project_users(project_id,user_id) ON DELETE CASCADE
            )"""
        )
        connection.execute("INSERT INTO mcp_approval_policies SELECT * FROM mcp_approval_policies_v9")
        connection.execute("DROP TABLE mcp_approval_policies_v9")


def _v4_layout_current(connection):
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return "project_workspaces" in tables and "project_artifacts" not in tables


def _v15_layout_current(connection):
    return "executor" in _columns(connection, "agents") and bool(_columns(connection, "native_approvals"))


def _v16_layout_current(connection):
    return all("dsh_native_approvals" in _columns(connection, table) for table in ("agents", "pull_jobs"))


def _v17_layout_current(connection):
    return "delivery" in _columns(connection, "native_approvals")


def _private(path, directory=False):
    try:
        os.chmod(path, 0o700 if directory else 0o600)
    except OSError:
        # Windows data-root ACLs are applied by the desktop bootstrap.
        pass


def _open(path):
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _backup(database, backup_root, source_version, target_version):
    backup_root.mkdir(parents=True, exist_ok=True)
    _private(backup_root, directory=True)
    destination = backup_root / (f"collaboration-v{source_version}-to-v{target_version}-{time.time_ns()}.sqlite3")
    with (
        closing(_open(database)) as source,
        closing(sqlite3.connect(destination)) as target,
    ):
        source.backup(target)
        target.commit()
    _private(destination)
    backups = sorted(
        backup_root.glob("collaboration-v*-to-v*-*.sqlite3"),
        key=lambda item: item.stat().st_mtime,
    )
    for stale in backups[:-BACKUP_RETENTION]:
        stale.unlink(missing_ok=True)
    return destination


def _integrity(connection):
    row = connection.execute("PRAGMA quick_check").fetchone()
    if not row or row[0] != "ok":
        raise RuntimeError("协作数据库完整性检查失败")
    if connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
        if not _v14_layout_current(connection):
            raise RuntimeError("协作数据库缺少项目记忆或归档字段")
        if not _v15_layout_current(connection):
            raise RuntimeError("协作数据库缺少逐项审批字段")
        if not _v16_layout_current(connection):
            raise RuntimeError("协作数据库缺少 DSH 审批能力字段")
        if not _v17_layout_current(connection):
            raise RuntimeError("协作数据库缺少审批送达状态")


def inspect_database(database):
    """Validate a SQLite backup and return only non-sensitive metadata."""

    database = Path(database).expanduser().resolve()
    if not database.is_file() or database.is_symlink():
        raise ValueError("备份文件不存在或不是普通文件")
    digest = hashlib.sha256()
    with database.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10)) as connection:
            _integrity(connection)
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise ValueError(f"备份数据库版本 {version} 高于当前程序支持的 {SCHEMA_VERSION}")
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "service_metadata" not in tables or "service_host" not in tables:
                raise ValueError("所选文件不是 Foolship 协作服务备份")
            service = connection.execute("SELECT service_id FROM service_metadata WHERE id=1").fetchone()
            host = connection.execute("SELECT owner_account_id FROM service_host WHERE id=1").fetchone()
            if not service or not host:
                raise ValueError("备份缺少协作服务身份或所有者信息")
            counts = {}
            for table in ("projects", "users"):
                counts[table] = (
                    connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if table in tables else 0
                )
    except sqlite3.Error as exc:
        raise ValueError("备份不是有效的 SQLite 数据库") from exc
    return {
        "path": str(database),
        "size": database.stat().st_size,
        "sha256": digest.hexdigest(),
        "schema_version": version,
        "service_id": service[0],
        "owner_account_id": host[0],
        "projects": counts["projects"],
        "users": counts["users"],
    }


def _copy_database(source, destination):
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with (
            closing(_open(source)) as source_connection,
            closing(sqlite3.connect(temporary)) as target,
        ):
            source_connection.backup(target)
            target.commit()
            _integrity(target)
        _private(temporary)
        os.replace(temporary, destination)
        _private(destination)
    finally:
        temporary.unlink(missing_ok=True)


def create_database_backup(database, destination):
    """Create an atomic, consistent online backup selected by the local owner."""

    database = Path(database).resolve()
    destination = Path(destination).expanduser().resolve()
    if destination == database:
        raise ValueError("备份文件不能覆盖正在使用的协作数据库")
    if destination.exists() and (destination.is_dir() or destination.is_symlink()):
        raise ValueError("备份目标必须是普通文件")
    _copy_database(database, destination)
    return inspect_database(destination)


def restore_database(database, source, backup_root=None):
    """Restore an offline Hub database with automatic pre-restore rollback."""

    database = Path(database).resolve()
    source = Path(source).expanduser().resolve()
    if source == database:
        raise ValueError("不能从正在使用的数据库自身恢复")
    source_info = inspect_database(source)
    backup_root = Path(backup_root or database.parent / "backups").resolve()
    with lock(database.with_suffix(database.suffix + ".restore.lock")):
        safety = _backup(database, backup_root, SCHEMA_VERSION, SCHEMA_VERSION) if database.is_file() else None
        staged = database.with_name(database.name + "." + uuid.uuid4().hex + ".restore")
        try:
            _copy_database(source, staged)
            for suffix in ("-wal", "-shm"):
                Path(str(database) + suffix).unlink(missing_ok=True)
            os.replace(staged, database)
            _private(database)
            try:
                migration = migrate_database(database, backup_root)
            except Exception:
                if safety is not None:
                    _copy_database(safety, staged)
                    for suffix in ("-wal", "-shm"):
                        Path(str(database) + suffix).unlink(missing_ok=True)
                    os.replace(staged, database)
                    _private(database)
                raise
        finally:
            staged.unlink(missing_ok=True)
    return {
        "source": source_info,
        "safety_backup": str(safety) if safety else None,
        "migration": migration,
    }


def migrate_database(database, backup_root=None):
    """Bring a Hub database to the current schema and return migration metadata."""

    database = Path(database).resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    _private(database.parent, directory=True)
    backup_root = Path(backup_root or database.parent / "backups").resolve()
    existed = database.is_file() and database.stat().st_size > 0
    backup = None
    with lock(database.with_suffix(database.suffix + ".migration.lock")):
        with closing(_open(database)) as connection:
            current = int(connection.execute("PRAGMA user_version").fetchone()[0])
            layout_current = _v4_layout_current(connection) if current >= 4 else False
            if current > SCHEMA_VERSION:
                raise RuntimeError(f"协作数据库版本 {current} 高于当前程序支持的 {SCHEMA_VERSION}；请升级应用")
            if (
                current == SCHEMA_VERSION
                and layout_current
                and connection.execute("SELECT 1 FROM sqlite_master WHERE name='attachment_approvals'").fetchone()
                and connection.execute("SELECT 1 FROM sqlite_master WHERE name='permission_requests'").fetchone()
                and connection.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                    "AND name IN ('mcp_approval_policies','execution_approval_decisions')"
                ).fetchone()[0]
                == 2
                and connection.execute("SELECT 1 FROM sqlite_master WHERE name='task_trace'").fetchone()
                and connection.execute("SELECT 1 FROM sqlite_master WHERE name='project_work_items'").fetchone()
                and connection.execute("SELECT 1 FROM sqlite_master WHERE name='project_work_cards'").fetchone()
                and connection.execute("SELECT 1 FROM sqlite_master WHERE name='project_tool_results'").fetchone()
                and _v14_layout_current(connection)
                and _v15_layout_current(connection)
                and _v16_layout_current(connection)
                and _v17_layout_current(connection)
            ):
                _integrity(connection)
                _private(database)
                return {
                    "from": current,
                    "to": current,
                    "backup": None,
                    "migrated": False,
                }
        rewrite_v4 = current >= 4 and not layout_current
        if existed and (current < SCHEMA_VERSION or rewrite_v4):
            backup = _backup(database, backup_root, current, SCHEMA_VERSION)
        with closing(_open(database)) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                if current < 1:
                    for statement in SCHEMA_V1.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR IGNORE INTO service_metadata(id,service_id) VALUES(1,?)",
                        ("service-" + uuid.uuid4().hex,),
                    )
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (1, time.time()),
                    )
                    connection.execute("PRAGMA user_version=1")
                if current < 2:
                    for statement in SCHEMA_V2.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (2, time.time()),
                    )
                    connection.execute("PRAGMA user_version=2")
                if current < 3:
                    for statement in SCHEMA_V3.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (3, time.time()),
                    )
                    connection.execute("PRAGMA user_version=3")
                if current < 4 or rewrite_v4:
                    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if "project_artifacts" in tables:
                        # The short-lived, unreleased v2.1 artifact design is no
                        # longer used.  Preserve its metadata for manual recovery
                        # instead of destroying it during the schema rewrite.
                        retired = "retired_project_artifacts_v21"
                        suffix = 2
                        while retired in tables:
                            retired = f"retired_project_artifacts_v21_{suffix}"
                            suffix += 1
                        connection.execute(f'ALTER TABLE project_artifacts RENAME TO "{retired}"')
                    for statement in SCHEMA_V4.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    for row in connection.execute("SELECT id,settings FROM employees").fetchall():
                        try:
                            settings = json.loads(row["settings"])
                        except (TypeError, ValueError):
                            continue
                        if isinstance(settings, dict) and "remote_path" in settings:
                            settings.pop("remote_path", None)
                            connection.execute(
                                "UPDATE employees SET settings=? WHERE id=?",
                                (json.dumps(settings, ensure_ascii=False, sort_keys=True), row["id"]),
                            )
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (4, time.time()),
                    )
                    connection.execute("PRAGMA user_version=4")
                if (
                    current < 5
                    or not connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='attachment_approvals'"
                    ).fetchone()
                ):
                    for statement in SCHEMA_V5.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (5, time.time()),
                    )
                    connection.execute("PRAGMA user_version=5")
                if (
                    current < 6
                    or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='direct_transfers'").fetchone()
                ):
                    for statement in SCHEMA_V6.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (6, time.time()),
                    )
                    connection.execute("PRAGMA user_version=6")
                if (
                    current < 7
                    or connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name IN ('file_transfers','file_transfer_tokens')"
                    ).fetchone()
                ):
                    for statement in SCHEMA_V7.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (7, time.time()),
                    )
                    connection.execute("PRAGMA user_version=7")
                if (
                    current < 8
                    or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='permission_requests'").fetchone()
                ):
                    for statement in SCHEMA_V8.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (8, time.time()),
                    )
                    connection.execute("PRAGMA user_version=8")
                if (
                    current < 9
                    or connection.execute(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                        "AND name IN ('mcp_approval_policies','execution_approval_decisions')"
                    ).fetchone()[0]
                    != 2
                ):
                    for statement in SCHEMA_V9.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (9, time.time()),
                    )
                    connection.execute("PRAGMA user_version=9")
                if (
                    current < 10
                    or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='task_trace'").fetchone()
                ):
                    for statement in SCHEMA_V10.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (10, time.time()),
                    )
                    connection.execute("PRAGMA user_version=10")
                if (
                    current < 11
                    or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='project_work_items'").fetchone()
                ):
                    for statement in SCHEMA_V11.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (11, time.time()),
                    )
                    connection.execute("PRAGMA user_version=11")
                if (
                    current < 12
                    or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='project_work_cards'").fetchone()
                ):
                    for statement in SCHEMA_V12.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (12, time.time()),
                    )
                    connection.execute("PRAGMA user_version=12")
                if (
                    current < 13
                    or not connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='project_tool_results'"
                    ).fetchone()
                ):
                    for statement in SCHEMA_V13.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (13, time.time()),
                    )
                    connection.execute("PRAGMA user_version=13")
                if current < 14 or not _v14_layout_current(connection):
                    _migrate_v14(connection)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (14, time.time()),
                    )
                    connection.execute("PRAGMA user_version=14")
                if current < 15 or not _v15_layout_current(connection):
                    if "executor" not in _columns(connection, "agents"):
                        connection.execute(
                            "ALTER TABLE agents ADD COLUMN executor TEXT CHECK(executor IN ('codex','dsh'))"
                        )
                    for statement in SCHEMA_V15.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (15, time.time()),
                    )
                    connection.execute("PRAGMA user_version=15")
                if current < 16 or not _v16_layout_current(connection):
                    if "dsh_native_approvals" not in _columns(connection, "agents"):
                        connection.execute(
                            "ALTER TABLE agents ADD COLUMN dsh_native_approvals INTEGER NOT NULL DEFAULT 0 "
                            "CHECK(dsh_native_approvals IN (0,1,2))"
                        )
                    if "dsh_native_approvals" not in _columns(connection, "pull_jobs"):
                        connection.execute(
                            "ALTER TABLE pull_jobs ADD COLUMN dsh_native_approvals INTEGER NOT NULL DEFAULT 0 "
                            "CHECK(dsh_native_approvals IN (0,1))"
                        )
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (16, time.time()),
                    )
                    connection.execute("PRAGMA user_version=16")
                if current < 17 or not _v17_layout_current(connection):
                    if not _v17_layout_current(connection):
                        connection.execute(
                            "ALTER TABLE native_approvals ADD COLUMN delivery TEXT "
                            "CHECK(delivery IN ('waiting','issued','delivered'))"
                        )
                    connection.execute(
                        "INSERT OR REPLACE INTO schema_migrations(version,applied_at) VALUES(?,?)",
                        (17, time.time()),
                    )
                    connection.execute("PRAGMA user_version=17")
                connection.commit()
                _integrity(connection)
                connection.execute("PRAGMA journal_mode=WAL")
            except Exception:
                connection.rollback()
                raise
    _private(database)
    return {
        "from": current,
        "to": SCHEMA_VERSION,
        "backup": str(backup) if backup else None,
        "migrated": current != SCHEMA_VERSION or rewrite_v4,
    }
