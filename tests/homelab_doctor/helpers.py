"""Shared helpers. Every value here is invented: this repo is public."""
import contextlib
import hashlib
import http.server
import importlib.util
import io
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "homelab-doctor.py"
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)


def _load():
    spec = importlib.util.spec_from_file_location("homelab_doctor", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


doctor = sys.modules.get("homelab_doctor") or _load()


def ago(**kw) -> str:
    return (NOW - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = doctor.main(argv)
    return code, out.getvalue(), err.getvalue()


class TlsServer:
    """A local HTTPS server with its own throwaway certificate."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        cert, key = f"{self.tmp.name}/cert.pem", f"{self.tmp.name}/key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
             "-keyout", key, "-out", cert, "-subj", "/CN=127.0.0.1",
             "-addext", "subjectAltName=IP:127.0.0.1",
             "-addext", "keyUsage=critical,digitalSignature,keyCertSign"],
            check=True, capture_output=True,
        )
        self.pem = Path(cert).read_text()
        self.fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(self.pem)).hexdigest()
        self.requests = []  # (path, Authorization header)
        self.status, self.body, self.delay, self.date = 200, "{}", 0, None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append((self.path, self.headers.get("Authorization")))
                time.sleep(outer.delay)
                with contextlib.suppress(OSError):
                    self.send_response_only(outer.status)
                    if outer.date:
                        self.send_header("Date", outer.date)
                    self.end_headers()
                    self.wfile.write(outer.body.encode())

            def log_message(self, *args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, *args):
                pass  # rejected handshakes are expected here

        self.httpd = Server(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()


class FakeKube:
    """Stands in for the network only: same surface as doctor.KubeClient."""

    def __init__(self, items=None, prom=None, ready=None, server_now=NOW):
        self._items, self._prom, self._ready = items or {}, prom or {}, ready
        self.server_now = server_now

    @staticmethod
    def _answer(table, key):
        for fragment, value in table.items():
            if fragment in key:
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError(f"unexpected request: {key}")

    def ready(self):
        if self._ready:
            raise self._ready

    def items(self, path):
        return self._answer(self._items, path)

    def prom(self, query):
        return self._answer(self._prom, query)


def context(kube=None, proxmox=None, now=NOW, proxmox_cfg=None, **cfg):
    cfg |= {"proxmox": proxmox_cfg} if proxmox_cfg else {}
    base = {"network": {"targets": ["192.0.2.1:80"]}, "agents": [], "webs": {}}
    return doctor.Context(cfg=base | cfg, kube=kube or FakeKube(), proxmox=proxmox, now=now)


def statuses(results):
    return [(r.id, r.status) for r in results]
