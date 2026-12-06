from __future__ import annotations

from pathlib import Path

WORKFLOW = Path(".github/workflows/ecr-publish.yml")


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def test_ecr_publish_workflow_exists() -> None:
    assert WORKFLOW.is_file()


def test_workflow_is_reusable_only() -> None:
    text = _workflow_text()
    triggers = text.split("\non:\n", 1)[1]
    triggers = triggers.split("\npermissions:", 1)[0]
    assert triggers.strip() == "workflow_call:"


def test_ecr_publication_requires_successful_ci() -> None:
    ci = Path(".github/workflows/quality.yml").read_text(
        encoding="utf-8"
    )
    assert """
  ecr:
    if: github.event_name == 'push' && github.ref == 'refs/heads/main'
    needs: build
    uses: ./.github/workflows/ecr-publish.yml
    secrets: inherit
""" in ci
    assert "\n  build:\n    needs: test\n" in ci
    assert "\n  publish:\n" not in ci
    assert "ghcr.io" not in ci
    assert "packages: write" not in ci


def test_workflow_permissions_are_minimal_for_static_credentials() -> None:
    text = _workflow_text()
    assert "contents: read" in text
    assert "id-token: write" not in text
    assert "packages: write" not in text


def test_workflow_uses_static_aws_credentials_from_github_secrets() -> None:
    text = _workflow_text()
    assert "aws-actions/configure-aws-credentials" in text
    assert "aws-access-key-id: ${{ secrets.AWS_ACCESS_KEY_ID }}" in text
    assert "aws-secret-access-key: ${{ secrets.AWS_SECRET_ACCESS_KEY }}" in text
    assert "aws-region: ${{ env.AWS_REGION }}" in text
    assert "role-to-assume" not in text
    assert "AWS_ROLE_TO_ASSUME" not in text


def test_workflow_uses_ecr_login_and_repository_variables() -> None:
    text = _workflow_text()
    assert "aws-actions/amazon-ecr-login" in text
    assert "AWS_REGION: ${{ vars.AWS_REGION }}" in text
    assert "ECR_REPOSITORY: ${{ vars.ECR_REPOSITORY }}" in text


def test_workflow_builds_and_pushes_docker_image_to_ecr() -> None:
    text = _workflow_text()
    assert "docker build" in text
    assert "docker push" in text
    assert "${{ github.sha }}" in text
    assert ":app-runner" in text
    assert ":latest" in text
    assert "steps.login-ecr.outputs.registry" in text


def test_workflow_publishes_training_image() -> None:
    text = _workflow_text()
    # The training image job must exist
    assert "publish-training" in text
    assert "Dockerfile.training" in text
    assert "training" in text
    # Training uses github.sha and latest tags
    assert ":latest" in text


def test_training_image_does_not_use_app_runner_tag() -> None:
    text = _workflow_text()
    # Count app-runner occurrences: only in the runtime publish job
    app_runner_count = text.count("app-runner")
    assert app_runner_count == 2, (
        f"Expected 2 app-runner references (tag line + push line), got {app_runner_count}"
    )
    # Verify training job never mentions app-runner
    training_lines = ""
    in_training = False
    for line in text.splitlines():
        if "publish-training" in line:
            in_training = True
        if "publish:" in line:
            in_training = False
        if in_training:
            training_lines += line
    assert "app-runner" not in training_lines, (
        "Training job must not use app-runner tag"
    )


def test_workflow_passes_private_dependency_token_as_build_arg() -> None:
    text = _workflow_text()
    assert "BREMEN_CI_GITHUB_TOKEN" in text
    assert "--build-arg BREMEN_CI_GITHUB_TOKEN=" in text


def test_workflow_does_not_run_terraform_or_deploy_ecs() -> None:
    text = _workflow_text()
    forbidden = [
        "terraform apply",
        "terraform destroy",
        "terraform init",
        "aws ecs update-service",
        "kubectl",
        "helm",
    ]
    for value in forbidden:
        assert value not in text


def test_workflow_does_not_publish_to_ghcr() -> None:
    text = _workflow_text()
    assert "ghcr.io" not in text


def test_workflow_has_no_hardcoded_aws_key_material() -> None:
    text = _workflow_text()
    assert "AKIA" not in text
    assert "aws_access_key_id" not in text
    assert "aws_secret_access_key" not in text
    assert "BEGIN RSA" not in text
    assert "private_key" not in text


def test_workflow_has_no_local_machine_paths() -> None:
    text = _workflow_text()
    assert "/Users/" not in text
    assert "/home/" not in text
    assert "file://" not in text


def test_terraform_files_are_not_removed() -> None:
    """Core ECS/ECR Terraform files must still exist."""
    from pathlib import Path
    base = Path("infra/terraform")
    for f in ["main.tf", "ecs.tf", "iam.tf", "s3.tf", "ecr.tf", "apprunner.tf"]:
        assert (base / f).is_file(), f"Terraform file missing: {f}"


def test_runtime_image_has_commit_provenance() -> None:
    text = _workflow_text()
    assert '--label "org.opencontainers.image.revision=${IMAGE_TAG}"' in text
