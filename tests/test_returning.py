import hashlib
import hmac
import os
import sqlite3
import unittest
from unittest.mock import patch

import returning


class Returning(unittest.TestCase):
    def test_value_or_historical_list(self):
        db = sqlite3.connect(':memory:')
        db.execute("""CREATE TABLE orders (id INTEGER PRIMARY KEY, history_key TEXT,
                   history_mate TEXT, history_whitelisted BOOLEAN, payment_status TEXT,
                   is_returning_client BOOLEAN DEFAULT FALSE)""")
        db.executemany("INSERT INTO orders VALUES (?,?,?,?,?,0)", [
            (1, "old", None, False, "GIFT"),
            (2, "old", "M000001", False, "DISPUTE"),
            (3, None, "M000002", False, "NO_GIFT"),
            (4, None, "M000002", False, "PAID"),
            (5, None, "M000002", False, "NO_GIFT"),
            (6, "listed", "M000003", True, "NO_GIFT"),
            (7, "other", None, False, "NO_GIFT"),
        ])
        class Cursor:
            def execute(self, query):
                db.execute(query.replace("UPDATE orders target", "UPDATE orders AS target"))
        returning.refresh(Cursor())
        self.assertEqual(db.execute("SELECT id FROM orders WHERE is_returning_client ORDER BY id").fetchall(),
                         [(2,), (5,), (6,)])
        db.close()

    @patch.dict(os.environ, {"VOICEDATE_SWAP_HANDOFF_KEY_V1": "x" * 40})
    def test_match_requires_signed_identity(self):
        secret = b"x" * 40
        chat = "c" * 32
        source = chat + "." + hmac.new(secret, f"source:3:{chat}:M001243".encode(), hashlib.sha256).hexdigest()
        self.assertEqual(returning.verified_chat(3, "M001243", source), chat)
        self.assertIsNone(returning.verified_chat(3, "M001244", source))
        self.assertIsNone(returning.verified_chat(4, "M001243", source))
        fp = hashlib.sha256(b"12345678900").hexdigest()
        self.assertEqual(returning.history_key(fp), hmac.new(secret, ("history-v2:" + fp).encode(), hashlib.sha256).hexdigest())
