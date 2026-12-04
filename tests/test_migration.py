import unittest
from test_server import Fixture
import database, errors, migrations


class MigrationTests(Fixture, unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
