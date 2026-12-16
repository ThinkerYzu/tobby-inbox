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

Open [the local app](http://127.0.0.1:8080/) and sign in as `tobbyinbox` with the token printed in your terminal. Use loopback for this HTTP development server.

## Local message fixture

In another terminal, serve the synthetic inbox from the repository root:

```sh
python3 -m http.server --bind 127.0.0.1 --directory tests/fixtures/mail 8090
```

Open [the fixture inbox](http://127.0.0.1:8090/). It serves a message list with three linked detail pages. **Room booking for Thursday** asks the recipient to confirm by Wednesday at noon. The maintenance notice and payment receipt are informational.
