#!/usr/bin/env python3
"""Stream a Sionna RT ray-traced channel to a running OCUDU DU."""

import argparse
import os
import struct
import sys
import json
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


_SB = os.environ.get("SIONNA_SCENE_BUILDER", "")
if os.path.isdir(_SB) and _SB not in sys.path:
    sys.path.insert(0, _SB)
try:
    import doppler as dop
except ImportError:
    dop = None
try:
    import linkkpi
except ImportError:
    linkkpi = None


def _spread_text(hz):
    if hz is None:
        return "?"
    if hz <= 0:
        return "0Hz"
    if hz < 1.0:
        return f"{hz * 1000:.0f}mHz"
    if hz < 10.0:
        return f"{hz:.1f}Hz"
    return f"{hz:.0f}Hz"


RAYS_EVERY_S = 0.5

RAYS_TOP_N = 100


def _write_rays(path, payload):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(payload, fh)
    os.replace(tmp, path)


def _doppler_note(d):
    if not d or d.get("keeping_up") is None:
        return ""
    off = d.get("mean_shift_hz")
    note = "  doppler=" + ("?" if off is None else f"{off:+.0f}Hz")
    note += f" spread={_spread_text(d['rms_spread_hz'])}"
    coh = d.get("coherence_time_s")
    note += "  steady" if coh is None else f" coh={coh * 1e3:.0f}ms"
    if not d["keeping_up"]:
        note += f" STALE x{d['staleness']:.0f}"
    return note


def walk(points, steps):
    pts = np.asarray(points, dtype=float).reshape(-1, 3)
    if len(pts) < 2:
        return [pts[0]]
    seg = np.linalg.norm(np.diff(pts, axis=0), axis=1)
    total = float(seg.sum())
    if total <= 0.0:
        return [pts[0]]
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    n = max(2, int(steps))
    out = []
    for i in range(n):
        d = total * i / (n - 1)
        j = min(int(np.searchsorted(cum, d, side="right")) - 1, len(seg) - 1)
        j = max(j, 0)
        t = (d - cum[j]) / seg[j] if seg[j] > 0 else 0.0
        out.append(pts[j] + t * (pts[j + 1] - pts[j]))
    return out


def tx_sites(args):
    flat = list(args.tx_positions or [])
    if flat:
        if len(flat) % 3:
            raise SystemExit("--tx-positions takes 3 numbers per site (x y z)")
        pts = [flat[i:i + 3] for i in range(0, len(flat), 3)]
    else:
        pts = [list(args.tx_position)]
    names = list(args.tx_names or [])
    if names and len(names) != len(pts):
        raise SystemExit(f"--tx-names has {len(names)} names for {len(pts)} sites")
    if not names:
        names = [f"tx{i}" for i in range(len(pts))] if len(pts) > 1 else ["tx"]
    return list(zip(names, pts))


class Tracer:
    def __init__(self, args):
        import sionna.rt as rt
        from sionna.rt import (PathSolver, PlanarArray, Receiver, Transmitter,
                               load_scene)
        self.args = args
        self.scene = load_scene(args.scene if args.scene else rt.scene.munich)
        self.scene.tx_array = PlanarArray(num_rows=1, num_cols=args.num_tx_ant,
                                          pattern="iso", polarization="V")
        self.scene.rx_array = PlanarArray(num_rows=1, num_cols=args.num_rx_ant,
                                          pattern="iso", polarization="V")
        self.sites = tx_sites(args)
        for name, pos in self.sites:
            self.scene.add(Transmitter(name=name, position=[float(v) for v in pos]))
        self.rx = Receiver(name="rx", position=args.rx_start)
        self.scene.add(self.rx)
        self.solver = PathSolver()
        self.anchor_db = None
        self.prev_pos = None
        self.doppler = None
        self.rays_out = getattr(args, "rays_out", None)
        self._rays_at = 0.0
        try:
            self.carrier_hz = float(np.asarray(self.scene.frequency).ravel()[0])
        except Exception:
            self.carrier_hz = 0.0
        self.serving = None
        self.handovers = 0
        self.last: list = []

    @staticmethod
    def _per_tx(arr, nof_tx):
        a = np.asarray(arr)
        if a.ndim < 3 or a.shape[2] != nof_tx:
            return [a]
        return [a[:, :, i] for i in range(nof_tx)]

    def choose(self, gains_db):
        best = int(np.argmax(gains_db))
        if self.serving is None:
            self.serving = best
            return self.serving, False
        if best == self.serving:
            return self.serving, False
        if gains_db[best] - gains_db[self.serving] < self.args.handover_margin_db:
            return self.serving, False
        self.serving = best
        self.handovers += 1
        return self.serving, True

    def _block(self, shape, gain_db):
        shape = np.squeeze(shape)
        block = np.zeros((1, self.args.num_rx_ant, self.args.num_tx_ant,
                          self.args.num_taps), dtype=np.complex64)
        flat = shape.reshape(-1)[:self.args.num_taps] if shape.size else np.zeros(0)
        block[0, 0, 0, :len(flat)] = flat
        drop = self.args.max_drop_db if gain_db <= -200 else \
            min(max(0.0, (self.anchor_db or gain_db) - gain_db), self.args.max_drop_db)
        return block * (10.0 ** (-drop / 20.0)), drop

    def taps_for(self, cell_id):
        return self.last[cell_id]

    def jumped(self):
        self.prev_pos = None

    def _emit_rays(self, paths, a, tau_all, pos, serving):
        if not self.rays_out or linkkpi is None:
            return
        now = time.monotonic()
        if now - self._rays_at < RAYS_EVERY_S:
            return
        self._rays_at = now
        try:
            detail = linkkpi.path_detail(
                np.asarray(paths.interactions), np.asarray(tau_all), np.asarray(a),
                rx=0, tx=int(serving), top_n=RAYS_TOP_N,
                vertices=np.asarray(paths.vertices),
                tx_position=list(self.sites[int(serving)][1]),
                rx_position=[float(v) for v in pos])
            _write_rays(self.rays_out, {
                "t": time.time(),
                "tx": self.sites[int(serving)][0],
                "tx_position": [float(v) for v in self.sites[int(serving)][1]],
                "rx_position": [float(v) for v in pos],
                "paths": int(detail.get("num_paths") or 0),
                "listed": int(detail.get("num_paths_listed") or 0),
                "path_detail": detail.get("paths") or [],
            })
        except Exception as exc:
            print(f"[live] ray geometry off ({type(exc).__name__}: {exc})", flush=True)
            self.rays_out = None

    def _doppler(self, paths, per_tx, serving, vel):
        if dop is None:
            return None
        speed = float(np.linalg.norm(vel))
        try:
            shifts = np.asarray(paths.doppler)[0, serving, :].ravel()
        except Exception:
            return None
        coef = np.asarray(per_tx[serving])
        if coef.size == 0:
            return None
        axes = tuple(i for i in range(coef.ndim) if i != coef.ndim - 2)
        power = np.abs(coef) ** 2
        power = power.sum(axis=axes) if coef.ndim > 1 else power
        n = min(len(shifts), len(np.atleast_1d(power)))
        if n == 0:
            return None
        return dop.summarise(shifts[:n], np.atleast_1d(power)[:n], speed_mps=speed,
                             carrier_hz=self.carrier_hz, interval_s=self.args.interval)

    def trace(self, position):
        pos = [float(position[0]), float(position[1]), float(position[2])]
        vel = ([0.0, 0.0, 0.0] if (self.prev_pos is None or dop is None)
               else dop.velocity_from_step(self.prev_pos, pos, self.args.interval))
        try:
            self.rx.velocity = vel
        except Exception:
            vel = [0.0, 0.0, 0.0]
        self.rx.position = pos
        paths = self.solver(self.scene, max_depth=self.args.max_depth)
        nof_tx = len(self.sites)

        a, tau_all = paths.cir(out_type="numpy")
        per_tx = self._per_tx(a, nof_tx)
        gains = np.array([10.0 * np.log10(np.sum(np.abs(x) ** 2) + 1e-30) for x in per_tx])

        serving, switched = self.choose(gains)
        gain_db = float(gains[serving])
        self.doppler = self._doppler(paths, per_tx, serving, vel)
        self._emit_rays(paths, a, tau_all, pos, serving)
        self.prev_pos = pos
        nof_paths = int((np.abs(per_tx[serving]) > 1e-12).sum()) if per_tx[serving].size else 0

        shape_all = paths.taps(bandwidth=self.args.srate, l_min=0, l_max=self.args.num_taps - 1,
                               sampling_frequency=self.args.srate, normalize=True,
                               normalize_delays=True, out_type="numpy")
        shapes = self._per_tx(shape_all, nof_tx)

        if gain_db > -200:
            self.anchor_db = gain_db if self.anchor_db is None else max(self.anchor_db, gain_db)

        self.last = []
        for i in range(nof_tx):
            g = float(gains[i])
            blk, dr = self._block(shapes[i], g)
            n = int((np.abs(per_tx[i]) > 1e-12).sum()) if per_tx[i].size else 0
            self.last.append((blk, g, n, dr))

        block, _, _, drop = self.last[serving]
        return block, gain_db, nof_paths, drop, serving, switched


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bind", nargs="+", default=["tcp://127.0.0.1:5566"],
                    help="ZeroMQ endpoint the DU subscribes to")
    ap.add_argument("--srate", type=float, default=61.44e6)
    ap.add_argument("--num-taps", type=int, default=16)
    ap.add_argument("--num-tx-ant", type=int, default=1)
    ap.add_argument("--num-rx-ant", type=int, default=1)
    ap.add_argument("--rays-out", default=None,
                    help="write the ray geometry of each solve to this JSON file, for a map "
                         "to follow the receiver as it walks")
    ap.add_argument("--interval", type=float, default=1.0,
                    help="seconds between published updates")
    ap.add_argument("--scene", default="")
    ap.add_argument("--tx-position", type=float, nargs=3, default=[8.5, 21.0, 27.0])
    ap.add_argument("--tx-positions", type=float, nargs="+", default=None,
                    help="3 numbers per transmitter (x y z x y z ...) for a multi-site scene. "
                         "The strongest serves, with hysteresis; --tx-position is the "
                         "single-site form and stays the default.")
    ap.add_argument("--tx-names", nargs="+", default=None,
                    help="labels for the sites, in the order given to --tx-positions")
    ap.add_argument("--handover-margin-db", type=float, default=3.0,
                    help="how far a challenger must beat the serving site before it takes "
                         "over. Without it the serving site flaps wherever two are "
                         "comparable, and each flap is a channel discontinuity.")
    ap.add_argument("--rx-start", type=float, nargs=3, default=[20.0, 40.0, 1.5])
    ap.add_argument("--rx-end", type=float, nargs=3, default=[20.0, 330.0, 1.5])
    ap.add_argument("--steps", type=int, default=24, help="positions along the route")
    ap.add_argument("--route-points", type=float, nargs="+", default=None,
                    metavar="X Y Z",
                    help="flat x y z x y z ... polyline to walk; replaces --rx-start/--rx-end")
    ap.add_argument("--max-depth", type=int, default=5)
    ap.add_argument("--max-drop-db", type=float, default=45.0,
                    help="clamp on the attenuation applied relative to the strongest point")
    ap.add_argument("--loop-route", action="store_true",
                    help="drive the route back and forth rather than restarting from the top")
    ap.add_argument("--laps", type=int, default=0,
                    help="stop moving after this many traversals (0 = keep going). One lap is "
                         "start->end, or start->end->start when --loop-route is set. The publisher "
                         "keeps running afterwards, holding the last position, so the RAN keeps "
                         "its channel instead of losing the link when the walk ends.")
    ap.add_argument("--steer-file", default="",
                    help="a file holding the step index to move to next. Read every "
                         "iteration; when it is absent or unreadable the route is walked "
                         "normally, so a controller that dies leaves the run walking rather "
                         "than stuck.")
    ap.add_argument("--go-file", default="",
                    help="walk only while this path exists. Checked every iteration, so it "
                         "both releases the receiver from its first position and holds it "
                         "again later - which is how a caller that can see the RAN stops the "
                         "walk when no UE is attached to measure it. Publishing continues "
                         "either way, so the cell keeps its channel.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--route", action="store_true", help="drive along the route (default)")
    mode.add_argument("--static", action="store_true", help="one position, republished")
    mode.add_argument("--sweep", action="store_true",
                      help="synthetic attenuation ramp, no ray tracing")
    args = ap.parse_args()

    if not 1 <= args.num_taps <= 64:
        ap.error(f"--num-taps must be in [1, 64] (the DU discards updates above 64); got {args.num_taps}")
    if not 1 <= args.num_tx_ant <= 4 or not 1 <= args.num_rx_ant <= 4:
        ap.error("--num-tx-ant / --num-rx-ant must be in [1, 4] (the DU rejects more)")

    ctx = zmq.Context()
    binds = list(args.bind)
    socks = []
    for addr in binds:
        s_ = ctx.socket(zmq.PUB)
        s_.bind(addr)
        socks.append(s_)
    sock = socks[0]
    if len(socks) == 1:
        print(f"[live] publishing on {binds[0]}", flush=True)
    else:
        print(f"[live] publishing {len(socks)} cells: "
              + ", ".join(f"{a}" for a in binds), flush=True)
    time.sleep(0.5)

    seq = 0
    try:
        if args.sweep:
            print("[live] synthetic attenuation sweep (no ray tracing)", flush=True)
            while True:
                for drop in list(range(0, 51, 5)) + list(range(45, -1, -5)):
                    taps = np.zeros((1, args.num_rx_ant, args.num_tx_ant,
                                     args.num_taps), dtype=np.complex64)
                    taps[0, :, :, 0] = 10.0 ** (-drop / 20.0)
                    for s_ in socks:
                        s_.send(encode(taps, args.srate, seq))
                    print(f"[live] seq={seq:4d}  attenuation={drop:3d} dB", flush=True)
                    seq += 1
                    time.sleep(args.interval)

        tracer = Tracer(args)
        start = np.array(args.rx_start, dtype=float)
        end = np.array(args.rx_end, dtype=float)

        if args.static:
            positions = [start]
        elif args.route_points and len(args.route_points) >= 6:
            positions = walk(args.route_points, args.steps)
            print(f"[live] route: {len(args.route_points) // 3} corners, "
                  f"{len(positions)} positions", flush=True)
        else:
            positions = [start + (i / max(1, args.steps - 1)) * (end - start)
                         for i in range(args.steps)]

        idx, step = 0, 1
        laps_done = 0
        moving = not args.go_file
        if not moving:
            print(f"[live] holding at the first position until {args.go_file} appears", flush=True)
        while True:
            pos = positions[idx]
            t0 = time.time()
            taps, gain_db, nof_paths, drop, serving, switched = tracer.trace(pos)
            trace_ms = (time.time() - t0) * 1e3
            if len(socks) > 1:
                for cell_id, s_ in enumerate(socks):
                    block, _, _, cell_drop = tracer.taps_for(cell_id)
                    s_.send(encode(block, args.srate, seq))
            else:
                sock.send(encode(taps, args.srate, seq))
            site = ""
            if len(tracer.sites) > 1:
                site = f"  site={tracer.sites[serving][0]}"
                if switched:
                    site += f" <- HANDOVER #{tracer.handovers}"
            print(f"[live] t={time.time():.3f}  seq={seq:4d}  pos=({pos[0]:.0f},{pos[1]:.0f})  "
                  f"gain={gain_db:7.1f}dB  applied=-{drop:4.1f}dB  paths={nof_paths:2d}  "
                  f"trace={trace_ms:5.0f}ms{site}{_doppler_note(tracer.doppler)}", flush=True)
            seq += 1

            if args.go_file:
                gate = os.path.exists(args.go_file)
                if gate != moving:
                    moving = gate
                    print("[live] movement %s" % ("released" if gate else "held - nothing is "
                          "attached to measure this walk"), flush=True)

            steered = None
            if args.steer_file:
                try:
                    with open(args.steer_file) as fh:
                        steered = int(fh.read().strip())
                except (OSError, ValueError):
                    steered = None
                if steered is not None:
                    steered = max(0, min(len(positions) - 1, steered))

            done = args.laps > 0 and laps_done >= args.laps
            if steered is not None:
                if steered != idx:
                    step = 1 if steered > idx else -1
                    if abs(steered - idx) > 1:
                        tracer.jumped()
                idx = steered
            elif moving and not done and len(positions) > 1:
                nxt, nstep = idx + step, step
                if nxt >= len(positions):
                    if args.loop_route:
                        nxt, nstep = len(positions) - 2, -1
                    else:
                        nxt = 0
                        laps_done += 1
                        tracer.jumped()
                elif nxt < 0:
                    nxt, nstep = 1, 1
                    laps_done += 1
                if args.laps > 0 and laps_done >= args.laps:
                    print(f"[live] route complete after {laps_done} lap(s) - holding at "
                          f"({positions[idx][0]:.0f},{positions[idx][1]:.0f}), still "
                          f"publishing", flush=True)
                else:
                    idx, step = nxt, nstep
            time.sleep(max(0.0, args.interval - (time.time() - t0)))

    except KeyboardInterrupt:
        print("\n[live] stopped", flush=True)
    finally:
        for s_ in socks:
            s_.close()
        ctx.term()
    return 0


if __name__ == "__main__":
    sys.exit(main())
