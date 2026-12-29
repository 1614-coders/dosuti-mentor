"""Validate profile storage before SQLite writes; reject links and detectable path swaps."""
import os
from pathlib import Path
import stat


def checked(path, directory=False):
    try:s=path.lstat()
    except FileNotFoundError:return None
    if stat.S_ISLNK(s.st_mode) or (directory and not stat.S_ISDIR(s.st_mode)) or (not directory and not stat.S_ISREG(s.st_mode)):
        raise ValueError('Profile storage must contain ordinary directories and files, not links')
    if not directory and s.st_nlink!=1:
        raise ValueError('Profile database hard links are not supported')
    return (s.st_dev,s.st_ino)


def profile_path(root, profile):
    from course import slug
    path=Path(root)/'learners'/slug(profile)
    checked(path.parent,True);checked(path,True)
    if not path.resolve().is_relative_to(Path(root).resolve()):raise ValueError('Profile escapes course')
    return path


def open_progress(root, profile):
    """Explicit image transaction, never a pathname SQLite connection."""
    from legacy_image import writer
    import uuid
    return writer(root,profile,'legacy-'+uuid.uuid4().hex,dict(operation='legacy SQL writer'))
