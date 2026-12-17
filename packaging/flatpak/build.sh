#!/usr/bin/env bash
set -euo pipefail

if [[ ${1:-} == -h || ${1:-} == --help ]]; then
    printf 'Usage: %s\nBuild the x86-64 Flatpak in build/flatpak-artifacts.\n' "$0"
    exit 0
fi
if (( $# )); then
    printf 'Usage: %s\n' "$0" >&2
    exit 2
fi

for command in flatpak flatpak-builder flock; do
    if ! command -v "$command" >/dev/null; then
        printf 'Required command is missing: %s\n' "$command" >&2
        exit 1
    fi
done

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
build_root=$(cd -- "$script_dir/../.." && pwd)/build
artifact_dir=$build_root/flatpak-artifacts
build_dir=$build_root/flatpak
repo=$build_root/flatpak-repo
app_id=io.github.ThinkerYzu.TobbyInbox
arch=x86_64
runtime_repo=https://dl.flathub.org/repo/flathub.flatpakrepo

mkdir -p -- "$artifact_dir"
exec 9>"$build_root/flatpak-build.lock"
flock 9

flatpak-builder --force-clean --user --arch="$arch" \
    --state-dir="$build_root/flatpak-cache" --repo="$repo" \
    "$build_dir" "$script_dir/$app_id.yml"

version=$(flatpak build "$build_dir" /app/venv/bin/python -c \
    'from importlib.metadata import version; print(version("tobbyinbox"))')
bundle_name=TobbyInbox-$version-$arch.flatpak
bundle_tmp=$(mktemp -d "$artifact_dir/.bundle-XXXXXXXX")
trap 'rm -rf -- "$bundle_tmp"' EXIT

flatpak build-bundle --arch="$arch" --runtime-repo="$runtime_repo" \
    "$repo" "$bundle_tmp/$bundle_name" "$app_id"
mv -f -- "$bundle_tmp/$bundle_name" "$artifact_dir/$bundle_name"
printf 'Built %s\n' "$artifact_dir/$bundle_name"
