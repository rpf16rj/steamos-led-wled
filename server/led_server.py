#!/usr/bin/env python3
"""SteamOS LED → WLED bridge.

Reads 100-byte snapshots from /dev/valve-leds-shim and forwards pixel data
to a WLED controller via the UDP realtime protocol (DRGB, port 21324).

Supports overlay layers:
  - Temperature: full-bar color based on CPU/GPU temp
  - Notifications: flash on Steam achievements/messages via DBus
  - Audio reactive: VU meter driven by PipeWire/PulseAudio
"""

import configparser
import glob
import math
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import json
import urllib.request

# ══════════════════════════════════════════════════════════════════
# Constants
# ══════════════════════════════════════════════════════════════════

SNAPSHOT_SIZE = 100
SRC_NUM_LEDS = 17
PIXELS_OFFSET = 32
PIXEL_SIZE = 4  # R, G, B, brightness
DEFAULT_DEVICE = "/dev/valve-leds-shim"
DEFAULT_CONF = "/etc/steamos-led-wled.conf"

# WLED UDP realtime protocol
WLED_UDP_PORT = 21324
WLED_DRGB_MODE = 2      # DRGB: sequential RGB for every LED
WLED_TIMEOUT_SEC = 2     # seconds before WLED reverts to normal mode

POLL_INTERVAL = 0.033    # ~30fps
DEVICE_REOPEN_INTERVAL = 2.0  # reopen device every 2s (not every frame)

# ══════════════════════════════════════════════════════════════════
# Global state
# ══════════════════════════════════════════════════════════════════

running = True
# Set while the system sleeps: the main loop stops sending so the bar stays dark.
suspended = threading.Event()
latest = None
num_output_leds = 8

# Overlay state
overlay_lock = threading.Lock()

# Temperature overlay
temp_overlay_enabled = False
temp_color = None
temp_blink = False
temp_blink_state = True
temp_last_read = 0.0
temp_current = 0.0
TEMP_READ_INTERVAL = 2.0
temp_threshold_warm = 65
temp_threshold_hot = 80

# Notification overlay
notif_overlay_enabled = False
notif_active = False
notif_color = (255, 215, 0)
notif_end_time = 0.0
NOTIF_DURATION = 3.5

# Audio overlay (VU meter)
audio_overlay_enabled = False
audio_level = 0.0
audio_peak = 0.0
audio_process = None
audio_mode = "gradient"      # gradient, solid, steam, pulse
audio_direction = "ltr"      # ltr, rtl, center
audio_color_low = (0, 255, 0)
audio_color_high = (255, 0, 0)
audio_solid_color = (0, 174, 239)

# Transition state
prev_overlay_frame = None
current_mode = "gamemode"
last_mode_change = 0.0


# ══════════════════════════════════════════════════════════════════
# Configuration
# ══════════════════════════════════════════════════════════════════

def load_config(path):
    """Load configuration from .conf file, returning a dict of settings."""
    defaults = {
        "wled_host": "",
        "wled_port": str(WLED_UDP_PORT),
        "num_leds": "8",
        "device": DEFAULT_DEVICE,
        "temp_overlay": "true",
        "notify_overlay": "true",
        "audio_overlay": "true",
        "wled_power_control": "true",
        "temp_threshold_warm": "65",
        "temp_threshold_hot": "80",
        "audio_mode": "gradient",
        "audio_direction": "ltr",
        "audio_color_low": "0,255,0",
        "audio_color_high": "255,0,0",
        "audio_solid_color": "0,174,239",
        "sleep_glow": "true",
        "sleep_color": "255,130,30",
        "sleep_brightness": "64",
        "kyty_white": "true",
    }
    cfg = configparser.ConfigParser()
    cfg.read_dict({"steamos-led-wled": defaults})
    if os.path.isfile(path):
        cfg.read(path)
    section = "steamos-led-wled"
    def parse_color(val):
        parts = val.split(",")
        return tuple(int(p.strip()) for p in parts[:3])

    return {
        "wled_host": cfg.get(section, "wled_host"),
        "wled_port": cfg.getint(section, "wled_port"),
        "num_leds": cfg.getint(section, "num_leds"),
        "device": cfg.get(section, "device"),
        "temp_overlay": cfg.getboolean(section, "temp_overlay"),
        "notify_overlay": cfg.getboolean(section, "notify_overlay"),
        "audio_overlay": cfg.getboolean(section, "audio_overlay"),
        "wled_power_control": cfg.getboolean(section, "wled_power_control"),
        "temp_threshold_warm": cfg.getfloat(section, "temp_threshold_warm"),
        "temp_threshold_hot": cfg.getfloat(section, "temp_threshold_hot"),
        "audio_mode": cfg.get(section, "audio_mode"),
        "audio_direction": cfg.get(section, "audio_direction"),
        "audio_color_low": parse_color(cfg.get(section, "audio_color_low")),
        "audio_color_high": parse_color(cfg.get(section, "audio_color_high")),
        "audio_solid_color": parse_color(cfg.get(section, "audio_solid_color")),
        "sleep_glow": cfg.getboolean(section, "sleep_glow"),
        "sleep_color": parse_color(cfg.get(section, "sleep_color")),
        "sleep_brightness": max(1, min(255, cfg.getint(section, "sleep_brightness"))),
        "kyty_white": cfg.getboolean(section, "kyty_white"),
    }


# ══════════════════════════════════════════════════════════════════
# WLED UDP sender
# ══════════════════════════════════════════════════════════════════

class WLEDUdpSender:
    """Send pixel data to WLED via UDP DRGB protocol."""

    def __init__(self, host, port=WLED_UDP_PORT):
        self.host = host
        self.port = port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)

    def send_pixels(self, pixels):
        """Send a list of (r, g, b) tuples as a DRGB packet.

        DRGB format:
          byte 0: protocol (2 = DRGB)
          byte 1: timeout in seconds
          byte 2+n*3: R value for LED n
          byte 3+n*3: G value for LED n
          byte 4+n*3: B value for LED n
        """
        self.last = list(pixels)
        packet = bytearray(2 + len(pixels) * 3)
        packet[0] = WLED_DRGB_MODE
        packet[1] = WLED_TIMEOUT_SEC
        for i, (r, g, b) in enumerate(pixels):
            off = 2 + i * 3
            packet[off + 0] = r & 0xFF
            packet[off + 1] = g & 0xFF
            packet[off + 2] = b & 0xFF
        try:
            self.sock.sendto(packet, (self.host, self.port))
            return True
        except OSError as e:
            print(f"WLED UDP send error: {e}", file=sys.stderr)
            return False

    def close(self):
        self.sock.close()


# ══════════════════════════════════════════════════════════════════
# WLED HTTP control (power on/off)
# ══════════════════════════════════════════════════════════════════

class WLEDHttpControl:
    """Control WLED power state via HTTP API."""

    def __init__(self, host):
        self.base_url = f"http://{host}"

    def power_on(self):
        def _do_power_on():
            try:
                urllib.request.urlopen(
                    f"{self.base_url}/win&T=1", timeout=2
                ).read()
                print("WLED: powered on", file=sys.stderr)
            except Exception as e:
                print(f"WLED power on failed: {e}", file=sys.stderr)
        threading.Thread(target=_do_power_on, daemon=True).start()

    def power_on_sync(self, attempts=10):
        """Power on and wait for it (after resume the network may need a few seconds)."""
        for _ in range(attempts):
            try:
                urllib.request.urlopen(f"{self.base_url}/win&T=1", timeout=2).read()
                print("WLED: powered on", file=sys.stderr)
                return True
            except Exception:
                time.sleep(0.5)
        print("WLED power on failed after resume", file=sys.stderr)
        return False

    def _json(self, body=None):
        url = f"{self.base_url}/json/state"
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=2) as r:
            return json.loads(r.read() or b"{}")

    def arm_rest(self, color, brightness, attempts=20):
        """Arms the rest-mode look ahead of any sleep: segment 0 becomes a static (Solid)
        color, which WLED shows by itself as soon as the realtime stream stops (its
        timeout). NetworkManager takes the network down the moment a sleep is requested,
        so nothing can be sent to WLED then: this runs while the network is up (at start
        and after each wake-up). While the stream runs it changes nothing visible.

        `brightness` (0-255) is how bright the rest color looks; WLED's master brightness
        is left alone (it also scales the Steam mirror) and the color is scaled to match.
        Returns the color as sent (what the bar shows while asleep), or None."""
        for _ in range(attempts):
            try:
                master = int(self._json().get("bri") or 255)
                k = min(1.0, brightness / max(master, 1))
                col = [int(round(c * k)) for c in color]
                self._json({"seg": [{"id": 0, "fx": 0, "col": [col, [0, 0, 0], [0, 0, 0]]}]})
                print(f"WLED: rest look armed, {tuple(col)} at master {master}", file=sys.stderr)
                return tuple(col)
            except Exception:
                time.sleep(1.0)
        print("WLED: rest look not armed (no answer)", file=sys.stderr)
        return None

    def get_bri(self, attempts=1):
        """WLED's master brightness, or None (retries while the network comes back)."""
        for i in range(attempts):
            try:
                return int(self._json().get("bri"))
            except Exception:
                if i + 1 < attempts:
                    time.sleep(0.5)
        return None

    def power_off(self):
        try:
            urllib.request.urlopen(
                f"{self.base_url}/win&T=0", timeout=2
            ).read()
            print("WLED: powered off", file=sys.stderr)
        except Exception as e:
            print(f"WLED power off failed: {e}", file=sys.stderr)


# ══════════════════════════════════════════════════════════════════
# Snapshot processing
# ══════════════════════════════════════════════════════════════════

def read_snapshot(led_fd):
    try:
        data = os.read(led_fd, SNAPSHOT_SIZE)
    except OSError:
        return None
    if len(data) != SNAPSHOT_SIZE:
        return None
    return data


def remap_snapshot(data, out_leds):
    """Remap 17 source LEDs to out_leds by averaging pixel blocks."""
    if out_leds >= SRC_NUM_LEDS:
        return data

    header = bytearray(data[:PIXELS_OFFSET])
    pixels_out = bytearray(out_leds * PIXEL_SIZE)

    for i in range(out_leds):
        start = i * SRC_NUM_LEDS / out_leds
        end = (i + 1) * SRC_NUM_LEDS / out_leds

        r_sum, g_sum, b_sum, br_sum = 0.0, 0.0, 0.0, 0.0
        weight_total = 0.0

        j = int(start)
        while j < end and j < SRC_NUM_LEDS:
            lo = max(start, j)
            hi = min(end, j + 1)
            w = hi - lo

            off = PIXELS_OFFSET + j * PIXEL_SIZE
            r_sum += data[off + 0] * w
            g_sum += data[off + 1] * w
            b_sum += data[off + 2] * w
            br_sum += data[off + 3] * w
            weight_total += w
            j += 1

        if weight_total > 0:
            pixels_out[i * PIXEL_SIZE + 0] = int(r_sum / weight_total + 0.5)
            pixels_out[i * PIXEL_SIZE + 1] = int(g_sum / weight_total + 0.5)
            pixels_out[i * PIXEL_SIZE + 2] = int(b_sum / weight_total + 0.5)
            pixels_out[i * PIXEL_SIZE + 3] = int(br_sum / weight_total + 0.5)

    padding = bytearray((SRC_NUM_LEDS - out_leds) * PIXEL_SIZE)
    return bytes(header + pixels_out + padding)


def extract_pixels(snapshot, num_leds):
    """Extract (r, g, b) tuples from snapshot, applying per-LED brightness."""
    pixels = []
    brightness_scale = snapshot[26] / 255.0 if len(snapshot) > 26 else 1.0
    for i in range(num_leds):
        off = PIXELS_OFFSET + i * PIXEL_SIZE
        r = snapshot[off + 0]
        g = snapshot[off + 1]
        b = snapshot[off + 2]
        br = snapshot[off + 3] / 255.0
        factor = br * brightness_scale
        pixels.append((
            int(r * factor),
            int(g * factor),
            int(b * factor),
        ))
    return pixels


# ══════════════════════════════════════════════════════════════════
# Temperature overlay
# ══════════════════════════════════════════════════════════════════

def get_max_temperature():
    """Read max temperature from thermal zones and GPU."""
    temps = []
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(path) as f:
                temps.append(int(f.read().strip()) / 1000.0)
        except (OSError, ValueError):
            pass
    for path in glob.glob("/sys/class/drm/card*/device/hwmon/hwmon*/temp1_input"):
        try:
            with open(path) as f:
                temps.append(int(f.read().strip()) / 1000.0)
        except (OSError, ValueError):
            pass
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
            timeout=2, stderr=subprocess.DEVNULL
        )
        for line in out.decode().strip().split('\n'):
            temps.append(float(line))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return max(temps) if temps else None


def temp_to_color(temp):
    if temp < temp_threshold_warm:
        return None, False
    elif temp >= temp_threshold_hot:
        return (255, 0, 0), True
    else:
        t = (temp - temp_threshold_warm) / (temp_threshold_hot - temp_threshold_warm)
        r = 255
        g = int(255 * (1 - t))
        return (r, g, 0), False


def update_temperature():
    global temp_color, temp_blink, temp_last_read, temp_current
    now = time.time()
    if now - temp_last_read < TEMP_READ_INTERVAL:
        return
    temp_last_read = now
    temp = get_max_temperature()
    if temp is None:
        temp_color = None
        temp_current = 0.0
        return
    temp_current = temp
    temp_color, temp_blink = temp_to_color(temp)


# ══════════════════════════════════════════════════════════════════
# Notification overlay (DBus)
# ══════════════════════════════════════════════════════════════════

def start_notification_listener():
    global notif_active, notif_end_time, notif_color

    try:
        import dbus
        from dbus.mainloop.glib import DBusGMainLoop
        from gi.repository import GLib
    except ImportError:
        print("dbus-python not available, notification overlay disabled", file=sys.stderr)
        return

    def on_notification(bus_name, replaces_id, app_icon, summary, body, actions, hints, expire_timeout):
        global notif_active, notif_end_time, notif_color
        with overlay_lock:
            summary_lower = summary.lower() if summary else ""
            if "achievement" in summary_lower or "conquista" in summary_lower:
                notif_color = (255, 215, 0)
            else:
                notif_color = (0, 120, 255)
            notif_active = True
            notif_end_time = time.time() + NOTIF_DURATION

    def dbus_thread():
        DBusGMainLoop(set_as_default=True)
        waiting_logged = False
        while running:
            try:
                bus = dbus.SessionBus()
                bus.add_signal_receiver(
                    on_notification,
                    dbus_interface="org.freedesktop.Notifications",
                    signal_name="Notify",
                    bus_name="org.freedesktop.Notifications",
                    path="/org/freedesktop/Notifications"
                )
                print("Notifications: connected to session DBus", file=sys.stderr)
                loop = GLib.MainLoop()
                while running:
                    loop.get_context().iteration(True)
                return
            except Exception:
                if not waiting_logged:
                    print("Notifications: waiting for user session DBus", file=sys.stderr)
                    waiting_logged = True
                time.sleep(5)

    t = threading.Thread(target=dbus_thread, daemon=True)
    t.start()


# ══════════════════════════════════════════════════════════════════
# Audio reactive overlay
# ══════════════════════════════════════════════════════════════════

def start_audio_monitor():
    global audio_process

    def find_default_sink_id():
        try:
            out = subprocess.check_output(
                ["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"],
                timeout=2, stderr=subprocess.DEVNULL
            ).decode()
            for line in out.split('\n'):
                if 'id' in line and 'object.id' not in line:
                    parts = line.strip().split()
                    for i, p in enumerate(parts):
                        if p == 'id':
                            return parts[i + 1].rstrip(',')
            out2 = subprocess.check_output(
                ["wpctl", "status"], timeout=2, stderr=subprocess.DEVNULL
            ).decode()
            for line in out2.split('\n'):
                if '*' in line and 'vol:' in line:
                    parts = line.strip().lstrip('*').strip().split('.')
                    return parts[0].strip()
        except (OSError, subprocess.SubprocessError, IndexError, ValueError):
            pass
        return None

    def audio_thread():
        global audio_level, audio_peak, audio_process
        rate = 48000
        samples_per_update = rate // 50
        chunk_bytes = samples_per_update * 2
        waiting_logged = False

        while running:
            sink_id = find_default_sink_id()
            if not sink_id:
                if not waiting_logged:
                    print("Audio: waiting for PipeWire default sink", file=sys.stderr)
                    waiting_logged = True
                time.sleep(5)
                continue

            try:
                audio_process = subprocess.Popen(
                    ["pw-record", "--target", sink_id,
                     "-P", "{ stream.capture.sink = true }",
                     "--rate", str(rate), "--channels", "1", "--format", "s16", "-"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
                )
                header = audio_process.stdout.read(44)
                if len(header) < 44:
                    raise RuntimeError("incomplete WAV header")

                print(f"Audio: using pw-record on sink {sink_id} at {rate}Hz", file=sys.stderr)
                waiting_logged = False

                while running and audio_process.poll() is None:
                    data = audio_process.stdout.read(chunk_bytes)
                    if len(data) < 2:
                        break
                    n_samples = len(data) // 2
                    samples = struct.unpack(f'<{n_samples}h', data[:n_samples * 2])
                    rms = (sum(s * s for s in samples) / n_samples) ** 0.5
                    level = min(rms / 32768.0 * 6.0, 1.0)
                    with overlay_lock:
                        audio_level = audio_level * 0.3 + level * 0.7
                        if level > audio_peak:
                            audio_peak = level
                        else:
                            audio_peak = max(0.0, audio_peak - 0.03)
            except (OSError, RuntimeError) as e:
                print(f"Audio: capture unavailable ({e}), retrying", file=sys.stderr)
            finally:
                if audio_process and audio_process.poll() is None:
                    audio_process.terminate()
                audio_process = None
                with overlay_lock:
                    audio_level = 0.0
                    audio_peak = 0.0

            if running:
                time.sleep(5)

    t = threading.Thread(target=audio_thread, daemon=True)
    t.start()


# ══════════════════════════════════════════════════════════════════
# Overlay application
# ══════════════════════════════════════════════════════════════════

OFFSET_ENABLED = 24
OFFSET_EFFECT = 25
OFFSET_BRIGHTNESS_SCALE = 26
EFFECT_MANUAL = 1


def force_manual_mode(data, preserve_brightness=True):
    data[OFFSET_ENABLED] = 1
    data[OFFSET_EFFECT] = EFFECT_MANUAL
    if not preserve_brightness:
        data[OFFSET_BRIGHTNESS_SCALE] = 255


def render_vu_meter(data, out_leds, level, peak):
    force_manual_mode(data)
    lit_count = level * out_leds
    peak_led = int(peak * (out_leds - 1))

    for i in range(out_leds):
        off = PIXELS_OFFSET + i * PIXEL_SIZE

        # Map LED position based on direction
        if audio_direction == "rtl":
            vi = i
        elif audio_direction == "center":
            mid = (out_leds - 1) / 2.0
            vi = (out_leds - 1) - int(abs(i - mid) * 2)
            vi = max(0, vi)
        else:  # ltr (default)
            vi = (out_leds - 1) - i

        t = vi / max(out_leds - 1, 1)

        # Determine color based on mode
        if audio_mode == "solid":
            r, g, b = audio_solid_color
        elif audio_mode == "steam":
            r, g, b = Steam_BLUE
        elif audio_mode == "pulse":
            # All LEDs same color, brightness pulses with level
            r, g, b = audio_solid_color
            if vi < int(lit_count):
                br = int(255 * min(1.0, level * 1.5))
            elif vi == peak_led and peak > 0.05:
                br = 180
            else:
                br = int(255 * level * 0.3)
            data[off + 0] = r
            data[off + 1] = g
            data[off + 2] = b
            data[off + 3] = br
            continue
        else:  # gradient (default)
            if t < 0.5:
                r = int(audio_color_low[0] * (1 - t * 2) + audio_color_high[0] * (t * 2))
                g = int(audio_color_low[1] * (1 - t * 2) + audio_color_high[1] * (t * 2))
                b = int(audio_color_low[2] * (1 - t * 2) + audio_color_high[2] * (t * 2))
            else:
                tt = (t - 0.5) * 2
                r = int(audio_color_high[0] * tt + audio_color_low[0] * (1 - tt))
                g = int(audio_color_high[1] * tt + audio_color_low[1] * (1 - tt))
                b = int(audio_color_high[2] * tt + audio_color_low[2] * (1 - tt))

        # Determine brightness based on level
        if vi < int(lit_count):
            br = 255
        elif vi < lit_count + 1 and lit_count > 0:
            br = int(255 * (lit_count - int(lit_count)))
        elif vi == peak_led and peak > 0.05:
            br = 180
        else:
            br = 0

        data[off + 0] = r
        data[off + 1] = g
        data[off + 2] = b
        data[off + 3] = br


def blend_frames(frame_a, frame_b, factor, out_leds):
    result = bytearray(frame_a)
    result[:PIXELS_OFFSET] = frame_b[:PIXELS_OFFSET]
    for i in range(out_leds):
        off = PIXELS_OFFSET + i * PIXEL_SIZE
        for c in range(PIXEL_SIZE):
            a = frame_a[off + c]
            b = frame_b[off + c]
            result[off + c] = int(a + (b - a) * factor)
    return bytes(result)


def apply_overlays(snapshot, out_leds):
    global notif_active, temp_blink_state
    global prev_overlay_frame, current_mode, last_mode_change

    data = bytearray(snapshot)
    now = time.time()

    with overlay_lock:
        # Priority 1: Notification flash
        if notif_overlay_enabled and notif_active:
            if now > notif_end_time:
                notif_active = False
            else:
                force_manual_mode(data)
                flash_on = int((now - (notif_end_time - NOTIF_DURATION)) / 0.2) % 2 == 0
                br = 255 if flash_on else 80
                r, g, b = notif_color
                for i in range(out_leds):
                    off = PIXELS_OFFSET + i * PIXEL_SIZE
                    data[off + 0] = r
                    data[off + 1] = g
                    data[off + 2] = b
                    data[off + 3] = br
                new_mode = "notif"
                if current_mode != new_mode:
                    last_mode_change = now
                    current_mode = new_mode
                    prev_overlay_frame = snapshot
                return bytes(data)

        has_audio = audio_overlay_enabled and audio_level > 0.02
        has_temp = temp_overlay_enabled and temp_color is not None

        # Determine new mode
        if has_audio and has_temp:
            new_mode = "vu+temp"
        elif has_audio:
            new_mode = "vu"
        elif has_temp:
            new_mode = "temp"
        else:
            new_mode = "gamemode"

        # Audio VU meter
        if has_audio:
            vu_leds = out_leds - 2 if has_temp else out_leds
            render_vu_meter(data, vu_leds, audio_level, audio_peak)

        # Temperature indicator: all LEDs with gradient
        if has_temp:
            force_manual_mode(data)
            r, g, b = temp_color
            if temp_blink:
                temp_blink_state = int(now * 4) % 2 == 0
                br = 255 if temp_blink_state else 0
            else:
                br = 255
            # Calculate gradient factor: 0 at warm threshold, 1 at hot threshold
            if temp_current >= temp_threshold_hot:
                t_factor = 1.0
            elif temp_current >= temp_threshold_warm:
                t_factor = (temp_current - temp_threshold_warm) / (temp_threshold_hot - temp_threshold_warm)
            else:
                t_factor = 0.0
            # All LEDs get temp color with brightness gradient from center
            for i in range(out_leds):
                off = PIXELS_OFFSET + i * PIXEL_SIZE
                # LEDs closer to center are brighter, edges fade slightly
                mid = (out_leds - 1) / 2.0
                dist_factor = 1.0 - (abs(i - mid) / max(mid, 1)) * 0.3
                data[off + 0] = r
                data[off + 1] = g
                data[off + 2] = b
                data[off + 3] = int(br * dist_factor)

        # Crossfade on mode transition
        if current_mode != new_mode:
            prev_overlay_frame = latest if latest else snapshot
            last_mode_change = now
            current_mode = new_mode

        if prev_overlay_frame and (now - last_mode_change) < 0.3:
            progress = min((now - last_mode_change) / 0.3, 1.0)
            target = bytes(data)
            return blend_frames(prev_overlay_frame, target, progress, out_leds)
        else:
            prev_overlay_frame = None

        if has_audio or has_temp:
            return bytes(data)

    return bytes(data)


# ══════════════════════════════════════════════════════════════════
# Boot / Shutdown / Suspend animations
# ══════════════════════════════════════════════════════════════════

Steam_BLUE = (0, 174, 239)   # Steam Deck blue
Steam_WHITE = (200, 220, 255) # Soft white

ANIM_FPS = 60


def ease_in_out_cubic(t):
    """Smooth ease-in-out cubic interpolation."""
    if t < 0.5:
        return 4 * t * t * t
    return 1 - ((-2 * t + 2) ** 3) / 2


def ease_out_cubic(t):
    """Decelerating ease-out."""
    return 1 - (1 - t) ** 3


def smooth_edge(dist, reach, softness=0.8):
    """Anti-alias the sweep edge: full brightness inside, smooth fade at edge."""
    if dist <= reach - softness:
        return 1.0
    elif dist <= reach:
        return 1.0 - (dist - (reach - softness)) / softness
    return 0.0


def anim_boot(wled, num_leds, duration=1.8):
    """Boot animation: LEDs sweep on from center outward, then pulse."""
    print("Playing boot animation", file=sys.stderr)
    fps = ANIM_FPS
    mid = num_leds / 2.0

    # Phase 1: sweep from center (1.0s) with easing
    sweep_frames = int(1.0 * fps)
    for f in range(sweep_frames):
        t = f / max(sweep_frames - 1, 1)
        progress = ease_in_out_cubic(t)
        reach = progress * mid
        pixels = []
        for i in range(num_leds):
            dist = abs(i - mid + 0.5)
            edge = smooth_edge(dist, reach, softness=1.0)
            fade = edge * (1.0 - (dist / mid) * 0.3)
            r = int(Steam_BLUE[0] * fade)
            g = int(Steam_BLUE[1] * fade)
            b = int(Steam_BLUE[2] * fade)
            pixels.append((r, g, b))
        wled.send_pixels(pixels)
        time.sleep(1.0 / fps)

    # Phase 2: pulse bright then settle (0.8s) with ease-out
    pulse_frames = int(0.8 * fps)
    for f in range(pulse_frames):
        t = f / max(pulse_frames - 1, 1)
        # Smooth pulse: rise fast, fall slow
        brightness = 1.0 + 0.6 * math.sin(t * math.pi) * ease_out_cubic(1.0 - t)
        pixels = []
        for i in range(num_leds):
            r = min(255, int(Steam_BLUE[0] * brightness))
            g = min(255, int(Steam_BLUE[1] * brightness))
            b = min(255, int(Steam_BLUE[2] * brightness))
            pixels.append((r, g, b))
        wled.send_pixels(pixels)
        time.sleep(1.0 / fps)

    # Phase 3: hold LEDs on at steady blue until main loop takes over
    hold_pixels = [(Steam_BLUE[0], Steam_BLUE[1], Steam_BLUE[2]) for _ in range(num_leds)]
    wled.send_pixels(hold_pixels)


def anim_shutdown(wled, num_leds, duration=1.5):
    """Shutdown animation: LEDs fade out from edges to center, then off."""
    print("Playing shutdown animation", file=sys.stderr)
    fps = ANIM_FPS
    frames = int(duration * fps)
    mid = num_leds / 2.0

    for f in range(frames):
        t = f / max(frames - 1, 1)
        progress = ease_in_out_cubic(t)
        # Shrink lit area from edges to center
        reach = mid * (1.0 - progress)
        overall_fade = 1.0 - progress * 0.5
        pixels = []
        for i in range(num_leds):
            dist = abs(i - mid + 0.5)
            edge = smooth_edge(dist, reach, softness=1.0)
            fade = overall_fade * edge * (1.0 - (dist / mid) * 0.3)
            r = int(Steam_BLUE[0] * fade)
            g = int(Steam_BLUE[1] * fade)
            b = int(Steam_BLUE[2] * fade)
            pixels.append((r, g, b))
        wled.send_pixels(pixels)
        time.sleep(1.0 / fps)

    # Final: all off
    wled.send_pixels([(0, 0, 0)] * num_leds)


def anim_suspend(wled, num_leds, duration=1.5):
    """Sleep animation: the same edges-to-center fade as shutdown, ending dark."""
    print("Playing suspend animation", file=sys.stderr)
    anim_shutdown(wled, num_leds, duration)


def anim_fade(wled, start, end, duration):
    """Cross-fade between two frames (lists of (r, g, b) of the same length)."""
    frames = max(int(duration * ANIM_FPS), 2)
    for f in range(frames):
        t = ease_in_out_cubic(f / (frames - 1))
        if wled.send_pixels([tuple(int(a + (b - a) * t) for a, b in zip(p, q))
                             for p, q in zip(start, end)]) is False:
            return False
        time.sleep(1.0 / ANIM_FPS)
    return True


def anim_glow_out(wled, num_leds, color, duration=1.0):
    """Wake-up: the rest color fades out before the wake animation."""
    anim_fade(wled, [tuple(color)] * num_leds, [(0, 0, 0)] * num_leds, duration)


MIRROR_FADE_IN = 0.8  # seconds
PS5_BLUE = (0, 100, 255)
PS5_WHITE = (255, 255, 255)


def anim_ps5_start(wled, num_leds):
    """PS5-style game start: what the bar shows fades out, then it lights blue,
    pulses once and fades to white."""
    print("Playing PS5 start animation (Kyty)", file=sys.stderr)
    fps = ANIM_FPS
    last = getattr(wled, "last", None)
    if last and len(last) == num_leds:
        anim_fade(wled, last, [(0, 0, 0)] * num_leds, 0.5)
    def frame(col, k):
        wled.send_pixels([tuple(int(c * k) for c in col)] * num_leds)
        time.sleep(1.0 / fps)
    for f in range(int(0.6 * fps)):                       # blue fades in
        frame(PS5_BLUE, ease_out_cubic(f / max(int(0.6 * fps) - 1, 1)))
    for f in range(int(0.8 * fps)):                       # one soft pulse
        frame(PS5_BLUE, 1.0 - 0.45 * math.sin(math.pi * f / max(int(0.8 * fps) - 1, 1)))
    n = int(1.0 * fps)
    for f in range(n):                                    # blue -> white
        t = ease_in_out_cubic(f / max(n - 1, 1))
        col = tuple(int(b + (w - b) * t) for b, w in zip(PS5_BLUE, PS5_WHITE))
        frame(col, 1.0)


def kyty_running():
    """True while KytyPS5-Native's emulator process runs."""
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                with open(f"/proc/{pid}/comm") as f:
                    if f.read().strip() == "kyty_emulator":
                        return True
            except OSError:
                pass
    return False


def anim_resume(wled, num_leds, duration=1.0):
    """Resume animation: quick sweep back on."""
    print("Playing resume animation", file=sys.stderr)
    fps = ANIM_FPS
    frames = int(duration * fps)
    mid = num_leds / 2.0
    for f in range(frames):
        t = f / max(frames - 1, 1)
        progress = ease_out_cubic(t)
        reach = progress * mid
        pixels = []
        for i in range(num_leds):
            dist = abs(i - mid + 0.5)
            edge = smooth_edge(dist, reach, softness=1.0)
            fade = edge * progress
            r = int(Steam_BLUE[0] * fade)
            g = int(Steam_BLUE[1] * fade)
            b = int(Steam_BLUE[2] * fade)
            pixels.append((r, g, b))
        wled.send_pixels(pixels)
        time.sleep(1.0 / fps)
    # Hold the full bar until the main loop mirrors Steam again
    wled.send_pixels([Steam_BLUE] * num_leds)


def start_suspend_monitor(wled, num_leds, wled_http=None, glow_http=None,
                          glow_color=(255, 130, 30), glow_bri=64):
    """Sleep/wake animations from systemd-logind's PrepareForSleep.

    A "delay" inhibitor lock holds the sleep until the animation has played and
    WLED is powered off (logind waits up to InhibitDelayMaxSec, 5 s by default);
    without it the system could sleep mid-animation with the bar left on. While
    asleep the main loop sends nothing; on wake WLED is powered on, the wake
    animation plays and the bar goes back to mirroring Steam.
    """
    def logind_thread():
        try:
            import dbus
            from dbus.mainloop.glib import DBusGMainLoop
            from gi.repository import GLib
        except ImportError:
            print("dbus-python not available, suspend/resume animations disabled",
                  file=sys.stderr)
            return

        DBusGMainLoop(set_as_default=True)
        lock = {"fd": None}
        rest = {"color": None}

        def arm():
            rest["color"] = glow_http.arm_rest(glow_color, glow_bri) or rest["color"]

        if glow_http:
            threading.Thread(target=arm, daemon=True).start()

        def take_lock(manager):
            if lock["fd"] is not None:
                return
            try:
                fd = manager.Inhibit("sleep", "steamos-led-wled",
                                     "LED bar sleep animation", "delay")
                lock["fd"] = fd.take()
            except Exception as e:
                print(f"Sleep inhibitor not available ({e}); animation is best-effort",
                      file=sys.stderr)

        def release_lock():
            if lock["fd"] is not None:
                try:
                    os.close(lock["fd"])
                except OSError:
                    pass
                lock["fd"] = None

        try:
            bus = dbus.SystemBus()
            manager = dbus.Interface(
                bus.get_object("org.freedesktop.login1", "/org/freedesktop/login1"),
                "org.freedesktop.login1.Manager")
            take_lock(manager)

            def on_prepare_for_sleep(going_sleep):
                if going_sleep:
                    suspended.set()
                    try:
                        if glow_http:
                            # The rest look is armed in WLED already; the network is going down
                            # right now (NetworkManager), so this fade reaches WLED only while it
                            # lasts. Once the stream stops WLED shows the armed orange by itself.
                            target = rest["color"] or tuple(int(c * glow_bri / 255) for c in glow_color)
                            last = getattr(wled, "last", None) or [(0, 0, 0)] * num_leds
                            anim_fade(wled, last, [target] * num_leds, 1.0)
                        else:
                            anim_suspend(wled, num_leds)
                            if wled_http:
                                wled_http.power_off()
                    finally:
                        release_lock()
                else:
                    try:
                        kyty = kyty_running()
                        if glow_http:
                            # The network needs a moment after the wake-up: wait for WLED, then
                            # fade the orange out (to white if a PS5 game is still running).
                            glow_http.get_bri(attempts=20)
                            target = rest["color"] or tuple(int(c * glow_bri / 255) for c in glow_color)
                            end = [PS5_WHITE if kyty else (0, 0, 0)] * num_leds
                            anim_fade(wled, [target] * num_leds, end, 1.0 if not kyty else 1.5)
                            threading.Thread(target=arm, daemon=True).start()
                        if wled_http:
                            wled_http.power_on_sync()
                        if not kyty:
                            anim_resume(wled, num_leds)
                    finally:
                        suspended.clear()
                        take_lock(manager)

            bus.add_signal_receiver(
                on_prepare_for_sleep,
                signal_name="PrepareForSleep",
                dbus_interface="org.freedesktop.login1.Manager",
                bus_name="org.freedesktop.login1",
                path="/org/freedesktop/login1"
            )
            print("Suspend/resume monitor: connected to systemd-logind",
                  file=sys.stderr)
            loop = GLib.MainLoop()
            while running:
                loop.get_context().iteration(True)
        except Exception as e:
            print(f"Suspend monitor error: {e}", file=sys.stderr)

    t = threading.Thread(target=logind_thread, daemon=True)
    t.start()


# ══════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════

_wled_instance = None
_wled_http_instance = None
_num_leds_instance = 0


def shutdown_handler(signum, frame):
    global running
    print(f"Received signal {signum}, shutting down", file=sys.stderr)
    running = False
    # Play shutdown animation before exiting
    if _wled_instance:
        anim_shutdown(_wled_instance, _num_leds_instance)
    # Power off WLED after shutdown animation
    if _wled_http_instance:
        _wled_http_instance.power_off()


def main():
    global latest, running, num_output_leds
    global temp_overlay_enabled, notif_overlay_enabled, audio_overlay_enabled
    global temp_threshold_warm, temp_threshold_hot
    global audio_mode, audio_direction, audio_color_low, audio_color_high, audio_solid_color

    # Load config
    conf_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CONF
    cfg = load_config(conf_path)

    if not cfg["wled_host"]:
        print("ERROR: wled_host not set in config. Run install.sh first.", file=sys.stderr)
        sys.exit(1)

    num_output_leds = max(1, min(cfg["num_leds"], SRC_NUM_LEDS))
    temp_overlay_enabled = cfg["temp_overlay"]
    notif_overlay_enabled = cfg["notify_overlay"]
    audio_overlay_enabled = cfg["audio_overlay"]
    temp_threshold_warm = cfg["temp_threshold_warm"]
    temp_threshold_hot = cfg["temp_threshold_hot"]
    audio_mode = cfg["audio_mode"]
    audio_direction = cfg["audio_direction"]
    audio_color_low = cfg["audio_color_low"]
    audio_color_high = cfg["audio_color_high"]
    audio_solid_color = cfg["audio_solid_color"]

    # Open LED device
    device = cfg["device"]
    try:
        led_fd = os.open(device, os.O_RDONLY)
    except OSError as e:
        print(f"ERROR: Cannot open {device}: {e}", file=sys.stderr)
        sys.exit(1)

    # Create WLED UDP sender
    global _wled_instance, _wled_http_instance, _num_leds_instance
    wled = WLEDUdpSender(cfg["wled_host"], cfg["wled_port"])
    _wled_instance = wled
    _num_leds_instance = num_output_leds

    # Create WLED HTTP controller for power on/off
    wled_http = None
    if cfg["wled_power_control"]:
        wled_http = WLEDHttpControl(cfg["wled_host"])
        _wled_http_instance = wled_http

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)

    # Power on WLED and play boot animation
    if wled_http:
        wled_http.power_on()
    anim_boot(wled, num_output_leds)

    # Start overlay threads
    overlays_active = []
    if temp_overlay_enabled:
        overlays_active.append("temp")
    if notif_overlay_enabled:
        start_notification_listener()
        overlays_active.append("notify")
    if audio_overlay_enabled:
        start_audio_monitor()
        overlays_active.append("audio")

    # Start suspend/resume monitor
    glow_http = WLEDHttpControl(cfg["wled_host"]) if cfg["sleep_glow"] else None
    start_suspend_monitor(wled, num_output_leds, wled_http, glow_http,
                          cfg["sleep_color"], cfg["sleep_brightness"])
    overlays_active.append("suspend")

    overlays_str = ", ".join(overlays_active) if overlays_active else "none"
    print(f"WLED bridge started: {cfg['wled_host']}:{cfg['wled_port']} (UDP), "
          f"{num_output_leds} LEDs, overlays: {overlays_str}",
          file=sys.stderr)

    # Import effect renderer
    import steam_effects

    # Initial snapshot
    last_raw_snap = read_snapshot(led_fd)
    if last_raw_snap:
        latest = last_raw_snap
    else:
        # Keep LEDs blue from boot animation until real data arrives
        latest = None  # will be set on first valid snapshot

    last_send = 0.0
    effect_start_time = time.time()
    last_effect_id = None

    last_reopen = time.time()

    kyty_white = cfg["kyty_white"]
    kyty_active = False
    last_kyty_check = 0.0
    white_pixels = [PS5_WHITE] * num_output_leds
    fade_in_until = 0.0  # after Kyty: Steam's colors fade back in from black

    while running:
        if suspended.is_set():
            time.sleep(POLL_INTERVAL)
            continue
        # PS5 look while a Kyty game runs: blue -> white, then white until it closes
        if kyty_white and time.time() - last_kyty_check >= 1.0:
            last_kyty_check = time.time()
            now_running = kyty_running()
            if now_running and not kyty_active:
                anim_ps5_start(wled, num_output_leds)
            elif kyty_active and not now_running:
                print("Kyty closed: back to Steam's LEDs", file=sys.stderr)
                anim_fade(wled, white_pixels, [(0, 0, 0)] * num_output_leds, 1.0)
                fade_in_until = time.time() + MIRROR_FADE_IN
            kyty_active = now_running
        if kyty_active:
            wled.send_pixels(white_pixels)
            time.sleep(POLL_INTERVAL)
            continue
        # Reopen device periodically (not every frame) to get fresh snapshots
        now = time.time()
        if now - last_reopen >= DEVICE_REOPEN_INTERVAL:
            last_reopen = now
            try:
                os.close(led_fd)
                led_fd = os.open(device, os.O_RDONLY)
            except OSError:
                time.sleep(0.5)
                continue

        snap = read_snapshot(led_fd)
        if snap:
            last_raw_snap = snap

        if temp_overlay_enabled:
            update_temperature()

        if last_raw_snap:
            remapped = remap_snapshot(last_raw_snap, num_output_leds)
            final = apply_overlays(remapped, num_output_leds)
        elif latest is None:
            # No real data yet: keep sending blue hold from boot animation
            hold_pixels = [(Steam_BLUE[0], Steam_BLUE[1], Steam_BLUE[2])
                           for _ in range(num_output_leds)]
            wled.send_pixels(hold_pixels)
            time.sleep(POLL_INTERVAL)
            continue
        else:
            final = latest

        if final and (now - last_send >= POLL_INTERVAL):
            latest = final

            # Check if an effect is active (byte 25: effect ID)
            effect_id = final[OFFSET_EFFECT] if len(final) > OFFSET_EFFECT else 0
            delay = final[27] if len(final) > 27 else 10

            # Reset timer on effect change
            if effect_id != last_effect_id:
                effect_start_time = now
                last_effect_id = effect_id

            # Effects > 1 need server-side rendering
            if effect_id > 1:
                elapsed_ms = (now - effect_start_time) * 1000.0
                pixels = steam_effects.render_effect(
                    effect_id, final, num_output_leds, elapsed_ms, delay
                )
            else:
                pixels = extract_pixels(final, num_output_leds)

            if now < fade_in_until:
                k = ease_in_out_cubic(1.0 - (fade_in_until - now) / MIRROR_FADE_IN)
                pixels = [tuple(int(c * k) for c in px) for px in pixels]
            wled.send_pixels(pixels)
            last_send = now

        time.sleep(POLL_INTERVAL)

    # Cleanup
    print("Shutting down", file=sys.stderr)
    if audio_process:
        audio_process.terminate()
    try:
        os.close(led_fd)
    except OSError:
        pass
    wled.close()


if __name__ == "__main__":
    main()
