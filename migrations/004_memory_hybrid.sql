-- 004_memory_hybrid.sql — hybrid memory: a vector index and a knowledge graph over public.memories
-- (app/memory_hybrid.py, docs/architecture/MEMORY_HYBRID.md).
-- Additive only: one extension (pgvector), three new tables, three columns on public.memories, two functions.
-- No existing row is rewritten or deleted. Idempotent: safe to run twice. Requires 001 and 002.
-- Rollback: 004_memory_hybrid.down.sql (drops only what this file creates).
-- DO NOT apply to production without the owner's explicit approval.
--
-- Version compatibility
-- - New code, migration not applied: app/memory_hybrid.py detects the missing tables, recall stays lexical (BM25)
--   and /health shows memory.hybrid.backend = "off" with reason "migration_004_not_applied". Nothing fails.
-- - Old code, migration applied: the new tables and columns are ignored (memories.status defaults to 'active').
-- - After applying: existing memories get their vectors and graph edges lazily (bounded batches on recall) or at
--   once with `python -m app.memory_hybrid backfill`.
--
-- Isolation: every row carries `space` (the sha256 of the owner's memory key, as public.memories). The functions
-- take the space as a required argument and never read across spaces. RLS on, no policies; only service_role.

-- resolve `vector` wherever pgvector lives (see the check below); session-local, the database default is untouched
set search_path = public, extensions, pg_temp;

create extension if not exists vector;

-- pgvector may live outside public: Supabase-style setups (production included) install extensions into the
-- `extensions` schema. The two functions pin their search_path, so it must name that schema too. Refuse, with a
-- clear message, if the type is somewhere this file does not cover (rather than failing later inside a function).
do $$
declare s text;
begin
  select n.nspname into s from pg_extension e join pg_namespace n on n.oid = e.extnamespace where e.extname = 'vector';
  if s is null or s not in ('public', 'extensions') then
    raise exception 'pgvector is installed in schema %, expected public or extensions; 004 not applied', s;
  end if;
end $$;

-- lifecycle on the items themselves: a superseded item is kept (with a link to what replaced it), not deleted
alter table public.memories add column if not exists status text not null default 'active';
alter table public.memories add column if not exists superseded_by text;
alter table public.memories add column if not exists updated_at timestamptz;
alter table public.memories drop constraint if exists memories_status_check;
alter table public.memories add constraint memories_status_check check (status in ('active','superseded','expired'));
create index if not exists memories_space_status on public.memories (space, status);

-- vector memory: one embedding per item and model (a model change re-embeds; vectors of two models never mix)
create table if not exists public.memory_vectors (
  item_id text not null references public.memories(id) on delete cascade,
  space text not null,
  model text not null,
  embedding vector(384) not null,
  content_sha text not null,            -- sha256 of the embedded text: an edited item is re-embedded
  created_at timestamptz not null default now(),
  primary key (item_id, model)
);
create index if not exists memory_vectors_space_model on public.memory_vectors (space, model);
create index if not exists memory_vectors_hnsw on public.memory_vectors using hnsw (embedding vector_cosine_ops);

-- graph memory: entities (projects, people, organisations, places, sources, runs, topics) ...
create table if not exists public.memory_entities (
  id text primary key,
  space text not null,
  type text not null,
  name text not null,
  norm text not null,                   -- normalised name (Arabic-aware), the identity of the entity in its space
  created_at timestamptz not null default now(),
  unique (space, type, norm)
);
create index if not exists memory_entities_space_norm on public.memory_entities (space, norm);

-- ... and typed edges between nodes. A node is an entity id or a memory item id (src_kind/dst_kind say which).
-- Every edge is asserted by one memory item (item_id): deleting the item deletes what it asserted.
create table if not exists public.memory_edges (
  id text primary key,
  space text not null,
  src text not null,
  src_kind text not null check (src_kind in ('entity','item')),
  rel text not null,
  dst text not null,
  dst_kind text not null check (dst_kind in ('entity','item')),
  item_id text references public.memories(id) on delete cascade,
  run_id text,
  confidence real not null default 0.5,
  status text not null default 'active' check (status in ('active','superseded')),
  created_at timestamptz not null default now(),
  unique (space, src, rel, dst)
);
create index if not exists memory_edges_space_src on public.memory_edges (space, src);
create index if not exists memory_edges_space_dst on public.memory_edges (space, dst);

alter table public.memory_vectors enable row level security;
alter table public.memory_entities enable row level security;
alter table public.memory_edges enable row level security;

-- nearest items to a query vector, in one space and one model, active items only
create or replace function public.agos_memory_match(p_space text, p_model text, p_query text, p_k int default 20)
returns table (item_id text, score double precision)
language sql stable security invoker set search_path = public, extensions, pg_temp as $$
  select v.item_id, 1 - (v.embedding <=> p_query::vector) as score
  from public.memory_vectors v join public.memories m on m.id = v.item_id and m.space = v.space
  where v.space = p_space and v.model = p_model and m.status = 'active'
  order by v.embedding <=> p_query::vector
  limit least(greatest(p_k, 1), 100)
$$;

-- breadth-first neighbourhood of seed nodes over active edges, both directions, up to p_depth hops (max 3)
create or replace function public.agos_memory_neighbors(p_space text, p_seeds text[], p_depth int default 2)
returns table (node text, kind text, hops int, via text)
language sql stable security invoker set search_path = public, extensions, pg_temp as $$
  with recursive walk(node, kind, hops, via, path) as (
    select s, 'seed'::text, 0, null::text, array[s] from unnest(p_seeds) s
    union all
    select nxt.node, nxt.kind, w.hops + 1, nxt.rel, w.path || nxt.node
    from walk w
    cross join lateral (
      select e.dst as node, e.dst_kind as kind, e.rel from public.memory_edges e
        where e.space = p_space and e.status = 'active' and e.src = w.node
      union all
      select e.src, e.src_kind, e.rel from public.memory_edges e
        where e.space = p_space and e.status = 'active' and e.dst = w.node
    ) nxt
    where w.hops < least(greatest(p_depth, 0), 3) and not nxt.node = any(w.path)
  )
  select distinct on (node) node, kind, hops, via from walk where hops > 0 order by node, hops
$$;

-- Grants, as in 003: PUBLIC first (inherited by every role), then exactly what service_role needs.
revoke all on table public.memory_vectors, public.memory_entities, public.memory_edges from public;
revoke all on function public.agos_memory_match(text, text, text, int) from public;
revoke all on function public.agos_memory_neighbors(text, text[], int) from public;
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    grant usage on schema public to service_role;
    revoke all on table public.memory_vectors, public.memory_entities, public.memory_edges from service_role;
    grant select, insert, update, delete on public.memory_vectors, public.memory_entities, public.memory_edges
      to service_role;
    grant execute on function public.agos_memory_match(text, text, text, int) to service_role;
    grant execute on function public.agos_memory_neighbors(text, text[], int) to service_role;
  end if;
  if exists (select 1 from pg_roles where rolname = 'anon') then
    revoke all on public.memory_vectors, public.memory_entities, public.memory_edges from anon;
  end if;
  if exists (select 1 from pg_roles where rolname = 'authenticated') then
    revoke all on public.memory_vectors, public.memory_entities, public.memory_edges from authenticated;
  end if;
end
$$;

notify pgrst, 'reload schema';
