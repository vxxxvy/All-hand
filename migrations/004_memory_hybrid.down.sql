-- 004_memory_hybrid.down.sql — removes only what 004_memory_hybrid.sql created.
-- Loses the vectors and the graph (they can be rebuilt from public.memories with `python -m app.memory_hybrid
-- backfill` after re-applying 004). Superseded items would become visible to old code as current facts, so the guard
-- below stops the rollback while any exist (see the guard comment).
-- The pgvector extension is left installed (other objects may use it).
-- Guard: dropping memories.status would make superseded (replaced) facts visible again as if current. If such rows
-- exist the rollback stops; the owner decides: delete them first (after a backup), or accept it explicitly with
--   set agos.rollback_keep_superseded = 'on';   in the same session before running this file.
do $$
begin
  if exists (select 1 from information_schema.columns where table_schema = 'public' and table_name = 'memories'
             and column_name = 'status')
     and coalesce(current_setting('agos.rollback_keep_superseded', true), '') <> 'on' then
    if exists (select 1 from public.memories where status <> 'active') then
      raise exception 'memories has superseded rows; see the guard comment in 004_memory_hybrid.down.sql';
    end if;
  end if;
end
$$;

drop function if exists public.agos_memory_neighbors(text, text[], int);
drop function if exists public.agos_memory_match(text, text, text, int);
drop table if exists public.memory_edges;
drop table if exists public.memory_entities;
drop table if exists public.memory_vectors;
drop index if exists public.memories_space_status;
alter table public.memories drop constraint if exists memories_status_check;
alter table public.memories drop column if exists updated_at;
alter table public.memories drop column if exists superseded_by;
alter table public.memories drop column if exists status;
notify pgrst, 'reload schema';
