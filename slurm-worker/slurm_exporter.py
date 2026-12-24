#!/usr/bin/env python3
"""User-space Prometheus exporter for Slurm.

Runs as an ordinary user (no root, no pip install: stdlib only, Python >= 3.6).
Collectors run in background threads on their own interval and cache their
output; a scrape of /metrics only returns the cached text, so Prometheus
never directly drives load on slurmctld / slurmdbd.

Collectors:
  squeue  - job counts / CPUs / GPUs by partition & state, pending reasons
  nodes   - node states, per-node and per-partition CPU / memory / GPU usage
  sacct   - finished-job counters (count, wait, runtime, CPU/GPU-seconds)
  sdiag   - slurmctld scheduler and RPC statistics
  sshare  - fair-share: your factor; LevelFS and shares of accounts with usage

Raw text kinds for the agent -> worker -> Canopy path (no metrics, not in the default set):
  sinfo   - Canopy's partition summary
  qos     - sacctmgr show qos / show assoc (--qos-accounts), scontrol show partition
  wallet  - NCHC's `wallet <project>` (--wallet-project)

Agent only: jobdetails - Canopy's on-demand `sacct -j <id>`, long-polled from the worker.
"""

import argparse
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

log = logging.getLogger("slurm_exporter")

GPU_TRES_RE = re.compile(r"gres/gpu(?::[^=,]+)?=(\d+)")
# gpu:H200:8(S:0-1)  /  gpu:6(IDX:0-4,7)  /  gpu:a100:2
GPU_GRES_RE = re.compile(r"(?:^|,)gpu(?::([A-Za-z0-9_.\-]+))?:(\d+)")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def num(v, default=0):
    """Unwrap Slurm's {"set":..,"infinite":..,"number":..} JSON numbers."""
    if isinstance(v, dict):
        if not v.get("set", True) or v.get("infinite"):
            return default
        return v.get("number", default)
    if v is None:
        return default
    return v


def finite(v):
    """A Slurm JSON number as a float, or None when unset, infinite or not a number."""
    v = num(v, None)
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


NO_VAL = 0xFFFFFFF0  # Slurm's NO_VAL / INFINITE sentinels sit at the top of uint32


def ts(v):
    """A unix timestamp, or 0 when unset (Slurm uses 0 or NO_VAL)."""
    v = num(v)
    return 0 if not v or v >= NO_VAL else v


def first(v, default="UNKNOWN"):
    if isinstance(v, list):
        return v[0] if v else default
    return v or default


def gpus_from_tres(s):
    if not s:
        return 0
    m = GPU_TRES_RE.findall(s)
    return sum(int(x) for x in m)


def gpus_from_gres(s):
    if not s:
        return 0
    # strip "(IDX:0-4,7)" / "(S:0-1)" groups first, they may contain commas
    s = re.sub(r"\([^)]*\)", "", s)
    return sum(int(c) for _, c in GPU_GRES_RE.findall(s))


def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def run_json(cmd, timeout):
    t0 = time.time()
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("%s exited %d: %s" % (" ".join(cmd), p.returncode,
                                                 p.stderr.strip()[:300]))
    data = json.loads(p.stdout)
    log.debug("%s took %.2fs", cmd[0], time.time() - t0)
    return data


class Metrics:
    """Tiny builder for Prometheus text exposition format."""

    def __init__(self):
        self._families = {}  # name -> [type, help, {labels_tuple: value}]

    def add(self, name, value, labels=None, help="", mtype="gauge", inc=False):
        fam = self._families.setdefault(name, [mtype, help, {}])
        key = tuple(sorted((labels or {}).items()))
        if inc:
            fam[2][key] = fam[2].get(key, 0) + value
        else:
            fam[2][key] = value

    def observe(self, name, value, buckets, labels=None, help=""):
        """Add one observation to a cumulative histogram."""
        fam = self._families.setdefault(name, ["histogram", help, {}])
        key = tuple(sorted((labels or {}).items()))
        h = fam[2].get(key)
        if h is None:
            h = fam[2][key] = {"buckets": list(buckets), "counts": [0] * len(buckets),
                               "sum": 0.0, "count": 0}
        for i, b in enumerate(h["buckets"]):
            if value <= b:
                h["counts"][i] += 1
        h["sum"] += value
        h["count"] += 1

    def render(self):
        out = []
        for name, (mtype, help, samples) in self._families.items():
            if help:
                out.append("# HELP %s %s" % (name, help))
            out.append("# TYPE %s %s" % (name, mtype))
            for key, val in samples.items():
                if mtype == "histogram":
                    base = ",".join('%s="%s"' % (k, esc(v)) for k, v in key)
                    sep = "," if base else ""
                    for b, c in zip(val["buckets"], val["counts"]):
                        out.append('%s_bucket{%s%sle="%s"} %d' % (name, base, sep, fmt(float(b)), c))
                    out.append('%s_bucket{%s%sle="+Inf"} %d' % (name, base, sep, val["count"]))
                    lb = "{%s}" % base if base else ""
                    out.append("%s_sum%s %s" % (name, lb, fmt(round(val["sum"], 3))))
                    out.append("%s_count%s %d" % (name, lb, val["count"]))
                elif key:
                    lbl = ",".join('%s="%s"' % (k, esc(v)) for k, v in key)
                    out.append("%s{%s} %s" % (name, lbl, fmt(val)))
                else:
                    out.append("%s %s" % (name, fmt(val)))
        return "\n".join(out) + "\n" if out else ""


def fmt(v):
    if isinstance(v, float):
        return repr(v)
    return str(v)


# --------------------------------------------------------------------------- #
# collectors
# --------------------------------------------------------------------------- #
class Collector:
    name = "base"

    def __init__(self, args):
        self.args = args
        self.interval = getattr(args, "%s_interval" % self.name)
        self.text = ""
        self.last_success = 0.0
        self.last_duration = 0.0
        self.ok = 0
        self.errors = 0
        self.lock = threading.Lock()

    # A run is split in two so the work can happen on different machines:
    #   fetch()   runs the Slurm command           (agent / standalone)
    #   process() turns its JSON into metrics text (worker / standalone)
    #   commit()  advances state once the data is safely delivered
    def fetch(self):  # -> (data, meta)
        raise NotImplementedError

    def process(self, data, meta):  # -> str
        raise NotImplementedError

    def commit(self, meta):
        pass

    def collect(self):  # -> str
        data, meta = self.fetch()
        text = self.process(data, meta)
        self.commit(meta)
        return text

    def run_once(self):
        t0 = time.time()
        try:
            text = self.collect()
            with self.lock:
                self.text = text
                self.ok = 1
                self.last_success = time.time()
        except Exception as e:  # keep serving last good data
            log.warning("collector %s failed: %s", self.name, e)
            with self.lock:
                self.ok = 0
                self.errors += 1
        self.last_duration = time.time() - t0

    def loop(self, stop):
        while not stop.is_set():
            self.run_once()
            stop.wait(self.interval)


# pending reasons that mean "waiting for its turn or for free resources"; others (held,
# dependency, QOS/account limits, unavailable nodes) can wait forever and would swamp the max
SCHEDULER_REASONS = {"Priority", "Resources", "None"}


def scheduler_wait(j, now):
    """Seconds since eligible time if the job waits for its turn or resources, else None."""
    if j.get("state_reason", "") not in SCHEDULER_REASONS:
        return None
    since = ts(num(j.get("eligible_time"))) or ts(num(j.get("submit_time")))
    return round(max(now - since, 0)) if since else None


def keep_max(m, name, labels, value, help):
    """Gauge holding the largest value seen; a None value still creates the series at 0."""
    fam = m._families.setdefault(name, ["gauge", help, {}])[2]
    k = tuple(sorted(labels.items()))
    fam[k] = max(fam.get(k, 0), value or 0)


class SqueueCollector(Collector):
    name = "squeue"

    def fetch(self):
        return run_json(["squeue", "--all", "--json"], self.args.timeout), {"collected_at": time.time()}

    def process(self, data, meta):
        now = meta.get("collected_at") or time.time()
        m = Metrics()
        me = self.args.user
        # priority of every pending job per partition, to rank your own pending jobs
        pend_prio = defaultdict(list)
        for j in data.get("jobs", []):
            if first(j.get("job_state")) == "PENDING":
                for p in (j.get("partition") or "").split(","):
                    pend_prio[p].append(num(j.get("priority")))
        for j in data.get("jobs", []):
            state = first(j.get("job_state"))
            part = j.get("partition", "")
            running = state in ("RUNNING", "COMPLETING", "SUSPENDED")
            tres = j.get("tres_alloc_str") if running else None
            tres = tres or j.get("tres_req_str", "")
            cpus = num(j.get("cpus"))
            gpus = gpus_from_tres(tres)
            nodes = num(j.get("node_count"))
            base = {"partition": part, "state": state}

            m.add("slurm_jobs", 1, base, "Jobs in the queue", inc=True)
            m.add("slurm_job_cpus", cpus, base, "CPUs of queued jobs (allocated if running, requested if pending)", inc=True)
            m.add("slurm_job_gpus", gpus, base, "GPUs of queued jobs (allocated if running, requested if pending)", inc=True)
            m.add("slurm_job_nodes", nodes, base, "Nodes of queued jobs", inc=True)

            if state == "PENDING":
                m.add("slurm_jobs_pending_reason", 1,
                      {"partition": part, "reason": j.get("state_reason", "")},
                      "Pending jobs by reason", inc=True)
                keep_max(m, "slurm_jobs_pending_wait_seconds_max", {"partition": part}, scheduler_wait(j, now),
                         "Longest current wait since eligible time of pending jobs whose reason "
                         "is Priority or Resources")

            if self.args.per_account:
                lbl = {"account": j.get("account", ""), "state": state}
                m.add("slurm_account_jobs", 1, lbl, "Jobs per account", inc=True)
                m.add("slurm_account_gpus", gpus, lbl, "GPUs per account", inc=True)
                m.add("slurm_account_cpus", cpus, lbl, "CPUs per account", inc=True)
            if self.args.per_user:
                lbl = {"user": j.get("user_name", ""), "state": state}
                m.add("slurm_user_jobs", 1, lbl, "Jobs per user", inc=True)
                m.add("slurm_user_gpus", gpus, lbl, "GPUs per user", inc=True)
                m.add("slurm_user_cpus", cpus, lbl, "CPUs per user", inc=True)

            acct = (j.get("account") or "").lower()
            if acct in self.args.focus_accounts:
                fl = {"account": acct, "partition": part, "state": state}
                m.add("slurm_focus_jobs", 1, fl, "Jobs of focus accounts", inc=True)
                m.add("slurm_focus_gpus", gpus, fl, "GPUs of focus-account jobs (allocated or requested)", inc=True)
                m.add("slurm_focus_cpus", cpus, fl, "CPUs of focus-account jobs (allocated or requested)", inc=True)
                ul = {"account": acct, "user": j.get("user_name", ""), "state": state}
                m.add("slurm_focus_user_jobs", 1, ul, "Jobs of focus accounts per user", inc=True)
                m.add("slurm_focus_user_gpus", gpus, ul, "GPUs of focus-account jobs per user", inc=True)
                if state == "PENDING":
                    m.add("slurm_focus_pending_reason", 1, {"account": acct, "reason": j.get("state_reason", "")},
                          "Pending focus-account jobs by reason", inc=True)
                    keep_max(m, "slurm_focus_pending_wait_seconds_max", {"account": acct}, scheduler_wait(j, now),
                             "Longest current wait since eligible time of focus-account jobs pending "
                             "for Priority or Resources")

            # Your own jobs: per-job series are fine because cardinality is small.
            if me and j.get("user_name") == me:
                lbl = {"job_id": str(j.get("job_id")), "name": j.get("name", ""),
                       "partition": part, "state": state}
                m.add("slurm_my_job_info", 1, lbl, "Info about your own jobs")
                jl = {"job_id": str(j.get("job_id"))}
                if running:
                    m.add("slurm_my_job_start_time_seconds", num(j.get("start_time")), jl,
                          "Start time of your running jobs (unix)")
                    tl = num(j.get("time_limit"))
                    if tl:
                        m.add("slurm_my_job_end_time_seconds",
                              num(j.get("start_time")) + tl * 60, jl,
                              "Time-limit expiry of your running jobs (unix)")
                else:
                    m.add("slurm_my_job_submit_time_seconds", num(j.get("submit_time")), jl,
                          "Submit time of your pending jobs (unix)")
                    prio = num(j.get("priority"))
                    m.add("slurm_my_job_priority", prio, jl, "Priority of your pending jobs")
                    p0 = (part or "").split(",")[0]
                    ahead = sum(1 for x in pend_prio.get(p0, []) if x > prio)
                    m.add("slurm_my_job_pending_ahead", ahead, dict(jl, partition=p0),
                          "Pending jobs with higher priority in the same partition")
                    m.add("slurm_my_job_pending_reason", 1, dict(jl, reason=j.get("state_reason", "")),
                          "Pending reason of your jobs")
                m.add("slurm_my_job_gpus", gpus, jl, "GPUs of your jobs")
        return m.render()


# States that keep a node out of the idle metrics (slurm_*_idle).
NODE_UNAVAILABLE = frozenset({"DOWN", "DRAIN", "FAIL", "NOT_RESPONDING", "MAINTENANCE",
                              "REBOOT_REQUESTED", "POWERED_DOWN"})
NODES_SOURCES = ("scontrol", "sinfo")


def nodes_source(v):
    if v not in NODES_SOURCES:
        raise ValueError("must be one of %s" % ", ".join(NODES_SOURCES))
    return v


def nodes_command(source="scontrol"):
    """The node list as JSON. Slurm 22.05's scontrol has no --json; its `sinfo --json` lists the
    same nodes (state as one lowercase word plus state_flags, see node_states)."""
    if source == "sinfo":
        return ["sinfo", "--all", "--json"]
    return ["scontrol", "--all", "show", "nodes", "--json"]


def node_states(n):
    """A node's state as one upper-case list, base state first, then its flags.

    scontrol --json (23.02+) gives ["MIXED", "PLANNED"]; sinfo --json on 22.05 gives
    "mixed" with the flags apart in state_flags.
    """
    st = n.get("state")
    if isinstance(st, str):
        st = [st] + [f for f in n.get("state_flags") or [] if isinstance(f, str)]
    states = [str(x).upper() for x in st or [] if x]
    return states or ["UNKNOWN"]


class NodesCollector(Collector):
    name = "nodes"

    def fetch(self):
        return run_json(nodes_command(getattr(self.args, "nodes_source", "scontrol")),
                        self.args.timeout), {"collected_at": time.time()}

    def process(self, data, meta):
        now = meta.get("collected_at") or time.time()
        m = Metrics()
        part_filter = self.args.partitions
        for n in data.get("nodes", []):
            states = node_states(n)
            base = states[0]
            flags = states[1:]
            parts = n.get("partitions") or []
            cpus = num(n.get("cpus"))
            acpus = num(n.get("alloc_cpus"))
            mem = num(n.get("real_memory"))
            amem = num(n.get("alloc_memory"))
            gpus = gpus_from_gres(n.get("gres", ""))
            agpus = gpus_from_gres(n.get("gres_used", ""))
            unavailable = bool(NODE_UNAVAILABLE & set(states))

            m.add("slurm_nodes", 1, {"state": base}, "Nodes by base state", inc=True)
            # cluster totals count each node once; partitions overlap, so their sums do not
            m.add("slurm_cluster_gpus_total", gpus, None, "GPUs in the cluster", inc=True)
            m.add("slurm_cluster_gpus_alloc", agpus, None, "Allocated GPUs in the cluster", inc=True)
            m.add("slurm_cluster_gpus_idle", 0 if unavailable else max(gpus - agpus, 0), None,
                  "Idle GPUs on available (not down/drained) nodes in the cluster", inc=True)
            m.add("slurm_cluster_cpus_total", cpus, None, "CPUs in the cluster", inc=True)
            m.add("slurm_cluster_cpus_alloc", acpus, None, "Allocated CPUs in the cluster", inc=True)
            for f in flags:
                m.add("slurm_nodes_flag", 1, {"flag": f}, "Nodes carrying a state flag (DRAIN, PLANNED, ...)", inc=True)

            if self.args.per_node:
                nl = {"node": n.get("name", "")}
                m.add("slurm_node_cpus_total", cpus, nl, "CPUs on node")
                m.add("slurm_node_cpus_alloc", acpus, nl, "Allocated CPUs on node")
                m.add("slurm_node_memory_bytes_total", mem * 1048576, nl, "Real memory on node")
                m.add("slurm_node_memory_bytes_alloc", amem * 1048576, nl, "Allocated memory on node")
                m.add("slurm_node_gpus_total", gpus, nl, "GPUs on node")
                m.add("slurm_node_gpus_alloc", agpus, nl, "Allocated GPUs on node")
                m.add("slurm_node_cpu_load", num(n.get("cpu_load")) / 100.0, nl, "CPU load average")
                m.add("slurm_node_state", 1, dict(nl, state=base,
                      flags="+".join(flags)), "Node state (info metric)")

            for p in parts:
                if part_filter and p not in part_filter:
                    continue
                pl = {"partition": p}
                m.add("slurm_partition_nodes", 1, dict(pl, state=base), "Nodes per partition by state", inc=True)
                m.add("slurm_partition_cpus_total", cpus, pl, "CPUs in partition", inc=True)
                m.add("slurm_partition_cpus_alloc", acpus, pl, "Allocated CPUs in partition", inc=True)
                m.add("slurm_partition_gpus_total", gpus, pl, "GPUs in partition", inc=True)
                m.add("slurm_partition_gpus_alloc", agpus, pl, "Allocated GPUs in partition", inc=True)
                m.add("slurm_partition_gpus_idle", 0 if unavailable else max(gpus - agpus, 0), pl,
                      "Idle GPUs on available (not down/drained) nodes in partition", inc=True)
                m.add("slurm_partition_cpus_idle", 0 if unavailable else max(cpus - acpus, 0), pl,
                      "Idle CPUs on available (not down/drained) nodes in partition", inc=True)
        return m.render()


# What GET /snapshot/partitions counts as free. A node is unusable for a new job when it carries
# any of these states (NODE_UNAVAILABLE plus the ones that hold a node back from the scheduler).
# PLANNED is apart: the backfill scheduler holds the node for a pending job, so what is free there
# goes into *_planned, not *_idle. The metrics keep NODE_UNAVAILABLE as it is.
PARTITION_UNUSABLE = NODE_UNAVAILABLE | {"RESERVED", "REBOOT_ISSUED", "POWERING_DOWN", "POWERING_UP",
                                         "POWER_DOWN", "FUTURE", "INVALID_REG", "BLOCKED",
                                         "UNKNOWN"}
# A node with less than this much memory (MiB) unallocated can take no job, so it has no free CPUs or
# GPUs. Nodes whose real_memory is at most this are taken as not tracking memory and skip the rule.
PARTITION_MIN_FREE_MEM_MB = 1024
PARTITION_FIELDS = ("nodes", "nodes_usable", "nodes_free",
                    "cpus_total", "cpus_alloc", "cpus_idle", "cpus_planned",
                    "gpus_total", "gpus_alloc", "gpus_idle", "gpus_planned",
                    "max_free_cpus_one_node", "max_free_gpus_one_node")


def count(v):
    """A Slurm JSON number as a non-negative int (0 when unset or not a number)."""
    v = num(v)
    try:
        return max(int(v), 0)
    except (TypeError, ValueError):
        return 0


def partition_summary(data):
    """Free CPUs and GPUs per partition from a node list (scontrol or 22.05 sinfo --json).

    Counts and partition names only. A node in several partitions counts in each. Every partition
    is included, whatever --partitions says.
    """
    parts = {}
    for n in data.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        states = set(node_states(n))
        usable = not (states & PARTITION_UNUSABLE)
        planned = usable and "PLANNED" in states
        cpus, acpus = count(n.get("cpus")), count(n.get("alloc_cpus"))
        # cores kept for the node itself (CoreSpec) are not in effective_cpus; 22.05 has no such field
        eff = count(n.get("effective_cpus")) if n.get("effective_cpus") is not None else cpus
        gpus = gpus_from_gres(n.get("gres") or "")
        agpus = gpus_from_gres(n.get("gres_used") or "")
        real_mem = count(n.get("real_memory"))
        mem_short = (real_mem > PARTITION_MIN_FREE_MEM_MB and
                     real_mem - count(n.get("alloc_memory")) < PARTITION_MIN_FREE_MEM_MB)
        free_cpus = free_gpus = 0
        if usable and not mem_short:
            free_cpus, free_gpus = max(eff - acpus, 0), max(gpus - agpus, 0)
        whole = usable and not planned and not mem_short and acpus == 0 and agpus == 0
        for p in n.get("partitions") or []:
            if not isinstance(p, str) or not p:
                continue
            t = parts.get(p)
            if t is None:
                t = parts[p] = dict.fromkeys(PARTITION_FIELDS, 0)
            t["nodes"] += 1
            t["nodes_usable"] += usable
            t["nodes_free"] += whole
            t["cpus_total"] += cpus
            t["cpus_alloc"] += acpus
            t["gpus_total"] += gpus
            t["gpus_alloc"] += agpus
            if planned:
                t["cpus_planned"] += free_cpus
                t["gpus_planned"] += free_gpus
            else:
                t["cpus_idle"] += free_cpus
                t["gpus_idle"] += free_gpus
                t["max_free_cpus_one_node"] = max(t["max_free_cpus_one_node"], free_cpus)
                t["max_free_gpus_one_node"] = max(t["max_free_gpus_one_node"], free_gpus)
    return parts


# RQ: a run that ended because the job was requeued (with -D sacct lists every run of a job)
FINISHED_STATES = "CA,CD,DL,F,NF,OOM,PR,TO,BF,RQ"
WAIT_BUCKETS = (60, 300, 900, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 3 * 86400, 7 * 86400)
ELAPSED_BUCKETS = (60, 300, 900, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 4 * 86400, 7 * 86400)
EFF_BUCKETS = (0.05, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0, 1.5)

# One row per run: a requeued job has one row for each time it ran, told apart by its start
# (0 for a run that never started). A database from before this layout is rebuilt on open.
JOBS_TABLE = """
CREATE TABLE IF NOT EXISTS %s (
    job_id INTEGER NOT NULL,
    array_job_id INTEGER, array_task_id INTEGER,
    name TEXT, user TEXT, account TEXT, partition TEXT, qos TEXT,
    state TEXT, exit_code INTEGER, signal TEXT,
    submit INTEGER, eligible INTEGER, start INTEGER, end INTEGER,
    wait_s INTEGER, elapsed_s INTEGER, time_limit_min INTEGER,
    nodes INTEGER, nodelist TEXT, cpus INTEGER, gpus INTEGER, mem_alloc_mb INTEGER,
    cpu_used_s REAL, max_rss_bytes INTEGER, disk_read_bytes INTEGER, disk_write_bytes INTEGER,
    cpu_eff REAL, mem_eff REAL, gpu_hours REAL,
    working_directory TEXT, submit_line TEXT,
    seq INTEGER,
    PRIMARY KEY (job_id, start)
)"""
JOB_COLUMNS = ("job_id", "array_job_id", "array_task_id", "name", "user", "account", "partition", "qos",
               "state", "exit_code", "signal", "submit", "eligible", "start", "end", "wait_s", "elapsed_s",
               "time_limit_min", "nodes", "nodelist", "cpus", "gpus", "mem_alloc_mb", "cpu_used_s",
               "max_rss_bytes", "disk_read_bytes", "disk_write_bytes", "cpu_eff", "mem_eff", "gpu_hours",
               "working_directory", "submit_line", "seq")
JOB_INDEXES = ("CREATE INDEX IF NOT EXISTS jobs_end ON jobs(end)",
               "CREATE INDEX IF NOT EXISTS jobs_user ON jobs(user)",
               "CREATE INDEX IF NOT EXISTS jobs_account ON jobs(account)",
               "CREATE UNIQUE INDEX IF NOT EXISTS jobs_seq ON jobs(seq)")
# The highest seq ever given out, so no seq is reused even after the row holding it is replaced.
JOB_META = "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
JOB_DB_SCHEMA = ";\n".join([JOBS_TABLE % "jobs", JOB_META] + list(JOB_INDEXES)) + ";\n"


def tres_list(lst, typ, name=None):
    """Sum TRES counts of a type; name matches "gpu" and "gpu:h200" but not "gpumem"."""
    tot = 0
    for x in lst or []:
        if x.get("type") != typ:
            continue
        n = x.get("name") or ""
        if name is not None and n != name and not n.startswith(name + ":"):
            continue
        tot += x.get("count", 0) or 0
    return tot


def summarize_job(j):
    """Flatten one sacct --json job (with steps) into a record."""
    t = j.get("time", {})
    alloc = (j.get("tres") or {}).get("allocated") or []
    cpus = tres_list(alloc, "cpu")
    gpus = tres_list(alloc, "gres", "gpu")
    mem_mb = tres_list(alloc, "mem")
    nnodes = tres_list(alloc, "node") or 1
    elapsed = num(t.get("elapsed"))
    st, sub, end = ts(t.get("start")), ts(t.get("submission")), ts(t.get("end"))
    if st and end and st > end:
        st = 0
    wait = max(st - sub, 0) if st and sub else 0

    cpu_ms = 0
    max_rss = 0
    rd = wr = 0
    for s in j.get("steps") or []:
        u = (s.get("tres") or {}).get("requested") or {}
        cpu_ms += tres_list(u.get("total"), "cpu")
        max_rss = max(max_rss, tres_list(u.get("max"), "mem"))
        rd += tres_list(u.get("total"), "fs", "disk")
        c = (s.get("tres") or {}).get("consumed") or {}
        wr += tres_list(c.get("total"), "fs", "disk")
    cpu_used = cpu_ms / 1000.0
    cpu_eff = cpu_used / (elapsed * cpus) if elapsed and cpus else None
    per_node_mem = mem_mb * 1048576.0 / nnodes if mem_mb else 0
    mem_eff = max_rss / per_node_mem if per_node_mem and max_rss else None

    ec = j.get("exit_code") or {}
    arr = j.get("array") or {}
    return {
        "job_id": j.get("job_id"),
        "array_job_id": num(arr.get("job_id")) or None,
        "array_task_id": num(arr.get("task_id"), None),
        "name": j.get("name", ""), "user": j.get("user", ""),
        "account": j.get("account", ""), "partition": j.get("partition", ""),
        "qos": j.get("qos", ""),
        "state": first((j.get("state") or {}).get("current")),
        "exit_code": num(ec.get("return_code")),
        "signal": ((ec.get("signal") or {}).get("name") or ""),
        "submit": sub, "eligible": ts(t.get("eligible")), "start": st, "end": end,
        "wait_s": wait, "elapsed_s": elapsed, "time_limit_min": num(t.get("limit")),
        "nodes": nnodes, "nodelist": j.get("nodes", ""), "cpus": cpus, "gpus": gpus,
        "mem_alloc_mb": mem_mb, "cpu_used_s": cpu_used, "max_rss_bytes": max_rss,
        "disk_read_bytes": rd, "disk_write_bytes": wr,
        "cpu_eff": cpu_eff, "mem_eff": mem_eff, "gpu_hours": elapsed * gpus / 3600.0,
        "working_directory": j.get("working_directory", ""),
        "submit_line": j.get("submit_line", ""),
    }


# What GET /jobs/finished returns of a row: no working directory, submit line, node list or
# efficiency figures. A fixed list, never SELECT *, so a new column is private until added here.
FINISHED_FIELDS = ("job_id", "array_job_id", "array_task_id", "name", "user", "account", "partition", "qos",
                   "state", "exit_code", "signal", "submit", "start", "end", "elapsed_s", "wait_s",
                   "nodes", "cpus", "gpus", "seq")
FINISHED_LIMIT = 500        # default page size of GET /jobs/finished
FINISHED_MAX_LIMIT = 1000   # largest page it serves


class JobDB:
    """Per-run records in SQLite: unlimited detail, no Prometheus cardinality cost.

    A run is (job_id, start): a requeued job keeps one row per run. Every write gets the next seq
    (one more than any seq given out before, kept in meta even after a row is replaced), so seq
    orders rows by when this database learned of them, never repeats, and a row written again
    (INSERT OR REPLACE) comes back with a new seq.
    """

    def __init__(self, path):
        import sqlite3
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        # SQLite's temporary files (index builds, sorts, statement journals) stay in memory: the
        # worker's container has a read-only root and no writable temp directory, only the
        # database's own directory is writable. Without this a large index build fails with
        # "disk I/O error" (it did, migrating 30887 rows on nano4).
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.lock = threading.Lock()
        with self.lock:
            self.migrate()
        self.cols = None

    def migrate(self):
        """Bring a database from any earlier version to the current layout in one transaction.

        Before seq: add the column and number the rows once, in rowid order. Before runs (job_id
        alone was the key): rebuild the table keyed by (job_id, start), keeping every row and its
        seq. Then record the highest seq, so readers' cursors stay valid and no seq is reused.
        """
        conn = self.conn
        level, conn.isolation_level = conn.isolation_level, None  # explicit BEGIN/COMMIT, DDL included
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(JOBS_TABLE % "jobs")
            conn.execute(JOB_META)
            info = conn.execute("PRAGMA table_info(jobs)").fetchall()
            if "seq" not in [r[1] for r in info]:
                conn.execute("ALTER TABLE jobs ADD COLUMN seq INTEGER")
            todo = [r[0] for r in conn.execute("SELECT rowid FROM jobs WHERE seq IS NULL ORDER BY rowid")]
            if todo:
                base = self.high_water()
                conn.executemany("UPDATE jobs SET seq=? WHERE rowid=?",
                                 [(base + i, rowid) for i, rowid in enumerate(todo, 1)])
                log.info("job db: numbered %d existing rows", len(todo))
            key = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
            if key != ["job_id", "start"]:
                self.rebuild()
            for sql in JOB_INDEXES:
                conn.execute(sql)
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seq', ?)", (self.high_water(),))
            conn.execute("COMMIT")
        except BaseException:
            # SQLite rolls back by itself after some errors (an I/O error, for one); a ROLLBACK
            # then fails and would hide the error that matters
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.isolation_level = level

    def rebuild(self):
        """Re-key an older jobs table by (job_id, start), every row and seq kept (inside migrate's transaction)."""
        conn = self.conn
        have = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        before = conn.execute("SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM jobs").fetchone()
        conn.execute("DROP TABLE IF EXISTS jobs_new")
        conn.execute(JOBS_TABLE % "jobs_new")
        cols = [c for c in JOB_COLUMNS if c in have]
        src = ["COALESCE(start, 0)" if c == "start" else c for c in cols]
        conn.execute("INSERT INTO jobs_new (%s) SELECT %s FROM jobs" % (",".join(cols), ",".join(src)))
        after = conn.execute("SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM jobs_new").fetchone()
        if after != before:
            raise RuntimeError("job db rebuild lost rows: %r -> %r" % (before, after))
        conn.execute("DROP TABLE jobs")
        conn.execute("ALTER TABLE jobs_new RENAME TO jobs")
        log.info("job db: re-keyed %d rows by (job_id, start)", before[0])

    def high_water(self):
        """The highest seq given out so far (the table's and the one recorded in meta)."""
        row = self.conn.execute("SELECT MAX(COALESCE((SELECT MAX(seq) FROM jobs), 0), "
                                "COALESCE((SELECT value FROM meta WHERE key='seq'), 0))").fetchone()
        return row[0]

    def has(self, job_id, start):
        with self.lock:
            return self.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND start=?",
                                     (job_id, start or 0)).fetchone() is not None

    def upsert(self, recs):
        if not recs:
            return
        cols = [c for c in recs[0].keys() if c != "seq"] + ["seq"]
        sql = "INSERT OR REPLACE INTO jobs (%s) VALUES (%s)" % (
            ",".join(cols), ",".join("?" * len(cols)))
        with self.lock, self.conn:
            base = self.high_water()
            self.conn.executemany(sql, [[(r[c] or 0) if c == "start" else r[c] for c in cols[:-1]] + [base + i]
                                        for i, r in enumerate(recs, 1)])
            self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seq', ?)", (base + len(recs),))

    def finished(self, after=0, limit=FINISHED_LIMIT):
        """Rows with seq > after in seq order, at most limit, as dicts of FINISHED_FIELDS only."""
        limit = min(max(int(limit), 1), FINISHED_MAX_LIMIT)
        sql = "SELECT %s FROM jobs WHERE seq > ? ORDER BY seq LIMIT ?" % ",".join(FINISHED_FIELDS)
        with self.lock:
            rows = self.conn.execute(sql, (int(after), limit)).fetchall()
        return [dict(zip(FINISHED_FIELDS, r)) for r in rows]


def sacct_finished(start, end, timeout, accounts=""):
    cmd = ["sacct", "-a", "-D", "--json", "-s", FINISHED_STATES]  # -D: every run of a requeued job
    if accounts:
        if not ACCOUNTS_RE.match(accounts):
            raise ValueError("invalid account list %r" % accounts)
        cmd += ["-A", accounts]
    cmd += [
           "-S", time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(start)),
           "-E", time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(end))]
    return run_json(cmd, timeout).get("jobs", [])


class SacctCollector(Collector):
    """Counts jobs that finished since the exporter started.

    Each run asks sacct (slurmdbd, not slurmctld) only for the window since
    the previous run, with steps for real CPU / memory usage. The window ends
    --sacct-delay seconds in the past ("late sync"): records that reach the
    DB late are still caught, and queries are small and infrequent.
    Aggregates go to Prometheus as counters / histograms; full per-job
    records optionally go to SQLite (--job-db).
    """
    name = "sacct"

    def __init__(self, args):
        super().__init__(args)
        self.since = int(time.time()) - args.sacct_delay - args.sacct_lookback
        self.counters = Metrics()
        self.seen = {}  # (job_id, start) -> end time, to dedupe runs across overlapping windows
        self.db = JobDB(args.job_db) if args.job_db else None

    def fetch(self):
        until = int(time.time()) - self.args.sacct_delay
        start = self.since - self.args.sacct_overlap
        jobs = sacct_finished(start, until, self.args.timeout, self.args.sacct_accounts)
        for j in jobs:
            j.pop("script", None)  # the full batch script: bulky and possibly sensitive
        return {"jobs": jobs}, {"start": start, "until": until, "collected_at": time.time()}

    def commit(self, meta):
        self.since = meta["until"]

    def process(self, data, meta):
        start, until = meta["start"], meta["until"]
        jobs = data.get("jobs", [])
        c = self.counters
        recs = []
        for j in jobs:
            r = summarize_job(j)
            run, end = (r["job_id"], r["start"] or 0), r["end"]  # one run of a possibly requeued job
            if not end or end < start or end > until or run in self.seen:
                continue
            if self.db and self.db.has(*run):  # e.g. re-delivered after a restart
                self.seen[run] = end
                continue
            self.seen[run] = end
            recs.append(r)
            part, state = r["partition"], r["state"]
            pl = {"partition": part}
            c.add("slurm_sacct_jobs_finished_total", 1, {"partition": part, "state": state},
                  "Jobs finished since exporter start", "counter", inc=True)
            c.add("slurm_sacct_cpu_alloc_seconds_total", r["elapsed_s"] * r["cpus"], pl,
                  "Allocated CPU-seconds of finished jobs", "counter", inc=True)
            c.add("slurm_sacct_cpu_used_seconds_total", round(r["cpu_used_s"], 3), pl,
                  "Actually used CPU-seconds (user+sys) of finished jobs", "counter", inc=True)
            c.add("slurm_sacct_gpu_alloc_seconds_total", r["elapsed_s"] * r["gpus"], pl,
                  "Allocated GPU-seconds of finished jobs", "counter", inc=True)
            c.add("slurm_sacct_disk_read_bytes_total", r["disk_read_bytes"], pl,
                  "Disk bytes read by finished jobs", "counter", inc=True)
            c.add("slurm_sacct_disk_write_bytes_total", r["disk_write_bytes"], pl,
                  "Disk bytes written by finished jobs", "counter", inc=True)
            if r["start"]:
                c.observe("slurm_sacct_job_wait_seconds", r["wait_s"], WAIT_BUCKETS, pl,
                          "Queue wait of finished jobs that started")
            if r["elapsed_s"]:
                c.observe("slurm_sacct_job_elapsed_seconds", r["elapsed_s"], ELAPSED_BUCKETS, pl,
                          "Runtime of finished jobs")
            if r["elapsed_s"] >= self.args.min_eff_runtime:
                if r["cpu_eff"] is not None:
                    c.observe("slurm_sacct_job_cpu_efficiency", r["cpu_eff"], EFF_BUCKETS, pl,
                              "used CPU time / (elapsed * allocated CPUs)")
                if r["mem_eff"] is not None:
                    c.observe("slurm_sacct_job_mem_efficiency", r["mem_eff"], EFF_BUCKETS, pl,
                              "MaxRSS / allocated memory per node")
            if self.args.per_account:
                al = {"account": r["account"]}
                c.add("slurm_sacct_account_gpu_seconds_total", r["elapsed_s"] * r["gpus"], al,
                      "Allocated GPU-seconds of finished jobs per account", "counter", inc=True)
                c.add("slurm_sacct_account_cpu_seconds_total", r["elapsed_s"] * r["cpus"], al,
                      "Allocated CPU-seconds of finished jobs per account", "counter", inc=True)
            if self.args.per_user:
                ul = {"user": r["user"]}
                c.add("slurm_sacct_user_gpu_seconds_total", r["elapsed_s"] * r["gpus"], ul,
                      "Allocated GPU-seconds of finished jobs per user", "counter", inc=True)
            acct = (r["account"] or "").lower()
            if acct in self.args.focus_accounts:
                c.add("slurm_sacct_focus_jobs_finished_total", 1, {"account": acct, "state": state},
                      "Finished jobs of focus accounts", "counter", inc=True)
                c.add("slurm_sacct_focus_user_gpu_seconds_total", r["elapsed_s"] * r["gpus"],
                      {"account": acct, "user": r["user"]},
                      "Allocated GPU-seconds of finished focus-account jobs per user", "counter", inc=True)
            if self.args.user and r["user"] == self.args.user:
                c.add("slurm_sacct_my_jobs_finished_total", 1, {"state": state},
                      "Your own finished jobs", "counter", inc=True)
        if self.db:
            self.db.upsert(recs)
        self.window_end = max(getattr(self, "window_end", 0) or 0, until)
        cutoff = until - self.args.sacct_overlap - 3600
        self.seen = {k: v for k, v in self.seen.items() if v >= cutoff}
        return c.render()


class SshareCollector(Collector):
    """Fair-share: your own associations and every account with usage."""
    name = "sshare"

    def fetch(self):
        return run_json(["sshare", "--json"], self.args.timeout), {"collected_at": time.time()}

    def process(self, data, meta):
        now = meta.get("collected_at") or time.time()
        m = Metrics()
        for s in (data.get("shares") or {}).get("shares", []):
            typ = first(s.get("type"), "")
            fs = num((s.get("fairshare") or {}).get("factor"), 0.0)
            eff = num(s.get("effective_usage"), 0.0)
            if typ == "USER" and s.get("name") == self.args.user:
                l = {"account": s.get("parent", "")}
                m.add("slurm_my_fairshare", fs, l, "Your fair-share factor per account (0..1, higher = more priority)")
                m.add("slurm_my_share_effective_usage", eff, l, "Your effective usage per account")
            elif typ == "ASSOCIATION" and (s.get("usage") or 0) > 0:
                # Slurm computes FairShare (factor) only for USER rows; on an account row it is
                # always 0. The account-level value is LevelFS = NormShares / EffectvUsage.
                l = {"account": s.get("name", ""), "parent": s.get("parent", "")}
                level = finite((s.get("fairshare") or {}).get("level"))
                if level is not None:  # infinite (no effective usage) or unset: no sample
                    m.add("slurm_account_fairshare_level", level, l,
                          "Account LevelFS (NormShares / EffectvUsage): >1 under-served, <1 over-served")
                norm = finite(s.get("shares_normalized"))
                if norm is not None:
                    m.add("slurm_account_share_normalized", norm, l, "Account normalized shares (NormShares)")
                m.add("slurm_account_share_effective_usage", eff, l, "Account effective (decayed) usage share")
                m.add("slurm_account_share_raw_usage", s.get("usage") or 0, l, "Account raw (decayed) usage")
        return m.render()


class SdiagCollector(Collector):
    name = "sdiag"
    SKIP = {"req_time", "req_time_start"}

    def fetch(self):
        return run_json(["sdiag", "--json"], self.args.timeout), {"collected_at": time.time()}

    def process(self, data, meta):
        now = meta.get("collected_at") or time.time()
        m = Metrics()
        stats = data.get("statistics", {})
        for k, v in stats.items():
            if k in self.SKIP:
                continue
            v = num(v, None)
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                continue
            m.add("slurm_sdiag_" + re.sub(r"[^a-zA-Z0-9_]", "_", k), v, None,
                  "sdiag statistic %s" % k)
        for r in stats.get("rpcs_by_message_type") or []:
            l = {"type": r.get("message_type", "")}
            m.add("slurm_rpc_count_total", r.get("count", 0), l, "slurmctld RPCs by message type (since sdiag reset)", "counter")
            m.add("slurm_rpc_time_microseconds_total", r.get("total_time", 0), l, "Total time spent on RPCs by message type", "counter")
            m.add("slurm_rpc_queued", r.get("queued", 0), l, "Queued RPCs by message type")
        if self.args.per_user:
            for r in stats.get("rpcs_by_user") or []:
                l = {"user": r.get("user", "")}
                m.add("slurm_rpc_user_count_total", r.get("count", 0), l, "slurmctld RPCs by user", "counter")
                m.add("slurm_rpc_user_time_microseconds_total", r.get("total_time", 0), l, "slurmctld RPC time by user", "counter")
        return m.render()


# --------------------------------------------------------------------------- #
# raw text snapshots (sinfo, qos, wallet): agent -> worker -> GET /snapshot/<kind>
#
# No metrics: the worker keeps the newest payload for an internal reader (Canopy), which parses
# it with its own parsers. Each command is the exact read-only command Canopy would otherwise
# send over SSH (same format strings, same fallback), recorded under that command string, so the
# reader answers its own command lookups from the snapshot. Values are validated and passed as
# argv, never through a shell.
# --------------------------------------------------------------------------- #
SINFO_FORMAT = "@@SIP@@%P#|#%a#|#%l#|#%F"
QOS_FIELDS = ("Name", "Priority", "MaxWall", "GrpTRES", "MaxTRESPJ", "MaxTRESPU", "MaxTRESPA",
              "MaxJobsPU", "MaxJobsPA", "MaxSubmitJobsPU", "MaxSubmitJobsPA", "Flags")
QOS_BASIC_FIELDS = tuple(f for f in QOS_FIELDS if not f.endswith("PA"))  # older Slurm lacks *PA
ASSOC_FIELDS = ("Cluster", "Account", "User", "Partition", "ParentName", "QOS", "DefaultQOS")
SLURM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")   # an account or Slurm cluster name
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}\Z")        # a `wallet` project code
UNSUPPORTED_FIELD_RE = re.compile(r"unknown field|invalid field|unknown format|bad format|not a valid", re.I)
MAX_STDERR = 2000
MAX_COMMANDS = 8


class Command:
    """One read-only command: what it is called in the snapshot, and how it runs (argv, no shell)."""

    def __init__(self, display, argv, env=None):
        self.display, self.argv, self.env = display, argv, env or {}


def sinfo_command():
    return Command("env SLURM_TIME_FORMAT=standard sinfo --all --noheader --format='%s'" % SINFO_FORMAT,
                   ["sinfo", "--all", "--noheader", "--format=" + SINFO_FORMAT],
                   {"SLURM_TIME_FORMAT": "standard"})


def qos_command(fields=QOS_FIELDS):
    argv = ["sacctmgr", "--readonly", "--noheader", "--parsable2", "show", "qos", "format=" + ",".join(fields)]
    return Command(" ".join(argv), argv)


def partition_command():
    argv = ["scontrol", "--all", "--oneliner", "show", "partition"]
    return Command(" ".join(argv), argv)


def assoc_command(accounts, slurm_cluster=""):
    if not accounts or not all(SLURM_NAME_RE.match(a) for a in accounts):
        raise ValueError("invalid account list")
    if slurm_cluster and not SLURM_NAME_RE.match(slurm_cluster):
        raise ValueError("invalid Slurm cluster name")
    # Slurm stores account names in lowercase; matching is case-insensitive.
    where = (["cluster=" + slurm_cluster.lower()] if slurm_cluster else []) + \
        ["account=" + ",".join(a.lower() for a in accounts)]
    argv = ["sacctmgr", "--readonly", "--noheader", "--parsable2", "show", "assoc", "where"] + where + \
        ["format=" + ",".join(ASSOC_FIELDS)]
    return Command(" ".join(argv), argv)


def wallet_command(project):
    if not PROJECT_RE.match(project or ""):
        raise ValueError("invalid wallet project code")
    return Command("wallet " + project, ["wallet", project])


def run_text(cmd, timeout):
    """Run cmd; its output and exit status as a snapshot entry. Raises on timeout or a missing binary."""
    t0 = time.time()
    env = dict(os.environ, **cmd.env) if cmd.env else None
    p = subprocess.run(cmd.argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=timeout, env=env)
    log.debug("%s took %.2fs", cmd.argv[0], time.time() - t0)
    return {"command": cmd.display, "exit": p.returncode, "stdout": p.stdout,
            "stderr": p.stderr.strip()[:MAX_STDERR]}


def run_required(cmd, timeout):
    e = run_text(cmd, timeout)
    if e["exit"] != 0:
        raise RuntimeError("%s exited %d: %s" % (cmd.argv[0], e["exit"], e["stderr"][:300]))
    return e


def run_optional(cmd, timeout):
    """A part the reader may do without: a failure is recorded in the snapshot, not raised."""
    try:
        return run_text(cmd, timeout)
    except subprocess.TimeoutExpired:
        return {"command": cmd.display, "exit": -1, "stdout": "", "stderr": "timed out after %ds" % timeout}
    except OSError as e:
        return {"command": cmd.display, "exit": -1, "stdout": "", "stderr": type(e).__name__}


def check_commands(data):
    """Reject a text snapshot that is not a short list of well-formed command entries."""
    cmds = data.get("commands") if isinstance(data, dict) else None
    if not isinstance(cmds, list) or not 0 < len(cmds) <= MAX_COMMANDS:
        raise ValueError("commands must be a non-empty list of at most %d entries" % MAX_COMMANDS)
    for c in cmds:
        if not (isinstance(c, dict) and isinstance(c.get("command"), str)
                and isinstance(c.get("stdout"), str) and isinstance(c.get("stderr"), str)
                and isinstance(c.get("exit"), int) and not isinstance(c.get("exit"), bool)):
            raise ValueError("malformed command entry")


class TextCollector(Collector):
    """Raw command output for an internal reader; the worker only validates and keeps it."""

    def process(self, data, meta):
        check_commands(data)
        return ""


class SinfoCollector(TextCollector):
    """sinfo for Canopy's partition panel; with --sinfo-partition-interval, `scontrol show partition` too.

    The partition read (per-partition TotalCPUs and TRES, which change rarely) is a second, optional
    entry. It runs on its own thread at most once per interval, and every sinfo run attaches the
    newest result, so a slow or failing scontrol never delays or fails the sinfo snapshot. A failed
    read keeps the last good entry (or, before the first good one, records the failure) and is
    retried sooner.
    """
    name = "sinfo"
    PARTITION_RETRY = 300  # seconds before a failed partition read is tried again (capped by the interval)

    def __init__(self, args):
        super().__init__(args)
        self.partition_interval = getattr(args, "sinfo_partition_interval", 0)  # 0 = off
        self.partition = None       # the entry sinfo snapshots carry: last good read, else last failure
        self.partition_due = 0.0    # when the next partition read may start
        self.partition_thread = None
        self.partition_lock = threading.Lock()

    def fetch(self):
        e = run_required(sinfo_command(), self.args.timeout)
        cmds = [e]
        if self.partition_interval:
            self.refresh_partition()
            with self.partition_lock:
                if self.partition is not None:
                    cmds.append(self.partition)
        return {"commands": cmds}, {"collected_at": time.time()}

    def prime(self):
        """Read partitions now and wait for it (one-shot runs, which have no later sinfo run)."""
        if self.partition_interval:
            self.refresh_partition(wait=True)

    def refresh_partition(self, wait=False):
        """Start a background partition read if one is due and none is running."""
        with self.partition_lock:
            t = self.partition_thread
            if (t is None or not t.is_alive()) and time.time() >= self.partition_due:
                t = self.partition_thread = threading.Thread(target=self.read_partition,
                                                             name="sinfo-partition", daemon=True)
                t.start()
        if wait and t is not None:
            t.join()

    def read_partition(self):
        e = None
        try:
            e = run_optional(partition_command(), self.args.timeout)
        except Exception as x:  # never let the thread die without scheduling the next try
            e = {"command": partition_command().display, "exit": -1, "stdout": "", "stderr": type(x).__name__}
        finally:
            ok = e is not None and e["exit"] == 0
            with self.partition_lock:
                if e is not None and (ok or self.partition is None or self.partition["exit"] != 0):
                    self.partition = e
                wait = self.partition_interval if ok else min(self.partition_interval, self.PARTITION_RETRY)
                self.partition_due = time.time() + wait
            if not ok:
                log.warning("sinfo: partition read failed: exit %s", e["exit"] if e else "?")


class QosCollector(TextCollector):
    """QoS definitions (required), partition QoS restrictions and the configured accounts' associations."""
    name = "qos"

    def __init__(self, args):
        super().__init__(args)
        self.fields = QOS_FIELDS
        self.unsupported = None  # the rejected full-field run, kept so a reader falls back the same way

    def fetch(self):
        t = self.args.timeout
        e = run_text(qos_command(self.fields), t)
        if e["exit"] != 0 and self.fields == QOS_FIELDS and UNSUPPORTED_FIELD_RE.search(e["stderr"]):
            self.unsupported, self.fields = e, QOS_BASIC_FIELDS
            e = run_text(qos_command(self.fields), t)
        if e["exit"] != 0:
            raise RuntimeError("sacctmgr show qos exited %d: %s" % (e["exit"], e["stderr"][:300]))
        cmds = ([self.unsupported] if self.unsupported else []) + [e, run_optional(partition_command(), t)]
        accounts = getattr(self.args, "qos_accounts", None) or []
        if accounts:
            cmds.append(run_optional(assoc_command(accounts, getattr(self.args, "qos_slurm_cluster", "")), t))
        return {"commands": cmds}, {"collected_at": time.time()}


class WalletCollector(TextCollector):
    """NCHC's `wallet <project>`: one project's SU balance."""
    name = "wallet"

    def fetch(self):
        project = getattr(self.args, "wallet_project", "")
        if not project:
            raise ValueError("no --wallet-project set")
        e = run_required(wallet_command(project), self.args.timeout)
        return {"commands": [e]}, {"collected_at": time.time()}


COLLECTORS = {c.name: c for c in (SqueueCollector, NodesCollector, SacctCollector, SdiagCollector, SshareCollector,
                                  SinfoCollector, QosCollector, WalletCollector)}


# --------------------------------------------------------------------------- #
# Job Details: one on-demand `sacct -j <id>` that Canopy asks for through the worker.
# The agent builds the command from {jobId, level} only; nobody else ever supplies command text.
# The field lists are verbatim copies of Canopy's (src/lib/server/slurm/commands/sacct.ts, the
# canonical copy); every result echoes the list it used so Canopy can detect drift.
# --------------------------------------------------------------------------- #
JOBDETAILS = "jobdetails"   # agent-only kind: a long-poll thread, not an interval collector
# plain id, array task 123_4, het component 456+1; ASCII digits only (Python's \d is Unicode)
JOB_ID_RE = re.compile(r"^[1-9][0-9]{0,9}(?:_[0-9]{1,7})?(?:\+[0-9]{1,3})?\Z")
JOBDETAILS_FIELDS = {
    "base": "JobID,User,Account,Partition,QOS,State,ExitCode,Submit,Start,End,Elapsed,ReqTRES,AllocTRES,"
            "JobName",
    "extended": "JobID,User,Account,Partition,QOS,State,ExitCode,Submit,Start,End,Elapsed,ReqTRES,AllocTRES,"
                "NNodes,NCPUS,NodeList,Timelimit,CPUTimeRAW,TotalCPU,JobName",
    "full": "JobID,User,Account,Partition,QOS,State,ExitCode,Submit,Start,End,Elapsed,ReqTRES,AllocTRES,"
            "NNodes,NCPUS,NodeList,Timelimit,CPUTimeRAW,TotalCPU,Group,Cluster,Reservation,Priority,Eligible,"
            "Suspended,DerivedExitCode,Reason,Constraints,ReqMem,ReqCPUS,ReqNodes,UserCPU,SystemCPU,AveCPU,"
            "NTasks,MaxRSS,MaxRSSNode,MaxRSSTask,AveRSS,MaxVMSize,MaxDiskRead,MaxDiskWrite,ConsumedEnergyRaw,"
            "TRESUsageInMax,TRESUsageInTot,TRESUsageOutTot,JobName",
}
JOBDETAILS_MAX_STDOUT = 1048576   # bytes, UTF-8
JOBDETAILS_MAX_STDERR = 65536


def valid_job_id(job_id):
    return isinstance(job_id, str) and bool(JOB_ID_RE.match(job_id))


def valid_level(level):
    return isinstance(level, str) and level in JOBDETAILS_FIELDS


def jobdetails_command(job_id, level):
    """Canopy's sacct command for one job, as argv (no shell)."""
    if not valid_job_id(job_id):
        raise ValueError("invalid job id")
    if not valid_level(level):
        raise ValueError("invalid level")
    fields = JOBDETAILS_FIELDS[level]
    argv = ["sacct", "-n", "-P", "--noconvert", "-j", job_id, "-o", fields]
    return Command("env TZ=UTC SLURM_TIME_FORMAT=standard " + " ".join(argv), argv,
                   {"TZ": "UTC", "SLURM_TIME_FORMAT": "standard"})


def cap_text(s, limit):
    """s cut to at most limit UTF-8 bytes (on a character boundary), and whether it was cut."""
    b = s.encode("utf-8", "replace")
    if len(b) <= limit:
        return s, False
    return b[:limit].decode("utf-8", "ignore"), True


def run_jobdetails(job_id, level, timeout):
    """Run the Job Details sacct; its verbatim result. A timeout is a result, not an exception."""
    cmd = jobdetails_command(job_id, level)
    t0 = time.time()
    res = {"jobId": job_id, "level": level, "fields": JOBDETAILS_FIELDS[level], "exit": None,
           "stdout": "", "stderr": "", "timedOut": False, "truncated": False, "startedAt": t0}
    try:
        p = subprocess.run(cmd.argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                           env=dict(os.environ, **cmd.env))
        res["exit"] = p.returncode
        out, err = p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        res["timedOut"] = True
        out, err = "", "timed out after %ds" % timeout
    except OSError as e:
        out, err = "", "could not run sacct: %s" % type(e).__name__
    res["stdout"], cut_out = cap_text(out, JOBDETAILS_MAX_STDOUT)
    res["stderr"], cut_err = cap_text(err, JOBDETAILS_MAX_STDERR)
    res["truncated"] = cut_out or cut_err
    res["finishedAt"] = time.time()
    return res


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def render_all(collectors):
    parts = []
    self_m = Metrics()
    for c in collectors:
        with c.lock:
            parts.append(c.text)
            l = {"collector": c.name}
            self_m.add("slurm_exporter_collector_up", c.ok, l, "1 if the last run of the collector succeeded")
            self_m.add("slurm_exporter_collector_last_success_timestamp_seconds", round(c.last_success, 3), l, "Unix time of last successful run")
            self_m.add("slurm_exporter_collector_duration_seconds", round(c.last_duration, 3), l, "Duration of the last run")
            self_m.add("slurm_exporter_collector_errors_total", c.errors, l, "Failed runs", "counter")
            if getattr(c, "window_end", None):
                self_m.add("slurm_exporter_sacct_window_end_timestamp_seconds", c.window_end, None,
                           "sacct data is complete up to this unix time (late sync)")
    parts.append(self_m.render())
    return "".join(parts)


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def make_handler(collectors):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] == "/metrics":
                body = render_all(collectors).encode()
                ctype = "text/plain; version=0.0.4; charset=utf-8"
                code = 200
            elif self.path == "/":
                body = b'<html><body><a href="/metrics">/metrics</a></body></html>'
                ctype, code = "text/html", 200
            else:
                body, ctype, code = b"not found\n", "text/plain", 404
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *a):
            log.debug("%s %s", self.address_string(), fmt % a)

    return Handler


# --------------------------------------------------------------------------- #
# settings: one layer for the exporter, the agent and the worker
# --------------------------------------------------------------------------- #
ENV_PREFIX = "SLURM_INGEST_"
ACCOUNTS_RE = re.compile(r"^[A-Za-z0-9_.\-]+(,[A-Za-z0-9_.\-]+)*$")


def positive_int(v):
    n = int(v)
    if n < 1:
        raise ValueError("must be >= 1")
    return n


def non_negative_int(v):
    n = int(v)
    if n < 0:
        raise ValueError("must be >= 0")
    return n


def env_name(flag):
    return ENV_PREFIX + flag.lstrip("-").upper().replace("-", "_")


def setting(p, flag, default, type=str, *, help=""):
    """Add an option whose default can come from SLURM_INGEST_<NAME>.

    Precedence: command line > environment > built-in default.
    """
    env = env_name(flag)
    raw = os.environ.get(env)
    if type is bool:
        if raw is not None:
            default = raw.strip().lower() in ("1", "true", "yes", "on")
        p.add_argument(flag, action=argparse.BooleanOptionalAction, default=default,
                       help="%s [env %s, default %s]" % (help, env, "on" if default else "off"))
        return
    if raw is not None:
        try:
            default = type(raw)
        except ValueError as e:
            p.error("%s=%r: %s" % (env, raw, e))
    p.add_argument(flag, type=type, default=default, help="%s [env %s, default %r]" % (help, env, default))


def add_fetch_args(p, collectors="squeue,nodes,sacct,sdiag,sshare"):
    """Settings for running Slurm commands (agent, standalone exporter)."""
    setting(p, "--collectors", collectors, help="comma-separated subset of: %s" % ",".join(COLLECTORS))
    setting(p, "--squeue-interval", 20, positive_int, help="seconds between squeue runs (slurmctld)")
    setting(p, "--nodes-interval", 60, positive_int, help="seconds between scontrol show nodes runs (slurmctld)")
    setting(p, "--nodes-source", "scontrol", nodes_source,
            help="command for the nodes kind: scontrol (show nodes --json, Slurm 23.02+) or sinfo "
                 "(sinfo --json, for Slurm 22.05, whose scontrol has no --json)")
    setting(p, "--sdiag-interval", 60, positive_int, help="seconds between sdiag runs (slurmctld)")
    setting(p, "--sshare-interval", 600, positive_int, help="seconds between sshare runs (slurmdbd)")
    setting(p, "--sacct-interval", 600, positive_int, help="seconds between sacct runs (slurmdbd)")
    setting(p, "--sacct-delay", 600, non_negative_int,
            help="late sync: each sacct window ends this many seconds before now")
    setting(p, "--sacct-overlap", 300, non_negative_int,
            help="seconds each sacct window re-reads before the previous one; job_id dedupes")
    setting(p, "--sacct-lookback", 600, non_negative_int,
            help="seconds of history read by the first sacct window when there is no saved position")
    setting(p, "--sacct-accounts", "",
            help="only these Slurm accounts in sacct, comma-separated; empty = every account visible to you")
    setting(p, "--sinfo-interval", 20, positive_int,
            help="seconds between sinfo runs (slurmctld); at most Canopy's sinfo interval")
    setting(p, "--sinfo-partition-interval", 0, non_negative_int,
            help="seconds between `scontrol show partition` reads attached to the sinfo snapshot; 0 = off")
    setting(p, "--qos-interval", 3600, positive_int,
            help="seconds between QoS snapshots (sacctmgr show qos/assoc: slurmdbd; scontrol: slurmctld)")
    setting(p, "--qos-accounts", "",
            help="accounts whose associations the qos snapshot includes, comma-separated; empty = none")
    setting(p, "--qos-slurm-cluster", "",
            help="Slurm ClusterName that filters those associations; empty = no filter")
    setting(p, "--wallet-interval", 600, positive_int, help="seconds between `wallet <project>` runs")
    setting(p, "--wallet-project", "", help="NCHC project code for the wallet kind; empty = wallet off")
    setting(p, "--timeout", 60, positive_int, help="seconds before a Slurm command is killed")


def add_process_args(p, user=""):
    """Settings for turning Slurm JSON into metrics (worker, standalone exporter)."""
    setting(p, "--user", user, help="Slurm user whose own jobs get per-job metrics; empty = none")
    setting(p, "--per-user", False, bool, help="per-user job metrics (one series set per user)")
    setting(p, "--per-account", False, bool, help="per-account job metrics")
    setting(p, "--per-node", False, bool, help="per-node metrics (about 8 series per node)")
    setting(p, "--focus-accounts", "",
            help="accounts that also get per-partition, per-reason and per-user metrics, comma-separated")
    setting(p, "--partitions", "", help="only these partitions in partition metrics, comma-separated; empty = all")
    setting(p, "--min-eff-runtime", 300, non_negative_int,
            help="seconds a job must run to enter the efficiency histograms")
    setting(p, "--job-db", "", help="SQLite file with one row per finished job; empty = off")


def finish_args(p, a, extra=()):
    """Validate and normalize settings shared by every entry point.

    extra: names besides COLLECTORS this entry point accepts in --collectors (the agent's jobdetails).
    """
    names = [x.strip() for x in getattr(a, "collectors", "").split(",") if x.strip()]
    unknown = [n for n in names if n not in COLLECTORS and n not in extra]
    if unknown:
        p.error("unknown collectors: %s" % ", ".join(unknown))
    a.collector_names = names
    accounts = getattr(a, "sacct_accounts", "")
    if accounts and not ACCOUNTS_RE.match(accounts):
        p.error("--sacct-accounts must be comma-separated account names, got %r" % accounts)
    a.partitions = set(x for x in getattr(a, "partitions", "").split(",") if x)
    focus = getattr(a, "focus_accounts", "") or ""
    if focus and not ACCOUNTS_RE.match(focus):
        p.error("--focus-accounts must be comma-separated account names, got %r" % focus)
    a.focus_accounts = set(x.lower() for x in focus.split(",") if x)  # Slurm stores accounts lowercase
    qos_accounts = [x.strip() for x in (getattr(a, "qos_accounts", "") or "").split(",") if x.strip()]
    bad = [x for x in qos_accounts if not SLURM_NAME_RE.match(x)]
    if bad:
        p.error("--qos-accounts must be comma-separated account names, got %r" % bad[0])
    a.qos_accounts = qos_accounts
    cluster = getattr(a, "qos_slurm_cluster", "") or ""
    if cluster and not SLURM_NAME_RE.match(cluster):
        p.error("--qos-slurm-cluster must be a Slurm cluster name, got %r" % cluster)
    project = getattr(a, "wallet_project", "") or ""
    if project and not PROJECT_RE.match(project):
        p.error("--wallet-project must be a project code (letters, digits, _ and -), got %r" % project)
    return a


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    setting(p, "--listen", "127.0.0.1:9341", help="host:port for /metrics; keep it on loopback and tunnel to it")
    add_fetch_args(p)
    add_process_args(p, user=os.environ.get("USER", ""))
    setting(p, "--backfill-days", 0, non_negative_int,
            help="fill --job-db with the last N days of sacct history (one day per query), then exit")
    setting(p, "--backfill-sleep", 2.0, float, help="seconds between backfill queries")
    p.add_argument("--once", action="store_true", help="run every collector once, print metrics, exit")
    p.add_argument("-v", "--verbose", action="store_true")
    return finish_args(p, p.parse_args(argv))


def backfill(args):
    if not args.job_db:
        sys.exit("--backfill-days needs --job-db")
    db = JobDB(args.job_db)
    end = int(time.time())
    for d in range(args.backfill_days):
        s, e = end - 86400, end
        t0 = time.time()
        recs = [summarize_job(j) for j in sacct_finished(s, e, max(args.timeout, 300), args.sacct_accounts)]
        recs = [r for r in recs if r["end"] and s <= r["end"] <= e]
        db.upsert(recs)
        log.info("backfill day -%d: %d jobs (%.1fs)", d + 1, len(recs), time.time() - t0)
        end = s
        time.sleep(args.backfill_sleep)


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    names = args.collector_names
    if args.backfill_days:
        backfill(args)
        return
    collectors = [COLLECTORS[n](args) for n in names]

    if args.once:
        for c in collectors:
            c.run_once()
        sys.stdout.write(render_all(collectors))
        return

    stop = threading.Event()
    for c in collectors:
        threading.Thread(target=c.loop, args=(stop,), name=c.name, daemon=True).start()

    host, _, port = args.listen.rpartition(":")
    srv = ThreadingHTTPServer((host or "0.0.0.0", int(port)), make_handler(collectors))
    log.info("listening on http://%s/metrics (collectors: %s)", args.listen, ",".join(names))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()


if __name__ == "__main__":
    main()
