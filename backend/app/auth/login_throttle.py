"""Reserve login capacity before checking credentials."""

from __future__ import annotations

from hashlib import sha256
from ipaddress import ip_address, ip_network

from fastapi import HTTPException

from .attempt_limiter import Attempt, FailedAttemptLimiter, RedisAttemptLimiter
from .client_ip import rate_limit_ip

Limiter = FailedAttemptLimiter | RedisAttemptLimiter
TOO_MANY_ATTEMPTS = "嘗試太多次，請稍後再試"


def account_key(kind: str, identifier: str) -> str:
    return f"{kind}:{sha256(identifier.encode()).hexdigest()[:32]}"


class LoginAttempt:
    def __init__(self) -> None:
        self.reservations: list[tuple[Limiter, Attempt, bool]] = []

    def failed(self) -> None:
        # 保留預留紀錄作為失敗次數，後續的例外清理不再釋放。
        self.reservations.clear()

    def succeeded(self) -> None:
        for limiter, attempt, reset in self.reservations:
            if reset:
                limiter.reset(attempt.key)
            else:
                limiter.release(attempt)
        self.reservations.clear()

    def abandon(self) -> None:
        for limiter, attempt, _ in self.reservations:
            limiter.release(attempt)
        self.reservations.clear()


class LoginThrottle:
    def __init__(
        self,
        account: Limiter | None,
        pair: Limiter | None,
        source: Limiter | None,
        exempt_cidrs: str = "",
    ) -> None:
        self._layers = {
            name: limiter
            for name, limiter in (
                ("account", account),
                ("pair", pair),
                ("source", source),
            )
            if limiter is not None
        }
        self._exempt = tuple(
            ip_network(value.strip())
            for value in exempt_cidrs.split(",")
            if value.strip()
        )

    def _is_exempt(self, ip: str) -> bool:
        try:
            address = ip_address(ip)
        except ValueError:
            return False
        return any(address in network for network in self._exempt)

    def begin(self, account_key: str, ip: str, *, limit_account: bool) -> LoginAttempt:
        # 豁免依實際位址判定，不能先聚合成 IPv6 /64。
        source = rate_limit_ip(ip)
        keys = {
            "account": account_key,
            "pair": f"{account_key}|{source}",
            "source": source,
        }
        attempt = LoginAttempt()
        wait = 0
        try:
            for name, limiter in self._layers.items():
                if name == "account" and (not limit_account or self._is_exempt(ip)):
                    continue
                result = limiter.acquire(keys[name])
                if isinstance(result, int):
                    wait = max(wait, result)
                else:
                    attempt.reservations.append((limiter, result, name != "source"))
            if wait:
                raise HTTPException(
                    status_code=429,
                    detail=TOO_MANY_ATTEMPTS,
                    headers={"Retry-After": str(wait)},
                )
        except Exception:
            attempt.abandon()
            raise
        return attempt
