"""Private one-use Mate handoff. No contact or actor ID goes in the Telegram URL."""
import hashlib
import hmac
import json
import os
import re
import time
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
                result = {"mate": mate, "persona": persona if isinstance(persona, str) else ""}
                source = payload.get("source")
                if isinstance(source, str) and re.fullmatch(r"[a-f0-9]{32}\.[a-f0-9]{64}", source):
                    result["source"] = source
                return result
    except (HTTPException, OSError, ValueError, AttributeError):
        pass
    finally:
        conn.close()
    return None


def group_contact(order, actor):
    return _group_lookup(order, actor, False, 0)


def group_profile(order, actor, before=0, note=None):
    if not order or not order[5] or (note and actor != order[3]):
        return None
    return _group_lookup(order, actor, True, before, note)


def _group_lookup(order, actor, profile, before, note=None):
    key = signing_key()
    if not key or not order:
        return None
    order_id, mate, creator, assigned, persona, source = order
    purpose = "group-note" if note else ("group-profile" if profile else "group")
    body = json.dumps(dict(order=order_id, mate=mate, creator=creator, assigned=int(assigned),
                           actor=actor, persona=persona, source=source, before=before, ts=int(time.time()), **(note or {}))).encode()
    proof = hmac.new(key, (purpose + ":").encode() + body, hashlib.sha256).hexdigest()
    conn = HTTPSConnection("audiodate-personas.onrender.com", timeout=5)
    try:
        path = "/integrations/swap/" + purpose if profile else "/integrations/swap/group-contact"
        conn.request("POST", path, body=body,
                     headers={"X-Swap-Proof": proof, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status == 200:
            result = json.loads(response.read(1_000_000))
            if profile:
                return result if result.get("mate") == mate and isinstance(result.get("notes"), list) else None
            value = result.get("contact")
            if isinstance(value, str) and re.fullmatch(r"(?:@[a-zA-Z0-9_]{4,32}|\+[1-9][0-9]{7,14})", value):
                return value
    except (HTTPException, OSError, ValueError, AttributeError):
        pass
    finally:
        conn.close()
    return None


def publish_invite(order, invite):
    return publish_event(order, "accepted", invite)


def publish_event(order, event, invite=""):
    key = signing_key()
    order_id, mate, creator, assigned, _, source = order
    if (not key or not source or event not in ("submitted", "assigned", "accepted", "disputed", "value")
            or (event != "submitted" and not assigned) or (event == "accepted" and not invite)):
        return False
    for delay in (0, 1, 3):
        if delay:
            time.sleep(delay)
        body = json.dumps(dict(order=order_id, mate=mate, creator=int(creator), assigned=int(assigned or 0),
                               actor=int(creator if event == "submitted" else assigned), source=source, invite=invite, ts=int(time.time()))).encode()
        proof = hmac.new(key, (event + ":").encode() + body, hashlib.sha256).hexdigest()
        conn = HTTPSConnection("audiodate-personas.onrender.com", timeout=5)
        try:
            conn.request("POST", "/integrations/swap/" + event, body=body,
                         headers={"X-Swap-Proof": proof, "Content-Type": "application/json"})
            status = conn.getresponse().status
            if status == 200:
                return True
            if status < 500 and status != 429:
                return False
        except (HTTPException, OSError):
            pass
        finally:
            conn.close()
    return False
