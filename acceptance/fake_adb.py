"""Simulated Android device. No commands are forwarded to a physical device."""
import json
import os
from pathlib import Path
import sys

root = Path(os.environ["FAKE_ADB_DIR"])
args = sys.argv[1:]
if args[:1] == ["-s"]:
    args = args[2:]
with (root / "commands.jsonl").open("a") as log:
    print(json.dumps(args), file=log)

state = root / "state"
if args == ["version"]:
    print("Android Debug Bridge version 1.0.41")
elif args[:1] == ["devices"]:
    print("List of devices attached\nemulator-5560\tdevice\n")
elif args == ["get-state"]:
    print("device")
elif args[:3] == ["shell", "am", "force-stop"]:
    state.write_text("home")
elif args[:2] == ["shell", "monkey"]:
    print("Events injected: 1")
elif args[:3] == ["shell", "ime", "list"]:
    print("com.android.adbkeyboard/.AdbIME")
elif args[:3] == ["shell", "dumpsys", "window"]:
    print("mCurrentFocus=Window{ com.sdu.didi.psnger/.MainActivity }")
elif args[:3] == ["shell", "input", "tap"]:
    expected, target = {"home": ([50, 50], "search"),
                        "search": ([27, 35], "quote")}[state.read_text()]
    if list(map(int, args[3:5])) != expected:
        sys.exit("Unexpected tap")
    state.write_text(target)
elif args == ["exec-out", "screencap", "-p"]:
    sys.stdout.buffer.write((root / "screen.png").read_bytes())
elif args[:2] in (["exec-out", "cat"], ["shell", "cat"]):
    print((root / (state.read_text() + ".xml")).read_text())
elif args[:3] == ["shell", "uiautomator", "dump"]:
    print("UI hierarchy dumped")
elif args[:3] == ["shell", "rm", "-f"]:
    pass
else:
    sys.exit("Unexpected simulated device command: " + repr(args))
