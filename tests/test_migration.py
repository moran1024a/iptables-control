import unittest
from pathlib import Path
from unittest.mock import patch
from test_server import Fixture
import database, errors, migrations, settings


class MigrationTests(Fixture, unittest.TestCase):
    def test_611_migration_keeps_group_link_then_configuration_order(self):
        node = self.node()
        group = database.default_group(self.db, "topologies")
        links = [self.save(self.graph([node])) for _ in range(3)]
        before = [r["id"] for r in self.call("api_configs")["configs"]]
        self.call("api_order", dict(groups=[group], ids=links[::-1]), "topologies")
        with self.db:
            self.db.execute("ALTER TABLE configurations DROP COLUMN sort")
            self.db.execute("PRAGMA user_version=611")
        self.db.close()
        self.db = migrations.init_db()
        self.assertTrue(Path(settings.DB_PATH + ".pre-612.bak").exists())
        self.assertEqual([r["id"] for r in self.call("api_configs")["configs"]], before[::-1])
        self.call("api_order", dict(groups=[group], ids=links), "topologies")
        self.assertEqual([r["id"] for r in self.call("api_configs")["configs"]], before[::-1])

    def test_unsupported_schema_fails_without_migrating(self):
        # 300 is pre-0.5, 504 is 0.5.3 and 602 is a 0.6.0 RC: all must go through 0.6.5 first.
        for version in (300, 504, 602):
            with self.subTest(version=version):
                with self.db:
                    self.db.execute(f"PRAGMA user_version={version}")
                self.db.close()
                with self.assertRaisesRegex(errors.UserError, "0.6.5"):
                    migrations.init_db()
                self.db = database.db()
                self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], version)

    def test_database_uses_write_ahead_log(self):
        self.assertEqual(self.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_read_only_database_path_escapes_uri_delimiters(self):
        path = Path(settings.DB_PATH).with_name("db?#.sqlite")
        with patch.object(settings, "DB_PATH", str(path)):
            migrations.init_db().close()
            conn = database.read_db()
            try:
                self.assertEqual(conn.execute("PRAGMA database_list").fetchone()[2], str(path))
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], settings.DATABASE_VERSION)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
