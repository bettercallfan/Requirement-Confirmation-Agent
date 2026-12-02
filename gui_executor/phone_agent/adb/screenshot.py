# Modified for ride quote previews and model-protocol compatibility; see NOTICE.
"""Screenshot utilities for capturing Android device screen."""

import base64
import subprocess
from dataclasses import dataclass
from io import BytesIO

from PIL import Image


@dataclass
class Screenshot:
    """Represents a captured screenshot."""

    base64_data: str
    width: int
    height: int
    is_sensitive: bool = False


def get_screenshot(device_id: str | None = None, timeout: int = 10) -> Screenshot:
    """
    Capture a screenshot from the connected Android device.

    Args:
        device_id: Optional ADB device ID for multi-device setups.
        timeout: Timeout in seconds per attempt; failed captures retry once.

    Returns:
        Screenshot object containing base64 data and dimensions.

    Note:
        Failed transfers retry once, then return a black fallback image.
        Explicit capture restrictions set is_sensitive=True. A fallback image
        is not evidence that the physical phone screen is empty.
    """
    adb_prefix = _get_adb_prefix(device_id)

    for attempt in range(2):
        try:
            # Stream binary PNG directly, avoiding a shared remote file and
            # the separate adb pull operation with its five-second timeout.
            result = subprocess.run(
                adb_prefix + ["exec-out", "screencap", "-p"],
                capture_output=True,
                timeout=timeout,
            )
            data = result.stdout
            is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
            output = result.stderr + (b"" if is_png else data)
            if b"Status: -1" in output or b"Failed" in output:
                return _create_fallback_screenshot(is_sensitive=True)
            if result.returncode:
                raise RuntimeError(
                    f"ADB screenshot exited with {result.returncode}: "
                    + output.decode("utf-8", errors="replace")[:300]
                )
            if not is_png:
                raise ValueError("ADB screenshot did not return PNG data")
            with Image.open(BytesIO(data)) as img:
                img.verify()
            with Image.open(BytesIO(data)) as img:
                img.load()  # Reject incomplete images before exposing them.
                width, height = img.size
            return Screenshot(
                base64_data=base64.b64encode(data).decode("utf-8"),
                width=width, height=height, is_sensitive=False,
            )
        except Exception as exc:
            if attempt == 0:
                print(f"Screenshot retry: {exc}")
            else:
                print(f"Screenshot error: {exc}")
    return _create_fallback_screenshot(is_sensitive=False)


def _get_adb_prefix(device_id: str | None) -> list:
    """Get ADB command prefix with optional device specifier."""
    if device_id:
        return ["adb", "-s", device_id]
    return ["adb"]


def _create_fallback_screenshot(is_sensitive: bool) -> Screenshot:
    """Create a black fallback image when screenshot fails."""
    default_width, default_height = 1080, 2400

    black_img = Image.new("RGB", (default_width, default_height), color="black")
    buffered = BytesIO()
    black_img.save(buffered, format="PNG")
    base64_data = base64.b64encode(buffered.getvalue()).decode("utf-8")

    return Screenshot(
        base64_data=base64_data,
        width=default_width,
        height=default_height,
        is_sensitive=is_sensitive,
    )
