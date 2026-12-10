"""Verify manifest-based retention and post-deployment cleanup against disposable releases."""
import json
import os
from pathlib import Path
import runpy
import tempfile
import time


def main():
    helper = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/retain-workbench-assets.py"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        releases = root / "releases"
        releases.mkdir()
        for n in range(4):
            version = f"1.0.{n}"
            release = releases / version
            assets = release / "assets"
            assets.mkdir(parents=True)
            (assets / "old-abcdefgh.js").write_text("immutable")
            (assets / "sample-ordinary.js").write_text(str(n))
            commit = "a" * 40
            build = release / "BUILD.json"
            build.write_text(json.dumps({"source_commit": commit, "version": version, "build_id": f"workbench-{version}-{commit}",
                                         "immutable_assets": ["assets/old-abcdefgh.js"], "sha256": {"assets/old-abcdefgh.js": "1"}}))
            helper["retain"](release, root / "compat")
            if n != 2:
                past = time.time() - 10 * 86400
                for path in (release, build):
                    os.utime(path, (past, past))
        assert sorted(p.name for p in (root / "compat/assets").iterdir()) == ["old-abcdefgh.js"]
        (releases / "1.0.4").symlink_to(releases / "1.0.0", target_is_directory=True)
        helper["prune_releases"](releases, releases / "1.0.3", releases / "1.0.1")
        assert {p.name for p in releases.iterdir()} == {"1.0.1", "1.0.2", "1.0.3", "1.0.4"}
    print("PASS: public mutable filenames do not collide; only old managed releases pruned, active/previous/recent/symlink preserved")


if __name__ == "__main__":
    main()
