"""Isolated auth checks: no Telegram, Flask server, database, or live secrets."""
import ast
import hashlib
import hmac
import time
import unittest
from pathlib import Path
from types import SimpleNamespace


class AuthCutover(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "bot.py"
        tree = ast.parse(source.read_text())
        functions = {
            "create_webapp_access_token", "verify_webapp_access_token",
            "create_analytics_access_token", "analytics_api_authorized", "webhook",
        }
        self.scope = dict(
            hashlib=hashlib, hmac=hmac, time=time,
            WEBAPP_SIGNING_KEY=b"w" * 32, ANALYTICS_SIGNING_KEY=b"a" * 32,
            ANALYTICS_API_TOKEN=None, WEBHOOK_HEADER_SECRET="synthetic-secret",
            is_admin=lambda user_id: user_id == 1,
        )
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in functions]
        for node in nodes:
            node.decorator_list = []
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), self.scope)

    def analytics_accepts(self, token):
        self.scope["request"] = SimpleNamespace(headers={"Authorization": "Bearer " + token})
        return self.scope["analytics_api_authorized"]()

    def test_separate_signing_keys_and_admin_scope(self):
        webapp = self.scope["create_webapp_access_token"](1)
        analytics = self.scope["create_analytics_access_token"]
        self.assertEqual(self.scope["verify_webapp_access_token"](webapp)[0], 1)
        self.assertTrue(self.analytics_accepts(analytics(1)[0]))
        self.assertFalse(self.analytics_accepts(webapp))
        self.assertFalse(self.analytics_accepts(analytics(2)[0]))
        with self.assertRaises(ValueError):
            self.scope["verify_webapp_access_token"](analytics(1)[0])

    def test_rotation_rejects_pre_cutover_tokens(self):
        self.scope["WEBAPP_SIGNING_KEY"] = b"legacy-test-key"
        old = self.scope["create_webapp_access_token"](1)
        self.scope["WEBAPP_SIGNING_KEY"] = b"new-key" * 8
        with self.assertRaises(ValueError):
            self.scope["verify_webapp_access_token"](old)
        fresh = self.scope["create_webapp_access_token"](1)
        self.assertEqual(self.scope["verify_webapp_access_token"](fresh)[0], 1)

    def test_rejects_expired_and_malformed_credentials(self):
        self.assertFalse(self.analytics_accepts(self.scope["create_analytics_access_token"](1, -1)[0]))
        with self.assertRaises(ValueError):
            self.scope["verify_webapp_access_token"](self.scope["create_webapp_access_token"](1, -1))
        self.assertFalse(self.analytics_accepts("1.9999999999.é"))

    def test_webhook_checks_header_before_reading_body(self):
        reads, processed = [], []
        self.scope["telebot"] = SimpleNamespace(types=SimpleNamespace(
            Update=SimpleNamespace(de_json=lambda value: value)))
        self.scope["bot"] = SimpleNamespace(process_new_updates=processed.extend)
        for headers, result in [
            ({}, ("Forbidden", 403)),
            ({"X-Telegram-Bot-Api-Secret-Token": "wrong"}, ("Forbidden", 403)),
            ({"X-Telegram-Bot-Api-Secret-Token": "synthetic-secret"}, ("OK", 200)),
        ]:
            self.scope["request"] = SimpleNamespace(
                headers=headers, get_data=lambda: reads.append(True) or b"{}")
            self.assertEqual(self.scope["webhook"](), result)
        self.assertEqual(len(reads), 1)
        self.assertEqual(processed, ["{}"])
