# auto-heal backend switcher

Lets the robot flip between pre-provisioned cloud backends (different AWS
account and/or region) with one command and no re-provisioning per switch.

## Why

The robot's Greengrass identity (Thing, device cert, private key, role alias)
is issued by one AWS account's IoT Core and cannot authenticate to a
different account's IoT Core — that's a hard security boundary, not a config
value. So "switch backend" has two different costs:

- **Provisioning** (slow, done once per backend): run Greengrass fleet
  provisioning / download a connection kit for the target account+region,
  producing a new Thing + cert + `config.yaml`.
- **Switching** (fast, done every time you flip): point the robot at an
  *already-provisioned* backend's identity and resource names.

This tool makes switching fast by keeping every provisioned backend's
Greengrass identity on disk simultaneously, and switching between them with a
symlink flip + service restart.

## Layout on the robot

```
/etc/auto-heal/
  backend_config.sh          # shared bash helper (sourced by edge shell scripts)
  backend_config.py          # shared python helper (imported by edge python scripts)
  backends/
    us-east-2/
      backend.env            # REGION, KVS_STREAM_NAME, KVS_CHANNEL_NAME, SSM_TURN_PARAM
      greengrass/            # this backend's Thing: config.yaml, device.pem.crt,
                              #   private.pem.key, AmazonRootCA1.pem
    eu-central-1-frankfurt/
      backend.env
      greengrass/
  active -> backends/us-east-2        # symlink: which backend is selected
/etc/greengrass -> /etc/auto-heal/active/greengrass   # symlink: Nucleus's normal
                                                       #   config path, now backend-scoped
```

Every edge script resolves:
- region / KVS stream+channel names / SSM TURN parameter path from
  `/etc/auto-heal/active/backend.env`
- IoT data endpoint, credentials endpoint, role alias, thing name, cert/key/CA
  paths from `/etc/greengrass/config.yaml` (the standard Greengrass path,
  which is now itself a symlink into the active backend)

No script contains a hardcoded region, endpoint, or resource name, and none
of them silently fall back to a previous backend's values if the active one
can't be read — a missing/incomplete backend is a loud startup failure.

## One-time setup on a new robot

```bash
sudo mkdir -p /etc/auto-heal
sudo cp backend_config.sh backend_config.py switch-backend.sh provision-backend.sh \
        setup-greengrass-symlink.sh generate-connection-kit.sh /etc/auto-heal/
sudo chmod +x /etc/auto-heal/*.sh
sudo ln -sf /etc/auto-heal/switch-backend.sh /usr/local/bin/switch-backend.sh
sudo ln -sf /etc/auto-heal/provision-backend.sh /usr/local/bin/provision-backend.sh
sudo ln -sf /etc/auto-heal/setup-greengrass-symlink.sh /usr/local/bin/setup-greengrass-symlink.sh
sudo pip3 install pyyaml==6.0.4   # backend_config.py dependency, if not already present
```

### Make `/etc/greengrass` a symlink (one-time, required before switching)

Greengrass **Lite** installs `/etc/greengrass` as a REAL directory and caches its
config in a database (`/var/lib/greengrass/config.db`). The switcher needs
`/etc/greengrass` to be a **symlink** into the active backend. Convert it ONCE,
after the robot's current backend has been provisioned as a backend dir (e.g.
`us-east-2`) and selected as active:

```bash
sudo systemctl stop greengrass-lite.target
sudo setup-greengrass-symlink.sh      # migrates the live dir into the active
                                      # backend + replaces /etc/greengrass with a symlink
```

This backs up the original directory to `/etc/greengrass.pre-symlink.<ts>`. After
it runs once, `switch-backend.sh` can flip backends. (`switch-backend.sh` refuses
to run while `/etc/greengrass` is still a real directory, pointing you here.)

## Provisioning a backend (once per account/region)

A backend is one AWS **account + region**. Standing one up has two halves: the
**cloud side** (CDK stacks) and the **robot side** (a Greengrass connection kit
provisioned into `/etc/auto-heal/backends/<name>/`).

### 1. Deploy the cloud stacks for the target account/region

Deploy the auto-heal stacks into the target account/region (see the top-level
README's "Multi-region backends" deploy order). At minimum the robot needs:
`network`, `storage`, `greengrass`, `iot`, `kvs`, and `webrtc` (coturn + the
WebRTC server). The `greengrass` stack creates the **Thing, token-exchange role
alias, and IoT policies** — but **not** the device certificate.

### 2. Generate the Greengrass connection kit

The device certificate can't be created by CloudFormation, so a helper script
mints it and assembles the kit. **It operates in whichever AWS account your
current credentials point to**, and takes the region as an argument. Pass
`--account <id>` to have it *verify* the credentials match the account you
intend (it refuses on mismatch), so you can't register the robot identity in the
wrong account:

```bash
# From this directory, with credentials for the TARGET account exported.
# Current-credentials account:
./generate-connection-kit.sh <region> --out ./kits

# A specific/different account (verified against your credentials):
#   e.g. switch credentials first (a different AWS_PROFILE / --profile)
./generate-connection-kit.sh <region> --account <account-id> --out ./kits
```

This creates a cert+key, attaches the two Greengrass IoT policies and the Thing
to it, resolves the region's IoT data + credential endpoints, and writes
`./kits/<thing>-<account>-<region>.zip` (config.yaml + device cert +
private key + root CA). Re-running is guarded: it refuses to mint a second
identity for a Thing that already has one unless you pass `--force`.

> **Registering in a NEW account:** repeat this per account. A Greengrass
> identity is scoped to one account **and** one region, and the robot's cert for
> account A cannot authenticate to account B's IoT Core (hard security boundary).
> So: set credentials for the new account, deploy the stacks there (step 1), then
> run `generate-connection-kit.sh <region> --account <new-account>`. The kit's
> `config.yaml` + certs encode the account+region, so the robot-side
> `provision-backend.sh` is itself account-agnostic.

> **Manual alternative:** instead of the script you can use the IoT console's
> **"Generate connection kit"** (top-level README's "Create Connection Kit"
> section) and feed that zip to `provision-backend.sh` directly.

#### Device certificate from an on-device CSR (private key never leaves the robot)

`generate-connection-kit.sh` creates the private key on the machine that runs it.
To keep the key on the robot instead (as done for us-east-1), generate the key and
CSR on the robot and have IoT sign the CSR:

```bash
# On the robot (as root), into the new backend's greengrass dir:
D=/etc/auto-heal/backends/<name>/greengrass; sudo install -d -m 755 "$D"
sudo openssl req -new -newkey rsa:2048 -nodes -keyout "$D/device.key" \
  -subj "/CN=RoverGreengrassCore-<suffix>" -out /tmp/device.csr
# With credentials for the TARGET account/region (laptop or robot):
aws iot create-certificate-from-csr --region <region> --set-as-active \
  --certificate-signing-request file://device.csr \
  --query '[certificateArn,certificatePem]' --output text
# Save certificatePem as $D/device.pem.crt on the robot, then:
aws iot attach-thing-principal --thing-name <thing> --principal <certificateArn>
aws iot attach-policy --policy-name GreengrassV2IoTThingPolicy --target <certificateArn>
aws iot attach-policy --policy-name GreengrassV2TokenExchangeCoreDeviceRoleAliasPolicy --target <certificateArn>
```

Then write `config.yaml` with the region's `iotDataEndpoint` / `iotCredEndpoint`
(`aws iot describe-endpoint --endpoint-type iot:Data-ATS` / `iot:CredentialProvider`)
and the root CA.

> **Permissions pitfall:** the backend tree must have the same modes as the other
> backends (directories 755, `config.yaml`/certs/CA 0644, private key readable by
> the Greengrass user). Creating it from a shell with `umask 077` makes it
> root-only; Greengrass and the bridge then fail to read it and the first switch
> half-fails. Fix with the modes of an existing backend, e.g. compare
> `ls -la /etc/auto-heal/backends/*/greengrass/`.

### 3. Provision the kit on the robot

Copy the kit to the robot, then:

```bash
sudo provision-backend.sh <name> <connection-kit.zip> <region> \
    [kvs-stream-name] [kvs-channel-name] [ssm-turn-param]
```

The script prints a suggested `<name>` of `<region>-<account-last4>` (unique
across accounts in the same region). It unpacks the kit into
`/etc/auto-heal/backends/<name>/greengrass/` and writes
`/etc/auto-heal/backends/<name>/backend.env`. The backend is staged but **not
active** — the robot keeps running on whatever backend was active before.

Repeat once per backend you want available (e.g. once for `us-east-2`, once for
the Frankfurt `eu-central-1` deployment, once per additional account).

## Switching

```bash
sudo switch-backend.sh --list              # see what's provisioned, which is active
sudo switch-backend.sh <name>              # e.g. eu-central-1-frankfurt
sudo switch-backend.sh --status            # confirm region/thing after switching
```

Each invocation stops the edge services, flips the two symlinks
(`/etc/auto-heal/active`, `/etc/greengrass`), **resets the Greengrass Lite config
DB** (`/var/lib/greengrass/config.db` + `.backup`) so the core re-ingests the new
backend's `config.yaml` on restart (a symlink flip alone is not enough — GG Lite
caches config in that DB), and restarts the services. Both directions are equally
fast since both backends are already fully provisioned on disk — nothing is
re-created or re-certified.

The Greengrass Lite `ggl.*.socket` units are stopped with the core daemons, and
`reset-failed` is run on every core service and socket before they are started
again. A daemon that crash-looped during an earlier switch (for example, an
unreadable cert) otherwise leaves its socket unit in `service-start-limit-hit`, and
the daemon then fails with `Failed to unlink server socket: 13`.

Services restarted (present on the robot):
`com.autoheal.RosMqttBridge`, `com.autoheal.KvsStreamer`,
`com.autoheal.SystemHealthMonitor`, `com.autoheal.LogForwarder` (Greengrass
components), plus `gst-webrtc-master.service`, `auto-heal-verifycam.service` and
`auto-heal-voice.service` (systemd units). Units not installed are skipped.

## What still needs a cloud-side deploy, not just a robot-side switch

Switching the robot only repoints which backend it talks to. The backend
itself — KVS stream/channel, IoT Core rules, coturn TURN relay, SSM
parameters, the AgentCore runtime, the web viewer, etc. — must already be
deployed in that account/region (see the top-level README's CDK deploy
commands, pointed at `-c region=<region> -c account=<account>`).
