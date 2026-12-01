-- 006_run_effects.down.sql — rollback of 006: drops the side-effect ledger only. Runs, memories and Telegram state
-- are untouched. After this, a run resumed later may repeat an external action it had already done: take a backup
-- of the table first if any chain may still be resumed.
drop table if exists public.run_effects;

notify pgrst, 'reload schema';
