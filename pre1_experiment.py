#!/usr/bin/env python3
"""Matched channel-omission builds using the measured revision's own reporters."""

import json
import os
from pathlib import Path
import subprocess
import sys

import experiment as common
from parallel_experiment import archive_binary

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "source"
REVISION = "48b7ed265966c1da416f24eff6f9012a66e83258"
LOCK = "9d867305ce5df780910a4ca452c5bc1fde9a458f3df16772905034e3100d4444"
TARGET = "x86_64-unknown-linux-gnu"
TOOLCHAIN = "1.100.1"
NATIVE = {"channel-matrix": "matrix-sdk", "whatsapp-web": "whatsapp-rust"}
LANES = {
    "matrix": {"standard": (), "no-matrix": ("channel-matrix",)},
    "channels": {"standard": (), "no-whatsapp": ("whatsapp-web",),
                 "no-both": ("channel-matrix", "whatsapp-web")},
}
require = common.require
output = common.output
digest = common.digest


def source_guard():
    require(output(["git", "rev-parse", "HEAD"], SOURCE) == REVISION, "source revision drift")
    require(digest(SOURCE / "Cargo.lock") == LOCK, "lockfile drift")
    require(not output(["git", "status", "--porcelain"], SOURCE), "dirty measured source")


def policy_text(lane, full):
    rows = ['schema_version = 1', 'edge_kinds = ["normal", "build"]']
    for name, omitted in LANES[lane].items():
        rows += ["", "[[profiles]]", f'id = "{name}"', 'package = "zeroclaw"']
        if name == "standard":
            rows += ['mode = "selection"', 'selection = "dist"']
        else:
            rows += ['mode = "features"', 'features = ' + json.dumps(sorted(set(full) - set(omitted)))]
    return "\n".join(rows) + "\n"


def check_closure(report, lane, full):
    require(report["context"]["resolved_selections"]["dist"] == full, "distribution generator mismatch")
    profiles = {p["id"]: p for p in report["profiles"]}
    require(set(profiles) == set(LANES[lane]), "wrong closure profile set")
    for name, omitted in LANES[lane].items():
        profile = profiles[name]
        expected = set(full) - set(omitted)
        require(set(profile["resolved_inputs"]["features"]) == expected, "wrong selected features")
        def enabled(package):
            return {f for p in profile["enabled_features"] if p["name"] == package for f in p["features"]}
        packages = {p["name"] for p in profile["package_pairs"]}
        require(expected <= enabled("zeroclaw"), "selected root feature absent")
        require("plugins-wasm-cranelift" in enabled("zeroclaw") and "wasmtime" in packages, "plugin host missing")
        require("embedded-web" not in enabled("zeroclaw") | enabled("zeroclaw-gateway"), "unexpected embedded dashboard")
        for feature, dependency in NATIVE.items():
            present = feature not in omitted
            require((feature in enabled("zeroclaw")) == present, "root channel mismatch: " + feature)
            require((feature in enabled("zeroclaw-channels")) == present, "channel feature mismatch: " + feature)
            require((dependency in packages) == present, "native dependency mismatch: " + dependency)
    return profiles


def run_lane(lane):
    require(lane in LANES, "unknown lane")
    require(sys.platform == "linux" and output(["uname", "-m"]) == "x86_64", "wrong native host")
    require(output(["rustc", "--version"]).startswith(f"rustc {TOOLCHAIN} "), "wrong toolchain")
    source_guard()
    root = HERE / "results" / lane
    root.mkdir(parents=True, exist_ok=False)
    temporary = Path(os.environ["RUNNER_TEMP"])
    os.environ["CARGO_TARGET_DIR"] = str(temporary / "pre1-targets" / "generator")
    os.environ["SOURCE_DATE_EPOCH"] = output(["git", "show", "-s", "--format=%ct", "HEAD"], SOURCE)
    cargo = str(Path(__file__).resolve())
    scripts = SOURCE / "scripts/ci"
    sys.path.insert(0, str(scripts))
    import binary_size_report as binary_reporter
    import dependency_footprint as closure_reporter

    stage = "selection"
    try:
        require(common.shutil.disk_usage(temporary).free >= 20 * common.GIB, "initial free space below 20 GiB")
        full = sorted(closure_reporter.resolve_selection(cargo, "dist", SOURCE, TARGET))
        require(set(NATIVE) | {"plugins-wasm-cranelift"} <= set(full), "distribution no longer has the selected capabilities")
        policy = root / "policy.toml"
        policy.write_text(policy_text(lane, full))
        policy_data, policy_hash = binary_reporter.read_policy(str(policy))
        options = ["--repo-root", str(SOURCE), "--policy", str(policy), "--target", TARGET, "--cargo", cargo]
        stage = "closure"
        subprocess.run([sys.executable, str(scripts / "dependency_footprint.py"), "capture", *options,
                        "--output", str(root / "closure.json")], cwd=SOURCE, check=True)
        closure = json.loads((root / "closure.json").read_text())
        closure_reporter.validate_report(closure, "captured closure", policy_data, policy_hash)
        profiles = check_closure(closure, lane, full)
        builder = {"image_os": os.environ["ImageOS"], "image_version": os.environ["ImageVersion"],
                   "cc": output(["cc", "--version"]), "ld": output(["ld", "--version"]),
                   "source_date_epoch": os.environ["SOURCE_DATE_EPOCH"],
                   "cargo_jobs": os.environ["CARGO_BUILD_JOBS"], "incremental": os.environ["CARGO_INCREMENTAL"],
                   "source_tree": output(["git", "rev-parse", "HEAD^{tree}"], SOURCE)}
        (root / "builder.json").write_text(json.dumps(builder, indent=2) + "\n")
        records = {}
        anchor = None
        targets = temporary / "pre1-targets" / "release"
        for stage in LANES[lane]:
            source_guard()
            require(common.shutil.disk_usage(temporary).free >= 20 * common.GIB, "free space below 20 GiB before build")
            destination = root / stage
            destination.mkdir()
            subprocess.run([sys.executable, str(scripts / "binary_size_report.py"), "measure", *options,
                            "--profile", stage, "--target-dir", str(targets), "--output", str(destination / "binary.json")],
                           cwd=SOURCE, check=True)
            source_guard()
            report = json.loads((destination / "binary.json").read_text())
            binary_reporter.validate_report(report, stage, policy_data, policy_hash)
            measurement, = report["measurements"]
            require(measurement["id"] == stage and measurement["resolved_inputs"] == profiles[stage]["resolved_inputs"],
                    "closure/build input mismatch")
            inputs = report["context"]
            require({k: inputs[k] for k in closure["context"] if k != "resolved_selections"} ==
                    {k: v for k, v in closure["context"].items() if k != "resolved_selections"}, "closure/build source or environment drift")
            require(inputs["git_revision"] == REVISION and inputs["cargo_lock_sha256"] == LOCK and not inputs["git_dirty"], "wrong measured source")
            comparable = ({k: v for k, v in inputs.items() if k != "resolved_selections"}, report["cargo_profile"])
            if anchor is None:
                anchor = comparable
            require(comparable == anchor, "build controls changed")
            binary = targets / measurement["path"]
            require(binary.stat().st_size == measurement["bytes"] and digest(binary) == measurement["sha256"], "artifact identity mismatch")
            archive_binary(binary, destination)
            records[stage] = {"bytes": measurement["bytes"], "sha256": measurement["sha256"],
                              "package_pairs": profiles[stage]["counts"]["package_pairs"]}
        source_guard()
        baseline = records["standard"]["bytes"]
        result = {"source": REVISION, "target": TARGET, "lane": lane, "arms": records,
                  "savings_bytes": {name: baseline - item["bytes"] for name, item in records.items() if name != "standard"},
                  "comparison": "intentional capability cost, same runner; not release acceptance"}
        (root / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as handle:
            handle.write("## Native-channel omission experiment\n\n| Profile | Binary bytes | Saving vs this runner |\n| --- | ---: | ---: |\n")
            for name, item in records.items():
                handle.write(f"| {name} | {item['bytes']} | {baseline - item['bytes']} |\n")
        print(json.dumps(result), flush=True)
    except Exception as error:
        (root / "failure.json").write_text(json.dumps({"stage": stage, "error": str(error)}, indent=2) + "\n")
        raise


if __name__ == "__main__":
    if sys.argv[1] == "lane":
        run_lane(sys.argv[2])
    else:
        sys.exit(common.cargo(sys.argv[1:]))
