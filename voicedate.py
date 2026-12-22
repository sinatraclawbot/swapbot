"""Private one-use Mate handoff. No contact or actor ID goes in the Telegram URL."""
import hashlib
import hmac
import json
import os
import re
from http.client import HTTPException, HTTPSConnection


def signing_key():
    key = os.getenv("VOICEDATE_SWAP_HANDOFF_KEY_V1", "")
    return key.encode() if len(key) >= 32 else None


def handoff_code(command, actor):
    match = re.fullmatch(r"/start(?:@[a-zA-Z0-9_]+)? vd_([a-zA-Z0-9_-]{32})", (command or "").strip())
    key = signing_key()
    if not match or not key:
        return None
    return hmac.new(key, f"mate:{actor}:{match[1]}".encode(), hashlib.sha256).hexdigest()


def redeem_mate(code):
    key = signing_key()
    if not key or not re.fullmatch("[0-9a-f]{64}", code):
        return None
    proof = hmac.new(key, f"redeem:{code}".encode(), hashlib.sha256).hexdigest()
    conn = HTTPSConnection("audiodate-personas.onrender.com", timeout=7)
    try:
        conn.request("POST", "/integrations/swap/mate", headers={
            "X-Swap-Code": code, "X-Swap-Proof": proof,
        })
        response = conn.getresponse()
        if response.status == 200:
            payload = json.loads(response.read(4096))
            mate = payload.get("mate")
            if isinstance(mate, str) and re.fullmatch(r"(?:\+[1-9][0-9]{7,14}|@[a-zA-Z0-9_]{4,32}|M[0-9]{6,19})", mate):
                persona = payload.get("persona")
                return {"mate": mate, "persona": persona if isinstance(persona, str) else ""}
    except (HTTPException, OSError, ValueError, AttributeError):
        pass
    finally:
        conn.close()
    return None
