"""Offline test for the frame signing-key provisioner: python3 src/cloud/frame-keygen-lambda/test_keygen.py

Needs `cryptography`. CloudFront cannot scope key-group and public-key deletes in IAM, so
the Delete handler must remove only the keys this function named.
"""
import os
import sys
from unittest import mock

boto3 = mock.MagicMock()
sys.modules["boto3"] = boto3
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import index  # noqa: E402

PREFIX = "auto-heal-frame-us-east-1"


def cloudfront(group_name, key_names):
    cf = mock.MagicMock()
    cf.get_key_group.return_value = {
        "ETag": "g", "KeyGroup": {"KeyGroupConfig": {"Name": group_name, "Items": list(key_names)}}}
    cf.get_public_key.side_effect = lambda Id: {"ETag": "p", "PublicKey": {"PublicKeyConfig": {"Name": key_names[Id]}}}
    return cf


def delete(cf):
    index._cf = cf
    return index.handler({"RequestType": "Delete", "PhysicalResourceId": "KG1|PK1",
                          "ResourceProperties": {"PrivateKeySecretArn": "arn", "NamePrefix": PREFIX}}, None)


def main():
    cf = cloudfront(f"{PREFIX}-1700000000-keygroup", {"PK1": f"{PREFIX}-1700000000-pubkey"})
    assert delete(cf) == {"PhysicalResourceId": "KG1|PK1"}
    cf.delete_key_group.assert_called_once_with(Id="KG1", IfMatch="g")
    cf.delete_public_key.assert_called_once_with(Id="PK1", IfMatch="p")
    print("  PASS  deletes its own key group and public key")

    cf = cloudfront("someone-elses-keygroup", {"PK1": f"{PREFIX}-1700000000-pubkey"})
    delete(cf)
    cf.delete_key_group.assert_not_called()
    cf.delete_public_key.assert_not_called()
    print("  PASS  leaves a key group with another name alone")

    cf = cloudfront(f"{PREFIX}-1700000000-keygroup", {"PK1": "shared-pubkey"})
    delete(cf)
    cf.delete_key_group.assert_called_once()
    cf.delete_public_key.assert_not_called()
    print("  PASS  leaves a public key with another name alone")

    cf = cloudfront(f"{PREFIX}-1700000000-keygroup", {})
    cf.get_key_group.side_effect = RuntimeError("NoSuchResource")
    assert delete(cf) == {"PhysicalResourceId": "KG1|PK1"}
    print("  PASS  a failed cleanup does not fail the stack delete")
    print("4 passed")


if __name__ == "__main__":
    main()
