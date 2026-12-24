"""Offline tests for the OWL-ViT endpoint role: python3 src/cloud/detect-lambda/test_deploy_owlvit_policy.py"""
import json
import os
import sys
from unittest import mock

sys.modules.setdefault("boto3", mock.MagicMock())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deploy_owlvit_endpoint as d  # noqa: E402

ARGS = ("us-east-1", "111122223333", "auto-heal-object-detection",
        "auto-heal-shared-111122223333-us-east-1", "sagemaker/owlvit-inference-code.tar.gz")


class NoSuchEntity(Exception):
    pass


def fake_iam(exists, attached=()):
    iam = mock.MagicMock()
    iam.exceptions.NoSuchEntityException = NoSuchEntity
    if exists:
        iam.get_role.return_value = {"Role": {"Arn": "arn:aws:iam::111122223333:role/" + d.ROLE_NAME}}
    else:
        iam.get_role.side_effect = NoSuchEntity()
        iam.create_role.return_value = {"Role": {"Arn": "arn:aws:iam::111122223333:role/" + d.ROLE_NAME}}
    iam.list_attached_role_policies.return_value = {"AttachedPolicies": [{"PolicyName": p} for p in attached]}
    return iam


def main():
    n = 0
    policy = d.execution_policy(*ARGS)
    actions = [a for s in policy["Statement"] for a in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]])]
    assert not any(a.endswith(":*") or a.startswith("sagemaker:") or a.startswith("iam:") for a in actions), actions
    n += 1
    print("  PASS  no wildcard, SageMaker or IAM actions")

    star = [s for s in policy["Statement"] if s["Resource"] == "*"]
    assert sorted(s["Sid"] for s in star) == ["EcrAuth", "EndpointMetrics"], star
    assert star[[s["Sid"] for s in star].index("EndpointMetrics")]["Condition"], star
    n += 1
    print("  PASS  only GetAuthorizationToken and namespaced PutMetricData use Resource *")

    s3 = next(s for s in policy["Statement"] if s["Sid"] == "ReadModelArtifact")
    assert s3["Resource"] == "arn:aws:s3:::auto-heal-shared-111122223333-us-east-1/sagemaker/owlvit-inference-code.tar.gz"
    ecr = next(s for s in policy["Statement"] if s["Sid"] == "PullModelImage")
    assert ecr["Resource"] == "arn:aws:ecr:us-east-1:763104351884:repository/huggingface-pytorch-inference"
    logs = next(s for s in policy["Statement"] if s["Sid"] == "EndpointLogs")
    assert all("/aws/sagemaker/Endpoints/auto-heal-object-detection" in r for r in logs["Resource"])
    n += 1
    print("  PASS  S3, ECR and logs are scoped to this endpoint's resources")

    with mock.patch.object(d.time, "sleep"):
        iam = fake_iam(exists=False)
        d.ensure_execution_role(iam, policy)
        iam.attach_role_policy.assert_not_called()
        iam.put_role_policy.assert_called_once()
        assert json.loads(iam.put_role_policy.call_args.kwargs["PolicyDocument"]) == policy
        n += 1
        print("  PASS  a new role gets the inline policy, never AmazonSageMakerFullAccess")

        iam = fake_iam(exists=True, attached=["AmazonSageMakerFullAccess"])
        with mock.patch("builtins.print") as p:
            d.ensure_execution_role(iam, policy)
        iam.create_role.assert_not_called()
        iam.put_role_policy.assert_called_once()
        assert any("detach-role-policy" in str(c) for c in p.call_args_list)
        n += 1
        print("  PASS  an existing role is updated and a leftover full-access policy is reported")
    print(f"\npassed: {n}")


if __name__ == "__main__":
    main()
