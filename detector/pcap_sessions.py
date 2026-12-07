"""Train on a healthy packet capture and test on a separate healthy session."""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

import dpkt
import joblib

from .ics_flow import assessment_rows, fingerprint, fit_healthy_profile, load_model, save_json, scores
from .pcap_features import FEATURES, Capture, read_capture
from .prepare_windows import write_csv


ASSESSMENT_FIELDS = ("window_start_unix_s", "window_end_unix_s", "score", "threshold", "alert", *FEATURES)


def capture_metadata(path: Path, capture: Capture) -> dict:
    return {"file": path.name, "sha256": fingerprint(path), "start_unix_s": capture.start,
            "end_unix_s": capture.end, "packet_count": capture.packets,
            "out_of_order_packets": capture.out_of_order_packets, "complete_windows": len(capture.windows),
            "tcp_port_502_pairs": len(capture.modbus_pair_packets),
            "tcp_port_502_packets": capture.modbus_pair_packets.total()}


def train_and_evaluate(training_path: Path, test_path: Path, output: Path, seed: int) -> dict:
    if output.exists():
        raise ValueError(f"Choose a new report directory: {output}")
    training = read_capture(training_path)
    test = read_capture(test_path)
    if training.end >= test.start:
        raise ValueError("The complete test recording must start after the training recording ends.")

    boundary = len(training.windows) * 2 // 3
    fit, calibration = training.windows[:boundary], training.windows[boundary:]
    if not fit or not calibration:
        raise ValueError("The training recording needs separate complete fitting and calibration windows.")
    estimator, manifest = fit_healthy_profile(fit, calibration, seed, features=FEATURES)
    manifest.update({"input": "saved Ethernet packet capture", "training": capture_metadata(training_path, training),
                     "split_rule": "Fit on the first two thirds of complete training windows, calibrate on the rest."})

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".pcap-evaluation-", dir=output.parent) as temp:
        staged = Path(temp) / "results"
        model_dir = staged / "model"
        model_dir.mkdir(parents=True)
        joblib.dump(estimator, model_dir / "model.joblib", compress=3)
        save_json(model_dir / "model.json", manifest)
        saved, model = load_model(model_dir, features=FEATURES)
        threshold = saved["threshold"]
        values = scores(model, test.windows)
        flags = values > threshold
        episodes = sum(1 for index, flag in enumerate(flags) if flag and (index == 0 or not flags[index - 1]))
        seconds = test.windows[-1].end - test.windows[0].start
        report = {
            "source_recording_for_fit_and_calibration": manifest["training"],
            "reserved_test_recording": capture_metadata(test_path, test),
            "shared_tcp_port_502_pairs": len(training.modbus_pair_packets.keys() & test.modbus_pair_packets.keys()),
            "fit_window_count": len(fit), "calibration_window_count": len(calibration),
            "calibration_alert_count": manifest["calibration_alert_count"],
            "threshold": threshold, "held_out_healthy_seconds": seconds,
            "held_out_healthy_windows": len(test.windows), "flagged_healthy_windows": int(flags.sum()),
            "flagged_healthy_fraction": float(flags.mean()), "false_alert_episodes": episodes,
            "false_alert_episodes_per_hour": episodes * 3600 / seconds,
            "scope": "The complete second capture is held out. Both recordings are designated healthy by their publisher. "
                     "This comparison measures healthy-session transfer and false alarms only.",
        }
        write_csv(staged / "test-windows.csv", ASSESSMENT_FIELDS, assessment_rows(test.windows, values, threshold))
        save_json(staged / "report.json", report)
        staged.rename(output)
    return report


def scan(capture_path: Path, model_dir: Path, output: Path) -> None:
    if output.exists():
        raise ValueError(f"Choose a new score file: {output}")
    capture = read_capture(capture_path)
    manifest, model = load_model(model_dir, features=FEATURES)
    values = scores(model, capture.windows)
    threshold = manifest["threshold"]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".pcap-scan-", dir=output.parent) as temp:
        staged = Path(temp) / "scores.csv"
        write_csv(staged, ASSESSMENT_FIELDS, assessment_rows(capture.windows, values, threshold))
        staged.rename(output)
    print(f"Scored {len(capture.windows)} windows and flagged {int((values > threshold).sum())}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    training = commands.add_parser("benchmark", help="fit on a healthy capture and score a separate healthy session")
    training.add_argument("--training", type=Path, required=True)
    training.add_argument("--healthy-test", type=Path, required=True)
    training.add_argument("--seed", type=int, default=42)
    scoring = commands.add_parser("scan", help="score a saved capture using a trusted fitted model")
    scoring.add_argument("--capture", type=Path, required=True)
    scoring.add_argument("--model", type=Path, required=True)
    for action in (training, scoring):
        action.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "benchmark":
            report = train_and_evaluate(args.training, args.healthy_test, args.output, args.seed)
            print(f"Held-out capture: {report['flagged_healthy_windows']}/{report['held_out_healthy_windows']} "
                  f"healthy windows flagged across {report['false_alert_episodes']} episodes.")
        else:
            scan(args.capture, args.model, args.output)
    except (ValueError, KeyError, OSError, dpkt.UnpackError) as error:
        parser.exit(1, f"Could not {args.command} the packet capture: {error}\n")


if __name__ == "__main__":
    main()
