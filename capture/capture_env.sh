#!/usr/bin/env bash
# Shared local environment. Source from a launcher; never installs packages.
PWM_PROJECT="./your_project"
export PATH="/opt/local/bin:${PWM_PROJECT}/.tools/exiftool:${PATH}"
if [[ -n "${PWM_PYTHON:-}" ]]; then
  PYTHON="${PWM_PYTHON}"
elif [[ -x "${HERE}/.venv/bin/python" ]]; then
  PYTHON="${HERE}/.venv/bin/python"
elif [[ -x "${PWM_PROJECT}/.venv/bin/python" ]]; then
  PYTHON="${PWM_PROJECT}/.venv/bin/python"
else
  PYTHON="$(command -v python3)"
fi
for PWM_FILE in z5_capture.py z5_session.py z5_focus.py; do
  if [[ ! -f "${HERE}/${PWM_FILE}" ]]; then
    echo "Missing required file: ${HERE}/${PWM_FILE}" >&2
    exit 1
  fi
done
"${PYTHON}" -c 'import PIL, shutil, sys; missing=[x for x in ("gphoto2", "exiftool") if not shutil.which(x)]; sys.exit("Missing tools: " + ", ".join(missing) if missing else 0)'
