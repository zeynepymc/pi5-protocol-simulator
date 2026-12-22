"""tkn-ctl: field/test profilinde TX kapisini arm/disarm/unlock/status ile kontrol eder."""
from __future__ import annotations

import argparse
import sys

import zmq

from .config import load_config


def send_ctl(endpoint: str, cmd: str, timeout_ms: int = 2000) -> str:
    ctx = zmq.Context()
    sock = ctx.socket(zmq.REQ)
    sock.setsockopt(zmq.LINGER, 200)
    sock.setsockopt(zmq.RCVTIMEO, timeout_ms)
    sock.setsockopt(zmq.SNDTIMEO, timeout_ms)
    try:
        sock.connect(endpoint)
        sock.send_string(cmd)
        return sock.recv_string()
    finally:
        sock.close(linger=0)
        ctx.term()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="TKN-Link v1.3 TX kapi kontrolu (tkn-ctl)")
    ap.add_argument("cmd", choices=["arm", "disarm", "unlock", "status"])
    ap.add_argument("--config", default="config.toml")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    try:
        resp = send_ctl(cfg.bus.ctl_endpoint, args.cmd)
        print(resp)
        return 0
    except zmq.ZMQError as e:
        print(f"tkn-ctl hata ({cfg.bus.ctl_endpoint}): {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
