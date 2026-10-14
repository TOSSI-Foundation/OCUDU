#!/usr/bin/env python3
"""Train the Wiener filter-bank CSI (effective-CQI) predictor on captured dataset CSVs.

Exact paper math (Eqs. 6-14): one linear FIR filter per output horizon, coefficients solved by the
Wiener-Hopf normal equations a = R^{-1} r over the standardized effective_cqi series. Exports a
compiled-in C++ seed header (--inc-out) and/or a hot-reloadable .model blob (--model-out), both
consumed by lib/scheduler/support/csi_ml_predictor.h.

Predicts one-step-ahead at the report cadence by default (t_out = 1) — the only horizon OCUDU-RAN
can supply ground truth for; see ml/csi_ml_config.py for why.

Usage:
    python3 ml/training/train_export_csi_wiener.py ml/datasets/csi_ml_dataset_*.csv \
        --inc-out lib/scheduler/support/csi_ml_wiener_model.inc \
        --model-out ml/models/csi_wiener_seed.model
"""

import argparse
import csv
import glob
import json
import os
import sys
from collections import defaultdict

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from csi_ml_config import REQUIRED_COLUMNS, TARGET_COLUMN, WINDOW_SIZE, is_usable_effective_cqi


def load_series(path):
    """Load one CSV into {(rnti, ue_index): [effective_cqi, ...]} in row (arrival) order.

    Row order — not sorted slot — is authoritative because slot_point.system_slot() wraps; the
    logger appends in real time order. Only effective_cqi > 0 samples are kept, matching the C++
    windower (ue_cell.cpp pushes only when effective > 0).
    """
    per_ue = defaultdict(list)
    with open(path, newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            sys.exit(f"{path}: missing required column(s) {missing} — re-capture with the rebuilt DU.")
        skipped = 0
        for row in reader:
            if any(row.get(c) in (None, "") for c in REQUIRED_COLUMNS):
                skipped += 1
                continue
            if not is_usable_effective_cqi(row[TARGET_COLUMN]):
                continue
            per_ue[(row["rnti"], row["ue_index"])].append(float(row[TARGET_COLUMN]))
    if skipped:
        print(f"  {path}: skipped {skipped} truncated/malformed row(s)", file=sys.stderr)
    return per_ue


def build_windows(series, window_size, t_out):
    """Sliding windows (oldest-first) and per-horizon targets, never spanning a UE/file boundary.

    X[i]      = series[i : i+P]                      (oldest-first, matches the C++ window order)
    Y[i, h-1] = series[i + P + h - 1]  for h in 1..t_out   (h reports ahead)
    """
    n = len(series)
    last = n - window_size - t_out + 1
    if last <= 0:
        return np.empty((0, window_size)), np.empty((0, t_out))
    x = np.array([series[i : i + window_size] for i in range(last)], dtype=np.float64)
    y = np.array(
        [[series[i + window_size + h] for h in range(t_out)] for i in range(last)], dtype=np.float64
    )
    return x, y


def build_dataset(sessions, window_size, t_out):
    xs, ys, flat = [], [], []
    for per_ue in sessions:
        for _key, series in per_ue.items():
            flat.extend(series)
            x, y = build_windows(series, window_size, t_out)
            if len(y):
                xs.append(x)
                ys.append(y)
    if not xs:
        return np.empty((0, window_size)), np.empty((0, t_out)), np.array(flat)
    return np.concatenate(xs, axis=0), np.concatenate(ys, axis=0), np.array(flat)


def time_split(x, y, test_frac):
    """Chronological (non-shuffled) split — the data is a time series."""
    cut = int(len(y) * (1.0 - test_frac))
    return x[:cut], y[:cut], x[cut:], y[cut:]


def solve_wiener(xs_std, ys_std):
    """Per-horizon Wiener-Hopf least-squares. Returns coef [t_out, P]; no intercept (paper form)."""
    t_out = ys_std.shape[1]
    p = xs_std.shape[1]
    coef = np.zeros((t_out, p), dtype=np.float64)
    for h in range(t_out):
        # Least squares == Wiener-Hopf a = R^{-1} r on standardized (zero-mean) data.
        sol, *_ = np.linalg.lstsq(xs_std, ys_std[:, h], rcond=None)
        coef[h] = sol
    return coef


def _nearest_rank(sorted_errors, num, den):
    n = len(sorted_errors)
    if n == 0:
        return float("nan")
    rank = max(1, min(n, round(num * (n + 1) / den)))
    return float(sorted_errors[rank - 1])


def evaluate(y_true, y_pred, mu, sigma):
    """Report both de-standardized CQI-unit errors and the paper's standardized MSE-in-dB (Eq. 3)."""
    errors = np.abs(y_true - y_pred)
    se = sorted(errors)
    mae = float(np.mean(errors)) if len(errors) else float("nan")
    mse_cqi = float(np.mean((y_true - y_pred) ** 2)) if len(errors) else float("nan")
    # Standardized MSE in dB, the paper's convention.
    resid_std = (y_true - y_pred) / sigma if sigma else (y_true - y_pred)
    mse_std = float(np.mean(resid_std ** 2)) if len(errors) else float("nan")
    mse_db = 10.0 * np.log10(mse_std) if mse_std > 0 else float("-inf")
    return {
        "n": len(errors),
        "mae_cqi": mae,
        "mse_cqi": mse_cqi,
        "mse_db": mse_db,
        "median": _nearest_rank(se, 1, 2),
        "p75": _nearest_rank(se, 3, 4),
        "p95": _nearest_rank(se, 19, 20),
    }


def _fmt_arr(name, arr):
    return f"inline constexpr double {name}[{len(arr)}] = {{{','.join(repr(float(x)) for x in arr)}}};"


def export_inc(coef, mu, sigma, p, t_out, out_path):
    coef_flat = coef.reshape(-1).tolist()
    intercept = [0.0] * t_out
    lines = [
        "// AUTO-GENERATED by ml/training/train_export_csi_wiener.py — do not edit by hand.",
        "",
        "#pragma once",
        "namespace ocudu {",
        "namespace csi_ml {",
        "",
        f"inline constexpr unsigned WIENER_SEED_P     = {int(p)};",
        f"inline constexpr unsigned WIENER_SEED_T_OUT = {int(t_out)};",
        f"inline constexpr double   WIENER_SEED_MU    = {float(mu)!r};",
        f"inline constexpr double   WIENER_SEED_SIGMA = {float(sigma)!r};",
        "",
        _fmt_arr("WIENER_SEED_COEF", coef_flat),
        _fmt_arr("WIENER_SEED_INTERCEPT", intercept),
        "",
        "} // namespace csi_ml",
        "} // namespace ocudu",
    ]
    with open(out_path, "w") as fh:
        fh.write("\n".join(lines) + "\n")


def export_model_file(coef, mu, sigma, p, t_out, path, meta):
    blob = {
        "format": "ocudu_csi_wiener",
        "version": 1,
        "p": int(p),
        "t_out": int(t_out),
        "mu": float(mu),
        "sigma": float(sigma),
        "coef": coef.reshape(-1).tolist(),
        "intercept": [0.0] * t_out,
        "meta": meta,
    }
    with open(path, "w") as fh:
        json.dump(blob, fh)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv", nargs="*", help="dataset CSV(s); default: ml/datasets/csi_ml_dataset_*.csv")
    ap.add_argument("--window-size", type=int, default=WINDOW_SIZE, help=f"input window P (default: {WINDOW_SIZE})")
    ap.add_argument("--t-out", type=int, default=1, help="output horizons in reports ahead (default: 1)")
    ap.add_argument("--test-frac", type=float, default=0.3, help="chronological test split fraction (default 0.3)")
    ap.add_argument("--inc-out", default=None, help="path to write the compiled-in C++ seed header")
    ap.add_argument("--model-out", default=None, help="path to write the runtime override .model (JSON)")
    ap.add_argument("--min-samples", type=int, default=200, help="minimum windowed samples required to train")
    args = ap.parse_args()

    paths = args.csv or sorted(glob.glob("ml/datasets/csi_ml_dataset_*.csv"))
    if not paths:
        sys.exit("no dataset CSVs found (pass paths explicitly, or check ml/datasets/csi_ml_dataset_*.csv)")

    sessions = [load_series(p) for p in paths]
    x, y, flat = build_dataset(sessions, args.window_size, args.t_out)
    n_ue = sum(len(s) for s in sessions)
    print(f"files={len(paths)} ues={n_ue} windowed_samples={len(y)} window_size={args.window_size} t_out={args.t_out}")
    if len(y) < args.min_samples:
        sys.exit(f"not enough windowed samples: {len(y)} < --min-samples={args.min_samples}")

    # Global standardization (seed-baked mu/sigma), per plan §13.
    mu = float(np.mean(flat))
    sigma = float(np.std(flat))
    if sigma == 0.0:
        sigma = 1.0
    print(f"standardization: mu={mu:.4f} sigma={sigma:.4f} (effective_cqi units)")

    xtr, ytr, xte, yte = time_split(x, y, args.test_frac)
    if len(yte) == 0:
        sys.exit("test split is empty — increase samples or lower --test-frac")

    xtr_s = (xtr - mu) / sigma
    ytr_s = (ytr - mu) / sigma
    coef = solve_wiener(xtr_s, ytr_s)

    # Held-out evaluation on horizon 1 (de-standardized), plus the ZOH baseline (hold last value).
    xte_s = (xte - mu) / sigma
    ypred_h1 = (xte_s @ coef[0]) * sigma + mu
    ytrue_h1 = yte[:, 0]
    zoh_h1 = xte[:, -1]  # last observed value
    m_ml = evaluate(ytrue_h1, ypred_h1, mu, sigma)
    m_zoh = evaluate(ytrue_h1, zoh_h1, mu, sigma)
    print("\nHeld-out one-step-ahead (chronological split):")
    print(f"  Wiener : MAE={m_ml['mae_cqi']:.3f} CQI  MSE={m_ml['mse_cqi']:.3f}  MSE={m_ml['mse_db']:.2f} dB  "
          f"median={m_ml['median']:.3f} p95={m_ml['p95']:.3f}  (n={m_ml['n']})")
    print(f"  ZOH    : MAE={m_zoh['mae_cqi']:.3f} CQI  MSE={m_zoh['mse_cqi']:.3f}  MSE={m_zoh['mse_db']:.2f} dB  "
          f"median={m_zoh['median']:.3f} p95={m_zoh['p95']:.3f}")
    better = "Wiener beats ZOH" if m_ml["mae_cqi"] < m_zoh["mae_cqi"] else "ZOH >= Wiener (no predictive gain)"
    print(f"  => {better}")

    if args.inc_out or args.model_out:
        # Refit on all data for the exported model; the split above is for reported metrics only.
        xs_all = (x - mu) / sigma
        ys_all = (y - mu) / sigma
        coef_all = solve_wiener(xs_all, ys_all)
        meta = {
            "sources": [os.path.basename(p) for p in paths],
            "windowed_samples": len(y),
            "held_out_mae_cqi": m_ml["mae_cqi"],
            "held_out_mse_db": m_ml["mse_db"],
            "zoh_mae_cqi": m_zoh["mae_cqi"],
        }
        if args.inc_out:
            if args.inc_out.endswith(".model") or args.inc_out.endswith(".json"):
                sys.exit(f"refusing to write a generated C++ header to a data path: {args.inc_out}")
            export_inc(coef_all, mu, sigma, args.window_size, args.t_out, args.inc_out)
            print(f"\nsaved compiled-in seed header -> {args.inc_out}")
        if args.model_out:
            os.makedirs(os.path.dirname(args.model_out) or ".", exist_ok=True)
            export_model_file(coef_all, mu, sigma, args.window_size, args.t_out, args.model_out, meta)
            print(f"saved runtime override model -> {args.model_out}")


if __name__ == "__main__":
    main()
