#!/usr/bin/env bash
set -euo pipefail

usage() {
    printf 'Usage: %s [--from-source | --local-agents] [--tabbraid-wheel WHEEL] | [--wheel WHEEL] | [--flathub MANIFEST]\n' "$0"
    printf 'Build the pinned x86-64 Flatpak in build/flatpak-artifacts.\n'
    printf 'Use --from-source to package the checkout as a separate local bundle.\n'
    printf 'Use --local-agents to also include neighboring agent-proxy and r2d2box checkouts.\n'
    printf 'Add --tabbraid-wheel to a local source build to use a supplied TabBraid wheel.\n'
    printf 'Use --wheel to package an already built TobbyInbox wheel as a release bundle.\n'
    printf 'Use --flathub to lint and build a supplied submission manifest.\n'
}

invalid_usage() {
    usage >&2
    exit 2
}

option=${1:-}
required_commands=(flatpak flock)
case "$#" in
    0) required_commands+=(flatpak-builder) ;;
    1)
        case "$option" in
            --from-source|--local-agents) required_commands+=(flatpak-builder uv python3) ;;
            -h|--help) usage; exit 0 ;;
            *) invalid_usage ;;
        esac
        ;;
    2)
        case "$option" in
            --wheel)
                [[ -f "$2" && "${2##*/}" == tobbyinbox-*.whl ]] || invalid_usage
                required_commands+=(flatpak-builder python3)
                ;;
            --flathub) ;;
            *) invalid_usage ;;
        esac
        ;;
    3)
        [[ ( "$option" == --from-source || "$option" == --local-agents ) &&
           "$2" == --tabbraid-wheel && -f "$3" && "${3##*/}" == tabbraid-*.whl ]] || invalid_usage
        required_commands+=(flatpak-builder uv python3)
        ;;
    *) invalid_usage ;;
esac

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

mkdir -p -- "$build_root"
exec 9>"$build_root/flatpak-build.lock"
flock 9

if [[ "$option" == --flathub ]]; then
    if [[ ! -f "$2" || ! -r "$2" ]]; then
        printf 'Cannot read the Flathub manifest: %s\n' "$2" >&2
        exit 2
    fi
    if ! flatpak info org.flatpak.Builder >/dev/null 2>&1; then
        printf 'Install Flathub Builder first: flatpak install --user flathub org.flatpak.Builder\n' >&2
        exit 1
    fi

    manifest=$(realpath -e -- "$2")
    check_dir=$build_root/flathub-check/${manifest##*/}
    mkdir -p -- "$check_dir"
    if [[ "$manifest" == "$script_dir/io.github.thinkeryzu.tobby-inbox.yml" ]]; then
        # The sandbox requires local source files to be inside the manifest directory.
        staged_manifest_dir=$(mktemp -d "$check_dir/.manifest-XXXXXXXX")
        trap 'rm -rf -- "$staged_manifest_dir"' EXIT
        cp -R -- "$script_dir/." "$staged_manifest_dir/"
        mkdir -- "$staged_manifest_dir/tobbyinbox"
        cp -R -- "$source_root"/{src,pyproject.toml,README.md,LICENSE} "$staged_manifest_dir/tobbyinbox/"
        manifest=$staged_manifest_dir/${manifest##*/}
    fi
    flatpak run --command=flatpak-builder-lint org.flatpak.Builder manifest "$manifest"
    flatpak run --cwd="$check_dir" --command=flathub-build org.flatpak.Builder \
        --disable-rofiles-fuse "$manifest"
    flatpak run --command=flatpak-builder-lint org.flatpak.Builder repo "$check_dir/repo"
    printf 'Flathub checks passed. Local repository: %s\n' "$check_dir/repo"
    exit 0
fi

mkdir -p -- "$artifact_dir"
bundle_tmp=$(mktemp -d "$artifact_dir/.bundle-XXXXXXXX")
trap 'rm -rf -- "$bundle_tmp"' EXIT
manifest_dir=$script_dir
bundle_suffix=
builder_options=()

if [[ -n "$option" ]]; then
    stage=$bundle_tmp/source
    manifest_dir=$stage/packaging/flatpak
    bundle_suffix=-local
    mkdir -p -- "$stage/packaging" "$stage/src/tobbyinbox"
    cp -R -- "$script_dir" "$manifest_dir"
    cp -- "$source_root/src/tobbyinbox/__main__.py" "$stage/src/tobbyinbox/"
    distributions=(tobbyinbox)
    if [[ "$option" == --wheel ]]; then
        cp -- "$2" "$manifest_dir/"
        bundle_suffix=
        # Hosted runners do not need the rofiles FUSE optimization.
        builder_options+=(--disable-rofiles-fuse)
    else
        uv build --wheel "$source_root" --out-dir "$manifest_dir"
    fi
    if [[ "$option" == --local-agents ]]; then
        for checkout in agent-proxy r2d2box; do
            if [[ ! -f "$source_root/../$checkout/pyproject.toml" ]]; then
                printf 'Missing neighboring checkout: %s\n' "$checkout" >&2
                exit 1
            fi
            uv build --wheel "$source_root/../$checkout" --out-dir "$manifest_dir"
        done
        distributions+=(thinkeryzu_agent_proxy r2d2box)
        bundle_suffix=-local-agents
    fi

    if [[ "$#" == 3 ]]; then
        cp -- "$3" "$manifest_dir/"
        distributions+=(tabbraid)
        # Signed-in application runs need this patch. A failed patch or check stops the build.
        # The pinned release manifest stays unchanged.
        sed -i '/--only-binary=:all: tobbyinbox tabbraid/a\      - patch --forward /app/venv/lib/python3.13/site-packages/mini_runtime/tools/view.py < chat-profile.patch\n      - /app/venv/bin/python check-chat-profile.py
        /- python-wheels.json/a\      - type: file\n        path: chat-profile.patch\n      - type: file\n        path: check-chat-profile.py' "$manifest_dir/$app_id.yml"
    fi

    python3 - "$manifest_dir" "${distributions[@]}" <<'PY'
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

manifest_dir = Path(sys.argv[1])
lock = manifest_dir / "python-wheels.json"
sources = json.loads(lock.read_text())
for distribution in sys.argv[2:]:
    prefix = f"{distribution}-"
    wheels = list(manifest_dir.glob(f"{prefix}*.whl"))
    pinned = [
        source for source in sources
        if Path(urlsplit(source.get("url", "")).path).name.startswith(prefix)
    ]
    if len(wheels) != 1 or len(pinned) != 1:
        raise SystemExit(f"Expected one local wheel and one pinned source for {distribution}.")
    pinned[0].clear()
    pinned[0].update(type="file", path=wheels[0].name)
lock.write_text(json.dumps(sources, indent=2) + "\n")
PY
fi

flatpak-builder --force-clean --user --arch="$arch" "${builder_options[@]}" \
    --state-dir="$build_root/flatpak-cache" --repo="$repo" \
    "$build_dir" "$manifest_dir/$app_id.yml"

version=$(flatpak build "$build_dir" /app/venv/bin/python -c \
    'from importlib.metadata import version; print(version("tobbyinbox"))')
bundle_name=TobbyInbox-$version$bundle_suffix-$arch.flatpak

flatpak build-bundle --arch="$arch" --runtime-repo="$runtime_repo" \
    "$repo" "$bundle_tmp/$bundle_name" "$app_id"
mv -f -- "$bundle_tmp/$bundle_name" "$artifact_dir/$bundle_name"
printf 'Built %s\n' "$artifact_dir/$bundle_name"
