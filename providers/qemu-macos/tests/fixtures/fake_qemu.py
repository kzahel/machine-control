#!/usr/bin/env python3
"""A stand-in for qemu-system-aarch64, qemu-img and swtpm, chosen by name.

It speaks just enough QMP and guest-agent protocol to exercise the provider's
real process, lock and socket handling. It keeps the inherited run lock open
for its lifetime exactly as QEMU does.
"""

import base64
import json
import os
from pathlib import Path
import re
import signal
import socket
import sys
import threading
import time


MODE = os.environ.get("FAKE_QEMU_MODE", "")
FILES = {}
INPUT = []


def option(name, contains=""):
    for index, value in enumerate(sys.argv):
        if value == name and contains in sys.argv[index + 1]:
            return sys.argv[index + 1]
    return ""


def listen(path):
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(4)
    return server


def qmp_client(stream):
    def reply(value):
        stream.sendall(json.dumps(value).encode() + b"\r\n")

    reply({"QMP": {"version": {}, "capabilities": []}})
    for line in stream.makefile("rb"):
        request = json.loads(line)
        name, arguments = request["execute"], request.get("arguments", {})
        if name == "query-uuid":
            identifier = option("-uuid")
            if MODE == "wrong-uuid":
                identifier = "99999999-9999-4999-8999-999999999999"
            reply({"return": {"UUID": identifier}})
        elif name == "query-status":
            reply({"event": "NOISE", "data": {}})
            reply({"return": {"status": "running", "running": True}})
        elif name == "system_powerdown":
            reply({"return": {}})
            if MODE != "ignore-power":
                os._exit(0)
        elif name == "quit":
            if MODE != "ignore-quit":
                reply({"return": {}})
                os._exit(0)
        elif name == "screendump":
            Path(arguments["filename"]).write_bytes(
                b"P6\n2 2\n255\n" + bytes(range(12)))
            reply({"return": {}})
        elif name == "input-send-event":
            INPUT.append(arguments["events"])
            Path(os.environ["FAKE_QEMU_INPUT"]).write_text(json.dumps(INPUT))
            reply({"return": {}})
        elif name == "qmp_capabilities":
            reply({"return": {}})
        else:
            reply({"error": {"class": "CommandNotFound", "desc": name}})


def agent_command(name, arguments):
    if name == "guest-ping":
        return {}
    if name == "guest-exec":
        FILES["exec"] = [arguments["path"], *arguments["arg"]]
        FILES["polls"] = 0
        return {"pid": 42}
    if name == "guest-exec-status":
        FILES["polls"] += 1
        if FILES["polls"] < 3:
            return {"exited": False}
        words = " ".join(FILES["exec"]).encode()
        return {"exited": True, "exitcode": 7 if "fail" in FILES["exec"] else 0,
                "out-data": base64.b64encode(words).decode(),
                "err-data": base64.b64encode(b"warning").decode()}
    if name == "guest-file-open":
        if "w" in arguments["mode"]:
            FILES[arguments["path"]] = b""
        FILES["open"], FILES["offset"] = arguments["path"], 0
        return 1000
    if name == "guest-file-write":
        data = base64.b64decode(arguments["buf-b64"])
        FILES[FILES["open"]] += data
        return {"count": len(data), "eof": False}
    if name == "guest-file-read":
        data = FILES[FILES["open"]][FILES["offset"]:][:arguments["count"]]
        FILES["offset"] += len(data)
        return {"count": len(data), "buf-b64": base64.b64encode(data).decode(),
                "eof": FILES["offset"] >= len(FILES[FILES["open"]])}
    if name == "guest-file-close":
        return {}
    return None


def qga_client(stream):
    # A reply left over from an abandoned caller, cut off mid-message.
    stream.sendall(b'{"return": {"stale": true}}\n{"return": {"half')
    buffer = b""
    while chunk := stream.recv(65536):
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            request = json.loads(line.lstrip(b"\xff"))
            name, arguments = request["execute"], request.get("arguments", {})
            if name == "guest-sync-delimited":
                stream.sendall(b"\xff" + json.dumps(
                    {"return": arguments["id"]}).encode() + b"\n")
            elif name == "guest-shutdown":
                if MODE == "agent-refuses-shutdown":
                    stream.sendall(b'{"error": {"desc": "no"}}\n')
                else:
                    os._exit(0)
            else:
                result = agent_command(name, arguments)
                stream.sendall(json.dumps(
                    {"error": {"desc": name}} if result is None else {"return": result}
                ).encode() + b"\n")


def serve(server, handler):
    while True:
        stream, _ = server.accept()
        try:
            handler(stream)
        except (OSError, ValueError):
            pass
        stream.close()


def ssh_client(stream):
    if MODE != "no-sshd":
        stream.sendall(b"SSH-2.0-fixture\r\n")


def image_info(path):
    """The fields real qemu-img prints; a fixture image names what it needs."""
    content = path.read_bytes()
    info = {"format": "qcow2" if content.startswith(b"QFI\xfb") else "raw",
            "format-specific": {"type": "qcow2", "data": {"compat": "1.1"}}}
    if b"backing=" in content:
        info["backing-filename"] = content.split(b"backing=")[1].decode()
    if b"data-file=" in content:
        info["format-specific"]["data"]["data-file"] = (
            content.split(b"data-file=")[1].decode())
    return info


def main():
    program = Path(sys.argv[0]).name
    if program == "qemu-img":
        if sys.argv[1] == "info":
            print(json.dumps(image_info(Path(sys.argv[-1]))))
            return
        assert sys.argv[1] == "create"
        Path(sys.argv[-1]).write_bytes(b"QFI\xfbfixture")
        return
    if program == "swtpm":
        listen(option("--ctrl").split("path=")[1])
        time.sleep(120)
        return
    if "help" in sys.argv:
        print("Accelerators supported in QEMU binary:\nhvf\ntcg")
        return
    marker = os.environ.get("FAKE_QEMU_PORT_BUSY_ONCE")
    if marker and not Path(marker).exists():
        Path(marker).touch()
        sys.exit("qemu: Could not set up host forwarding rule 'tcp::1-:22'")
    if MODE == "crash":
        sys.exit("qemu: fixture failure")
    if MODE in {"ignore-quit"}:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    port = int(re.search(r"127\.0\.0\.1:(\d+)-:22", option("-netdev"))[1])
    ssh = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ssh.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ssh.bind(("127.0.0.1", port))
    ssh.listen(4)
    threads = [(ssh, ssh_client)]
    if MODE != "no-agent":
        path = re.search(r"path=(.*)", option("-chardev", "qga0"))[1]
        threads.append((listen(path), qga_client))
    path = re.match(r"unix:(.*),server=on", option("-qmp"))[1]
    threads.append((listen(path), qmp_client))
    for server, handler in threads:
        threading.Thread(target=serve, args=(server, handler), daemon=True).start()
    time.sleep(120)  # A leaked fixture must not outlive its test run by much.


if __name__ == "__main__":
    main()
