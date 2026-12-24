"""
CloudFront signed-cookie key provisioner (custom resource, cr.Provider contract).

Generates an RSA key pair for CloudFront signed cookies, stores the PRIVATE key in
Secrets Manager, and registers the PUBLIC key + a CloudFront KeyGroup. ViewerStack
attaches that key group to the /frame* behavior (trustedKeyGroups) so the frame
path requires a valid signed cookie; the frame-cookie Lambda signs with the private
key so the logged-in browser can fetch frames.

Why a custom resource (not an L2 construct): the CloudFront PublicKey L2 needs the
public-key PEM at SYNTH time, but we generate the key pair at DEPLOY time (so the
private key is born in Secrets Manager, never in source or state). So we create the
PublicKey + KeyGroup here via the API and hand ViewerStack the key-group id + the
public-key id through the response Data, which it wires onto the distribution.

IMPORTANT — cr.Provider contract: this function is invoked by the CDK `cr.Provider`
framework, which owns the CloudFormation response protocol. The handler must simply
RETURN `{"PhysicalResourceId": ..., "Data": {...}}` (or raise). It must NOT PUT to
the CloudFormation response URL itself — doing so races the framework's own response
and causes the Data (KeyGroupId/PublicKeyId) to be dropped, which surfaces as
"Vendor response doesn't contain KeyGroupId".

Lifecycle:
  Create : generate keypair -> put private key in the (CDK-created) secret ->
           CreatePublicKey (UNIQUE name) -> CreateKeyGroup -> return ids.
  Update : no-op (keep existing keys so already-issued cookies stay valid); echo
           both ids parsed from the composite PhysicalResourceId.
  Delete : best-effort delete the KeyGroup then the PublicKey (secret is CDK-owned).
"""

import time

import boto3
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

_secrets = boto3.client("secretsmanager")
_cf = boto3.client("cloudfront")


def _generate_and_register(secret_arn, name_prefix):
    """Create keypair, store private key, register CF public key + key group."""
    # CloudFront signed URLs and cookies take RSA 2048 (or ECDSA) public keys only.
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)  # nosemgrep: insufficient-rsa-key-size
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")

    _secrets.put_secret_value(SecretId=secret_arn, SecretString=private_pem)

    # Unique Name per create: a fixed name causes PublicKeyAlreadyExists on any
    # retry after a partial/rolled-back create (the orphaned key keeps the name).
    unique = f"{name_prefix}-{int(time.time())}"
    pub = _cf.create_public_key(
        PublicKeyConfig={
            "CallerReference": unique,
            "Name": f"{unique}-pubkey",
            "EncodedKey": public_pem,
            "Comment": "auto-heal frame signed-cookie public key",
        }
    )
    public_key_id = pub["PublicKey"]["Id"]

    grp = _cf.create_key_group(
        KeyGroupConfig={
            "Name": f"{unique}-keygroup",
            "Items": [public_key_id],
            "Comment": "auto-heal frame signed-cookie key group",
        }
    )
    key_group_id = grp["KeyGroup"]["Id"]
    return public_key_id, key_group_id


def handler(event, context):
    """cr.Provider onEvent handler — RETURN the response (framework sends it)."""
    rtype = event["RequestType"]
    props = event.get("ResourceProperties", {})
    secret_arn = props["PrivateKeySecretArn"]
    name_prefix = props.get("NamePrefix", "auto-heal-frame")

    if rtype == "Create":
        public_key_id, key_group_id = _generate_and_register(secret_arn, name_prefix)
        # Composite physical id carries BOTH ids so Update can echo them and Delete
        # can tear both down with no extra persistence.
        return {
            "PhysicalResourceId": f"{key_group_id}|{public_key_id}",
            "Data": {"KeyGroupId": key_group_id, "PublicKeyId": public_key_id},
        }

    if rtype == "Update":
        # Keep existing keys (issued cookies stay valid). Echo both ids from the
        # composite physical id so the distribution + cookie Lambda are unchanged.
        physical = event.get("PhysicalResourceId", "")
        kg, _, pk = physical.partition("|")
        return {
            "PhysicalResourceId": physical,
            "Data": {"KeyGroupId": kg, "PublicKeyId": pk},
        }

    if rtype == "Delete":
        physical = event.get("PhysicalResourceId", "")
        key_group_id, _, _pk = physical.partition("|")
        # Best-effort teardown; never raise on delete (would wedge the stack). IAM cannot
        # scope these CloudFront actions to a key group, so only names this function
        # created ("<NamePrefix>-<timestamp>-...") are deleted.
        try:
            if key_group_id and key_group_id != "frame-cf-keys":
                _delete_own_keys(key_group_id, name_prefix)
        except Exception as e:  # noqa: BLE001
            print(f"delete cleanup best-effort failure: {e}")
        return {"PhysicalResourceId": physical}

    raise ValueError(f"Unknown request type {rtype}")


def _is_own(name, name_prefix):
    return name.startswith(f"{name_prefix}-")


def _delete_own_keys(key_group_id, name_prefix):
    kg = _cf.get_key_group(Id=key_group_id)
    cfg = kg["KeyGroup"]["KeyGroupConfig"]
    if not _is_own(cfg["Name"], name_prefix):
        print(f"key group {key_group_id} is not named {name_prefix}-*; leaving it")
        return
    _cf.delete_key_group(Id=key_group_id, IfMatch=kg["ETag"])
    for pid in cfg["Items"]:
        pub = _cf.get_public_key(Id=pid)
        if not _is_own(pub["PublicKey"]["PublicKeyConfig"]["Name"], name_prefix):
            print(f"public key {pid} is not named {name_prefix}-*; leaving it")
            continue
        _cf.delete_public_key(Id=pid, IfMatch=pub["ETag"])
