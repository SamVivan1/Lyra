"""
Base API client with common utilities and error handling.

Provides rate limiting, error handling, and request utilities
for all external API clients.
"""

import logging
import time
from typing import Any, Dict, Optional

import requests

logger = logging.getLogger(__name__)

# A GET answered with "too many requests" or a server-side failure is sent again.
RETRY_STATUSES = (429, 500, 502, 503, 504)
MAX_GET_ATTEMPTS = 4
MAX_RETRY_WAIT_S = 30


class APIError(Exception):
    """
    A request that got no usable answer.

    Raised rather than answered with an empty result: a Lidarr that is down must
    not look like a Lidarr without artists.

    Attributes:
        status: HTTP status of the answer, None when there was none
    """

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class BaseAPIClient:
    """
    Base class for external API clients.
    
    Provides:
    - Rate limiting
    - Error handling
    - Common request utilities
    """

    def __init__(
        self,
        base_url: str,
        headers: Optional[Dict[str, str]] = None,
        rate_limit_delay: float = 2.0,
        timeout: int = 10
    ):
        """
        Initialize BaseAPIClient.
        
        Args:
            base_url: Base URL for API
            headers: Custom HTTP headers
            rate_limit_delay: Delay between requests in seconds
            timeout: Request timeout in seconds
        """
        self.base_url = base_url
        self.headers = headers or {"Accept": "application/json"}
        self.rate_limit_delay = rate_limit_delay
        self.timeout = timeout
        self._last_request_time = 0.0

    def _rate_limit(self) -> None:
        """Apply rate limiting based on last request time."""
        elapsed = time.time() - self._last_request_time
        if elapsed < self.rate_limit_delay:
            time.sleep(self.rate_limit_delay - elapsed)
        self._last_request_time = time.time()

    def _get(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None
    ) -> Any:
        """
        Make a GET request to the API, asking a busy server again.

        Args:
            endpoint: API endpoint (relative to base_url)
            params: Query parameters
            
        Returns:
            Parsed JSON response, None when the server answered without content

        Raises:
            APIError: When the request failed or the answer is not JSON
        """
        try:
            url = f"{self.base_url}{endpoint}"
            for attempt in range(1, MAX_GET_ATTEMPTS + 1):
                self._rate_limit()
                response = requests.get(
                    url,
                    headers=self.headers,
                    params=params,
                    timeout=self.timeout
                )
                if response.status_code not in RETRY_STATUSES or attempt == MAX_GET_ATTEMPTS:
                    break
                # Retry-After may also be a date; then the wait grows by itself.
                named_wait = response.headers.get("Retry-After", "")
                wait = min(int(named_wait) if named_wait.isdigit() else attempt, MAX_RETRY_WAIT_S)
                logger.info(f"HTTP {response.status_code} on GET {endpoint}; trying again in {wait} s")
                time.sleep(wait)
            response.raise_for_status()
            return None if response.status_code == 204 else response.json()
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            raise APIError(f"HTTP error {status} on GET {endpoint}: {e}", status) from e
        except requests.exceptions.RequestException as e:
            raise APIError(f"Request error on GET {endpoint}: {e}") from e

    def _post(
        self,
        endpoint: str,
        json_data: Dict[str, Any],
        params: Optional[Dict[str, Any]] = None
    ) -> Any:
        """
        Make a POST request to the API.
        
        Args:
            endpoint: API endpoint
            json_data: JSON body
            params: Query parameters
            
        Returns:
            Parsed JSON response

        Raises:
            APIError: When the request failed or the answer is not JSON
        """
        self._rate_limit()
        try:
            url = f"{self.base_url}{endpoint}"
            response = requests.post(
                url,
                headers=self.headers,
                json=json_data,
                params=params,
                timeout=self.timeout
            )
            
            if response.status_code == 400:
                raise APIError(f"Bad request (400) on POST {endpoint}: {response.text}", 400)
            
            response.raise_for_status()
            return response.json()
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            raise APIError(f"HTTP error {status} on POST {endpoint}: {e}", status) from e
        except requests.exceptions.RequestException as e:
            raise APIError(f"Request error on POST {endpoint}: {e}") from e
