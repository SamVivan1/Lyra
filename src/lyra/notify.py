"""
Messages to the operator, for a service that nobody watches.

The message is the plain text body of a POST, which is what ntfy expects.
"""

import logging

import requests

from .config import Config

logger = logging.getLogger(__name__)

NOTIFY_TIMEOUT_S = 10


def send(message: str) -> bool:
    """
    Send a message to ``NOTIFY_URL``.

    Args:
        message: Text to send

    Returns:
        False when it could not be delivered. Without a URL there is nothing to
        deliver, which is no failure.
    """
    if not Config.NOTIFY_URL:
        return True
    try:
        requests.post(
            Config.NOTIFY_URL,
            data=message.encode("utf-8"),
            headers={"Title": "Lyra", "Content-Type": "text/plain; charset=utf-8"},
            timeout=NOTIFY_TIMEOUT_S
        ).raise_for_status()
    except requests.exceptions.RequestException as e:
        # Not the error itself: it quotes the URL, and whoever knows the URL can
        # read and send the messages.
        logger.error(f"Could not send a notification: {type(e).__name__}")
        return False
    return True
