# TobbyInbox Flatpak

The x86-64 Linux bundle contains TobbyInbox 0.1.5, TabBraid 0.1.4, and the ai-crontab scheduler. On first launch it downloads and verifies the Claude Code binary. Run it from a terminal to sign in to Claude Code and see the local UI token.

The desktop icon is an original elf-and-envelope illustration generated with OpenAI ImageGen. The PNG is installed under the app ID so the desktop entry and AppStream catalog use the same artwork.

## Install and run

With Flatpak installed, run these commands from the directory containing the bundle. The Flatpak runtime comes from Flathub.

```sh
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.freedesktop.Platform//25.08
flatpak install --user ./TobbyInbox-0.1.5-x86_64.flatpak
flatpak run io.github.ThinkerYzu.TobbyInbox
```

Follow the Claude Code sign-in prompt. Open the URL printed in the terminal and sign in as `tobbyinbox`. TobbyInbox prefers port 8080 for the app and 8081 for the viewer. It picks a free port when either default is occupied. Each launch without a supplied token generates and prints a new one. You can provide your own token as an argument or with `TOBBYINBOX_ACCESS_TOKEN`. The argument takes precedence.

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --access-token 'your-token'
```

Set a custom login ID using `--login-id reviewer` or `TOBBYINBOX_LOGIN_ID`. The option takes precedence over the environment variable.

At launch, TobbyInbox checks the Claude CLI for a missing or expired sign-in. In a terminal it prompts you to sign in again when needed. On a noninteractive launch it shows how to sign in and starts the local UI. Use `--sign-in` to renew manually.

The launcher also accepts TobbyInbox's `--port`, `--viewer-port`, and `--scheduler` options. Keep the app running for its bundled scheduler to tick.

### Choose an agent backend

A bundle built with `--local-agents` asks you to choose Claude Code or OpenCode on the first terminal launch. The choice applies to web chat and scheduled prompts. When you switch backends, existing chat transcripts remain visible and the new backend starts its own conversation. Saved browser-script jobs keep using TabBraid.

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --agent opencode
flatpak run io.github.ThinkerYzu.TobbyInbox --configure-agent
flatpak run io.github.ThinkerYzu.TobbyInbox --agent claude
```

OpenCode uses an HTTP loopback model endpoint. The default is `http://127.0.0.1:11434/v1`, Ollama's OpenAI-compatible endpoint. Start a local model server on the host and enter the name of an installed model when prompted. Use `ollama list` to see installed Ollama models. Set `OLLAMA_NO_CLOUD=1` on the Ollama server or disable cloud features in its server configuration to prevent Ollama itself from forwarding requests. [Ollama API compatibility](https://docs.ollama.com/api/openai-compatibility) · [Ollama cloud settings](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features)

TobbyInbox stores the OpenCode settings in `~/.var/app/io.github.ThinkerYzu.TobbyInbox/config/tobbyinbox/opencode.json`. The file is created during OpenCode setup. You can also create or edit it directly and restart the app.

```json
{
  "allow_hosted": false,
  "local_model": "YOUR_LOCAL_MODEL",
  "local_url": "http://127.0.0.1:11434/v1",
  "hosted_model": null
}
```

`local_url` can point to another HTTP loopback server. Use `--configure-agent` or `--model MODEL` if you prefer to set the active model in the launcher.

#### Enable a hosted OpenCode provider manually

Set `"allow_hosted": true` in TobbyInbox's OpenCode settings file. Set `hosted_model` to a model ID in `provider/model` format or leave it `null` to use the native OpenCode model selection. Define providers and native defaults in `~/.var/app/io.github.ThinkerYzu.TobbyInbox/config/opencode/opencode.json`. To sign in from a terminal, run the following command after enabling hosted access. [OpenCode providers](https://opencode.ai/docs/providers/)

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --agent opencode --sign-in
```

Set `allow_hosted` back to `false` and restart to resume local-only mode. These settings apply to chat and scheduled prompts.

TobbyInbox limits OpenCode's tools to TabBraid in chat and ai-crontab in scheduled prompts.

### Reset personal data

Close TobbyInbox and let scheduled runs finish. This command clears the shared TabBraid profile and website sign-ins, restores the blank user questionnaire, and deletes TobbyInbox conversations, to-dos, scheduled tasks, run results, and notifications. It preserves agent configuration and sign-in, scheduler settings, saved browser scripts, and other library documents. Agent-native logs follow their own retention settings.

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --reset-personal-data
```

The command performs the reset and exits. For a Python installation, use `python -m tobbyinbox --reset-personal-data` with the same state directory you normally use.

### Access from another machine

With a [bundle built from the current checkout](#build-the-bundle), use `--host 0.0.0.0` to listen on all IPv4 interfaces.

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --host 0.0.0.0
```

From the other machine, open the server's private IP and the printed app port, for example `http://192.168.1.10:8080/`. The viewer uses the same server IP on a separate port. Both ports must be reachable on the private network. Use `--advertise-host` if clients connect through an address that differs from the server's local IP. TobbyInbox uses a single account and sends its Basic authentication credentials over HTTP. Use a trusted private network or an HTTPS reverse proxy.

## Build the bundle

On x86-64 Ubuntu, install the build tools, SDK, and runtime once. From the repository root, run the script to build the bundle.

```sh
sudo apt update
sudo apt install flatpak flatpak-builder
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.freedesktop.Sdk//25.08 org.freedesktop.Platform//25.08
./packaging/flatpak/build.sh
```

The script prints the full path to `build/flatpak-artifacts/TobbyInbox-<version>-x86_64.flatpak`. It reads the version from the TobbyInbox wheel installed by the manifest. The script reuses its build cache, and the manifest installs hash-locked wheels inside the offline build sandbox.

For local testing, install [uv](https://docs.astral.sh/uv/getting-started/installation/) and build the TobbyInbox wheel from the current checkout, including uncommitted changes.

```sh
./packaging/flatpak/build.sh --from-source
```

This writes `build/flatpak-artifacts/TobbyInbox-<version>-local-x86_64.flatpak`. The script updates the wheel lock in a temporary staging directory and keeps the other dependencies pinned. Both bundles use the same application ID, so installing either one updates the same local app.

To build a bundle with OpenCode support before the dependency releases, put the OpenCode-capable `agent-proxy` and `r2d2box` checkouts next to the TobbyInbox checkout and run the following command from TobbyInbox.

```sh
./packaging/flatpak/build.sh --local-agents
flatpak install --user ./build/flatpak-artifacts/TobbyInbox-0.1.5-local-agents-x86_64.flatpak
```

This mode packages the working trees of all three projects. The default build and `--from-source` use the pinned dependency wheels.

To test TabBraid's parent transport before its next wheel release, supply a wheel that includes the parent relay.

```sh
./packaging/flatpak/build.sh --local-agents --tabbraid-wheel /path/to/tabbraid-WHEEL.whl
```

With that build, Firefox uses a shared WebSocket when switching between Chat and Browser in the same tab. TabBraid still loads page files and media over the viewer port.

To update either Python package, run `python3 packaging/flatpak/resolve-wheels.py TOBBYINBOX_VERSION TABBRAID_VERSION` and save its output as `packaging/flatpak/python-wheels.json`. To update Claude Code, verify the vendor's signed release manifest and update the version and `linux-x64` SHA-256 in the launcher. [Claude Code binary verification](https://code.claude.com/docs/en/setup#binary-integrity-and-code-signing)

The bundled agent-proxy 0.3.2 reads chat transcripts from the `CLAUDE_CONFIG_DIR` set by the launcher. The launcher uses Claude Code's `IS_DEMO` option to skip terminal onboarding in the hidden web chat session. [Claude Code environment variables](https://code.claude.com/docs/en/env-vars)

## Check a Flathub build

Use the Flathub mode with a human-authored submission manifest that pins the app and bundled dependencies to buildable sources. The manifest supplies the build recipe. [Flathub submission requirements](https://docs.flathub.org/docs/for-app-authors/requirements)

```sh
flatpak install --user flathub org.flatpak.Builder
./packaging/flatpak/build.sh --flathub /path/to/your/submission.yml
```

The script lints the manifest, builds it with Flathub’s Builder, and lints the resulting local repository under `build/flathub-check/`. Review the dependency sources and permissions against the submission rules before submitting. [Flathub build and lint instructions](https://docs.flathub.org/docs/for-app-authors/submission#build-and-install)

The [local build example](io.github.thinkeryzu.tobby-inbox.yml) packages the current TobbyInbox checkout with pinned dependency wheels on x86-64. The script stages the app sources alongside the manifest for the sandboxed build.

```sh
./packaging/flatpak/build.sh --flathub packaging/flatpak/io.github.thinkeryzu.tobby-inbox.yml
```

The example exports an installable repository. Repository lint reports missing screenshots, developer name, and release information in the current AppStream metadata.

After installing the example, launch it with your chosen local credentials.

```sh
flatpak run --user io.github.thinkeryzu.tobby-inbox --login-id reviewer --access-token 'your-token'
```
