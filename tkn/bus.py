"""Katman 3: Pi ici ZeroMQ XSUB/XPUB olay yolu (tkn-bus)."""
import json
import os
import threading

import zmq

VALID_SOURCES = ("gemini_canli", "yedek_veri", "pixhawk")


def ensure_ipc_dir(endpoint: str) -> None:
    if endpoint.startswith("ipc://"):
        path = endpoint[len("ipc://") :]
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass


def encode_bus_frame(topic: str, envelope: dict) -> bytes:
    """Tek cerceveli '<konu> <UTF-8 JSON>' bicimi (Bolum 7)."""
    body = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)
    return f"{topic} {body}".encode("utf-8")


def decode_bus_frame(raw: bytes) -> tuple[str, dict]:
    text = raw.decode("utf-8")
    topic, body = text.split(" ", 1)
    return topic, json.loads(body)


def make_pub(ctx: zmq.Context, xsub_ep: str, hwm: int = 100) -> zmq.Socket:
    sock = ctx.socket(zmq.PUB)
    sock.setsockopt(zmq.SNDHWM, hwm)
    sock.setsockopt(zmq.LINGER, 200)
    sock.connect(xsub_ep)
    return sock


def make_sub(
    ctx: zmq.Context,
    xpub_ep: str,
    topic: str,
    *,
    conflate: bool = False,
    hwm: int = 100,
) -> zmq.Socket:
    sock = ctx.socket(zmq.SUB)
    # ZMQ_CONFLATE, setsockopt sirasinda SUBSCRIBE'dan ONCE ayarlanmalidir.
    if conflate:
        sock.setsockopt(zmq.CONFLATE, 1)
    else:
        sock.setsockopt(zmq.RCVHWM, hwm)
    sock.setsockopt(zmq.LINGER, 200)
    sock.setsockopt(zmq.SUBSCRIBE, topic.encode("utf-8"))
    sock.connect(xpub_ep)
    return sock


class TknBusProxy:
    """XSUB/XPUB olay yolu vekili (tkn-bus)."""

    def __init__(self, xsub_ep: str, xpub_ep: str, hwm: int = 100):
        self.xsub_ep = xsub_ep
        self.xpub_ep = xpub_ep
        self.hwm = hwm
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._err: BaseException | None = None

    def start(self) -> None:
        ensure_ipc_dir(self.xsub_ep)
        ensure_ipc_dir(self.xpub_ep)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        if self._err is not None:
            raise RuntimeError(f"tkn-bus baslatilamadi: {self._err}") from self._err

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        ctx = zmq.Context()
        xsub = ctx.socket(zmq.XSUB)
        xpub = ctx.socket(zmq.XPUB)
        xsub.setsockopt(zmq.RCVHWM, self.hwm)
        xpub.setsockopt(zmq.SNDHWM, self.hwm)
        xsub.setsockopt(zmq.LINGER, 200)
        xpub.setsockopt(zmq.LINGER, 200)
        try:
            xsub.bind(self.xsub_ep)
            xpub.bind(self.xpub_ep)
            self._ready.set()
            poller = zmq.Poller()
            poller.register(xsub, zmq.POLLIN)
            poller.register(xpub, zmq.POLLIN)
            while not self._stop.is_set():
                events = dict(poller.poll(timeout=50))
                if xsub in events:
                    msg = xsub.recv_multipart()
                    xpub.send_multipart(msg)
                if xpub in events:
                    sub = xpub.recv_multipart()
                    xsub.send_multipart(sub)
        except BaseException as e:
            self._err = e
            self._ready.set()
        finally:
            xsub.close(linger=0)
            xpub.close(linger=0)
            ctx.term()
