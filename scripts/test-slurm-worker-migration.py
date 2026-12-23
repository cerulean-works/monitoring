#!/usr/bin/env python3
"""Start slurm-worker images on an old jobs.db under the production container settings.

Builds throwaway images from refs of this repository, seeds scratch directories with a jobs.db in
the layout of --seed-ref (synthetic wide rows, or a copy of a real file), and starts each image the
way docker-compose.yaml starts slurm-worker: read-only root, image user, compose's cap_drop /
cap_add / security_opt / memory and pids limits, --network none, and only a bind-mounted scratch
directory at /data. Each image runs once without and once with a tmpfs at /tmp. Every container
is capped at 1 GiB of memory and one CPU.

It uses no docker volumes: scratch data lives in subdirectories of --work-dir (owned by the caller,
mode 0700), each made writable for the image user. Files in them belong to the image user; at the
end a throwaway container running as that user empties each subdirectory and the caller removes it.

It prints only counts, MAX(seq), quick_check, start time, peak memory and the worker's job-db and
error log lines, never row contents or tokens. Every container, image tag and scratch directory it
creates is named slurmmig-<run id>-... and removed at the end. It refuses production names and paths.

Run from a checkout of this repository on a host with docker:
  python3 scripts/test-slurm-worker-migration.py --work-dir <empty private dir> \
      --seed-ref 3c88634 --image proof=3918bdd --image candidate=<head> \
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
PROD_PATHS = ("/var/lib/docker", "/var/lib/containerd")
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


def docker(*args, check=True, input=None):
    cmd = ["docker", *args]
    if DRY:
        print("  [dry-run] " + " ".join(a if len(a) < 140 else a[:137] + "..." for a in cmd))
        return ""
    r = subprocess.run(cmd, input=input, capture_output=True, text=input is None or isinstance(input, str))
    out, err = r.stdout, r.stderr
    if isinstance(out, bytes):
        out, err = out.decode(errors="replace"), err.decode(errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError("docker %s failed: %s" % (args[0], (err or "").strip()[-400:]))
    return (out or "").strip()


def bind(path, ro=False):
    return ["--mount", "type=bind,src=%s,dst=/data%s" % (path, ",readonly" if ro else "")]


def filesystem(path):
    """(mount point, filesystem type) of the mount that holds path, from /proc/self/mountinfo."""
    best = ("?", "?")
    try:
        for line in open("/proc/self/mountinfo"):
            parts = line.split()
            mnt, fstype = parts[4], parts[parts.index("-") + 1]
            mnt = mnt.replace("\\040", " ")
            if (path == mnt or path.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best[0]):
                best = (mnt, fstype)
    except OSError:
        pass
    return best


def check_work_dir(path):
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        sys.exit("--work-dir %s must be an existing directory" % path)
    st = os.stat(real)
    if st.st_uid != os.getuid():
        sys.exit("--work-dir %s must be owned by you (uid %d), not uid %d" % (path, os.getuid(), st.st_uid))
    if st.st_mode & 0o777 != 0o700:
        sys.exit("--work-dir %s must have mode 0700, not %04o" % (path, st.st_mode & 0o777))
    if real == "/" or any(real == p or real.startswith(p + "/") for p in PROD_PATHS):
        sys.exit("refusing --work-dir %s: inside docker's storage" % path)
    if any(name in real.split("/") for name in PROD_VOLUMES | PROD_CONTAINERS):
        sys.exit("refusing --work-dir %s: path names a production volume or container" % path)
    return real


class Run:
    def __init__(self, work, img_user="10001"):
        self.id = "slurmmig-" + secrets.token_hex(4)
        self.work = work
        self.containers, self.images, self.dirs = [], [], []
        self.cleaner = None  # an image to empty scratch directories with, as the image user

    def name(self, *parts):
        n = "-".join([self.id, *parts])
        for prod in PROD_CONTAINERS | PROD_VOLUMES | PROD_IMAGES:
            if n == prod or n.split(":")[0] == prod.split(":")[0]:
                sys.exit("refusing production name %s" % n)
        return n

    def scratch(self, *parts):
        """A new scratch directory the image user can write: the caller owns it, mode 0777."""
        d = os.path.join(self.work, self.name(*parts))
        os.mkdir(d)
        os.chmod(d, 0o777)  # mkdir's mode is cut by the umask
        self.dirs.append(d)
        return d

    def empty_and_remove(self, d):
        """Empty d from a throwaway container as the image user, then remove it as the caller."""
        if d not in self.dirs:
            return
        if self.cleaner and os.listdir(d):
            c = self.name("clean", os.path.basename(d)[len(self.id) + 1:])
            self.containers.append(c)
            docker("run", "--rm", "--name", c, *TEST_LIMITS, "--network", "none", "--read-only", *bind(d),
                   "--entrypoint", "find", self.cleaner, "/data", "-mindepth", "1", "-delete", check=False)
        try:
            for f in os.listdir(d):  # whatever is left directly in it is the caller's to delete
                os.remove(os.path.join(d, f))
            os.rmdir(d)
            self.dirs.remove(d)
        except OSError as e:
            print("   left behind: %s (%s)" % (d, e.strerror))

    def cleanup(self):
        for d in list(self.dirs):
            self.empty_and_remove(d)
        for c in self.containers:
            if not DRY and subprocess.run(["docker", "inspect", c], capture_output=True).returncode == 0:
                docker("rm", "-f", c, check=False)
        for i in self.images:
            docker("image", "rm", i, check=False)
        left = [d for d in self.dirs if os.path.exists(d)]
        print("cleanup: %d image tags removed, %d containers checked, scratch directories left: %s"
              % (len(self.images), len(self.containers), ", ".join(left) or "none"))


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
    """docker run flags equal to the compose service's, except /data, --network none and the cap."""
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
    if svc.get("volumes") and any(v.get("target") != "/data" for v in svc["volumes"]):
        sys.exit("compose mounts more than /data on slurm-worker; extend this script first")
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
    if not DRY:
        vols = docker("image", "inspect", "-f", "{{json .Config.Volumes}}", tag)
        if vols not in ("null", "{}", ""):
            sys.exit("image %s declares VOLUME %s, which would create anonymous volumes; refusing" % (tag, vols))
        user = docker("image", "inspect", "-f", "{{.Config.User}}", tag)
        print("built %s from %s: image user %s, declares no VOLUME" % (tag, ref, user or "root"))
    return tag


def seed_synthetic(run, seed_img, rows):
    d = run.scratch("seed", str(rows))
    t0 = time.time()
    run.containers.append(run.name("seeding", str(rows)))
    docker("run", "--rm", "--name", run.name("seeding", str(rows)), *TEST_LIMITS, "--network", "none",
           "--read-only", "--tmpfs", TMPFS_DEFAULT, "-i", *bind(d), seed_img, "python3", "-", str(rows), input=SEED)
    print("seeded %d synthetic rows in %.1fs" % (rows, time.time() - t0))
    return d


def check_real_db(path):
    real = os.path.realpath(path)
    if any(real.startswith(p + "/") for p in PROD_PATHS) or \
            any(name in real.split("/") for name in PROD_VOLUMES | PROD_CONTAINERS):
        sys.exit("refusing %s: give a copy outside docker's storage, not a production volume" % path)
    if not os.path.isfile(real):
        sys.exit("no such file: %s" % path)
    return real


def seed_copy(run, seed_img, real):
    d = run.scratch("seed", "copy")
    size = os.path.getsize(real)
    if not DRY:
        # piped in, so the original keeps its mode; the image user writes its own 0600 file
        run.containers.append(run.name("seeding", "copy"))
        with open(real, "rb") as f:
            r = subprocess.run(["docker", "run", "--rm", "--name", run.name("seeding", "copy"), *TEST_LIMITS,
                                "--network", "none", "--read-only", "-i", *bind(d), "--entrypoint", "sh", seed_img,
                                "-c", "umask 077 && cat > /data/jobs.db"], stdin=f, capture_output=True)
        if r.returncode != 0:
            raise RuntimeError("copying the given jobs.db failed: %s" % r.stderr.decode(errors="replace")[-300:])
    print("copied the given jobs.db copy (%d bytes) into a scratch directory, mode 0600 for the image user" % size)
    return d


def container_logs(container):
    r = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
    return r.stdout + r.stderr  # the worker logs to stderr


def inspect(container):
    out = docker("exec", "-i", container, "python3", "-", input=INSPECT)
    return json.loads(out) if out else {}


def seed_stats(run, seed_img, d):
    c = run.name("stat", os.path.basename(d)[len(run.id) + 1:])
    run.containers.append(c)
    docker("run", "-d", "--name", c, *TEST_LIMITS, "--network", "none", "--read-only", *bind(d, ro=True),
           "--entrypoint", "sleep", seed_img, "600")
    s = inspect(c)
    docker("rm", "-f", c, check=False)
    return s


def trial(run, img_label, img, seed_dir, data_label, svc, tmpfs):
    tag = "%s %s tmpfs=%s" % (img_label, data_label, "on" if tmpfs else "off")
    suffix = "t" if tmpfs else "n"
    d = run.scratch(img_label, data_label, suffix)
    # copied as the image user: the seed file is 0600 or 0644 for that user, the copy 0600
    run.containers.append(run.name("copy", img_label, data_label, suffix))
    docker("run", "--rm", "--name", run.name("copy", img_label, data_label, suffix), *TEST_LIMITS,
           "--network", "none", "--read-only", "--mount", "type=bind,src=%s,dst=/src,readonly" % seed_dir, *bind(d),
           "--entrypoint", "sh", img, "-c", "umask 077 && cp /src/jobs.db /data/jobs.db")
    c = run.name(img_label, data_label, suffix, "run")
    run.containers.append(c)
    t0 = time.time()
    docker("run", "-d", "--name", c, "--network", "none", *bind(d), *run_flags(svc, tmpfs), img)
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
    if not DRY:
        print("   files left by the run: %s" % ", ".join(sorted(os.listdir(d))))
    run.empty_and_remove(d)
    return started, res


def main():
    global DRY, ENV_DIR
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--work-dir", required=True,
                   help="existing directory owned by you, mode 0700, for the bind-mounted scratch directories")
    p.add_argument("--seed-ref", required=True, help="ref whose worker writes the starting jobs.db (the deployed one)")
    p.add_argument("--image", action="append", required=True, metavar="LABEL=REF",
                   help="image to test, built from slurm-worker/ at REF; repeat (e.g. proof=..., candidate=...)")
    p.add_argument("--compose-ref", help="ref whose docker-compose.yaml gives the run flags (default: each image's ref)")
    p.add_argument("--rows", action="append", type=int, default=[], help="synthetic row count; repeat")
    p.add_argument("--real-db", help="path to a COPY of a real jobs.db (never the live file); read, never changed")
    p.add_argument("--dry-run", action="store_true", help="print the docker commands only")
    a = p.parse_args()
    DRY = a.dry_run
    if not a.rows and not a.real_db:
        p.error("give --rows and/or --real-db")
    work = check_work_dir(a.work_dir)
    real_db = check_real_db(a.real_db) if a.real_db else None
    images = [x.split("=", 1) for x in a.image]
    run = Run(work)
    tmp = tempfile.mkdtemp(prefix="slurmmig-")
    ENV_DIR = tmp
    summary = []
    try:
        mnt, fstype = filesystem(work)
        print("run id %s; every test container runs with %s" % (run.id, " ".join(TEST_LIMITS)))
        print("/data is a bind mount of a subdirectory of %s (filesystem %s, mounted at %s); no docker volumes"
              % (work, fstype, mnt))
        seed_img = build(run, a.seed_ref, "seed", tmp)
        run.cleaner = seed_img
        built = [(label, ref, build(run, ref, label, tmp)) for label, ref in images]
        datasets = [("rows%d" % n, seed_synthetic(run, seed_img, n)) for n in a.rows]
        if real_db:
            datasets.append(("copy", seed_copy(run, seed_img, real_db)))
        for data_label, seed_dir in datasets:
            before = {} if DRY else seed_stats(run, seed_img, seed_dir)
            print("\n#### dataset %s: before rows %s  max(seq) %s  quick_check %s  key %s  bytes %s" % (
                data_label, before.get("rows"), before.get("max_seq"), before.get("quick_check"),
                before.get("key"), before.get("bytes")))
            for label, ref, img in built:
                ctmp = tempfile.mkdtemp(dir=tmp)
                svc = compose_settings(a.compose_ref or ref, ctmp)
                for tmpfs in (False, True):
                    started, res = trial(run, label, img, seed_dir, data_label, svc, tmpfs)
                    same = bool(res) and res.get("rows") == before.get("rows") and \
                        (before.get("max_seq") is None or res.get("max_seq") == before.get("max_seq")) and \
                        res.get("quick_check") == "ok"
                    summary.append((label, data_label, tmpfs, started, same))
            run.empty_and_remove(seed_dir)
        print("\n#### summary (PASS = started, same rows and MAX(seq) as before, quick_check ok)")
        for label, data_label, tmpfs, started, same in summary:
            print("  %-10s %-10s tmpfs=%-3s %s" % (label, data_label, "on" if tmpfs else "off",
                                                    "PASS" if started and same else "FAIL"))
    finally:
        run.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
