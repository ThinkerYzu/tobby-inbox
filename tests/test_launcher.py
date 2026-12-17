import argparse
from contextlib import ExitStack
import os

import pytest

from tobbyinbox import __main__ as launcher


def test_busy_defaults_use_distinct_free_ports(monkeypatch, capsys):
    monkeypatch.setenv("TOBBYINBOX_LOGIN_ID", "environment-id")
    parser = argparse.ArgumentParser()
    launcher.add_server_arguments(parser)
    listen = launcher.listen

    def assert_origins(server, *, sockets):
        app_port, viewer_port = [listener.getsockname()[1] for listener in sockets]
        assert all(listener.getsockname()[0] == "127.0.0.1" for listener in sockets)
        assert len({app_port, viewer_port, *occupied.values()}) == 4
        assert os.environ["TOBBYINBOX_APP_ORIGIN"] == f"http://127.0.0.1:{app_port}"
        assert os.environ["TOBBYINBOX_VIEWER_ORIGIN"] == f"http://127.0.0.1:{viewer_port}"
        assert os.environ["TOBBYINBOX_LOGIN_ID"] == "reviewer"
        output = capsys.readouterr().out
        assert f"http://127.0.0.1:{app_port}/" in output
        assert "sign in as reviewer." in output
        assert "Local access token: generated-for-test" in output

    with ExitStack() as stack:
        occupied = {port: stack.enter_context(listen(0)).getsockname()[1] for port in (8080, 8081)}
        monkeypatch.setattr(launcher, "listen", lambda port: listen(occupied.get(port, port)))
        monkeypatch.setattr(launcher.uvicorn.Server, "run", assert_origins)
        monkeypatch.setenv("TOBBYINBOX_APP_ORIGIN", "")
        monkeypatch.setenv("TOBBYINBOX_VIEWER_ORIGIN", "")
        launcher.serve(parser, parser.parse_args(["--login-id", "reviewer"]), generated_token="generated-for-test")


def test_explicit_busy_port_exits_before_printing_token(capsys):
    parser = argparse.ArgumentParser()
    launcher.add_server_arguments(parser)

    with launcher.listen(0) as occupied:
        port = occupied.getsockname()[1]
        with pytest.raises(SystemExit) as error:
            launcher.serve(parser, parser.parse_args(["--viewer-port", str(port)]), generated_token="unused")

    assert error.value.code == 1
    output = capsys.readouterr()
    assert f"Cannot start the viewer on 127.0.0.1:{port}" in output.err
    assert output.out == ""
