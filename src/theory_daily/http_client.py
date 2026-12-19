"""Shared HTTP policy for official APIs."""

from __future__ import annotations

from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def build_session(
    user_agent: str, attempts: int, backoff: float, *, retry_status: bool = True
) -> Session:
    retry = Retry(
        total=max(0, attempts - 1),
        connect=attempts,
        read=attempts,
        status=1 if retry_status else 0,
        status_forcelist=(500, 502, 503, 504) if retry_status else (),
        allowed_methods=frozenset({"GET"}),
        backoff_factor=backoff,
        respect_retry_after_header=False,  # leave 429 to the next scheduled run
        raise_on_status=False,
        backoff_max=30,
    )
    session = Session()
    session.headers.update(
        {"User-Agent": user_agent, "Accept": "application/json, application/atom+xml"}
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    return session
