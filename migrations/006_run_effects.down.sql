-- 006_run_effects.down.sql — rollback of 006: drops the side-effect ledger only. Runs, memories and Telegram state
-- are untouched. After this, a run resumed later may repeat an external action it had already done: take a backup
-- of the table first if any chain may still be resumed.
drop function if exists public.run_effects_begin(jsonb);
drop function if exists public.run_effects_lock_key(text, text, text);
drop table if exists public.run_effects;

notify pgrst, 'reload schema';
