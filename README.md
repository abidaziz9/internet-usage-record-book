# Internet Usage Record Book

A private, local-first Windows dashboard for internet usage, system health, hardware details, and estimated power consumption.

## Features

- Live download/upload speed and daily totals
- On-demand speed test for ping, download, upload, and test data used
- Accurate per-application network usage through Windows ETW
- Active-application time and daily CSV records
- CPU, RAM, disk, process, temperature, and SMART-style drive details
- Multi-RAM, multi-SSD/HDD, and mounted-volume inventory
- Component power estimates, supported GPU sensor readings, dual-monitor estimate, daily kWh and cost
- Health score, actionable warnings, internet latency/outage check, and seven-day summary
- Silent elevated background tracking with a desktop dashboard shortcut

## Requirements

- Windows 10 or Windows 11
- Python 3.10 or newer
- Administrator permission during installation (required for per-app network tracing)

## Install

1. Download or clone this repository.
2. Right-click `Install.ps1` and choose **Run with PowerShell**.
3. Approve the Windows administrator prompt.
4. Open **Internet Usage** from the desktop.

If PowerShell blocks the script, open PowerShell in the project folder and run:

```powershell
powershell -ExecutionPolicy Bypass -File .\Install.ps1
```

## Privacy

All records remain in the local `data` folder. The application does not upload usage history. Public-IP lookup uses `api.ipify.org`, and the connectivity check opens a short TCP connection to Cloudflare `1.1.1.1`. The optional speed test sends and receives sample data through Cloudflare's public speed-test service only when you click **Start speed test**.

The `data` folder, databases, temporary traces, and local dependencies are excluded from Git. Never publish your local database.

## Measurement notes

- Per-app network bytes come from Windows kernel ETW events and require elevated background access.
- Speed-test results are practical real-world checks, similar in purpose to Ookla/Fast.com, but can vary by server route, Wi-Fi conditions, VPN, and current network load.
- Component wattage is measured only when hardware exposes a supported sensor. Other wattage—including monitors, motherboard, RAM, and most drives—is clearly labelled as an estimate.
- Temperature and SMART counters vary by hardware and driver. Missing values appear as **Not exposed**.

## Uninstall

Run `Uninstall.ps1` with PowerShell. It removes the scheduled task and desktop shortcut but preserves your local records.

## License

MIT
