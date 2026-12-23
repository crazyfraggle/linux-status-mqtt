# Linux status over MQTT

A small Python 3 standard-library reporter for Home Assistant. No pip packages,
build, resident daemon, network update checks, CPU sampling, or log scans.
A systemd oneshot runs about one minute after boot, then every five minutes with
up to 30 seconds of jitter. Each run reads a few kernel values and uses
`mosquitto_pub` to publish seven discovery messages and one JSON state message.

## What it reports

| JSON key | Meaning |
| --- | --- |
| `hostname` | Current machine name |
| `kernel` | Running kernel version, not the latest installed kernel |
| `boot_time` | UTC boot timestamp; Home Assistant can calculate uptime |
| `last_package_upgrade` | UTC timestamp of the last recorded Arch package-upgrade transaction, or `null` when unknown |
| `reported_at` | UTC report timestamp |
| `root_free_bytes` | Space available to unprivileged users on `/` |
| `memory_used_percent` | `100 * (MemTotal - MemAvailable) / MemTotal`, rounded to one decimal |

Memory is a single snapshot, not an average or memory-pressure measurement.
Using `MemAvailable` avoids counting reclaimable cache as used memory.
There is deliberately no frequent local sampling.

The state topic is `linux/<machine_id>/state`, with generic JSON keys. Set a
stable, unique `machine_id` on each machine; it defaults to the hostname.
IDs allow ASCII letters, digits, `_`, and `-`. For hostnames containing dots,
set an explicit ID. Keep the ID unchanged if you rename the machine: discovery
unique IDs and the Home Assistant device identifier are based on it, while the
display name follows the hostname. Do not copy one machine's ID to another.

Discovery configurations are retained under
`homeassistant/sensor/linux_status_<machine_id>/<key>/config`. All seven sensors
belong to one device. State is **not retained**, and sensors expire after 900
seconds without a report. A missed heartbeat means the reporter is unreachable,
not proof that the machine is powered off. Broker outages, suspend, timer
failures, and network loss can all cause expiry. On Home Assistant/broker restart,
allow up to the next report for fresh state. Discovery is republished each run.

## Dependencies and preview

Requires Linux with `/proc/meminfo` (`MemAvailable`), `/proc/stat`, Python 3.9+,
and Mosquitto clients 2.0+. The provided scheduler requires systemd; the optional
upgrade hook requires pacman. Python is the only dependency for dry runs/tests.

On Arch (this installs the package, not an enabled MQTT broker):

```sh
sudo pacman -S --needed python mosquitto
```

On Debian/Ubuntu:

```sh
sudo apt install python3 mosquitto-clients
```

From this repository, preview all topics, discovery configurations, and state
without contacting a broker or reading credentials:

```sh
python3 linux-status-mqtt.py --config config.ini.example --dry-run
```

## Install

Run these commands from the repository root on each machine. These paths are
system-wide; the reporter itself runs as an unprivileged dedicated user. On an
existing installation, skip user creation and back up configuration instead of
overwriting it with the examples.

```sh
sudo useradd --system --user-group --no-create-home --home-dir /nonexistent \
  --shell "$(command -v nologin)" linux-status-mqtt
sudo install -d -o root -g root -m 0755 /usr/local/lib/linux-status-mqtt
sudo install -m 0644 linux-status-mqtt.py /usr/local/lib/linux-status-mqtt/
sudo install -d -o root -g linux-status-mqtt -m 0750 /etc/linux-status-mqtt
sudo install -o root -g linux-status-mqtt -m 0640 \
  config.ini.example /etc/linux-status-mqtt/config.ini
sudo install -o root -g linux-status-mqtt -m 0640 \
  mosquitto_pub.example /etc/linux-status-mqtt/mosquitto_pub
sudo install -m 0644 systemd/linux-status-mqtt.service systemd/linux-status-mqtt.timer \
  /etc/systemd/system/
sudoedit /etc/linux-status-mqtt/config.ini /etc/linux-status-mqtt/mosquitto_pub
```

Before starting, set:

- `machine_id`: a stable, unique ID (for example `workstation`).
- `host` and `port`: your MQTT broker. The Home Assistant MQTT integration must
  connect to the **same broker** with discovery enabled and a matching discovery
  prefix. The default discovery prefix is `homeassistant`.
- Username/password in the separate `mosquitto_pub` file. It is the native client
  config, with `-u username` and `-P password`, one option per line, without shell
  quotes. Replace the placeholder password. For anonymous access, remove both
  options but leave the file in place.
- For TLS, set `ca_file` to an absolute PEM CA/bundle path readable by the service
  and normally use port `8883`. For example, the system CA bundle on Arch and
  Debian is `/etc/ssl/certs/ca-certificates.crt`. A private broker CA can instead
  live in `/etc/linux-status-mqtt/`. TLS hostname verification stays enabled.
  Without TLS, credentials and data cross the network in plaintext; prefer TLS.

`ca_file` and `upgrade_timestamp_file` should be absolute paths. Prefixes can
contain multiple topic levels but cannot contain wildcards or edge slashes.
Broker ACLs should allow this client to publish only to its own state topic and
`homeassistant/sensor/linux_status_<machine_id>/+/config` (adjust for a custom
prefix). Home Assistant needs read access to these topics.

The script sets `XDG_CONFIG_HOME` to the directory containing `--config`, so
Mosquitto always looks for `mosquitto_pub` beside that file, not in your personal
home directory. The credential file must exist, be readable by the service, and
have no permissions for other users (0640 or 0600 as appropriate). It remains
root-owned and not writable by the reporter. Passwords are never passed as
subprocess arguments or printed by dry run. Native client stderr is withheld
because malformed credential files can expose secrets in error messages; failures
still produce a nonzero exit and an explicit error. Avoid adding debug, retain,
payload, or connection options to the credential file: use it only for credentials.
Do not put real credentials in this repository; local `config.ini` and
`mosquitto_pub` are ignored by Git.

## Arch: record package upgrades

This optional root-run pacman hook writes a single public timestamp atomically.
The reporter only reads it and has no sudo privileges or write access to it.
No pacman database or log is scanned on each report.

```sh
sudo install -d -o root -g root -m 0755 /var/lib/linux-status-mqtt
sudo install -m 0644 arch/record-package-upgrade.py /usr/local/lib/linux-status-mqtt/
sudo install -d -o root -g root -m 0755 /etc/pacman.d/hooks
sudo install -m 0644 arch/95-linux-status-mqtt.hook /etc/pacman.d/hooks/
```

The timestamp is **unknown until a transaction upgrades a package after hook
installation**. Installing new packages alone, removing packages, and checking
for updates do not record a timestamp. This is the last package upgrade, **not
proof that a full `pacman -Syu` completed**, nor a measurement of whether all
packages are current. Do not manually seed it with the installation time and
mistake that for an upgrade. Non-Arch machines work without this hook, with the
upgrade sensor remaining unknown. An unreadable or malformed existing timestamp
is a visible reporter failure, not silently reported as unknown.

## Run and debug

After configuration, inspect a dry run under the actual service identity, then
send one report and start the timer:

```sh
sudo -u linux-status-mqtt /usr/bin/python3 \
  /usr/local/lib/linux-status-mqtt/linux-status-mqtt.py --dry-run
sudo systemctl daemon-reload
sudo systemctl start linux-status-mqtt.service
sudo systemctl enable --now linux-status-mqtt.timer
systemctl list-timers linux-status-mqtt.timer
systemctl status linux-status-mqtt.service linux-status-mqtt.timer
journalctl -u linux-status-mqtt.service -n 50 --no-pager
```

A successful oneshot normally becomes **inactive (dead)** between runs; that
does not mean the timer is broken. Failed runs are logged and retried at the next
timer firing. Network-online ordering cannot guarantee broker availability.
Each publish uses QoS 1 and a 12-second Python subprocess deadline; the whole
oneshot is limited to 120 seconds. No retries run in a loop. The reporter avoids
the `-W` client option, which Mosquitto 2.1 no longer supports.

In Home Assistant, open **Settings > Devices & services > MQTT > Devices**.
The device name should match the hostname. No manual MQTT sensor YAML is needed.
If it does not appear, verify the broker address, CA, credentials, ACLs, discovery
prefix, and service journal. You can listen to the machine's state topic using
the MQTT integration's topic-listening tool. Discovery or publish failures make
the service fail; a broker acknowledgement does not guarantee HA accepted its
configuration. If you change IDs or discovery prefixes, first remove the old
discovery records using the old configuration (see uninstall), or old entities
will remain.

## Uptime and elapsed time in Home Assistant

The three timestamp sensors can be displayed directly as relative times in HA.
They avoid locally updating an ever-increasing counter. For numeric durations,
create Template helpers in HA or adapt this optional `configuration.yaml`
example. Replace the entity IDs with the actual discovered IDs, which HA derives
from the device/sensor names and which you can rename. These templates update
once per minute because they use `now()` and stop being available when their
source sensor is unknown/unavailable.

```yaml
template:
  - sensor:
      - name: "Workstation uptime"
        unique_id: workstation_uptime
        device_class: duration
        unit_of_measurement: h
        availability: "{{ has_value('sensor.workstation_boot_time') }}"
        state: >
          {% set boot = as_timestamp(states('sensor.workstation_boot_time'), none) %}
          {{ ((as_timestamp(now()) - boot) / 3600) | round(2) if boot is not none else none }}
      - name: "Workstation time since package upgrade"
        unique_id: workstation_time_since_package_upgrade
        device_class: duration
        unit_of_measurement: d
        availability: "{{ has_value('sensor.workstation_last_package_upgrade') }}"
        state: >
          {% set upgraded = as_timestamp(states('sensor.workstation_last_package_upgrade'), none) %}
          {{ ((as_timestamp(now()) - upgraded) / 86400) | round(2) if upgraded is not none else none }}
```

## Update and uninstall

To update, stop the timer, copy the reporter and any updated hook/helper/units
using the install commands above (do **not** overwrite your configuration), run
`sudo systemctl daemon-reload`, then start the timer again.

To uninstall, stop scheduled/in-flight reports, then clear the retained discovery
records **while the old configuration and broker access still exist**:

```sh
sudo systemctl disable --now linux-status-mqtt.timer
sudo systemctl stop linux-status-mqtt.service
sudo -u linux-status-mqtt /usr/bin/python3 \
  /usr/local/lib/linux-status-mqtt/linux-status-mqtt.py --remove-discovery
```

Removal publishes zero-byte retained payloads to only this machine's discovery
topics, not state or other machines. `--remove-discovery --dry-run` previews
them without reading metrics. If removal fails, fix the broker access and retry
before deleting the configuration; otherwise retained records may rediscover the
device. Successful removal deletes HA entities; historical recorder data may
remain according to HA's retention settings.

```sh
sudo rm -f /etc/systemd/system/linux-status-mqtt.service \
  /etc/systemd/system/linux-status-mqtt.timer \
  /etc/pacman.d/hooks/95-linux-status-mqtt.hook
sudo systemctl daemon-reload
sudo rm -f /usr/local/lib/linux-status-mqtt/linux-status-mqtt.py \
  /usr/local/lib/linux-status-mqtt/record-package-upgrade.py \
  /etc/linux-status-mqtt/config.ini /etc/linux-status-mqtt/mosquitto_pub \
  /var/lib/linux-status-mqtt/last-package-upgrade
sudo rmdir /usr/local/lib/linux-status-mqtt /etc/linux-status-mqtt
```

If installed, remove the now-empty `/var/lib/linux-status-mqtt` with `sudo rmdir`.
If you added a CA certificate, remove that exact file before removing its
directory. Finally use `sudo userdel linux-status-mqtt` and, if the dedicated
group remains, `sudo groupdel linux-status-mqtt`. Do not remove shared
dependencies or the pacman hooks directory.

## Development checks

No live broker or Home Assistant is needed:

```sh
python3 -m unittest discover -s tests -v
python3 linux-status-mqtt.py --config config.ini.example --dry-run
systemd-analyze verify systemd/linux-status-mqtt.service systemd/linux-status-mqtt.timer
```

These checks do not install or enable services. Live broker authentication, TLS,
ACLs, pacman hook execution and Home Assistant discovery must still be verified
on the target installation. See the upstream
[Mosquitto client config documentation](https://mosquitto.org/man/mosquitto_pub-1.html)
and [Home Assistant MQTT sensor documentation](https://www.home-assistant.io/integrations/sensor.mqtt/).
