# HackRF One SDR Monitoring Stack

Real-time RF spectrum monitor for HackRF One: FFT analysis, InfluxDB time-series storage, Grafana dashboards, and a web control panel — all containerized.

## Quick Start

```bash
docker compose up -d
```

Wait ~60 seconds for Grafana to install the Infinity plugin and for InfluxDB to initialize.

## Access

| Interface         | URL                           |
| ----------------- | ----------------------------- |
| Grafana Dashboard | http://localhost              |
| Control Panel     | http://localhost/control      |
| Live Spectrum API | http://localhost/api/spectrum |
| Status API        | http://localhost/api/status   |

**Grafana login:** admin / admin (anonymous viewer access is also enabled)

## HackRF One Details

- **Frequency range:** 1 MHz – 6 GHz
- **Device path:** `/dev/bus/usb/003/003` (USB ID 1d50:6089)
- **Mode:** RECEIVE ONLY — `hackrf_transfer -r` flag enforced, transmit never used

## Gain Tuning

| Parameter | Range   | Step | Notes                                                              |
| --------- | ------- | ---- | ------------------------------------------------------------------ |
| LNA Gain  | 0–40 dB | 8 dB | Low-noise amp before mixer. Start at 16–32 dB.                     |
| VGA Gain  | 0–62 dB | 2 dB | Variable gain amp after mixer. Start at 30–40 dB.                  |
| RF Amp    | ON/OFF  | —    | Built-in ~11 dB amp. Only enable for weak signals; risks overload. |

**Recommended starting point:** LNA=32 dB, VGA=40 dB, RF Amp OFF.

Reduce gain if you see a flat/clipped spectrum (ADC saturation). Increase if the noise floor appears at -120 dBFS and signals are invisible.

## Architecture

```
Browser
  │
  └── nginx :80
        ├── /api/*    → sdr-exporter:5000  (Flask + hackrf_transfer)
        ├── /control  → sdr-exporter:5000  (HTML control panel)
        └── /*        → grafana:3000

sdr-exporter
  ├── Runs hackrf_transfer -r (receive only)
  ├── Performs FFT (numpy), computes PSD in dBFS
  ├── Writes spectrum bins + summary to InfluxDB every capture
  └── Serves /api/spectrum as live JSON (1024 bins)

influxdb:8086
  ├── Measurement: sdr_summary  (peak, avg, noise floor per sweep)
  └── Measurement: sdr_bin      (per-frequency power, downsampled to 256 bins)

grafana:3000
  ├── Datasource: InfluxDB (Flux) — time-series panels
  ├── Datasource: SDR-Live (Infinity) — live spectrum bar chart
  └── Dashboard: HackRF One — RF Spectrum Monitor
```

## Troubleshooting

**HackRF not found / "No HackRF boards found"**
```bash
lsusb | grep 1d50
# Should show: ID 1d50:6089 OpenMoko, Inc. Great Scott Gadgets HackRF One SDR
```
The container uses `privileged: true` and mounts all of `/dev/bus/usb`. If the device path changes (e.g. after replug), the existing USB passthrough still works because the entire bus is mounted.

**sdr-exporter keeps restarting**
Check logs: `docker logs hrf-sdr-exporter -f`
- InfluxDB may still be initializing (it retries for 60 seconds automatically)
- HackRF may be in use by another process on the host: `fuser /dev/bus/usb/003/003`

**Grafana shows "No data"**
- Confirm sdr-exporter is writing: `docker logs hrf-sdr-exporter | grep "InfluxDB write"`
- Check the time range selector is set to "Last 5 minutes" or similar
- Verify the Infinity plugin installed: `docker logs hrf-grafana | grep -i infinity`

**Retune via curl**
```bash
# Tune to ADS-B 1090 MHz
curl -s -X POST http://localhost/api/tune \
  -H 'Content-Type: application/json' \
  -d '{"center_freq": 1090000000}'

# Set LNA gain to 24 dB, VGA to 36 dB
curl -s -X POST http://localhost/api/tune \
  -H 'Content-Type: application/json' \
  -d '{"lna_gain": 24, "vga_gain": 36}'
```

## Stopping

```bash
docker compose down          # stop, keep data volumes
docker compose down -v       # stop AND delete InfluxDB + Grafana data
```
