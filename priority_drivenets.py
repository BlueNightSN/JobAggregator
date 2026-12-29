"""Disabled DriveNets priority watcher pending employer authorization.
Explicit policy: DriveNets terms section 5(iv) prohibit automated site access.
Comeet's documented Careers API requires employer-provided company UID/token.
No credentials, automatic network transport, or access bypass are implemented.
"""
COMPANY = "DriveNets"
SOURCE_URL = "https://drivenets.com/careers/"
STATUS = "blocked"
POLICY_EVIDENCE = (
    "https://drivenets.com/terms-of-use/",
    "https://developers.comeet.com/reference/careers-api-overview",
    "https://recruit-support.sparkhire.com/hc/en-us/articles/40045111716123-Terms-of-Service",
)
REASON = (
    "DriveNets terms section 5(iv) prohibit automated site access. "
    "No authorized employer-provided Comeet Careers API credential or feed verified."
)


def allowed_url(url):
    """No automated request is permitted until the source policy is reviewed."""
    return False


def collect(read, known_ids=(), limit=5):
    """Fail closed; a policy hold is not a successful, empty job inventory."""
    raise PermissionError(REASON)
