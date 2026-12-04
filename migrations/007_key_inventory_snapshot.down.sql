-- 007_key_inventory_snapshot.down.sql — rollback of 007: drops the two read-only functions. No table or row is
-- touched. Afterwards the key inventory fails closed on Postgres ("no consistency fingerprint"): the legacy key
-- window cannot be closed until 007 is applied again.
drop function if exists public.agos_scan_fingerprint(text);
drop function if exists public.agos_row_digest(public.telegram_state);
drop function if exists public.agos_row_digest(public.run_effects);

notify pgrst, 'reload schema';
