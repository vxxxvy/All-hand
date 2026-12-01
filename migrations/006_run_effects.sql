-- 006_run_effects.sql — the external side-effect ledger of runs (app/effects.py, docs/architecture/RUN_LIFECYCLE.md
-- "Side effects across a resume"). One row per external action a run chain asked for (message, money, external write,
-- including filing an owner approval): a resumed or relaunched run finds it and does not do it again.
-- Additive only: one new table. Idempotent: safe to run twice. Requires nothing but the public schema.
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

revoke all on table public.run_effects from public;
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    grant usage on schema public to service_role;
    revoke all on table public.run_effects from service_role;
    grant select, insert, update, delete on public.run_effects to service_role;
  end if;
  if exists (select 1 from pg_roles where rolname = 'anon') then
    revoke all on public.run_effects from anon;
  end if;
  if exists (select 1 from pg_roles where rolname = 'authenticated') then
    revoke all on public.run_effects from authenticated;
  end if;
end
$$;

notify pgrst, 'reload schema';
