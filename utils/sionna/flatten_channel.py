import struct
import sys
import time

import numpy as np
import zmq

MAGIC = 0x4F434952
VERSION = 1
HEADER = struct.Struct("<8I2d")


def encode(taps, fs_hz, sequence, snapshot_dt_s=0.0, loop=False):
    taps = np.ascontiguousarray(taps, dtype=np.complex64)
    ns, nrx, ntx, nt = taps.shape
    header = HEADER.pack(MAGIC, VERSION, sequence & 0xFFFFFFFF, ns, ntx, nrx, nt,
                         1 if loop else 0, fs_hz, snapshot_dt_s)
    return header + taps.tobytes()


def flatten(bind="tcp://127.0.0.1:5566", fs_hz=61.44e6, n_tx=1, n_rx=1, repeat=5):
    ctx = zmq.Context.instance()
    sock = ctx.socket(zmq.PUB)
    sock.setsockopt(zmq.LINGER, 1000)
    sock.bind(bind)
    time.sleep(0.6)
    taps = np.zeros((1, n_rx, n_tx, 1), dtype=np.complex64)
    taps[0, :, :, 0] = 1.0 + 0.0j
    for seq in range(repeat):
        sock.send(encode(taps, fs_hz, seq))
        time.sleep(0.15)
    sock.close()
    return True


if __name__ == "__main__":
    bind = sys.argv[1] if len(sys.argv) > 1 else "tcp://127.0.0.1:5566"
    fs = float(sys.argv[2]) if len(sys.argv) > 2 else 61.44e6
    flatten(bind, fs)
    print("unity channel published on", bind)
