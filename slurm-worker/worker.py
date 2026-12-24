#!/usr/bin/env python3
"""Slurm metrics worker: runs on the service VM.

Receives raw Slurm JSON from agent.py (POST /ingest, gzip, bearer token),
turns it into Prometheus metrics with the same code the standalone exporter
uses, keeps one row per finished job in SQLite, and serves GET /metrics for
Prometheus. With a snapshot token it also keeps the latest squeue, sinfo, qos
and wallet payloads as pushed and a small per-partition summary of free CPUs and
GPUs made from the latest nodes payload, serves them to internal readers
(GET /snapshot/<kind>), and pages through the finished jobs in SQLite (GET /jobs/finished).

It also relays Canopy's Job Details requests (one `sacct -j <id>`) to the agent: Canopy
queues {jobId, level}, the agent long-polls for them and posts the verbatim result back.

Listeners (separate ports, so a reverse proxy can only ever reach ingest):
  --listen          POST <prefix>/ingest from agents (bearer token), GET /healthz,
                    GET <prefix>/jobdetails/pending (agent long poll, bearer token)
  --metrics-listen  GET /metrics for Prometheus, GET /healthz,
                    GET /snapshot/<kind>, POST /jobdetails, GET /jobdetails/<id>,
                    GET /jobs/finished (snapshot token); internal network only
"""

import argparse
import gzip
import hmac
import io
import json
import logging
import os
import secrets
import select
import socket
import sys
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slurm_exporter as se  # noqa: E402

log = logging.getLogger("slurm_worker")

MAX_BODY = 64 * 1048576          # compressed
MAX_INFLATED = 1024 * 1048576    # decompressed (sshare is ~18 MB, squeue ~8 MB)
MAX_INTERVAL = 86400             # cap on the push interval an agent may announce
SNAPSHOT_KINDS = ("squeue", "sinfo", "qos", "wallet", "partitions")  # GET /snapshot/<kind>; others 404
# Snapshots derived from another kind: only the small result is kept, never that kind's payload.
DERIVED_SNAPSHOTS = {"partitions": "nodes"}


class State:
    def __init__(self, args, keep_snapshots=False):
        self.args = args
        self.collectors = {n: cls(args) for n, cls in se.COLLECTORS.items()}
        self.keep_snapshots = keep_snapshots
        self.snapshots = {}      # kind -> raw payload bytes of the newest accepted snapshot
        self.derive_failed = {}  # derived kind -> True while its last derivation failed
        self.ingest = {}         # (source, kind) -> [last_ts, count, bytes]
        self.rejected = {}       # reason -> count
        self.lock = threading.Lock()
        self.jobs = JobQueue()

    def handle(self, payload, raw=None):
        meta = payload.get("meta") or {}
        kind = meta.get("kind")
        if kind == se.JOBDETAILS:
            self.jobs.complete(payload.get("data"))
            return kind
        c = self.collectors.get(kind)
        if c is None:
            raise ValueError("unknown kind %r" % kind)
        t0 = time.time()
        with c.lock:  # one payload of a kind at a time; process() mutates sacct state
            text = c.process(payload.get("data") or {}, meta)
            # sacct is cumulative: always newest. Snapshots: ignore out-of-order old ones.
            collected = float(meta.get("collected_at") or time.time())
            if kind == "sacct" or collected >= c.last_success:
                derived = self.derive(kind, payload, collected) if self.keep_snapshots else {}
                c.text = text
                c.last_success = max(c.last_success, collected)
                c.push_interval = announced_interval(meta)
                if self.keep_snapshots and raw is not None and kind in SNAPSHOT_KINDS:
                    self.snapshots[kind] = raw
                for k, body in derived.items():
                    if body is None:
                        self.snapshots.pop(k, None)  # readers get 503, never old figures
                    else:
                        self.snapshots[k] = body
            c.ok = 1
            c.last_duration = time.time() - t0
        return kind

    def derive(self, kind, payload, collected):
        """{snapshot kind: body, or None to drop it} of the snapshots made from this payload.

        A failure here never fails the push: the payload's metrics still count, the derived
        snapshot is dropped until a payload derives cleanly, and only the first failure is logged.
        """
        out = {}
        if kind == "nodes":
            try:
                meta = payload.get("meta") or {}
                doc = {"meta": {"kind": "partitions", "collected_at": collected,
                                "source": str(meta.get("source", ""))[:64]},
                       "data": {"cluster": getattr(self.args, "cluster_name", ""),
                                "partitions": se.partition_summary(payload.get("data") or {})}}
                out["partitions"] = json.dumps(doc, separators=(",", ":")).encode()
                if self.derive_failed.pop("partitions", None):
                    log.info("partitions summary recovered")
            except Exception as e:
                out["partitions"] = None
                if not self.derive_failed.get("partitions"):
                    log.warning("partitions summary failed (%s); serving 503 until a nodes payload derives",
                                type(e).__name__)
                self.derive_failed["partitions"] = True
        return out

    def note(self, source, kind, nbytes):
        with self.lock:
            v = self.ingest.setdefault((source, kind), [0.0, 0, 0])
            v[0] = time.time()
            v[1] += 1
            v[2] += nbytes

    def reject(self, reason):
        with self.lock:
            self.rejected[reason] = self.rejected.get(reason, 0) + 1

    def job_db(self):
        """The sacct collector's SQLite store, or None without --job-db."""
        return self.collectors["sacct"].db

    def stale_after(self, c):
        """Seconds a snapshot stays current: two missed pushes, never sooner than --stale-after."""
        return max(self.args.stale_after, 2 * getattr(c, "push_interval", 0))

    def snapshot(self, kind):
        """(raw payload, collected_at, stale_after) of the newest snapshot of kind, or None."""
        c = self.collectors.get(DERIVED_SNAPSHOTS.get(kind, kind))
        if c is None or kind not in SNAPSHOT_KINDS:
            return None
        with c.lock:
            raw = self.snapshots.get(kind)
            if raw is None or not c.last_success:
                return None
            return raw, c.last_success, self.stale_after(c)

    def render(self):
        now = time.time()
        live = []
        for c in self.collectors.values():
            with c.lock:
                fresh = c.last_success and (c.name == "sacct" or now - c.last_success <= self.stale_after(c))
                c.ok = 1 if fresh else 0
                if c.last_success and not fresh:
                    # stop exposing an old snapshot as if it were current
                    c.text = ""
            if c.last_success:
                live.append(c)
        out = [se.render_all(live)]
        m = se.Metrics()
        with self.lock:
            for (source, kind), (ts, n, b) in self.ingest.items():
                l = {"source": source, "kind": kind}
                m.add("slurm_worker_last_ingest_timestamp_seconds", round(ts, 3), l, "Last payload received from an agent")
                m.add("slurm_worker_ingest_total", n, l, "Payloads received", "counter")
                m.add("slurm_worker_ingest_bytes_total", b, l, "Compressed bytes received", "counter")
            for reason, n in self.rejected.items():
                m.add("slurm_worker_rejected_total", n, {"reason": reason}, "Rejected ingest requests", "counter")
        out.append(self.jobs.render(m))
        out.append(m.render())
        return "".join(out)


class Conflict(Exception):
    """A Job Details result that does not answer a request the worker is waiting on."""


class PeerGone(Exception):
    """The agent behind a long poll closed its connection; nothing was claimed for it."""


def peer_closed(sock):
    """True when the client has closed or reset the connection (it can no longer get an answer)."""
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        if not readable:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""  # readable with no data: FIN received
    except (OSError, ValueError):
        return True


def rfc3339(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None


class JobRequest:
    __slots__ = ("id", "job_id", "level", "state", "created", "claimed", "finished", "result", "error")

    def __init__(self, rid, job_id, level, now):
        self.id, self.job_id, self.level = rid, job_id, level
        self.state, self.created, self.claimed, self.finished = "queued", now, 0.0, 0.0
        self.result, self.error = None, None

    def doc(self):
        r = self.result or {}
        return {"requestId": self.id, "jobId": self.job_id, "level": self.level, "state": self.state,
                "exit": r.get("exit"), "stdout": r.get("stdout", ""), "stderr": r.get("stderr", ""),
                "timedOut": bool(r.get("timedOut")), "truncated": bool(r.get("truncated")),
                "fields": r.get("fields"), "collectedAt": rfc3339(r.get("finishedAt")), "error": self.error}


class JobQueue:
    """Job Details requests from Canopy, claimed by the agent's long poll. Memory only, FIFO.

    queued --claim--> running --result--> done
       |                 '--lease over--> failed (agent_timeout)
       '--not claimed in time--> expired
    Finished requests stay readable for result_ttl, then 404.
    """
    MAX_QUEUE = 32          # queued + running
    REQUEST_TTL = 30        # seconds a request may wait to be claimed
    LEASE = 45              # seconds a claimed request may take
    RESULT_TTL = 120        # seconds a finished request stays readable
    MAX_RESULTS = 64        # finished requests kept
    AGENT_ONLINE = 60       # an agent that polled this recently is online
    MAX_POLLS = 4           # concurrent long polls
    MAX_CLAIM = 4           # requests handed out per poll
    MAX_WAIT = 25           # seconds a poll is held (proxy timeouts are ~100 s)
    PEER_CHECK = 1          # seconds between checks that a held poll's client is still connected
    BUCKETS = (0.5, 1, 2, 5, 10, 20, 30, 45, 60)

    def __init__(self):
        self.cond = threading.Condition()
        self.requests = {}      # id -> JobRequest (every state)
        self.queue = deque()    # ids of queued requests, oldest first
        self.inflight = {}      # (job_id, level) -> id while queued or running
        self.polls = 0
        self.last_poll = 0.0
        self.counts = {}        # result -> count
        self.durations = se.Metrics()

    def _count(self, result):
        self.counts[result] = self.counts.get(result, 0) + 1

    def _finish(self, r, state, now, error=None):
        r.state, r.finished, r.error = state, now, error
        self.inflight.pop((r.job_id, r.level), None)
        self._count(state if error is None else error)
        if state == "done":
            self.durations.observe("slurm_worker_jobdetails_duration_seconds", now - r.created, self.BUCKETS,
                                   help="Seconds from a Job Details request to its result")

    def _expire(self, now):
        while self.queue and now - self.requests[self.queue[0]].created > self.REQUEST_TTL:
            self._finish(self.requests[self.queue.popleft()], "expired", now, "expired")
        finished = []
        for r in list(self.requests.values()):
            if r.state == "running" and now - r.claimed > self.LEASE:
                self._finish(r, "failed", now, "agent_timeout")
            if r.state not in ("queued", "running"):
                if now - r.finished > self.RESULT_TTL:
                    del self.requests[r.id]
                else:
                    finished.append(r)
        finished.sort(key=lambda r: r.finished)
        for r in finished[:max(len(finished) - self.MAX_RESULTS, 0)]:
            del self.requests[r.id]

    def agent_online(self, now):
        return self.polls > 0 or now - self.last_poll <= self.AGENT_ONLINE

    def submit(self, job_id, level):
        """(HTTP status, body) for POST /jobdetails."""
        if not se.valid_job_id(job_id):
            return 400, {"error": "invalid_job_id"}
        if not se.valid_level(level):
            return 400, {"error": "invalid_level"}
        now = time.time()
        with self.cond:
            self._expire(now)
            rid = self.inflight.get((job_id, level))
            if rid:
                return 200, {"requestId": rid, "state": self.requests[rid].state}
            if not self.agent_online(now):
                self._count("agent_offline")
                return 503, {"error": "agent_offline"}
            if len(self.inflight) >= self.MAX_QUEUE:
                self._count("queue_full")
                return 429, {"error": "queue_full"}
            rid = secrets.token_hex(16)
            self.requests[rid] = JobRequest(rid, job_id, level, now)
            self.queue.append(rid)
            self.inflight[(job_id, level)] = rid
            self.cond.notify_all()
            return 202, {"requestId": rid, "state": "queued"}

    def get(self, rid):
        with self.cond:
            self._expire(time.time())
            r = self.requests.get(rid)
            return r.doc() if r else None

    def claim(self, wait, limit, gone=None):
        """Up to limit of the oldest queued requests, waiting up to wait seconds for one.

        None when MAX_POLLS polls are already waiting. gone() says whether the polling client has
        disconnected (an agent restarted mid-poll): it is checked every PEER_CHECK seconds and right
        before claiming, and a gone client raises PeerGone without claiming anything, so a request
        is never leased to a connection that can no longer receive it.
        """
        deadline = time.time() + wait
        with self.cond:
            if self.polls >= self.MAX_POLLS:
                return None
            self.polls += 1
            try:
                while True:
                    now = time.time()
                    if gone is not None and gone():
                        raise PeerGone()
                    self.last_poll = now
                    self._expire(now)
                    if self.queue or now >= deadline:
                        break
                    self.cond.wait(min(deadline - now, self.PEER_CHECK))
                out = []
                while self.queue and len(out) < limit:
                    r = self.requests[self.queue.popleft()]
                    r.state, r.claimed = "running", now
                    out.append({"requestId": r.id, "jobId": r.job_id, "level": r.level})
                return out
            finally:
                self.polls -= 1

    def unclaim(self, ids):
        """Put requests whose delivery to the agent failed back at the head of the queue, in order."""
        with self.cond:
            for rid in reversed(ids):
                r = self.requests.get(rid)
                if r is not None and r.state == "running" and r.result is None:
                    r.state, r.claimed = "queued", 0.0
                    self.queue.appendleft(rid)
            self.cond.notify_all()

    def complete(self, data):
        """Store the agent's result for a running request; Conflict if nobody is waiting for it."""
        if not isinstance(data, dict):
            raise ValueError("result is not an object")
        rid = data.get("requestId")
        exit_code = data.get("exit")
        if not (isinstance(rid, str) and isinstance(data.get("stdout"), str)
                and isinstance(data.get("stderr"), str) and isinstance(data.get("fields"), str)
                and (exit_code is None or (isinstance(exit_code, int) and not isinstance(exit_code, bool)))):
            raise ValueError("malformed result")
        stdout, cut_out = se.cap_text(data["stdout"], se.JOBDETAILS_MAX_STDOUT)
        stderr, cut_err = se.cap_text(data["stderr"], se.JOBDETAILS_MAX_STDERR)
        try:
            finished_at = float(data.get("finishedAt") or 0)
        except (TypeError, ValueError):
            finished_at = 0.0
        now = time.time()
        with self.cond:
            self._expire(now)
            r = self.requests.get(rid)
            if r is None or r.state != "running" or r.job_id != data.get("jobId") or r.level != data.get("level"):
                raise Conflict()
            r.result = {"exit": exit_code, "stdout": stdout, "stderr": stderr, "fields": data["fields"][:2000],
                        "timedOut": bool(data.get("timedOut")),
                        "truncated": bool(data.get("truncated")) or cut_out or cut_err,
                        "finishedAt": finished_at if 0 < finished_at <= now + 300 else now}
            self._finish(r, "done", now)

    def render(self, m):
        with self.cond:
            self._expire(time.time())
            for result, n in self.counts.items():
                m.add("slurm_worker_jobdetails_requests_total", n, {"result": result},
                      "Job Details requests by outcome", "counter")
            for state in ("queued", "running"):
                m.add("slurm_worker_jobdetails_queue_depth",
                      sum(1 for r in self.requests.values() if r.state == state), {"state": state},
                      "Job Details requests waiting for or held by the agent")
            m.add("slurm_worker_jobdetails_agent_last_poll_timestamp_seconds", round(self.last_poll, 3), None,
                  "Last time the agent polled for Job Details requests")
            return self.durations.render()


def announced_interval(meta):
    """The agent's push interval for this kind in seconds, 0 if absent or invalid."""
    try:
        v = float(meta.get("interval") or 0)
    except (TypeError, ValueError):
        return 0
    return v if 0 < v <= MAX_INTERVAL else 0


class Handler(BaseHTTPRequestHandler):
    server_version = "slurm-worker"
    timeout = 30  # seconds a client may take to send its request

    def reply(self, code, body=b"", ctype="text/plain", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *a):
        log.debug("%s %s", self.address_string(), fmt % a)

    def reply_json(self, code, doc):
        self.reply(code, json.dumps(doc, separators=(",", ":")).encode(), "application/json",
                   {"Cache-Control": "no-store"})

    def authorized(self, token):
        auth = self.headers.get("Authorization", "")
        return bool(token) and hmac.compare_digest(auth.encode(), ("Bearer " + token).encode())


def query_int(path, name, default, lo, hi):
    """?name=<int> clamped to [lo, hi]; default when absent or not a number."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
    try:
        v = int(q[name][0])
    except (KeyError, IndexError, ValueError):
        return default
    return min(max(v, lo), hi)


MAX_JOBDETAILS_REQUEST = 4096  # bytes of a POST /jobdetails body


def make_metrics_handler(state, snapshot_token="", prefix="/slurm"):
    """GET /metrics for Prometheus and GET /snapshot/<kind> for internal readers.

    Bind this listener to the internal network only; the snapshot route also needs its own
    bearer token (never the agents' ingest token) and is off without one.
    """
    snapshot_paths = {}
    for kind in SNAPSHOT_KINDS:
        for p in (prefix.rstrip("/") + "/snapshot/" + kind, "/snapshot/" + kind):
            snapshot_paths[p] = kind
    jobdetails_roots = (prefix.rstrip("/") + "/jobdetails", "/jobdetails")
    finished_paths = (prefix.rstrip("/") + "/jobs/finished", "/jobs/finished")
    cluster = getattr(state.args, "cluster_name", "")

    class MetricsHandler(Handler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/metrics":
                self.reply(200, state.render().encode(), "text/plain; version=0.0.4; charset=utf-8")
            elif path == "/healthz":
                self.reply(200, b"ok\n")
            elif path in snapshot_paths:
                self.snapshot(snapshot_paths[path])
            elif path.rpartition("/")[0] in jobdetails_roots:
                self.jobdetails_get(path.rpartition("/")[2])
            elif path in finished_paths:
                self.finished()
            else:
                self.reply(404, b"not found\n")

        def do_POST(self):
            if self.path.split("?")[0] not in jobdetails_roots:
                return self.reply(404, b"not found\n")
            if not self.jobdetails_auth():
                return
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if n <= 0 or n > MAX_JOBDETAILS_REQUEST:
                return self.reply_json(400, {"error": "invalid_request"})
            try:
                doc = json.loads(self.rfile.read(n))
                if not isinstance(doc, dict):
                    raise ValueError
            except ValueError:
                return self.reply_json(400, {"error": "invalid_request"})
            code, body = state.jobs.submit(doc.get("jobId"), doc.get("level"))
            self.reply_json(code, body)

        def jobdetails_auth(self):
            if not snapshot_token:
                self.reply_json(503, {"error": "disabled"})
                return False
            if not self.authorized(snapshot_token):
                self.reply_json(401, {"error": "unauthorized"})
                return False
            return True

        def jobdetails_get(self, rid):
            if not self.jobdetails_auth():
                return
            doc = state.jobs.get(rid)
            if doc is None:
                return self.reply_json(404, {"error": "not_found"})
            self.reply_json(200, doc)

        def finished(self):
            """GET /jobs/finished?after=<seq>&limit=N: finished jobs in the order this worker stored them."""
            if not self.jobdetails_auth():
                return
            db = state.job_db()
            if db is None:
                return self.reply_json(503, {"error": "job_db_disabled"})
            after = query_int(self.path, "after", 0, 0, 2 ** 62)
            limit = query_int(self.path, "limit", se.FINISHED_LIMIT, 1, se.FINISHED_MAX_LIMIT)
            jobs = db.finished(after, limit)
            self.reply_json(200, {"cluster": cluster, "jobs": jobs, "next": jobs[-1]["seq"] if jobs else after})

        def snapshot(self, kind):
            if not snapshot_token:
                return self.reply(503, b"snapshot disabled: worker has no snapshot token\n")
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth.encode(), ("Bearer " + snapshot_token).encode()):
                return self.reply(401, b"unauthorized\n")
            snap = state.snapshot(kind)
            if snap is None:
                return self.reply(503, b"no snapshot\n")
            raw, collected, stale = snap
            age = max(time.time() - collected, 0.0)
            meta = {"X-Snapshot-Collected-At": "%.3f" % collected,
                    "X-Snapshot-Age-Seconds": "%.1f" % age,
                    "X-Snapshot-Stale-After-Seconds": "%d" % stale,
                    "Cache-Control": "no-store"}
            if age > stale:
                return self.reply(503, b"snapshot is stale\n", headers=meta)
            self.reply(200, raw, "application/json", headers=meta)

    return MetricsHandler


def make_ingest_handler(state, token, prefix):
    """POST <prefix>/ingest from agents. The only listener a reverse proxy may route to."""
    ingest_paths = (prefix.rstrip("/") + "/ingest", "/ingest")
    pending_paths = (prefix.rstrip("/") + "/jobdetails/pending", "/jobdetails/pending")

    class IngestHandler(Handler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/healthz":
                return self.reply(200, b"ok\n")
            if path in pending_paths:
                return self.pending()
            self.reply(404, b"not found\n")

        def pending(self):
            """The agent's long poll for Job Details requests."""
            if not token:
                state.reject("no_token")
                return self.reply(503, b"ingest disabled: worker has no token\n")
            if not self.authorized(token):
                state.reject("auth")
                return self.reply(401, b"unauthorized\n")
            wait = query_int(self.path, "wait", JobQueue.MAX_WAIT, 0, JobQueue.MAX_WAIT)
            limit = query_int(self.path, "max", JobQueue.MAX_CLAIM, 1, JobQueue.MAX_CLAIM)
            try:
                reqs = state.jobs.claim(wait, limit, lambda: peer_closed(self.connection))
            except PeerGone:
                log.debug("jobdetails poll from %s: client went away", self.client_address[0])
                self.close_connection = True
                return
            if reqs is None:
                return self.reply_json(429, {"error": "too_many_polls"})
            if not reqs:
                return self.reply(204)
            try:
                self.reply_json(200, {"requests": reqs})
            except OSError:
                # the agent vanished between the check and the answer: let the next poll have them
                state.jobs.unclaim([r["requestId"] for r in reqs])
                log.warning("jobdetails poll from %s: delivery failed, %d request(s) re-queued",
                            self.client_address[0], len(reqs))
                self.close_connection = True

        def do_POST(self):
            if self.path.split("?")[0] not in ingest_paths:
                return self.reply(404, b"not found\n")
            if not token:
                state.reject("no_token")
                return self.reply(503, b"ingest disabled: worker has no token\n")
            if not self.authorized(token):
                state.reject("auth")
                return self.reply(401, b"unauthorized\n")
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if n <= 0 or n > MAX_BODY:
                state.reject("size")
                return self.reply(413, b"bad size\n")
            body = self.rfile.read(n)
            try:
                if self.headers.get("Content-Encoding", "") == "gzip":
                    raw = gzip.GzipFile(fileobj=io.BytesIO(body)).read(MAX_INFLATED + 1)
                    if len(raw) > MAX_INFLATED:
                        raise ValueError("inflated body too large")
                else:
                    raw = body
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("payload is not an object")
                kind = state.handle(payload, raw)
            except Conflict:
                state.reject("jobdetails_conflict")
                return self.reply(409, b"no such running request\n")
            except Exception as e:
                log.warning("rejected payload from %s: %s", self.client_address[0], type(e).__name__)
                state.reject("payload")
                return self.reply(400, b"bad payload\n")
            meta = payload.get("meta") or {}
            state.note(str(meta.get("source", "?"))[:64], kind, n)
            self.reply(204)

    return IngestHandler


def read_token(path, env="TOKEN"):
    """Token from the file, else SLURM_INGEST_<env>. Never logged or shown in --help."""
    if path:
        with open(path) as f:
            return f.read().strip()
    return os.environ.get(se.ENV_PREFIX + env, "").strip()


def snapshot_token(path, ingest_token):
    """The snapshot readers' token, or "" (route disabled) when unset, short or the ingest token."""
    token = read_token(path, "SNAPSHOT_TOKEN")
    if not token:
        return ""
    if len(token) < 32:
        log.error("snapshot token shorter than 32 characters: snapshot route disabled")
        return ""
    if ingest_token and hmac.compare_digest(token.encode(), ingest_token.encode()):
        log.error("snapshot token equals the ingest token: snapshot route disabled")
        return ""
    return token


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    se.setting(p, "--listen", "0.0.0.0:9342", help="ingest listener (POST <prefix>/ingest); route the proxy here only")
    se.setting(p, "--metrics-listen", "0.0.0.0:9343", help="metrics listener (GET /metrics); internal network only")
    se.setting(p, "--token-file", "", help="file with the shared bearer token; else env %sTOKEN" % se.ENV_PREFIX)
    se.setting(p, "--snapshot-token-file", "",
               help="file with the bearer token for GET /snapshot/<kind> (%s) on the metrics listener; "
               "else env %sSNAPSHOT_TOKEN; empty = route disabled" % (",".join(SNAPSHOT_KINDS), se.ENV_PREFIX))
    se.setting(p, "--prefix", "/slurm", help="path prefix the reverse proxy forwards")
    se.setting(p, "--cluster-name", "", help="label GET /jobs/finished and GET /snapshot/partitions return, as given "
               "(one worker serves one cluster); empty = none")
    se.setting(p, "--stale-after", 300, se.positive_int, help="seconds before an unrefreshed snapshot is dropped; "
               "at least twice the push interval the agent announces")
    se.add_process_args(p)
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    a.collectors = ",".join(se.COLLECTORS)
    se.finish_args(p, a)
    # fields the shared collector classes read; fetching happens on the agent
    a.sacct_lookback = a.sacct_delay = a.sacct_overlap = 0
    a.sacct_accounts = ""
    a.timeout = 0
    for n in se.COLLECTORS:
        setattr(a, "%s_interval" % n, 1)
    return a


def serve(addr, handler):
    host, _, port = addr.rpartition(":")
    srv = se.ThreadingHTTPServer((host or "0.0.0.0", int(port)), handler)
    threading.Thread(target=srv.serve_forever, name="http-%s" % port, daemon=True).start()
    return srv


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    token = read_token(args.token_file)
    if len(token) < 32:
        # keep serving /metrics so a missing secret never breaks the stack it is deployed in
        log.error("no bearer token of at least 32 characters: ingest disabled")
        token = ""
    if args.job_db:
        os.makedirs(os.path.dirname(os.path.abspath(args.job_db)), exist_ok=True)

    snap_token = snapshot_token(args.snapshot_token_file, token)

    state = State(args, keep_snapshots=bool(snap_token))
    serve(args.metrics_listen, make_metrics_handler(state, snap_token, args.prefix))
    serve(args.listen, make_ingest_handler(state, token, args.prefix))
    log.info("ingest on %s (%s/ingest), metrics on %s, snapshot route %s, job db %s",
             args.listen, args.prefix.rstrip("/"), args.metrics_listen,
             "on" if snap_token else "off", args.job_db or "off")
    threading.Event().wait()


if __name__ == "__main__":
    main()
