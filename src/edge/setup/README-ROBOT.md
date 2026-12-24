# auto-heal robot setup

This bundle was produced by `scripts/register-robot.sh` (run by `deploy.sh`) for one
account + region. It contains the robot's identity (certificate and **private key**), an
SSM activation, the robot software and the installer.

> Treat the zip like a password. Copy it to the robot over `scp`, unzip it there, and delete
> your local copy and the copy in the robot's home directory when you are done.

## Prerequisites (the robot itself, not installed by this bundle)

- Ubuntu 22.04 on a Jetson Orin Nano (the installer also runs on x86-64 for testing).
- ROS 2 Humble and the Yahboom M3Pro workspace at `/home/jetson/yahboomcar_ws` (package
  `arm_interface`), with the camera and arm-kinematics nodes available. The installer refuses to
  continue without them (`--skip-ros-check` overrides that).
- A user named `jetson` (the Greengrass recipes and services run as that user).
- Internet access to GitHub (Greengrass Lite), `amazontrust.com`, the SSM agent bucket and AWS.

## Install

```bash
unzip auto-heal-robot-*.zip && cd auto-heal-robot
sudo ./install-robot.sh --dry-run      # read what it will do
sudo ./install-robot.sh
```

Options: `--with-verifycam` (side USB camera to KVS), `--with-voice`, `--build-kvssink`
(30+ minutes), `--ggl-version vX.Y.Z --ggl-sha256 <hash>` (another Greengrass Lite release; the default is the tested v2.7.0), `--skip-apt`, `--skip-greengrass`,
`--skip-ssm`, `--force-units`, `--skip-ros-check`.

What happens, in order: clock sync, packages, Greengrass Lite with this bundle's connection kit,
the `/etc/auto-heal/backends/<name>` layout (and `/etc/greengrass` as a symlink into it), the
robot software under `/home/jetson`, SSM registration, the four Greengrass components, systemd
services, and (if asked) the `kvssink` plugin. Every step can be re-run.

## Check it worked

On the robot:

```bash
sudo switch-backend.sh --status        # backend, region, thing, endpoints
sudo ggl-cli status                    # Greengrass components
systemctl status gst-webrtc-master
tail -f /var/log/auto-heal/gst_webrtc_master.log
```

From your computer (same account + region as the deployment):

```bash
scripts/verify-robot.sh --region <region> --wait 120
```

It confirms the robot is Online in Systems Manager and prints the state of its services.

## Not automated

- **Drive calibration** is robot specific. Until you run `edge/webrtc/drive_calibrate.py`
  (supervised, clear floor) the robot uses uncalibrated defaults.
- **kvssink** (the KVS GStreamer plugin) is built only with `--build-kvssink`.
- **Voice commands** need the `SenseVoiceSmall` model in `/home/jetson/MODELS/asr/`
  and `pip3 install funasr==1.4.29 torch==2.14.1 webrtcvad==2.0.10` (on a Jetson you can use
  NVIDIA's JetPack build of torch instead); the unit is installed but not enabled.
- **Side camera**: `verifycam_stream.sh` expects the USB webcam at `/dev/video2`; edit it for
  your device.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `certificate is not yet valid` / TLS errors | The clock is wrong: `timedatectl status`, `sudo timedatectl set-ntp true` |
| SSM registration failed | The activation expires (default 7 days) and works once. Re-run `scripts/register-robot.sh --force` for a fresh bundle |
| `ggl.core.*` units fail to start | `sudo switch-backend.sh --status`; check `/etc/auto-heal/backends/<name>/greengrass` is readable (certs mode 644) |
| `arm_interface` not importable | Source the Yahboom workspace, or fix the build; see Prerequisites |
