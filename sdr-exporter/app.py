import subprocess
import threading
import queue
import collections
import numpy as np
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS
import time
import os
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__, static_folder='static')
CORS(app)

INFLUXDB_URL    = os.environ.get('INFLUXDB_URL', 'http://influxdb:8086')
INFLUXDB_TOKEN  = os.environ.get('INFLUXDB_TOKEN', 'sdr-super-secret-token')
INFLUXDB_ORG    = os.environ.get('INFLUXDB_ORG', 'sdr')
INFLUXDB_BUCKET = os.environ.get('INFLUXDB_BUCKET', 'sdr')


class SDRConfig:
    def __init__(self):
        self.center_freq  = int(os.environ.get('DEFAULT_FREQ', 100_000_000))
        self.sample_rate  = int(os.environ.get('SAMPLE_RATE', 10_000_000))
        self.lna_gain     = int(os.environ.get('LNA_GAIN', 32))
        self.vga_gain     = int(os.environ.get('VGA_GAIN', 40))
        self.amp_enable   = os.environ.get('AMP_ENABLE', '0') == '1'
        self.fft_size     = int(os.environ.get('FFT_SIZE', 1024))
        self.sweep_mode   = False
        self._lock        = threading.Lock()
        self._generation  = 0

    def snapshot(self):
        with self._lock:
            return dict(
                center_freq=self.center_freq,
                sample_rate=self.sample_rate,
                lna_gain=self.lna_gain,
                vga_gain=self.vga_gain,
                amp_enable=self.amp_enable,
                fft_size=self.fft_size,
                sweep_mode=self.sweep_mode,
                generation=self._generation,
            )

    def update(self, **kwargs):
        with self._lock:
            for k, v in kwargs.items():
                setattr(self, k, v)
            self._generation += 1


config = SDRConfig()

# Shared latest spectrum
_latest = {}
_latest_lock = threading.Lock()

# Rolling PSD buffer for time-averaged traffic display.
# Stores (center_freq, psd_db array) tuples; sampled once per InfluxDB write (~0.5 s).
# 120 samples ≈ 60 seconds of history.
_psd_buffer: collections.deque = collections.deque(maxlen=120)
_psd_buffer_lock = threading.Lock()


def _connect_influx():
    for attempt in range(30):
        try:
            client = InfluxDBClient(url=INFLUXDB_URL, token=INFLUXDB_TOKEN, org=INFLUXDB_ORG)
            client.ping()
            logger.info("InfluxDB connected")
            return client
        except Exception as e:
            logger.warning(f"InfluxDB not ready ({attempt+1}/30): {e}")
            time.sleep(2)
    raise RuntimeError("InfluxDB never became available")


def compute_spectrum(raw_bytes, fft_size):
    samples = np.frombuffer(raw_bytes, dtype=np.int8).astype(np.float32) / 128.0
    n = (len(samples) // 2) * 2
    if n < fft_size * 2:
        return None
    iq = samples[0:n:2] + 1j * samples[1:n:2]
    n_frames = len(iq) // fft_size
    if n_frames < 1:
        return None
    psd = np.zeros(fft_size, dtype=np.float64)
    window = np.hanning(fft_size)
    window_power = np.sum(window ** 2)
    for i in range(n_frames):
        frame = iq[i * fft_size:(i + 1) * fft_size]
        spec = np.fft.fftshift(np.fft.fft(frame * window, fft_size))
        psd += np.abs(spec) ** 2
    psd /= n_frames
    # Normalise so that a full-scale sine wave reads 0 dBFS
    psd /= (window_power * fft_size)
    return 10.0 * np.log10(psd + 1e-12)


def write_to_influx(write_api, psd_db, cfg, ts_ns):
    center_freq = cfg['center_freq']
    sample_rate = cfg['sample_rate']
    fft_size    = cfg['fft_size']
    freq_step   = sample_rate / fft_size
    freq_start  = center_freq - sample_rate / 2.0

    peak_idx   = int(np.argmax(psd_db))
    peak_freq  = freq_start + peak_idx * freq_step

    # Summary metrics
    summary = (
        Point("sdr_summary")
        .tag("center_freq_hz", str(center_freq))
        .field("peak_power_dbfs",   float(np.max(psd_db)))
        .field("avg_power_dbfs",    float(np.mean(psd_db)))
        .field("noise_floor_dbfs",  float(np.percentile(psd_db, 10)))
        .field("peak_freq_hz",      float(peak_freq))
        .field("center_freq_hz",    float(center_freq))
        .field("sample_rate_hz",    float(sample_rate))
        .time(ts_ns)
    )

    # Spectrum bins (downsample to 256 bins max to limit write volume)
    step   = max(1, fft_size // 256)
    points = [summary]
    for i in range(0, fft_size, step):
        freq_hz = freq_start + i * freq_step
        points.append(
            Point("sdr_bin")
            .tag("center_freq_hz", str(center_freq))
            .tag("freq_hz", str(int(round(freq_hz))))
            .field("power_dbfs", float(psd_db[i]))
            .time(ts_ns)
        )

    try:
        write_api.write(bucket=INFLUXDB_BUCKET, record=points)
    except Exception as e:
        logger.error(f"InfluxDB write error: {e}")


def _log_stderr(proc):
    for raw in proc.stderr:
        line = raw.decode('utf-8', errors='replace').strip()
        if line:
            logger.info(f"hackrf: {line}")


def sdr_sweep_loop(write_api, gen):
    """Run hackrf_sweep across 1–6000 MHz, publishing a full spectrum on each pass."""
    global _latest
    cfg = config.snapshot()
    cmd = [
        'hackrf_sweep',
        '-f', '1:6000',
        '-l', str(cfg['lna_gain']),
        '-g', str(cfg['vga_gain']),
        '-w', '1000000',   # 1 MHz bin width → ~6000 bins across 6 GHz
    ]
    if cfg['amp_enable']:
        cmd += ['-a', '1']

    logger.info("Starting wideband sweep: 1–6000 MHz")
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=1)
        threading.Thread(target=_log_stderr, args=(proc,), daemon=True).start()

        sweep_bins   = {}   # bucket_id -> (freq_hz, power_dbfs)
        last_influx  = 0.0
        prev_hz_low  = None  # used to detect sweep wrap-around

        for raw_line in proc.stdout:
            if config.snapshot()['generation'] != gen:
                break

            line = raw_line.decode('utf-8', errors='replace').strip()
            if not line:
                continue

            # CSV: date, time, hz_low, hz_high, hz_bin_width, num_samples, dB, ...
            parts = line.split(', ')
            if len(parts) < 7:
                continue
            try:
                hz_low       = float(parts[2])
                hz_bin_width = float(parts[4])
                powers       = [float(x) for x in parts[6:]]
            except (ValueError, IndexError):
                continue

            # Detect sweep wrap-around: hackrf_sweep jumped back to a lower frequency.
            # That means the previous accumulation is a complete sweep — publish it.
            if prev_hz_low is not None and hz_low < prev_hz_low - 50_000_000 and sweep_bins:
                sorted_bins = sorted(sweep_bins.values(), key=lambda x: x[0])
                spectrum    = [
                    {'freq_hz': round(f), 'freq_mhz': round(f / 1e6, 2), 'power_dbfs': round(p, 2)}
                    for f, p in sorted_bins
                ]
                pwr_list = [s['power_dbfs'] for s in spectrum]
                ts_ns    = time.time_ns()

                with _latest_lock:
                    _latest = {
                        'sweep_mode':       True,
                        'center_freq':      3_000_000_000,
                        'sample_rate':      6_000_000_000,
                        'fft_size':         len(spectrum),
                        'timestamp':        ts_ns / 1e9,
                        'spectrum':         spectrum,
                        'peak_power_dbfs':  round(max(pwr_list), 2),
                        'peak_freq_hz':     spectrum[pwr_list.index(max(pwr_list))]['freq_hz'],
                        'noise_floor_dbfs': round(sorted(pwr_list)[len(pwr_list) // 10], 2),
                    }

                now = time.time()
                if now - last_influx >= 5.0:
                    step   = max(1, len(spectrum) // 256)
                    points = [
                        Point("sdr_sweep")
                        .tag("freq_hz", str(s['freq_hz']))
                        .field("power_dbfs", s['power_dbfs'])
                        .time(ts_ns)
                        for s in spectrum[::step]
                    ]
                    try:
                        write_api.write(bucket=INFLUXDB_BUCKET, record=points)
                    except Exception as e:
                        logger.error(f"InfluxDB sweep write error: {e}")
                    last_influx = now

                sweep_bins = {}  # start fresh for the next sweep pass

            prev_hz_low = hz_low

            for i, power in enumerate(powers):
                freq_hz = hz_low + i * hz_bin_width
                bucket  = round(freq_hz / hz_bin_width)
                sweep_bins[bucket] = (freq_hz, power)

    except Exception as e:
        logger.error(f"Sweep error: {e}")
    finally:
        if proc:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass


def _pipe_reader(proc, raw_queue, read_size):
    """Dedicated thread: drains hackrf stdout as fast as possible so the
    USB pipe never backs up. Drops oldest frames if the processor falls behind."""
    while True:
        data = proc.stdout.read(read_size)
        if not data:
            raw_queue.put(None)  # sentinel — process exited
            break
        if raw_queue.full():
            try:
                raw_queue.get_nowait()  # drop oldest frame, keep reading
            except queue.Empty:
                pass
        raw_queue.put(data)


def sdr_loop():
    global _latest
    influx_client = _connect_influx()
    write_api     = influx_client.write_api(write_options=SYNCHRONOUS)

    while True:
        cfg = config.snapshot()
        gen = cfg['generation']

        if cfg['sweep_mode']:
            sdr_sweep_loop(write_api, gen)
            time.sleep(1)
            continue

        fft_size = cfg['fft_size']

        # Read in large chunks (~100 ms worth of data) to keep the pipe drained.
        # At 10 MHz, IQ = 2 bytes/sample → 20 MB/s; 100 ms = ~2 MB.
        read_size = max(131072, fft_size * 128)  # at least 128 KB

        cmd = [
            'hackrf_transfer',
            '-r', '-',
            '-f', str(cfg['center_freq']),
            '-s', str(cfg['sample_rate']),
            '-l', str(cfg['lna_gain']),
            '-g', str(cfg['vga_gain']),
        ]
        if cfg['amp_enable']:
            cmd += ['-a', '1']

        logger.info(f"Starting RX: {cfg['center_freq']/1e6:.3f} MHz, "
                    f"SR={cfg['sample_rate']/1e6:.1f} MHz")

        proc = None
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
            )
            threading.Thread(target=_log_stderr,   args=(proc,),              daemon=True).start()

            raw_queue = queue.Queue(maxsize=20)
            threading.Thread(target=_pipe_reader, args=(proc, raw_queue, read_size), daemon=True).start()

            last_influx_write = 0.0
            influx_interval   = 0.5  # write to InfluxDB at most twice per second

            while True:
                if config.snapshot()['generation'] != gen:
                    break

                try:
                    data = raw_queue.get(timeout=3)
                except queue.Empty:
                    logger.warning("No data from HackRF for 3 s — device stalled?")
                    break

                if data is None:
                    rc = proc.wait()
                    logger.warning(f"hackrf_transfer exited (code {rc})")
                    break

                psd_db = compute_spectrum(data, fft_size)
                if psd_db is None:
                    continue

                ts_ns      = time.time_ns()
                freq_step  = cfg['sample_rate'] / fft_size
                freq_start = cfg['center_freq'] - cfg['sample_rate'] / 2.0
                spectrum   = [
                    {
                        'freq_hz':    round(freq_start + i * freq_step),
                        'freq_mhz':   round((freq_start + i * freq_step) / 1e6, 4),
                        'power_dbfs': round(float(psd_db[i]), 2),
                    }
                    for i in range(fft_size)
                ]

                with _latest_lock:
                    _latest = {
                        'center_freq':      cfg['center_freq'],
                        'sample_rate':      cfg['sample_rate'],
                        'fft_size':         fft_size,
                        'timestamp':        ts_ns / 1e9,
                        'spectrum':         spectrum,
                        'peak_power_dbfs':  round(float(np.max(psd_db)), 2),
                        'peak_freq_hz':     round(freq_start + int(np.argmax(psd_db)) * freq_step),
                        'noise_floor_dbfs': round(float(np.percentile(psd_db, 10)), 2),
                    }

                now = time.time()
                if now - last_influx_write >= influx_interval:
                    write_to_influx(write_api, psd_db, cfg, ts_ns)
                    last_influx_write = now
                    with _psd_buffer_lock:
                        _psd_buffer.append((cfg['center_freq'], psd_db.copy()))

        except Exception as e:
            logger.error(f"Capture error: {e}")
        finally:
            if proc:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass

        time.sleep(1)


# ── API routes ──────────────────────────────────────────────────────────────

@app.route('/sdr/spectrum')
def api_spectrum():
    with _latest_lock:
        if not _latest:
            return jsonify([]), 200
        return jsonify(_latest.get('spectrum', []))


@app.route('/sdr/spectrum/average')
def api_spectrum_average():
    """Time-averaged spectrum (last ~60 s). Active frequencies sit above the noise floor.
    In sweep mode the latest full-band snapshot is returned directly — no averaging needed."""
    with _latest_lock:
        snap = dict(_latest)

    if not snap:
        return jsonify([]), 200

    # Sweep mode: return the latest sweep spectrum as-is
    if snap.get('sweep_mode'):
        return jsonify(snap.get('spectrum', []))

    # Normal mode: average buffered PSD frames for the current center frequency
    with _psd_buffer_lock:
        buf = list(_psd_buffer)

    center_freq = snap['center_freq']
    arrays = [psd for cf, psd in buf if cf == center_freq]
    if not arrays:
        # Buffer still warming up — fall back to live snapshot
        return jsonify(snap.get('spectrum', []))

    mean_psd   = np.mean(np.stack(arrays), axis=0)
    fft_size   = snap['fft_size']
    freq_step  = snap['sample_rate'] / fft_size
    freq_start = center_freq - snap['sample_rate'] / 2.0

    result = [
        {
            'freq_hz':    round(freq_start + i * freq_step),
            'freq_mhz':   round((freq_start + i * freq_step) / 1e6, 4),
            'power_dbfs': round(float(mean_psd[i]), 2),
        }
        for i in range(min(fft_size, len(mean_psd)))
    ]
    return jsonify(result)


@app.route('/sdr/spectrum/occupancy')
def api_spectrum_occupancy():
    """Channel occupancy: % of samples where each bin is active above the noise floor.
    ?threshold=<dB>  — margin above noise floor to count as active (default 10 dB)."""
    threshold_db = float(request.args.get('threshold', 10.0))

    with _latest_lock:
        snap = dict(_latest)

    if not snap or snap.get('sweep_mode'):
        return jsonify([]), 200

    with _psd_buffer_lock:
        buf = list(_psd_buffer)

    center_freq = snap['center_freq']
    arrays = [psd for cf, psd in buf if cf == center_freq]
    if not arrays:
        return jsonify([]), 200

    stack = np.stack(arrays)                          # (n_frames, fft_size)
    noise_floor = np.percentile(stack, 10)            # global 10th-pct as noise estimate
    active = stack > (noise_floor + threshold_db)
    occupancy = np.mean(active, axis=0) * 100.0       # percentage 0–100

    fft_size   = snap['fft_size']
    freq_step  = snap['sample_rate'] / fft_size
    freq_start = center_freq - snap['sample_rate'] / 2.0

    result = [
        {
            'freq_hz':       round(freq_start + i * freq_step),
            'freq_mhz':      round((freq_start + i * freq_step) / 1e6, 4),
            'occupancy_pct': round(float(occupancy[i]), 1),
        }
        for i in range(min(fft_size, len(occupancy)))
    ]
    return jsonify(result)


@app.route('/sdr/status')
def api_status():
    with _latest_lock:
        snap = dict(_latest)
    snap.pop('spectrum', None)
    snap['config'] = config.snapshot()
    return jsonify(snap)


@app.route('/sdr/tune', methods=['POST'])
def api_tune():
    data = request.get_json(force=True) or {}
    updates = {}

    if 'center_freq' in data:
        freq = int(data['center_freq'])
        if not (1_000_000 <= freq <= 6_000_000_000):
            return jsonify({'error': 'Frequency must be 1 MHz - 6 GHz'}), 400
        updates['center_freq'] = freq

    if 'sample_rate' in data:
        sr = int(data['sample_rate'])
        if not (2_000_000 <= sr <= 20_000_000):
            return jsonify({'error': 'Sample rate must be 2 - 20 MHz'}), 400
        updates['sample_rate'] = sr

    if 'lna_gain' in data:
        g = int(data['lna_gain'])
        if g not in (0, 8, 16, 24, 32, 40):
            return jsonify({'error': 'LNA gain must be 0/8/16/24/32/40 dB'}), 400
        updates['lna_gain'] = g

    if 'vga_gain' in data:
        g = int(data['vga_gain'])
        if not (0 <= g <= 62) or g % 2:
            return jsonify({'error': 'VGA gain must be 0-62 dB (even values)'}), 400
        updates['vga_gain'] = g

    if 'amp_enable' in data:
        updates['amp_enable'] = bool(data['amp_enable'])

    if 'sweep_mode' in data:
        updates['sweep_mode'] = bool(data['sweep_mode'])
        # Switching out of sweep mode also clears stale sweep spectrum
        if not updates['sweep_mode']:
            with _latest_lock:
                _latest = {}

    if not updates:
        return jsonify({'error': 'No valid fields provided'}), 400

    config.update(**updates)
    with _psd_buffer_lock:
        _psd_buffer.clear()
    logger.info(f"Retuning: {updates}")
    return jsonify({'status': 'ok', 'applied': updates})


@app.route('/sdr/config')
def api_config():
    return jsonify(config.snapshot())


@app.route('/control')
@app.route('/control/')
def control_page():
    return send_from_directory('static', 'index.html')


if __name__ == '__main__':
    t = threading.Thread(target=sdr_loop, daemon=True)
    t.start()
    app.run(host='0.0.0.0', port=5000, debug=False, threaded=True)
