"""Shared CLI input with Unicode-aware editing when GNU readline is available."""
import sys

try:
    import readline  # noqa: F401; importing enables editing for builtins.input.
except ImportError:
    pass  # Keep pipe input and platforms without GNU readline usable.


def read_line(prompt: str, *, output=print) -> str:
    if sys.stdin.isatty() and sys.stdout.isatty():
        # Let the editor own the whole prompt so redraws account for its width.
        return input(prompt)
    # Preserve redirected/buffered input and the caller's output callback.
    output(prompt, end="", flush=True)
    return input()
