"""Shared vault-path resolution for the KennisBank scripts.

A single source of truth for "where is the vault?". All scripts resolve the
vault root the same way:

1. the ``KENNISBANK_VAULT`` environment variable, if set and non-empty;
2. the machine vault pointer file (``~/.config/kennisbank/vault``, or the path
   in ``KENNISBANK_VAULT_POINTER``), written by ``setup.sh``;
3. the vault containing this installed script, when identifiable;
4. otherwise the default ``~/KennisBank``.

This replaces the per-file ``Path.home() / "KennisBank"`` hardcodes so the
whole script layer can be pointed at another vault with one env var, e.g.::

    KENNISBANK_VAULT=/tmp/test python3 stale-check.py

The pointer file lets a marketplace plugin launcher (which does not live inside
the vault) find the same vault the installer provisioned.

Stdlib only. No hyphen in the filename so the scripts can ``import`` it after
``sys.path.insert`` (the same trick used by ``_frontmatter.py``).
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_VAR = "KENNISBANK_VAULT"
POINTER_ENV = "KENNISBANK_VAULT_POINTER"
DEFAULT_VAULT = Path.home() / "KennisBank"


def pointer_path() -> Path:
    """Path of the machine vault pointer file (overridable for tests)."""
    raw = os.environ.get(POINTER_ENV, "").strip()
    if raw:
        return Path(os.path.expanduser(os.path.expandvars(raw)))
    return Path.home() / ".config" / "kennisbank" / "vault"


def pointer_vault() -> Path | None:
    """Return the vault named by the pointer file, or None when absent/empty."""
    try:
        p = pointer_path()
        if not p.is_file():
            return None
        lines = p.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        first = lines[0].strip() if lines else ""
        if not first:
            return None
        return Path(os.path.expanduser(os.path.expandvars(first)))
    except OSError:
        return None


def _script_vault() -> Path | None:
    """Return the vault that owns this installed script, when identifiable.

    Installed layout is ``<vault>/.claude/scripts/_vaultpath.py``, so the
    signature is this file's grandparent directory being *named* ``.claude``.
    A repo checkout (``<repo>/scripts/``) must never match: there
    ``parents[2]`` is the checkout's PARENT (often ``$HOME``), and a
    ``.claude`` directory merely existing next to the repo does not make that
    directory a vault — the old existence check resolved exactly such a
    checkout to ``$HOME`` and stamped it into every child process (TASK-181).
    """
    try:
        here = Path(__file__).resolve()
        if here.parents[1].name == ".claude":
            return here.parents[2]
    except (OSError, IndexError):
        pass
    return None


def vault_root() -> Path:
    """Return the vault root.

    Honors ``$KENNISBANK_VAULT`` (expanding ``~`` and env vars), then the
    machine pointer file, then an installed script's own vault, then the
    default. The path is returned as-is (not resolved) so callers can decide
    whether to ``.resolve()``.
    """
    raw = os.environ.get(ENV_VAR, "").strip()
    if raw:
        return Path(os.path.expanduser(os.path.expandvars(raw)))
    pointed = pointer_vault()
    if pointed is not None:
        os.environ.setdefault(ENV_VAR, str(pointed))
        return pointed
    bundled = _script_vault()
    if bundled is not None:
        # Keep descendants (notably detached warm-up children) on the same
        # vault even when the harness did not propagate the environment.
        os.environ.setdefault(ENV_VAR, str(bundled))
        return bundled
    return DEFAULT_VAULT
