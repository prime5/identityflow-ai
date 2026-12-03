"""Build and exercise a disposable, offline IdentityFlow Compose project."""

import argparse
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
HEALTH = {"status": "healthy", "service": "identityflow-ai"}
ONBOARDING = "/api/v1/onboarding"


def fetch(base_url, path, *, payload=None, headers=None, status=200):
    request = Request(base_url + path, headers=headers or {})
    if payload is not None:
        request.add_header("Content-Type", "application/json")
        request.data = json.dumps(payload).encode()
    try:
        response = urlopen(request, timeout=8)
    except HTTPError as error:
        if error.code != status:
            raise
        response = error
    with response:
        if response.status != status:
            raise AssertionError(f"{path} returned HTTP {response.status}, expected {status}")
        csp = response.headers.get("Content-Security-Policy", "")
        if (
            response.headers.get("X-Frame-Options") != "DENY"
            or response.headers.get("X-Content-Type-Options") != "nosniff"
            or "frame-ancestors 'none'" not in csp.split("; ")
            or response.headers.get("Server") != "nginx"
        ):
            raise AssertionError(f"{path} did not receive the expected Nginx security headers")
        return response.read().decode()


def expect_fields(response, **fields):
    for key, expected in fields.items():
        actual = response[key]
        if type(actual) is not type(expected) or actual != expected:
            raise AssertionError(f"Expected {key}={expected!r}, got {actual!r}")


def wait_for_health(base_url):
    deadline = time.monotonic() + 45
    while True:
        try:
            expect_fields(json.loads(fetch(base_url, "/health")), **HEALTH)
            return
        except (URLError, TimeoutError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def check_workflows(compose, base_url):
    if "<title>IdentityFlow AI</title>" not in fetch(base_url, "/"):
        raise AssertionError("The dashboard HTML was missing")
    wait_for_health(base_url)
    expect_fields(json.loads(fetch(base_url, "/health", headers={"Host": "localhost"})), **HEALTH)
    unexpected_host = {"Host": "unexpected.example.test"}
    fetch(base_url, "/health", headers=unexpected_host, status=400)
    fetch(
        base_url, ONBOARDING, headers=unexpected_host, status=400,
        payload={"full_name": "Synthetic CI Customer", "email": "customer@example.test", "country": "GB"},
    )
    # An absolute-form request can select a virtual server by URI authority before Host is checked.
    conn = HTTPConnection(base_url.removeprefix("http://"), timeout=8)
    try:
        conn.request("GET", "http://localhost/health", headers=unexpected_host)
        with conn.getresponse() as response:
            if response.status != 400:
                raise AssertionError("An absolute-form request bypassed Host validation")
    finally:
        conn.close()
    print("Dashboard, security headers, allowed and rejected Hosts verified.", flush=True)

    def create(email, key):
        return json.loads(fetch(
            base_url,
            ONBOARDING,
            payload={"full_name": "Synthetic CI Customer", "email": email, "country": "GB"},
            headers={"Idempotency-Key": key},
        ))

    def check_completion(snapshot, expected_score, approval_granted):
        expect_fields(snapshot, status="completed", identity_verified=True, risk_score=expected_score)
        workflow_id = str(UUID(snapshot["workflow_id"]))
        document = json.loads(snapshot["document"])
        expect_fields(
            document,
            workflow_id=workflow_id,
            identity_verified=True,
            risk_score=expected_score,
            approval_granted=approval_granted,
        )

    low_risk = create("customer@example.test", str(uuid4()))
    check_completion(low_risk, 10, None)
    expect_fields(low_risk, risk_reasons=[])

    rejected = create("unverified@example.test", str(uuid4()))
    UUID(rejected["workflow_id"])
    expect_fields(
        rejected, status="rejected", identity_verified=False,
        risk_score=None, risk_reasons=None, document=None,
    )

    key = str(uuid4())
    pending = create("high-risk@example.test", key)
    workflow_id = str(UUID(pending["workflow_id"]))
    expect_fields(
        pending, status="awaiting_approval", identity_verified=True,
        risk_score=90, risk_reasons=["Synthetic high-risk scenario"], document=None,
    )
    expect_fields(create("high-risk@example.test", key), **pending)
    print("Completion, identity rejection, pending approval, and same-key replay verified.", flush=True)

    compose("restart", "--timeout", "10", "backend", timeout=40)
    wait_for_health(base_url)
    workflow_path = f"{ONBOARDING}/{workflow_id}"
    expect_fields(json.loads(fetch(base_url, workflow_path)), **pending)
    approved = json.loads(fetch(base_url, f"{workflow_path}/approval", payload={"approved": True}))
    expect_fields(approved, workflow_id=workflow_id, risk_reasons=pending["risk_reasons"])
    check_completion(approved, 90, True)
    expect_fields(json.loads(fetch(base_url, workflow_path)), **approved)
    print("Workflow recovery across backend restart and human approval verified.", flush=True)


def scan_images(compose, report_dir):
    report_dir.mkdir(parents=True, exist_ok=True)
    fixable_critical = []
    for service in ("backend", "frontend"):
        container = compose("ps", "--quiet", service, timeout=15, capture=True)
        image = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.Config.Image}}", container],
            text=True, timeout=15,
        ).strip()
        report = report_dir / f"{service}.json"
        subprocess.run(
            [
                "trivy", "image", "--scanners", "vuln", "--image-src", "docker",
                "--no-progress", "--timeout", "3m", "--format", "json",
                "--output", str(report), image,
            ],
            check=True, timeout=200,
        )
        for result in json.loads(report.read_text(encoding="utf-8"))["Results"]:
            for finding in result.get("Vulnerabilities", []):
                if finding["Severity"] == "CRITICAL" and finding.get("FixedVersion"):
                    fixable_critical.append(
                        f"{service}: {finding['PkgName']} {finding['VulnerabilityID']} "
                        f"(fixed in {finding['FixedVersion']})"
                    )
    if fixable_critical:
        raise RuntimeError("Fixable critical vulnerabilities:\n" + "\n".join(fixable_critical))
    print("Both runtime images scanned. No fixable critical vulnerabilities.", flush=True)


def run_smoke(report_dir=None):
    project = f"identityflow-smoke-{uuid4().hex}"
    with TemporaryDirectory(prefix="identityflow-smoke-") as temp_dir:
        directory = Path(temp_dir)
        provider_env = directory / "backend.env"
        provider_env.write_text(
            "IDENTITYFLOW_DOCUMENT_PROVIDER=fake\nIDENTITYFLOW_LANGSMITH_ENABLED=false\n",
            encoding="utf-8",
        )
        override = directory / "ports.yaml"
        override.write_text(
            'services:\n  frontend:\n    ports: !override ["127.0.0.1::80"]\n',
            encoding="utf-8",
        )
        env = {**os.environ, "IDENTITYFLOW_BACKEND_ENV_FILE": str(provider_env)}

        def compose(*args, timeout, capture=False):
            result = subprocess.run(
                [
                    "docker", "compose", "--project-name", project,
                    "--env-file", str(provider_env),
                    "-f", str(ROOT / "compose.yaml"), "-f", str(override),
                    *args,
                ],
                cwd=ROOT, env=env, timeout=timeout, check=True, text=True,
                stdout=subprocess.PIPE if capture else None,
            )
            return result.stdout.strip() if capture else None

        try:
            compose("config", "--quiet", timeout=15)
            compose("build", timeout=600)
            compose("up", "--detach", "--no-build", "--wait", "--wait-timeout", "75", timeout=100)
            address = compose("port", "frontend", "80", timeout=15, capture=True)
            if not address.startswith("127.0.0.1:"):
                raise AssertionError(f"Expected a loopback frontend port, got {address!r}")
            check_workflows(compose, f"http://{address}")
            if report_dir is not None:
                scan_images(compose, report_dir)
        except BaseException:
            try:
                compose("logs", "--no-color", "--tail", "150", timeout=15)
            except (OSError, subprocess.SubprocessError) as log_error:
                print(f"Could not collect Compose logs: {log_error}", flush=True)
            raise
        finally:
            compose("down", "--volumes", "--rmi", "local", "--timeout", "10", timeout=45)


def stop_smoke(_signum, _frame):
    raise KeyboardInterrupt("Docker smoke test interrupted")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop_smoke)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-dir", type=Path, help="Scan runtime images with Trivy and save JSON")
    run_smoke(parser.parse_args().scan_dir)
