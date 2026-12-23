"""Hand an owned loopback socket to an offline fixture without releasing its port."""
import argparse
import asyncio
import os
import socket
import subprocess
import sys
import sysconfig
from contextlib import contextmanager
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def bound_listener():
    with socket.socket() as listener:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", 0))
        yield listener


@contextmanager
def server_process(module, root, listener, *, kill=False):
    command = [sys.executable, "-m", module, "--root", str(root)]
    options = {}
    if os.name == "nt":
        # The venv redirector can outlive or be killed independently of the
        # actual host. Share the socket with the real interpreter's PID.
        command[0] = sys._base_executable
        env = os.environ.copy()
        env.pop("__PYVENV_LAUNCHER__", None)
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT), sysconfig.get_path("purelib"), sysconfig.get_path("platlib")])
        options.update(env=env, stdin=subprocess.PIPE)
    else:
        fd = listener.fileno()
        command.extend(["--listener-fd", str(fd)])
        options["pass_fds"] = (fd,)

    with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **options) as process:
        try:
            if os.name == "nt":
                with process.stdin as stream:
                    stream.write(listener.share(process.pid))
            yield process
        finally:
            if process.poll() is None:
                if kill:
                    process.kill()
                else:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def server_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    if os.name != "nt":
        parser.add_argument("--listener-fd", type=int, required=True)
    return parser.parse_args()


def serve(app, args):
    if os.name == "nt":
        listener = socket.fromshare(sys.stdin.buffer.read())
        # A shared socket can survive a test server restart. Do not associate
        # its handle with a fixture process's I/O completion port.
        loop_factory = asyncio.SelectorEventLoop
    else:
        listener = socket.socket(fileno=args.listener_fd)
        loop_factory = None
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical"))
    with listener, asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(server.serve(sockets=[listener]))
