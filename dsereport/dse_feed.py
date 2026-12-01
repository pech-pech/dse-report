"""DSE feed constants and a no-redirect opener (copied from pnf-desktop pnfdesk/live.py, 2026-12-01; keep in step)."""
import urllib.request

FEED_HOST = "www.dse.com.bd"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Safari/537.36"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The feed URL is fixed: an answer that points elsewhere is an error, not a place to go."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def safe_opener():
    """An opener that raises HTTPError (302 ...) instead of following a redirect."""
    return urllib.request.build_opener(_NoRedirect())
