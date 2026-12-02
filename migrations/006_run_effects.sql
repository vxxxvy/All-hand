-- 006_run_effects.sql — the external side-effect ledger of runs (app/effects.py, docs/architecture/RUN_LIFECYCLE.md
-- "Side effects across a resume"). One row per external action a run chain asked for (message, money, external write,
-- including filing an owner approval): a resumed or relaunched run finds it and does not do it again.
-- Additive only: one new table and two functions. Idempotent: safe to run twice. Requires nothing but the public schema.
-- Rollback: 006_run_effects.down.sql (drops only this table; the ledger is lost, nothing else).
-- DO NOT apply to production without the owner's explicit approval.
--
-- Version compatibility
-- - New code, migration not applied: app/effects.py keeps the ledger in a SQLite file on the data volume
--   (/health -> effects.backend = "sqlite", reason "migration_006_not_applied"). It survives restarts of the same
--   volume, not a move to another server.
-- - Old code, migration applied: the table is ignored.

create table if not exists public.run_effects (
  key text primary key,              -- sha256(chain | task | tool | n): the n-th call of a tool by a task
  chain text not null,               -- the first run of a resume chain: every continuation shares it
  run_id text not null,              -- the run that started the action
  task text,
  tool text not null,
  side_effect text not null,
  status text not null check (status in ('started', 'done', 'failed', 'unknown')),
  holder text not null default '',   -- process that started it
  in_sha text,                       -- hash of the canonical input it was started with
  in_fields jsonb,                   -- {field path: hash}: which fields a later call changed (hashes, never values)
  review jsonb,                      -- set once when the slot needs the owner (replay_conflict / in_doubt); holds it
  result text,                       -- what the tool answered (truncated): replayed instead of acting again
  attempts int not null default 1,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
-- a database that ran an earlier draft of this migration gets the two columns too
alter table public.run_effects add column if not exists in_fields jsonb;
alter table public.run_effects add column if not exists review jsonb;
create index if not exists run_effects_chain on public.run_effects (chain, created_at);
create index if not exists run_effects_review on public.run_effects (chain, task, tool) where review is not null;
alter table public.run_effects enable row level security;
-- RLS on, no policies: only service_role (server side), as runs / memories / telegram_state.

-- The guard's decision, atomic per (chain, task, tool) (app/effects.begin). One transaction (a PostgREST rpc call)
-- under a transaction advisory lock on that triple: the check that no slot of it is under review, the new slot's
-- row, and the review mark on a conflicting or unknown slot. So a call cannot register a new slot while another one
-- is moving a slot of the same (chain, task, tool) to review: whichever takes the lock second sees the first's
-- outcome. Times are clock_timestamp() (taken under the lock), so their order is the decisions' order.
create or replace function public.run_effects_lock_key(p_chain text, p_task text, p_tool text) returns bigint
language sql immutable parallel safe set search_path = pg_catalog as $$
  select hashtextextended('run_effects|' || p_chain || '|' || coalesce(p_task, '') || '|' || p_tool, 0)
$$;

create or replace function public.run_effects_begin(p jsonb) returns jsonb
language plpgsql volatile security invoker set search_path = pg_catalog, public as $$
declare
  k text := p->>'key';
  t timestamptz;
  old public.run_effects;
  other public.run_effects;
  mark jsonb;
  first boolean := false;
begin
  perform pg_advisory_xact_lock(public.run_effects_lock_key(p->>'chain', p->>'task', p->>'tool'));
  t := clock_timestamp();
  select * into other from public.run_effects
   where chain = p->>'chain' and coalesce(task, '') = coalesce(p->>'task', '') and tool = p->>'tool'
     and review is not null and key <> k
   order by created_at limit 1;
  if found then
    return jsonb_build_object('state', 'held', 'row', to_jsonb(other));
  end if;
  insert into public.run_effects (key, chain, run_id, task, tool, side_effect, status, holder, in_sha, in_fields,
                                  attempts, created_at, updated_at)
  values (k, p->>'chain', p->>'run_id', p->>'task', p->>'tool', p->>'side_effect', 'started', p->>'holder',
          p->>'in_sha', p->'in_fields', 1, t, t)
  on conflict (key) do nothing;
  if found then
    return jsonb_build_object('state', 'run', 'at', t);
  end if;
  select * into old from public.run_effects where key = k for update;
  if old.status = 'done' and old.in_sha is not distinct from p->>'in_sha' and old.review is null then
    return jsonb_build_object('state', 'done', 'row', to_jsonb(old));
  end if;
  if old.status = 'failed' then  -- it answered "no" last time: nothing was done, it may run again
    update public.run_effects set status = 'started', holder = p->>'holder', run_id = p->>'run_id',
           in_sha = p->>'in_sha', in_fields = p->'in_fields', attempts = attempts + 1, updated_at = t
     where key = k;
    return jsonb_build_object('state', 'run', 'at', t);
  end if;
  if old.status = 'started' and old.holder is distinct from p->>'holder' then
    -- started by a process that is not the one asking (it died mid-call, or is running it now): outcome unknown
    update public.run_effects set status = 'unknown', updated_at = t where key = k;
    old.status := 'unknown';
  end if;
  if old.review is null then
    mark := jsonb_build_object('kind', case when old.status = 'done' then 'replay_conflict' else 'in_doubt' end,
                               'at', t, 'run_id', p->>'run_id', 'in_sha', p->>'in_sha',
                               'in_fields', p->'in_fields');
    update public.run_effects set review = mark, updated_at = t where key = k;
    first := true;
  else
    mark := old.review;
  end if;
  return jsonb_build_object('state', case when old.status = 'done' then 'conflict' else 'in_doubt' end,
                            'row', to_jsonb(old), 'first', first, 'review', mark);
end
$$;
revoke all on function public.run_effects_begin(jsonb) from public;
revoke all on function public.run_effects_lock_key(text, text, text) from public;

revoke all on table public.run_effects from public;
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    grant usage on schema public to service_role;
    revoke all on table public.run_effects from service_role;
    grant select, insert, update, delete on public.run_effects to service_role;
    grant execute on function public.run_effects_begin(jsonb) to service_role;
    grant execute on function public.run_effects_lock_key(text, text, text) to service_role;
  end if;
  if exists (select 1 from pg_roles where rolname = 'anon') then
    revoke all on public.run_effects from anon;
    revoke all on function public.run_effects_begin(jsonb) from anon;
    revoke all on function public.run_effects_lock_key(text, text, text) from anon;
  end if;
  if exists (select 1 from pg_roles where rolname = 'authenticated') then
    revoke all on public.run_effects from authenticated;
    revoke all on function public.run_effects_begin(jsonb) from authenticated;
    revoke all on function public.run_effects_lock_key(text, text, text) from authenticated;
  end if;
end
$$;

notify pgrst, 'reload schema';
