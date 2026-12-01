"""A throwaway Postgres + PostgREST for tests, started as child processes so a test can stop and restart them
(database outage, reconnect). Production uses the same PostgREST version (12.2.3) behind a gateway that serves it
under /rest/v1; a small proxy here does the same, so app/store.py and app/tg_state.py run unchanged.

Binaries: AGOS_IT_PG_BIN (directory with initdb/pg_ctl/psql; default: newest /usr/lib/postgresql/*/bin) and
AGOS_IT_POSTGREST_BIN (default: `postgrest` on PATH). Missing binaries skip the tests, unless AGOS_REQUIRE_PG_IT=1
(CI), where they fail.
"""
from __future__ import annotations

import base64
import glob
import hashlib
import hmac
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def binaries() -> tuple[str | None, str | None]:
    pg = os.environ.get("AGOS_IT_PG_BIN")
    if not pg:
        found = sorted(glob.glob("/usr/lib/postgresql/*/bin/initdb"), key=lambda p: int(p.split("/")[4]))
        pg = os.path.dirname(found[-1]) if found else None
    rest = os.environ.get("AGOS_IT_POSTGREST_BIN") or shutil.which("postgrest")
    if pg and not os.path.exists(os.path.join(pg, "initdb")):
        pg = None
    return pg, rest


def _jwt(secret: str, role: str) -> str:
    b = lambda d: base64.urlsafe_b64encode(d).rstrip(b"=").decode()  # noqa: E731
    head = b(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b(json.dumps({"role": role}).encode())
    sig = b(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


class Stack:
    def __init__(self, work: str):
        self.pg_bin, self.rest_bin = binaries()
        self.work = work
        self.data = os.path.join(work, "pgdata")
        self.pg_port, self.rest_port, self.proxy_port = _free_port(), _free_port(), _free_port()
        self.jwt_secret = secrets.token_hex(32)
        self.key = _jwt(self.jwt_secret, "service_role")  # the app's "service key" (built at run time)
        self.rest = None
        self.proxy = None

    # ---------------------------------------------------------- postgres
    def _pg(self, name: str) -> str:
        return os.path.join(self.pg_bin, name)

    def init(self) -> None:
        subprocess.run([self._pg("initdb"), "-D", self.data, "-U", "agos_admin", "--auth=trust", "-E", "UTF8"],
                       check=True, capture_output=True)
        self.start_pg()
        self.psql("create database agos", db="postgres")
        self.migrate("001_baseline.sql")
        self.migrate("002_memory_provenance.sql")
        # the roles PostgREST uses with the service key, as on Supabase-style setups: RLS bypassed server-side only
        self.psql("create role service_role nologin bypassrls; create role anon nologin;"
                  "grant usage on schema public to service_role;"
                  "grant all on all tables in schema public to service_role;"
                  "alter default privileges in schema public grant all on tables to service_role;")

    def init_bare(self) -> None:
        """An empty server (no database, no role but the superuser agos_admin): the target of a restore test."""
        subprocess.run([self._pg("initdb"), "-D", self.data, "-U", "agos_admin", "--auth=trust", "-E", "UTF8"],
                       check=True, capture_output=True)
        self.start_pg()

    def env(self) -> dict:
        """libpq environment for command-line tools (pg_dump, deploy scripts) pointed at this server."""
        return {"PGHOST": "127.0.0.1", "PGPORT": str(self.pg_port), "PGUSER": "agos_admin", "PGDATABASE": "agos",
                "PATH": f"{self.pg_bin}:{os.environ.get('PATH', '')}"}

    def start_pg(self) -> None:
        subprocess.run([self._pg("pg_ctl"), "-D", self.data, "-w", "-l", os.path.join(self.work, "pg.log"), "-o",
                        f"-p {self.pg_port} -k {self.work} -c listen_addresses=127.0.0.1", "start"],
                       check=True, capture_output=True)

    def stop_pg(self) -> None:
        subprocess.run([self._pg("pg_ctl"), "-D", self.data, "-m", "immediate", "-w", "stop"], capture_output=True)

    def psql(self, sql: str | None = None, file: str | None = None, db: str = "agos") -> str:
        cmd = [self._pg("psql"), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-p", str(self.pg_port),
               "-U", "agos_admin", "-d", db]
        cmd += ["-f", file] if file else ["-c", sql]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"psql failed: {r.stderr.strip()[:500]}")
        return r.stdout.strip()

    def migrate(self, name: str) -> str:
        return self.psql(file=os.path.join(ROOT, "migrations", name))

    # ---------------------------------------------------------- postgrest + /rest/v1 proxy
    def start_rest(self) -> None:
        conf = os.path.join(self.work, "postgrest.conf")
        with open(conf, "w") as f:
            f.write(f'db-uri = "postgres://agos_admin@127.0.0.1:{self.pg_port}/agos"\n'
                    f'db-schemas = "public"\ndb-anon-role = "anon"\njwt-secret = "{self.jwt_secret}"\n'
                    f'server-host = "127.0.0.1"\nserver-port = {self.rest_port}\n')
        self.rest = subprocess.Popen([self.rest_bin, conf], stdout=open(os.path.join(self.work, "rest.log"), "w"),
                                     stderr=subprocess.STDOUT)
        self.wait_ready()
        if not self.proxy:
            self._start_proxy()

    def wait_ready(self, table: str = "runs", timeout: float = 30) -> None:
        end = time.time() + timeout
        while time.time() < end:
            try:
                r = httpx.get(f"http://127.0.0.1:{self.rest_port}/{table}?limit=1",
                              headers={"Authorization": f"Bearer {self.key}"}, timeout=2)
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        raise RuntimeError("postgrest not ready")

    def wait_status(self, table: str, status: int, timeout: float = 20, stable: float = 1.0) -> None:
        """Until PostgREST answers `status` for `table` continuously for `stable` seconds: its schema cache reload
        after a drop + create is asynchronous and was seen to flip back once right after the first good answer."""
        end, since = time.time() + timeout, None
        while time.time() < end:
            try:
                ok = self.get(table).status_code == status
            except httpx.HTTPError:
                ok = False
            since = (since or time.time()) if ok else None
            if since and time.time() - since >= stable:
                return
            time.sleep(0.1)
        raise RuntimeError(f"{table} never answered {status}")

    def get(self, table: str, params: str = "limit=1") -> httpx.Response:
        return httpx.get(f"{self.url}/rest/v1/{table}?{params}", headers={"Authorization": f"Bearer {self.key}",
                                                                          "apikey": self.key}, timeout=5)

    def _start_proxy(self) -> None:
        upstream = f"http://127.0.0.1:{self.rest_port}"

        class H(BaseHTTPRequestHandler):
            def _go(self):
                path = self.path[len("/rest/v1"):] if self.path.startswith("/rest/v1") else self.path
                n = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(n) if n else None
                hdr = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length")}
                try:
                    r = httpx.request(self.command, upstream + path, headers=hdr, content=body, timeout=15)
                except httpx.HTTPError:
                    self.send_response(502)
                    self.end_headers()
                    return
                self.send_response(r.status_code)
                for k, v in r.headers.items():
                    if k.lower() in ("content-type", "content-range"):
                        self.send_header(k, v)
                self.send_header("content-length", str(len(r.content)))
                self.end_headers()
                try:
                    self.wfile.write(r.content)
                except (BrokenPipeError, ConnectionResetError):  # the client gave up (cancelled run task)
                    pass
            do_GET = do_POST = do_PATCH = do_DELETE = _go

            def log_message(self, *a):
                pass
        class Srv(ThreadingHTTPServer):
            request_queue_size = 256  # the default (5) resets connections under the concurrency tests' bursts
            daemon_threads = True
        self.proxy = Srv(("127.0.0.1", self.proxy_port), H)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.proxy_port}"

    def stop(self) -> None:
        if self.proxy:
            self.proxy.shutdown()
        if self.rest:
            self.rest.terminate()
            self.rest.wait(10)
        self.stop_pg()
