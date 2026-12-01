-- AGOS backup manifest: one tab-separated line per checked fact, sorted, deterministic.
-- Run at backup time inside the same snapshot as pg_dump (deploy/db-backup.sh), and again on the restored copy
-- (deploy/restore-verify.sh); the two outputs must be identical. Read-only: no object is created or changed.
-- Covers: extensions (name, version, schema), schemas, roles and memberships, every relation (kind, RLS, ACL),
-- exact row count AND a content hash per table (vectors included), indexes, constraints, policies, functions
-- (definition + ACL), sequences (last value) and the schema/function ACLs. Objects owned by an extension are skipped
-- (the extension's version line covers them). Needs: psql -X -At -q, session TimeZone UTC (set below).
set timezone = 'UTC';
set extra_float_digits = 1;

-- database-level settings (ALTER DATABASE ... SET, e.g. search_path = public, extensions) and encoding: pg_dump keeps
-- them only for pg_restore --create, so a restore that loses them must not pass
select concat_ws(E'\t', 'database', pg_encoding_to_char(d.encoding), d.datcollate, d.datctype)
from pg_database d where d.datname = current_database();
select concat_ws(E'\t', 'dbsetting', coalesce(r.rolname, '*'), array_to_string(array(select x from unnest(s.setconfig) x order by 1), ','))
from pg_db_role_setting s join pg_database d on d.oid = s.setdatabase left join pg_roles r on r.oid = s.setrole
where d.datname = current_database() order by 1;

select concat_ws(E'\t', 'extension', e.extname, e.extversion, n.nspname)
from pg_extension e join pg_namespace n on n.oid = e.extnamespace order by e.extname;

-- schema privileges by meaning, not by ACL text: who gets which privilege. The owner of `public` is agos_admin on an old
-- server but pg_database_owner (= the database owner, the same agos_admin) on a database created since PG 15, so the
-- text differs while the access is identical; pg_database_owner is resolved to the real owner and the grantor is left
-- out. Any added, missing or changed grant still shows.
select concat_ws(E'\t', 'schema', n.nspname, coalesce((
  select string_agg(g || ':' || p, ',' order by g)
  from (select case when a.grantee = 0 then 'PUBLIC'
                    when a.grantee = 'pg_database_owner'::regrole then (select pg_get_userbyid(datdba) from pg_database where datname = current_database())
                    else pg_get_userbyid(a.grantee) end as g,
               string_agg(a.privilege_type, '+' order by a.privilege_type) as p
        from aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a group by 1) x), ''))
from pg_namespace n
where n.nspname !~ '^pg_' and n.nspname <> 'information_schema' order by n.nspname;

select concat_ws(E'\t', 'role', rolname, rolcanlogin, rolbypassrls, rolinherit, rolsuper)
from pg_roles where rolname !~ '^pg_' order by rolname;

select concat_ws(E'\t', 'member', r.rolname, m.rolname, a.inherit_option)
from pg_auth_members a join pg_roles r on r.oid = a.roleid join pg_roles m on m.oid = a.member
where r.rolname !~ '^pg_' and m.rolname !~ '^pg_' order by 1;

select concat_ws(E'\t', 'relation', format('%I.%I', n.nspname, c.relname), c.relkind, c.relrowsecurity,
                 c.relforcerowsecurity, coalesce(array_to_string(array(select x::text from unnest(c.relacl) x order by 1), ','), ''))
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where c.relkind in ('r', 'p', 'v', 'm', 'S', 'f') and n.nspname !~ '^pg_' and n.nspname <> 'information_schema'
  and not exists (select 1 from pg_depend d where d.classid = 'pg_class'::regclass and d.objid = c.oid and d.deptype = 'e')
order by 1;

select concat_ws(E'\t', 'index', format('%I.%I', n.nspname, t.relname), i.relname, md5(pg_get_indexdef(x.indexrelid)))
from pg_index x join pg_class i on i.oid = x.indexrelid join pg_class t on t.oid = x.indrelid
join pg_namespace n on n.oid = t.relnamespace
where n.nspname !~ '^pg_' and n.nspname <> 'information_schema'
  and not exists (select 1 from pg_depend d where d.classid = 'pg_class'::regclass and d.objid = t.oid and d.deptype = 'e')
order by 1;

select concat_ws(E'\t', 'constraint', format('%I.%I', n.nspname, t.relname), c.conname, c.contype, md5(pg_get_constraintdef(c.oid)))
from pg_constraint c join pg_class t on t.oid = c.conrelid join pg_namespace n on n.oid = t.relnamespace
where n.nspname !~ '^pg_' and n.nspname <> 'information_schema'
  and not exists (select 1 from pg_depend d where d.classid = 'pg_class'::regclass and d.objid = t.oid and d.deptype = 'e')
order by 1;

select concat_ws(E'\t', 'policy', format('%I.%I', schemaname, tablename), policyname, md5(concat_ws('|', permissive, roles::text, cmd, qual, with_check)))
from pg_policies order by 1;

select concat_ws(E'\t', 'function', format('%I.%I(%s)', n.nspname, p.proname, pg_get_function_identity_arguments(p.oid)),
                 md5(pg_get_functiondef(p.oid)), coalesce(array_to_string(array(select x::text from unnest(p.proacl) x order by 1), ','), ''))
from pg_proc p join pg_namespace n on n.oid = p.pronamespace
where n.nspname !~ '^pg_' and n.nspname <> 'information_schema' and p.prokind in ('f', 'p', 'w')
  and not exists (select 1 from pg_depend d where d.classid = 'pg_proc'::regclass and d.objid = p.oid and d.deptype = 'e')
order by 1;

select concat_ws(E'\t', 'sequence', format('%I.%I', schemaname, sequencename), coalesce(last_value::text, 'unset'))
from pg_sequences where schemaname !~ '^pg_' order by 1;

-- exact rows and a content hash per table, from the row text sorted (vector columns included)
select format($q$select concat_ws(E'\t', 'rows', %L, count(*), coalesce(md5(string_agg(t::text, E'\n' order by t::text)), '-')) from %s t$q$,
              format('%I.%I', n.nspname, c.relname), format('%I.%I', n.nspname, c.relname))
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where c.relkind in ('r', 'p') and n.nspname !~ '^pg_' and n.nspname <> 'information_schema'
  and not exists (select 1 from pg_depend d where d.classid = 'pg_class'::regclass and d.objid = c.oid and d.deptype = 'e')
order by n.nspname, c.relname
\gexec
