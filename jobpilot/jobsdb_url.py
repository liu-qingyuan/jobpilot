"""JobsDB 香港站的列表地址与岗位编号。"""

import re
from urllib.parse import unquote, urlsplit

_HOST = "hk.jobsdb.com"
_JOB_PATH = re.compile(r"/job/([0-9]+)(?:/|$)")


def _parse_url(url):
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return None
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _jobsdb_origin(url):
    try:
        return (url.scheme == "https" and url.hostname == _HOST and url.username is None
                and url.port in (None, 443))
    except ValueError:
        return False


def application_href(url):
    parts = _parse_url(url)
    if parts and parts.scheme in ("https", "http") and "\\" not in url:
        try:
            if parts.hostname and parts.username is None and parts.port != 0:
                return url
        except ValueError:
            pass
    return None


def valid_list_url(url):
    parts = _parse_url(url)
    if not parts or not _jobsdb_origin(parts) or parts.fragment:
        return False
    path = unquote(parts.path)
    if '\\' in path or any(segment in (".", "..") for segment in path.split("/")):
        return False
    return re.fullmatch(r"/(?:jobs|[^/]+-jobs)(?:/[^/]*)*", parts.path) is not None



def platform_job_id(url):
    """Recognize a JobsDB card URL or root-relative job link."""
    if isinstance(url, str) and url.startswith("//"):
        url = "https:" + url
    parts = _parse_url(url)
    if parts is None:
        return None
    if parts.scheme or parts.netloc:
        if not _jobsdb_origin(parts):
            return None
    match = _JOB_PATH.match(parts.path)
    return match[1] if match else None
