#!/usr/bin/env bash
# P1-1 production evidence for the owner. Run on the server from /opt/agos-project (compose project "agos").
#
#   sudo bash deploy/p1_1_verify.sh storage   # read-only, before or without migration 003
#   sudo bash deploy/p1_1_verify.sh grants    # read-only, only AFTER the owner has applied 003
#   sudo bash deploy/p1_1_verify.sh probe     # writes + deletes ONE throw-away row "probe:<ms>", only after 003
#
# Nothing here restarts a container, changes a setting or touches a production row (the probe row is created and
# deleted by the app itself and expires in 10 minutes in any case). No secret is printed: only mount points,
# role names, privileges and the app's JSON receipt. Every run writes its output and its sha256 to
# ./receipts/p1_1_<step>_<UTC>.txt so the result can be attached to the PR as a verifiable receipt.
set -euo pipefail
cd "${AGOS_DIR:-/opt/agos-project}"
STEP="${1:-}"
APP="${AGOS_APP_SERVICE:-app}"
DB="${AGOS_DB_SERVICE:-db}"
REST="${AGOS_REST_SERVICE:-rest}"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p receipts
OUT="receipts/p1_1_${STEP:-none}_${TS}.txt"
dc() { docker compose -p agos "$@"; }

storage() {
  local cid
  cid="$(dc ps -q "$APP")"
  echo "## container"; docker inspect "$cid" --format '{{.Name}} image={{.Config.Image}} started={{.State.StartedAt}}'
  echo "## mounts (docker inspect)"; docker inspect "$cid" --format '{{json .Mounts}}'
  echo "## env AGOS_TG_STATE_PATH / AGOS_VAULT_PATH (paths only)"
  dc exec -T "$APP" sh -c 'echo "AGOS_TG_STATE_PATH=${AGOS_TG_STATE_PATH:-<unset>}"; echo "AGOS_VAULT_PATH=${AGOS_VAULT_PATH:-<unset>}"'
  local dir
  dir="$(dc exec -T "$APP" python -c 'import os; from app import tg_state; print(os.path.dirname(tg_state.sqlite_path()))')"
  echo "## findmnt -T $dir (inside the app container)"
  dc exec -T "$APP" sh -c "findmnt -T '$dir' || cat /proc/self/mountinfo | grep -F ' $dir ' || true"
  echo "## writable by the app user"
  dc exec -T "$APP" sh -c "id; test -w '$dir' && echo writable=yes || echo writable=NO"
  echo "## /api/admin/health -> telegram_state (owner diagnostics; the admin code is read inside the container, never printed)"
  dc exec -T "$APP" python -c 'import json, os, urllib.request; rq = urllib.request.Request("http://127.0.0.1:%s/api/admin/health" % os.environ.get("PORT", "8000"), headers={"X-Admin-Code": os.environ["AGOS_ADMIN_CODE"]}); h = json.load(urllib.request.urlopen(rq, timeout=10)); print(json.dumps(h.get("telegram_state"), ensure_ascii=False))'
}

grants() {
  echo "## PostgREST anon role (db-anon-role)"
  # the PostgREST image has no shell, so read the one variable from the container config (no other value printed)
  local rid line
  rid="$(dc ps -q "$REST")"
  line="$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$rid" | grep '^PGRST_DB_ANON_ROLE=' || true)"
  echo "${line:-PGRST_DB_ANON_ROLE=<unset>}"
  echo "## table, RLS, policies"
  dc exec -T "$DB" psql -U agos_admin -d agos -X -At -c "select 'table=' || coalesce(to_regclass('public.telegram_state')::text, 'MISSING'),
    'rls=' || (select relrowsecurity from pg_class where oid = 'public.telegram_state'::regclass),
    'policies=' || (select count(*) from pg_policies where schemaname = 'public' and tablename = 'telegram_state')"
  echo "## grants on public.telegram_state"
  dc exec -T "$DB" psql -U agos_admin -d agos -X -At -c "select grantee || ': ' || string_agg(privilege_type, ',' order by privilege_type)
    from information_schema.role_table_grants where table_schema = 'public' and table_name = 'telegram_state' group by grantee order by grantee"
  # Effective privileges: has_table_privilege counts direct grants plus everything inherited from PUBLIC and from
  # role membership. The list follows the server: Postgres 17 added MAINTAIN, which an older server rejects.
  local ver privs eff p
  ver="$(dc exec -T "$DB" psql -U agos_admin -d agos -X -At -c "show server_version_num")"
  privs="delete insert references select trigger truncate update"
  [ "$ver" -ge 170000 ] && privs="delete insert maintain references select trigger truncate update"
  eff="concat_ws(','"
  for p in $privs; do
    eff="$eff, case when has_table_privilege(r.oid, 'public.telegram_state', '$p') then upper('$p') end"
  done
  eff="$eff)"
  echo "## effective privileges per role (has_table_privilege: direct + PUBLIC + membership), server_version_num=$ver"
  echo "## checked: $privs"
  dc exec -T "$DB" psql -U agos_admin -d agos -X -At -c "select r.rolname || ' bypassrls=' || r.rolbypassrls
    || ' effective=' || coalesce(nullif($eff, ''), 'none')
    from pg_roles r where r.rolname in ('service_role', 'anon', 'authenticated', 'authenticator') order by 1"
  # Each membership edge carries whether privileges flow through it: on Postgres 16+ that is the grant's own
  # inherit_option; before 16 it is the member role's rolinherit. A chain inherits only if every edge does
  # (has_table_privilege above already applies this; the line below shows why).
  local inh
  if [ "$ver" -ge 160000 ]; then inh="a.inherit_option"; else inh="(select rolinherit from pg_roles x where x.oid = a.member)"; fi
  echo "## role memberships (transitive; inherit=yes means the granted role's privileges reach the member)"
  dc exec -T "$DB" psql -U agos_admin -d agos -X -At -c "with recursive m(member, granted, inh) as (
      select r.oid, a.roleid, $inh from pg_roles r join pg_auth_members a on a.member = r.oid
      where r.rolname in ('service_role', 'anon', 'authenticated', 'authenticator')
      union select m.member, a.roleid, m.inh and $inh from m join pg_auth_members a on a.member = m.granted)
    select coalesce(string_agg(pg_get_userbyid(member) || ' <- ' || pg_get_userbyid(granted)
      || ' inherit=' || case when inh then 'yes' else 'no' end, '; '
      order by pg_get_userbyid(member), pg_get_userbyid(granted)), 'none')
    from (select member, granted, bool_or(inh) as inh from m group by member, granted) m"
  echo "## verdict (yes = as required; NO = a privilege the migration does not allow, or a missing role)"
  dc exec -T "$DB" psql -U agos_admin -d agos -X -At -c "with w(rolname, want) as (values
      ('service_role', 'DELETE,INSERT,SELECT,UPDATE'), ('anon', ''), ('authenticated', ''))
    select 'verdict ' || w.rolname || '=' || case when r.oid is null then 'MISSING'
      when $eff = w.want then 'yes' else 'NO effective=' || coalesce(nullif($eff, ''), 'none') end
    from w left join pg_roles r on r.rolname = w.rolname order by w.rolname"
  echo "## full ACL of public.telegram_state (every grantee and privilege, MAINTAIN included on Postgres 17+)"
  dc exec -T "$DB" psql -U agos_admin -d agos -X -At -c "select case when a.grantee = 0 then 'PUBLIC' else pg_get_userbyid(a.grantee) end
    || ': ' || string_agg(a.privilege_type, ',' order by a.privilege_type)
    from pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
    where c.oid = 'public.telegram_state'::regclass group by a.grantee order by 1"
  echo "## privileges granted to PUBLIC (inherited by every role; must be none)"
  dc exec -T "$DB" psql -U agos_admin -d agos -X -At -c "select 'public_privileges=' || coalesce(string_agg(a.privilege_type, ',' order by a.privilege_type), 'none')
    from pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
    where c.oid = 'public.telegram_state'::regclass and a.grantee = 0"
}

probe() {
  echo "## app probe with the production configuration (write/read/update/delete one row, then gone)"
  dc exec -T "$APP" python -m app.tg_state probe
  echo "## the probe row is gone"
  dc exec -T "$DB" psql -U agos_admin -d agos -X -At -c "select 'probe_rows_left=' || count(*) from public.telegram_state where key like 'probe:%'"
}

case "$STEP" in
  storage|grants|probe) ;;
  *) echo "usage: $0 storage|grants|probe" >&2; exit 2 ;;
esac
{ echo "# P1-1 $STEP $TS host=$(hostname) commit=$(git -C app-src rev-parse HEAD 2>/dev/null || git rev-parse HEAD 2>/dev/null || echo n/a)"; "$STEP"; } 2>&1 | tee "$OUT"
sha256sum "$OUT" | tee "$OUT.sha256"
