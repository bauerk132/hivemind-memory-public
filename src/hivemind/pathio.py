"""Logical paths stay portable; convert only at Windows filesystem boundaries."""
import os
from pathlib import Path


def io_path(path: Path) -> Path:
    path = Path(path)
    if os.name != 'nt':
        return path
    value = os.path.abspath(path)
    if value.startswith('\\\\?\\'):
        return Path(value)
    if value.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + value[2:])
    return Path('\\\\?\\' + value)


def display_path(path: Path) -> Path:
    value = str(path)
    if os.name == 'nt' and value.startswith('\\\\?\\UNC\\'):
        return Path('\\\\' + value[8:])
    if os.name == 'nt' and value.startswith('\\\\?\\'):
        return Path(value[4:])
    return Path(path)
