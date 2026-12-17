# TobbyInbox Flatpak

The x86-64 Linux bundle contains TobbyInbox 0.1.0, TabBraid 0.1.4, and the ai-crontab scheduler. On first launch it downloads and verifies the Claude Code binary. Run it from a terminal to sign in to Claude Code and see the local UI token.

## Install and run

With Flatpak installed, run these commands from the directory containing the bundle. The Flatpak runtime comes from Flathub.

```sh
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.freedesktop.Platform//25.08
flatpak install --user ./TobbyInbox-0.1.0-x86_64.flatpak
flatpak run io.github.ThinkerYzu.TobbyInbox
```

Follow the Claude Code sign-in prompt. Open the URL printed in the terminal and sign in as `tobbyinbox`. TobbyInbox prefers port 8080 for the app and 8081 for the viewer. It picks a free port when either default is occupied. Each launch without a supplied token generates and prints a new one. You can provide your own token as an argument or with `TOBBYINBOX_ACCESS_TOKEN`. The argument takes precedence.

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --access-token 'your-token'
```

At launch, TobbyInbox checks the Claude CLI for a missing or expired sign-in. In a terminal it prompts you to sign in again when needed. On a noninteractive launch it shows how to sign in and starts the local UI. Use `--sign-in` to renew manually.

The launcher also accepts TobbyInbox's `--port`, `--viewer-port`, and `--scheduler` options. Keep the app running for its bundled scheduler to tick.

## Build the bundle

Install `flatpak-builder` and the SDK, then run the build commands from the repository root. The manifest installs hash-locked wheels with pip inside the offline build sandbox.

```sh
flatpak install --user flathub org.freedesktop.Sdk//25.08 org.freedesktop.Platform//25.08
mkdir -p build
flatpak-builder --force-clean --user --arch=x86_64 --state-dir=build/flatpak-cache \
  --repo=build/flatpak-repo build/flatpak packaging/flatpak/io.github.ThinkerYzu.TobbyInbox.yml
flatpak build-bundle --arch=x86_64 \
  --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo \
  build/flatpak-repo TobbyInbox-0.1.0-x86_64.flatpak io.github.ThinkerYzu.TobbyInbox
```

To update either Python package, run `python3 packaging/flatpak/resolve-wheels.py TOBBYINBOX_VERSION TABBRAID_VERSION` and save its output as `packaging/flatpak/python-wheels.json`. To update Claude Code, verify the vendor's signed release manifest and update the version and `linux-x64` SHA-256 in the launcher. [Claude Code binary verification](https://code.claude.com/docs/en/setup#binary-integrity-and-code-signing)

The build patches the bundled agent-proxy to look for chat transcripts under `CLAUDE_CONFIG_DIR`. When updating agent-proxy, check whether its release already honors that setting. The launcher uses Claude Code's `IS_DEMO` option to skip terminal onboarding in the hidden web chat session. [Claude Code environment variables](https://code.claude.com/docs/en/env-vars)
