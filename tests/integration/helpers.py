#!/usr/bin/env python3
# Copyright 2025 marc
# See LICENSE file for licensing details.

import json
import logging
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from subprocess import PIPE, check_output
from typing import Any

import jubilant
import requests
import yaml

from core.models import AppContext
from literals import CONTAINER

logger = logging.getLogger(__name__)

METADATA = yaml.safe_load(Path("./metadata.yaml").read_text())
APP_NAME = METADATA["name"]
ARCHITECTURE = "arm64" if platform.machine() in ("aarch64", "arm64") else "amd64"
DEFAULT_CONSTRAINTS = {"arch": ARCHITECTURE}
CONNECT_APP = "kafka-connect-k8s"
CONNECT_CHANNEL = "4/edge"
KAFKA_APP = "kafka-k8s"
KAFKA_CHANNEL = "4/edge"
KARAPACE_APP = "karapace-k8s"
KARAPACE_CHANNEL = "latest/edge"
# FIXME: karapace-k8s has no arm64 release yet; remove once it's published.
KARAPACE_SUPPORTED = ARCHITECTURE == "amd64"
TLS_APP = "self-signed-certificates"
TLS_CHANNEL = "1/stable"
TRAEFIK_APP = "traefik-k8s"
# traefik-k8s 1.0 track is amd64-only, arm64 is published on latest/stable.
TRAEFIK_CHANNEL = "1.0/stable" if ARCHITECTURE == "amd64" else "latest/stable"
ROUTE_REL = "traefik-route"

IAM_TERRAFORM_DIR = "tests/integration/terraform/iam"
IAM_MODEL = "iam"
CORE_MODEL = "core"
HYDRA_APP = "hydra"
KRATOS_EXTERNAL_IDP_INTEGRATOR_APP = "kratos-external-idp-integrator"
IAM_APPS = ("hydra", "kratos", "login-ui", KRATOS_EXTERNAL_IDP_INTEGRATOR_APP)

ADMIN_USER = AppContext.ADMIN_USERNAME
TEST_SECRET_NAME = "authsecret"
AUTH_SECRET_CONFIG_KEY = "system-users"

PORT = 8080
PROTO = "https"
SECRET_KEY = "admin-password"

IMAGE_RESOURCE_KEY = "kafka-ui-image"
IMAGE_URI = METADATA["resources"][IMAGE_RESOURCE_KEY]["upstream-source"]


def all_active_idle(status: jubilant.Status, *apps: str):
    """Check all units are in active|idle state."""
    return jubilant.all_agents_idle(status, *apps) and jubilant.all_active(status, *apps)


def wait_for_ui_serving(url: str, timeout: int = 600, delay: int = 5) -> None:
    """Block until the Kafka UI actually serves the given URL."""
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            response = requests.get(url, verify=False, timeout=10)
            if response.status_code < 500:
                logger.info(f"Kafka UI serving {url} ({response.status_code})")
                return
            last = f"HTTP {response.status_code}"
        except requests.RequestException as e:
            last = repr(e)

        logger.info(f"Waiting for Kafka UI at {url} ({last})")
        time.sleep(delay)

    raise TimeoutError(f"Kafka UI did not serve {url} within {timeout}s (last: {last})")


def get_secret_by_label(juju: jubilant.Juju, label: str, owner: str) -> dict[str, str]:
    secrets = [
        secret for secret in juju.secrets() if secret.owner == owner and secret.label == label
    ]

    if not secrets:
        return {}

    return juju.show_secret(secrets[0].uri, reveal=True).content


def get_unit_ipv4_address(model_full_name: str | None, unit_name: str) -> str | None:
    """Get unit's IPv4 address.

    This is a safer alternative for `juju.unit.get_public_address()`.
    This function is robust to network changes.
    """
    stdout = check_output(
        f"JUJU_MODEL={model_full_name} juju ssh --container {CONTAINER} {unit_name} hostname -i",
        stderr=PIPE,
        shell=True,
        universal_newlines=True,
    )
    ipv4_matches = re.findall(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}", stdout)

    if ipv4_matches:
        return ipv4_matches[0]

    return None


def set_password(
    juju: jubilant.Juju, username: str = ADMIN_USER, password: str = "testpass"
) -> None:
    """Use the charm `system-users` config option to start a password rotation."""
    custom_auth = {username: password, "foo": "bar"}
    secret_id = juju.add_secret(name=TEST_SECRET_NAME, content=custom_auth)
    # grant access to our app
    juju.grant_secret(TEST_SECRET_NAME, app=APP_NAME)
    # configure the app to use the secret_id
    juju.config(APP_NAME, values={AUTH_SECRET_CONFIG_KEY: secret_id})


def get_controller_credentials() -> dict[str, str]:
    """Get Juju controller credentials for the terraform `juju` provider."""
    controller_credentials = yaml.safe_load(
        check_output(
            "juju show-controller --show-password",
            stderr=PIPE,
            shell=True,
            universal_newlines=True,
        )
    )

    def get_value(obj: dict, key: str):
        """Recursively get the value for the given key in a nested dict."""
        if key in obj:
            return obj.get(key, "")
        for value in obj.values():
            if isinstance(value, dict):
                item = get_value(value, key)
                if item is not None:
                    return item

    return {
        "JUJU_USERNAME": get_value(controller_credentials, "user"),
        "JUJU_PASSWORD": get_value(controller_credentials, "password"),
        "JUJU_CONTROLLER_ADDRESSES": ",".join(get_value(controller_credentials, "api-endpoints")),
        "JUJU_CA_CERT": get_value(controller_credentials, "ca-cert"),
    }


class TerraformDeployer:
    """Minimal helper to drive a terraform module from the integration tests.

    Adapted from
    https://github.com/canonical/kafka-k8s-bundle/blob/main/tests/integration/terraform/helpers.py
    """

    def __init__(self, terraform_dir: str = IAM_TERRAFORM_DIR):
        self.terraform_dir = Path(terraform_dir).resolve()
        self.tfvars_file: str | None = None

    def _env(self) -> dict[str, str]:
        return {**os.environ, **get_controller_credentials()}

    def create_tfvars(self, config: dict[str, Any]) -> str:
        """Write a `*.tfvars.json` file with the given configuration."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".tfvars.json", delete=False) as handle:
            json.dump(config, handle, indent=2)
            self.tfvars_file = handle.name
        return self.tfvars_file

    def init(self) -> None:
        """Initialize terraform in the module directory."""
        result = subprocess.run(
            ["terraform", "init", "-input=false"],
            cwd=self.terraform_dir,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Terraform init failed: {result.stderr}")
        logger.info(f"Terraform initialized:\n{result.stdout}")

    def apply(self, tfvars_file: str | None = None) -> None:
        """Apply the terraform configuration."""
        cmd = ["terraform", "apply", "-auto-approve", "-input=false"]
        if tfvars_file:
            cmd.append(f"-var-file={tfvars_file}")
        result = subprocess.run(cmd, cwd=self.terraform_dir, text=True, env=self._env())
        if result.returncode != 0:
            raise RuntimeError(f"Terraform apply failed (exit {result.returncode})")

    def destroy(self, tfvars_file: str | None = None) -> None:
        """Destroy the terraform-managed resources."""
        cmd = ["terraform", "destroy", "-auto-approve", "-input=false"]
        if tfvars_file:
            cmd.append(f"-var-file={tfvars_file}")
        result = subprocess.run(cmd, cwd=self.terraform_dir, text=True, env=self._env())
        if result.returncode != 0:
            raise RuntimeError(f"Terraform destroy failed (exit {result.returncode})")

    def output(self) -> dict[str, Any]:
        """Return the terraform outputs as a dict of ``{name: value}``."""
        raw = check_output(
            ["terraform", "output", "-json"],
            cwd=self.terraform_dir,
            text=True,
            env=self._env(),
        )
        return {key: val["value"] for key, val in json.loads(raw).items()}

    def cleanup(self) -> None:
        """Remove the generated tfvars file and local terraform artifacts."""
        if self.tfvars_file and Path(self.tfvars_file).exists():
            Path(self.tfvars_file).unlink()

        shutil.rmtree(self.terraform_dir / ".terraform", ignore_errors=True)
        for pattern in [".terraform.lock.hcl", "terraform.tfstate*", "*.tfplan"]:
            for path in self.terraform_dir.glob(pattern):
                path.unlink(missing_ok=True)


def get_ui_url(juju: jubilant.Juju) -> str:
    """Get the URL of Kafka UI."""
    status = juju.status()
    unit = next(iter(status.apps[APP_NAME].units.keys()))
    show_unit = juju.show_unit(unit)
    match = [rel for rel in show_unit.relation_info if rel.endpoint == "traefik-route"]
    if not match:
        raise Exception("No traefik-route relation found!")

    route_rel_data = match[0].app_data
    base_url = f"{route_rel_data['scheme']}://{route_rel_data['external_host']}"
    # Full model name contains the controller in the first part.
    short_model_name = juju.model.split(":")[-1]
    return f"{base_url}/{short_model_name}-{APP_NAME}"


def assert_login(juju: jubilant.Juju, password: str | None = None):
    """Assert that a user can log in to UI, and access the cluster info API."""
    if not password:
        secret_data = get_secret_by_label(juju, label=f"cluster.{APP_NAME}.app", owner=APP_NAME)
        password = secret_data.get(SECRET_KEY)

    if not password:
        raise Exception("Can't fetch the admin user's password.")

    url = get_ui_url(juju=juju)
    login_resp = requests.post(
        f"{url}/login",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={"username": "admin", "password": password},
        verify=False,
    )
    assert login_resp.status_code == 200
    # Successful login would lead to a redirect
    assert len(login_resp.history) > 0

    cookies = login_resp.history[0].cookies
    clusters_resp = requests.get(
        f"{url}/api/clusters",
        headers={"Content-Type": "application/json"},
        cookies=cookies,
        verify=False,
    )

    clusters_json = clusters_resp.json()
    logger.info(f"{clusters_json=}")
    assert len(clusters_json) > 0
    assert clusters_json[0].get("status", "").lower() == "online"
