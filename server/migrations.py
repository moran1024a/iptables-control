"""Create the current schema, or upgrade a database written by 0.6.0 or later (603+)."""

import json
import os
import secrets
import time
from pathlib import Path
import database
import errors
import security
import settings


def create(conn):
    # One transaction: an interrupted first start must not leave a half-built database.
    conn.executescript("BEGIN IMMEDIATE;\n" + Path(__file__).with_name("schema.sql").read_text())
    with conn:
        for kind in settings.KINDS:
            conn.execute(
                "INSERT INTO item_groups(kind,name,builtin) VALUES (?,?,1)",
                (kind, settings.DEFAULT_GROUP),
            )
        for key, value in dict(
            sync_path="/" + secrets.token_hex(12),
            panel_path="/" + secrets.token_hex(8),
            next_node_id="1",
            next_hop_id="1",
            active_window_start=str(int(time.time())),
        ).items():
            database.set_setting(conn, key, value)
        security.reset_admin(conn)
        conn.execute(f"PRAGMA user_version={settings.DATABASE_VERSION}")


def init_db():
    path = Path(settings.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not path.exists()
    conn = database.db()
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if fresh or version == 0 and not conn.execute("SELECT 1 FROM sqlite_master").fetchone():
        # A new file, or an empty one left by an interrupted first start.
        create(conn)
        os.chmod(path, 0o600)
        version = settings.DATABASE_VERSION
    if version != settings.DATABASE_VERSION and version not in UPGRADES:
        conn.close()
        raise errors.UserError("此版本支持新安装或从 0.6.0 及以上版本升级；更早版本请先升级到 0.6.5")
    while version in UPGRADES:
        suffix, upgrade = UPGRADES[version]
        database.backup_database(conn, str(path) + suffix)
        with database.atomic(conn):
            upgrade(conn)
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise errors.UserError("升级外键检查失败，数据库未修改")
            version += 1
            conn.execute(f"PRAGMA user_version={version}")
    # Panel reads no longer wait for the once-a-second execution writer.
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def upgrade_604(conn):
    conn.execute("""CREATE TABLE accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password_hash TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
        revision INTEGER NOT NULL DEFAULT 1)""")
    conn.execute("""CREATE TABLE account_nodes (
        account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
        node_id INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE, PRIMARY KEY(account_id,node_id))""")
    for table in ("sessions", "item_groups", "subscriptions"):
        suffix = " ON DELETE CASCADE" if table == "sessions" else ""
        conn.execute(f"ALTER TABLE {table} ADD COLUMN account_id INTEGER REFERENCES accounts(id){suffix}")
    conn.execute("ALTER TABLE topologies ADD COLUMN suspended INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE targets ADD COLUMN pins TEXT NOT NULL DEFAULT '{}'")
    conn.execute("DELETE FROM sessions")


def upgrade_605(conn):
    conn.execute("ALTER TABLE accounts ADD COLUMN max_configs INTEGER CHECK(max_configs >= 0)")
    # Frozen copies of the 0.6.4 DDL: later schema.sql changes must not alter this step.
    conn.execute("""CREATE TABLE account_node_traffic (
 account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
 node_id INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
 limit_gb INTEGER CHECK(limit_gb >= 0),
 total TEXT NOT NULL DEFAULT '0', baseline TEXT,
 PRIMARY KEY(account_id,node_id)
)""")
    conn.execute("""CREATE TABLE traffic_rule_owners (
 rule_id INTEGER PRIMARY KEY,
 node_id INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
 account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE
)""")
    # Attribute existing rules and in-flight snapshots without re-billing their
    # saved counters. Usage starts with new deltas after the migration.
    conn.execute(
        "INSERT INTO traffic_rule_owners "
        "SELECT r.id,r.node_id,g.account_id FROM rules r "
        "JOIN configurations f ON f.id=r.configuration_id JOIN topologies t ON t.id=f.topology_id "
        "JOIN item_groups g ON g.id=t.group_id WHERE g.account_id IS NOT NULL"
    )
    nodes = {r[0] for r in conn.execute("SELECT id FROM nodes")}
    for row in conn.execute(
        "SELECT g.account_id,f.applied,j.payload FROM configurations f "
        "JOIN topologies t ON t.id=f.topology_id JOIN item_groups g ON g.id=t.group_id "
        "LEFT JOIN jobs j ON j.configuration_id=f.id WHERE g.account_id IS NOT NULL"
    ):
        applied = json.loads(row["applied"]) if row["applied"] else {}
        job = json.loads(row["payload"]) if row["payload"] else {}
        rules = applied.get("rules", []) + job.get("old", []) + job.get("new", [])
        conn.executemany("INSERT OR IGNORE INTO traffic_rule_owners VALUES (?,?,?)",
                         [(r["id"], r["node_id"], row["account_id"]) for r in rules if r["node_id"] in nodes])


def upgrade_606(conn):
    conn.execute("ALTER TABLE account_nodes ADD COLUMN hide_addresses INTEGER NOT NULL DEFAULT 0 "
                 "CHECK(hide_addresses IN (0,1))")


def upgrade_607(conn):
    conn.execute("ALTER TABLE accounts ADD COLUMN expires_at INTEGER")
    conn.execute("ALTER TABLE accounts ADD COLUMN expiring INTEGER NOT NULL DEFAULT 0 CHECK(expiring IN (0,1))")


def upgrade_608(conn):
    for column in ("note TEXT NOT NULL DEFAULT ''", "created_at INTEGER", "last_login INTEGER",
                   "cycle_unit TEXT CHECK(cycle_unit IN ('day','month','quarter','year'))",
                   "cycle_count INTEGER CHECK(cycle_count BETWEEN 1 AND 999)", "cycle_anchor TEXT", "cycle_start INTEGER"):
        conn.execute("ALTER TABLE accounts ADD COLUMN " + column)


def upgrade_609(conn):
    conn.execute("ALTER TABLE accounts ADD COLUMN cycle_rule_cutoff INTEGER")
    conn.execute("""CREATE TABLE retired_traffic_rules (
        rule_id INTEGER PRIMARY KEY, node_id INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
        retired_at INTEGER
    )""")


def upgrade_610(conn):
    # Frozen copies of the 0.7.1 DDL. Tunnel rules share their node's tunnel port,
    # so only kernel rules keep a unique (node, port).
    conn.execute("""CREATE TABLE node_tunnels (
 node_id INTEGER PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
 settings TEXT NOT NULL, secret TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT '{}', status_at INTEGER
)""")
    conn.execute("""CREATE TABLE rules_610 (
 id INTEGER PRIMARY KEY, configuration_id INTEGER NOT NULL REFERENCES configurations(id) ON DELETE CASCADE,
 phase TEXT NOT NULL, node_id INTEGER NOT NULL REFERENCES nodes(id), port INTEGER NOT NULL,
 host TEXT NOT NULL, tport INTEGER NOT NULL, route TEXT NOT NULL DEFAULT '',
 kind TEXT NOT NULL DEFAULT 'kernel' CHECK(kind IN ('kernel','tunnel')), spec TEXT NOT NULL DEFAULT ''
)""")
    conn.execute("INSERT INTO rules_610(id,configuration_id,phase,node_id,port,host,tport,route) "
                 "SELECT id,configuration_id,phase,node_id,port,host,tport,route FROM rules")
    conn.execute("DROP TABLE rules")
    conn.execute("ALTER TABLE rules_610 RENAME TO rules")
    conn.execute("CREATE INDEX rules_node ON rules(node_id)")
    conn.execute("CREATE UNIQUE INDEX rules_port ON rules(node_id,port) WHERE kind='kernel'")


def upgrade_611(conn):
    # Tags keep their creation order until the admin reorders them.
    conn.execute("ALTER TABLE tags ADD COLUMN sort INTEGER NOT NULL DEFAULT 0")
    conn.execute("UPDATE tags SET sort=id")
    # 1: the next job runs alone, after a sync it shared with other configurations failed.
    conn.execute("ALTER TABLE configurations ADD COLUMN solo INTEGER NOT NULL DEFAULT 0")


def upgrade_612(conn):
    # Freeze the old display order before allowing independent configuration sorting.
    conn.execute("ALTER TABLE configurations ADD COLUMN sort INTEGER NOT NULL DEFAULT 0")
    rows = conn.execute("""
        SELECT ROW_NUMBER() OVER (PARTITION BY t.group_id ORDER BY t.sort,t.id,f.id), f.id
        FROM configurations f JOIN topologies t ON t.id=f.topology_id
    """).fetchall()
    conn.executemany("UPDATE configurations SET sort=? WHERE id=?", rows)


def upgrade_613(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS node_relays (
 node_id INTEGER PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
 ingress TEXT NOT NULL, host TEXT NOT NULL, listen TEXT NOT NULL, port INTEGER NOT NULL,
 egress TEXT NOT NULL, source TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', error TEXT NOT NULL DEFAULT '')""")
    conn.execute("""CREATE TABLE IF NOT EXISTS relay_clients (
 node_id INTEGER PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
 relay_id INTEGER REFERENCES node_relays(node_id),
 applied_id INTEGER REFERENCES node_relays(node_id))""")


def upgrade_614(conn):
    if "bound_ip" not in {row[1] for row in conn.execute("PRAGMA table_info(node_relays)")}:
        conn.execute("ALTER TABLE node_relays ADD COLUMN bound_ip TEXT NOT NULL DEFAULT ''")
        # rc.2 copied the node's address mapping into listen. Auto mode still
        # honors that mapping, without treating the external IP as a local pin.
        conn.execute("UPDATE node_relays SET listen=''")
    if "detached" not in {row[1] for row in conn.execute("PRAGMA table_info(relay_clients)")}:
        conn.execute("ALTER TABLE relay_clients ADD COLUMN detached INTEGER NOT NULL DEFAULT 0")


# user_version -> (backup suffix, step to the next version). 603 is 0.6.0.
UPGRADES = {
    603: (".pre-0.6.4.bak", upgrade_604),
    604: (".pre-0.6.4-rc.2.bak", upgrade_605),
    605: (".pre-0.6.4-rc.3.bak", upgrade_606),
    606: (".pre-607.bak", upgrade_607),
    607: (".pre-608.bak", upgrade_608),
    608: (".pre-609.bak", upgrade_609),
    609: (".pre-610.bak", upgrade_610),
    610: (".pre-611.bak", upgrade_611),
    611: (".pre-612.bak", upgrade_612),
    612: (".pre-613.bak", upgrade_613),
    613: (".pre-614.bak", upgrade_614),
}
