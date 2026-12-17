#!/usr/bin/env bash
set -euo pipefail

usage() {
    printf 'Usage: %s [--from-source]\n' "$0"
    printf 'Build the pinned x86-64 Flatpak in build/flatpak-artifacts.\n'
    printf 'Use --from-source to package the checkout as a separate local bundle.\n'
}

option=${1:-}
if (( $# > 1 )) || [[ -n "$option" && "$option" != --from-source && "$option" != -h && "$option" != --help ]]; then
    usage >&2
    exit 2
fi
if [[ "$option" == -h || "$option" == --help ]]; then
    usage
    exit 0
fi

required_commands=(flatpak flatpak-builder flock)
if [[ "$option" == --from-source ]]; then
    required_commands+=(uv python3)
fi

for command in "${required_commands[@]}"; do
    if ! command -v "$command" >/dev/null; then
        printf 'Required command is missing: %s\n' "$command" >&2
        exit 1
    fi
done

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source_root=$(cd -- "$script_dir/../.." && pwd)
build_root=$source_root/build
artifact_dir=$build_root/flatpak-artifacts
build_dir=$build_root/flatpak
repo=$build_root/flatpak-repo
app_id=io.github.ThinkerYzu.TobbyInbox
arch=x86_64
runtime_repo=https://dl.flathub.org/repo/flathub.flatpakrepo

mkdir -p -- "$artifact_dir"
exec 9>"$build_root/flatpak-build.lock"
flock 9

bundle_tmp=$(mktemp -d "$artifact_dir/.bundle-XXXXXXXX")
trap 'rm -rf -- "$bundle_tmp"' EXIT
manifest_dir=$script_dir
bundle_suffix=

if [[ "$option" == --from-source ]]; then
    stage=$bundle_tmp/source
    manifest_dir=$stage/packaging/flatpak
    bundle_suffix=-local
    mkdir -p -- "$stage/packaging" "$stage/src/tobbyinbox"
    cp -R -- "$script_dir" "$manifest_dir"
    cp -- "$source_root/src/tobbyinbox/__main__.py" "$stage/src/tobbyinbox/"
    uv build "$source_root" --out-dir "$manifest_dir"

    python3 - "$manifest_dir" <<'PY'
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

manifest_dir = Path(sys.argv[1])
lock = manifest_dir / "python-wheels.json"
sources = json.loads(lock.read_text())
wheels = list(manifest_dir.glob("tobbyinbox-*.whl"))
app_sources = [
    source for source in sources
    if Path(urlsplit(source.get("url", "")).path).name.startswith("tobbyinbox-")
]
if len(wheels) != 1 or len(app_sources) != 1:
    raise SystemExit("Expected one local TobbyInbox wheel and one pinned TobbyInbox source.")

app_sources[0].clear()
app_sources[0].update(type="file", path=wheels[0].name)
lock.write_text(json.dumps(sources, indent=2) + "\n")
PY
fi

flatpak-builder --force-clean --user --arch="$arch" \
    --state-dir="$build_root/flatpak-cache" --repo="$repo" \
    "$build_dir" "$manifest_dir/$app_id.yml"

version=$(flatpak build "$build_dir" /app/venv/bin/python -c \
    'from importlib.metadata import version; print(version("tobbyinbox"))')
bundle_name=TobbyInbox-$version$bundle_suffix-$arch.flatpak

flatpak build-bundle --arch="$arch" --runtime-repo="$runtime_repo" \
    "$repo" "$bundle_tmp/$bundle_name" "$app_id"
mv -f -- "$bundle_tmp/$bundle_name" "$artifact_dir/$bundle_name"
printf 'Built %s\n' "$artifact_dir/$bundle_name"
