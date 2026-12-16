# TobbyInbox

TobbyInbox is a personal assistant for messages, follow-ups, and scheduled work.

## Run locally

Use Python 3.11 or later. From the repository root, create an environment, install the app, and run its tests:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest
```

Set a local access token and run the web app:

```sh
export TOBBYINBOX_ACCESS_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf 'Local access token: %s\n' "$TOBBYINBOX_ACCESS_TOKEN"
python -m uvicorn tobbyinbox.app:app --host 127.0.0.1 --port 8080
```

Open [the local app](http://127.0.0.1:8080/) and sign in as `tobbyinbox` with the token printed in your terminal. Use loopback for this HTTP development server. The chat panel connects to the app through its WebSocket.

## Local message fixture

In another terminal, serve the synthetic inbox from the repository root:

```sh
python3 -m http.server --bind 127.0.0.1 --directory tests/fixtures/mail 8090
```

Open [the fixture inbox](http://127.0.0.1:8090/). It serves a message list with three linked detail pages. **Room booking for Thursday** asks the recipient to confirm by Wednesday at noon. The maintenance notice and payment receipt are informational.

## Try the follow-up workflow

Install Claude Code 2.1.316 or later and sign in to it. On a host supported by the TabBraid wheel, install the browser extra in the same environment as TobbyInbox:

```sh
python -m pip install -e '.[test,browser]'
```

The tested combination was r2d2box 0.3.0, agent-proxy 0.3.1, Claude Code 2.1.348, and TabBraid 0.1.3. For TabBraid platform and build requirements, see the [upstream project](https://github.com/ThinkerYzu/tabbraid).

Start the app and the fixture servers as above. In the app's chat, submit:

> Using TabBraid, open http://127.0.0.1:8090/. Find the email that needs follow-up. Open its detail page and tell me the subject, the requested action, and the deadline.

The assistant should open **Room booking for Thursday** and report that Avery wants a reply confirming whether the room is still needed by Wednesday at noon.

The app finds `tabbraid` on PATH. To use a custom installation, set `TOBBYINBOX_TABBRAID` to its executable. TabBraid gets a dedicated profile under the ignored `.tobbyinbox/` directory for each chat session. To use a fresh state directory, set `TOBBYINBOX_STATE_DIR` before starting the app. The default test suite uses local synthetic data and runs without a live Claude Code session.
