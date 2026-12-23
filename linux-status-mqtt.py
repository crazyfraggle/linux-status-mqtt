#!/usr/bin/env python3
"""Publish lightweight Linux metrics and Home Assistant MQTT discovery."""

import argparse
import configparser
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time


EXPIRE_AFTER = 900
PUBLISH_TIMEOUT = 10
SENSORS = (
    ("hostname", "Hostname", None, None, None),
    ("kernel", "Running kernel", None, None, None),
    ("boot_time", "Boot time", "timestamp", None, None),
    ("last_package_upgrade", "Last package upgrade", "timestamp", None, None),
    ("reported_at", "Last report", "timestamp", None, None),
    ("root_free_bytes", "Root free space", "data_size", "B", "measurement"),
    ("memory_used_percent", "Memory used", None, "%", "measurement"),
)


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def read_settings(path):
    path = Path(path).resolve()
    config = configparser.ConfigParser(interpolation=None)
    with path.open() as stream:
        config.read_file(stream)
    hostname = socket.gethostname()
    machine_id = config.get("reporter", "machine_id", fallback="").strip() or hostname
    if not re.fullmatch(r"[A-Za-z0-9_-]+", machine_id):
        raise ValueError("machine_id must contain only letters, digits, underscores or hyphens")
    prefixes = {}
    for key, default in (("topic_prefix", "linux"), ("discovery_prefix", "homeassistant")):
        value = config.get("reporter", key, fallback=default).strip()
        if (not value or any(char in value for char in "+#\x00")
                or value.startswith("/") or value.endswith("/")):
            raise ValueError(f"{key} must be a nonempty MQTT topic without wildcards or edge slashes")
        prefixes[key] = value
    host = config.get("mqtt", "host").strip()
    port = config.getint("mqtt", "port", fallback=1883)
    if not host or not 1 <= port <= 65535:
        raise ValueError("mqtt host and port (1-65535) are required")
    return {
        "machine_id": machine_id,
        "hostname": hostname,
        **prefixes,
        "upgrade_file": config.get("reporter", "upgrade_timestamp_file",
                                   fallback="/var/lib/linux-status-mqtt/last-package-upgrade"),
        "host": host,
        "port": port,
        "ca_file": config.get("mqtt", "ca_file", fallback="").strip(),
        "client_config_dir": str(path.parent),
    }


def collect_state(settings, proc=Path("/proc"), root="/"):
    memory = {}
    for line in (proc / "meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        if key in ("MemTotal", "MemAvailable"):
            memory[key] = int(value.split()[0])
    total, available = memory["MemTotal"], memory["MemAvailable"]
    if total <= 0 or not 0 <= available <= total:
        raise ValueError("invalid MemTotal/MemAvailable in /proc/meminfo")
    for line in (proc / "stat").read_text().splitlines():
        if line.startswith("btime "):
            boot = int(line.split()[1])
            break
    else:
        raise ValueError("missing btime in /proc/stat")
    upgrade = None
    try:
        recorded = Path(settings["upgrade_file"]).read_text().strip()
    except FileNotFoundError:
        pass
    else:
        seconds = int(recorded)
        if seconds <= 0 or seconds > time.time() + 300:
            raise ValueError("invalid last-package-upgrade timestamp")
        upgrade = timestamp(seconds)
    disk = os.statvfs(root)
    return {
        "hostname": settings["hostname"],
        "kernel": os.uname().release,
        "boot_time": timestamp(boot),
        "last_package_upgrade": upgrade,
        "reported_at": timestamp(time.time()),
        "root_free_bytes": disk.f_bavail * disk.f_frsize,
        "memory_used_percent": round(100 * (total - available) / total, 1),
    }


def messages(settings, state):
    machine = settings["machine_id"]
    base = f'{settings["topic_prefix"]}/{machine}'
    device = {"identifiers": [f"linux_status_{machine}"], "name": settings["hostname"]}
    for key, name, device_class, unit, state_class in SENSORS:
        payload = {
            "name": name,
            "unique_id": f"linux_status_{machine}_{key}",
            "state_topic": f"{base}/state",
            "value_template": "{{ value_json." + key + " }}",
            "expire_after": EXPIRE_AFTER,
            "device": device,
        }
        if device_class:
            payload["device_class"] = device_class
        if unit:
            payload["unit_of_measurement"] = unit
        if state_class:
            payload["state_class"] = state_class
        yield (f'{settings["discovery_prefix"]}/sensor/linux_status_{machine}/{key}/config',
               payload, True)
    yield f"{base}/state", state, False


def publish(settings, topic, payload, retained):
    client_config = Path(settings["client_config_dir"]) / "mosquitto_pub"
    if client_config.stat().st_mode & 0o007:
        raise ValueError(f"{client_config} must not be accessible to other users (use mode 0640)")
    with client_config.open():
        pass
    command = ["mosquitto_pub", "-h", settings["host"], "-p", str(settings["port"]),
               "-q", "1", "-W", str(PUBLISH_TIMEOUT), "-t", topic, "-s"]
    if settings["ca_file"]:
        command.extend(["--cafile", settings["ca_file"]])
    if retained:
        command.append("-r")
    # Native client config keeps credentials out of subprocess arguments.
    environment = dict(os.environ, XDG_CONFIG_HOME=settings["client_config_dir"])
    # A malformed native config can contain secrets in stderr; do not log it.
    result = subprocess.run(command, input=payload, text=True, env=environment,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            timeout=PUBLISH_TIMEOUT + 2, check=False)
    if result.returncode:
        raise RuntimeError(f"mosquitto_pub failed (exit {result.returncode}) for {topic}; "
                           "check broker connectivity, permissions and native client config")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/etc/linux-status-mqtt/config.ini")
    parser.add_argument("--dry-run", action="store_true", help="print messages without connecting")
    parser.add_argument("--remove-discovery", action="store_true",
                        help="clear this machine's retained discovery configs instead of reporting")
    args = parser.parse_args(argv)
    try:
        settings = read_settings(args.config)
        state = {} if args.remove_discovery else collect_state(settings)
        for topic, payload, retained in messages(settings, state):
            if args.remove_discovery:
                if not retained:
                    continue
                wire_payload = ""
            else:
                wire_payload = json.dumps(payload, allow_nan=False)
            if args.dry_run:
                print(json.dumps({"topic": topic, "payload": "" if args.remove_discovery else payload,
                                  "retain": retained}, allow_nan=False))
            else:
                publish(settings, topic, wire_payload, retained)
    except (OSError, ValueError, KeyError, OverflowError, configparser.Error,
            subprocess.TimeoutExpired, RuntimeError) as error:
        print(f"linux-status-mqtt: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
