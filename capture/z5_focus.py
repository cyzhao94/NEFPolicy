"""Shared AF-once policy; Z5 AF drive and no-AF M captures verified in local tests.

Successful commands are not proof of optical sharpness; callers choose whether
to require a visual review. Body AF-S can be read-only and may need manual setup.
"""
import re


class FocusError(RuntimeError):
    pass


def normalized(value):
    return re.sub(r"[^a-z0-9]", "", value.lower())


def ensure_afs(camera, *, allow_write=True):
    key = camera.key("focusmode")
    if not key:
        raise FocusError("No focusmode interface. Set AF-S on the camera before testing.")
    config = camera.cfg(key)
    if normalized(config.current) == "afs":
        return config.current
    if config.readonly or not allow_write:
        raise FocusError(f"Focus mode is {config.current!r}; interface is read-only or changes are disabled. Set AF-S on body/lens manually, then rerun.")
    choice = next(((i, v) for i, v in config.choices if normalized(v) == "afs"), None)
    if choice is None:
        raise FocusError("AF-S is not advertised by this camera/lens.")
    camera.set_choice(key, choice[0], expected=choice[1])
    return choice[1]


def disable_capture_af(camera):
    """Disable gphoto2's per-capture AF request; this does NOT switch the lens to MF."""
    key = camera.key("autofocus")
    if not key:
        raise FocusError("No per-capture autofocus setting; cannot verify no-refocus policy.")
    config = camera.cfg(key)
    choice = next(((i, v) for i, v in config.choices if normalized(v) in ("off", "disabled", "disable")), None)
    if choice is None:
        raise FocusError(f"Cannot find Autofocus Off: {config.choices}")
    camera.set_choice(key, choice[0], expected=choice[1])
    print("[Focus] Body/lens stays AF-S; gphoto2 per-capture autofocus is OFF.")
    return {"body_focusmode": "AF-S", "capture_autofocus": choice[1]}


def autofocus_once(camera):
    ensure_afs(camera)
    result = disable_capture_af(camera)
    key = camera.key("autofocusdrive")
    if not key:
        raise FocusError("Camera does not advertise autofocusdrive; no AF action was attempted.")
    print("[AF] Executing ONE remote autofocus action; no automatic retries.", flush=True)
    camera.command(["gphoto2", "--set-config-value", key + "=1"], timeout=60, log=camera.log_path)
    result["af_drive_completed_without_reported_error"] = True
    result["visual_focus_confirmation_required"] = True
    print("[AF] Drive command completed. This alone does not prove optical sharpness; inspect the reference photo.")
    return result
