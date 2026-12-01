-- 005_memory_idempotency.down.sql — rollback of 005: drops only what 005 created. No memory row is deleted;
-- the content_key column goes (it is derived data: the app recomputes identities from the content).
drop function if exists public.agos_memory_add(text, jsonb);
drop trigger if exists memories_release_key on public.memories;
drop function if exists public.agos_memory_release_key();
drop index if exists public.memories_space_content_key;
alter table public.memories drop column if exists content_key;

notify pgrst, 'reload schema';
