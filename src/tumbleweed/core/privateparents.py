"""Creating the missing ancestors of a private directory, 0700, without following a link.

`Path.mkdir(parents=True)` makes every missing level with `0777 & ~umask` (0775 under umask 002),
so a private tree could sit under group-readable directories, and it walks the new levels by path.
`create_private_parents` instead makes each missing level one at a time, relative to the
descriptor of the level above, and opens it with `O_NOFOLLOW`:

- A level that is missing is created with mode 0700 and set to exactly 0700 with `fchmod` on its
  descriptor (a restrictive umask would otherwise strip bits we need).
- A level that already exists is left exactly as it is, mode included: it is the user's own
  (`~/.local/share`), not ours to change. The deepest existing ancestor is entered as the
  operating system resolves it, so a link the user made there (a dotfile manager's `~/.local`) is
  followed, as it was before; the caller should pass a canonical path.
- A link, or anything that is not a directory, at a level this function creates or enters below
  that ancestor (a link planted between the `mkdir` and the open) is refused: the error is the
  `OSError` of the failed open (`ELOOP`, `ENOTDIR`), left to the caller to report in its own terms.
- A umask that removes the owner's read bit (0o477 and the like) leaves a new level unreadable
  before the `fchmod` can run, so the open fails with `EACCES`; no real umask does this and it
  is refused rather than worked around.
"""

import contextlib
import os
from pathlib import Path
from typing import Final

_BASE_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
_STEP_FLAGS: Final = _BASE_FLAGS | os.O_NOFOLLOW


def create_private_parents(path: Path) -> None:
    """Make every missing ancestor of `path` (not `path` itself), each 0700. Raises `OSError`."""
    ancestors = list(reversed(path.parents))
    missing: list[Path] = []
    for index, ancestor in enumerate(ancestors):
        if not os.path.lexists(ancestor):
            missing = ancestors[index:]
            break
    if not missing:
        return
    current = os.open(missing[0].parent, _BASE_FLAGS)
    try:
        for level in missing:
            created = False
            try:
                os.mkdir(level.name, 0o700, dir_fd=current)
                created = True
            except FileExistsError:
                # Made by someone else since we looked: not ours, so entered but not changed.
                pass
            following = os.open(level.name, _STEP_FLAGS, dir_fd=current)
            old, current = current, following
            os.close(old)
            if created:
                os.fchmod(current, 0o700)
    finally:
        with contextlib.suppress(OSError):
            os.close(current)
