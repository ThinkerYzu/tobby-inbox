import json
import socket
import sys
import time

mode = sys.argv[1]
assert sys.argv[2:4] == ["--application-runtime", "--host-rpc-fd"]
sock = socket.socket(fileno=int(sys.argv[4]))
stream = sock.makefile("rb")


def receive():
    size = int.from_bytes(stream.read(4), "big")
    return json.loads(stream.read(size))


def send(key, **fields):
    data = json.dumps(
        dict(jsonrpc="2.0", id=key, **fields), ensure_ascii=False
    ).encode()
    sock.sendall(len(data).to_bytes(4, "big")[:2])
    sock.sendall(len(data).to_bytes(4, "big")[2:] + data)


hello = receive()
assert hello["method"] == "runtime.hello"
offer = hello["params"]
offer["limits"]["summaryBytes"] = 128
if mode == "version":
    offer["version"] = 2
send(hello["id"], result=offer)
serial = 0


def call(method, execution):
    global serial
    serial += 1
    key = f"js-{serial}"
    send(
        key,
        method="host.call",
        params=dict(execution=execution, method=method, params=dict(index=serial)),
    )
    return key


while True:
    run = receive()
    assert run["method"] == "runtime.run"
    key = run["id"]
    params = run["params"]
    execution = params["execution"]
    action = params["args"]
    if action == "parallel":
        first = call("read", execution)
        second = call("read", execution)
        assert [receive()["id"], receive()["id"]] == [second, first]
        for method, token in [
            ("read", "old"),
            ("secret", execution),
            ("other", execution),
        ]:
            call(method, token)
            assert receive()["error"]["data"]["reason"] == "denied"
        for _ in range(2):
            call("write", execution)
        assert [receive()["result"], receive()["result"]] == [6, 7]
    elif action == "bad":
        sock.sendall(b"\xff" * 4)
        time.sleep(5)
    elif action == "invalid":
        sock.sendall(b"\0\0\0\x01{")
    elif action == "hang":
        time.sleep(5)
    elif action in ("drop", "cancel", "pending"):
        call("write", execution)
        if action == "pending":
            time.sleep(0.03)
        if action == "drop":
            time.sleep(0.05)
            sys.exit()
        if action == "cancel":
            cancel = receive()
            assert cancel["method"] == "runtime.cancel"
            assert cancel["params"]["execution"] == execution
            send(cancel["id"], result=dict(accepted=True))
    elif action == "late":
        send("host-2", result="ignored")
    send(key, result=action)
