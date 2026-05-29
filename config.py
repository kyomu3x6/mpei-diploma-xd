"""Bot configuration module."""

import os
from typing import Optional
from dataclasses import dataclass
from dotenv import load_dotenv

# Load environment variables
load_dotenv(override=True)


@dataclass
class DbConfig:
    """Database configuration."""
    
    host: str
    password: str
    user: str
    database: str
    port: int = 5432

    @staticmethod
    def from_env() -> "DbConfig":
        """Create DbConfig from environment variables."""
        return DbConfig(
            host=os.getenv("DB_HOST", "localhost"),
            password=os.getenv("DB_PASS", ""),
            user=os.getenv("DB_USER", "postgres"),
            database=os.getenv("DB_NAME", "bot_db"),
            port=int(os.getenv("DB_PORT", 5432)),
        )

    @property
    def postgres_url(self) -> str:
        """Get PostgreSQL connection URL."""
        return f"postgresql+asyncpg://{self.user}:{self.password}@{self.host}:{self.port}/{self.database}"


@dataclass
class RedisConfig:
    """Redis configuration."""
    
    host: str
    port: int
    password: Optional[str]
    db: int = 0

    @staticmethod
    def from_env() -> "RedisConfig":
        """Create RedisConfig from environment variables."""
        return RedisConfig(
            host=os.getenv("REDIS_HOST", "localhost"),
            port=int(os.getenv("REDIS_PORT", 6379)),
            password=os.getenv("REDIS_PASSWORD"),
            db=int(os.getenv("REDIS_DB", 0)),
        )

    @property
    def redis_url(self) -> str:
        """Get Redis connection URL."""
        if self.password:
            return f"redis://:{self.password}@{self.host}:{self.port}/{self.db}"
        return f"redis://{self.host}:{self.port}/{self.db}"


@dataclass
class BotConfig:
    """Bot configuration."""
    
    token: str
    admin_ids: list[int]
    group_id: str
    use_redis: bool = True
    webhook_url: Optional[str] = None
    webhook_path: Optional[str] = None
    webhook_secret: Optional[str] = None
    # Telegram API timeouts
    tg_timeout_total_s: Optional[float] = None
    tg_timeout_connect_s: Optional[float] = None
    tg_timeout_read_s: Optional[float] = None
    # Health checker ID для исключения из сохранения в БД
    health_checker_id: int = 7641519930
    
    @staticmethod
    def from_env() -> "BotConfig":
        """Create BotConfig from environment variables."""
        admin_ids = os.getenv("ADMIN_IDS", "")
        admin_ids_list = [int(id_str) for id_str in admin_ids.split(",") if id_str.strip()]
        
        def _get_float(name: str) -> Optional[float]:
            raw = os.getenv(name)
            if raw is None or raw == "":
                return None
            try:
                return float(raw)
            except ValueError:
                return None
        
        return BotConfig(
            token=os.getenv("BOT_TOKEN", ""),
            admin_ids=admin_ids_list,
            group_id=os.getenv("GROUP_ID", ""), 
            use_redis=os.getenv("USE_REDIS", "true").lower() == "true",
            webhook_url=os.getenv("WEBHOOK_URL"),
            webhook_path=os.getenv("WEBHOOK_PATH", "/webhook"),
            webhook_secret=os.getenv("WEBHOOK_SECRET"),
            tg_timeout_total_s=_get_float("TG_TIMEOUT_TOTAL_S") or _get_float("TG_TIMEOUT_S"),
            tg_timeout_connect_s=_get_float("TG_TIMEOUT_CONNECT_S"),
            tg_timeout_read_s=_get_float("TG_TIMEOUT_READ_S"),
            health_checker_id=int(os.getenv("HEALTH_CHECKER_ID", "7641519930")),
        )


@dataclass
class MaintenanceConfig:
    """Maintenance mode configuration."""
    
    enabled: bool = False
    message: str = "🔧 Bot is under maintenance. Please try again later."
    allow_admins: bool = True
    estimated_end_time: Optional[str] = None
    
    @staticmethod
    def from_env() -> "MaintenanceConfig":
        """Create MaintenanceConfig from environment variables."""
        return MaintenanceConfig(
            enabled=os.getenv("MAINTENANCE_MODE", "false").lower() == "true",
            message=os.getenv("MAINTENANCE_MESSAGE", "🔧 Bot is under maintenance. Please try again later."),
            allow_admins=os.getenv("MAINTENANCE_ALLOW_ADMINS", "true").lower() == "true",
            estimated_end_time=os.getenv("MAINTENANCE_END_TIME"),
        )


@dataclass
class ReportConfig:
    """Daily report configuration.""" 
    # Время менять в .env
    enabled: bool = True
    hour: int = 9
    minute: int = 0

    @staticmethod
    def from_env() -> "ReportConfig":
        """Create ReportConfig from environment variables."""
        return ReportConfig(
            enabled=os.getenv("REPORT_ENABLED", "true").lower() == "true",
            hour=int(os.getenv("REPORT_HOUR", 9)),
            minute=int(os.getenv("REPORT_MINUTE", 0)),
        )


@dataclass
class LocaleConfig:
    """Locale / i18n configuration."""

    # Язык по умолчанию для всех YAML-файлов локалей
    default_lang: str = "ru"
    # Имя переменной окружения, из которой определяется текущий язык (например, "LANG" или "BOT_LANG")
    env_lang_var: str = "LANG"

    @staticmethod
    def from_env() -> "LocaleConfig":
        """Create LocaleConfig from environment variables."""
        return LocaleConfig(
            default_lang=os.getenv("LOCALE_DEFAULT_LANG", "ru"),
            env_lang_var=os.getenv("LOCALE_ENV_VAR", "LANG"),
        )


@dataclass
class DeadlineReminderConfig:
    """Deadline reminder configuration."""

    enabled: bool = True
    hour: int = 10
    minute: int = 0
    tick_seconds: int = 60
    
    # Утренние напоминания о задачах на сегодня
    morning_enabled: bool = True
    morning_hour: int = 9
    morning_minute: int = 0
    
    # Еженедельные напоминания о больших задачах (по понедельникам)
    weekly_enabled: bool = True
    weekly_hour: int = 9
    weekly_minute: int = 0
    weekly_min_business_days: int = 3  # Минимум рабочих дней для "большой" задачи
    
    # Напоминания о просрочке
    overdue_24h_enabled: bool = True
    overdue_48h_enabled: bool = True

    @staticmethod
    def from_env() -> "DeadlineReminderConfig":
        """Create DeadlineReminderConfig from environment variables."""
        return DeadlineReminderConfig(
            enabled=os.getenv("DEADLINE_ENABLED", "true").lower() == "true",
            hour=int(os.getenv("DEADLINE_HOUR", 00)),
            minute=int(os.getenv("DEADLINE_MINUTE", 35)),
            tick_seconds=int(os.getenv("DEADLINE_TICK_SECONDS", 60)),
            morning_enabled=os.getenv("DEADLINE_MORNING_ENABLED", "true").lower() == "true",
            morning_hour=int(os.getenv("DEADLINE_MORNING_HOUR", 9)),
            morning_minute=int(os.getenv("DEADLINE_MORNING_MINUTE", 0)),
            weekly_enabled=os.getenv("DEADLINE_WEEKLY_ENABLED", "true").lower() == "true",
            weekly_hour=int(os.getenv("DEADLINE_WEEKLY_HOUR", 9)),
            weekly_minute=int(os.getenv("DEADLINE_WEEKLY_MINUTE", 0)),
            weekly_min_business_days=int(os.getenv("DEADLINE_WEEKLY_MIN_BUSINESS_DAYS", 3)),
            overdue_24h_enabled=os.getenv("DEADLINE_OVERDUE_24H_ENABLED", "true").lower() == "true",
            overdue_48h_enabled=os.getenv("DEADLINE_OVERDUE_48H_ENABLED", "true").lower() == "true",
        )


@dataclass
class DailyEngagementConfig:
    """Daily engagement service configuration."""
    
    enabled: bool = True
    tick_seconds: int = 30
    # Окно утреннего события (просроченные задачи)
    morning_start_hour: int = 8
    morning_end_hour: int = 12
    # Окно вечернего события (лидерборд)
    evening_start_hour: int = 18
    evening_end_hour: int = 20
    
    @staticmethod
    def from_env() -> "DailyEngagementConfig":
        return DailyEngagementConfig(
            enabled=os.getenv("DAILY_ENGAGEMENT_ENABLED", "true").lower() == "true",
            tick_seconds=int(os.getenv("DAILY_ENGAGEMENT_TICK_SECONDS", "30")),
            morning_start_hour=int(os.getenv("DAILY_ENGAGEMENT_MORNING_START", "8")),
            morning_end_hour=int(os.getenv("DAILY_ENGAGEMENT_MORNING_END", "12")),
            evening_start_hour=int(os.getenv("DAILY_ENGAGEMENT_EVENING_START", "18")),
            evening_end_hour=int(os.getenv("DAILY_ENGAGEMENT_EVENING_END", "20")),
        )


@dataclass
class Config:
    """Main configuration class."""

    bot: BotConfig
    db: DbConfig
    redis: RedisConfig
    locale: LocaleConfig
    maintenance: MaintenanceConfig
    report: ReportConfig
    deadline: DeadlineReminderConfig
    daily_engagement: DailyEngagementConfig
    debug: bool = False

    @staticmethod
    def from_env() -> "Config":
        """Create Config from environment variables."""
        return Config(
            bot=BotConfig.from_env(),
            db=DbConfig.from_env(),
            redis=RedisConfig.from_env(),
            locale=LocaleConfig.from_env(),
            maintenance=MaintenanceConfig.from_env(),
            report=ReportConfig.from_env(),
            deadline=DeadlineReminderConfig.from_env(),
            daily_engagement=DailyEngagementConfig.from_env(),
            debug=os.getenv("DEBUG", "false").lower() == "true",
        )


# Load configuration
config = Config.from_env()

# Метка версии онбординга для трекинга воронки (читается аналитикой)
ONBOARDING_VERSION: str = os.getenv("ONBOARDING_VERSION", "v1")
