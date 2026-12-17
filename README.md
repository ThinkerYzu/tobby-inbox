# TobbyInbox

TobbyInbox is a personal assistant for messages, follow-ups, and scheduled work.

## Security status

TobbyInbox is an early prototype for local, single-user testing. The current version has basic access controls, including a local access token. Broader security protections are planned for a future release. Keep the app on loopback or a trusted private network, and use test accounts and data.

## Run locally

### Quick start with Flatpak

On x86-64 Linux, install Flatpak with your system package manager and [download the TobbyInbox 0.1.5 Flatpak](https://github.com/ThinkerYzu/tobby-inbox/releases/download/v0.1.5/TobbyInbox-0.1.5-x86_64.flatpak). Run these commands from the directory containing the download.

```sh
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.freedesktop.Platform//25.08
flatpak install --user ./TobbyInbox-0.1.5-x86_64.flatpak
flatpak run io.github.ThinkerYzu.TobbyInbox
```

On first launch, TobbyInbox downloads and verifies Claude Code. Follow the terminal prompt to sign in to Claude, then open the local URL printed in the terminal. Sign in to TobbyInbox as `tobbyinbox` and use the printed access token as the password.

See the [Flatpak guide](packaging/flatpak/README.md) to set your own login ID and access token.

## Run with Python

For chat or scheduled prompts with the Python package, [sign in to Claude Code](#sign-in-to-claude-code) before installing TobbyInbox.

On a fresh Ubuntu 24.04 LTS or 26.04 LTS installation, install Python's virtual environment support and `curl` for the Claude Code installer:

```sh
sudo apt update
sudo apt install ca-certificates curl python3 python3-venv
```

On other systems, use Python 3.11 or later with `venv`.

### Sign in to Claude Code

TobbyInbox uses **Claude Code 2.1.316 or later** for chat and scheduled prompts. If you use Codex, sign in to Claude Code for these features. On Ubuntu, use the [Claude Code native installer](https://code.claude.com/docs/en/setup#install-claude-code):

```sh
curl -fsSL https://claude.ai/install.sh | bash -s stable
export PATH="$HOME/.local/bin:$PATH"
claude --version
claude
```

If Claude Code is already installed, run `claude --version` and `claude`. Finish signing in as the user who will run TobbyInbox, then return to the shell. Keep `claude` on `PATH` in the shell that starts TobbyInbox.

### Install TobbyInbox

Install the prebuilt TobbyInbox wheel as your regular user. Use the directory where you want TobbyInbox to keep its local state.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --only-binary=tobbyinbox tobbyinbox
```

The `--only-binary=tobbyinbox` flag makes pip use a wheel for TobbyInbox. Pip also installs the scheduler and the other Python dependencies. [TobbyInbox on PyPI](https://pypi.org/project/tobbyinbox/)

To install version 0.1.5 directly from GitHub, run this command in the same virtual environment. [GitHub release files](https://github.com/ThinkerYzu/tobby-inbox/releases/tag/v0.1.5)

```sh
python -m pip install https://github.com/ThinkerYzu/tobby-inbox/releases/download/v0.1.5/tobbyinbox-0.1.5-py3-none-any.whl
```

For browser support, follow [Install TabBraid](#install-browser-and-chat-support).

Set a local access token and run the web app:

```sh
export TOBBYINBOX_ACCESS_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf 'Local access token: %s\n' "$TOBBYINBOX_ACCESS_TOKEN"
python -m tobbyinbox
```

Open [the local app](http://127.0.0.1:8080/) and sign in as `tobbyinbox` with the token printed in your terminal. The development launcher serves the main app on port 8080 and the embedded viewer on port 8081, both on loopback. Use `--port` and `--viewer-port` to change the ports.

Use `--login-id reviewer` or set `TOBBYINBOX_LOGIN_ID` to choose a different login ID. Paste the access token into the browser's password field.

To connect from another machine on a trusted private network, run the current source build with both ports bound to all IPv4 interfaces.

```sh
python -m tobbyinbox --host 0.0.0.0
```

Open the app with the server's private IP and the printed app port, for example `http://192.168.1.10:8080/`. The viewer uses the same server IP on its separate port. Both ports need to be reachable. Use `--advertise-host` if clients connect through an address that differs from the server's local IP.

In **Chat**, open **Sessions** to resume a conversation or choose **New session**. Each conversation has its own history. All chats use the same TabBraid profile and saved site sign-ins.

The chat history scrolls inside the message pane, keeping the tab strip and composer visible. New messages follow the bottom when you are already there. When you scroll up, the pane keeps your reading position.

## Install from source

For development or to run the synthetic inbox, install Git, clone the public repository, and run the tests:

```sh
git clone https://github.com/ThinkerYzu/tobby-inbox.git
cd tobby-inbox
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest
```

## Local message fixture

In another terminal, serve the synthetic inbox from the repository root:

```sh
python3 -m http.server --bind 127.0.0.1 --directory tests/fixtures/mail 8090
```

Open [the fixture inbox](http://127.0.0.1:8090/). It serves a message list with three linked detail pages. **Room booking for Thursday** asks the recipient to confirm by Wednesday at noon. The maintenance notice and payment receipt are informational.

## Try the follow-up workflow

<a id="install-browser-and-chat-support"></a>

### Install TabBraid

TabBraid publishes a prebuilt wheel for x86-64 Linux with glibc 2.39 or later, including 64-bit Intel or AMD Ubuntu 24.04 LTS and 26.04 LTS. Install Fontconfig and a font package for the wheel:

```sh
sudo apt install fontconfig fonts-dejavu-core
```

Activate TobbyInbox's virtual environment and install the TabBraid binary from PyPI. The `--only-binary=tabbraid` flag requires a prebuilt wheel for TabBraid. The wheel includes the native browser runtime and installs the `tabbraid` command in the virtual environment.

```sh
. .venv/bin/activate
python -m pip install --only-binary=tabbraid tabbraid==0.1.3
```

To check the installation, run `command -v tabbraid`. If you installed from source, run `python -m pytest` in the checkout to include the TabBraid integration tests.

You can also download the Linux wheel from the [TabBraid 0.1.3 release](https://github.com/ThinkerYzu/tabbraid/releases/tag/v0.1.3) and install it from the directory containing the file with `python -m pip install ./tabbraid-0.1.3-py3-none-manylinux_2_39_x86_64.whl`. See the [TabBraid host requirements](https://github.com/ThinkerYzu/tabbraid/blob/master/docs/build.md#build-a-viewer-wheel-for-uvx) for other platforms.

### Run the fixture workflow

Start the app and the fixture servers as above. In the app's chat, submit:

> Using TabBraid, open http://127.0.0.1:8090/. Find the email that needs follow-up. Open its detail page and tell me the subject, the requested action, and the deadline.

The assistant should open **Room booking for Thursday** and report that Avery wants a reply confirming whether the room is still needed by Wednesday at noon.

The app finds `tabbraid` on PATH. To use a custom installation, set `TOBBYINBOX_TABBRAID` to its executable. TabBraid stores the shared profile under the ignored `.tobbyinbox/` directory. To use a fresh state directory, set `TOBBYINBOX_STATE_DIR` before starting the app. The default test suite uses local synthetic data and runs without a live Claude Code session.

<a id="embedded-browser-sign-in"></a>

## Embedded browser

With TabBraid installed, open the **Browser** tab and enter a website URL. You can interact with the site in the viewer and sign in there when needed. Choose **Close browser** to stop the standalone browser session and release the profile for chat. TabBraid keeps saved cookies for later sessions. Finish any active chat turn before opening the viewer.

For a private test deployment behind a reverse proxy, set `TOBBYINBOX_APP_ORIGIN` and `TOBBYINBOX_VIEWER_ORIGIN` to distinct, same-site HTTPS origins. Route both hosts to the same TobbyInbox ASGI process. The reverse proxy must preserve the external host and scheme, support WebSocket upgrades and streaming HTTP, and omit viewer query strings from access logs. Keep TabBraid itself on the server's loopback interface. The embedded viewer supports WebSocket and TabBraid's HTTP polling fallback.

## Work on a page with the assistant

Ask the assistant to share its current page when you need to do a step yourself. Open the chat link or select **Browser** to interact with the live TabBraid page in TobbyInbox. Click **Done** to close your view and give the assistant control again. Return to **Chat** and tell the assistant to continue from the live page. To revisit it, follow the same link and choose **Reopen browser**, or use **Reopen shared browser** on the Browser tab. You can take control again while the page is available and the assistant is between browser actions.

TobbyInbox allows one active handoff at a time. After you click **Done**, the assistant can share that page again or open and share another page. Each handoff lasts up to 15 minutes. The link expires when the shared runtime closes or disconnects.

## Reuse a browser script

When a web query repeats or you tell the assistant it will recur, it checks for a matching saved script. For a new operation, the assistant can save the reusable steps after the first successful run when it already knows they will be needed again. Otherwise it looks for signs of repetition in the conversation. In another chat, it can run the same script with fresh inputs against the same site origin. A local test origin includes its port.

The assistant discovers saved scripts with `scripts.list`, inspects revisions with `scripts.get`, saves steps with `scripts.save`, and invokes them with `scripts.run`.

The registry is stored as `scripts.sqlite3` under the app's state directory. A script records its service origin, read or write operation, description, input schema, expected output, and JavaScript function. The script receives inputs as JSON data. Each invocation resolves the current TabBraid document before running, and the browser returns the outcome and operation ID. Saved scripts should use the browser profile's signed-in state and keep credential values out of code and results.

Run the tests with TabBraid installed and the environment activated to include the real MCP test. It saves a script in one TabBraid process, changes the fixture, and reuses the same revision in a new process.

## Schedule work

Open **Tasks** to create or edit a schedule, pause or resume a task, run it immediately, or delete it. Enter a Claude Code prompt, or select a saved browser script with a target URL and JSON arguments. For browser tasks, the saved revision is pinned when you save the task. The assistant can also create scheduled tasks using its task tools.

By default, the TobbyInbox server runs a scheduler tick at startup and every 10 minutes while the server is running. This uses the ai-crontab bundled with TobbyInbox. You can select this explicitly with `python -m tobbyinbox --scheduler bundled`.

To drive ticks with a separately installed ai-crontab, start TobbyInbox with `python -m tobbyinbox --scheduler external`. For an ASGI launcher, set `TOBBYINBOX_SCHEDULER=bundled` or `TOBBYINBOX_SCHEDULER=external` in the server environment. To tick from system cron every 10 minutes, add an entry like this with absolute paths for your installation:

```cron
*/10 * * * * /path/to/bin/ai-crontab --root /path/to/tobbyinbox-state/scheduler tick
```

Both modes use TobbyInbox's scheduler directory, `.tobbyinbox/scheduler/` by default or the `scheduler/` subdirectory of `TOBBYINBOX_STATE_DIR`. Start the server once to create its scheduler configuration. Use the same server account and a compatible ai-crontab installation for external ticks. A task becomes eligible at its scheduled time and starts on a subsequent tick. **Run now** starts work immediately in either mode. External ticks can also start tasks while the web server is stopped.

Scheduled browser jobs use the profile associated with the task and run the pinned script through TabBraid. A job records a busy result if the profile is in use by sign-in or chat. In **Results**, open a finished run to see its outcome and mark it seen. **Notifications** has its own count. Select **Notify when it finishes** for a browser job whose success should also create a notification.

## Personal to-dos

Open **To-dos** to create an item, update its title and details, add progress notes, or mark it complete. The assistant can manage the same items through chat. Progress notes show whether they came from you or the assistant.

The shared list is stored in `todos.sqlite3` under the app's state directory. Use **Scheduled tasks** for jobs that should run on the server later.

## Personal Information library

Open **Library**, then choose **Personal Information** to browse the question-to-document map. You can open Markdown documents and search their titles, questions, descriptions, and text. Ask the assistant to file or update a personal reference note, or to search the library for an answer.

The library lives under `library/` in the app's state directory. It starts with a root map and maintenance guide and one subject directory, `personal-information/`. When the assistant files or updates a document, TobbyInbox updates the subject map.

**User profile** starts as a questionnaire in Personal Information. The assistant reads it at the start of a chat session. The short questionnaire asks what you want help with, your preferred name, your email address, and your time zone. Ask for the full questionnaire to see the optional questions as well. You can answer any subset, skip questions, or return to the rest later.

## Release a version

GitHub Actions builds a wheel and a source distribution for pull requests, pushes to `master`, and version tags. The tests install those distributions in clean virtual environments and launch the installed app. The wheel also runs the TabBraid integration tests on Ubuntu 24.04.

For the first PyPI release, add a [pending Trusted Publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/) for project `tobbyinbox`, owner `ThinkerYzu`, repository `tobby-inbox`, workflow `release.yml`, and environment `pypi`.

Before tagging, update the version in `pyproject.toml` and confirm that all package dependencies resolve from PyPI. In GitHub Actions, wait for the build and distribution tests to pass on the release commit. Push a tag that matches the version, such as `v0.1.0` for version `0.1.0`. The tag workflow reruns the checks, publishes the tested artifacts to PyPI, and attaches them to a GitHub release. Check the workflow run for the status of both uploads.

## License

TobbyInbox is available under the [MIT License](LICENSE).
