#!/usr/bin/env python3
"""Independent Nikon Z5 f/16 shutter/ISO acquisition via gphoto2.

Original capture1.sh behavior retained where applicable:
  [category] [lighting=10|1000], scene ID from counter,
  auto-exposure reference, 50% random sampling, EV bins ±8,
  mean-grayscale rejection (<3 or >253), invalid-EV pruning,
  CSV and progress, all valid images downloaded in paired JPEG+NEF format.

Requirements: gphoto2, exiftool, python3, Pillow, sibling z5_focus.py, and
sibling z5_session.py when --persistent-usb is used. Nikon Z5 via USB.
The mode dial must be moved physically between P and M.

EXAMPLE:
    bash run_capture.sh
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageOps, ImageStat
from z5_focus import FocusError, autofocus_once, disable_capture_af, ensure_afs

# Fixed f/16 in M mode; require every requested ISO and shutter stop.
ISO_PLAN = (100, 200, 400, 800, 1600, 3200, 6400)
APERTURE_PLAN = (16.0,)
SHUTTER_PLAN = (
    "1/4000", "1/2000", "1/1000", "1/500", "1/250", "1/125",
    "1/60", "1/30", "1/15", "1/8", "1/4", "0.5",
)
MAX_SHUTTER_SECONDS = 0.5
EV_RANGE = 8
GRAY_MIN = 3.0
GRAY_MAX = 253.0
WB_DEFAULT = "Fluorescent"  # Canon script used wb=6 (Fluorescent).
GPHOTO_SUDO = False


class CaptureError(RuntimeError):
    pass


@dataclass
class Config:
    path: str
    current: str
    readonly: bool
    choices: list[tuple[int, str]]


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def parse_time(text: str) -> float:
    """Parse 1/125, 0.008, 1/125 s, 1 sec, and similar readbacks."""
    v = text.strip().lower().replace("seconds", "").replace("second", "")
    v = v.replace("sec", "").replace("s", "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", v)
    if m:
        return float(m.group(1)) / float(m.group(2))
    m = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])", v)
    if m:
        return float(m.group(1))
    raise ValueError(f"Unrecognized shutter time: {text!r}")


def parse_positive_number(text: str) -> float:
    """Accept 'f/5.6', '5.6', 'ISO 100', and ExifTool's numeric output."""
    s = text.strip().replace(",", "")
    m = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])", s)
    if not m:
        raise ValueError(f"Unable to parse numeric value: {text!r}")
    result = float(m.group(1))
    if result <= 0:
        raise ValueError(f"Nonpositive value: {text!r}")
    return result


def stops(a: float, b: float) -> float:
    return math.log2(a / b)


def approx_stops(a: float, b: float, tolerance: float = 0.20) -> bool:
    return a > 0 and b > 0 and abs(stops(a, b)) < tolerance



def shutter_choice_matches(label: str, target: float) -> bool:
    """Match real times; rounded labels cannot prove a faster shutter stop."""
    try:
        return approx_stops(parse_time(label), target, 0.20)
    except ValueError:
        return False


def detect_camera() -> str:
    result = run_cmd(["gphoto2", "--auto-detect"], timeout=45)
    lines = [x.strip() for x in result.splitlines() if x.strip()]
    matches = [x for x in lines if re.search(r"(?i)(?:nikon|dsc).*\bz[\s_\-]?5\b", x)]
    if not matches:
        raise CaptureError(
            "Cannot identify Nikon Z5 in `gphoto2 --auto-detect`.\n"
            f"Current output:\n{result}\n"
            "Check USB data cable, camera power, and close macOS Photos/Image Capture/Nikon apps."
        )
    if len(matches) > 1:
        raise CaptureError(f"Multiple Nikon Z5 cameras detected: {matches}")
    print(f"[Camera] {matches[0]}", flush=True)
    return matches[0]


def run_cmd(args: list[str], timeout: float = 50, log: Path | None = None) -> str:
    env = dict(os.environ, LANG="C", LC_ALL="C")
    is_gphoto = args[0] == "gphoto2"
    if is_gphoto:
        executable = shutil.which("gphoto2")
        if not executable:
            raise CaptureError("Missing executable: gphoto2")
        args = (["sudo", "-n", "env", "LANG=C", "LC_ALL=C"] if GPHOTO_SUDO else []) + [executable, *args[1:]]
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, timeout=timeout, check=False, env=env)
    except FileNotFoundError as exc:
        raise CaptureError(f"Missing executable: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CaptureError(f"Timeout: {' '.join(args)}") from exc
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"\n$ {' '.join(args)}\n{p.stdout}\n")
    if p.returncode != 0:
        raise CaptureError(f"Command failed ({p.returncode}): {' '.join(args)}\n{p.stdout}")
    # Some gphoto2 capture/configuration failures still exit with status zero.
    # Preserve the actual camera error instead of misreporting a pairing failure.
    if is_gphoto and re.search(r"(?m)^\s*(?:\*\*\* Error \*\*\*|ERROR:)", p.stdout):
        raise CaptureError(f"Camera command reported an error despite exit status 0: {' '.join(args)}\n{p.stdout}")
    return p.stdout


class GPhoto:
    def __init__(self, log_path: Path, *, persistent: bool = False, short_config_names: bool = True):
        self.log_path = log_path
        self.keys: list[str] = []
        self.numeric_choices: dict[str, Config] = {}
        self.short_config_names = short_config_names
        self.session = None
        if persistent:
            from z5_session import GPhotoSession, SessionError
            try:
                self.session = GPhotoSession(log_path, sudo=GPHOTO_SUDO)
            except SessionError as exc:
                raise CaptureError(str(exc)) from exc
            print("[USB] Persistent gphoto2 session; no reconnect between parameter queries.")

    def config_argument(self, path: str) -> str:
        """Use the single-property API only for a known, unambiguous leaf name.

        Config.path and saved metadata retain the full original path. Never
        retry a failed write/action through another name: that could repeat AF.
        """
        if not self.short_config_names or not path.startswith("/"):
            return path
        leaf = path.rsplit("/", 1)[-1]
        matches = [key for key in self.keys if key.rsplit("/", 1)[-1].lower() == leaf.lower()]
        return leaf if matches == [path] else path

    def command(self, args, **kwargs):
        args = list(args)  # Do not mutate callers' saved commands.
        if args[0] == "gphoto2":
            for i in range(1, len(args) - 1):
                if args[i] == "--get-config":
                    args[i + 1] = self.config_argument(args[i + 1])
                elif args[i] in ("--set-config-index", "--set-config-value") and "=" in args[i + 1]:
                    path, value = args[i + 1].split("=", 1)
                    args[i + 1] = self.config_argument(path) + "=" + value
        if self.session is None:
            return run_cmd(args, **kwargs)
        from z5_session import SessionError
        try:
            return self.session.run(args, **kwargs)
        except SessionError as exc:
            raise CaptureError(str(exc)) from exc

    def refresh_keys(self) -> None:
        self.numeric_choices = {}  # Mode/lens changes invalidate the selectable tables.
        self.keys = [v.strip() for v in self.command(["gphoto2", "--list-config"], log=self.log_path).splitlines()
                     if v.strip().startswith("/")]

    def key(self, name: str) -> str | None:
        matches = [k for k in self.keys if k.rsplit("/", 1)[-1].lower() == name.lower()]
        if len(matches) > 1:
            raise CaptureError(f"Ambiguous config key {name}: {matches}")
        return matches[0] if matches else None

    def cfg(self, key: str) -> Config:
        raw = self.command(["gphoto2", "--get-config", key], log=self.log_path)
        current = ""
        readonly = False
        choices: list[tuple[int, str]] = []
        for line in raw.splitlines():
            if line.startswith("Current:"):
                current = line.split(":", 1)[1].strip()
            elif line.startswith("Readonly:"):
                readonly = line.split(":", 1)[1].strip() == "1"
            else:
                m = re.match(r"^Choice:\s*(\d+)\s+(.*)\s*$", line)
                if m:
                    choices.append((int(m.group(1)), m.group(2).strip()))
        if not current:
            raise CaptureError(f"No Current field for {key}: {raw}")
        return Config(key, current, readonly, choices)

    def set_choice(self, key: str, index: int, *, expected: str) -> None:
        c = self.cfg(key)
        if norm(c.current) == norm(expected):
            return  # Already correct, including readonly camera settings.
        if c.readonly:
            raise CaptureError(f"{key} is read-only and current value is {c.current!r}; "
                               f"set {expected!r} using Z5 on-camera menu.")
        if index not in [i for i, _ in c.choices]:
            raise CaptureError(f"Invalid choice index {index} for {key}.")
        self.command(["gphoto2", "--set-config-index", f"{key}={index}"], log=self.log_path)
        readback = self.cfg(key).current
        if norm(readback) != norm(expected):
            raise CaptureError(f"WRITE/READBACK MISMATCH {key}: set {expected!r}, got {readback!r}.")

    def set_named(self, names: Iterable[str], matching, *, mandatory: bool = True) -> str | None:
        for name in names:
            key = self.key(name)
            if not key:
                continue
            c = self.cfg(key)
            matches = [(index, value) for index, value in c.choices if matching(value)]
            if not matches:
                raise CaptureError(
                    f"No requested value available for {key}. "
                    f"Choices: {[v for _, v in c.choices]}"
                )
            index, value = matches[0]
            self.set_choice(key, index, expected=value)
            return value
        if mandatory:
            raise CaptureError(f"No supported config key among {list(names)}")
        return None

    def set_numeric(self, key: str, target: float, *, kind: str) -> str:
        # Only the selectable table is reused; actual values are still read
        # afresh after EVERY write and checked again in the captured EXIF.
        # Lens changes can alter aperture choice indices; refresh before writing.
        c = self.cfg(key) if kind == "aperture" else (self.numeric_choices.get(key) or self.cfg(key))
        candidates = []
        for index, label in c.choices:
            try:
                actual = parse_time(label) if kind == "shutter" else parse_positive_number(label)
            except ValueError:
                continue
            matches = (shutter_choice_matches(label, target) if kind == "shutter"
                       else approx_stops(actual, target, 0.015))
            if matches:
                candidates.append((abs(stops(actual, target)), index, label))
        if not candidates:
            raise CaptureError(f"{kind}={target} not selectable from {key}: {[v for _, v in c.choices]}")
        _, index, label = min(candidates)
        if c.readonly:
            raise CaptureError(f"Cannot write {kind}: {key} is readonly.")
        self.command(["gphoto2", "--set-config-index", f"{key}={index}"], log=self.log_path)
        readback = self.cfg(key).current
        try:
            actual = parse_time(readback) if kind == "shutter" else parse_positive_number(readback)
        except ValueError as exc:
            raise CaptureError(f"Cannot parse {kind} readback {readback!r} for {key}") from exc
        matches = (shutter_choice_matches(readback, target) if kind == "shutter"
                   else approx_stops(actual, target, 0.015))
        if not matches:
            raise CaptureError(f"WRITE/READBACK MISMATCH {key}: requested {target}, got {readback!r}.")
        return label

    def setup_quality(self) -> None:
        quality_keys = [self.key(x) for x in ("imagequality", "imageformat")]
        quality_keys = [x for x in quality_keys if x]
        if not quality_keys:
            raise CaptureError("Cannot locate imagequality/imageformat in gphoto2; set RAW+JPEG on camera and update gphoto2.")
        best = None
        for key in quality_keys:
            c = self.cfg(key)
            for index, value in c.choices:
                n = norm(value)
                nef_jpeg = re.fullmatch(r"nef\+(?:basic|normal|fine)\*?", value.strip(), re.I)
                if (("raw" in n or "nef" in n) and ("jpeg" in n or "jpg" in n)) or nef_jpeg:
                    rank = (4 if "fine" in n else (2 if "normal" in n else 1))
                    if "fine" in n and ("*" in value or "star" in n or "optimal" in n):
                        rank += 1
                    if best is None or rank > best[0]:
                        best = (rank, key, index, value)
        if best is None:
            raise CaptureError("No RAW+JPEG option advertised by gphoto2. "
                               "Choose NEF(RAW)+JPEG fine in Z5 photo menu and inspect --get-config imagequality.")
        _, key, index, label = best
        self.set_choice(key, index, expected=label)
        print(f"[Quality] {label} (checked)")
        # Original Canon script used a smaller JPEG, while RAW remains high-resolution.
        # Small JPEG is the nearest Z5-compatible equivalent.
        size_key = self.key("imagesize")
        if size_key:
            c = self.cfg(size_key)
            small = next(((i, v) for i, v in c.choices if norm(v) in ("small", "s")), None)
            if not small:
                dims = []
                for i, v in c.choices:
                    m = re.search(r"(\d{3,5})\s*[xX×]\s*(\d{3,5})", v)
                    if m:
                        dims.append((int(m.group(1))*int(m.group(2)), i, v))
                if dims:
                    _, index, label = min(dims)
                    small = (index, label)
            if small:
                self.set_choice(size_key, small[0], expected=small[1])
                print(f"[JPEG size] {small[1]} (camera Small / nearest small)")
            else:
                print(f"[Warning] Could not choose JPEG Small; current: {c.current}. Configure it manually.")
        else:
            print("[Warning] Image size control unavailable; camera's current JPEG size will be used.")

    def setup_storage(self, target: str = "card") -> None:
        key = self.key("capturetarget")
        if key:
            c = self.cfg(key)
            choices = [(i, v) for i, v in c.choices
                       if (("card" in v.lower() or "sd" in v.lower()) if target == "card"
                           else ("ram" in v.lower() or "memory" == norm(v)))]
            if choices:
                index, label = choices[0]
                self.set_choice(key, index, expected=label)
                self.storage_selection = (key, index)
                print(f"[Storage] {label}; JPEG+NEF downloaded to computer")
                if target == "ram":
                    print("[Storage] RAM mode: do not assume an SD backup. Files must download before the USB session closes.")
            else:
                raise CaptureError(f"No {target} capture target: {[v for _, v in c.choices]}")
        else:
            raise CaptureError("Cannot verify capture storage; stopping before capture.")

    def setup_wb(self, name: str) -> None:
        k = self.key("whitebalance")
        if not k:
            raise CaptureError("whitebalance is not remotely accessible. Set a fixed (not Auto) WB on Z5 first.")
        c = self.cfg(k)
        desired = next(((i, v) for i, v in c.choices if norm(v) == norm(name)), None)
        if desired is None:
            raise CaptureError(f"WB={name} unavailable. Choices: {[v for _, v in c.choices]}")
        self.set_choice(k, desired[0], expected=desired[1])
        print(f"[WB] {desired[1]} (fixed)")

    def disable_auto_iso(self) -> None:
        # Z5 exposes two distinct Nikon properties. Its photo-menu switch
        # matches autoiso; isoauto may report On and reject writes even when
        # the user has confirmed the photo-menu Auto ISO switch is Off.
        # Use one verified interface, preferring autoiso, rather than writing both.
        for name in ("autoiso", "isoauto"):
            k = self.key(name)
            if not k:
                continue
            c = self.cfg(k)
            off = next(((i, v) for i, v in c.choices if norm(v) in ("off", "disable", "disabled", "false")), None)
            if off is None:
                raise CaptureError(f"Cannot turn off {k}; choices: {[v for _, v in c.choices]}")
            self.set_choice(k, off[0], expected=off[1])
            print(f"[Auto ISO] {k}: Off")
            return
        raise CaptureError("Cannot verify Auto ISO OFF: neither autoiso nor isoauto is available.")

    def setup_optional_reduction(self) -> None:
        # Turn off any advertised NR to preserve sensor noise for PWM experiments.
        for name in ("longexpnr", "highisonr"):
            k = self.key(name)
            if not k:
                continue
            c = self.cfg(k)
            off = next(((i, v) for i, v in c.choices if norm(v) in ("off", "disable", "disabled")), None)
            if off:
                try:
                    self.set_choice(k, off[0], expected=off[1])
                    print(f"[NR] {k}: Off")
                except CaptureError as exc:
                    if self.session is not None and self.session.broken:
                        raise
                    print(f"[Warning] Cannot set {name}: {exc}")

    def capture(self, base: Path, *, timeout: float = 150) -> tuple[Path, Path]:
        base.parent.mkdir(parents=True, exist_ok=True)
        existing = [p for p in base.parent.glob(base.name + ".*") if p.is_file()]
        if existing:
            raise CaptureError(f"Target filename already has files: {existing}. Refusing overwrite.")
        # Select storage in the same USB session as capture. Download both RAW
        # and JPEG events before closing RAM sessions; --keep is not an SD backup in RAM mode.
        selection = getattr(self, "storage_selection", None)
        if selection is None:
            raise CaptureError("Capture storage was not configured; stopping before capture.")
        key, index = selection
        command = ["gphoto2", "--set-config-index", f"{key}={index}",
                   "--keep", "--capture-image-and-download", "--filename", f"{base}.%C",
                   "--wait-event-and-download=5s"]
        self.command(command, timeout=timeout, log=self.log_path)
        jpgs = sorted([p for p in base.parent.glob(base.name + ".*")
                       if p.suffix.lower() in (".jpg", ".jpeg")])
        raws = sorted([p for p in base.parent.glob(base.name + ".*")
                       if p.suffix.lower() == ".nef"])
        if len(jpgs) != 1 or len(raws) != 1 or not jpgs[0].stat().st_size or not raws[0].stat().st_size:
            raise CaptureError(
                f"Capture incomplete, JPEG={jpgs} NEF={raws}. "
                "Stopped rather than silently saving an unpaired sample. "
                "Confirm Z5 image quality is NEF+JPEG, SD slot role is not RAW-Slot1/JPEG-Slot2, "
                "and gphoto2 actually downloads both files. No camera-file deletion was requested; "
                "check the camera card to confirm whether a new photo exists."
            )
        return jpgs[0], raws[0]


def read_exif(path: Path) -> dict:
    stdout = run_cmd(["exiftool", "-j", "-n", "-ExposureTime", "-ISO", "-FNumber", "-Model", str(path)])
    try:
        d = json.loads(stdout)[0]
        t = parse_time(str(d["ExposureTime"]))
        iso = parse_positive_number(str(d["ISO"]))
        fnum = parse_positive_number(str(d["FNumber"]))
        if t <= 0:
            raise ValueError("ExposureTime <=0")
        return {"t": t, "iso": iso, "n": fnum, "model": d.get("Model", "")}
    except (KeyError, ValueError, IndexError, json.JSONDecodeError) as exc:
        raise CaptureError(f"Cannot read actual shutter/ISO/aperture from EXIF in {path}: {stdout}") from exc


def gray_mean(path: Path) -> float:
    # Threshold is measured on camera JPEG, NOT NEF, preserving the old behavior.
    with Image.open(path) as im:
        gray = ImageOps.grayscale(im)
        return float(ImageStat.Stat(gray).mean[0])


def choose_shutters(cfg: Config) -> list[tuple[str, float]]:
    """Require every planned shutter stop, retaining its canonical seconds."""
    selected: list[tuple[str, float]] = []
    used_labels: set[str] = set()
    for canonical in SHUTTER_PLAN:
        desired = parse_time(canonical)
        matching = [label for _, label in cfg.choices
                    if label not in used_labels and shutter_choice_matches(label, desired)]
        if not matching:
            raise CaptureError(
                f"Camera cannot set planned shutter {canonical}; "
                f"control={cfg.path}; supported: {[v for _, v in cfg.choices]}. "
                "Rounded decimal labels are not treated as exact fast shutter stops."
            )
        label = min(matching, key=lambda lab: abs(stops(parse_time(lab), desired)))
        selected.append((label, desired))
        used_labels.add(label)
    return selected


def choose_apertures(cfg: Config) -> list[tuple[str, float]]:
    """Require f/16; never substitute another lens aperture."""
    target = APERTURE_PLAN[0]
    candidates = []
    for _, label in cfg.choices:
        try:
            value = parse_positive_number(label)
        except ValueError:
            continue
        if approx_stops(value, target, 0.015):
            candidates.append((label, value))
    if not candidates:
        raise CaptureError(f"Lens cannot set required fixed f/16; supported: {[v for _, v in cfg.choices]}")
    label, _ = min(candidates, key=lambda pair: abs(stops(pair[1], target)))
    return [(label, target)]


def choose_isos(cfg: Config) -> list[tuple[str, float]]:
    available = []
    for _, label in cfg.choices:
        try:
            available.append((label, parse_positive_number(label)))
        except ValueError:
            pass
    selected: list[tuple[str, float]] = []
    for planned in ISO_PLAN:
        candidates = [(lab, v) for lab, v in available if approx_stops(v, planned, 0.015)]
        if not candidates:
            raise CaptureError(f"Camera cannot set planned ISO {planned}; supported: {[v for _, v in cfg.choices]}")
        selected.append(candidates[0])
    return selected


def verify_actual(meta: dict, t: float, iso: float, n: float, path: Path) -> None:
    if not (approx_stops(meta["t"], t, 0.22) and
            approx_stops(meta["iso"], iso, 0.035) and
            approx_stops(meta["n"], n, 0.015)):
        raise CaptureError(
            f"EXIF mismatch for {path}: requested T={t:.8g}, ISO={iso}, N={n}; "
            f"captured T={meta['t']:.8g}, ISO={meta['iso']}, N={meta['n']}. "
            "Stop: check Auto ISO OFF, Z5 in M, lens controls and shutter lock."
        )


def write_csv_row(path: Path, fields: list, *, initialize: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w" if initialize else "a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(fields)


def main() -> None:
    global GPHOTO_SUDO
    parser = argparse.ArgumentParser(description="Nikon Z5 JPEG+NEF capture: fixed f/16, 12 shutter stops x 7 ISO stops")
    parser.add_argument("category", help="e.g., static / still_life")
    parser.add_argument("lighting", choices=("10", "1000"), help="original lighting/lux label")
    parser.add_argument("--save-dir", type=Path, default=Path(__file__).resolve().parent / "save")
    parser.add_argument("--counter", type=Path, default=Path(__file__).resolve().parent / "counter")
    parser.add_argument("--wb", default=WB_DEFAULT, help="fixed WB choice label (default: Fluorescent)")
    parser.add_argument("--all-pairs", action="store_true", help="disable original random 50%% subsampling")
    parser.add_argument("--seed", type=int, help="fix random coin-flip sequence for reproducibility")
    parser.add_argument("--sudo-gphoto2", action="store_true", help="use sudo -n only for gphoto2; run sudo -v in the launching terminal first")
    parser.add_argument("--reference-only", action="store_true", help="capture one P-mode JPEG+NEF pair and stop before M mode")
    parser.add_argument("--max-captures", type=int, help="limit M-mode capture attempts, excluding the P reference")
    parser.add_argument("--capture-target", choices=("card", "ram"), default="card", help="ram downloads directly to computer without a guaranteed SD backup; card retains the original storage policy")
    parser.add_argument("--persistent-usb", action="store_true", help="keep one gphoto2 shell connection open for configuration and capture")
    parser.add_argument("--focus-policy", choices=("af-once", "manual"), default="af-once", help="af-once: one AF before reference, no AF for later captures; manual: user-prepared fixed focus")
    parser.add_argument("--full-config-paths", action="store_true", help="disable unique short-name config optimization for troubleshooting")
    args = parser.parse_args()
    if args.max_captures is not None and args.max_captures < 1:
        parser.error("--max-captures must be positive")
    if args.focus_policy == "af-once" and not args.persistent_usb:
        parser.error("--focus-policy af-once requires --persistent-usb; use the supplied launcher")
    GPHOTO_SUDO = args.sudo_gphoto2
    for executable in ("gphoto2", "exiftool"):
        if not shutil.which(executable):
            raise CaptureError(f"Missing executable: {executable}")
    if GPHOTO_SUDO:
        run_cmd(["sudo", "-n", "-v"])

    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.category):
        parser.error("category may contain only letters, numbers, _ and -")
    if not args.counter.is_file():
        args.counter.parent.mkdir(parents=True, exist_ok=True)
        args.counter.write_text("1\n", encoding="utf-8")
        print(f"[Counter] Initialized {args.counter} to 1")
    obj_id = args.counter.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", obj_id):
        raise CaptureError(f"Invalid scene ID in {args.counter}: {obj_id!r}")

    save_root = args.save_dir.expanduser().resolve()
    scene_name = f"{obj_id}_{args.category}"
    scene_root = save_root / scene_name
    cube_root = scene_root / args.lighting
    auto_base = scene_root / f"{args.lighting}_auto"
    data_csv = cube_root / "data.csv"
    log_path = scene_root / f"{args.lighting}_log.txt"
    metadata_path = cube_root / "capture_plan.json"
    cube_root.mkdir(parents=True, exist_ok=True)
    if data_csv.exists() and data_csv.stat().st_size:
        raise CaptureError(f"Existing data.csv found: {data_csv}. "
                           "Use a new scene ID or move the previous run to avoid corrupting the dataset.")

    print(f"[Output] {cube_root}")
    print("[Preflight] Camera photo mode, USB, charged battery, no flash, tripod, fixed scene and lighting.")
    detect_camera()
    input("\n[STEP 1] Turn Z5 physical dial to P (automatic exposure), "
          "disable flash, then press Enter: ")
    cam = GPhoto(log_path, persistent=args.persistent_usb, short_config_names=not args.full_config_paths)
    cam.refresh_keys()
    mode_key = cam.key("expprogram")
    if not mode_key or norm(cam.cfg(mode_key).current) != "p":
        raise CaptureError("P mode could not be verified. Set physical dial to P before capture.")
    original = {}
    for name in ("capturetarget", "imagequality", "imagesize", "whitebalance", "iso", "isoauto", "autoiso", "longexpnr", "highisonr", "focusmode", "focusmetermode", "autofocus", "capturemode"):
        key = cam.key(name)
        if key:
            original[key] = cam.cfg(key).current
    (scene_root / "original_settings.json").write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    focus_policy = {"policy": args.focus_policy, "af_drive_count": 0,
                    "reference_visually_confirmed": False, "visual_focus_confirmation_required": False}
    if args.focus_policy == "af-once":
        ensure_afs(cam)
        release_key = cam.key("capturemode")
        if not release_key or norm(cam.cfg(release_key).current) != "singleshot":
            raise CaptureError("Set Single Shot release mode before starting automatic-focus capture.")
    cam.setup_storage(args.capture_target)
    cam.setup_quality()
    cam.setup_wb(args.wb)
    cam.disable_auto_iso()
    cam.setup_optional_reduction()

    if args.focus_policy == "af-once":
        focus_policy.update(autofocus_once(cam))
        focus_policy["af_drive_count"] = 1
        focus_policy["visual_focus_confirmation_required"] = False
    # Camera's physical mode dial cannot reliably be changed with gphoto2.
    iso_key = cam.key("iso")
    if not iso_key:
        raise CaptureError("Cannot read reference ISO before capture.")
    reference_iso = parse_positive_number(cam.cfg(iso_key).current)
    jpg_auto, raw_auto = cam.capture(auto_base)
    auto = read_exif(jpg_auto)
    if not approx_stops(auto["iso"], reference_iso, 0.035):
        raise CaptureError(f"Reference ISO mismatch: configured {reference_iso:g}, EXIF {auto['iso']:g}; files preserved, stopping.")
    auto_gray = gray_mean(jpg_auto)
    print(f"[AUTO] T={auto['t']:.8g}s ISO={auto['iso']:g} N=f/{auto['n']:g}; "
          f"JPEG mean={auto_gray:.2f}, JPEG={jpg_auto.name}, RAW={raw_auto.name}")
    raw_meta = read_exif(raw_auto)
    verify_actual(raw_meta, auto["t"], auto["iso"], auto["n"], raw_auto)
    reference_check = {"jpeg": auto, "nef": raw_meta, "gray_mean": auto_gray,
                       "capture_target": args.capture_target, "focus_policy": focus_policy}
    (scene_root / "reference_check.json").write_text(json.dumps(reference_check, indent=2) + "\n", encoding="utf-8")
    if args.focus_policy == "af-once":
        print(f"[Reference saved] {jpg_auto}. Optional visual check before switching modes; no YES input required. Ctrl-C stops.", flush=True)
    if args.reference_only:
        print(f"[Reference complete] One JPEG+NEF pair verified. Stopped before M mode. Files: {scene_root}")
        return

    # Nikon capture enters PC control mode. Close it before asking the user
    # to operate the physical dial; reopening also discards cached P-mode properties.
    if cam.session is not None:
        if not cam.session.close():
            raise CaptureError("Could not confirm USB session exit; stop before switching modes.")
        print("[USB] P-mode session closed; physical mode-dial control released.")
    input("\n[STEP 2] Turn Z5 physical dial to M (manual), "
          "keep power ON and focus unchanged (AF-S for af-once), do not press shutter/AF-ON or touch lens, "
          "keep Auto ISO OFF, then press Enter: ")
    if args.persistent_usb:
        cam = GPhoto(log_path, persistent=True, short_config_names=not args.full_config_paths)
    cam.refresh_keys()  # Nikon choices can change with mode.
    mode_key = cam.key("expprogram")
    mode_value = cam.cfg(mode_key).current if mode_key else "missing interface"
    if norm(mode_value) != "m":
        raise CaptureError(f"M mode could not be verified (read {mode_value!r}); stopping before batch capture.")
    if args.focus_policy == "af-once":
        ensure_afs(cam, allow_write=False)
        focus_policy["m_session"] = disable_capture_af(cam)
    # A fresh M-mode GPhoto object has no storage_selection from the P session.
    # Reinitialize and verify storage before any M-mode capture is permitted.
    cam.setup_storage(args.capture_target)
    cam.disable_auto_iso()
    cam.setup_wb(args.wb)
    cam.setup_optional_reduction()

    # Nikon's generic ExposureTime interface has only 0.0001 s precision.
    # Its rounded labels are also used by the driver when WRITING, so e.g.
    # selecting 0.0002s actually sets 1/5000, not the planned 1/4000.
    # The Nikon-specific interface preserves numerator/denominator values.
    k_t = cam.key("shutterspeed2") or cam.key("shutterspeed")
    k_i = cam.key("iso")
    k_n = cam.key("f-number") or cam.key("aperture")
    if not all((k_t, k_i, k_n)):
        raise CaptureError(f"Missing remote controls: shutter={k_t}, iso={k_i}, aperture={k_n}. "
                           f"Available keys: {cam.keys}")
    assert k_t is not None and k_i is not None and k_n is not None
    shutter_cfg, iso_cfg, aperture_cfg = cam.cfg(k_t), cam.cfg(k_i), cam.cfg(k_n)
    shutters = choose_shutters(shutter_cfg)
    isos = choose_isos(iso_cfg)
    apertures = choose_apertures(aperture_cfg)
    cam.numeric_choices = {c.path: c for c in (shutter_cfg, iso_cfg, aperture_cfg)}
    # Fix and verify f/16 after entering M, before traversing shutter/ISO pairs.
    cam.set_numeric(k_n, APERTURE_PLAN[0], kind="aperture")
    print("[Aperture] M-mode f/16 fixed and read back; P reference unchanged.")

    print("\n[Acquisition plan]")
    print("  Shutter control:", k_t)
    print("  T (12 requested stops, 1/4000s to 0.5s, fast to slow):", [v for v, _ in shutters])
    print("  ISO (all planned stops):", [v for v, _ in isos])
    print("  N (fixed f/16):", [v for v, _ in apertures])
    print(f"  Full cube={len(shutters)*len(isos)*len(apertures)} settings; "
          f"subsampling={'OFF' if args.all_pairs else '50% random'}; EV=[-{EV_RANGE},+{EV_RANGE}]")

    metadata = {
        "camera": "Nikon Z5", "scene": scene_name, "lighting": args.lighting,
        "auto_jpeg": str(jpg_auto.relative_to(save_root)),
        "auto_raw": str(raw_auto.relative_to(save_root)),
        "auto_exposure": auto, "auto_gray": auto_gray,
        "shutter_control": k_t,
        "shutters": [{"label": lab, "seconds": val} for lab, val in shutters],
        "isos": [{"label": lab, "iso": val} for lab, val in isos],
        "apertures": [{"label": lab, "fnumber": val} for lab, val in apertures],
        "ev_range": EV_RANGE, "gray_min": GRAY_MIN, "gray_max": GRAY_MAX,
        "random_subsample_probability": 1.0 if args.all_pairs else 0.5,
        "random_seed": args.seed, "focus_control": "af_once_then_no_capture_af" if args.focus_policy == "af-once" else "manual",
        "focus_policy": focus_policy,
        "white_balance": args.wb,
        "capture_target": args.capture_target,
        "max_capture_attempts": args.max_captures,
        "persistent_usb": args.persistent_usb,
        "config_addressing": "full_paths" if args.full_config_paths else "unique_short_names",
    }
    metadata_path.write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[Plan ready] Starting M-mode capture (limit={args.max_captures or 'full cube'}); Ctrl-C stops.", flush=True)

    # Original columns are kept first; appended RAW/gray/actual-EXIF metadata.
    header = ["Path", "Object_name", "Object_id", "Category", "EV_offset", "Lux",
              "Shutter_speed", "ISO", "F-Number", "Raw_path", "Gray_mean",
              "Actual_Shutter_seconds", "Actual_ISO", "Actual_FNumber"]
    write_csv_row(data_csv, header, initialize=True)
    write_csv_row(data_csv, [str(jpg_auto.relative_to(save_root)), scene_name, obj_id,
                             args.category, "auto", args.lighting,
                             auto["t"], auto["iso"], auto["n"],
                             str(raw_auto.relative_to(save_root)), f"{auto_gray:.4f}",
                             auto["t"], auto["iso"], auto["n"]])

    valid_ev = {e: True for e in range(-EV_RANGE, EV_RANGE + 1)}
    rng = random.Random(args.seed)
    total = len(shutters)*len(isos)*len(apertures)
    progress = accepted = rejected = errors = sampled = 0
    last_requested: dict[str, float] = {"aperture": APERTURE_PLAN[0]}
    print("\n[Start capture]", flush=True)
    for s, (t_label, t) in enumerate(shutters):
        if args.max_captures is not None and sampled >= args.max_captures:
            break
        for i, (iso_label, iso) in enumerate(isos):
            if args.max_captures is not None and sampled >= args.max_captures:
                break
            for f, (n_label, n) in enumerate(apertures):
                if args.max_captures is not None and sampled >= args.max_captures:
                    break
                progress += 1
                percent = round(progress*100/total)
                bar = "#"*int(progress*20/total) + "-"*(20-int(progress*20/total))
                print(f"\r[{bar}] {percent}% | saved={accepted}, rejected={rejected}",
                      end="", flush=True)
                # Positive EV means brighter than auto reference. Unlike the old
                # index-based formula, the aperture has the correct NEGATIVE sign.
                ev_exact = stops(t, auto["t"]) + stops(iso, auto["iso"]) - 2*stops(n, auto["n"])
                ev_off = round(ev_exact)
                if ev_off not in valid_ev or not valid_ev[ev_off]:
                    continue
                if not args.all_pairs and rng.randrange(2) != 1:
                    continue
                sampled += 1
                base = cube_root / str(ev_off) / f"{s}_{i}_{f}"
                try:
                    # Set -> read back each camera control; numeric values will be
                    # checked against the actual captured EXIF as well.
                    for kind, key, value in (("aperture", k_n, n),
                                             ("shutter", k_t, t),
                                             ("iso", k_i, iso)):
                        previous = last_requested.get(kind)
                        if previous is None or not approx_stops(previous, value, 0.005):
                            cam.set_numeric(key, value, kind=kind)
                            last_requested[kind] = value
                    jpg, raw = cam.capture(base)
                    actual = read_exif(jpg)
                    verify_actual(actual, t, iso, n, jpg)
                    avg = gray_mean(jpg)
                except CaptureError as exc:
                    errors += 1
                    print(f"\n[STOP] Setting #{progress}, target T={t_label} ISO={iso_label} N={n_label}\n{exc}")
                    print(f"[Preserved] Files and run log: {cube_root}. "
                          "Fix problem; use a NEW scene ID to restart a clean cube.")
                    raise

                if avg > GRAY_MAX or avg < GRAY_MIN:
                    rejected += 1
                    # Same deletion/pruning principle as the old script, but only
                    # prune in the physically valid direction.
                    if avg > GRAY_MAX and ev_off > 0:
                        for e in range(ev_off, EV_RANGE+1):
                            valid_ev[e] = False
                    elif avg < GRAY_MIN and ev_off < 0:
                        for e in range(-EV_RANGE, ev_off+1):
                            valid_ev[e] = False
                    jpg.unlink()
                    raw.unlink()
                    print(f"\n[Reject] EV={ev_off:+d}, T={t_label}, ISO={iso_label}, "
                          f"N={n_label}, gray={avg:.2f}; deleted JPEG+NEF locally")
                else:
                    accepted += 1
                    write_csv_row(data_csv,
                                  [str(jpg.relative_to(save_root)), scene_name, obj_id,
                                   args.category, ev_off, args.lighting,
                                   t_label, int(iso), n_label,
                                   str(raw.relative_to(save_root)), f"{avg:.4f}",
                                   actual["t"], actual["iso"], actual["n"]])
                    print(f"\n[Keep] EV={ev_off:+d}, T={t_label}, ISO={iso_label}, "
                          f"N={n_label}, gray={avg:.2f}; JPEG+NEF verified")

    print()  # terminate the progress bar line

    # Clean only empty numbered EV bins, never metadata/log/reference images.
    for p in cube_root.iterdir():
        if p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    run_kind = f"limited ({args.max_captures} M-mode attempts maximum)" if args.max_captures is not None else "full grid traversal"
    print(f"\n[Complete] Mode={run_kind}; Valid cube pairs={accepted}, brightness-rejected={rejected}, "
          f"randomly attempted={sampled}, total grid={total}")
    print(f"CSV: {data_csv}\nLog: {log_path}\nPlan: {metadata_path}")
    battery = cam.key("batterylevel")
    if battery:
        try:
            print(f"[Battery] {cam.cfg(battery).current}")
        except CaptureError as exc:
            print(f"[Battery] Unavailable ({exc})")
    print(f"[Scene ID] {obj_id}; counter file: {args.counter}. "
          "Launchers create a fresh output/counter per run. Direct callers reusing an output root must choose a new scene ID.")


if __name__ == "__main__":
    try:
        main()
    except (CaptureError, FocusError, OSError, EOFError, KeyboardInterrupt) as exc:
        print(f"\n[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
