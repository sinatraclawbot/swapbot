import hashlib
import hmac
import os
import unittest
from unittest.mock import patch

import voicedate


@patch.dict(os.environ, {"VOICEDATE_SWAP_HANDOFF_KEY_V1": "test-only-signing-key" * 2})
class MateTests(unittest.TestCase):
    @patch("voicedate.HTTPSConnection")
    def test_private_handoff(self, connection):
        key = ("test-only-signing-key" * 2).encode()
        token = "A" * 32
        command = "/start vd_" + token
        code = voicedate.handoff_code(command, 3)
        self.assertEqual(code, hmac.new(key, f"mate:3:{token}".encode(), hashlib.sha256).hexdigest())
        self.assertNotEqual(code, voicedate.handoff_code(command, 4))
        self.assertIsNone(voicedate.handoff_code("/start", 3))
        self.assertIsNone(voicedate.handoff_code("/start vd_123", 3))
        conn = connection.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"mate":"+12025550123"}'
        self.assertEqual(voicedate.redeem_mate(code), {"mate": "+12025550123", "persona": ""})
        conn.request.assert_called_once_with("POST", "/integrations/swap/mate", headers={
            "X-Swap-Code": code,
            "X-Swap-Proof": hmac.new(key, f"redeem:{code}".encode(), hashlib.sha256).hexdigest(),
        })
        response.read.return_value = b'{"mate":"@demo_user","persona":"Dana Queen","extra":"ignored"}'
        self.assertEqual(voicedate.redeem_mate(code), {"mate": "@demo_user", "persona": "Dana Queen"})
        response.read.return_value = b'{"mate":"M000023","persona":"Demo"}'
        self.assertEqual(voicedate.redeem_mate(code), {"mate": "M000023", "persona": "Demo"})
        response.status = 410
        self.assertIsNone(voicedate.redeem_mate(code))
        response.status = 200
        response.read.return_value = b'{"mate":"tg:123"}'
        self.assertIsNone(voicedate.redeem_mate(code))
        self.assertIsNone(voicedate.redeem_mate("invalid"))
