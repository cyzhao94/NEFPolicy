#!/usr/bin/env bash
# Independent fixed-f/16 shutter/ISO grid, using the existing Mac environment and USB RAM path.

# bash "./run_capture.sh"

set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${HERE}/capture_env.sh"
if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  echo "Usage: bash run_capture.sh [CATEGORY [10|1000]] [Python options]"
  echo "No arguments: static 1000, fixed f/16, 12 shutter x 7 ISO stops, unique output directory."
  echo "Defaults: --all-pairs --capture-target ram --persistent-usb --sudo-gphoto2"
  echo "Example: bash run_capture.sh static 1000 --wb Daylight"
  "${PYTHON}" "${HERE}/z5_capture.py" --help
  exit 0
fi
CATEGORY="static"
LIGHTING="1000"
if [[ $# -gt 0 && "$1" != --* ]]; then CATEGORY="$1"; shift; fi
if [[ $# -gt 0 && "$1" != --* ]]; then LIGHTING="$1"; shift; fi
if [[ ! "${CATEGORY}" =~ ^[A-Za-z0-9_-]+$ || ! "${LIGHTING}" =~ ^(10|1000)$ ]]; then
  echo "Category: letters/digits/_/- only; lighting must be 10 or 1000." >&2
  exit 2
fi
RUN_ID="$(date +%Y%m%d_%H%M%S)_$$"
OUTPUT="${HERE}/captures/${RUN_ID}"
echo "F/16 GRID: one unchanged P reference, then 84 M-mode shutter/ISO combinations (existing filters apply)."
echo "Start in P, photo mode, AF-S, Single-point AF, Single Shot, Auto ISO OFF, flash OFF."
echo "Program drives AF ONCE before the reference; no YES input is required."
echo "Keep AF-S throughout; do not power-cycle, press shutter/AF-ON or touch lens after reference focus."
echo "Only switch to M at STEP 2 after the P-mode USB session has closed."
echo "Only two Enter prompts: ready in P, then switched to M. After the M prompt, verified setup and capture proceed automatically. Ctrl-C stops."
echo "Settings: Internal RAM, NEF+Fine*, Small JPEG, Fluorescent WB (unless overridden), available NR OFF."
echo "Files download to this Mac; an SD backup is NOT guaranteed."
echo "Brightness-rejected local JPEG+NEF pairs are deleted by the dataset rule."
echo "Default output (Python options may override): ${OUTPUT}"
sudo -v
exec "${PYTHON}" "${HERE}/z5_capture.py" "${CATEGORY}" "${LIGHTING}" \
  --save-dir "${OUTPUT}" --counter "${OUTPUT}/counter" \
  --sudo-gphoto2 --capture-target ram --persistent-usb --focus-policy af-once --all-pairs "$@"
