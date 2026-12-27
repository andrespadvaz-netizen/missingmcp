"""Regression tests for cached OAuth registration retention.

Exercise the same SQLite store used in production; never use live credentials.
"""
import os
import sqlite3
import tempfile
import unittest

from missingmcp import store

TTL = 30 * 86400
REDIRECT = "https://example.test/callback"
ADAPTER = "metis-chatgpt"


def register(conn, client, adapter=ADAPTER, old=True):
    store.create_client(conn, client, "synthetic-secret-hash", [REDIRECT], "test", adapter)
    if old:
        conn.execute("UPDATE oauth_clients SET created_at=datetime('now','-31 days') "
                     "WHERE client_id=?", (client,))
        conn.commit()


class OAuthRetentionTests(unittest.TestCase):
    def setUp(self):
        self.conn = store.init_db(":memory:")

    def tearDown(self):
        self.conn.close()

    def test_expired_bearer_does_not_expire_client(self):
        register(self.conn, "cached")
        store.create_access_token(self.conn, "expired", ADAPTER, "owner", "cached", ttl=-1)
        store.cleanup_expired_tokens(self.conn)
        self.assertIsNone(store.account_key_for_token_hash(self.conn, "expired"))
        self.assertEqual(store.cleanup_orphan_clients(self.conn, TTL), 0)
        self.assertEqual(store.get_client(self.conn, "cached")["redirect_uris"], [REDIRECT])
        # The original registration can issue a new grant, rather than require DCR.
        store.create_code(self.conn, "new-code", "cached", REDIRECT, "challenge", "S256", ADAPTER, "owner")
        grant = store.consume_code(self.conn, "new-code")
        self.assertEqual(grant["client_id"], "cached")
        self.assertEqual(grant["code_challenge_method"], "S256")
        self.assertIsNone(store.consume_code(self.conn, "new-code"))

    def test_explicit_token_revocation_still_revokes_bearer(self):
        register(self.conn, "revoked")
        store.create_access_token(self.conn, "token", ADAPTER, "owner", "revoked")
        self.assertEqual(store.revoke_token(self.conn, "token"), 1)
        self.assertIsNone(store.account_key_for_token_hash(self.conn, "token"))
        self.assertEqual(store.cleanup_orphan_clients(self.conn, TTL), 0)
        self.assertIsNotNone(store.get_client(self.conn, "revoked"))

    def test_account_revoke_does_not_remove_registration(self):
        register(self.conn, "cached")
        store.create_access_token(self.conn, "t1", ADAPTER, "owner", "cached")
        store.create_access_token(self.conn, "t2", ADAPTER, "owner", "cached")
        self.assertEqual(store.revoke_account(self.conn, ADAPTER, "owner"), 2)
        self.assertIsNone(store.account_key_for_token_hash(self.conn, "t1"))
        self.assertIsNone(store.account_key_for_token_hash(self.conn, "t2"))
        store.cleanup_orphan_clients(self.conn, TTL)
        self.assertIsNotNone(store.get_client(self.conn, "cached"))

    def test_verified_login_without_token_exchange_is_retained(self):
        register(self.conn, "login")
        store.create_code(self.conn, "expired-code", "login", REDIRECT, "challenge", "S256", ADAPTER, "owner", ttl=-1)
        store.cleanup_expired_codes(self.conn)
        self.assertIsNone(store.consume_code(self.conn, "expired-code"))
        self.assertEqual(store.cleanup_orphan_clients(self.conn, TTL), 0)
        self.assertIsNotNone(store.get_client(self.conn, "login"))

    def test_old_abandoned_registration_is_swept_but_fresh_and_static_remain(self):
        register(self.conn, "scanner")
        register(self.conn, "fresh", old=False)
        register(self.conn, "static", "metis-asana")
        self.assertEqual(store.cleanup_orphan_clients(self.conn, TTL), 1)
        self.assertIsNone(store.get_client(self.conn, "scanner"))
        self.assertIsNotNone(store.get_client(self.conn, "fresh"))
        self.assertIsNotNone(store.get_client(self.conn, "static"))

    def test_other_adapter_cannot_protect_registration(self):
        register(self.conn, "scanner")
        store.create_access_token(self.conn, "other", "metis", "owner", "scanner")
        store.create_code(self.conn, "foreign-code", "scanner", REDIRECT, "challenge", "S256", "metis", "owner")
        self.assertEqual(store.cleanup_orphan_clients(self.conn, TTL), 1)
        self.assertIsNone(store.get_client(self.conn, "scanner"))

    def test_retired_adapter_purge_removes_protected_registration(self):
        register(self.conn, "retired", "metis")
        store.create_access_token(self.conn, "retired-token", "metis", "owner", "retired")
        counts = store.purge_adapter(self.conn, "metis")
        self.assertEqual(counts["oauth_clients"], 1)
        self.assertIsNone(store.get_client(self.conn, "retired"))
        self.assertIsNone(store.account_key_for_token_hash(self.conn, "retired-token"))

    def test_pending_code_defensive_check(self):
        register(self.conn, "pending")
        self.conn.execute("INSERT INTO oauth_codes (code_hash, adapter, client_id, redirect_uri, "
                          "account_key, expires_at) VALUES (?,?,?,?,?,strftime('%s','now')+600)",
                          ("valid", ADAPTER, "pending", REDIRECT, "owner"))
        self.conn.commit()
        self.assertEqual(store.cleanup_orphan_clients(self.conn, TTL), 0)
        self.assertIsNotNone(store.get_client(self.conn, "pending"))

    def test_legacy_migration_preserves_unknown_history_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            legacy = sqlite3.connect(path)
            # Exact pre-marker oauth_clients table shape with v1 already stamped.
            legacy.executescript("""
                PRAGMA user_version=1;
                CREATE TABLE oauth_clients (
                    client_id TEXT PRIMARY KEY, adapter TEXT NOT NULL,
                    client_secret_hash TEXT NOT NULL, redirect_uris TEXT NOT NULL,
                    client_name TEXT, created_at TEXT DEFAULT (datetime('now')));
                INSERT INTO oauth_clients VALUES
                    ('legacy-cached','metis-chatgpt','old-hash','["https://example.test/callback"]',
                    'previous deployment',datetime('now','-100 days'));
            """)
            legacy.commit()
            legacy.close()
            conn = store.init_db(path)
            try:
                prior = store.get_client(conn, "legacy-cached")
                self.assertEqual(prior["client_secret_hash"], "old-hash")
                self.assertEqual(prior["redirect_uris"], [REDIRECT])
                register(conn, "new-scanner")
                store.create_access_token(conn, "legacy-token", ADAPTER, "owner", "legacy-cached")
                self.assertEqual(store.revoke_token(conn, "legacy-token"), 1)
            finally:
                conn.close()
            conn = store.init_db(path)
            try:
                self.assertEqual(store.cleanup_orphan_clients(conn, TTL), 1)
                self.assertEqual(store.get_client(conn, "legacy-cached"), prior)
                self.assertIsNone(store.get_client(conn, "new-scanner"))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
