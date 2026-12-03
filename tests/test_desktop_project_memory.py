import sqlite3
import tempfile
import unittest
from pathlib import Path

from hivo.desktop.project_memory import ProjectMemoryStore, fts_match_query
from hivo.desktop.protocol import ProjectMemoryEntry, sha256_hex


class _FakeStorage:
    def __init__(self, connection):
        self.connection = connection


class ProjectMemoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.other_root = base / "other"
        self.other_root.mkdir()
        self.db_path = base / "appdata" / "hivo.sqlite3"
        self.store = ProjectMemoryStore(self.db_path)
        self.addCleanup(self.store.close)
        (self.root / "src").mkdir()
        self.source = self.root / "src" / "app.py"
        self.source.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    def promote(self, workspace="ws-a", root=None, **overrides):
        args = dict(
            kind="fact", title="add function", content="add returns the sum of two numbers",
            source_path="src/app.py", verification_passed=True, executed_checks_count=2,
        )
        args.update(overrides)
        return self.store.promote_verified_fact(workspace, root or self.root, **args)

    # -- anti-poisoning gate ----------------------------------------------------------

    def test_promotion_requires_passed_verification_and_executed_checks(self):
        for passed, count in ((False, 3), (True, 0), (False, 0), (True, -1), (True, True), (1, 2)):
            with self.subTest(passed=passed, count=count):
                with self.assertRaises(ValueError):
                    self.promote(verification_passed=passed, executed_checks_count=count)
        self.assertEqual(self.store.list_entries("ws-a", include_stale=True), [])

    def test_promotion_records_exact_disk_hash_and_provenance(self):
        entry = self.promote()
        self.assertIsInstance(entry, ProjectMemoryEntry)
        self.assertEqual(entry.source_sha256, sha256_hex(self.source.read_bytes()))
        self.assertEqual(entry.source_path, "src/app.py")
        self.assertEqual(entry.source_type, "verified_fact")
        self.assertTrue(entry.verified)
        self.assertFalse(entry.stale)

    def test_promotion_rejects_paths_outside_root_or_missing(self):
        outside = self.other_root / "secret.py"
        outside.write_text("x = 1\n", encoding="utf-8")
        for path in ("../other/secret.py", str(outside), "src/missing.py", "src", "."):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    self.promote(source_path=path)
        self.assertEqual(self.store.list_entries("ws-a", include_stale=True), [])

    def test_user_decision_strips_think_and_redacts_secrets(self):
        entry = self.store.record_user_decision(
            "ws-a", "Use <think>hidden plan</think>SQLite",
            "<think>reasoning\nmultiline</think>Always use key sk-ABC123secret and "
            "Authorization: Bearer tok123.\n<think>unclosed tail",
        )
        self.assertEqual(entry.source_type, "user_decision")
        self.assertTrue(entry.verified)
        self.assertNotIn("think", entry.title + entry.content)
        self.assertNotIn("reasoning", entry.content)
        self.assertNotIn("sk-ABC123secret", entry.content)
        self.assertNotIn("tok123", entry.content)
        self.assertIn("[REDACTED]", entry.content)
        self.assertEqual(entry.title, "Use SQLite")
        with self.assertRaises(ValueError):
            self.store.record_user_decision("ws-a", "t", "<think>only thoughts</think>")

    def test_user_decision_source_requires_root_and_stays_inside(self):
        with self.assertRaises(ValueError):
            self.store.record_user_decision("ws-a", "t", "c", source_path="src/app.py")
        with self.assertRaises(ValueError):
            self.store.record_user_decision(
                "ws-a", "t", "c", source_path="../other", workspace_root=self.root)
        entry = self.store.record_user_decision(
            "ws-a", "t", "c", source_path="src/app.py", workspace_root=self.root)
        self.assertEqual(entry.source_sha256, sha256_hex(self.source.read_bytes()))

    def test_repromotion_updates_instead_of_duplicating(self):
        first = self.promote()
        self.source.write_text("def add(a, b):\n    return b + a\n", encoding="utf-8")
        self.assertEqual(len(self.store.list_entries("ws-a", workspace_root=self.root)), 0)
        second = self.promote(content="add returns the sum, commutative")
        self.assertEqual(first.memory_id, second.memory_id)
        self.assertFalse(second.stale)
        self.assertEqual(len(self.store.list_entries("ws-a", include_stale=True)), 1)
        found = self.store.retrieve_for_prompt("ws-a", "commutative", workspace_root=self.root)
        self.assertEqual([e.memory_id for e in found], [first.memory_id])

    # -- isolation --------------------------------------------------------------------

    def test_no_cross_workspace_leakage_even_for_identical_text(self):
        text = "database migration strategy uses alembic alembic alembic"
        a = self.store.record_user_decision("ws-a", "migration strategy", text)
        self.store.record_user_decision(
            "ws-b", "migration strategy alembic", "unrelated words only")
        for query in ("alembic", "database migration strategy uses alembic"):
            found_b = self.store.retrieve_for_prompt("ws-b", query)
            self.assertNotIn(a.memory_id, [e.memory_id for e in found_b])
            self.assertTrue(all(e.workspace_id == "ws-b" for e in found_b))
        self.assertEqual(self.store.retrieve_for_prompt("ws-c", "alembic"), [])
        self.assertEqual(self.store.list_entries("ws-c", include_stale=True), [])
        self.assertFalse(self.store.delete_entry("ws-b", a.memory_id))
        self.assertEqual(len(self.store.list_entries("ws-a")), 1)

    def test_clear_only_affects_own_workspace(self):
        self.store.record_user_decision("ws-a", "alpha", "alpha content")
        self.store.record_user_decision("ws-b", "alpha", "alpha content")
        self.assertEqual(self.store.clear_workspace_memory("ws-a"), 1)
        self.assertEqual(self.store.retrieve_for_prompt("ws-a", "alpha"), [])
        self.assertEqual(len(self.store.retrieve_for_prompt("ws-b", "alpha")), 1)

    # -- freshness --------------------------------------------------------------------

    def test_external_edit_marks_stale_and_excludes_from_prompt(self):
        entry = self.promote()
        self.assertEqual(
            len(self.store.retrieve_for_prompt("ws-a", "sum numbers", workspace_root=self.root)), 1)
        self.source.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        self.assertEqual(
            self.store.retrieve_for_prompt("ws-a", "sum numbers", workspace_root=self.root), [])
        self.assertEqual(self.store.list_entries("ws-a", workspace_root=self.root), [])
        inspector = self.store.list_entries("ws-a", include_stale=True)
        self.assertEqual([e.memory_id for e in inspector], [entry.memory_id])
        self.assertTrue(inspector[0].stale)
        # Staleness is persisted and sticky, even if the file is restored or no root is passed.
        self.source.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        self.assertEqual(self.store.retrieve_for_prompt("ws-a", "sum numbers"), [])
        self.assertEqual(
            self.store.retrieve_for_prompt("ws-a", "sum numbers", workspace_root=self.root), [])

    def test_deleted_source_marks_stale(self):
        self.promote()
        self.source.unlink()
        self.assertEqual(self.store.list_entries("ws-a", workspace_root=self.root), [])
        self.assertTrue(self.store.list_entries("ws-a", include_stale=True)[0].stale)

    def test_unchanged_source_and_sourceless_decisions_stay_fresh(self):
        self.promote()
        self.store.record_user_decision("ws-a", "style", "prefer small functions")
        self.assertEqual(len(self.store.list_entries("ws-a", workspace_root=self.root)), 2)
        self.source.unlink()
        remaining = self.store.list_entries("ws-a", workspace_root=self.root)
        self.assertEqual([e.title for e in remaining], ["style"])

    def test_freshness_is_checked_against_the_given_workspace_root(self):
        self.promote()
        # A different root lacks the file, so the fact cannot be confirmed fresh.
        self.assertEqual(self.store.list_entries("ws-a", workspace_root=self.other_root), [])
        self.assertTrue(self.store.list_entries("ws-a", include_stale=True)[0].stale)

    # -- retrieval --------------------------------------------------------------------

    def test_arabic_and_english_retrieval(self):
        self.store.record_user_decision("ws-a", "قاعدة البيانات", "نستخدم SQLite لتخزين البيانات المحلية")
        self.store.record_user_decision("ws-a", "Testing", "Always run unittest before release")
        arabic = self.store.retrieve_for_prompt("ws-a", "ما هي قاعدة البيانات؟")
        self.assertEqual([e.title for e in arabic], ["قاعدة البيانات"])
        english = self.store.retrieve_for_prompt("ws-a", "how do we run unittest here?")
        self.assertEqual([e.title for e in english], ["Testing"])

    def test_multiword_prompt_matches_any_token_ranked_by_relevance(self):
        self.store.record_user_decision("ws-a", "one", "cache invalidation rules")
        best = self.store.record_user_decision("ws-a", "two", "cache invalidation rules for redis redis")
        found = self.store.retrieve_for_prompt("ws-a", "please explain redis cache invalidation today")
        self.assertEqual(found[0].memory_id, best.memory_id)
        self.assertEqual(len(found), 2)
        self.assertEqual(len(self.store.retrieve_for_prompt("ws-a", "cache zzz", limit=1)), 1)

    def test_hostile_queries_never_crash_fts(self):
        self.store.record_user_decision("ws-a", "title", "plain content")
        for query in ('"', "AND OR NOT", "foo* NEAR(", "a:b -c ^d (e", "'; DROP TABLE project_memory; --",
                      "", "   ", "!!! ???", "\x00"):
            with self.subTest(query=query):
                self.assertIsInstance(self.store.retrieve_for_prompt("ws-a", query), list)
        self.assertEqual(self.store.retrieve_for_prompt("ws-a", "NOT plain")[0].title, "title")
        self.assertEqual(fts_match_query("a-b, c! a"), '"a" OR "b" OR "c"')

    # -- user control & storage -------------------------------------------------------

    def test_delete_entry_and_clear_workspace_memory(self):
        a = self.store.record_user_decision("ws-a", "first", "findable one")
        self.store.record_user_decision("ws-a", "second", "findable two")
        self.assertTrue(self.store.delete_entry("ws-a", a.memory_id))
        self.assertFalse(self.store.delete_entry("ws-a", a.memory_id))
        self.assertEqual([e.title for e in self.store.retrieve_for_prompt("ws-a", "findable")], ["second"])
        self.assertEqual(self.store.clear_workspace_memory("ws-a"), 1)
        self.assertEqual(self.store.clear_workspace_memory("ws-a"), 0)
        self.assertEqual(self.store.list_entries("ws-a", include_stale=True), [])
        fts_rows = self.store._conn.execute("SELECT COUNT(*) FROM project_memory_fts").fetchone()[0]
        self.assertEqual(fts_rows, 0)

    def test_persists_in_app_database_and_never_touches_project_folder(self):
        before = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        self.promote()
        self.store.record_user_decision("ws-a", "x", "y", workspace_root=self.root)
        self.store.close()
        self.assertTrue(self.db_path.is_file())
        after = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        self.assertEqual(before, after)
        reopened = ProjectMemoryStore(self.db_path)
        self.addCleanup(reopened.close)
        self.assertEqual(len(reopened.list_entries("ws-a")), 2)

    def test_works_with_shared_connection_and_storage_object(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        for database in (conn, _FakeStorage(conn)):
            store = ProjectMemoryStore(database)
            store.record_user_decision("ws-a", "shared", "shared connection memory")
            self.assertEqual(len(store.retrieve_for_prompt("ws-a", "shared")), 1)
            store.close()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM project_memory").fetchone()[0], 1)
        with self.assertRaises(TypeError):
            ProjectMemoryStore(object())


if __name__ == "__main__":
    unittest.main()
