# Fritz!DVR

Alpha version of a local DVR for FRITZ!Box Cable and similar SAT>IP/DVB-C hardware.

Fritz!DVR reads channel lists and DVB-EIT EPG data from the box, stores them locally in SQLite, and provides a web interface for browsing the TV guide, scheduling recordings, and streaming completed or still-running recordings.

Status: **Alpha**. The project runs on a real FRITZ!Box Cable setup, but it has not yet been broadly tested across different FRITZ!OS versions, networks, and SAT>IP devices. Testing, bug reports, and contributions are explicitly welcome.

## Disclaimer

Fritz!DVR is a private hobby project and is provided without any warranty. Use it at your own risk.

There is no claim to functionality, data integrity, availability, support, bug fixes, or compensation for damages. The author is not liable for missed recordings, corrupted files, data loss, misconfiguration, network problems, full disks, issues with FRITZ!Box/SAT>IP hardware, or any other direct or indirect damage.

This project is not affiliated with AVM, not supported by AVM, not reviewed by AVM, and is not an official AVM product.

FRITZ!, FRITZ!Box, FRITZ!OS, and other AVM product names are trademarks or registered trademarks of AVM Computersysteme Vertriebs GmbH or their respective owners. The names are used here only descriptively to identify compatible devices and features.

Please also respect local laws, broadcaster terms, and third-party rights when recording, storing, or reusing TV/radio content.

## License

Fritz!DVR is free software under the **GNU General Public License Version 2 only**.

SPDX-License-Identifier: `GPL-2.0-only`

This explicitly means GPLv2-only, not “GPLv2 or later”. GPLv3 or later versions do not automatically apply to this project.

The full license text is available in [COPYING](COPYING).

## Features

- Fetch channel lists directly from the FRITZ!Box/SAT>IP device.
- Capture DVB-EIT EPG data and store it in SQLite.
- Web interface with guide, search, recordings, auto-record rules, and conflict display.
- Manual and EPG-based recordings.
- Pre-roll/post-roll, default: 6 / 16 minutes.
- M3U stream links for VLC/MPV.
- Time-shift streaming of running recordings.
- Status page with running recordings, streams, ports, bitrates, and disk space.
- Optional use of multiple local IPv4 addresses so a FRITZ!Box Cable can reliably provide multiple tuners in parallel.
- Quality-check script for TS files.

## Requirements

- Linux host in the same network as the FRITZ!Box/SAT>IP device.
- Python 3.11 or newer recommended.
- `ffmpeg` and `ffprobe`.
- `flock`, `pgrep`, `curl` for setup/status.
- Enabled DVB-C/SAT>IP functionality on the box.

Debian/Ubuntu example:

```sh
sudo apt install python3 ffmpeg curl util-linux procps
```

## Quick start

```sh
git clone <repo-url>
cd <repo>
./fritz_epg/install.sh
```

The setup asks for:

- URL/IP of the FRITZ!Box or SAT>IP device, e.g. `http://fritz.box`
- recording directory
- web server port
- maximum number of parallel streams
- optional local source IPs for multiple parallel FRITZ!Box sessions

It then writes `fritz_epg/config.json`, scans channels/EPG, and starts the service.

Web interface:

```text
http://localhost:8090/
```

Status:

```sh
./fritz_epg/run.sh status
```

Stop:

```sh
./fritz_epg/run.sh stop
```

Restart:

```sh
./fritz_epg/run.sh restart
```

## Configuration

Local configuration lives in `fritz_epg/config.json` and is not published. Template:

```sh
cp fritz_epg/config.example.json fritz_epg/config.json
```

Important fields:

```json
{
  "fritzbox_url": "http://fritz.box",
  "bind": "0.0.0.0",
  "port": 8090,
  "import_interval_hours": 6,
  "epg_capture_seconds": 200,
  "padding_before_minutes": 6,
  "padding_after_minutes": 16,
  "max_parallel_recordings": 1,
  "recording_source_ips": [],
  "recordings_dir": "./recordings",
  "database": "./data/epg.sqlite3"
}
```

`recording_source_ips` may be left empty. In that case the host uses its normal source IP. For multiple parallel FRITZ!Box Cable streams, additional local IPv4 addresses are often more stable.

## Multiple parallel FRITZ!Box Cable streams

In testing, the FRITZ!Box Cable behaved more reliably when only one active SAT>IP session used each local client IP. Depending on FRITZ!OS/RTP session behavior, multiple parallel streams from the same local IP may cause displaced/replaced sessions, short partial segments, or incomplete recordings.

Example for three additional local IPs outside the DHCP range:

```sh
sudo ip addr add 192.168.1.201/24 dev eth0
sudo ip addr add 192.168.1.202/24 dev eth0
sudo ip addr add 192.168.1.203/24 dev eth0
```

Then in `config.json`:

```json
"max_parallel_recordings": 4,
"recording_source_ips": [
  "192.168.1.50",
  "192.168.1.201",
  "192.168.1.202",
  "192.168.1.203"
]
```

Interface, IP addresses, and DHCP range must match your own network. The first address is usually the normal IP of the DVR host.

## Autostart

Simple start without systemd:

```sh
./fritz_epg/run.sh start
```

Optional systemd user service:

```sh
./fritz_epg/install-systemd-user.sh
```

Status afterwards:

```sh
systemctl --user status fritz-dvr.service
```

The file `fritz_epg/fritz-epg.service` is only a template/example file with placeholders. The install script creates the actual user service file with absolute paths.

## Runtime data

These files/directories are local and are not published:

- `fritz_epg/config.json`
- `fritz_epg/data/`
- `fritz_epg/logs/`
- `fritz_epg/recordings/`
- `*.qualitycheck`

SQLite database, logs, and recordings do not belong in the repository.

## Security

The web interface currently has no authentication. Fritz!DVR should only run in a trusted home network or behind your own reverse proxy with authentication.

Do not expose it directly to the internet.

## Status page and hardware detection

`/status` shows running and soon-starting recordings, active streams, ports, per-stream/total bitrate, and disk space.

The hardware name is detected dynamically:

- preferably via UPnP/IGD/TR-064 description on port `49000`
- fallback via the HTML title of the box
- final fallback: hostname/IP from `fritzbox_url`

## Development / known work in progress

See [TODO.md](TODO.md).

The most important planned refactor is to separate physical frequency captures from logical recordings internally. This should make recordings on the same DVB frequency more stable to combine and later split cleanly per show/channel.

## Manual commands

One-time EPG import:

```sh
python3 -m fritz_epg.app --config fritz_epg/config.json --import-once
```

Web and worker together in the foreground:

```sh
python3 -m fritz_epg.app --config fritz_epg/config.json
```

Worker only:

```sh
python3 -m fritz_epg.app --config fritz_epg/config.json --role worker
```

Web only:

```sh
python3 -m fritz_epg.app --config fritz_epg/config.json --role web
```

Quality check for a TS file:

```sh
python3 -m fritz_epg.qualitycheck /path/to/recording.ts
```

## Contributing

Especially helpful:

- Tests with other FRITZ!Box Cable models and FRITZ!OS versions.
- Tests with other SAT>IP hardware.
- Feedback about EPG gaps, recording interruptions, and A/V sync.
- Example logs and `qualitycheck` output for problematic TS files.
