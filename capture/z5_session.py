"""One gphoto2 process/USB session; no automatic retries or extra captures."""
import atexit
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import tempfile
import time


class SessionError(RuntimeError):
    pass


class GPhotoSession:
    PROMPT = re.compile(rb"gphoto2: \{[^\r\n}]*\} [^\r\n]*> $")
    ERROR = re.compile(r"(?m)^\s*(?:\*\*\* Error\b|ERROR:|Invalid command\.)")

    def __init__(self, log_path, sudo=False):
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        # Preserve this directory on failures, including partial image downloads.
        self.download_dir = Path(tempfile.mkdtemp(prefix=".usb_download_", dir=self.log_path.parent))
        executable = shutil.which("gphoto2")
        if not executable:
            raise SessionError("Missing executable: gphoto2")
        prefix = ["sudo", "-n", "env", "LANG=C", "LC_ALL=C"] if sudo else []
        self.proc = subprocess.Popen(
            prefix + [executable, "--quiet", "--keep", "--filename", str(self.download_dir / "incoming.%C"), "--shell"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=dict(os.environ, LANG="C", LC_ALL="C"), bufsize=0,
        )
        self.broken = False
        atexit.register(self.close)
        try:
            self._read_prompt(45, "startup")
        except Exception:
            self.close()
            raise

    def _record(self, command, output):
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n[gphoto2 persistent] {command}\n{output}\n")

    def _read_prompt(self, timeout, command):
        deadline = time.monotonic() + timeout
        data = bytearray()
        while True:
            match = self.PROMPT.search(data)
            if match:
                output = data[:match.start()].decode("utf-8", errors="replace").replace("\r", "")
                # Noninteractive gphoto2 echoes each command; exclude it from config parsing.
                if output.startswith(command + "\n"):
                    output = output[len(command) + 1:]
                self._record(command, output)
                if self.ERROR.search(output):
                    self.broken = True
                    raise SessionError(f"Persistent camera command failed: {command}\n{output}")
                return output
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.broken = True
                self._record(command, data.decode("utf-8", errors="replace"))
                raise SessionError(f"Camera command timed out: {command}. No automatic retry. Partial files: {self.download_dir}")
            ready, _, _ = select.select([self.proc.stdout], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                self.broken = True
                output = data.decode("utf-8", errors="replace")
                self._record(command, output)
                raise SessionError(f"Camera session ended during {command}:\n{output}")
            data.extend(chunk)

    def command(self, command, timeout=50):
        if self.broken or self.proc.poll() is not None:
            raise SessionError("Camera session is unavailable; stop without retrying capture.")
        # No OS shell is involved. Commands are restricted to the operations below.
        if "\n" in command or "\r" in command:
            raise SessionError("Unexpected newline in camera command.")
        try:
            self.proc.stdin.write((command + "\n").encode())
        except (BrokenPipeError, OSError) as exc:
            self.broken = True
            raise SessionError("Camera session input closed.") from exc
        started = time.monotonic()
        try:
            return self._read_prompt(timeout, command)
        finally:
            elapsed = time.monotonic() - started
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[timing] {command}: {elapsed:.3f}s\n")

    def _has_pair(self):
        files = list(self.download_dir.iterdir())
        return (len(files) == 2
                and sum(p.suffix.lower() in (".jpg", ".jpeg") for p in files) == 1
                and sum(p.suffix.lower() == ".nef" for p in files) == 1
                and all(p.is_file() and p.stat().st_size > 0 for p in files))

    def run(self, args, timeout=50, **_kwargs):
        if len(args) == 2 and args[1] == "--list-config":
            return self.command("list-config", timeout)
        if len(args) == 3 and args[1] in ("--get-config", "--set-config-index", "--set-config-value"):
            return self.command(args[1][2:] + " " + args[2], timeout)
        if "--capture-image-and-download" not in args:
            raise SessionError(f"Unsupported persistent operation: {args}")
        if list(self.download_dir.iterdir()):
            raise SessionError(f"Unprocessed downloads exist: {self.download_dir}; refusing another capture.")
        pattern = args[args.index("--filename") + 1]
        if not pattern.endswith(".%C"):
            raise SessionError("Unexpected download filename pattern.")
        base = Path(pattern[:-3])
        if list(base.parent.glob(base.name + ".*")):
            raise SessionError(f"Existing capture files at {base}; refusing overwrite.")
        # GPhoto.setup_storage has already selected/read back storage in this
        # same session. Reopening a session creates a new GPhoto and requires
        # setup_storage again; do not rewrite unchanged storage every frame.
        output = self.command("capture-image-and-download", timeout)
        # Often both files are already downloaded by capture-image-and-download.
        # Poll only when a partner is missing; never trigger an extra capture.
        deadline = time.monotonic() + min(timeout, 10)
        while not self._has_pair() and time.monotonic() < deadline:
            if len(list(self.download_dir.iterdir())) > 2:
                break
            output += self.command("wait-event-and-download 500ms", min(timeout, 15))
        files = list(self.download_dir.iterdir())
        jpgs = [p for p in files if p.suffix.lower() in (".jpg", ".jpeg")]
        raws = [p for p in files if p.suffix.lower() == ".nef"]
        if len(files) != 2 or len(jpgs) != 1 or len(raws) != 1 or any(p.stat().st_size == 0 for p in files):
            raise SessionError(f"Incomplete or unexpected pair; files preserved: {files}. No automatic retry.")
        for source in (jpgs[0], raws[0]):
            suffix = ".jpg" if source in jpgs else ".nef"
            destination = Path(str(base) + suffix)
            # Exclusive creation also protects against a file appearing after preflight.
            with source.open("rb") as src, destination.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            source.unlink()  # Remove only the temporary computer copy after successful copy.
        return output

    def close(self):
        proc = getattr(self, "proc", None)
        if proc is None:
            return True
        self.proc = None
        closed = False
        try:
            if proc.poll() is None:
                proc.stdin.write(b"quit\n")
                proc.stdin.close()
                proc.stdin = None
                output, _ = proc.communicate(timeout=20)
                self._record("quit", output.decode("utf-8", errors="replace"))
            closed = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            # Do not kill root-owned processes or system camera services.
            print("[USB] Session did not close promptly; no process was forcibly terminated.")
        finally:
            if proc.stdout:
                proc.stdout.close()
        return closed
