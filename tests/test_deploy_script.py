import subprocess
from pathlib import Path


def test_deploy_bash_syntax():
    script = Path(__file__).resolve().parents[1] / "scripts" / "deploy.sh"
    subprocess.run(["bash", "-n", script], check=True)
