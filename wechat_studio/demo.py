"""Bundled demo extraction to a stable, per-state location, never refreshing evidence.

Keep these files for as long as their queue state exists: later human review checks
their digests. Existing edited files are not replaced; start a new state instead.
"""

import os
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

from .safety import WorkflowError, reject_symlink_path

_FILES = ("article.json", "assets/cover.png", "assets/flow.png")


@contextmanager
def demo_resources(destination):
    """Yield a persistent article.json Path, with matching local assets alongside it.

    The CLI should pass its state database's dedicated demo-resource directory.
    This works from source and installed/zip packages without relying on cwd.
    No source date, article content or asset is rewritten to bypass freshness review.
    """
    destination = Path(destination).absolute()
    reject_symlink_path(destination)
    bundled = files("wechat_studio").joinpath("resources", "demo")
    payloads = {}
    for name in _FILES:
        target = destination / name
        reject_symlink_path(target)
        if not target.resolve().is_relative_to(destination.resolve()):
            raise WorkflowError("demo_resource_outside_destination")
        try:
            payloads[name] = bundled.joinpath(*name.split("/")).read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            raise WorkflowError("demo_package_resource_missing") from None
        if target.exists() and (not target.is_file() or target.read_bytes() != payloads[name]):
            raise WorkflowError("demo_resource_conflict_use_new_state")
    destination.mkdir(parents=True, exist_ok=True)
    for name, data in payloads.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        reject_symlink_path(target)
        try:
            # Exclusive creation cannot silently overwrite an edited cache or follow a link.
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            reject_symlink_path(target)
            if not target.is_file() or target.read_bytes() != data:
                raise WorkflowError("demo_resource_conflict_use_new_state") from None
        else:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
    yield destination / "article.json"
