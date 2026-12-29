"""Disabled Broadcom priority watcher pending verified source access.
The employer links a public Workday board; its robots.txt returned HTTP 429
without Retry-After. No authorized machine-readable feed has been established.
No alternative requests or retries are permitted under this hold.
"""
COMPANY = "Broadcom"
SOURCE_URL = "https://broadcom.wd1.myworkdayjobs.com/External_Career"
STATUS = "blocked"
POLICY_EVIDENCE = (
    "https://www.broadcom.com/company/careers",
    "https://www.broadcom.com/company/legal/terms-of-use",
    "https://broadcom.wd1.myworkdayjobs.com/robots.txt",
)
REASON = (
    "Broadcom Workday robots.txt returned HTTP 429 without Retry-After. "
    "No approved published sitemap or feed established; source access held."
)


def allowed_url(url):
    return False


def collect(read, known_ids=(), limit=5):
    """A policy hold is not a successful empty inventory."""
    raise PermissionError(REASON)
