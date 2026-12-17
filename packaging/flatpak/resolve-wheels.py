"""Print hash-locked Flatpak sources for the x86-64 SDK's Python."""

import argparse
import json
import subprocess


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tobbyinbox_version", help="Published TobbyInbox version")
    parser.add_argument("tabbraid_version", help="Published TabBraid version")
    args = parser.parse_args()
    report = subprocess.check_output([
        "flatpak", "run", "--arch=x86_64", "--share=network", "--command=python3",
        "org.freedesktop.Sdk//25.08", "-m", "pip", "install", "--quiet",
        "--dry-run", "--ignore-installed", "--only-binary=:all:", "--report", "-",
        f"tobbyinbox=={args.tobbyinbox_version}", f"tabbraid=={args.tabbraid_version}",
    ])
    sources = []
    for package in json.loads(report)["install"]:
        download = package["download_info"]
        sources.append({
            "type": "file",
            "url": download["url"],
            "sha256": download["archive_info"]["hashes"]["sha256"],
        })
    print(json.dumps(sorted(sources, key=lambda source: source["url"]), indent=2))


if __name__ == "__main__":
    main()
