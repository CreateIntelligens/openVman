"""Construction and caching for the Backend authentication services."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

from app.config import TTSRouterConfig, get_tts_config
from app.loadtest.join_counter import (
    JoinCounter,
    MemoryJoinCounter,
    RedisJoinCounter,
)
from app.loadtest.repository import LoadtestRepository
from app.trial.repository import TrialRepository

from .account_access_repository import AccountAccessRepository
from .admin_scopes_repository import AdminScopeRepository
from .api_keys_repository import ApiKeyRepository
from .attempt_limiter import FailedAttemptLimiter, RedisAttemptLimiter, RedisCircuit
from .auth_audit_repository import AuthAuditRepository
from .database import AuthDatabase
from .embed_keys_repository import EmbedKeyRepository
from .login_throttle import LoginThrottle
from .model_provider_repository import ModelProviderRepository
from .project_policy_repository import ProjectPolicyRepository
from .project_resource_assignment_repository import (
    ProjectResourceAssignmentRepository,
)
from .request_origins_repository import RequestOriginRepository
from .resource_repository import ResourceRepository
from .settings_repository import SystemSettingsRepository
from .temporary_accounts_repository import TemporaryAccountRepository
from .temporary_passwords import TemporaryPasswordCipher
from .tokens import SessionTokenService
from .user_repository import UserRepository


@dataclass(frozen=True, slots=True)
class AuthRuntime:
    config: TTSRouterConfig
    database: AuthDatabase
    users: UserRepository
    resources: ResourceRepository
    account_access: AccountAccessRepository
    admin_scopes: AdminScopeRepository
    auth_audit: AuthAuditRepository
    temporary_accounts: TemporaryAccountRepository
    embed_keys: EmbedKeyRepository
    api_keys: ApiKeyRepository
    tokens: SessionTokenService
    settings: SystemSettingsRepository
    model_providers: ModelProviderRepository
    project_policies: ProjectPolicyRepository
    project_resource_assignments: ProjectResourceAssignmentRepository
    request_origins: RequestOriginRepository
    temporary_passwords: TemporaryPasswordCipher
    loadtest: LoadtestRepository
    trials: TrialRepository
    login_throttle: LoginThrottle
    # 每個 runtime 各自一份，測試與重建 runtime 時不會共用失敗次數。
    password_verify_attempts: FailedAttemptLimiter | RedisAttemptLimiter = field(
        default_factory=FailedAttemptLimiter,
    )
    # 開放 CORS 後 key 可能被放進瀏覽器，限流擋住失控的迴圈或被拿去濫用。
    # 單一 process 放記憶體；BACKEND_WORKERS 大於 1 時放 Redis。
    api_key_requests: FailedAttemptLimiter | RedisAttemptLimiter | None = None
    login_attempts_by_account: FailedAttemptLimiter | RedisAttemptLimiter | None = None
    login_attempts_by_account_ip: FailedAttemptLimiter | RedisAttemptLimiter | None = None
    login_attempts_by_ip: FailedAttemptLimiter | RedisAttemptLimiter | None = None
    # 官網試用：建立次數按訪客 IP 與 Email 各限一層，服務密鑰猜錯另計。
    trial_requests_by_ip: FailedAttemptLimiter | RedisAttemptLimiter = field(
        default_factory=FailedAttemptLimiter,
    )
    trial_requests_by_email: FailedAttemptLimiter | RedisAttemptLimiter = field(
        default_factory=FailedAttemptLimiter,
    )
    trial_secret_failures: FailedAttemptLimiter | RedisAttemptLimiter = field(
        default_factory=FailedAttemptLimiter,
    )
    trial_contact_requests: FailedAttemptLimiter | RedisAttemptLimiter = field(
        default_factory=FailedAttemptLimiter,
    )
    # 壓測進場次數；跟限流一樣，多個 worker 時放 Redis 才算同一份。
    loadtest_joins: JoinCounter = field(default_factory=MemoryJoinCounter)


def _limiter(
    config: TTSRouterConfig, namespace: str, *, circuit: RedisCircuit | None = None,
    max_failures: int = 5, window_seconds: float = 300,
) -> FailedAttemptLimiter | RedisAttemptLimiter:
    if getattr(config, "backend_workers", 1) <= 1:
        return FailedAttemptLimiter(max_failures=max_failures, window_seconds=window_seconds)
    import redis

    client = redis.Redis.from_url(
        config.redis_url, socket_timeout=0.5, socket_connect_timeout=0.5,
    )
    return RedisAttemptLimiter(
        client, namespace, circuit=circuit, max_failures=max_failures,
        window_seconds=window_seconds,
    )


def _join_counter(config: TTSRouterConfig) -> JoinCounter:
    if getattr(config, "backend_workers", 1) <= 1:
        return MemoryJoinCounter()
    import redis

    return RedisJoinCounter(
        redis.Redis.from_url(
            config.redis_url, socket_timeout=0.5, socket_connect_timeout=0.5,
        ),
    )


def build_auth_runtime(config: TTSRouterConfig) -> AuthRuntime:
    tokens = SessionTokenService(
        secret=config.session_jwt_secret,
        issuer=config.auth_jwt_issuer,
        audience=config.auth_jwt_audience,
        lifetime_seconds=config.auth_session_lifetime_seconds,
    )
    database = AuthDatabase(config.auth_database_path)
    circuit = RedisCircuit()

    def login_layer(namespace: str, limit: int):
        window = config.login_failure_window_seconds
        if not limit or not window:
            return None
        return _limiter(
            config, namespace, circuit=circuit,
            max_failures=limit, window_seconds=window,
        )

    account = login_layer("login-account", config.login_max_failures_per_account)
    pair = login_layer("login-account-ip", config.login_max_failures_per_account_ip)
    source = login_layer("login-ip", config.login_max_failures_per_ip)
    database.initialize()
    return AuthRuntime(
        config=config,
        database=database,
        users=UserRepository(database),
        resources=ResourceRepository(database),
        account_access=AccountAccessRepository(database),
        admin_scopes=AdminScopeRepository(database),
        auth_audit=AuthAuditRepository(database),
        temporary_accounts=TemporaryAccountRepository(database),
        embed_keys=EmbedKeyRepository(database),
        api_keys=ApiKeyRepository(database),
        settings=SystemSettingsRepository(database),
        model_providers=ModelProviderRepository(
            database,
            encryption_secret=config.model_provider_encryption_secret,
        ),
        project_policies=ProjectPolicyRepository(database),
        project_resource_assignments=ProjectResourceAssignmentRepository(
            database
        ),
        request_origins=RequestOriginRepository(database),
        password_verify_attempts=_limiter(config, "password"),
        api_key_requests=(
            _limiter(
                config, "api-key",
                max_failures=config.api_key_rate_limit_per_minute,
                window_seconds=60.0,
            )
            if config.api_key_rate_limit_per_minute > 0
            else None
        ),
        login_attempts_by_account=account,
        login_attempts_by_account_ip=pair,
        login_attempts_by_ip=source,
        login_throttle=LoginThrottle(
            account, pair, source, config.login_account_limit_exempt_cidrs,
        ),
        tokens=tokens,
        temporary_passwords=TemporaryPasswordCipher(
            config.auth_temporary_password_secret or config.session_jwt_secret,
        ),
        loadtest=LoadtestRepository(database),
        loadtest_joins=_join_counter(config),
        trials=TrialRepository(database),
        trial_requests_by_ip=_limiter(
            config, "trial-ip", max_failures=config.trial_ip_hourly_limit, window_seconds=3600,
        ),
        trial_requests_by_email=_limiter(
            config, "trial-email",
            max_failures=config.trial_email_hourly_limit, window_seconds=3600,
        ),
        trial_secret_failures=_limiter(config, "trial-secret", max_failures=20),
        # 來源是官網伺服器，所有訪客共用一個 IP，所以放寬到每分鐘 120 次。
        trial_contact_requests=_limiter(
            config, "trial-contact", max_failures=120, window_seconds=60,
        ),
    )


@lru_cache(maxsize=1)
def get_auth_runtime() -> AuthRuntime:
    """Initialize auth once; a missing dedicated secret raises immediately."""
    return build_auth_runtime(get_tts_config())
