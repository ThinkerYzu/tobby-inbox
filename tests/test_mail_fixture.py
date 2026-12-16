from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx


def test_inbox_serves_seeded_message_details():
    directory = Path(__file__).parent / "fixtures" / "mail"
    handler = partial(SimpleHTTPRequestHandler, directory=directory)
    messages = {
        "room-booking": "Please reply by Wednesday at noon",
        "maintenance-notice": "no reply is needed",
        "payment-receipt": "Your payment has cleared",
    }

    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{server.server_port}",
                trust_env=False,
            ) as client:
                inbox = client.get("/")
                assert inbox.status_code == 200
                for message, expected_content in messages.items():
                    path = f"messages/{message}.html"
                    assert f'href="{path}"' in inbox.text
                    response = client.get(path)
                    assert response.status_code == 200
                    assert expected_content in response.text
        finally:
            server.shutdown()
            worker.join()
