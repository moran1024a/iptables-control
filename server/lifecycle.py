import time
import logging
import json
import database
import settings


def delete_node(conn, node_id):
    node = database.get_node(conn, node_id)
    conn.execute(
        "INSERT OR REPLACE INTO archived_nodes VALUES (?,?,?)",
        (node_id, node["name"], int(time.time())),
    )
    conn.execute("DELETE FROM retired_ports WHERE node_id = ?", (node_id,))
    # Only cleanup of links that are already being deleted can remain here.
    conn.execute("DELETE FROM retirements WHERE node_id = ?", (node_id,))
    conn.execute("DELETE FROM rules WHERE node_id = ?", (node_id,))
    conn.execute("DELETE FROM traffic_epochs WHERE node_id = ?", (node_id,))
    conn.execute("DELETE FROM sync_ops WHERE node_id = ?", (node_id,))
    conn.execute("DELETE FROM nodes WHERE id = ?", (node_id,))
    conn.execute("DELETE FROM windows WHERE node_id = ?", (node_id,))
    conn.execute("DELETE FROM active_windows WHERE node_id = ?", (node_id,))
    conn.execute("DELETE FROM events WHERE node_id = ?", (node_id,))
    for table in (
        "node_snapshots",
        "metric_windows",
        "metric_hours",
        "agent_switches",
        "wake_jobs",
    ):
        conn.execute(f"DELETE FROM {table} WHERE node_id=?", (node_id,))


def add_event(conn, node_id, text, now=None):
    conn.execute(
        "INSERT INTO events (node_id, ts, text) VALUES (?, ?, ?)",
        (node_id, now or int(time.time()), text),
    )


def cleanup_traffic(conn, now):
    # A switch can still restore an old rule that has temporarily left the ledger.
    in_flight = set()
    for row in conn.execute("SELECT payload FROM jobs"):
        job = json.loads(row[0])
        in_flight.update(r["id"] for r in job["old"] + job["new"])
    # Seed a grace period for historical records from before retirement was tracked.
    old = conn.execute(
        "SELECT rule_id,node_id FROM (SELECT rule_id,node_id FROM traffic_epochs "
        "UNION SELECT rule_id,node_id FROM traffic_rule_owners) t "
        "WHERE EXISTS (SELECT 1 FROM nodes WHERE id=t.node_id) "
        "AND NOT EXISTS (SELECT 1 FROM rules WHERE id=t.rule_id) "
        "AND NOT EXISTS (SELECT 1 FROM retired_traffic_rules WHERE rule_id=t.rule_id)"
    ).fetchall()
    conn.executemany("INSERT OR IGNORE INTO retired_traffic_rules(rule_id,node_id) VALUES (?,?)",
                     [(r["rule_id"], r["node_id"]) for r in old if r["rule_id"] not in in_flight])
    conn.execute(
        "UPDATE retired_traffic_rules SET retired_at=? WHERE retired_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM rules WHERE id=retired_traffic_rules.rule_id) "
        "AND NOT EXISTS (SELECT 1 FROM retirements WHERE node_id=retired_traffic_rules.node_id)", (now,),
    )
    cutoff = now - settings.RETENTION
    ready = conn.execute(
        "SELECT t.rule_id,t.node_id FROM retired_traffic_rules t WHERE t.retired_at<? "
        "AND NOT EXISTS (SELECT 1 FROM rules WHERE id=t.rule_id) "
        "AND NOT EXISTS (SELECT 1 FROM retirements WHERE node_id=t.node_id) "
        "AND NOT EXISTS (SELECT 1 FROM traffic_epochs e WHERE e.node_id=t.node_id AND e.rule_id=t.rule_id AND e.updated>=?)",
        (cutoff, cutoff),
    ).fetchall()
    keys = [(r["node_id"], r["rule_id"]) for r in ready if r["rule_id"] not in in_flight]
    for table in ("traffic_epochs", "traffic_rule_owners", "retired_traffic_rules"):
        conn.executemany(f"DELETE FROM {table} WHERE node_id=? AND rule_id=?", keys)


def cleanup(conn):
    now = int(time.time())
    with conn:
        conn.execute(
            "DELETE FROM windows WHERE win < ?", ((now - settings.RETENTION) // settings.WINDOW,)
        )
        conn.execute(
            "DELETE FROM active_windows WHERE win < ?",
            ((now - settings.RETENTION) // settings.ACTIVE_WINDOW,),
        )
        conn.execute("DELETE FROM events WHERE ts < ?", (now - settings.RETENTION,))
        conn.execute("DELETE FROM configuration_events WHERE ts < ?", (now - settings.RETENTION,))
        conn.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        conn.execute(
            "DELETE FROM sync_ops WHERE expires < ? AND (result IS NULL OR result != 'failed')",
            (now - settings.RETENTION,),
        )
        conn.execute("DELETE FROM deleted_receipts WHERE expires < ?", (now,))
        cleanup_traffic(conn, now)


def cleanup_loop():
    while True:
        conn = None
        try:
            conn = database.db()
            cleanup(conn)
        except Exception:
            logging.exception("database cleanup")
        finally:
            if conn is not None:
                conn.close()
        time.sleep(3600)
