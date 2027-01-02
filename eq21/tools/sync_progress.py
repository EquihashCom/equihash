#!/usr/bin/env python3
"""Read-only VPS observations. Completion of a transfer never qualifies a mining job."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile

ARCHIVE = 25_951_819_480
OUTPUTS = 165_734_792
WINDOW = 3600

# Explicit public metrics only. No RPC credential, wallet or miner access.
REMOTE = r'''
from pathlib import Path
import json, re, subprocess, time
def run(*args):
    return subprocess.check_output(args, text=True, timeout=15)
def size(path):
    try: return path.stat().st_size
    except FileNotFoundError: return 0
base = Path("/srv/eq21zt")
archive = base / "bootstrap/zebrad-state-testnet-v30-20261230.tar.zst"
partial = Path(str(archive) + ".partial")
services = ["bitcoind", "eq21-activate-btc", "eq21-fetch-ztest", "eq21-stage-ztest",
            "eq21-snapshot-check", "eq21-probe", "eq21-hardware-broker", "eq21-hardware",
            "eq21-ztest", "eq21-ztest-recover", "eq21-wolf-build"]
states = {}
for block in run("systemctl","show","-p","Id,ActiveState,SubState,ExecMainStatus",*services).strip().split("\n\n"):
    fields = dict(line.split("=",1) for line in block.splitlines() if "=" in line)
    unit = fields["Id"].removesuffix(".service")
    states[unit] = [fields["ActiveState"], fields["SubState"], int(fields["ExecMainStatus"])]
if set(states) != set(services): raise ValueError("missing service state")
logs = run("journalctl","-u","bitcoind","-n","80","--no-pager","-o","cat")
coins = re.findall(r"\[snapshot\] (\d+) coins loaded",logs)
phases = [line for line in logs.splitlines() if "[snapshot]" in line]
verifying = bool(phases and "hash" in phases[-1].lower() and "coins loaded" not in phases[-1])
def position(program, path):
    # The two wrapper scripts have a single reader of this exact archive.
    # Only inspect the matching descriptor's byte offset.
    pids = subprocess.run(["pgrep","-x",program],capture_output=True,text=True,timeout=5)
    for pid in pids.stdout.split():
        try:
            for fd in Path("/proc",pid,"fd").iterdir():
                if fd.readlink() == path:
                    return int(Path("/proc",pid,"fdinfo",fd.name).read_text().splitlines()[0].split()[1])
        except (OSError,IndexError,ValueError):
            continue
    return None
sha_read = position("sha256sum",partial) if size(partial)==25951819480 else None
inflated = (base/"verified-ztest/state/v30/testnet/CURRENT").is_file()
zstd_read = position("zstd",archive) if archive.is_file() and not inflated else None
heights = []
if (base/"verified-tip.json").is_file():
    lines = run("journalctl","-u","eq21-probe","-n","60","--no-pager","-o","cat")
    heights = re.findall(r"state_tip=Some\(Height\((\d+)\)\)",lines)
available = int(next(l for l in Path("/proc/meminfo").read_text().splitlines() if l.startswith("MemAvailable:")).split()[1])
print(json.dumps(dict(at=int(time.time()),available_mib=available//1024,
                      archive=max(size(archive),size(partial)),checksum_ok=archive.is_file(),
                      extracted=inflated,sha_read=sha_read,zstd_read=zstd_read,
                      last_logged_height=int(heights[-1]) if heights else None,
                      checkpoint_ok=(base/"verified-tip.json").is_file(),
                      coins=int(coins[-1]) if coins else None,checking_digest=verifying,
                      core_accepted=Path("/srv/eq21btc/activated.json").is_file(),
                      job_marker=Path("/run/eq21-hardware/ready").is_file(),services=states)))
'''


def observe(host):
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                             "--", host, "python3 -IB -"], input=REMOTE, text=True,
                            capture_output=True, timeout=65, check=True)
    return json.loads(result.stdout)


def estimate(samples, field, total):
    """Estimate one stage from monotone samples, never a pool activation time."""
    at, current = samples[-1]["at"], samples[-1][field]
    if current is None or current >= total:
        return None
    start, low = at, current
    for row in reversed(samples[:-1]):
        when, value = row["at"], row.get(field)
        if value is None or when >= start or when < at - WINDOW or value > low:
            break
        start, low = when, value
    if at - start < 120 or current <= low:
        return None
    delta = current - low
    seconds = ((total - current) * (at - start) + delta - 1) // delta
    return dict(sample_seconds=at - start, units_per_second=round(delta / (at - start), 2),
                eta_utc=datetime.fromtimestamp(at + seconds, timezone.utc).isoformat(timespec="minutes"))


def unchanged(samples, field):
    value, start = samples[-1][field], samples[-1]["at"]
    if value is None:
        return None
    for sample in reversed(samples[:-1]):
        if sample[field] != value or sample["at"] >= start or start - sample["at"] > 1800:
            break
        start = sample["at"]
    return samples[-1]["at"] - start


def sample_of(status):
    return {key: status.get(key) for key in ("at", "coins", "archive", "sha_read", "zstd_read")}


def summarize(status, history):
    row = sample_of(status)
    samples = [*history, row]
    units = status["services"]
    failed = [k for k, v in units.items() if v[0] == "failed"]
    guarded = (units.get("eq21-ztest") == ["failed", "failed", 75]
               and units.get("eq21-ztest-recover", [""])[0] == "active")
    if guarded:
        failed.remove("eq21-ztest")
    if status["checkpoint_ok"]:
        phase = "checkpoint verified"
    elif status["extracted"]:
        phase = "checking checkpoint"
    elif status["checksum_ok"]:
        phase = "extracting"
    elif status["archive"] == ARCHIVE:
        phase = "checking archive digest"
    else:
        phase = "downloading"
    archive = dict(phase=phase, bytes=status["archive"], total=ARCHIVE,
                   percent=round(100 * status["archive"] / ARCHIVE, 2))
    if phase == "downloading" and units["eq21-fetch-ztest"][0] == "active":
        archive["unchanged_seconds"] = unchanged(samples, "archive")
        if archive["unchanged_seconds"] < 2700:
            archive["download_estimate"] = estimate(samples, "archive", ARCHIVE)
    for field, name in [("sha_read", "checksum"), ("zstd_read", "extraction")]:
        if status.get(field) is not None:
            archive[name + "_bytes_read"] = status[field]
            archive[name + "_read_estimate"] = estimate(samples, field, ARCHIVE)
    if status["checkpoint_ok"]:
        archive["last_logged_height"] = status.get("last_logged_height")
    coins = OUTPUTS if status["core_accepted"] else status["coins"]
    bitcoin = dict(outputs=coins, total=OUTPUTS, core_accepted=status["core_accepted"],
                   percent=None if coins is None else round(100 * coins / OUTPUTS, 2))
    if (not status["core_accepted"] and not status["checking_digest"]
            and units["bitcoind"][0] == units["eq21-activate-btc"][0] == "active"):
        bitcoin["unchanged_seconds"] = unchanged(samples, "coins")
        if (bitcoin["unchanged_seconds"] or 0) < 2700:
            bitcoin["load_estimate"] = estimate(samples, "coins", OUTPUTS)
    return dict(utc=datetime.fromtimestamp(row["at"], timezone.utc).isoformat(),
                bitcoin=bitcoin, testnet_archive=archive, available_mib=status["available_mib"],
                fallback_memory_guard=guarded, failed=failed, job_marker=status["job_marker"],
                pool_service=units["eq21-hardware"][:2])


def record(path, status, host):
    history = []
    if path.exists():
        if path.stat().st_size > 65536:
            raise ValueError("local progress file too large")
        saved = json.loads(path.read_bytes())
        if saved["host"] != host:
            raise ValueError("different progress host")
        history = saved["samples"]
    result = summarize(status, history)
    sample = sample_of(status)
    history = [r for r in history if sample["at"] - WINDOW <= r["at"] < sample["at"]]
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        json.dump(dict(host=host, samples=history[-119:] + [sample]), out)
    os.replace(out.name, path)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-host", required=True)
    parser.add_argument("--history", type=Path, help="local numeric samples for estimates")
    args = parser.parse_args()
    state = observe(args.ssh_host)
    report = record(args.history, state, args.ssh_host) if args.history else summarize(state, [])
    print(json.dumps(report, indent=2))
