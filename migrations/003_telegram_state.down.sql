-- 003_telegram_state.down.sql — rollback of 003_telegram_state.sql.
-- Drops only public.telegram_state (and its indexes). public.runs and public.memories are not touched.
-- Effect: pending Telegram conversations, agent questions waiting for an answer and dedupe tokens are lost;
-- the app then keeps this state in its SQLite fallback (app/tg_state.py) after a restart.
-- Idempotent. DO NOT apply to production without the owner's explicit approval.

drop table if exists public.telegram_state;
notify pgrst, 'reload schema';
