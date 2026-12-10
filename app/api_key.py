"""
DDLnzb Bridge - comparison of the secrets

The bridge compares the presented secret with the expected one in
constant time. The comparison lives in **one** place - every call site
imports it from here: the SABnzbd dispatch (`app/sabnzbd_api.py`), the
web UI dependency (`app/main.py`) and the web UI itself
(`app/webui.py`). Two copies of the comparison are the trap from #405:
they drift apart, and the one that drifts compares the key in a way that
can be timed or that crashes.

The comparison runs over **bytes**, not over `str`:
`secrets.compare_digest` raises a `TypeError` when it compares two `str`
arguments and one of them contains a non-ASCII character. The key is
delivered as an unauthenticated query parameter, so a client sending
`?apikey=<non-ascii>` got an HTTP 500 instead of a 401 - the crash happened
before any decision could be made (#1050). The web UI had four **own**
copies of the comparison with two `str` arguments and the same crash in
the login, the setup and the session check (#1087).

The backend solves the same problem the same way: see
`backend/app/metrics_token.py`.
"""

import secrets


def key_matches(presented: str | None, expected: str | None) -> bool:
    """Compare the presented secret with the expected one in constant time.

    The one comparison of the bridge - used for the API key, for the
    session cookie of the web UI and for the setup token. The name
    carries the original use case (the API key); the rules are the same
    for all three.

    Two rules, both important:

    - **A missing value is never a match.** An empty presented value is
      a mismatch, and an empty expected value means "nothing is
      configured" - then nothing matches either. For the API key that
      closes everything: without a configured key no call is valid,
      otherwise a bridge without a key could be switched off through the
      back door.
    - **The comparison runs over UTF-8 bytes.** `compare_digest` refuses
      `str` arguments with non-ASCII characters and raises a `TypeError`
      - the request would end as an HTTP 500 instead of a 401 (#1050,
      #1087).

    The result is the same for the caller whether the value is a key, a
    cookie or a token - the comparison is only about equality.
    """
    if not presented or not expected:
        return False

    return secrets.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))
