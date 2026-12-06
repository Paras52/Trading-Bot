"""Bounded read of untrusted HTTPS JSON responses.

This prevents a malformed/oversized response from exhausting a small laptop or
EC2 container. It does not validate that external prices are executable.
"""
from __future__ import annotations
import json


def read_json_limited(response, max_bytes: int = 8 * 1024 * 1024):
    if not 0 < max_bytes <= 32 * 1024 * 1024:
        raise ValueError('Invalid JSON byte limit')
    body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise ValueError('HTTPS JSON response exceeds safety size limit')
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError('Unexpected HTTPS JSON object type')
    return data
