"""Names of the ``setting`` table keys (single place, no magic strings)."""

REPO_NAME = "repo.name"
REPO_DESCRIPTION = "repo.description"
REPO_URL = "repo.url"
REPO_FINGERPRINT = "repo.fingerprint"
REPO_LAST_UPDATE = "repo.last_update"

SCHEDULER_INTERVAL_MINUTES = "scheduler.interval_minutes"
SCHEDULER_LAST_RUN_AT = "scheduler.last_run_at"
SCHEDULER_LAST_RESULT = "scheduler.last_result"

DEFAULT_CHECK_INTERVAL_MINUTES = "default_check_interval_minutes"

JUSTAPK_VERSION = "justapk.version"

EDITABLE_KEYS: tuple[str, ...] = (
    REPO_NAME,
    REPO_DESCRIPTION,
    REPO_URL,
    REPO_FINGERPRINT,
    SCHEDULER_INTERVAL_MINUTES,
    DEFAULT_CHECK_INTERVAL_MINUTES,
)
"""Keys a PATCH /api/settings may write (auth keys go through the password flow)."""

FLAT_ALIASES: dict[str, str] = {
    "repo_name": REPO_NAME,
    "repo_description": REPO_DESCRIPTION,
    "repo_url": REPO_URL,
    "repo_fingerprint": REPO_FINGERPRINT,
    "scheduler_interval_minutes": SCHEDULER_INTERVAL_MINUTES,
    "default_check_interval_minutes": DEFAULT_CHECK_INTERVAL_MINUTES,
}
"""Top-level JSON aliases accepted by PATCH /api/settings."""
