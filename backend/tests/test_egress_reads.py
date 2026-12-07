"""Read parity and query-shape checks. Only temporary SQLite databases are used."""
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import event
import test_ingestion as fixtures
from app import main, read_cache
from app.locked_scoring import balance_totals, credit_total
from app.models import AccountCredit, ScoreSnapshot, Solve, User
from app.tracking import ensure_score_baseline, capture_score_baseline
from app.timekeeping import utc_now
from datetime import timedelta


class EgressReadTests(TestCase):
    setUp = fixtures.IngestionTests.setUp
    tearDown = fixtures.IngestionTests.tearDown

    def statements(self):
        statements = []
        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)
        event.listen(self.engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", capture)
        return statements

    def test_existing_snapshot_only_selects_id_and_does_not_modify_it(self):
        capture_score_baseline(self.db, 1)
        self.db.commit()
        statements = self.statements()
        ensure_score_baseline(self.db, 1)
        snapshot_reads = [s for s in statements if "FROM score_snapshots" in s]
        self.assertEqual(len(snapshot_reads), 1)
        self.assertNotIn("score_snapshots.payload", snapshot_reads[0])
        self.assertEqual(self.db.query(ScoreSnapshot).count(), 1)

    def test_missing_snapshot_captures_once(self):
        ensure_score_baseline(self.db, 1)
        self.db.commit()
        before = self.db.query(ScoreSnapshot).one().payload
        ensure_score_baseline(self.db, 1)
        self.assertEqual(self.db.query(ScoreSnapshot).one().payload, before)

    def test_ingestion_reads_only_questions_present_in_the_batch(self):
        from app.tracking import ProviderAcceptance, ingest_acceptances
        from datetime import datetime
        for i in range(50):
            self.db.add(Solve(user_id=1, platform="codeforces", source_handle="demo_cf",
                title_slug=f"old-{i}", solved_at=datetime(2020, 1, 1), title="x" * 300))
        self.db.commit()
        statements = self.statements()
        events = ingest_acceptances(self.db, 1, platform="codeforces", account_version=0,
            expected_handle="demo_cf", submissions=[ProviderAcceptance("100", "cf-100-a", datetime(2026, 1, 1))],
            complete_history=True)
        self.assertEqual(len(events), 1)
        reads = [s for s in statements if "FROM solves" in s and s.lstrip().startswith("SELECT")]
        self.assertTrue(reads)
        self.assertTrue(all("solves.title_slug IN" in s for s in reads))
        self.assertEqual(self.db.query(Solve).count(), 51)

    def test_sql_balance_matches_python_without_returning_json(self):
        credit = AccountCredit(user_id=1, platform="codeforces", account_version=0,
            kind="locked_balance", points=Decimal("123.4567"), scoring_version="synthetic",
            input_snapshot={"paid": {"a": "15.0000", "b": "0.0012"},
                            "reward_credit": {"a": "2.0001"}, "covered": ["x"] * 500})
        self.db.add(credit)
        self.db.commit()
        expected = credit_total(credit)
        statements = self.statements()
        self.assertEqual(balance_totals(self.db, [1])[(1, 0)], expected)
        self.assertNotIn("AS account_credits_input_snapshot", " ".join(statements))
        self.assertEqual(balance_totals(self.db, []), {})

    def test_dashboard_cache_reuses_reads_and_invalidates_on_commit(self):
        read_cache.invalidate()
        statements = self.statements()
        first = main.get_dashboard(1, db=self.db, actor=self.user)
        statements.clear()
        second = main.get_dashboard(1, db=self.db, actor=self.user)
        # Authorization/profile lookup still happens; solve/stat reads do not.
        self.assertFalse(any("FROM solves" in s for s in statements))
        self.assertEqual(first.model_dump(), second.model_dump())
        self.user.points = 55
        self.db.commit()
        self.assertEqual(main.get_dashboard(1, db=self.db, actor=self.user).points, 55)

    def test_dashboard_cache_separates_viewers(self):
        other = User(id=2, name="Other", email="other@example.invalid", leetcode_username="other")
        self.db.add(other)
        self.db.commit()
        own = main.get_dashboard(1, db=self.db, actor=self.user)
        visitor = main.get_dashboard(1, db=self.db, actor=other)
        self.assertIsNotNone(own.show_global_leaderboard)
        self.assertIsNone(visitor.show_global_leaderboard)

    def test_board_cache_separates_members_requester_and_sort(self):
        other = User(id=2, name="Other", email="other@example.invalid", leetcode_username="other", points=100)
        self.db.add(other)
        self.db.commit()
        all_users = [self.user, other]
        both = main._compute_leaderboard(self.db, all_users, requester_id=1, sort_by="points")
        restricted = main._compute_leaderboard(self.db, [self.user], requester_id=1, sort_by="points")
        self.assertEqual({row.id for row in both.entries}, {1, 2})
        self.assertEqual({row.id for row in restricted.entries}, {1})
        self.assertNotEqual(read_cache.cache_key(self.db, "leaderboard", 1, (1, 2), "points"),
                            read_cache.cache_key(self.db, "leaderboard", 2, (1, 2), "streak"))

    def test_bulk_write_invalidates_and_rollback_does_not_leak(self):
        main.get_dashboard(1, db=self.db, actor=self.user)
        self.db.query(User).filter_by(id=1).update({User.points: 99}, synchronize_session="fetch")
        self.assertIsNone(read_cache.cache_key(self.db, "dashboard"))
        self.assertEqual(main.get_dashboard(1, db=self.db, actor=self.user).points, 99)
        self.db.rollback()
        self.assertEqual(main.get_dashboard(1, db=self.db, actor=self.user).points, 42.5)

    def test_ttl_and_overlapping_invalidation(self):
        read_cache.invalidate()
        with patch.object(read_cache, "monotonic", return_value=100):
            key = read_cache.cache_key(self.db, "synthetic")
            read_cache.put(key, {"items": [1]})
            value = read_cache.get(key)
            value["items"].append(2)
            self.assertEqual(read_cache.get(key), {"items": [1]})
        with patch.object(read_cache, "monotonic", return_value=116):
            self.assertIsNone(read_cache.get(key))
        read_cache.invalidate()
        read_cache.put(key, {"stale": True})
        self.assertIsNone(read_cache.get(key))

    def test_unchanged_incremental_syncs_do_not_load_full_history_or_snapshot(self):
        from app import scheduler, codeforces_sync
        now = utc_now()
        previous = now - timedelta(hours=1)
        self.user.leetcode_last_sync = previous
        self.user.codeforces_last_sync = previous
        self.user.easy_count = self.user.medium_count = self.user.hard_count = 0
        for platform in ("leetcode", "codeforces"):
            self.db.add(AccountCredit(user_id=1, platform=platform, account_version=0,
                kind="locked_balance", points=Decimal("0"), scoring_version="synthetic",
                input_snapshot={"paid": {}, "reward_credit": {}}))
        capture_score_baseline(self.db, 1)
        self.db.commit()
        statements = self.statements()
        with patch.object(scheduler, "recalculate_user_points") as lc_reconcile:
            scheduler._persist_leetcode_snapshot(self.engine, user_id=1, handle="demo_lc",
                account_version=0, previous_sync=previous, sync_started=now,
                data={"difficulty_counts": {}}, submissions=[], evidence=[], problem_info={})
            lc_reconcile.assert_not_called()
        with patch.object(codeforces_sync, "recalculate_user_points") as cf_reconcile:
            codeforces_sync._persist_codeforces_history(self.engine, user_id=1, handle="demo_cf",
                account_version=0, previous_sync=previous, now=now, full=False,
                since=int((now-timedelta(days=2)).timestamp()), history=[])
            cf_reconcile.assert_not_called()
        snapshot_reads = [s for s in statements if "FROM score_snapshots" in s]
        self.assertTrue(snapshot_reads)
        self.assertTrue(all("score_snapshots.payload" not in s for s in snapshot_reads))
        solve_reads = [s for s in statements if "FROM solves" in s and s.lstrip().startswith("SELECT")]
        self.assertTrue(solve_reads)
        self.assertTrue(all("solves.title_slug IN" in s for s in solve_reads))
        self.assertEqual(self.db.query(Solve).count(), 1)  # Old CF question retained.
