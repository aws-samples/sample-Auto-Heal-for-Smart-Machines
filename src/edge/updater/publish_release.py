#!/usr/bin/env python3
"""Publish a robot release to S3 and (optionally) apply it on the robot.

  python3 src/edge/updater/publish_release.py publish --region us-east-1 [-c webrtc ...]
          [--apply --instance-id mi-... --ssm-region us-east-2] [--dry-run]
  python3 src/edge/updater/publish_release.py apply    <release-id> --instance-id ... --ssm-region ...
  python3 src/edge/updater/publish_release.py rollback --instance-id ... --ssm-region ...
  python3 src/edge/updater/publish_release.py status   --instance-id ... --ssm-region ...
  python3 src/edge/updater/publish_release.py bootstrap --region us-east-1 --instance-id ... --ssm-region ...

publish: uploads every file of the selected components to
  s3://auto-heal-shared-<account>-<region>/robot-releases/<release-id>/files/...
with an S3 SHA-256 checksum, then uploads manifest.json LAST (the commit point).
<region> is the robot's ACTIVE backend region (the robot reads from that bucket with
its own IoT credentials). The release id is <UTC time>-<git sha>[-dirty].

apply/rollback/status: one short SSM Run Command that invokes auto-heal-update on the
robot (the robot pulls the files itself — nothing is pushed through SSM).

bootstrap: one-time install of auto-heal-update itself, from a short-lived presigned
S3 URL (works before the robot's role has S3 read access).

Credentials: standard boto3 resolution (--profile, AWS_PROFILE, env, ...).
"""

import argparse
import datetime as _dt
import hashlib
import json
import os
import subprocess
import sys
import time

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
PREFIX = "robot-releases"

# component -> files. units = services restarted when that file changes.
J = "jetson:jetson"
R = "root:root"
COMPONENTS = {
    "webrtc": [
        ("src/edge/webrtc/gst_webrtc_master.py", "/home/jetson/webrtc/gst_webrtc_master.py",
         "0644", J, ["gst-webrtc-master.service"]),
        # imported by gst_webrtc_master.py: ship them together
        ("src/edge/webrtc/robot_safety.py", "/home/jetson/webrtc/robot_safety.py",
         "0644", J, ["gst-webrtc-master.service"]),
    ],
    "verifycam": [
        ("src/edge/verifycam/verifycam_stream.sh", "/home/jetson/verifycam/verifycam_stream.sh",
         "0755", J, ["auto-heal-verifycam.service"]),
        ("src/edge/verifycam/auto-heal-verifycam.service", "/etc/systemd/system/auto-heal-verifycam.service",
         "0644", R, ["auto-heal-verifycam.service"]),
    ],
    "voice": [
        ("src/edge/voice/voice_command.py", "/home/jetson/voice/voice_command.py",
         "0644", J, ["auto-heal-voice.service"]),
        ("src/edge/voice/auto-heal-voice.service", "/etc/systemd/system/auto-heal-voice.service",
         "0644", R, ["auto-heal-voice.service"]),
    ],
    "backend-switch": [
        (f"src/edge/backend-switch/{n}", f"/etc/auto-heal/{n}", "0644" if n.endswith(".py") else "0755", R, [])
        for n in ("backend_config.py", "backend_config.sh", "switch-backend.sh",
                  "provision-backend.sh", "setup-greengrass-symlink.sh")
    ],
    "updater": [
        ("src/edge/updater/auto_heal_update.py", "/etc/auto-heal/auto_heal_update.py", "0755", R, []),
    ],
}


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def git(*args):
    return subprocess.run(["git", "-C", REPO, *args], capture_output=True, text=True).stdout.strip()  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit - git subcommands from this script, no shell


def release_id(paths):
    sha = git("rev-parse", "--short", "HEAD") or "nogit"
    dirty = bool(git("status", "--porcelain", "--", *paths))
    ts = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None).strftime("%Y%m%dT%H%M%SZ")
    return f"{ts}-{sha}{'-dirty' if dirty else ''}"


def build_manifest(components, rid):
    files = []
    for comp in components:
        for src, dest, mode, owner, units in COMPONENTS[comp]:
            p = os.path.join(REPO, src)
            if not os.path.isfile(p):
                raise SystemExit(f"missing file {src}")
            files.append({"component": comp, "src": src, "dest": dest, "mode": mode,
                          "owner": owner, "units": units, "sha256": sha256(p),
                          "key": f"{PREFIX}/{rid}/files/{dest.lstrip('/')}"})
    return {"release_id": rid, "created_at": _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None).isoformat() + "Z",
            "created_by": os.environ.get("USER", "unknown"),
            "git_commit": git("rev-parse", "HEAD") or None,
            "git_dirty": rid.endswith("-dirty"), "components": components, "files": files}


def session(profile, region):
    import boto3
    return boto3.session.Session(profile_name=profile, region_name=region)


def bucket_for(sess, region, override):
    if override:
        return override
    acct = sess.client("sts").get_caller_identity()["Account"]
    return f"auto-heal-shared-{acct}-{region}"


def run_on_robot(sess_ssm, instance_id, command, timeout_s=300):
    ssm = sess_ssm.client("ssm")
    cid = ssm.send_command(InstanceIds=[instance_id], DocumentName="AWS-RunShellScript",
                           Comment="auto-heal-update",
                           Parameters={"commands": [command], "executionTimeout": [str(timeout_s)]}
                           )["Command"]["CommandId"]
    deadline = time.time() + timeout_s + 30
    while time.time() < deadline:
        time.sleep(3)
        try:
            inv = ssm.get_command_invocation(CommandId=cid, InstanceId=instance_id)
        except ssm.exceptions.InvocationDoesNotExist:
            continue
        if inv["Status"] in ("Success", "Failed", "Cancelled", "TimedOut"):
            print(inv.get("StandardOutputContent", ""))
            if inv.get("StandardErrorContent"):
                print(inv["StandardErrorContent"], file=sys.stderr)
            return inv["Status"] == "Success"
    print("timed out waiting for the robot", file=sys.stderr)
    return False


def check_robot_online(sess_ssm, instance_id):
    info = sess_ssm.client("ssm").describe_instance_information(
        Filters=[{"Key": "InstanceIds", "Values": [instance_id]}])["InstanceInformationList"]
    status = info[0]["PingStatus"] if info else "NotRegistered"
    if status != "Online":
        raise SystemExit(f"robot {instance_id} SSM status is {status} — restart amazon-ssm-agent "
                         "on the robot (or check its network) and retry")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def robot_args(p):
        p.add_argument("--instance-id", required=True)
        p.add_argument("--ssm-region", required=True, help="region the robot is SSM-registered in")

    p = sub.add_parser("publish")
    p.add_argument("--region", required=True, help="robot's ACTIVE backend region")
    p.add_argument("--bucket")
    p.add_argument("-c", "--component", action="append", choices=sorted(COMPONENTS))
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--instance-id"); p.add_argument("--ssm-region")
    p.add_argument("--force-while-carrying", action="store_true")
    p.add_argument("--allow-drift", action="store_true")

    a = sub.add_parser("apply"); a.add_argument("release_id"); robot_args(a)
    a.add_argument("--force-while-carrying", action="store_true")
    a.add_argument("--allow-drift", action="store_true")
    r = sub.add_parser("rollback"); robot_args(r)
    r.add_argument("--force-while-carrying", action="store_true")
    s = sub.add_parser("status"); robot_args(s)
    b = sub.add_parser("bootstrap"); robot_args(b)
    b.add_argument("--region", required=True); b.add_argument("--bucket")
    args = ap.parse_args()

    def flags(x):
        return " ".join(f for f, on in (("--force-while-carrying", getattr(x, "force_while_carrying", False)),
                                        ("--allow-drift", getattr(x, "allow_drift", False))) if on)

    if args.cmd == "publish":
        comps = args.component or sorted(COMPONENTS)
        srcs = [f[0] for c in comps for f in COMPONENTS[c]]
        rid = release_id(srcs)
        manifest = build_manifest(comps, rid)
        print(json.dumps({"release_id": rid, "files": [(f["dest"], f["sha256"][:12]) for f in manifest["files"]]}, indent=2))
        if manifest["git_dirty"]:
            print("WARNING: release includes uncommitted changes (-dirty); commit first for traceability",
                  file=sys.stderr)
        if args.dry_run:
            return 0
        sess = session(args.profile, args.region)
        bucket = bucket_for(sess, args.region, args.bucket)
        s3 = sess.client("s3")
        for f in manifest["files"]:
            with open(os.path.join(REPO, f["src"]), "rb") as fh:
                s3.put_object(Bucket=bucket, Key=f["key"], Body=fh.read(), ChecksumAlgorithm="SHA256",
                              Metadata={"sha256": f["sha256"]})
        s3.put_object(Bucket=bucket, Key=f"{PREFIX}/{rid}/manifest.json",
                      Body=json.dumps(manifest, indent=2).encode(), ContentType="application/json",
                      ChecksumAlgorithm="SHA256")
        print(f"published s3://{bucket}/{PREFIX}/{rid}/")
        if args.apply:
            if not (args.instance_id and args.ssm_region):
                raise SystemExit("--apply needs --instance-id and --ssm-region")
            ss = session(args.profile, args.ssm_region)
            check_robot_online(ss, args.instance_id)
            ok = run_on_robot(ss, args.instance_id, f"auto-heal-update apply {rid} {flags(args)}".strip())
            return 0 if ok else 1
        print(f"apply with: publish_release.py apply {rid} --instance-id <id> --ssm-region <region>")
        return 0

    ss = session(args.profile, args.ssm_region)
    check_robot_online(ss, args.instance_id)
    if args.cmd == "apply":
        return 0 if run_on_robot(ss, args.instance_id,
                                 f"auto-heal-update apply {args.release_id} {flags(args)}".strip()) else 1
    if args.cmd == "rollback":
        return 0 if run_on_robot(ss, args.instance_id, f"auto-heal-update rollback {flags(args)}".strip()) else 1
    if args.cmd == "status":
        return 0 if run_on_robot(ss, args.instance_id, "auto-heal-update status", 60) else 1

    # bootstrap: install the updater from a presigned URL (valid 10 min), sha-checked.
    src = os.path.join(REPO, "src/edge/updater/auto_heal_update.py")
    digest = sha256(src)
    sess = session(args.profile, args.region)
    bucket = bucket_for(sess, args.region, args.bucket)
    s3 = sess.client("s3")
    key = f"{PREFIX}/bootstrap/{digest}/auto_heal_update.py"
    with open(src, "rb") as fh:
        s3.put_object(Bucket=bucket, Key=key, Body=fh.read(), ChecksumAlgorithm="SHA256")
    url = s3.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=600)
    cmd = (f"set -e; T=$(mktemp); curl -fsSL '{url}' -o \"$T\"; "
           f"echo '{digest}  '\"$T\" | sha256sum -c -; "
           "install -d -m 0755 /etc/auto-heal /var/lib/auto-heal; "
           "install -m 0755 -o root -g root \"$T\" /etc/auto-heal/auto_heal_update.py; rm -f \"$T\"; "
           "ln -sf /etc/auto-heal/auto_heal_update.py /usr/local/bin/auto-heal-update; "
           "auto-heal-update status")
    return 0 if run_on_robot(ss, args.instance_id, cmd, 120) else 1


if __name__ == "__main__":
    sys.exit(main())
