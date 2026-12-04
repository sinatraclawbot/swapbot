-- Synthetic staging only. Run on an empty database named swapbot_staging.
-- The application adds its remaining columns and tables at startup.
BEGIN;
DO $guard$
BEGIN
    IF current_database() <> 'swapbot_staging'
       OR to_regclass('public.orders') IS NOT NULL
       OR to_regclass('public.masters') IS NOT NULL THEN
        RAISE EXCEPTION 'Expected an empty swapbot_staging database';
    END IF;
END
$guard$;

CREATE TABLE public.masters (
    telegram_id BIGINT PRIMARY KEY,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    is_online BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE public.orders (
    id BIGSERIAL PRIMARY KEY,
    service_type TEXT,
    price NUMERIC(14, 2),
    client_telegram_id BIGINT,
    client_username TEXT,
    contact_text TEXT,
    incall_outcall TEXT,
    time_from TEXT,
    time_to TEXT,
    profile_name TEXT,
    status TEXT NOT NULL DEFAULT 'NEW',
    order_status TEXT NOT NULL DEFAULT 'NEW',
    payment_status TEXT NOT NULL DEFAULT 'NO_GIFT',
    master_telegram_id BIGINT,
    invite_link TEXT,
    tg_group_title TEXT,
    tg_group_id BIGINT,
    closed_at TIMESTAMPTZ
);
COMMIT;
