# TobbyInbox Flatpak

The x86-64 Linux bundle contains TobbyInbox, TabBraid, and the ai-crontab scheduler. Run TobbyInbox in a terminal to select a backend on first launch and see the local UI token.

The desktop icon is an original elf-and-envelope illustration generated with OpenAI ImageGen. The PNG is installed under the app ID so the desktop entry and AppStream catalog use the same artwork.

## Install and run

With Flatpak installed, run these commands from the directory containing the bundle. The Flatpak runtime comes from Flathub.

```sh
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.freedesktop.Platform//25.08
flatpak install --user ./TobbyInbox-*-x86_64.flatpak
flatpak run io.github.ThinkerYzu.TobbyInbox
```

Choose a backend in the terminal, then complete sign-in or select a local model for it. Open the URL printed in the terminal. On the sign-in page, enter the login ID `tobbyinbox` and the printed access token. TobbyInbox prefers port 8080 for the app and 8081 for the viewer. It picks a free port when either default is occupied. Each launch without a supplied token generates and prints a new one. Browsers that are already signed in stay signed in. You can provide your own token as an argument or with `TOBBYINBOX_ACCESS_TOKEN`. The argument takes precedence.

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --access-token 'your-token'
```

Set a custom login ID using `--login-id reviewer` or `TOBBYINBOX_LOGIN_ID`. The option takes precedence over the environment variable.

A browser stays signed in until you have not used it for 30 days, and for at most 180 days. A different login ID, or a token that differs from the last one you supplied, signs out every browser. To sign out yourself, open **Account** at the top of any page and choose **Sign out** or **Sign out other devices**. Scripts use HTTP Basic instead of the sign-in page. See [Sign in to TobbyInbox](../../README.md#sign-in-to-tobbyinbox) for details and an example.

At launch, TobbyInbox checks the Claude CLI for a missing or expired sign-in. In a terminal it prompts you to sign in again when needed. On a noninteractive launch it shows how to sign in and starts the local UI. Use `--sign-in` to renew manually. This is the sign-in of the agent, not of your browser.

The launcher also accepts TobbyInbox's `--port`, `--viewer-port`, and `--scheduler` options. Keep the app running for its bundled scheduler to tick.

Automatic scheduling defaults to one run at a time. To allow three, run `flatpak run io.github.ThinkerYzu.TobbyInbox --max-concurrent-runs 3`. The command saves the limit and exits without starting TobbyInbox. The next tick uses the new limit. The setting persists until changed. Use `--max-concurrent-runs 1` to restore the default. Manual **Run now** bypasses this limit.

### Choose an agent backend

The first terminal launch asks for a backend:

```text
Agent backend [1] Claude Code, [2] OpenCode, [3] Codex (default 1):
```

The menu lists only the backends your bundle supports, and each keeps its number, so a bundle without OpenCode shows `[1]` and `[3]`. You can also type the backend name. TobbyInbox saves the choice, and later launches use it without asking. A launch without a terminal, such as from the desktop menu, never asks: it uses the saved backend, or Claude Code if none is saved yet, and asks at the next terminal launch.

The choice applies to web chat and scheduled prompts. When you switch backends, existing chat transcripts remain visible and the new backend starts its own conversation. Saved browser-script jobs keep using TabBraid.

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --agent codex
flatpak run io.github.ThinkerYzu.TobbyInbox --agent opencode
flatpak run io.github.ThinkerYzu.TobbyInbox --configure-agent
flatpak run io.github.ThinkerYzu.TobbyInbox --agent claude
```

`--configure-agent` reruns setup for the saved backend, and `--sign-in` signs in again. Both need a terminal. If the saved backend is missing from an installed bundle, the launch stops with an error and keeps the saved choice. Pass `--agent claude` to switch.

#### Codex

Codex signs in with a ChatGPT account and uses that plan. API keys are not accepted. On the first Codex launch, TobbyInbox downloads Codex into the app's data directory and asks how to sign in: `1` prints a link and a one-time code you can enter in any browser, and `2` uses a browser on the same computer. Each TobbyInbox home signs in separately. When the sign-in is missing, a terminal launch asks again, and other launches print how to renew it. To renew it yourself, run:

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --agent codex --sign-in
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

OpenCode uses the TabBraid application gateway in chat. Scheduled prompts have ai-crontab and shared dataset tools.

### Library backup

In a source build, run `flatpak run io.github.ThinkerYzu.TobbyInbox --backup-library`. The command prints a directory you can open on the host. [Restore instructions](../../README.md#back-up-and-restore-the-library) cover the full Library. Reset leaves backups containing personal data intact.

### Agent database backup

After the first launch of a source build, run `flatpak run io.github.ThinkerYzu.TobbyInbox --backup-database`. Open the printed file path on the host. See [database locations and offline restore](../../README.md#agent-database).

### Reset personal data

Close TobbyInbox and let scheduled runs finish. This command clears the shared TabBraid profile and website sign-ins, restores the blank user questionnaire, and deletes the live agent database, TobbyInbox conversations, to-dos, scheduled tasks, run results, and notifications. It preserves manual backups, agent configuration and sign-in, the Secret Holder's shared secret, scheduler settings, saved browser scripts, and other library documents. Agent-native logs follow their own retention settings.

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --reset-personal-data
```

The command performs the reset and exits. For a Python installation, use `python -m tobbyinbox --reset-personal-data` with the same state directory you normally use.

### Access from another machine

With a [bundle built from the current checkout](#build-the-bundle), use `--host 0.0.0.0` to listen on all IPv4 interfaces.

```sh
flatpak run io.github.ThinkerYzu.TobbyInbox --host 0.0.0.0
```

From the other machine, open the server's private IP and the printed app port, for example `http://192.168.1.10:8080/`. The viewer uses the same server IP on a separate port. Both ports must be reachable on the private network. Use `--advertise-host` if clients connect through an address that differs from the server's local IP. TobbyInbox has a single account. Over plain HTTP, anyone who can read the network traffic can copy the access token or a browser's sign-in and use them. Use a trusted private network or an HTTPS reverse proxy.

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

The GitHub release workflow packages the wheel built for PyPI and attaches the Flatpak to the tagged release after the smoke test passes. To build a release bundle from a wheel you already built, run:

```sh
./packaging/flatpak/build.sh --wheel dist/tobbyinbox-*.whl
```

For local testing, install [uv](https://docs.astral.sh/uv/getting-started/installation/) and build the TobbyInbox wheel from the current checkout, including uncommitted changes.

```sh
./packaging/flatpak/build.sh --from-source
```

This writes `build/flatpak-artifacts/TobbyInbox-<version>-local-x86_64.flatpak`. The script updates the wheel lock in a temporary staging directory and keeps the other dependencies pinned. Both bundles use the same application ID, so installing either one updates the same local app.

To test changes from local `agent-proxy` and `r2d2box` checkouts, put them next to the TobbyInbox checkout and run the following command from TobbyInbox.

```sh
./packaging/flatpak/build.sh --local-agents
flatpak install --user ./build/flatpak-artifacts/TobbyInbox-*-local-agents-x86_64.flatpak
```

This mode packages the working trees of all three projects. The default build and `--from-source` use the pinned dependency wheels.

To test a local TabBraid build, supply its wheel.

```sh
./packaging/flatpak/build.sh --local-agents --tabbraid-wheel /path/to/tabbraid-WHEEL.whl
```

The bundle uses the supplied wheel unmodified. Signed-in application runs need a TabBraid that contains commit `d689e16`, which lets `--browser-origins` use an existing profile named with `--profile`. With an older TabBraid, including the pinned release, these runs stop with an error such as `browser_start_failed` and never open an unrestricted browser.

Keeping a page visible while the assistant uses it needs a TabBraid with `--mcp-keep-visible` (commit `68a716b`). With an older one, including the pinned release, TobbyInbox starts the browser without it.

To update either Python package, run `python3 packaging/flatpak/resolve-wheels.py TOBBYINBOX_VERSION TABBRAID_VERSION` and save its output as `packaging/flatpak/python-wheels.json`. To update Claude Code, verify the vendor's signed release manifest and update the version and `linux-x64` SHA-256 in the launcher. [Claude Code binary verification](https://code.claude.com/docs/en/setup#binary-integrity-and-code-signing)

The bundled agent-proxy reads chat transcripts from the `CLAUDE_CONFIG_DIR` set by the launcher. The launcher uses Claude Code's `IS_DEMO` option to skip terminal onboarding in the hidden web chat session. [Claude Code environment variables](https://code.claude.com/docs/en/env-vars)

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
