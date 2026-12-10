"""Check GitHub for a newer release. Sends nothing but a plain GET.

A private repository (or no network) simply yields "no update"; the app
never fails because of this.
"""
import json
import re
import urllib.error
import urllib.request

from . import __version__

API = "https://api.github.com/repos/{repo}/releases/latest"


def parse_version(text):
    nums = re.findall(r"\d+", str(text or ""))[:3]
    return tuple(int(n) for n in nums) + (0,) * (3 - len(nums))


def is_newer(latest, current=__version__):
    return parse_version(latest) > parse_version(current)


def check(repo, timeout=10, opener=urllib.request.urlopen):
    """Return {"version", "url"} if a newer release exists, else None."""
    if not repo:
        return None
    req = urllib.request.Request(
        API.format(repo=repo),
        headers={"Accept": "application/vnd.github+json",
                 "User-Agent": "coinpoker-handsaver/" + __version__})
    try:
        with opener(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    tag = data.get("tag_name") or data.get("name")
    if not tag or data.get("draft") or data.get("prerelease"):
        return None
    if not is_newer(tag):
        return None
    url = data.get("html_url") or "https://github.com/{}/releases/latest".format(repo)
    for asset in data.get("assets") or []:
        if str(asset.get("name", "")).lower().endswith(".exe"):
            url = asset.get("browser_download_url") or url
            break
    return {"version": tag.lstrip("v"), "url": url}
