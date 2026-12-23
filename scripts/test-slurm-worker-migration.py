#!/usr/bin/env python3
"""Start slurm-worker images on an old jobs.db under the production container settings.

Builds throwaway images from refs of this repository, seeds scratch volumes with a jobs.db in the
layout of --seed-ref (synthetic wide rows, or a copy of a real file), and starts each image the
way docker-compose.yaml starts slurm-worker: read-only root, image user, compose's cap_drop /
cap_add / security_opt / memory and pids limits, only a scratch volume at /data, --network none.
Each image runs once without and once with a tmpfs at /tmp.

It prints only counts, MAX(seq), quick_check, start time, peak memory and the worker's job-db and
error log lines, never row contents or tokens. Every container, volume and image tag it creates
is named slurmmig-<run id>-... and removed at the end. It refuses production names and paths.

Run from a checkout of this repository on a host with docker:
  python3 scripts/test-slurm-worker-migration.py \
      --seed-ref 3c88634 --image proof=3918bdd --image candidate=<PR head> \
      --rows 31000 --rows 500000 [--real-db /path/to/COPY/of/jobs.db]
"""
import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

PROD_CONTAINERS = {"slurm-worker", "slurm-worker-f1"}
PROD_VOLUMES = {"slurm-worker-data", "slurm-worker-f1-data"}
PROD_IMAGES = {"slurm-worker:local", "slurm-worker"}
TMPFS_DEFAULT = "/tmp:rw,size=256m,mode=1777"
# Cap on what every test container may use on the host it runs on (production has no limit). A
# tmpfs counts against the memory cap.
TEST_LIMITS = ["--memory", "1g", "--memory-swap", "1g", "--cpus", "1"]
START_TIMEOUT = 900
DRY = False
ENV_DIR = None

# Runs inside a container of the seed image: writes jobs.db through that version's own JobDB.
SEED = r"""
import sys, random
sys.path.insert(0, "/app")
import slurm_exporter as se
n = int(sys.argv[1])
db = se.JobDB("/data/jobs.db")
cols = [r[1] for r in db.conn.execute("PRAGMA table_info(jobs)") if r[1] != "seq"]
rnd = random.Random(7)
states = ["COMPLETED"] * 8 + ["FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY", "NODE_FAIL"]
def rec(i):
    start = 0 if i % 97 == 0 else 1700000000 + i * 37
    r = {c: None for c in cols}
    r.update(job_id=100000 + i, array_job_id=100000 + i - i % 5, array_task_id=i % 5,
             name="train-%06d-%s" % (i, "x" * rnd.randint(8, 40)), user="user%03d" % (i % 300),
             account="acct%02d" % (i % 40), partition=rnd.choice(["gp1d", "gp2d", "gp4d", "gtest"]),
             qos="normal", state=rnd.choice(states), exit_code=rnd.choice([0, 0, 0, 1, 137]), signal="0",
             submit=start - 600 if start else 1700000000 + i * 37, eligible=start - 500 if start else None,
             start=start or None, end=(start or 1700000000 + i * 37) + 3600, wait_s=600, elapsed_s=3600,
             time_limit_min=2880, nodes=1 + i % 4, nodelist="hgpn%03d-[%d-%d]" % (i % 120, i % 8, i % 8 + 3),
             cpus=4 * (1 + i % 8), gpus=1 + i % 8, mem_alloc_mb=90000, cpu_used_s=10000.5,
             max_rss_bytes=12345678901, disk_read_bytes=98765432, disk_write_bytes=8765432,
             cpu_eff=0.42, mem_eff=0.31, gpu_hours=8.0,
             working_directory="/work/user%03d/projects/%s/run-%06d" % (i % 300, "p" * 24, i),
             submit_line="sbatch --account=acct%02d --gres=gpu:%d --time=2-00:00:00 %s/run.sh %s"
             % (i % 40, 1 + i % 8, "/work/" + "d" * 40, " ".join("--arg%d=%d" % (k, k) for k in range(12))))
    return {c: r[c] for c in cols}
for s in range(0, n, 20000):
    db.upsert([rec(i) for i in range(s, min(s + 20000, n))])
"""

# Runs inside the started test container, read-only: no row contents leave it.
INSPECT = r"""
import json, os, sqlite3
c = sqlite3.connect("file:/data/jobs.db?mode=ro", uri=True, timeout=60)
cols = [r[1] for r in c.execute("PRAGMA table_info(jobs)")]
out = {"rows": c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
       "max_seq": c.execute("SELECT MAX(seq) FROM jobs").fetchone()[0] if "seq" in cols else None,
       "quick_check": c.execute("PRAGMA quick_check").fetchone()[0],
       "key": [r[1] for r in sorted((r for r in c.execute("PRAGMA table_info(jobs)") if r[5]), key=lambda r: r[5])],
       "bytes": os.path.getsize("/data/jobs.db")}
try:
    out["peak_memory_mb"] = round(int(open("/sys/fs/cgroup/memory.peak").read()) / 1048576, 1)
except OSError:
    out["peak_memory_mb"] = None
print(json.dumps(out))
"""


def docker(*args, check=True, capture=True, input=None):
    cmd = ["docker", *args]
    if DRY:
        print("  [dry-run] " + " ".join(a if len(a) < 120 else a[:117] + "..." for a in cmd))
        return ""
    r = subprocess.run(cmd, input=input, capture_output=capture, text=True)
    if check and r.returncode != 0:
        raise RuntimeError("docker %s failed: %s" % (args[0], (r.stderr or "").strip()[-400:]))
    return (r.stdout or "").strip()


class Run:
    def __init__(self):
        self.id = "slurmmig-" + secrets.token_hex(4)
        self.containers, self.volumes, self.images = [], [], []

    def name(self, *parts):
        n = "-".join([self.id, *parts])
        for prod in PROD_CONTAINERS | PROD_VOLUMES | PROD_IMAGES:
            if n == prod or n.split(":")[0] == prod.split(":")[0]:
                sys.exit("refusing production name %s" % n)
        return n

    def volume(self, *parts):
        v = self.name(*parts)
        if not DRY and subprocess.run(["docker", "volume", "inspect", v], capture_output=True).returncode == 0:
            sys.exit("volume %s already exists; refusing to reuse it" % v)
        docker("volume", "create", v)
        self.volumes.append(v)
        return v

    def cleanup(self):
        for c in self.containers:
            docker("rm", "-f", c, check=False)
        for v in self.volumes:
            docker("volume", "rm", "-f", v, check=False)
        for i in self.images:
            docker("image", "rm", i, check=False)
        print("cleanup: removed %d containers, %d volumes, %d image tags"
              % (len(self.containers), len(self.volumes), len(self.images)))


def git_tree(ref, sub, dest):
    """Extract <sub> of the repository at <ref> into dest."""
    arch = subprocess.run(["git", "archive", ref, sub], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", dest], input=arch, check=True)


def compose_settings(ref, tmp):
    """slurm-worker's service settings from docker-compose.yaml at ref, as compose resolves them."""
    git_tree(ref, "docker-compose.yaml", tmp)
    env = dict(os.environ, GRAFANA_ADMIN_USER="x", GRAFANA_ADMIN_PASSWORD="x")
    out = subprocess.run(["docker", "compose", "-f", os.path.join(tmp, "docker-compose.yaml"), "config",
                          "--format", "json"], capture_output=True, text=True, env=env, check=True).stdout
    return json.loads(out)["services"]["slurm-worker"]


def run_flags(svc, tmpfs):
    """docker run flags equal to the compose service's, except /data and --network none."""
    f = []
    if svc.get("read_only"):
        f.append("--read-only")
    for c in svc.get("cap_drop") or []:
        f += ["--cap-drop", c]
    for c in svc.get("cap_add") or []:
        f += ["--cap-add", c]
    for s in svc.get("security_opt") or []:
        f += ["--security-opt", s]
    if svc.get("user"):
        f += ["--user", str(svc["user"])]
    mem = svc.get("mem_limit") or (((svc.get("deploy") or {}).get("resources") or {}).get("limits") or {}).get("memory")
    if mem and int(mem) < 1 << 30:  # compose resolves sizes to bytes; keep a limit stricter than the test cap
        f += ["--memory", str(mem), "--memory-swap", str(mem), "--cpus", "1"]
    else:
        f += TEST_LIMITS
    if svc.get("pids_limit"):
        f += ["--pids-limit", str(svc["pids_limit"])]
    if tmpfs:
        spec = svc.get("tmpfs")
        for t in ([spec] if isinstance(spec, str) else spec) or [TMPFS_DEFAULT]:
            f += ["--tmpfs", t]
    env = dict(svc.get("environment") or {})
    env.update(SLURM_INGEST_TOKEN=secrets.token_hex(32), SLURM_INGEST_SNAPSHOT_TOKEN=secrets.token_hex(32),
               SLURM_INGEST_JOB_DB="/data/jobs.db")
    fd, path = tempfile.mkstemp(prefix="env-", dir=ENV_DIR)  # throwaway tokens stay off the command line
    with os.fdopen(fd, "w") as fh:
        for k, v in sorted(env.items()):
            fh.write("%s=%s\n" % (k, v if v is not None else ""))
    return f + ["--env-file", path]


def build(run, ref, label, tmp):
    d = os.path.join(tmp, "src-" + label)
    os.makedirs(d)
    git_tree(ref, "slurm-worker", d)
    tag = run.name(label) + ":test"
    docker("build", "-q", "-t", tag, os.path.join(d, "slurm-worker"))
    run.images.append(tag)
    return tag


def seed_synthetic(run, seed_img, rows):
    v = run.volume("seed", str(rows))
    t0 = time.time()
    docker("run", "--rm", *TEST_LIMITS, "--network", "none", "--tmpfs", TMPFS_DEFAULT, "-i", "-v", v + ":/data",
           seed_img, "python3", "-", str(rows), input=SEED)
    print("seeded %d synthetic rows in %.1fs" % (rows, time.time() - t0))
    return v


def seed_copy(run, seed_img, path):
    real = os.path.realpath(path)
    if real.startswith("/var/lib/docker") or os.path.basename(os.path.dirname(real)) in PROD_VOLUMES:
        sys.exit("refusing %s: give a copy outside docker's storage, not a production volume" % path)
    if not os.path.isfile(real):
        sys.exit("no such file: %s" % path)
    v = run.volume("seed", "copy")
    with open(real, "rb") as f:
        data = f.read()
    if not DRY:
        subprocess.run(["docker", "run", "--rm", *TEST_LIMITS, "--network", "none", "-i", "-v", v + ":/data", seed_img,
                        "sh", "-c", "cat > /data/jobs.db && chmod 600 /data/jobs.db"], input=data, check=True)
    print("copied the given jobs.db copy (%d bytes) into a scratch volume" % len(data))
    return v


def container_logs(container):
    r = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
    return r.stdout + r.stderr  # the worker logs to stderr


def inspect(container):
    out = docker("exec", "-i", container, "python3", "-", input=INSPECT)
    return json.loads(out) if out else {}


def seed_stats(run, seed_img, vol):
    c = run.name("stat", vol.rsplit("-", 1)[-1])
    run.containers.append(c)
    docker("run", "-d", "--name", c, *TEST_LIMITS, "--network", "none", "--read-only", "-v", vol + ":/data:ro",
           seed_img, "sleep", "600")
    s = inspect(c)
    docker("rm", "-f", c, check=False)
    return s


def trial(run, img_label, img, seed_vol, data_label, svc, tmpfs):
    tag = "%s %s tmpfs=%s" % (img_label, data_label, "on" if tmpfs else "off")
    vol = run.volume(img_label, data_label, "t" if tmpfs else "n")
    docker("run", "--rm", *TEST_LIMITS, "--network", "none", "-v", seed_vol + ":/src:ro", "-v", vol + ":/data", img,
           "sh", "-c", "cp /src/jobs.db /data/jobs.db && chmod 600 /data/jobs.db")
    c = run.name(img_label, data_label, "t" if tmpfs else "n", "run")
    run.containers.append(c)
    t0 = time.time()
    docker("run", "-d", "--name", c, "--network", "none", "-v", vol + ":/data", *run_flags(svc, tmpfs), img)
    started, state = False, "?"
    while not DRY and time.time() - t0 < START_TIMEOUT:
        if "ingest on " in container_logs(c):
            started = True
            break
        state = docker("inspect", "-f", "{{.State.Status}}", c, check=False)
        if state in ("exited", "dead"):
            if docker("inspect", "-f", "{{.State.OOMKilled}}", c, check=False) == "true":
                state += ", OOM-killed at the test memory cap"
            break
        time.sleep(0.2)
    secs = time.time() - t0
    logs = "" if DRY else container_logs(c)
    lines = [ln for ln in logs.splitlines() if "job db" in ln or "Error" in ln or "error" in ln.lower()]
    res = inspect(c) if started and not DRY else {}
    print("\n== %s: %s after %.1fs" % (tag, "STARTED" if started else "FAILED (%s)" % state, secs))
    for ln in lines[-6:]:
        print("   log: " + ln[-300:])
    if res:
        print("   rows %(rows)s  max(seq) %(max_seq)s  quick_check %(quick_check)s  key %(key)s  "
              "bytes %(bytes)s  peak memory MB %(peak_memory_mb)s" % res)
    docker("rm", "-f", c, check=False)
    docker("volume", "rm", "-f", vol, check=False)
    return started, res


def main():
    global DRY
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--seed-ref", required=True, help="ref whose worker writes the starting jobs.db (the deployed one)")
    p.add_argument("--image", action="append", required=True, metavar="LABEL=REF",
                   help="image to test, built from slurm-worker/ at REF; repeat (e.g. proof=..., candidate=...)")
    p.add_argument("--compose-ref", help="ref whose docker-compose.yaml gives the run flags (default: each image's ref)")
    p.add_argument("--rows", action="append", type=int, default=[], help="synthetic row count; repeat")
    p.add_argument("--real-db", help="path to a COPY of a real jobs.db (never the live file)")
    p.add_argument("--dry-run", action="store_true", help="print the docker commands only")
    a = p.parse_args()
    DRY = a.dry_run
    if not a.rows and not a.real_db:
        p.error("give --rows and/or --real-db")
    images = [x.split("=", 1) for x in a.image]
    run = Run()
    tmp = tempfile.mkdtemp(prefix="slurmmig-")
    global ENV_DIR
    ENV_DIR = tmp
    summary = []
    try:
        print("run id %s; every test container runs with %s" % (run.id, " ".join(TEST_LIMITS)))
        seed_img = build(run, a.seed_ref, "seed", tmp)
        built = [(label, ref, build(run, ref, label, tmp)) for label, ref in images]
        datasets = [("rows%d" % n, seed_synthetic(run, seed_img, n)) for n in a.rows]
        if a.real_db:
            datasets.append(("copy", seed_copy(run, seed_img, a.real_db)))
        for data_label, seed_vol in datasets:
            before = {} if DRY else seed_stats(run, seed_img, seed_vol)
            print("\n#### dataset %s: before rows %s  max(seq) %s  quick_check %s  key %s  bytes %s" % (
                data_label, before.get("rows"), before.get("max_seq"), before.get("quick_check"),
                before.get("key"), before.get("bytes")))
            for label, ref, img in built:
                ctmp = tempfile.mkdtemp(dir=tmp)
                svc = compose_settings(a.compose_ref or ref, ctmp)
                for tmpfs in (False, True):
                    started, res = trial(run, label, img, seed_vol, data_label, svc, tmpfs)
                    same = bool(res) and res.get("rows") == before.get("rows") and \
                        (before.get("max_seq") is None or res.get("max_seq") == before.get("max_seq")) and \
                        res.get("quick_check") == "ok"
                    summary.append((label, data_label, tmpfs, started, same))
        print("\n#### summary (PASS = started, same rows and MAX(seq) as before, quick_check ok)")
        for label, data_label, tmpfs, started, same in summary:
            print("  %-10s %-10s tmpfs=%-3s %s" % (label, data_label, "on" if tmpfs else "off",
                                                    "PASS" if started and same else "FAIL"))
    finally:
        run.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
