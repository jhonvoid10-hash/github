#!/usr/bin/env python3
"""
ADB GOLF LEVEL RECORDER v5
==========================

Menu per level:
  1 > Record / record ulang level ini
  2 > Ulangi / test replay level ini
  3 > Save dan lanjut level berikutnya
  4 > Lewati level
  5 > Ulangi / replay range level
  6 > Restart game
  0 > Keluar

Fix v5:
- Parser `getevent -lt` diperbaiki untuk format Android yang menulis nama event:
  EV_ABS ABS_MT_POSITION_X 000001d1
  EV_KEY BTN_TOUCH DOWN
- Sebelumnya parser cuma paham format angka heksadesimal, jadi action selalu 0.
- Stop record pakai ENTER tetap aman.
- Ada ENTER untuk mulai + countdown.

Run:
  python adb_golf_level_recorder_v4.py
"""

import json
import math
import os
import re
import subprocess
import sys
import threading
import time

# OpenCV dipakai untuk deteksi template (CONTINUE/YES/PLAY SOLO/FINISH).
# Dibuat aman: kalau cv2 belum ada, script coba install otomatis.
# Kalau tetap gagal, script TIDAK crash; template detection dilewati dan pakai fallback tap.
try:
    import cv2
except ModuleNotFoundError:
    print("⚠️ Modul cv2 belum ada. Mencoba install opencv-python otomatis...")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "opencv-python", "numpy", "pillow"])
        import cv2
        print("✅ OpenCV berhasil diinstall.")
    except Exception as e:
        cv2 = None
        print("⚠️ Gagal install/import OpenCV.")
        print(f"   Detail: {e}")
        print("   Script tetap jalan, tapi deteksi template akan pakai fallback koordinat.")
from queue import Queue, Empty
from typing import List, Optional, Tuple


ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TRACKING_ID = 0x39
ABS_X = 0x00
ABS_Y = 0x01
BTN_TOUCH = 0x14A
SYN_REPORT = 0x00

OUTPUT_FILE = "golf_manual_routes.json"
HOLES_TOTAL = 18

# Template files. Taruh satu folder dengan script ini.
CONTINUE_TEMPLATE = "continue_template.png"
YES_TEMPLATE = "yes_template.png"
PLAY_SOLO_TEMPLATE = "play_solo_template.png"
GAME_READY_TEMPLATE = "game_ready_template.png"
FINISH_TEMPLATE = "finish_template.png"
PLAY_AGAIN_TEMPLATE = "play_again_template.png"

# Fallback koordinat dari screenshot 720x1600.
RESTART_X_CLOSE = (647, 107)
RESTART_YES_FALLBACK = (360, 957)
PLAY_SOLO_FALLBACK = (360, 889)
CONTINUE_FALLBACK = (407, 1106)
FINISH_FALLBACK = (360, 1127)
PLAY_AGAIN_FALLBACK = (360, 1018)


def run(cmd: List[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def adb_shell(cmd: str) -> str:
    p = run(["adb", "shell", cmd])
    return (p.stdout or "").strip()


def adb_ok() -> bool:
    out = run(["adb", "devices"]).stdout
    return "\tdevice" in out


def get_screen_size() -> Tuple[int, int]:
    out = adb_shell("wm size")
    m = re.search(r"(\d+)x(\d+)", out)
    if not m:
        return 720, 1600
    return int(m.group(1)), int(m.group(2))


def list_input_devices() -> None:
    print("\n📋 Input devices dari Android:")
    out = adb_shell("getevent -il")
    if out:
        print(out[:5000])
    else:
        print("(kosong / getevent tidak mengeluarkan output)")


def parse_range_from_block(block: str, code_hex: str, name: str):
    patterns = [
        rf"{code_hex}\s*:.*?min\s+(-?\d+),\s+max\s+(-?\d+)",
        rf"{name}\s*:.*?min\s+(-?\d+),\s+max\s+(-?\d+)",
    ]
    for pat in patterns:
        m = re.search(pat, block, re.S | re.I)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            return (min(a, b), max(a, b))
    return None


def parse_getevent_lp() -> Tuple[str, Tuple[int, int], Tuple[int, int]]:
    out = adb_shell("getevent -lp")
    if not out:
        raise RuntimeError("`adb shell getevent -lp` kosong.")

    blocks = re.split(r"\n(?=add device \d+:)", out)

    candidates = []
    for b in blocks:
        dev_m = re.search(r"add device \d+:\s+([^\n]+)", b)
        if not dev_m:
            continue
        dev = dev_m.group(1).strip()

        has_mt_x = ("0035" in b) or ("ABS_MT_POSITION_X" in b)
        has_mt_y = ("0036" in b) or ("ABS_MT_POSITION_Y" in b)
        has_abs_x = re.search(r"\b0000\b|\bABS_X\b", b) is not None
        has_abs_y = re.search(r"\b0001\b|\bABS_Y\b", b) is not None

        if has_mt_x and has_mt_y:
            x_range = parse_range_from_block(b, "0035", "ABS_MT_POSITION_X")
            y_range = parse_range_from_block(b, "0036", "ABS_MT_POSITION_Y")
            if x_range and y_range:
                candidates.append((dev, x_range, y_range, "MT"))
        elif has_abs_x and has_abs_y:
            x_range = parse_range_from_block(b, "0000", "ABS_X")
            y_range = parse_range_from_block(b, "0001", "ABS_Y")
            if x_range and y_range:
                candidates.append((dev, x_range, y_range, "ABS"))

    if candidates:
        candidates.sort(key=lambda c: 0 if c[3] == "MT" else 1)
        dev, xr, yr, kind = candidates[0]
        print(f"✅ Auto touchscreen dari getevent -lp: {dev} ({kind})")
        return dev, xr, yr

    raise RuntimeError("Touchscreen event device tidak ketemu dari `adb shell getevent -lp`.")


def parse_event_line(line: str):
    """
    Support 2 format output `adb shell getevent -lt`:

    1) Format numeric:
       [ 123.456 ] /dev/input/event6: 0003 0035 00000123

    2) Format symbolic (yang muncul di HP kamu):
       [ 123.456 ] /dev/input/event6: EV_ABS ABS_MT_POSITION_X 000001d1
       [ 123.456 ] /dev/input/event6: EV_KEY BTN_TOUCH DOWN
    """
    # -----------------------------
    # format numeric
    # -----------------------------
    m = re.search(
        r"\[\s*(\d+\.\d+)\]\s+(\S+):\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)",
        line,
    )
    if m:
        ts = float(m.group(1))
        dev = m.group(2)
        typ = int(m.group(3), 16)
        code = int(m.group(4), 16)
        raw = m.group(5)
        val = int(raw, 16)
        if val >= 0x80000000:
            val -= 0x100000000
        return ts, dev, typ, code, val

    # -----------------------------
    # format symbolic
    # -----------------------------
    m = re.search(
        r"\[\s*(\d+\.\d+)\]\s+(\S+):\s+(\S+)\s+(\S+)\s+(\S+)",
        line,
    )
    if m:
        ts = float(m.group(1))
        dev = m.group(2)
        typ_name = m.group(3)
        code_name = m.group(4)
        value_name = m.group(5)

        type_map = {
            "EV_SYN": 0x00,
            "EV_KEY": 0x01,
            "EV_ABS": 0x03,
        }
        code_map = {
            "ABS_X": ABS_X,
            "ABS_Y": ABS_Y,
            "ABS_MT_POSITION_X": ABS_MT_POSITION_X,
            "ABS_MT_POSITION_Y": ABS_MT_POSITION_Y,
            "ABS_MT_TRACKING_ID": ABS_MT_TRACKING_ID,
            "BTN_TOUCH": BTN_TOUCH,
            "SYN_REPORT": SYN_REPORT,
        }
        value_map = {
            "DOWN": 1,
            "UP": 0,
        }

        if typ_name not in type_map or code_name not in code_map:
            return None

        typ = type_map[typ_name]
        code = code_map[code_name]

        if value_name in value_map:
            val = value_map[value_name]
        else:
            try:
                val = int(value_name, 16)
                if val >= 0x80000000:
                    val -= 0x100000000
            except ValueError:
                return None

        return ts, dev, typ, code, val

    # -----------------------------
    # format tanpa timestamp
    # -----------------------------
    m = re.search(r"(\S+):\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)", line)
    if m:
        ts = time.time()
        dev = m.group(1)
        typ = int(m.group(2), 16)
        code = int(m.group(3), 16)
        raw = m.group(4)
        val = int(raw, 16)
        if val >= 0x80000000:
            val -= 0x100000000
        return ts, dev, typ, code, val

    return None



def auto_detect_device_by_touch(sw: int, sh: int) -> Tuple[str, Tuple[int, int], Tuple[int, int]]:
    print("\n⚠️ Auto detect dari `getevent -lp` gagal.")
    print("Sentuh/drag layar HP selama 3 detik untuk auto-detect input event.")
    print("Mulai dalam 2 detik...")
    time.sleep(2)

    proc = subprocess.Popen(
        ["adb", "shell", "getevent", "-lt"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    counts = {}
    start = time.time()
    try:
        while time.time() - start < 4.0:
            line = proc.stdout.readline()
            if not line:
                continue
            ev = parse_event_line(line)
            if not ev:
                continue
            ts, dev, typ, code, val = ev
            if typ == 0x03 and code in (ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_X, ABS_Y):
                counts.setdefault(dev, 0)
                counts[dev] += 1
    finally:
        try:
            proc.terminate()
        except Exception:
            pass

    if not counts:
        raise RuntimeError("Tidak ada event posisi. Kemungkinan getevent dibatasi.")

    dev = max(counts.items(), key=lambda kv: kv[1])[0]
    print(f"✅ Touch event terdeteksi: {dev} ({counts[dev]} event)")
    return dev, (0, sw - 1), (0, sh - 1)


def get_touch_device_robust(sw: int, sh: int):
    try:
        return parse_getevent_lp()
    except Exception as e:
        print(f"⚠️ {e}")
        list_input_devices()
        return auto_detect_device_by_touch(sw, sh)


def raw_to_screen(x_raw: int, y_raw: int, x_range: Tuple[int, int], y_range: Tuple[int, int], sw: int, sh: int) -> Tuple[int, int]:
    xmin, xmax = x_range
    ymin, ymax = y_range
    x = int((x_raw - xmin) / max(1, xmax - xmin) * (sw - 1))
    y = int((y_raw - ymin) / max(1, ymax - ymin) * (sh - 1))
    return max(0, min(sw - 1, x)), max(0, min(sh - 1, y))


def record_until_enter(level: int, sw: int, sh: int, device: str, x_range, y_range) -> List[dict]:
    print()
    print(f"🎬 RECORD LEVEL {level}")
    print("Siapkan jari di HP. Setelah tekan ENTER di CMD, record baru dimulai.")
    input("Tekan ENTER untuk MULAI record ▶ ")
    print("Mulai dalam:")
    for n in [3, 2, 1]:
        print(f"  {n}...")
        time.sleep(0.5)

    print("✅ RECORDING sekarang. Mainkan level di HP.")
    print("Kalau sudah selesai, tekan ENTER di CMD untuk STOP.")
    print()

    # PENTING:
    # Pakai semua input devices, bukan hanya event6.
    # Beberapa emulator/cloudphone melaporkan device touch di event lain saat live.
    proc = subprocess.Popen(
        ["adb", "shell", "getevent", "-lt"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    q: Queue[str] = Queue()
    stop_reader = {"stop": False}

    def reader():
        try:
            while not stop_reader["stop"]:
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                q.put(line)
        except Exception:
            pass

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()

    stop_input = {"stop": False}

    def wait_enter():
        input()
        stop_input["stop"] = True

    input_thread = threading.Thread(target=wait_enter, daemon=True)
    input_thread.start()

    actions = []
    current = None
    last_x_raw = None
    last_y_raw = None
    last_xy = None
    last_action_end_ts = None
    seen_position_events = 0
    seen_touch_events = 0
    active_dev = None

    def finish_gesture(end_ts: float):
        nonlocal current, last_action_end_ts
        if not current:
            return
        pts = current["points"]
        if not pts:
            current = None
            return

        start_pt = pts[0]
        end_pt = pts[-1]
        dur_ms = max(40, int((end_ts - current["start_ts"]) * 1000))
        move = math.hypot(end_pt[0] - start_pt[0], end_pt[1] - start_pt[1])

        if move < 18 and dur_ms < 700:
            action = {
                "type": "tap",
                "pos": [start_pt[0] / sw, start_pt[1] / sh],
                "x": start_pt[0],
                "y": start_pt[1],
                "delay_before": current["delay_before"],
            }
            print(f"  REC TAP   ({start_pt[0]},{start_pt[1]})")
        else:
            action = {
                "type": "swipe",
                "from": [start_pt[0] / sw, start_pt[1] / sh],
                "to": [end_pt[0] / sw, end_pt[1] / sh],
                "x1": start_pt[0],
                "y1": start_pt[1],
                "x2": end_pt[0],
                "y2": end_pt[1],
                "duration": dur_ms,
                "delay_before": current["delay_before"],
            }
            print(f"  REC SWIPE ({start_pt[0]},{start_pt[1]}) -> ({end_pt[0]},{end_pt[1]}) {dur_ms}ms")

        actions.append(action)
        last_action_end_ts = end_ts
        current = None

    try:
        while not stop_input["stop"]:
            try:
                line = q.get(timeout=0.05)
            except Empty:
                continue

            ev = parse_event_line(line)
            if not ev:
                continue

            ts, dev, typ, code, val = ev

            # Abaikan devices yang jelas bukan touch? Tidak perlu; cukup cari posisi/touch.
            if typ == 0x03 and code in (ABS_MT_POSITION_X, ABS_X):
                last_x_raw = val
                active_dev = dev
                seen_position_events += 1
            elif typ == 0x03 and code in (ABS_MT_POSITION_Y, ABS_Y):
                last_y_raw = val
                active_dev = dev
                seen_position_events += 1
            elif typ == 0x03 and code == ABS_MT_TRACKING_ID:
                seen_touch_events += 1
                active_dev = dev
                if val >= 0:
                    delay = 0.0 if last_action_end_ts is None else max(0.0, ts - last_action_end_ts)
                    current = {"start_ts": ts, "delay_before": delay, "points": []}
                    last_xy = None
                else:
                    finish_gesture(ts)
            elif typ == 0x01 and code == BTN_TOUCH:
                seen_touch_events += 1
                active_dev = dev
                if val == 1 and current is None:
                    delay = 0.0 if last_action_end_ts is None else max(0.0, ts - last_action_end_ts)
                    current = {"start_ts": ts, "delay_before": delay, "points": []}
                    last_xy = None
                elif val == 0:
                    finish_gesture(ts)
            elif typ == 0x00 and code == SYN_REPORT:
                if current is not None and last_x_raw is not None and last_y_raw is not None:
                    # Karena kita pakai fallback range dari event6, kalau raw sudah sama dengan screen size
                    # mapping akan benar. Kalau meleset, nanti bisa tuning dari log.
                    xy = raw_to_screen(last_x_raw, last_y_raw, x_range, y_range, sw, sh)
                    if xy != last_xy:
                        current["points"].append(xy)
                        last_xy = xy

    finally:
        if current:
            finish_gesture(time.time())
        stop_reader["stop"] = True
        try:
            proc.terminate()
        except Exception:
            pass

    print(f"✅ Record selesai. Total action: {len(actions)}")
    print(f"📊 Debug: position_events={seen_position_events}, touch_events={seen_touch_events}, active_dev={active_dev}")

    if len(actions) == 0:
        print("⚠️ Tidak ada action terekam.")
        print("   Coba lagi pilih 1, lalu setelah countdown benar-benar sentuh layar HP.")
        print("   Kalau tetap 0, kirim output debug di atas + hasil command:")
        print("   adb shell getevent -lt")
        print("   lalu sentuh layar beberapa detik.")

    return actions




def adb_screenshot_file(path="_screen_check.png"):
    """Ambil screenshot dari HP/emulator ke file lokal PC."""
    subprocess.run(
        ["adb", "shell", "screencap", "-p", "/sdcard/_screen_check.png"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["adb", "pull", "/sdcard/_screen_check.png", path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def find_template_on_screen(template_path: str, threshold: float = 0.72):
    """Return (x, y, score) kalau template ketemu; kalau tidak, return None."""
    if cv2 is None:
        return None

    if not os.path.exists(template_path):
        return None

    template = cv2.imread(template_path, cv2.IMREAD_GRAYSCALE)
    if template is None:
        return None

    adb_screenshot_file("_screen_check.png")
    img = cv2.imread("_screen_check.png", cv2.IMREAD_GRAYSCALE)
    if img is None:
        return None

    result = cv2.matchTemplate(img, template, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(result)

    if max_val >= threshold:
        h, w = template.shape[:2]
        x = max_loc[0] + w // 2
        y = max_loc[1] + h // 2
        return x, y, max_val

    return None


def wait_template_visible(
    template_path: str,
    label: str = "TEMPLATE",
    max_wait: float = 20,
    interval: float = 0.30,
    threshold: float = 0.72,
    skip_if_missing: bool = True,
) -> bool:
    """Tunggu template terlihat. Tidak melakukan tap."""
    if not os.path.exists(template_path):
        msg = f"⚠️ {template_path} tidak ada."
        if skip_if_missing:
            print(msg + " Lewati pengecekan.")
            return False
        print(msg)
        return False

    if cv2 is None:
        print(f"⚠️ OpenCV/cv2 tidak aktif, tidak bisa cek {label}. Lewati pengecekan.")
        return False

    print(f"⏳ Menunggu {label} muncul...")
    start = time.time()

    while time.time() - start < max_wait:
        found = find_template_on_screen(template_path, threshold=threshold)
        if found:
            x, y, score = found
            print(f"✅ {label} terlihat. score={score:.2f} posisi={x},{y}")
            return True

        # Untuk debug score, hitung sekali lagi dengan threshold rendah supaya terlihat angka.
        if cv2 is not None:
            template = cv2.imread(template_path, cv2.IMREAD_GRAYSCALE)
            img = cv2.imread("_screen_check.png", cv2.IMREAD_GRAYSCALE)
            if template is not None and img is not None:
                result = cv2.matchTemplate(img, template, cv2.TM_CCOEFF_NORMED)
                _, max_val, _, _ = cv2.minMaxLoc(result)
                print(f"  cek {label} score={max_val:.2f}")

        time.sleep(interval)

    print(f"⚠️ {label} tidak ketemu sampai timeout.")
    return False


def wait_template_and_tap(
    template_path: str,
    label: str = "BUTTON",
    max_wait: float = 15,
    interval: float = 0.25,
    threshold: float = 0.72,
    fallback_x=None,
    fallback_y=None,
) -> bool:
    """Tunggu template terlihat, lalu tap tengah template. Kalau gagal, pakai fallback kalau ada."""
    if not os.path.exists(template_path):
        print(f"⚠️ {template_path} tidak ada.")
        if fallback_x is not None and fallback_y is not None:
            print(f"Fallback tap {fallback_x},{fallback_y}")
            subprocess.run(["adb", "shell", "input", "tap", str(fallback_x), str(fallback_y)])
        return False

    if cv2 is None:
        print(f"⚠️ OpenCV/cv2 tidak aktif, tidak bisa cek {label}. Pakai fallback.")
        if fallback_x is not None and fallback_y is not None:
            print(f"Fallback tap {fallback_x},{fallback_y}")
            subprocess.run(["adb", "shell", "input", "tap", str(fallback_x), str(fallback_y)])
        return False

    print(f"⏳ Menunggu {label} muncul...")
    start = time.time()

    while time.time() - start < max_wait:
        found = find_template_on_screen(template_path, threshold=threshold)
        if found:
            x, y, score = found
            print(f"✅ {label} ketemu. score={score:.2f}. Tap {x},{y}")
            subprocess.run(["adb", "shell", "input", "tap", str(x), str(y)])
            return True

        if cv2 is not None:
            template = cv2.imread(template_path, cv2.IMREAD_GRAYSCALE)
            img = cv2.imread("_screen_check.png", cv2.IMREAD_GRAYSCALE)
            if template is not None and img is not None:
                result = cv2.matchTemplate(img, template, cv2.TM_CCOEFF_NORMED)
                _, max_val, _, _ = cv2.minMaxLoc(result)
                print(f"  cek {label} score={max_val:.2f}")

        time.sleep(interval)

    print(f"⚠️ {label} tidak ketemu sampai timeout.")
    if fallback_x is not None and fallback_y is not None:
        print(f"Fallback tap {fallback_x},{fallback_y}")
        subprocess.run(["adb", "shell", "input", "tap", str(fallback_x), str(fallback_y)])
    return False


def wait_continue_and_tap(
    template_path=CONTINUE_TEMPLATE,
    max_wait=15,
    interval=0.25,
    threshold=0.72,
    fallback_x=407,
    fallback_y=1106,
):
    """
    Khusus CONTINUE:
    - Tetap tunggu continue_template.png supaya tidak tap terlalu cepat.
    - Tapi kalau template ketemu, TAP TETAP ke koordinat fixed 407,1106.
      Ini mencegah tap hasil deteksi yang kadang meleset ke END GAME.
    - Kalau template tidak ketemu sampai timeout, fallback juga tap 407,1106.
    """
    fixed_x = 407
    fixed_y = 1106

    if not os.path.exists(template_path):
        print(f"⚠️ {template_path} tidak ada. Fallback tap CONTINUE {fixed_x},{fixed_y}")
        subprocess.run(["adb", "shell", "input", "tap", str(fixed_x), str(fixed_y)])
        return False

    if cv2 is None:
        print(f"⚠️ OpenCV/cv2 tidak aktif, tidak bisa cek CONTINUE. Fallback tap {fixed_x},{fixed_y}")
        subprocess.run(["adb", "shell", "input", "tap", str(fixed_x), str(fixed_y)])
        return False

    print("⏳ Menunggu CONTINUE muncul...")
    start = time.time()

    while time.time() - start < max_wait:
        found = find_template_on_screen(template_path, threshold=threshold)
        if found:
            _x, _y, score = found
            print(f"✅ CONTINUE ketemu. score={score:.2f}. Tap fixed {fixed_x},{fixed_y}")
            subprocess.run(["adb", "shell", "input", "tap", str(fixed_x), str(fixed_y)])
            return True

        template = cv2.imread(template_path, cv2.IMREAD_GRAYSCALE)
        img = cv2.imread("_screen_check.png", cv2.IMREAD_GRAYSCALE)
        if template is not None and img is not None:
            result = cv2.matchTemplate(img, template, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, _ = cv2.minMaxLoc(result)
            print(f"  cek CONTINUE score={max_val:.2f}")

        time.sleep(interval)

    print(f"⚠️ CONTINUE tidak ketemu sampai timeout. Fallback tap {fixed_x},{fixed_y}")
    subprocess.run(["adb", "shell", "input", "tap", str(fixed_x), str(fixed_y)])
    return False

def wait_game_ready_if_template_exists():
    # Setelah PLAY SOLO, tunggu layar game/drop sudah siap. Kalau template belum dibuat, skip saja.
    if os.path.exists(GAME_READY_TEMPLATE):
        wait_template_visible(
            template_path=GAME_READY_TEMPLATE,
            label="GAME READY",
            max_wait=30,
            interval=0.30,
            threshold=0.72,
            skip_if_missing=True,
        )
    else:
        print("ℹ️ game_ready_template.png belum ada, skip cek game ready.")


def restart_game_manual():
    print("🔄 Restart game manual...")

    # 1. Tap X kanan atas.
    subprocess.run([
        "adb", "shell", "input", "tap",
        str(RESTART_X_CLOSE[0]), str(RESTART_X_CLOSE[1])
    ])

    # 2. Tunggu YES muncul, lalu tap. Tidak pakai delay statis.
    wait_template_and_tap(
        template_path=YES_TEMPLATE,
        label="YES",
        max_wait=12,
        interval=0.25,
        threshold=0.72,
        fallback_x=RESTART_YES_FALLBACK[0],
        fallback_y=RESTART_YES_FALLBACK[1],
    )

    # 3. Tunggu PLAY SOLO muncul, lalu tap.
    wait_template_and_tap(
        template_path=PLAY_SOLO_TEMPLATE,
        label="PLAY SOLO",
        max_wait=30,
        interval=0.30,
        threshold=0.72,
        fallback_x=PLAY_SOLO_FALLBACK[0],
        fallback_y=PLAY_SOLO_FALLBACK[1],
    )

    # 4. Tunggu game siap sebelum eksekusi route.
    wait_game_ready_if_template_exists()

    print("✅ Restart flow selesai.")


def replay_actions(actions: List[dict], sw: int, sh: int, speed: float = 1.0) -> None:
    if not actions:
        print("⚠️ Belum ada action untuk diulang. Pilih 1 record dulu.")
        return

    print(f"▶ Replay {len(actions)} action...")

    for i, a in enumerate(actions, 1):
        delay = float(a.get("delay_before", 0)) / max(speed, 0.1)
        if delay > 0:
            time.sleep(min(delay, 5.0))

        is_last_action = i == len(actions)

        if a["type"] == "tap":
            x = int(a["pos"][0] * sw)
            y = int(a["pos"][1] * sh)

            # Tap terakhir dianggap tombol CONTINUE.
            # Jadi tidak langsung tap kosong; tunggu sampai continue_template.png terdeteksi dulu.
            if is_last_action:
                print(f"  {i}. wait CONTINUE then tap")
                wait_continue_and_tap(fallback_x=CONTINUE_FALLBACK[0], fallback_y=CONTINUE_FALLBACK[1])
            else:
                print(f"  {i}. tap {x},{y}")
                subprocess.run(["adb", "shell", "input", "tap", str(x), str(y)])

        elif a["type"] == "swipe":
            x1 = int(a["from"][0] * sw)
            y1 = int(a["from"][1] * sh)
            x2 = int(a["to"][0] * sw)
            y2 = int(a["to"][1] * sh)
            dur = int(float(a.get("duration", 250)) / max(speed, 0.1))
            dur = max(40, min(3000, dur))
            print(f"  {i}. swipe {x1},{y1} -> {x2},{y2} {dur}ms")
            subprocess.run([
                "adb", "shell", "input", "swipe",
                str(x1), str(y1), str(x2), str(y2), str(dur)
            ])

    print("✅ Replay selesai.")


def load_data() -> dict:
    if not os.path.exists(OUTPUT_FILE):
        return {
            "version": 5,
            "holes_total": HOLES_TOTAL,
            "screen": list(get_screen_size()),
            "holes": {},
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    try:
        with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {
            "version": 5,
            "holes_total": HOLES_TOTAL,
            "screen": list(get_screen_size()),
            "holes": {},
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }


def save_data(data: dict) -> None:
    tmp = OUTPUT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, OUTPUT_FILE)


def save_level(data: dict, level: int, actions: List[dict], sw: int, sh: int) -> None:
    data.setdefault("holes", {})
    data["screen"] = [sw, sh]
    data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    data["holes"][str(level)] = {
        "level": level,
        "screen": [sw, sh],
        "actions": actions,
        "actions_count": len(actions),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_data(data)
    print(f"💾 Level {level} disimpan ke {OUTPUT_FILE}")


def replay_level_range(data: dict, sw: int, sh: int) -> None:
    raw = input("Masukkan range level, contoh 1-5 atau 2-8: ").strip()

    if "-" not in raw:
        print("Format salah. Contoh yang benar: 1-5")
        return

    try:
        start_raw, end_raw = raw.split("-", 1)
        start_level = int(start_raw.strip())
        end_level = int(end_raw.strip())
    except ValueError:
        print("Format salah. Contoh yang benar: 1-5")
        return

    start_level = max(1, min(HOLES_TOTAL, start_level))
    end_level = max(1, min(HOLES_TOTAL, end_level))

    if start_level > end_level:
        start_level, end_level = end_level, start_level

    print(f"▶ Replay range level {start_level} sampai {end_level}")

    # Kalau ada template game_ready, cek dulu sebelum mulai range.
    wait_game_ready_if_template_exists()

    for level in range(start_level, end_level + 1):
        hole = data.get("holes", {}).get(str(level))
        if not hole:
            print(f"⚠️ Level {level} belum ada route, skip.")
            continue

        actions = hole.get("actions", [])
        if not actions:
            print(f"⚠️ Level {level} action kosong, skip.")
            continue

        print()
        print("=============================================")
        print(f"MAIN LEVEL {level}")
        print("=============================================")
        replay_actions(actions, sw, sh)
        time.sleep(0.7)

    print("✅ Replay range selesai.")

def end_hole18_and_restart_from_hole1(data: dict, sw: int, sh: int) -> None:
    """Flow setelah hole 18: FINISH -> PLAY AGAIN -> PLAY SOLO -> tunggu game ready."""
    print("🏁 Hole 18 selesai. Menunggu FINISH...")

    wait_template_and_tap(
        template_path=FINISH_TEMPLATE,
        label="FINISH",
        max_wait=25,
        interval=0.25,
        threshold=0.72,
        fallback_x=FINISH_FALLBACK[0],
        fallback_y=FINISH_FALLBACK[1],
    )

    # Setelah tap FINISH, tunggu dulu agar layar hasil selesai pindah ke menu berikutnya.
    time.sleep(2.0)

    print("🔁 Menunggu PLAY AGAIN...")
    wait_template_and_tap(
        template_path=PLAY_AGAIN_TEMPLATE,
        label="PLAY AGAIN",
        max_wait=25,
        interval=0.25,
        threshold=0.72,
        fallback_x=PLAY_AGAIN_FALLBACK[0],
        fallback_y=PLAY_AGAIN_FALLBACK[1],
    )

    print("▶️ Menunggu PLAY SOLO...")
    wait_template_and_tap(
        template_path=PLAY_SOLO_TEMPLATE,
        label="PLAY SOLO",
        max_wait=30,
        interval=0.30,
        threshold=0.72,
        fallback_x=PLAY_SOLO_FALLBACK[0],
        fallback_y=PLAY_SOLO_FALLBACK[1],
    )

    wait_game_ready_if_template_exists()
    print("✅ Flow selesai. Game siap mulai dari hole 1.")


def full_play_loop(data: dict, sw: int, sh: int):
    raw_loop = input("Loop berapa kali? kosong = terus sampai CTRL+C: ").strip()

    if raw_loop:
        try:
            max_loop = int(raw_loop)
        except ValueError:
            print("Input salah. Pakai angka, contoh 3")
            return
    else:
        max_loop = None

    raw_start = input("Mulai dari hole berapa? default 1: ").strip()
    try:
        start_level_first_loop = int(raw_start) if raw_start else 1
    except ValueError:
        print("Input level salah, pakai default hole 1.")
        start_level_first_loop = 1

    start_level_first_loop = max(1, min(HOLES_TOTAL, start_level_first_loop))

    loop_count = 0

    print("▶ FULL MAIN LOOP DIMULAI")
    print(f"Putaran pertama mulai dari hole {start_level_first_loop}.")
    print("Setelah hole 18, script akan FINISH -> PLAY AGAIN -> PLAY SOLO -> GAME READY.")
    print("Putaran berikutnya otomatis mulai lagi dari hole 1.")
    print("Tekan CTRL+C untuk berhenti.")

    try:
        while True:
            loop_count += 1

            # Kalau baru pertama dan user minta lanjut dari hole tertentu,
            # mulai dari level itu. Setelah putaran selesai, loop berikutnya tetap dari hole 1.
            current_start_level = start_level_first_loop if loop_count == 1 else 1

            print()
            print("=============================================")
            print(f"FULL LOOP PUTARAN {loop_count} | MULAI HOLE {current_start_level}")
            print("=============================================")

            for level in range(current_start_level, HOLES_TOTAL + 1):
                hole = data.get("holes", {}).get(str(level))

                if not hole:
                    print(f"⚠️ Level {level} belum ada route, skip.")
                    continue

                actions = hole.get("actions", [])

                if not actions:
                    print(f"⚠️ Level {level} action kosong, skip.")
                    continue

                print()
                print("=============================================")
                print(f"MAIN LEVEL {level}")
                print("=============================================")

                replay_actions(actions, sw, sh)

                # Kalau sudah hole 18, jalankan flow finish -> play again -> play solo -> ready
                if level == 18:
                    end_hole18_and_restart_from_hole1(data, sw, sh)

                time.sleep(0.8)

            if max_loop is not None and loop_count >= max_loop:
                print(f"✅ Full loop selesai {max_loop} putaran.")
                break

    except KeyboardInterrupt:
        print()
        print("⛔ Full loop dihentikan manual.")

def menu_for_level(level: int, data: dict, sw: int, sh: int, device: str, x_range, y_range) -> None:
    existing = data.get("holes", {}).get(str(level), {})
    current_actions = existing.get("actions", [])

    if current_actions:
        print(f"📌 Level {level} sudah ada record lama: {len(current_actions)} action.")

    while True:
        print()
        print("━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        print(f"LEVEL {level}/{HOLES_TOTAL}")
        print("1 > Record / record ulang level ini")
        print("2 > Ulangi / test replay level ini")
        print("3 > Save dan lanjut level berikutnya")
        print("4 > Lewati level ini")
        print("5 > Ulangi / replay range level")
        print("6 > Restart game")
        print("7 > Full main looping / lanjut dari hole tertentu")
        print("0 > Keluar")
        print("━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        choice = input("Pilih: ").strip()

        if choice == "1":
            current_actions = record_until_enter(level, sw, sh, device, x_range, y_range)
        elif choice == "2":
            replay_actions(current_actions, sw, sh)
        elif choice == "3":
            if not current_actions:
                print("⚠️ Belum ada record. Pilih 1 dulu.")
                continue
            save_level(data, level, current_actions, sw, sh)
            return
        elif choice == "4":
            print(f"⏭️ Lewati level {level}.")
            return
        elif choice == "5":
            replay_level_range(data, sw, sh)
        elif choice == "6":
            restart_game_manual()
        elif choice == "7":
            full_play_loop(data, sw, sh)
        elif choice == "0":
            print("Keluar.")
            sys.exit(0)
        else:
            print("Pilihan tidak dikenal.")

def main():
    if not adb_ok():
        print("❌ ADB belum detect HP. Cek `adb devices` dan USB debugging.")
        return

    sw, sh = get_screen_size()

    print()
    print("╔════════════════════════════════════╗")
    print("║ GOLF MANUAL ROUTE RECORDER v5     ║")
    print("╚════════════════════════════════════╝")
    print(f"📱 Screen: {sw}x{sh}")

    device, x_range, y_range = get_touch_device_robust(sw, sh)
    data = load_data()

    print(f"🖐️ Touch device: {device}")
    print(f"📐 X range: {x_range}, Y range: {y_range}")
    print(f"📄 Output: {OUTPUT_FILE}")
    print()

    start_level_raw = input("Mulai dari level berapa? default 1: ").strip()
    try:
        start_level = int(start_level_raw) if start_level_raw else 1
    except ValueError:
        start_level = 1

    start_level = max(1, min(HOLES_TOTAL, start_level))

    for level in range(start_level, HOLES_TOTAL + 1):
        menu_for_level(level, data, sw, sh, device, x_range, y_range)

    print(f"\n✅ Semua level selesai. File route: {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
