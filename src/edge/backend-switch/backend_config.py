#!/usr/bin/env python3
"""
Shared backend-config loader for auto-heal edge Python scripts.

Resolves the ACTIVE auto-heal backend (region, KVS resource names, SSM
parameter path) plus the Greengrass identity bound to it (IoT data endpoint,
cert/key/CA paths, thing name). Both halves are backend-scoped via two
symlinks maintained by switch-backend.sh:

    /etc/auto-heal/active   -> /etc/auto-heal/backends/<name>
    /etc/greengrass         -> /etc/auto-heal/active/greengrass

Import and call load_backend_config() instead of hardcoding region/endpoint
constants. Raises BackendNotConfiguredError (loudly) if no backend is active
or the active backend is incomplete — callers should let this propagate
rather than silently falling back to a stale region.
"""

import os
import yaml

ACTIVE_BACKEND_ENV = "/etc/auto-heal/active/backend.env"
GREENGRASS_CONFIG = "/etc/greengrass/config.yaml"


class BackendNotConfiguredError(RuntimeError):
    pass


def _parse_env_file(path):
    values = {}
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_backend_config():
    """Returns a dict with region, kvs_stream_name, kvs_channel_name,
    ssm_turn_param, iot_data_endpoint, iot_cred_endpoint, role_alias,
    thing_name, cert_path, key_path, ca_path.
    """
    if not os.path.isfile(ACTIVE_BACKEND_ENV):
        raise BackendNotConfiguredError(
            f"No active auto-heal backend ({ACTIVE_BACKEND_ENV} not found). "
            f"Run: sudo switch-backend.sh <backend-name>"
        )
    env = _parse_env_file(ACTIVE_BACKEND_ENV)

    required_env = ["REGION", "KVS_STREAM_NAME", "KVS_CHANNEL_NAME", "SSM_TURN_PARAM"]
    missing = [k for k in required_env if k not in env]
    if missing:
        raise BackendNotConfiguredError(
            f"Active backend.env is missing keys: {missing}"
        )

    if not os.path.isfile(GREENGRASS_CONFIG):
        raise BackendNotConfiguredError(
            f"{GREENGRASS_CONFIG} not found — is /etc/greengrass symlinked to "
            f"the active backend's greengrass/ directory?"
        )
    with open(GREENGRASS_CONFIG, "r") as f:
        gg_cfg = yaml.safe_load(f)

    system = gg_cfg.get("system", {})
    services = gg_cfg.get("services", {})
    nucleus = (
        services.get("aws.greengrass.NucleusLite", {}).get("configuration", {})
        or services.get("aws.greengrass.Nucleus", {}).get("configuration", {})
    )

    iot_data_endpoint = nucleus.get("iotDataEndpoint")
    iot_cred_endpoint = nucleus.get("iotCredEndpoint")
    role_alias = nucleus.get("iotRoleAlias")
    thing_name = system.get("thingName")
    cert_path = system.get("certificateFilePath", "/etc/greengrass/device.pem.crt")
    key_path = system.get("privateKeyPath", "/etc/greengrass/private.pem.key")
    ca_path = system.get("rootCaPath", "/etc/greengrass/AmazonRootCA1.pem")

    gg_missing = [
        name
        for name, val in [
            ("iotDataEndpoint", iot_data_endpoint),
            ("thingName", thing_name),
        ]
        if not val
    ]
    if gg_missing:
        raise BackendNotConfiguredError(
            f"{GREENGRASS_CONFIG} is missing required fields: {gg_missing}"
        )

    return {
        "region": env["REGION"],
        "kvs_stream_name": env["KVS_STREAM_NAME"],
        "kvs_channel_name": env["KVS_CHANNEL_NAME"],
        "ssm_turn_param": env["SSM_TURN_PARAM"],
        "iot_data_endpoint": iot_data_endpoint,
        "iot_cred_endpoint": iot_cred_endpoint,
        "role_alias": role_alias,
        "thing_name": thing_name,
        "cert_path": cert_path,
        "key_path": key_path,
        "ca_path": ca_path,
    }


if __name__ == "__main__":
    import json

    try:
        print(json.dumps(load_backend_config(), indent=2))
    except BackendNotConfiguredError as e:
        print(f"ERROR: {e}")
        raise SystemExit(1)
