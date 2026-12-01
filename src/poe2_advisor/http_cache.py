"""Serialize cache misses across stdio servers, including the remote request and rate state update."""

import hashlib
import json
import math
import sqlite3
import time
from contextlib import closing
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from .codec import InputError
from .settings import trust_env


class Limited(InputError):
    def __init__(self, seconds):
        self.seconds = max(1, math.ceil(seconds))
        super().__init__(
            "trade_rate_limited",
            "Trade request deferred by the rate limit.",
            f"Retry after {self.seconds} seconds.",
        )


def cooldown(headers: httpx.Headers, status: int, now: float) -> float:
    delay = 0
    retry = headers.get("retry-after")
    if retry:
        try:
            delay = (
                max(0, int(retry))
                if retry.isdigit()
                else max(0, parsedate_to_datetime(retry).timestamp() - now)
            )
        except (ValueError, TypeError, OverflowError):
            delay = 60
    for rule in headers.get("x-rate-limit-rules", "").split(","):
        if not rule.strip():
            continue
        prefix = "x-rate-limit-" + rule.strip()
        try:
            limits = {int(w): int(n) for n, w, _ in (r.split(":") for r in headers[prefix].split(","))}
            for row in headers[prefix + "-state"].split(","):
                count, window, penalty = map(int, row.split(":"))
                delay = max(delay, penalty)
                if count + 1 >= limits[window]:
                    delay = max(delay, window)
        except (KeyError, ValueError):
            delay = max(delay, 60)
    return max(delay, 60 if status == 429 and not delay else 0)


def cached(url, ttl, *, payload=None, policy="", headers=None, project=lambda data: data):
    """Return the filtered response and its original observation time. Never cache raw trade fetch data."""
    root = Path.home() / ".cache" / "poe2-advisor"
    key = hashlib.sha256(json.dumps([url, payload], sort_keys=True).encode()).hexdigest()
    try:
        root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(root / "market.sqlite3", timeout=20)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cache (k TEXT PRIMARY KEY, expires REAL, at REAL, data TEXT)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS limits (policy TEXT PRIMARY KEY, until REAL)")
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            db.execute("DELETE FROM cache WHERE expires <= ?", (now,))
            hit = db.execute("SELECT data, at FROM cache WHERE k=?", (key,)).fetchone()
            if hit:
                db.commit()
                return json.loads(hit[0]), hit[1]
            if policy:
                blocked = db.execute(
                    "SELECT MAX(until) FROM limits WHERE policy IN (?, '*')", (policy,)
                ).fetchone()[0]
                if blocked and blocked > now:
                    raise Limited(blocked - now)
            options = {
                "timeout": 10,
                "trust_env": trust_env(),
                "headers": headers or {"User-Agent": "poe2-advisor/0.1"},
            }
            with httpx.Client(**options) as client:
                r = client.post(url, json=payload) if payload is not None else client.get(url)
            at = time.time()
            if policy:
                delay = cooldown(r.headers, r.status_code, at)
                if delay:
                    key_policy = "*" if r.status_code == 429 else policy
                    db.execute("INSERT OR REPLACE INTO limits VALUES (?,?)", (key_policy, at + delay))
                    if r.status_code == 429:
                        db.commit()
                        raise Limited(delay)
            if r.is_error:
                db.commit()
                detail = f"HTTP {r.status_code} from {r.url.host}."
                if "json" in r.headers.get("content-type", ""):
                    body = r.json()
                    if isinstance(body, dict) and isinstance(body.get("error"), dict):
                        detail += " " + str(body["error"].get("message", ""))[:200]
                code = "league_not_found" if "league" in detail.lower() else "trade_unavailable"
                raise InputError(code, detail, "Check the league or retry later.")
            try:
                data = project(r.json())
            except (ValueError, KeyError, TypeError, IndexError):
                # Persist observed quota even if the response format is no longer supported.
                db.commit()
                raise
            db.execute(
                "INSERT OR REPLACE INTO cache VALUES (?,?,?,?)",
                (key, at + ttl, at, json.dumps(data, allow_nan=False)),
            )
            db.commit()
            return data, at
    except (httpx.HTTPError, sqlite3.Error, OSError) as exc:
        raise InputError(
            "trade_unavailable", f"Market data unavailable ({type(exc).__name__}).", "Retry later."
        ) from exc
