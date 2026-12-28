<img src="packaging/flatpak/tobbyinbox-icon.png" width="96" height="96" alt="An elf holding a sealed envelope">

# TobbyInbox

TobbyInbox is a personal assistant for messages, follow-ups, and scheduled work.

![TobbyInbox demo: the agent browses Reddit and draws a chart, the owner signs in on the shared page, the library, and a scheduled task.](https://raw.githubusercontent.com/ThinkerYzu/tobby-inbox/master/docs/demo.gif)

## Security status

TobbyInbox is an early prototype for local, single-user testing. The owner signs in with one login ID and access token, and can sign browsers out again. Broader security protections are planned for a future release. Plain HTTP is not encrypted, so it is unsafe on a network you do not trust. Keep the app on loopback or a trusted private network, and use test accounts and data.

## Run locally

### Quick start with Flatpak

On x86-64 Linux, install Flatpak with your system package manager and download the x86-64 `.flatpak` from the [latest GitHub release](https://github.com/ThinkerYzu/tobby-inbox/releases/latest). Run these commands from the directory containing the downloaded bundle.

```sh
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.freedesktop.Platform//25.08
flatpak install --user ./TobbyInbox-*-x86_64.flatpak
flatpak run io.github.ThinkerYzu.TobbyInbox
```

On first launch, choose a backend in the terminal: Claude Code, OpenCode, or Codex in bundles that support it. Sign in if you choose Claude Code or Codex, or select a local model for OpenCode. Then open the local URL printed in the terminal. On the [sign-in page](#sign-in-to-tobbyinbox), enter the login ID `tobbyinbox` and the printed access token.

See the [Flatpak guide](packaging/flatpak/README.md) to set your own login ID and access token or build a local bundle with Claude Code and OpenCode.

To start with a clean browser profile, questionnaire, and inbox data, see [Reset personal data](packaging/flatpak/README.md#reset-personal-data).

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

To install from GitHub, download the `tobbyinbox` wheel from the [latest release](https://github.com/ThinkerYzu/tobby-inbox/releases/latest). In the same virtual environment, run this command from the directory containing the downloaded wheel.

```sh
python -m pip install ./tobbyinbox-*-py3-none-any.whl
```

For browser support, follow [Install TabBraid](#install-browser-and-chat-support).

Create an access token once and keep it in a file that only you can read:

```sh
mkdir -p ~/.config
(umask 077; python -c 'import secrets; print(secrets.token_urlsafe(32))' > ~/.config/tobbyinbox-token)
cat ~/.config/tobbyinbox-token
```

Then run the web app with it, now and at each later start. A different token would sign out every browser.

```sh
export TOBBYINBOX_ACCESS_TOKEN="$(cat ~/.config/tobbyinbox-token)"
python -m tobbyinbox
```

Open [the local app](http://127.0.0.1:8080/) and [sign in](#sign-in-to-tobbyinbox) as `tobbyinbox` with the token. The development launcher serves the main app on port 8080 and the embedded viewer on port 8081, both on loopback. Use `--port` and `--viewer-port` to change the ports.

Use `--login-id reviewer` or set `TOBBYINBOX_LOGIN_ID` to choose a different login ID.

To connect from another machine on a trusted private network, run the current source build with both ports bound to all IPv4 interfaces.

```sh
python -m tobbyinbox --host 0.0.0.0
```

Open the app with the server's private IP and the printed app port, for example `http://192.168.1.10:8080/`. The viewer uses the same server IP on its separate port. Both ports need to be reachable. Use `--advertise-host` if clients connect through an address that differs from the server's local IP.

This connection is plain HTTP. Anyone who can read the network traffic can copy the access token or a browser's sign-in and use them. On a network you do not trust, use an [HTTPS reverse proxy](#install-browser-and-chat-support).

In **Chat**, open **Sessions** to resume a conversation or choose **New session**. Each conversation has its own history. All chats use the same TabBraid profile and saved site sign-ins.

The chat history scrolls inside the message pane, keeping the tab strip and composer visible. New messages follow the bottom when you are already there. When you scroll up, the pane keeps your reading position.

## Sign in to TobbyInbox

Each browser signs in once on the sign-in page, with the login ID (`tobbyinbox` unless you chose another) and the access token. A password manager can save both.

- **How long it lasts.** A browser stays signed in until you have not used it for 30 days, and for at most 180 days. Restarting TobbyInbox does not sign it out, even if the launcher generates a new token.
- **What ends every sign-in.** Starting TobbyInbox with a different login ID, or with an access token that differs from the last one you set.
- **Wrong attempts.** After five wrong attempts from one address, TobbyInbox makes that address wait 5 to 60 seconds before each new one.

### Sign out

Open **Account** at the top of any page.

- **Sign out** ends the sign-in of this browser.
- **Sign out other devices** ends all the others and keeps this one. Use it if you lost a device.

Both also close the chat and browser views that are open there. A running chat turn or scheduled task continues. Scripts with the access token are not affected. If someone else may know the token, start TobbyInbox with a new one.

### Use a script

Scripts send the login ID and access token with HTTP Basic. They need no sign-in page or cookie:

```sh
curl --user "tobbyinbox:$TOBBYINBOX_ACCESS_TOKEN" http://127.0.0.1:8080/browser/status
```

A request that changes something also needs an `Origin` header with the app's own address, such as `Origin: http://127.0.0.1:8080`. HTTP Basic is ignored if the request looks like it comes from a browser, so do not send a `User-Agent` that starts with `Mozilla/`.

## Add TobbyInbox to your home screen

TobbyInbox can have its own icon and window, like an app. Open it in the browser first, with the address you use every day.

- **iPhone and iPad.** In Safari, choose **Share**, then **Add to Home Screen**. Leave **Open as Web App** on if it is offered. The app has its own sign-in, separate from Safari's, so sign in once more after opening it.
- **Android.** In Chrome's menu, choose **Add to Home screen**. Over plain HTTP this makes a shortcut that opens in the browser.
- **Desktop.** On the computer that runs TobbyInbox, open its `http://127.0.0.1` address in Chrome or Edge and choose **Install** in the address bar or menu.

If you run several instances, each one gets its own icon. The icons look the same, so type a different name for each when the phone asks for one.

The window has no browser bars. Use **Back** and **Reload** at the top of the page. Links to other sites open outside the window.

**What plain HTTP does not allow.** Browsers require HTTPS for a real installation on Android or from another computer, for notifications, and for a page of TobbyInbox's own when there is no connection. If the app opens without a connection, close it and open it again later.

## Install from source

For development, install Git, clone the public repository, and run the tests.

```sh
git clone https://github.com/ThinkerYzu/tobby-inbox.git
cd tobby-inbox
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest
```

To run the tests in parallel, add the number of processes, for example `python -m pytest -n 8`.

<a id="install-browser-and-chat-support"></a>

## Install TabBraid for Python

TabBraid publishes a prebuilt wheel for x86-64 Linux with glibc 2.39 or later, including 64-bit Intel or AMD Ubuntu 24.04 LTS and 26.04 LTS. Install Fontconfig and a font package for the wheel:

```sh
sudo apt install fontconfig fonts-dejavu-core
```

Activate TobbyInbox's virtual environment and install the TabBraid binary from PyPI. The `--only-binary=tabbraid` flag requires a prebuilt wheel for TabBraid. The wheel includes the native browser runtime and installs the `tabbraid` command in the virtual environment.

```sh
. .venv/bin/activate
python -m pip install --only-binary=tabbraid tabbraid==0.1.6
```

To check the installation, run `command -v tabbraid`. If you installed from source, run `python -m pytest` in the checkout to include the TabBraid integration tests.

You can also download the Linux wheel from the [TabBraid 0.1.6 release](https://github.com/ThinkerYzu/tabbraid/releases/tag/v0.1.6) and install it from the directory containing the file with `python -m pip install ./tabbraid-0.1.6-py3-none-manylinux_2_39_x86_64.whl`. See the [TabBraid host requirements](https://github.com/ThinkerYzu/tabbraid/blob/master/docs/build.md#build-a-viewer-wheel-for-uvx) for other platforms.

The app finds `tabbraid` on PATH. To use a custom installation, set `TOBBYINBOX_TABBRAID` to its executable. The tests that need the `tabbraid` command are skipped when it is not on PATH.

TabBraid 0.1.6 or later keeps a page visible while the assistant uses it and nobody is viewing it (`--mcp-keep-visible`). With 0.1.5, such a page counts as hidden 5 seconds after a navigation and its timers slow down, which can disturb some sites.

<a id="embedded-browser-sign-in"></a>

## Embedded browser

With TabBraid installed, open the **Browser** tab and enter a website URL. You can interact with the site in the viewer and sign in there when needed. Choose **Close browser** to stop the standalone browser session and release the profile for chat. TabBraid keeps saved cookies for later sessions. Finish any active chat turn before opening the viewer.

For a private test deployment behind a reverse proxy, set `TOBBYINBOX_APP_ORIGIN` and `TOBBYINBOX_VIEWER_ORIGIN` to distinct, same-site HTTPS origins. Route both hosts to the same TobbyInbox ASGI process. The reverse proxy must preserve the external host and scheme, support WebSocket upgrades and streaming HTTP, and omit viewer query strings from access logs. Keep TabBraid itself on the server's loopback interface. The embedded viewer supports WebSocket and TabBraid's HTTP polling fallback.

## Work on a page with the assistant

Ask the assistant to share its current page when you need to do a step yourself. Open the chat link or select **Browser** to interact with the live TabBraid page in TobbyInbox. Click **Done** to close your view and give the assistant control again. Return to **Chat** and tell the assistant to continue from the live page. To revisit it, follow the same link and choose **Reopen browser**, or use **Reopen shared browser** on the Browser tab. You can take control again while the page is available and the assistant is between browser actions.

TobbyInbox allows one active handoff at a time. After you click **Done**, the assistant can share that page again or open and share another page. Each handoff lasts up to 15 minutes. The link expires when the shared runtime closes or disconnects.

### Form requests

The assistant can post a request to have a sign-in or a form completed by a Secret Holder, a separate program that knows your passwords and personal details. A Holder can [connect](#connect-a-secret-holder), and sign in or fill in a form. The Holder chooses where:

- **In a temporary browser.** That browser and its files are deleted when the request ends, so the assistant gets only the outcome, not the sign-in.
- **In the assistant's own browser**, on the page it has open. Afterwards the assistant is signed in there. The browser goes back on another page, without its history, or is closed.

TobbyInbox refuses a page that the assistant ran a script in, because the script could read what the Holder types. The assistant then has to reload it. This check needs TabBraid 0.1.6 or later.

The Holder can work through a form of several pages. If it lacks something, such as the time you prefer, it asks the assistant, which answers from what you told it or asks you.

The tools are `form.request`, `form.wait`, `form.answer` and `form.cancel`.

A request needs a connected Holder. Without one it is refused at once, nothing is posted, and the assistant can ask you to do the step in the shared browser instead.

While a request is open, the assistant cannot use its browser. The request is listed at the top of **Notifications**, where you can cancel it. If you continue in another chat or open a website in the **Browser** tab, a request nobody has taken is cancelled. Requests are kept in memory only and end when TobbyInbox stops.

A scheduled task can post requests too. The time it waits does not count against its time limit, and later tasks wait until the request ends. If no Holder is connected, the task asks you to do the step yourself. This needs TobbyInbox's own scheduler, not an external one.

While a Holder is connected, a request waits without a time limit. If the Holder disconnects, the request fails unless a Holder connects again within 60 seconds. To limit how long a request waits for a Holder to take it, start TobbyInbox with `--form-expiry-minutes 15`, or set `TOBBYINBOX_FORM_EXPIRY_MINUTES=15` for an ASGI launcher.

### Connect a Secret Holder

A Secret Holder connects to TobbyInbox over TCP and proves that it knows a shared secret. Create the secret with the command for your installation:

- Python: `python -m tobbyinbox --new-holder-secret`
- Flatpak: `flatpak run io.github.ThinkerYzu.TobbyInbox --new-holder-secret`

The command prints the secret and exits. Copy it to the Holder and restart TobbyInbox, which then prints the address the Holder connects to. It uses port 8082 on this computer, or a free port if that one is taken. Choose a fixed port with `--holder-port`.

Run the command again to replace the secret. This needs no restart and disconnects a Holder that uses the old one. To turn the port off, delete `holder-secret` from the state directory and restart. Personal-data reset keeps the secret.

For a Holder on another device, add `--holder-host` with this computer's address. The connection is not encrypted, so anyone who can watch that network can read what the Holder sends. Use a trusted network or an SSH tunnel.

`tests/scripted_holder.py` is a small example of a Holder. With `--login` it signs in to a test site, and with `--profile agent --clear URL` it does so in the assistant's browser and leaves it at that URL. It can also complete a form of several pages and ask the assistant for a missing value.

## Reuse a browser script

Before the assistant writes new code for a site, it looks for a saved script that already does the work. When you ask for the same thing the third time in a chat, it saves the steps as a script before it answers, and tells you. "Do again" counts as asking for the same thing. To have a script saved at once, ask for one or say that you will need it again.

TobbyInbox reminds the assistant of this. It counts your requests in each chat for which the assistant ran its own code on a site, and from the third one it adds a note to the result. The count keeps the site and a number, not what you asked for, and is deleted with the chat. In another chat, it can run the same script with fresh inputs against the same site origin. The origin includes the scheme, host, and port.

The assistant discovers saved scripts with `scripts.list`, inspects revisions with `scripts.get`, saves steps with `scripts.save`, and invokes them with `scripts.run`.

The registry is stored as `scripts.sqlite3` under the app's state directory. A script records its service origin, read or write operation, description, input schema, expected output, and JavaScript function. The script receives inputs as JSON data. Each invocation resolves the current TabBraid document before running, and the browser returns the outcome and operation ID. Saved scripts should use the browser profile's signed-in state and keep credential values out of code and results.

## Schedule work

Open **Tasks** to create or edit a schedule, pause or resume a task, run it immediately, or delete it. Enter a prompt for the selected agent, or select a saved browser script with a target URL and JSON arguments. For browser tasks, the saved revision is pinned when you save the task. The assistant can also create scheduled tasks using its task tools.

Scheduled prompts can browse, run and save scripts, read and edit Library documents including your profile, manage to-dos and prerequisites, consult workflow guides, and use shared datasets. This applies to existing schedules after an upgrade. Review their instructions and specify which changes you authorize.

Each new scheduled prompt has its own browser sign-ins, so it can run while you use Chat. It starts signed out everywhere. When a site needs a sign-in, you get a notification: choose **Open the task's browser**, sign in, then **Done**. If a page is open in the **Browser** tab, TobbyInbox asks before closing it. The sign-in is kept for later runs until the site expires it. To share Chat's sign-ins instead, change **Browser sign-ins** on the task's edit page. A shared task cannot browse while Chat has the browser, and Chat takes it as soon as a conversation starts. Schedules made before this change keep sharing Chat's sign-ins until you switch them, and so do scheduled browser scripts. Deleting a task or switching it back to sharing deletes its own sign-ins.

A scheduled prompt can also run a saved application with your sign-in, if you allow it. Ask in Chat, for example: "Every Monday, run `orders-import` for the missing year, signed in to shop.example." The assistant names each site and asks before it saves the permission. The permission covers one exact application revision. The task's edit page shows the list. Ask in Chat to change or withdraw it, even while the task is running. The run closes the agent's browser, uses only the allowed site, and then the agent can browse again. This permission prevents mistakes. It is not a security boundary, because scheduled agents can also create and edit scheduled tasks.

By default, the TobbyInbox server runs a scheduler tick at startup and every 10 minutes while the server is running. This uses the ai-crontab bundled with TobbyInbox. You can select this explicitly with `python -m tobbyinbox --scheduler bundled`.

Automatic ticks start **one run at a time** by default. Other due tasks wait for a later tick. Run `python -m tobbyinbox --max-concurrent-runs 3` to allow three concurrent runs. The command saves the limit and exits without starting TobbyInbox. The next tick uses the new limit. The setting persists for bundled and external ticks. Use `--max-concurrent-runs 1` to restore the default. Upgrades preserve any existing explicit limit. **Run now** bypasses this limit, but a task already running cannot start again. Only one run can use the shared browser profile at a time.

To drive ticks with a separately installed ai-crontab, start TobbyInbox with `python -m tobbyinbox --scheduler external`. For an ASGI launcher, set `TOBBYINBOX_SCHEDULER=bundled` or `TOBBYINBOX_SCHEDULER=external` in the server environment. To tick from system cron every 10 minutes, add an entry like this with absolute paths for your installation:

```cron
*/10 * * * * /path/to/bin/ai-crontab --root /path/to/tobbyinbox-state/scheduler tick
```

Both modes use TobbyInbox's scheduler directory, `.tobbyinbox/scheduler/` by default or the `scheduler/` subdirectory of `TOBBYINBOX_STATE_DIR`. Start the server once to create its scheduler configuration. Use the same server account and a compatible ai-crontab installation for external ticks. A task becomes eligible at its scheduled time and starts on a subsequent tick. **Run now** starts work immediately in either mode. External ticks can also start tasks while the web server is stopped.

Scheduled browser jobs use the profile associated with the task and run the pinned script through TabBraid. A job records a busy result if the profile is in use by sign-in or chat. In **Results**, open a finished run to see its outcome and mark it seen. **Notifications** has its own count. Select **Notify when it finishes** for a browser job whose success should also create a notification.

In Chat, ask the assistant to inspect, edit, pause, resume, run or delete scheduled tasks. Pausing keeps history. Deleting removes the task and its run history. The assistant can summarize unread notifications, investigate failed runs and turn selected items into to-dos or Library notes. Chat reads leave both counters unchanged unless you explicitly ask to mark items read.

## Personal to-dos

Open **To-dos** to create an item, update its title and details, add progress notes, or mark it complete. The assistant can manage the same items through chat. Progress notes show whether they came from you or the assistant.

Under **Prerequisites**, choose another to-do and select **Add prerequisite**. Repeat for each item you need to finish first. **Open** includes both **Ready** and **Blocked** items. Completing or removing the last unfinished prerequisite makes the item ready. Removing a link leaves both to-dos intact. You can also ask the assistant to manage these links.

The shared list is stored in `todos.sqlite3` under the app's state directory. Use **Scheduled tasks** for jobs that should run on the server later.

## Personal Information library

Open **Library**, then choose **Personal Information** to browse the question-to-document map. You can open Markdown documents and search their titles, questions, descriptions, and text. Ask the assistant to file or update a personal reference note, or to search the library for an answer.

The Library renders standalone static `<svg>` blocks and fenced `mermaid` diagrams offline. Use basic SVG shapes, text and presentation attributes. Leave out scripts, stylesheets, external resources and interactive actions. Put an explanation near each diagram. Unsupported diagrams remain readable as source.

The packaged renderer uses `dist/mermaid.min.js` and `LICENSE` from the npm package `mermaid@13.0.0`. The license is shipped as `static/mermaid.LICENSE`.

The library lives under `library/` in the app's state directory. It starts with a root map, editable filing preferences, and one subject directory, `personal-information/`. When the assistant files, updates or deletes a document, TobbyInbox refreshes the subject map. You can ask the assistant to delete ordinary notes. The profile, maps, rules and maintenance guides are protected from deletion. Links in other documents stay unchanged. To recover a deleted note, you need a [backup](#back-up-and-restore-the-library) made before deletion.

Choose **Library → User rules → Edit user rules** to save filing preferences in `library/USER-RULES.md`, or ask the assistant to update them. The app supplies read-only `MAINTENANCE.md` guides at the root and under Personal Information. On first use after upgrading, it preserves existing guides as `MAINTENANCE.md.bak` in their original directories, adding a numeric suffix if needed. Copy any preferences you want to keep using into User rules. The assistant does not apply backup contents automatically.

**User profile** starts as a questionnaire in Personal Information. The assistant reads it at the start of a chat session. The short questionnaire asks what you want help with, your preferred name, your email address, and your time zone. Ask for the full questionnaire to see the optional questions as well. You can answer any subset, skip questions, or return to the rest later.

### Back up and restore the Library

With a build from this checkout, run one command in the same environment and working directory you use to start the app.

- Python installation: `python -m tobbyinbox --backup-library`
- Flatpak: `flatpak run io.github.ThinkerYzu.TobbyInbox --backup-library`

The command prints the absolute path of a private snapshot directory and exits. Flatpak normally writes under `~/.var/app/io.github.ThinkerYzu.TobbyInbox/data/tobbyinbox/backups/`. Each snapshot includes the Library documents, maps, User rules and personal profile. It excludes other app data. Backups are manual. Personal-data reset leaves them intact. Remove sensitive snapshots separately and keep a copy outside app storage before removing app data.

To recover an earlier version, stop TobbyInbox and any external scheduled runs. The following example restores the **entire Library** from a snapshot in its original location. Replace the sample path with the printed path. The previous Library stays in a private temporary directory under the state directory.

```sh
snapshot='/absolute/path/to/backups/library-TIMESTAMP'
state=$(dirname "$(dirname "$snapshot")")
test -f "$snapshot/personal-information/README.md" &&
  work=$(mktemp -d "$state/restore.XXXXXXXX") &&
  cp -a "$snapshot" "$work/library" &&
  mv "$state/library" "$work/previous" &&
  (mv "$work/library" "$state/library" || { mv "$work/previous" "$state/library"; exit 1; }) &&
  printf 'Previous Library saved in %s\n' "$work/previous"
```

Restart the app and verify the documents and profile before removing the previous copy.

## Agent database

Starting the app creates a separate SQLite database for structured datasets. Chat and scheduled prompts share this database, including when the web server is stopped between runs. For example, ask chat to set up a price history, have a scheduled prompt record observations, then ask a new chat for weekly averages. A pinned browser script alone returns its result without invoking an agent.

| MCP tool | Use |
| --- | --- |
| `database.schema` | Inspect definitions. Filter by `table` or page with `limit` and `offset`. |
| `database.query` | Run one read-only query with optional positional `?` parameters in `params`. |
| `database.execute` | Submit up to 32 statements as one transaction. Each item has `sql` and optional `params`. |

The agent can create, alter and drop tables, edit rows and delete data. Make a [backup](#back-up-the-database) before changes you might need to undo. Each request runs against the dedicated database. Attachments, extension loading, file functions, explicit transactions and caller-supplied pragmas are blocked. Queries return up to 200 rows and 64 KiB. Use aggregation or pagination for larger results. Requests have a five-second deadline and can grow the database by up to 64 MiB per batch.

Chat maintains Library notes about table definitions, units, sources and collection schedules. Scheduled prompts receive dataset and ai-crontab tools. They can record observations directly without opening the browser or accessing Library files.

| Installation | Default database file |
| --- | --- |
| Python | `.tobbyinbox/datasets/agent.sqlite3` under the launch directory |
| Flatpak | `~/.var/app/io.github.ThinkerYzu.TobbyInbox/data/tobbyinbox/datasets/agent.sqlite3` |

If you set `TOBBYINBOX_STATE_DIR`, look under its `datasets/` directory instead. Use the same state directory when running the backup command.

### Back up the database

Run the command for your installation after the first startup. You can leave the app running.

- Python: `python -m tobbyinbox --backup-database`
- Flatpak built from this checkout: `flatpak run io.github.ThinkerYzu.TobbyInbox --backup-database`

The command prints the absolute path of a standalone SQLite file under `backups/` in app state. SQLite copies committed data and checks integrity before publication. If heavy writes prevent completion within a minute, retry during a quieter period. Open a copy of the backup in a desktop SQLite tool to explore the data. Keep private copies outside app storage before uninstalling. Personal-data reset clears the live database and retains manual backups. The Library has a [separate backup command](#back-up-and-restore-the-library).

### Edit or restore the database offline

Stop TobbyInbox and external scheduled jobs before editing the live file with a desktop SQLite tool. Close that tool before restarting the app or restoring a backup.

To restore a trusted backup from its original location, replace the sample path below with the printed path. These commands keep the old database and its journal files together for rollback.

```sh
snapshot='/absolute/path/to/backups/agent-TIMESTAMP.sqlite3'
state=$(dirname "$(dirname "$snapshot")")
test -s "$snapshot" &&
  work=$(mktemp -d "$state/restore.XXXXXXXX") &&
  mkdir -m 700 "$work/datasets" &&
  cp -p "$snapshot" "$work/datasets/agent.sqlite3" &&
  mv "$state/datasets" "$work/previous" &&
  (mv "$work/datasets" "$state/datasets" || { mv "$work/previous" "$state/datasets"; exit 1; }) &&
  printf 'Previous datasets saved in %s\n' "$work/previous"
```

Check the restored tables and run `PRAGMA integrity_check;` in your SQLite tool. Expect `ok`. Keep the previous directory until you verify the restored data. Remove old copies separately when no longer needed.

## Release a version

GitHub Actions builds a wheel and a source distribution for pull requests, pushes to `master`, and version tags. The tests install those distributions in clean virtual environments and launch the installed app. The wheel also runs the TabBraid integration tests on Ubuntu 24.04.

For the first PyPI release, add a [pending Trusted Publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/) for project `tobbyinbox`, owner `ThinkerYzu`, repository `tobby-inbox`, workflow `release.yml`, and environment `pypi`.

Before tagging, update the version in `pyproject.toml` and confirm that all package dependencies resolve from PyPI. Run the workflow manually on the release commit to build and test the x86-64 Flatpak without publishing. Push a tag that matches the version in `pyproject.toml`. The tag workflow tests the Python distributions, builds and checks the Flatpak using the same wheel, then publishes the wheel and source distribution to PyPI. It attaches all three files to the GitHub release.

## License

TobbyInbox is available under the [MIT License](LICENSE).
