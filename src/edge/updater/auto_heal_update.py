#!/usr/bin/env python3
"""auto-heal-update — install a versioned robot release from S3.

Replaces ad-hoc file pushes (base64 chunks through SSM Run Command parameters) with
a release model:

  publisher (laptop/CI)                         robot (this script, as root)
  ─────────────────────                         ────────────────────────────
  robot-releases/<id>/files/...   ─── S3 ───►   fetch with the ROBOT'S OWN credentials
  robot-releases/<id>/manifest.json             (IoT credential provider: device cert +
                                                 role alias, same as gst_webrtc_master)
                                                verify sha256 of every file
                                                syntax-check (.py compile, .sh bash -n)
                                                refuse while the robot carries an object
                                                drift guard vs. the last installed sha
                                                back up, atomic replace, daemon-reload
                                                restart only the affected units
                                                health check -> automatic rollback

Commands:
  auto-heal-update apply <release-id> [--force-while-carrying] [--allow-drift]
  auto-heal-update rollback            # restore the files the last release replaced
  auto-heal-update status              # current release + per-file sha / drift

The manifest is the release's commit point: the publisher uploads it LAST, so a
release without a manifest is incomplete and cannot be applied.

Security: whoever can write robot-releases/ in the bucket can run code on the robot as
root. Keep write access to that prefix limited to deployers. Destinations are also
restricted to ALLOWED_DEST_PREFIXES / ALLOWED_UNITS below, so a manifest cannot write
arbitrary system files or restart arbitrary services.
"""

import argparse
import datetime as _dt
import hashlib
import json
import os
import pwd
import grp
import shutil
import subprocess
import sys
import time

STATE_DIR = os.environ.get("AUTO_HEAL_UPDATE_STATE", "/var/lib/auto-heal")
LOG_PATH = os.environ.get("AUTO_HEAL_UPDATE_LOG", "/var/log/auto-heal/update.log")
CARRYING_FLAG = "/dev/shm/auto-heal-carrying"   # nosec B108 - fixed path shared with gst_webrtc_master.py; only its presence is read
PREFIX = "robot-releases"
HEALTH_WAIT_S = 10

# Where a release may write, and which units it may restart. Anything else in a
# manifest is rejected before any file is touched.
ALLOWED_DEST_PREFIXES = (
    "/home/jetson/webrtc/",
    "/home/jetson/verifycam/",
    "/home/jetson/voice/",
    "/etc/auto-heal/",
)
ALLOWED_DEST_EXACT = (
    "/etc/systemd/system/gst-webrtc-master.service",
    "/etc/systemd/system/auto-heal-verifycam.service",
    "/etc/systemd/system/auto-heal-voice.service",
)
ALLOWED_UNITS = (
    "gst-webrtc-master.service",
    "auto-heal-verifycam.service",
    "auto-heal-voice.service",
)


class UpdateError(RuntimeError):
    pass


# --------------------------------------------------------------------------- utils
def log(msg):
    line = f"{_dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None).isoformat(timespec='seconds')}Z {msg}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def validate_manifest(m):
    """Raise UpdateError unless the manifest is well-formed and stays inside the
    allowlists. Pure — unit-tested offline."""
    if not isinstance(m, dict) or not m.get("release_id") or not isinstance(m.get("files"), list):
        raise UpdateError("manifest missing release_id/files")
    if not m["files"]:
        raise UpdateError("manifest has no files")
    seen = set()
    for f in m["files"]:
        for k in ("key", "dest", "sha256"):
            if not f.get(k):
                raise UpdateError(f"manifest entry missing {k}: {f}")
        dest = os.path.normpath(f["dest"])
        if dest != f["dest"] or ".." in f["dest"].split("/"):
            raise UpdateError(f"non-canonical dest path: {f['dest']}")
        if not (dest in ALLOWED_DEST_EXACT or dest.startswith(ALLOWED_DEST_PREFIXES)):
            raise UpdateError(f"dest not allowed: {dest}")
        if dest in seen:
            raise UpdateError(f"duplicate dest: {dest}")
        seen.add(dest)
        if len(f["sha256"]) != 64:
            raise UpdateError(f"bad sha256 for {dest}")
        if not f["key"].startswith(f"{PREFIX}/{m['release_id']}/"):
            raise UpdateError(f"key outside this release: {f['key']}")
        for u in f.get("units", []):
            if u not in ALLOWED_UNITS:
                raise UpdateError(f"unit not allowed: {u}")
        mode = f.get("mode", "0644")
        if not (isinstance(mode, str) and len(mode) == 4 and set(mode) <= set("01234567")):
            raise UpdateError(f"bad mode {mode!r} for {dest}")
    return m


def syntax_check(path):
    if path.endswith(".py"):
        # Compile in this process (no child interpreter, nothing written to __pycache__).
        try:
            with open(path, "rb") as f:
                compile(f.read(), path, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            raise UpdateError(f"python syntax error in {path}: {str(e)[:300]}")
    elif path.endswith(".sh"):
        r = subprocess.run(["bash", "-n", path], capture_output=True, text=True)  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit - path validated by the manifest allowlist, no shell
        if r.returncode:
            raise UpdateError(f"shell syntax error in {path}: {r.stderr.strip()[:300]}")


def _chown(path, owner):
    if not owner:
        return
    user, _, group = owner.partition(":")
    uid = pwd.getpwnam(user).pw_uid
    gid = grp.getgrnam(group or user).gr_gid
    os.chown(path, uid, gid)


def install_atomic(src, dest, mode, owner):
    """Copy src next to dest, set mode/owner, then rename over dest (atomic on the
    same filesystem) so a running reader never sees a half-written file."""
    d = os.path.dirname(dest)
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f".{os.path.basename(dest)}.auto-heal-new")
    shutil.copyfile(src, tmp)
    os.chmod(tmp, int(mode, 8))
    _chown(tmp, owner)
    os.replace(tmp, dest)


# ------------------------------------------------------------------ AWS access
def robot_session():
    """boto3 session from the robot's IoT credential provider (device cert + role
    alias of the ACTIVE backend). No stored AWS keys on the robot."""
    import boto3
    import requests
    sys.path.insert(0, "/etc/auto-heal")
    from backend_config import load_backend_config
    cfg = load_backend_config()
    url = f"https://{cfg['iot_cred_endpoint']}/role-aliases/{cfg['role_alias']}/credentials"
    r = requests.get(url, headers={"x-amzn-iot-thingname": cfg["thing_name"]},
                     cert=(cfg["cert_path"], cfg["key_path"]), verify=cfg["ca_path"], timeout=10)
    r.raise_for_status()
    c = r.json()["credentials"]
    sess = boto3.session.Session(aws_access_key_id=c["accessKeyId"],
                                 aws_secret_access_key=c["secretAccessKey"],
                                 aws_session_token=c["sessionToken"],
                                 region_name=cfg["region"])
    return sess, cfg


def default_bucket(sess, region):
    account = sess.client("sts").get_caller_identity()["Account"]
    return f"auto-heal-shared-{account}-{region}"


# ------------------------------------------------------------------ systemd
def systemctl(*args):
    return subprocess.run(["systemctl", *args], capture_output=True, text=True)  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit - unit names from the manifest allowlist, no shell


def unit_healthy(unit, restarts_before):
    """Active, and not restart-looping since we restarted it."""
    if systemctl("is-active", unit).stdout.strip() != "active":
        return False
    r = systemctl("show", unit, "-p", "NRestarts", "--value").stdout.strip()
    try:
        return int(r or 0) <= restarts_before
    except ValueError:
        return True


def restart_units(units):
    """Restart units, wait, health-check. Returns list of unhealthy units."""
    before = {}
    for u in units:
        r = systemctl("show", u, "-p", "NRestarts", "--value").stdout.strip()
        before[u] = int(r) if r.isdigit() else 0
        systemctl("reset-failed", u)
        log(f"restarting {u}")
        systemctl("restart", u)
    time.sleep(HEALTH_WAIT_S)
    return [u for u in units if not unit_healthy(u, before[u])]


# ------------------------------------------------------------------ commands
class Updater:
    def __init__(self, fetch, state_dir=STATE_DIR, restart=restart_units, daemon_reload=None):
        self.fetch = fetch                      # fetch(key) -> bytes
        self.state_dir = state_dir
        self.restart = restart
        self.daemon_reload = daemon_reload or (lambda: systemctl("daemon-reload"))
        self.deployed_path = os.path.join(state_dir, "deployed.json")

    def _release_dir(self, rid):
        return os.path.join(self.state_dir, "releases", rid)

    def apply(self, release_id, force_while_carrying=False, allow_drift=False):
        if os.path.exists(CARRYING_FLAG) and not force_while_carrying:
            raise UpdateError("robot is carrying an object (flag "
                              f"{CARRYING_FLAG}); put it down first or pass "
                              "--force-while-carrying (a restart forgets the carrying state)")
        manifest = validate_manifest(json.loads(self.fetch(f"{PREFIX}/{release_id}/manifest.json")))
        if manifest["release_id"] != release_id:
            raise UpdateError("manifest release_id mismatch")
        rdir = self._release_dir(release_id)
        staged, backup = os.path.join(rdir, "staged"), os.path.join(rdir, "backup")
        shutil.rmtree(rdir, ignore_errors=True)
        os.makedirs(staged); os.makedirs(backup)

        # 1) stage + verify everything BEFORE touching a live file
        for i, f in enumerate(manifest["files"]):
            data = self.fetch(f["key"])
            got = hashlib.sha256(data).hexdigest()
            if got != f["sha256"]:
                raise UpdateError(f"sha256 mismatch for {f['key']}: {got}")
            p = os.path.join(staged, f"{i:03d}_{os.path.basename(f['dest'])}")
            with open(p, "wb") as fh:
                fh.write(data)
            syntax_check(p)
            f["_staged"] = p

        # 2) drift guard: a live file that differs from what we last installed was
        #    edited on the robot — don't silently clobber it.
        deployed = _load_json(self.deployed_path, {"files": {}, "history": []})
        drift = []
        for f in manifest["files"]:
            rec = deployed["files"].get(f["dest"])
            if rec and os.path.exists(f["dest"]) and sha256_file(f["dest"]) != rec["sha256"]:
                drift.append(f["dest"])
        if drift and not allow_drift:
            raise UpdateError(f"live files changed since the last release: {drift} "
                              "(inspect them; pass --allow-drift to overwrite)")

        # 3) back up + install
        changed, units = [], []
        for i, f in enumerate(manifest["files"]):
            dest = f["dest"]
            if os.path.exists(dest) and sha256_file(dest) == f["sha256"]:
                continue                                    # already current
            b = os.path.join(backup, f"{i:03d}_{os.path.basename(dest)}")
            if os.path.exists(dest):
                shutil.copy2(dest, b)
            changed.append({"dest": dest, "backup": b if os.path.exists(b) else None,
                            "mode": f.get("mode", "0644"), "owner": f.get("owner")})
            install_atomic(f["_staged"], dest, f.get("mode", "0644"), f.get("owner"))
            log(f"installed {dest} ({f['sha256'][:12]})")
            units += [u for u in f.get("units", []) if u not in units]
        _save_json(os.path.join(rdir, "changed.json"), changed)

        if not changed:
            log(f"release {release_id}: nothing to change")
            return {"release_id": release_id, "changed": [], "restarted": [], "status": "noop"}

        if any(c["dest"].startswith("/etc/systemd/system/") for c in changed):
            self.daemon_reload()
        bad = self.restart(units) if units else []
        if bad:
            log(f"unhealthy after update: {bad} — rolling back")
            self._restore(changed)
            self.daemon_reload()
            still = self.restart(units)
            raise UpdateError(f"release {release_id} rolled back: unhealthy units {bad}"
                              + (f"; still unhealthy after rollback: {still}" if still else ""))

        for f in manifest["files"]:
            deployed["files"][f["dest"]] = {"sha256": f["sha256"], "release_id": release_id}
        deployed["current_release"] = release_id
        deployed["history"] = (deployed.get("history", []) + [{
            "release_id": release_id, "applied_at": time.time(),
            "git_commit": manifest.get("git_commit"), "changed": [c["dest"] for c in changed]}])[-20:]
        _save_json(self.deployed_path, deployed)
        log(f"release {release_id} applied: {len(changed)} file(s), restarted {units}")
        return {"release_id": release_id, "changed": [c["dest"] for c in changed],
                "restarted": units, "status": "applied"}

    def _restore(self, changed):
        for c in changed:
            if c["backup"]:
                install_atomic(c["backup"], c["dest"], c["mode"], c["owner"])
                log(f"restored {c['dest']}")
            elif os.path.exists(c["dest"]):
                os.remove(c["dest"])                        # file was new in the release
                log(f"removed new file {c['dest']}")

    def rollback(self, force_while_carrying=False):
        if os.path.exists(CARRYING_FLAG) and not force_while_carrying:
            raise UpdateError("robot is carrying an object; pass --force-while-carrying")
        deployed = _load_json(self.deployed_path, {"files": {}, "history": []})
        hist = deployed.get("history", [])
        if not hist:
            raise UpdateError("no release history to roll back")
        last = hist[-1]["release_id"]
        changed = _load_json(os.path.join(self._release_dir(last), "changed.json"), None)
        if changed is None:
            raise UpdateError(f"no backup record for release {last}")
        self._restore(changed)
        if any(c["dest"].startswith("/etc/systemd/system/") for c in changed):
            self.daemon_reload()
        manifest_units = sorted({u for c in changed for u in _units_for(c["dest"])})
        bad = self.restart(manifest_units) if manifest_units else []
        for c in changed:
            if c["backup"] and os.path.exists(c["dest"]):
                deployed["files"][c["dest"]] = {"sha256": sha256_file(c["dest"]),
                                                "release_id": f"rollback-of-{last}"}
            else:
                deployed["files"].pop(c["dest"], None)
        deployed["history"] = hist[:-1]
        deployed["current_release"] = hist[-2]["release_id"] if len(hist) > 1 else None
        _save_json(self.deployed_path, deployed)
        log(f"rolled back {last}; unhealthy: {bad}")
        return {"rolled_back": last, "restarted": manifest_units, "unhealthy": bad}

    def status(self):
        deployed = _load_json(self.deployed_path, {"files": {}, "history": []})
        files = {}
        for dest, rec in deployed["files"].items():
            cur = sha256_file(dest) if os.path.exists(dest) else None
            files[dest] = {"release_id": rec["release_id"], "expected": rec["sha256"][:12],
                           "drift": cur != rec["sha256"]}
        return {"current_release": deployed.get("current_release"),
                "carrying": os.path.exists(CARRYING_FLAG), "files": files,
                "history": [h["release_id"] for h in deployed.get("history", [])]}


def _units_for(dest):
    """Units affected by a destination path (used by rollback, which has no manifest)."""
    m = {"/home/jetson/webrtc/": "gst-webrtc-master.service",
         "/home/jetson/verifycam/": "auto-heal-verifycam.service",
         "/home/jetson/voice/": "auto-heal-voice.service"}
    out = [u for p, u in m.items() if dest.startswith(p)]
    base = os.path.basename(dest)
    if dest.startswith("/etc/systemd/system/") and base in ALLOWED_UNITS:
        out.append(base)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="auto-heal-update")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply"); a.add_argument("release_id")
    a.add_argument("--bucket"); a.add_argument("--force-while-carrying", action="store_true")
    a.add_argument("--allow-drift", action="store_true")
    r = sub.add_parser("rollback"); r.add_argument("--force-while-carrying", action="store_true")
    sub.add_parser("status")
    args = ap.parse_args(argv)
    if os.geteuid() != 0:
        print("auto-heal-update must run as root", file=sys.stderr)
        return 2
    try:
        if args.cmd == "status":
            out = Updater(fetch=None).status()
        elif args.cmd == "rollback":
            out = Updater(fetch=None).rollback(args.force_while_carrying)
        else:
            sess, cfg = robot_session()
            bucket = args.bucket or default_bucket(sess, cfg["region"])
            s3 = sess.client("s3")
            log(f"apply {args.release_id} from s3://{bucket}/{PREFIX}/ (backend region {cfg['region']})")
            fetch = lambda key: s3.get_object(Bucket=bucket, Key=key)["Body"].read()  # noqa: E731
            out = Updater(fetch=fetch).apply(args.release_id, args.force_while_carrying,
                                             args.allow_drift)
        print(json.dumps(out, indent=2))
        return 0
    except UpdateError as e:
        log(f"FAILED: {e}")
        print(json.dumps({"status": "failed", "error": str(e)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
