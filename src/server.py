"""
Obsidian MCP Server
An MCP server for an Obsidian vault kept in sync with Obsidian headless sync
"""

import logging
import os
import threading
from pathlib import Path

from dotenv import dotenv_values
from fastmcp import FastMCP

from ._version import __version__
from .services.links import LinkIndex
from .services.sync import SyncConfig, SyncSupervisor
from .services.vault import Vault

# Load environment variables with correct precedence
config: dict[str, str | None] = {}

# Load from project directory if available
for filename in (".env", ".env.local"):
    path = Path(filename)
    if path.exists():
        config.update(dotenv_values(path))

# Also check the script's directory (supports running from elsewhere)
script_dir = Path(__file__).parent
for filename in (".env", ".env.local"):
    path = script_dir / filename
    if path.exists():
        config.update(dotenv_values(path))

# Apply loaded values without overriding existing environment vars
# (dotenv_values maps a bare `KEY` line to None; skip those.)
for key, value in config.items():
    if value is not None:
        os.environ.setdefault(key, value)

# Configure logging
logging.basicConfig(
    level=(
        logging.DEBUG if os.getenv("DEBUG", "false").lower() == "true" else logging.INFO
    ),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Initialize MCP server
mcp = FastMCP(name="ObsidianMCP", version=__version__)

DEFAULT_MAX_FILE_BYTES = 2_000_000

# Service instances (created on first use; guarded by _services_lock because the
# accessors run both on the event loop and in worker threads)
_services_lock = threading.Lock()
_vault: Vault | None = None
_link_index: LinkIndex | None = None
_sync_supervisor: SyncSupervisor | None = None


def _vault_root() -> Path:
    raw = os.getenv("VAULT_PATH", "").strip()
    if not raw:
        raise RuntimeError("VAULT_PATH is not set")
    return Path(raw)


def _max_file_bytes() -> int:
    raw = os.getenv("MAX_FILE_BYTES", "").strip()
    if not raw:
        return DEFAULT_MAX_FILE_BYTES
    try:
        value = int(raw)
    except ValueError:
        raise ValueError("MAX_FILE_BYTES must be a positive integer") from None
    if value < 1:
        raise ValueError("MAX_FILE_BYTES must be a positive integer")
    return value


def get_vault() -> Vault:
    """Get or create the vault service (root = VAULT_PATH)."""
    global _vault

    if _vault is None:
        with _services_lock:
            if _vault is None:
                _vault = Vault(_vault_root(), max_file_bytes=_max_file_bytes())
    return _vault


def get_link_index() -> LinkIndex:
    """Get or create the link/tag index over the same root and size cap."""
    global _link_index

    if _link_index is None:
        with _services_lock:
            if _link_index is None:
                _link_index = LinkIndex(_vault_root(), max_file_size=_max_file_bytes())
    return _link_index


def get_sync_supervisor() -> SyncSupervisor:
    """Get or create the `ob sync` supervisor (configured by SyncConfig.from_env)."""
    global _sync_supervisor

    if _sync_supervisor is None:
        with _services_lock:
            if _sync_supervisor is None:
                _sync_supervisor = SyncSupervisor(SyncConfig.from_env())
    return _sync_supervisor


def initialize_services() -> None:
    """Validate VAULT_PATH (creating it if missing) and create the vault services."""
    logger.info("Initializing vault services...")

    root = _vault_root()
    if not root.exists():
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        logger.info("Created missing vault directory")
    elif not root.is_dir():
        raise NotADirectoryError("VAULT_PATH is not a directory")

    get_vault()
    get_link_index()
    logger.info("✓ Vault services initialized")


# ---------------------------------------------------------------------------
# MCP tools
#
# Tool functions (@mcp.tool) are added here. Use get_vault(), get_link_index()
# and get_sync_supervisor() to reach the services; do not create them directly.
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    # Run the MCP server
    logger.info("Starting ObsidianMCP server...")

    # Initialize services
    initialize_services()

    # Run the server using stdio transport (Obsidian sync is not supervised here;
    # the HTTP server in server_remote.py runs it)
    mcp.run()
