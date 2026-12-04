import os
import asyncio
import io
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
import psycopg2
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import (
    CreateChannelRequest,
    DeleteChannelRequest,
    EditAdminRequest,
    InviteToChannelRequest,
)
from telethon.tl.functions.messages import (
    CheckChatInviteRequest,
    ExportChatInviteRequest,
    SendMessageRequest,
)
from telethon.tl.types import ChatAdminRights, InputChannel, PeerChannel

IS_STAGING = os.getenv("SWAPBOT_ENV") == "staging"
CONFIG_PREFIX = "STAGING_" if IS_STAGING else ""
TG_API_ID_RAW = os.getenv(CONFIG_PREFIX + "TG_API_ID")
TG_API_HASH = os.getenv(CONFIG_PREFIX + "TG_API_HASH")
TG_SESSION_STRING = os.getenv(CONFIG_PREFIX + "TG_SESSION_STRING")
DATABASE_URL = os.getenv(CONFIG_PREFIX + "DATABASE_URL")
BOT_USERNAME = os.getenv(CONFIG_PREFIX + "BOT_USERNAME")

if not TG_API_ID_RAW:
    raise RuntimeError("TG_API_ID is not set")
if not TG_API_HASH:
    raise RuntimeError("TG_API_HASH is not set")
if not TG_SESSION_STRING:
    raise RuntimeError("TG_SESSION_STRING is not set")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set")
if IS_STAGING and urlsplit(DATABASE_URL).path != "/swapbot_staging":
    raise RuntimeError("Staging requires a database named swapbot_staging")

TG_API_ID = int(TG_API_ID_RAW)
archive_channel_lock = threading.Lock()


def get_conn():
    return psycopg2.connect(DATABASE_URL)


def dispute_message(row):
    (
        order_id,
        persona,
        client_username,
        client_telegram_id,
        contact_text,
        master_telegram_id,
        dispute_comment,
        dispute_blacklisted,
        created_at,
        dispute_opened_at,
        dispute_actor_id,
        dispute_actor_name,
    ) = row
    client = f"@{client_username}" if client_username else str(client_telegram_id or "—")
    opened = dispute_opened_at or created_at
    opened_text = opened.strftime("%Y-%m-%d %H:%M") if opened else "—"
    return f"""⚠️ Dispute — Date Request #{order_id}

💃 Persona: {persona or '—'}
🔄 Swapper: {master_telegram_id or '—'}
👤 Date Creator: {client}
👤 Mate: {contact_text or '—'}
📝 Reason: {dispute_comment or '—'}
🚫 Contact blacklisted: {'YES' if dispute_blacklisted else 'NO'}
👆 Dispute pushed by: {dispute_actor_name or '—'} (TG ID: {dispute_actor_id or '—'})
🕒 Opened: {opened_text}"""


def gift_message(row):
    (
        order_id,
        persona,
        client_username,
        client_telegram_id,
        contact_text,
        master_telegram_id,
        initial_price,
        paid_amount,
        commission_amount,
        creator_immediate_reward,
        creator_cycle_reward,
        creator_loyalty_reward,
        created_at,
        gift_recorded_at,
        gift_actor_id,
        gift_actor_name,
    ) = row
    operator = f"@{client_username}" if client_username else str(client_telegram_id or "—")
    recorded = gift_recorded_at or created_at
    recorded_text = recorded.strftime("%Y-%m-%d %H:%M") if recorded else "—"
    return f"""🎁 Value — Date Request #{order_id}

💃 Persona: {persona or '—'}
🔄 Swapper: {master_telegram_id or '—'}
👤 Date Creator: {operator}
👤 Mate: {contact_text or '—'}
🏷 Requested Value: {initial_price or 0} LP
🎁 Final Value: {paid_amount or 0} LP
💼 Swapper fee: {commission_amount or 0} LP
📅 Date Creator fee (3%): {creator_immediate_reward or 0} LP
🧉 Cycle bonus (1.5%, frozen): {creator_cycle_reward or 0} LP
⏳ 90-day reward (2%): {creator_loyalty_reward or 0} LP
👆 Value confirmed by: {gift_actor_name or '—'} (TG ID: {gift_actor_id or '—'})
🕒 Confirmed: {recorded_text}"""


async def ensure_gift_channel_async():
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT setting_key, setting_value
            FROM app_settings
            WHERE setting_key IN (
                'gift_channel_id_v1',
                'gift_channel_access_hash_v1',
                'gift_channel_invite_link_v1'
            )
            """
        )
        settings = dict(cur.fetchall())
        channel_id = settings.get("gift_channel_id_v1")
        access_hash = settings.get("gift_channel_access_hash_v1")
        invite_link = settings.get("gift_channel_invite_link_v1")

        async with TelegramClient(
            StringSession(TG_SESSION_STRING),
            TG_API_ID,
            TG_API_HASH,
        ) as client:
            if channel_id and access_hash and invite_link:
                return invite_link, int(channel_id), int(access_hash), False

            result = await client(
                CreateChannelRequest(
                    title="🎁 SwapDate Values",
                    about="Private archive of all confirmed SwapDate Values",
                    broadcast=True,
                    megagroup=False,
                )
            )
            channel = result.chats[0]
            invite = await client(ExportChatInviteRequest(channel))
            invite_link = invite.link

            cur.executemany(
                """
                INSERT INTO app_settings (setting_key, setting_value)
                VALUES (%s, %s)
                ON CONFLICT (setting_key) DO UPDATE
                SET setting_value = EXCLUDED.setting_value
                """,
                (
                    ("gift_channel_id_v1", str(channel.id)),
                    ("gift_channel_access_hash_v1", str(channel.access_hash)),
                    ("gift_channel_invite_link_v1", invite_link),
                ),
            )
            conn.commit()

            cur.execute(
                """
                SELECT o.id, o.profile_name, o.client_username, o.client_telegram_id,
                       o.contact_text, o.master_telegram_id, o.price, o.paid_amount,
                       o.commission_amount,
                       rewards.immediate_reward, rewards.cycle_reward,
                       rewards.loyalty_reward, o.created_at,
                       gift_history.created_at, gift_history.actor_telegram_id,
                       gift_history.actor_name
                FROM orders o
                LEFT JOIN date_creator_rewards rewards ON rewards.order_id = o.id
                LEFT JOIN LATERAL (
                    SELECT created_at, actor_telegram_id, actor_name
                    FROM order_status_history
                    WHERE order_id = o.id AND payment_status IN ('GIFT', 'PAID')
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                ) gift_history ON TRUE
                WHERE UPPER(COALESCE(o.payment_status, '')) IN ('GIFT', 'PAID')
                  AND COALESCE(gift_history.created_at, o.created_at)
                      >= NOW() - INTERVAL '7 days'
                ORDER BY COALESCE(gift_history.created_at, o.created_at), o.id
                """
            )
            for row in cur.fetchall():
                await client(
                    SendMessageRequest(peer=channel, message=gift_message(row))
                )

            return invite_link, channel.id, channel.access_hash, True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def ensure_gift_channel():
    with archive_channel_lock:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(ensure_gift_channel_async())
        finally:
            loop.close()


async def send_gift_to_channel_async(order_id):
    _, channel_id, access_hash, created = await ensure_gift_channel_async()
    if created:
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT o.id, o.profile_name, o.client_username, o.client_telegram_id,
                   o.contact_text, o.master_telegram_id, o.price, o.paid_amount,
                   o.commission_amount,
                   rewards.immediate_reward, rewards.cycle_reward,
                   rewards.loyalty_reward, o.created_at,
                   gift_history.created_at, gift_history.actor_telegram_id,
                   gift_history.actor_name
            FROM orders o
            LEFT JOIN date_creator_rewards rewards ON rewards.order_id = o.id
            LEFT JOIN LATERAL (
                SELECT created_at, actor_telegram_id, actor_name
                FROM order_status_history
                WHERE order_id = o.id AND payment_status IN ('GIFT', 'PAID')
                ORDER BY created_at DESC, id DESC
                LIMIT 1
            ) gift_history ON TRUE
            WHERE o.id = %s
            """,
            (order_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError(f"Order #{order_id} not found")
    finally:
        cur.close()
        conn.close()

    async with TelegramClient(
        StringSession(TG_SESSION_STRING),
        TG_API_ID,
        TG_API_HASH,
    ) as client:
        await client(
            SendMessageRequest(
                peer=InputChannel(channel_id, access_hash),
                message=gift_message(row),
            )
        )


def send_gift_to_channel(order_id):
    with archive_channel_lock:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(send_gift_to_channel_async(order_id))
        finally:
            loop.close()


def withdrawal_message(row, event=None):
    (
        withdrawal_id,
        creator_id,
        amount,
        status,
        requested_at,
        reviewed_at,
        reviewed_by_name,
    ) = row
    requested_text = requested_at.strftime("%Y-%m-%d %H:%M") if requested_at else "—"
    reviewed_text = reviewed_at.strftime("%Y-%m-%d %H:%M") if reviewed_at else "—"
    event_title = {
        "REQUESTED": "💸 NEW WITHDRAWAL REQUEST",
        "PENDING": "💸 NEW WITHDRAWAL REQUEST",
        "APPROVED": "✅ WITHDRAWAL APPROVED",
        "REJECTED": "❌ WITHDRAWAL REJECTED",
    }.get(event, "💸 WITHDRAWAL")
    review_details = ""
    if status != "PENDING":
        review_details = (
            f"\n👮 Reviewed by: {reviewed_by_name or '—'}"
            f"\n🕒 Reviewed: {reviewed_text}"
        )
    return f"""{event_title} #{withdrawal_id}

👤 Date Creator ID: {creator_id}
💰 Amount: {amount} LP
📌 Status: {status}
🕒 Requested: {requested_text}{review_details}"""


async def ensure_withdrawal_channel_async():
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT setting_key, setting_value
            FROM app_settings
            WHERE setting_key IN (
                'withdrawal_channel_id_v1',
                'withdrawal_channel_access_hash_v1',
                'withdrawal_channel_invite_link_v1'
            )
            """
        )
        settings = dict(cur.fetchall())
        channel_id = settings.get("withdrawal_channel_id_v1")
        access_hash = settings.get("withdrawal_channel_access_hash_v1")
        invite_link = settings.get("withdrawal_channel_invite_link_v1")

        async with TelegramClient(
            StringSession(TG_SESSION_STRING), TG_API_ID, TG_API_HASH
        ) as client:
            if channel_id and access_hash and invite_link:
                return invite_link, int(channel_id), int(access_hash), False

            result = await client(
                CreateChannelRequest(
                    title="💸 SwapDate Withdrawals",
                    about="Private admin group for Date Creator withdrawal requests",
                    broadcast=False,
                    megagroup=True,
                )
            )
            channel = result.chats[0]
            invite = await client(ExportChatInviteRequest(channel))
            invite_link = invite.link
            cur.executemany(
                """
                INSERT INTO app_settings (setting_key, setting_value)
                VALUES (%s, %s)
                ON CONFLICT (setting_key) DO UPDATE
                SET setting_value=EXCLUDED.setting_value
                """,
                (
                    ("withdrawal_channel_id_v1", str(channel.id)),
                    ("withdrawal_channel_access_hash_v1", str(channel.access_hash)),
                    ("withdrawal_channel_invite_link_v1", invite_link),
                ),
            )
            conn.commit()
            cur.execute(
                """
                SELECT id, creator_telegram_id, amount, status, requested_at,
                       reviewed_at, reviewed_by_name
                FROM date_creator_withdrawals
                ORDER BY requested_at, id
                """
            )
            for row in cur.fetchall():
                await client(
                    SendMessageRequest(
                        peer=channel,
                        message=withdrawal_message(row, row[3]),
                    )
                )
            return invite_link, channel.id, channel.access_hash, True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def ensure_withdrawal_channel():
    with archive_channel_lock:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(ensure_withdrawal_channel_async())
        finally:
            loop.close()


async def send_withdrawal_to_channel_async(withdrawal_id, event):
    _, channel_id, access_hash, created = await ensure_withdrawal_channel_async()
    if created:
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT id, creator_telegram_id, amount, status, requested_at,
                   reviewed_at, reviewed_by_name
            FROM date_creator_withdrawals
            WHERE id=%s
            """,
            (withdrawal_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError(f"Withdrawal #{withdrawal_id} not found")
    finally:
        cur.close()
        conn.close()
    async with TelegramClient(
        StringSession(TG_SESSION_STRING), TG_API_ID, TG_API_HASH
    ) as client:
        await client(
            SendMessageRequest(
                peer=InputChannel(channel_id, access_hash),
                message=withdrawal_message(row, event),
            )
        )


def send_withdrawal_to_channel(withdrawal_id, event):
    with archive_channel_lock:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(
                send_withdrawal_to_channel_async(withdrawal_id, event)
            )
        finally:
            loop.close()


async def ensure_dispute_channel_async():
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT setting_key, setting_value
            FROM app_settings
            WHERE setting_key IN (
                'dispute_channel_id_v1',
                'dispute_channel_access_hash_v1',
                'dispute_channel_invite_link_v1'
            )
            """
        )
        settings = dict(cur.fetchall())
        channel_id = settings.get("dispute_channel_id_v1")
        access_hash = settings.get("dispute_channel_access_hash_v1")
        invite_link = settings.get("dispute_channel_invite_link_v1")

        async with TelegramClient(
            StringSession(TG_SESSION_STRING),
            TG_API_ID,
            TG_API_HASH,
        ) as client:
            if channel_id and access_hash and invite_link:
                return invite_link, int(channel_id), int(access_hash), False

            result = await client(
                CreateChannelRequest(
                    title="⚠️ SwapDate Disputes",
                    about="Private archive of all SwapDate disputes",
                    broadcast=True,
                    megagroup=False,
                )
            )
            channel = result.chats[0]
            invite = await client(ExportChatInviteRequest(channel))
            invite_link = invite.link

            settings_to_save = (
                ("dispute_channel_id_v1", str(channel.id)),
                ("dispute_channel_access_hash_v1", str(channel.access_hash)),
                ("dispute_channel_invite_link_v1", invite_link),
            )
            cur.executemany(
                """
                INSERT INTO app_settings (setting_key, setting_value)
                VALUES (%s, %s)
                ON CONFLICT (setting_key) DO UPDATE
                SET setting_value = EXCLUDED.setting_value
                """,
                settings_to_save,
            )
            conn.commit()

            cur.execute(
                """
                SELECT id, profile_name, client_username, client_telegram_id, contact_text,
                       master_telegram_id, dispute_comment, dispute_blacklisted,
                       created_at, dispute_opened_at,
                       dispute_history.actor_telegram_id,
                       dispute_history.actor_name
                FROM orders o
                LEFT JOIN LATERAL (
                    SELECT actor_telegram_id, actor_name
                    FROM order_status_history
                    WHERE order_id = o.id AND new_status = 'DISPUTE'
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                ) dispute_history ON TRUE
                WHERE (o.payment_status = 'DISPUTE' OR o.order_status = 'DISPUTE')
                  AND COALESCE(o.dispute_opened_at, o.created_at)
                      >= NOW() - INTERVAL '7 days'
                ORDER BY COALESCE(o.dispute_opened_at, o.created_at), o.id
                """
            )
            for row in cur.fetchall():
                await client(
                    SendMessageRequest(
                        peer=channel,
                        message=dispute_message(row),
                    )
                )

            return invite_link, channel.id, channel.access_hash, True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def ensure_dispute_channel():
    with archive_channel_lock:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(ensure_dispute_channel_async())
        finally:
            loop.close()


async def send_dispute_to_channel_async(order_id):
    _, channel_id, access_hash, _ = await ensure_dispute_channel_async()
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT id, profile_name, client_username, client_telegram_id, contact_text,
                   master_telegram_id, dispute_comment, dispute_blacklisted,
                   created_at, dispute_opened_at,
                   dispute_history.actor_telegram_id,
                   dispute_history.actor_name
            FROM orders o
            LEFT JOIN LATERAL (
                SELECT actor_telegram_id, actor_name
                FROM order_status_history
                WHERE order_id = o.id AND new_status = 'DISPUTE'
                ORDER BY created_at DESC, id DESC
                LIMIT 1
            ) dispute_history ON TRUE
            WHERE o.id = %s
            """,
            (order_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError(f"Order #{order_id} not found")
    finally:
        cur.close()
        conn.close()

    async with TelegramClient(
        StringSession(TG_SESSION_STRING),
        TG_API_ID,
        TG_API_HASH,
    ) as client:
        await client(
            SendMessageRequest(
                peer=InputChannel(channel_id, access_hash),
                message=dispute_message(row),
            )
        )


def send_dispute_to_channel(order_id):
    with archive_channel_lock:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(send_dispute_to_channel_async(order_id))
        finally:
            loop.close()


async def cleanup_archive_channels_async():
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT setting_key, setting_value
            FROM app_settings
            WHERE setting_key IN (
                'gift_channel_id_v1',
                'gift_channel_access_hash_v1',
                'dispute_channel_id_v1',
                'dispute_channel_access_hash_v1'
            )
            """
        )
        settings = dict(cur.fetchall())
    finally:
        cur.close()
        conn.close()

    channels = []
    for prefix in ("gift", "dispute"):
        channel_id = settings.get(f"{prefix}_channel_id_v1")
        access_hash = settings.get(f"{prefix}_channel_access_hash_v1")
        if channel_id and access_hash:
            channels.append((prefix, InputChannel(int(channel_id), int(access_hash))))

    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    deleted_counts = {}
    async with TelegramClient(
        StringSession(TG_SESSION_STRING),
        TG_API_ID,
        TG_API_HASH,
    ) as client:
        for prefix, channel in channels:
            old_message_ids = []
            async for message in client.iter_messages(channel):
                if message.date and message.date < cutoff:
                    old_message_ids.append(message.id)
                    if len(old_message_ids) >= 100:
                        await client.delete_messages(channel, old_message_ids)
                        deleted_counts[prefix] = deleted_counts.get(prefix, 0) + len(old_message_ids)
                        old_message_ids = []
            if old_message_ids:
                await client.delete_messages(channel, old_message_ids)
                deleted_counts[prefix] = deleted_counts.get(prefix, 0) + len(old_message_ids)
    return deleted_counts


def cleanup_archive_channels():
    with archive_channel_lock:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(cleanup_archive_channels_async())
        finally:
            loop.close()


async def create_group_async(order_id):
    async with TelegramClient(
        StringSession(TG_SESSION_STRING),
        TG_API_ID,
        TG_API_HASH,
    ) as client:
        conn = get_conn()
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                service_type,
                price,
                client_username,
                client_telegram_id,
                contact_text,
                incall_outcall,
                address_text,
                time_from,
                time_to,
                profile_name,
                master_telegram_id,
                payment_status,
                order_status,
                is_returning_client,
                is_blacklisted_contact,
                normalized_contact_phone
            FROM orders
            WHERE id = %s
            """,
            (order_id,),
        )

        row = cur.fetchone()
        if not row:
            cur.close()
            conn.close()
            raise ValueError(f"Order #{order_id} not found")

        (
            service_type,
            price,
            client_username,
            client_telegram_id,
            contact_text,
            format_type,
            address_text,
            time_from,
            time_to,
            profile_name,
            master_telegram_id,
            payment_status,
            order_status,
            is_returning_client,
            is_blacklisted_contact,
            normalized_contact_phone,
        ) = row

        previous_values = []
        if normalized_contact_phone:
            cur.execute(
                """
                SELECT id, price, paid_amount, created_at, profile_name
                FROM orders
                WHERE id <> %s
                  AND normalized_contact_phone = %s
                  AND UPPER(COALESCE(payment_status, '')) IN ('GIFT', 'PAID')
                  AND paid_amount IS NOT NULL
                ORDER BY created_at DESC, id DESC
                LIMIT 20
                """,
                (order_id, normalized_contact_phone),
            )
            previous_values = cur.fetchall()

        cur.execute(
            """
            SELECT name, hair_color, age, attitude,
                   photo_1, photo_1_mime, photo_2, photo_2_mime
            FROM personas
            WHERE is_active = TRUE AND LOWER(name) = LOWER(%s)
            LIMIT 1
            """,
            (profile_name,),
        )
        persona_profile = cur.fetchone()

        title_prefix = ""
        if is_blacklisted_contact:
            title_prefix += "🚫 "
        if is_returning_client:
            title_prefix += "🔁 "
        title = f"{title_prefix}Date Request #{order_id}"

        result = await client(
            CreateChannelRequest(
                title=title,
                about=f"Private chat for date request #{order_id}",
                megagroup=True,
            )
        )

        channel = result.chats[0]

        if BOT_USERNAME:
            try:
                bot_entity = await client.get_entity(BOT_USERNAME)
                await client(
                    InviteToChannelRequest(
                        channel=channel,
                        users=[bot_entity],
                    )
                )
                await client(
                    EditAdminRequest(
                        channel=channel,
                        user_id=bot_entity,
                        admin_rights=ChatAdminRights(pin_messages=True),
                        rank="SwapBot",
                    )
                )
            except Exception as e:
                print("ADD/PROMOTE BOT IN GROUP ERROR:", repr(e), flush=True)

        invite = await client(ExportChatInviteRequest(channel))
        invite_link = invite.link

        client_label = f"@{client_username}" if client_username else str(client_telegram_id)
        master_label = str(master_telegram_id) if master_telegram_id else "—"

        returning_label = "\n🔁 Returning Client: YES" if is_returning_client else ""
        blacklist_label = "\n🚫 Blacklisted contact: YES" if is_blacklisted_contact else ""
        previous_values_label = ""
        if previous_values:
            previous_value_cards = [
                f"📦 Date #{previous_id}\n"
                f"📅 {created_at.strftime('%d %b %Y')}\n"
                f"💃 Persona: {profile_name or 'Unknown'}\n"
                f"🏷 Initial Value: {initial_value or 0} LP\n"
                f"✅ Final Value: {paid_amount} LP"
                for previous_id, initial_value, paid_amount, created_at, profile_name in previous_values
            ]
            previous_values_label = (
                f"\n\n👤 MATE PROFILE\n"
                f"Previous Value Dates: {len(previous_values)}\n"
                "━━━━━━━━━━━━\n"
                + "\n────────────\n".join(previous_value_cards)
            )
        payment_status_text = {
            "GIFT": "VALUE",
            "PAID": "VALUE",
            "NO_GIFT": "NO_VALUE",
        }.get(payment_status, payment_status)
        address_label = f"Address: {address_text}\n" if address_text else ""
        group_message = f"""📦 Date Request #{order_id}

Value: {price} LP
Date Creator: {client_label}
Mate: {contact_text}
Format: {format_type}
{address_label}Time: {time_from}-{time_to}
Persona: {profile_name}
Swapper ID: {master_label}

Order status: {order_status}
Payment status: {payment_status_text}
{returning_label}
{blacklist_label}
{previous_values_label}
"""

        await client(
            SendMessageRequest(
                peer=channel,
                message=group_message,
            )
        )

        if persona_profile:
            (
                persona_name,
                hair_color,
                persona_age,
                persona_attitude,
                photo_1,
                photo_1_mime,
                photo_2,
                photo_2_mime,
            ) = persona_profile
            persona_caption = (
                f"💃 Persona profile\n\n"
                f"Name: {persona_name}\n"
                f"Hair color: {hair_color or '—'}\n"
                f"Age: {persona_age or '—'}\n"
                f"Attitude: {persona_attitude or '—'}"
            )
            media_files = []
            for index, (photo, mime) in enumerate(
                ((photo_1, photo_1_mime), (photo_2, photo_2_mime)),
                start=1,
            ):
                if not photo:
                    continue
                extension = {
                    "image/png": "png",
                    "image/webp": "webp",
                }.get(mime, "jpg")
                media = io.BytesIO(bytes(photo))
                media.name = f"persona_{index}.{extension}"
                media_files.append(media)
            if media_files:
                await client.send_file(
                    channel,
                    media_files,
                    caption=persona_caption,
                    force_document=False,
                )
            elif hair_color or persona_age or persona_attitude:
                await client(
                    SendMessageRequest(peer=channel, message=persona_caption)
                )

        cur.execute(
            """
            UPDATE orders
            SET invite_link = %s,
                tg_group_title = %s,
                tg_group_id = %s,
                order_status = 'IN_CHAT'
            WHERE id = %s
            """,
            (invite_link, title, channel.id, order_id),
        )
        cur.execute(
            """
            INSERT INTO order_status_history (
                order_id, old_status, new_status, payment_status,
                actor_telegram_id, actor_name
            )
            VALUES (%s, %s, 'IN_CHAT', %s, %s, %s)
            """,
            (
                order_id,
                order_status,
                payment_status,
                master_telegram_id,
                "Telegram account",
            ),
        )

        conn.commit()
        cur.close()
        conn.close()

        return invite_link, channel.id


def create_order_group(order_id):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(create_group_async(order_id))
    finally:
        loop.close()

async def delete_group_async(order_id, group_chat_id):
    channel_id = abs(int(group_chat_id))
    if str(channel_id).startswith("100"):
        channel_id = int(str(channel_id)[3:])

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT invite_link FROM orders WHERE id = %s", (order_id,))
        row = cur.fetchone()
        invite_link = row[0] if row else None
    finally:
        cur.close()
        conn.close()

    async with TelegramClient(
        StringSession(TG_SESSION_STRING),
        TG_API_ID,
        TG_API_HASH,
    ) as client:
        channel = None
        if invite_link:
            invite_hash = invite_link.rstrip("/").rsplit("/", 1)[-1].lstrip("+")
            invite = await client(CheckChatInviteRequest(invite_hash))
            channel = getattr(invite, "chat", None)
        if channel is None:
            channel = await client.get_input_entity(PeerChannel(channel_id))
        await client(DeleteChannelRequest(channel=channel))


def delete_order_group(order_id, group_chat_id):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(delete_group_async(order_id, group_chat_id))
    finally:
        loop.close()
