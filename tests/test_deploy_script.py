import json
import subprocess
from pathlib import Path


def test_deploy_bash_syntax():
    script = Path(__file__).resolve().parents[1] / "scripts" / "deploy.sh"
    subprocess.run(["bash", "-n", script], check=True)


def test_deploy_counts_and_verified_rollback(tmp_path):
    script = (Path(__file__).resolve().parents[1] / "scripts" / "deploy.sh").read_text()
    # Execute the actual post-release check and rollback function in isolation.
    # No Docker, Git checkout, network or production paths are involved.
    rollback = script[
        script.index("rollback() {") : script.index("# The container writes")
    ]
    check = script[
        script.index("python3 -c '\nimport json, sys") : script.index("binding=$(")
    ]
    harness = (
        """
set -eu
backup=$1
old_image=original
rollback_image=saved
rollback_cmd=(restore)
rollback_compose=(lookup)
restore() { echo restored; }
lookup() { echo api; }
wait_healthy() { [[ $1 == api ]]; }
docker() { echo "$image"; }
image=$2
"""
        + rollback
        + check
    )
    before = {"users": 2, "report_event": 5, "sessions": 10, "job_leases": 1}
    (tmp_path / "table_counts.txt").write_text(json.dumps(before))

    def invoke(after, image="original"):
        (tmp_path / "table_counts.after.txt").write_text(json.dumps(after))
        return subprocess.run(
            ["bash", "-c", harness, "check", str(tmp_path), image],
            check=False,
            text=True,
            capture_output=True,
            timeout=5,
        )

    result = invoke(dict(before, users=3, sessions=1, job_leases=0, job_runs=2))
    assert result.returncode == 0 and "restored" not in result.stdout
    result = invoke(dict(before, report_event=4))
    assert result.returncode == 1 and "restored" in result.stdout
    assert "Previous image is healthy" in result.stderr
    result = invoke({"users": 2}, "unexpected")
    assert result.returncode == 1 and "Rollback could not be verified" in result.stderr
