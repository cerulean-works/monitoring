#!/usr/bin/env python3
"""Slurm metrics worker: runs on the service VM.

Receives raw Slurm JSON from agent.py (POST /ingest, gzip, bearer token),
turns it into Prometheus metrics with the same code the standalone exporter
uses, keeps one row per finished job in SQLite, and serves GET /metrics for
Prometheus.

Listeners (separate ports, so a reverse proxy can only ever reach ingest):
  --listen          POST <prefix>/ingest from agents (bearer token), GET /healthz
  --metrics-listen  GET /metrics for Prometheus, GET /healthz; internal network only
"""

import argparse
import gzip
import hmac
import io
import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slurm_exporter as se  # noqa: E402

log = logging.getLogger("slurm_worker")

MAX_BODY = 64 * 1048576          # compressed
MAX_INFLATED = 1024 * 1048576    # decompressed (sshare is ~18 MB, squeue ~8 MB)
MAX_INTERVAL = 86400             # cap on the push interval an agent may announce


class State:
    def __init__(self, args):
        self.args = args
        self.collectors = {n: cls(args) for n, cls in se.COLLECTORS.items()}
        self.ingest = {}         # (source, kind) -> [last_ts, count, bytes]
        self.rejected = {}       # reason -> count
        self.lock = threading.Lock()

    def handle(self, payload):
        meta = payload.get("meta") or {}
        kind = meta.get("kind")
        c = self.collectors.get(kind)
        if c is None:
            raise ValueError("unknown kind %r" % kind)
        t0 = time.time()
        with c.lock:  # one payload of a kind at a time; process() mutates sacct state
            text = c.process(payload.get("data") or {}, meta)
            # sacct is cumulative: always newest. Snapshots: ignore out-of-order old ones.
            collected = float(meta.get("collected_at") or time.time())
            if kind == "sacct" or collected >= c.last_success:
                c.text = text
                c.last_success = max(c.last_success, collected)
                c.push_interval = announced_interval(meta)
            c.ok = 1
            c.last_duration = time.time() - t0
        return kind

    def note(self, source, kind, nbytes):
        with self.lock:
            v = self.ingest.setdefault((source, kind), [0.0, 0, 0])
            v[0] = time.time()
            v[1] += 1
            v[2] += nbytes

    def reject(self, reason):
        with self.lock:
            self.rejected[reason] = self.rejected.get(reason, 0) + 1

    def render(self):
        now = time.time()
        live = []
        for c in self.collectors.values():
            with c.lock:
                # a snapshot is stale once two pushes are missed, and never sooner than --stale-after
                stale = max(self.args.stale_after, 2 * getattr(c, "push_interval", 0))
                fresh = c.last_success and (c.name == "sacct" or now - c.last_success <= stale)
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
        out.append(m.render())
        return "".join(out)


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

    def reply(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *a):
        log.debug("%s %s", self.address_string(), fmt % a)


def make_metrics_handler(state):
    """GET /metrics for Prometheus. Bind this listener to the internal network only."""

    class MetricsHandler(Handler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/metrics":
                self.reply(200, state.render().encode(), "text/plain; version=0.0.4; charset=utf-8")
            elif path == "/healthz":
                self.reply(200, b"ok\n")
            else:
                self.reply(404, b"not found\n")

    return MetricsHandler


def make_ingest_handler(state, token, prefix):
    """POST <prefix>/ingest from agents. The only listener a reverse proxy may route to."""
    ingest_paths = (prefix.rstrip("/") + "/ingest", "/ingest")

    class IngestHandler(Handler):
        def do_GET(self):
            if self.path.split("?")[0] == "/healthz":
                return self.reply(200, b"ok\n")
            self.reply(404, b"not found\n")

        def do_POST(self):
            if self.path.split("?")[0] not in ingest_paths:
                return self.reply(404, b"not found\n")
            if not token:
                state.reject("no_token")
                return self.reply(503, b"ingest disabled: worker has no token\n")
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth.encode(), ("Bearer " + token).encode()):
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
                kind = state.handle(payload)
            except Exception as e:
                log.warning("rejected payload from %s: %s", self.client_address[0], type(e).__name__)
                state.reject("payload")
                return self.reply(400, b"bad payload\n")
            meta = payload.get("meta") or {}
            state.note(str(meta.get("source", "?"))[:64], kind, n)
            self.reply(204)

    return IngestHandler


def read_token(path):
    """Token from --token-file, else SLURM_INGEST_TOKEN. Never logged or shown in --help."""
    if path:
        with open(path) as f:
            return f.read().strip()
    return os.environ.get(se.ENV_PREFIX + "TOKEN", "").strip()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    se.setting(p, "--listen", "0.0.0.0:9342", help="ingest listener (POST <prefix>/ingest); route the proxy here only")
    se.setting(p, "--metrics-listen", "0.0.0.0:9343", help="metrics listener (GET /metrics); internal network only")
    se.setting(p, "--token-file", "", help="file with the shared bearer token; else env %sTOKEN" % se.ENV_PREFIX)
    se.setting(p, "--prefix", "/slurm", help="path prefix the reverse proxy forwards")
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

    state = State(args)
    serve(args.metrics_listen, make_metrics_handler(state))
    serve(args.listen, make_ingest_handler(state, token, args.prefix))
    log.info("ingest on %s (%s/ingest), metrics on %s, job db %s",
             args.listen, args.prefix.rstrip("/"), args.metrics_listen, args.job_db or "off")
    threading.Event().wait()


if __name__ == "__main__":
    main()
