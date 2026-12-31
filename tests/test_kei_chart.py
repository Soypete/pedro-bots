from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

from core.kei.policy import service_caller


@pytest.mark.skipif(not shutil.which("helm"), reason="requires Helm")
@pytest.mark.parametrize("vault", ["true", "false"])
def test_each_job_gets_one_identity(vault):
    chart = Path(__file__).parents[1] / "charts/pedro-agents"
    output = subprocess.check_output([
        "helm", "template", "demo", str(chart), "--set",
        f"kei.enabled=true,vault.enabled={vault},kei.controlPlaneUrl=https://example.org",
    ])
    jobs = set()
    for doc in yaml.safe_load_all(output):
        if doc["kind"] != "CronJob":
            continue
        pod = doc["spec"]["jobTemplate"]["spec"]["template"]
        assert pod["spec"]["restartPolicy"] == "Never"
        assert all("emptyDir" in volume for volume in pod["spec"]["volumes"])
        container, = pod["spec"]["containers"]
        job = container["args"][0].split()[-1]
        jobs.add(job)
        principal = "pedro-bots-" + ("social" if job == "social-poster" else job)
        env = {entry["name"]: entry["value"] for entry in container["env"]}
        assert service_caller(job, source="cronjob", env=env).user_id == principal
        assert pod["spec"]["serviceAccountName"] == principal
        annotations = pod["metadata"]["annotations"]
        assert annotations["vault.hashicorp.com/role"] == principal
        path = "secret/data/apps/kei/" + principal
        assert annotations["vault.hashicorp.com/agent-inject-secret-kei"] == path
        assert str(pod).count("secret/data/apps/kei/") == str(pod).count(path) == 2
        assert env["KEI_PROXY_SERVE"] == "true"
        assert env["KEI_RUNTIME_CONTROL_PLANE_URL"] == "https://example.org"
    assert jobs == {"monitor", "suggest", "social-poster", "cfp"}
