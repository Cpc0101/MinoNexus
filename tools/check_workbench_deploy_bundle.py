"""Ensure every helper used remotely by the Workbench deploy is transferred."""

from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts/deploy-workbench-static.sh"
WORKFLOW = ROOT / ".github/workflows/deploy-workbench.yml"


def main() -> None:
    deploy = DEPLOY.read_text()
    workflow = WORKFLOW.read_text()
    helpers = re.findall(r'="\$\(dirname "\$\{BASH_SOURCE\[0\]\}"\)/([^" ]+)"', deploy)
    if not helpers:
        raise SystemExit("No remote Workbench helper dependencies found")
    missing = [name for name in helpers if f"scripts/{name}" not in workflow or f"$remote_dir/{name}" not in workflow]
    if missing:
        raise SystemExit("Workbench deploy does not transfer remote helpers: " + ", ".join(missing))
    print(f"Workbench deploy bundle verified: {', '.join(helpers)}")


if __name__ == "__main__":
    main()
