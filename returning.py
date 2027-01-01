"""Private matching between signed Mate IDs, legacy phone orders and the whitelist."""
import hashlib
import hmac
import json
import re
import time
from http.client import HTTPSConnection, HTTPException

from voicedate import signing_key


def history_key(fingerprint):
    key = signing_key()
    if not fingerprint:
        return None
    if not key:
        return "legacy:" + fingerprint
    return hmac.new(key, f"history-v2:{fingerprint}".encode(), hashlib.sha256).hexdigest()


def verified_chat(creator, mate, source):
    key = signing_key()
    if not key or not re.fullmatch(r"M[0-9]{6,19}", mate or ""):
        return None
    chat, _, signature = (source or "").partition(".")
    if not re.fullmatch("[a-f0-9]{32}", chat) or not re.fullmatch("[a-f0-9]{64}", signature):
        return None
    expected = hmac.new(key, f"source:{creator}:{chat}:{mate}".encode(), hashlib.sha256).hexdigest()
    return chat if hmac.compare_digest(expected, signature) else None


def lookup(rows):
    if not rows:
        return {}
    body = json.dumps(dict(ts=int(time.time()), rows=rows)).encode()
    proof = hmac.new(signing_key(), b"history:" + body, hashlib.sha256).hexdigest()
    client = HTTPSConnection("audiodate-personas.onrender.com", timeout=4)
    try:
        client.request("POST", "/integrations/swap/history", body=body, headers={"X-Swap-Proof": proof})
        response = client.getresponse()
        if response.status == 200:
            values = json.loads(response.read(20000))
            if isinstance(values, dict):
                return {k: v for k, v in values.items() if isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v)}
    except (HTTPException, OSError, ValueError):
        pass
    finally:
        client.close()
    return {}


# Both queries exclude later orders even when a profile is reopened.
MATCH = """((prev.history_key = target.history_key OR prev.history_mate = target.history_mate)
             AND prev.id < target.id AND UPPER(prev.payment_status) IN ('GIFT','PAID'))"""


def refresh(cur):
    cur.execute(f"""UPDATE orders target SET is_returning_client =
        target.history_whitelisted OR EXISTS (SELECT 1 FROM orders prev WHERE {MATCH})
        WHERE target.history_key IS NOT NULL OR target.history_mate IS NOT NULL""")


def backfill(conn, whitelist, staging):
    cur = conn.cursor()
    try:
        cur.execute("""SELECT id, normalized_contact_phone, contact_text, client_telegram_id, voice_source
                       FROM orders WHERE normalized_contact_phone IS NOT NULL OR NULLIF(voice_source,'') IS NOT NULL""")
        records = cur.fetchall()
        conn.commit()
        signed = {}
        changes = []
        for order_id, phone, mate, creator, source in records:
            chat = None if staging else verified_chat(creator, mate, source)
            if chat:
                signed.setdefault(chat, []).append((order_id, creator, mate, source))
            elif phone:
                key = history_key(hashlib.sha256(phone.encode()).hexdigest())
                changes.append((key, None, key in whitelist, order_id))
        chats = list(signed)
        for start in range(0, len(chats), 80):
            batch = chats[start:start+80]
            keys = lookup([signed[chat][0][1:] for chat in batch])
            for chat in batch:
                key = keys.get(chat)
                for order_id, _, mate, _ in signed[chat]:
                    changes.append((key, mate, key in whitelist, order_id))
        if changes:
            from psycopg2.extras import execute_values
            execute_values(cur, """UPDATE orders o SET history_key=COALESCE(v.key,o.history_key),
                history_mate=v.mate, history_whitelisted=CASE WHEN v.key IS NULL THEN o.history_whitelisted ELSE v.listed END
                FROM (VALUES %s) v(key,mate,listed,id) WHERE o.id=v.id""", changes)
        refresh(cur)
        conn.commit()
    finally:
        cur.close()
        conn.close()
