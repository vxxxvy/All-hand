-- 005_memory_idempotency.sql — one fact is stored once, whatever the retries, disconnects or concurrent writers
-- (app/memory.py: MemoryStore.add, identity(); docs/architecture/MEMORY_HYBRID.md "Idempotency").
-- Additive only: one nullable column, one unique index, one trigger, one function. No existing row is rewritten or
-- deleted: rows written before 005 keep content_key = null and are never treated as duplicates by the database
-- (the app still compares them in memory). Idempotent: safe to run twice. Requires 001, 002 and 004.
-- Rollback: 005_memory_idempotency.down.sql (drops only what this file creates).
-- DO NOT apply to production without the owner's explicit approval.
--
-- Identity (computed by the app, never by text similarity): sha256 of nature | subject key | normalised content.
-- Same words with another nature (user_stated vs task_output) or about another subject are different facts.
--
-- Version compatibility
-- - New code, migration not applied: MemoryStore.add falls back to a plain insert with deterministic ids and
--   `on_conflict=id` (a retry of the same run still cannot duplicate); cross-run duplicates are filtered in memory.
-- - Old code, migration applied: the column is ignored and stays null for its rows; null never conflicts.

alter table public.memories add column if not exists content_key text;
create unique index if not exists memories_space_content_key on public.memories (space, content_key);

-- A superseded or expired fact no longer owns its identity: the same fact may become active again later.
create or replace function public.agos_memory_release_key() returns trigger
language plpgsql security invoker set search_path = public, pg_temp as $$
begin
  if new.status is distinct from 'active' then
    new.content_key := null;
  end if;
  return new;
end $$;
drop trigger if exists memories_release_key on public.memories;
create trigger memories_release_key before insert or update of status, content_key on public.memories
  for each row execute function public.agos_memory_release_key();

-- Atomic batch insert. One transaction: either every row of the batch is stored (or recognised as already stored)
-- or none is. For each requested row: its own id when inserted, else the id of the row that already holds the same
-- identity (same space + content_key) or the same id (a retry). Concurrent writers of the same fact serialise on
-- the unique index: the second one waits, then gets the first one's id. Never updates an existing row.
create or replace function public.agos_memory_add(p_space text, p_rows jsonb)
returns table (req_id text, id text, inserted boolean)
language plpgsql security invoker set search_path = public, pg_temp as $$
declare r jsonb; v text;
begin
  if p_space is null or jsonb_typeof(p_rows) <> 'array' then
    raise exception 'agos_memory_add: space and a json array are required';
  end if;
  for r in select x from jsonb_array_elements(p_rows) x loop
    v := null;
    insert into public.memories as m (id, space, kind, content, run_id, importance, created_at, nature, subject,
                                      evidence, source_goal, content_key)
    values (r->>'id', p_space, r->>'kind', r->>'content', r->>'run_id', coalesce((r->>'importance')::int, 3),
            coalesce((r->>'created_at')::timestamptz, now()), r->>'nature', r->>'subject', r->>'evidence',
            r->>'source_goal', r->>'content_key')
    on conflict do nothing
    returning m.id into v;
    if v is not null then
      req_id := r->>'id'; id := v; inserted := true;
      return next;
      continue;
    end if;
    select m.id into v from public.memories m
      where m.space = p_space and m.content_key = r->>'content_key' and m.status = 'active';
    if v is null then
      select m.id into v from public.memories m where m.id = r->>'id' and m.space = p_space;
    end if;
    if v is null then  -- the id exists in another space: never hand out (or touch) another space's row
      raise exception 'agos_memory_add: id % is taken outside this space', r->>'id';
    end if;
    req_id := r->>'id'; id := v; inserted := false;
    return next;
  end loop;
end $$;

-- Grants, explicit and independent of default privileges (as 006 does): PUBLIC first, then every named role is
-- cleared, then service_role gets EXECUTE on agos_memory_add and nothing else. A direct grant or an
-- ALTER DEFAULT PRIVILEGES ... ON FUNCTIONS TO anon / authenticated / service_role is removed by re-running this file.
-- agos_memory_release_key is a trigger function: firing a trigger does not check EXECUTE, so no role needs it.
-- Each role is touched only if it exists.
revoke all on function public.agos_memory_add(text, jsonb) from public;
revoke all on function public.agos_memory_release_key() from public;
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    revoke all on function public.agos_memory_add(text, jsonb) from service_role;
    revoke all on function public.agos_memory_release_key() from service_role;
    grant execute on function public.agos_memory_add(text, jsonb) to service_role;
  end if;
  if exists (select 1 from pg_roles where rolname = 'anon') then
    revoke all on function public.agos_memory_add(text, jsonb) from anon;
    revoke all on function public.agos_memory_release_key() from anon;
  end if;
  if exists (select 1 from pg_roles where rolname = 'authenticated') then
    revoke all on function public.agos_memory_add(text, jsonb) from authenticated;
    revoke all on function public.agos_memory_release_key() from authenticated;
  end if;
end
$$;

notify pgrst, 'reload schema';
