"""Generate two least-privilege role definitions; no AWS changes."""

import argparse
import json
import re
from pathlib import Path


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--account", required=True)
    p.add_argument("--repo", required=True, help="Exact GitHub owner/repository")
    p.add_argument("--bucket", default="matur-misc-uk")
    p.add_argument("--output", default="generated-iam")
    a = p.parse_args()
    if (
        not re.fullmatch(r"[0-9]{12}", a.account)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", a.repo)
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", a.bucket)
    ):
        p.error("Invalid account, repo or bucket")
    out = Path(a.output)
    out.mkdir()
    for purpose, env, action in [
        ("submit", "model-submit", "s3:PutObject"),
        ("intake", "model-intake", "s3:GetObject"),
    ]:
        trust = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {
                        "Federated": f"arn:aws:iam::{a.account}:oidc-provider/token.actions.githubusercontent.com"
                    },
                    "Action": "sts:AssumeRoleWithWebIdentity",
                    "Condition": {
                        "StringEquals": {
                            "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                            "token.actions.githubusercontent.com:sub": f"repo:{a.repo}:environment:{env}",
                            "token.actions.githubusercontent.com:ref": "refs/heads/main",
                        }
                    },
                }
            ],
        }
        statement = {
            "Effect": "Allow",
            "Action": action,
            "Resource": f"arn:aws:s3:::{a.bucket}/bremen/self-service/pilot-inbox/*/scientific-package.zip",
        }
        if purpose == "submit":
            statement["Condition"] = {"StringEquals": {"s3:if-none-match": "*"}}
        policy = {"Version": "2012-10-17", "Statement": [statement]}
        for name, doc in [
            (f"{purpose}-trust.json", trust),
            (f"{purpose}-policy.json", policy),
        ]:
            (out / name).write_text(json.dumps(doc, indent=2) + "\n")
        role = f"BremenModelSource{purpose.title()}"
        print(f"Role: arn:aws:iam::{a.account}:role/{role}")
        print(
            f"Existing role: compare trust against file://{out}/{purpose}-trust.json (no trust update in this PR)"
        )
        print(
            f"aws iam put-role-policy --role-name {role} --policy-name BremenStagingOnly --policy-document file://{out}/{purpose}-policy.json"
        )
    print(
        "No AWS API calls were made. Pilot-only policies by default. Replacement is an operator-only gate after review and separate authorization."
    )


if __name__ == "__main__":
    main()
