"""Database models module: single-table schema for tasks."""

from typing import Optional
from datetime import datetime, timezone
from sqlalchemy import (
    Integer,
    String,
    Text,
    DateTime,
    BigInteger,
    Boolean,
    Index,
    Date,
    JSON,
    PrimaryKeyConstraint,
    Numeric,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from sqlalchemy import text as sa_text


class Task(Base):
    """Task model with a minimal single-table schema.

    Columns (as requested):
      - task_id (int)
      - user (str)
      - task (str)
      - from (str)
      - to (str)
      - status (str)
    """

    __tablename__ = "tasks"

    task_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # NOTE: "user", "from" may be reserved words in SQL. We quote the identifiers.
    # Store Telegram author's numeric user id in BIGINT
    user: Mapped[int] = mapped_column("user", BigInteger, quote=True, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=True, index=True)
    task: Mapped[str] = mapped_column(Text, nullable=True)
    from_: Mapped[str] = mapped_column("from", String(128), quote=True)
    to_: Mapped[str] = mapped_column("to", String(128), nullable=True, quote=True)
    to_user_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    # Множественные адресаты: список объектов {username, user_id, nickname}
    assignees: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    # Список user_id сдавших адресатов: [123, 456, ...]
    completed_assignees: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(32))
    priority: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    expiration: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # отметка об отправке напоминания за 1 день до дедлайна
    reminded_minus1d_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    # отметка об отправке напоминания за 1 час до дедлайна
    reminded_minus1h_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    # отметка об отправке утреннего напоминания о задачах на сегодня
    reminded_morning_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    # отметка об отправке еженедельного напоминания о больших задачах
    reminded_weekly_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    # отметка об отправке напоминания через 24ч после просрочки
    reminded_overdue_24h_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    # отметка об отправке напоминания автору через 48ч после просрочки
    reminded_overdue_48h_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    # история взаимодействий с LLM для задачи
    trace: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # пары сообщений (инициирующее -> ответ LLM) в процессе уточнений
    trigger_and_answer: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)

    # время создания записи (используется для авто-истечения pending -> expired)
    created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,  # сохраняем nullable до бэкфилла; затем можно перевести в NOT NULL
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()"),
        index=False,
    )
    
    # время последнего обновления задачи (для отслеживания закрытых задач)
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        onupdate=lambda: datetime.now().astimezone(),
    )

    # Поля для флоу исполнитель → автор задачи
    executor_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    requested_deadline: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    flow_initiator_user_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)

    # Умная сдача в чате: сообщение в группе и в личке автору — обновляем оба при действии автора
    author_notification_group_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    author_notification_group_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    author_notification_dm_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Умная сдача: чат и message_id сообщения «Завершить задачу?» — чтобы не показывать повторно по новому сообщению
    completion_offer_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    completion_offer_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<Task(task_id={self.task_id}, user={self.user}, chat_id={self.chat_id}, from={self.from_}, "
            f"to={self.to_}, to_user_id={self.to_user_id}, status={self.status}, expiration={self.expiration})>"
        )


class User_reg(Base):
    """User model representing Telegram users.

    Columns:
      - user_id (PK)
      - tg_user_id (telegram user id)
      - chat_id (telegram chat id)
      - role (string, optional)
    """

    __tablename__ = "users_reg"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    nickname: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    role: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    time_last_dm_activity: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()")
    )

    def __repr__(self) -> str:
        return (
            f"<User(user_id={self.user_id}, tg_user_id={self.tg_user_id}, "
            f"username={self.username}, chat_id={self.chat_id}, role={self.role})>"
        )


class Group(Base):
    """Chat model representing Telegram group chats.

    Columns:
      - group_id (PK)
      - tg_chat_id (telegram chat id)
      - first_user (user who added the bot)
      - time_start (when the bot was added to the chat)
      - time_first_usage (first use by a different user)
      - is_active (optional flag)
    """

    __tablename__ = "groups"

    group_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True, unique=True)
    tg_group_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    invite_link: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    first_user: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    time_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()")
    )
    time_first_usage: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    time_last_activity: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    members_count: Mapped[int] = mapped_column(BigInteger, nullable=False)

    # LLM digest scheduling/state
    first_run_done: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    next_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_llm_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Daily engagement: дата планирования событий
    daily_events_date: Mapped[Optional[datetime]] = mapped_column(Date, nullable=True)
    # Daily engagement: время утреннего алерта о просроченных задачах
    daily_overdue_alert_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Daily engagement: флаг выполнения утреннего алерта
    daily_overdue_alert_done: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Daily engagement: ID задачи из утреннего алерта
    daily_overdue_task_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Daily engagement: время вечернего лидерборда
    daily_leaderboard_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Daily engagement: флаг выполнения вечернего лидерборда
    daily_leaderboard_done: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    def __repr__(self) -> str:
        return (
            f"<Group(group_id={self.group_id}, tg_chat_id={self.tg_chat_id}, "
            f"first_user={self.first_user}, time_start={self.time_start}, "
            f"time_first_usage={self.time_first_usage}, "
            f"members_count={self.members_count})>"
        )


class TaskMetricEvent(Base):
    """Событийная таблица метрик по задачам.

    Хранит минимально необходимые данные для произвольных SQL-выборок
    и расчёта метрик.
    """

    __tablename__ = "task_metric_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    task_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    user_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)

    event_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    priority: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    expiration: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Признак: событие "done_waiting" было зафиксировано через кнопки бота
    # (нужно для метрики/триггера "2 сдачи задач за день через кнопки").
    button_done: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True, default=None)

    from_: Mapped[Optional[str]] = mapped_column("from", String(128), quote=True, nullable=True)
    to_: Mapped[Optional[str]] = mapped_column("to", String(128), quote=True, nullable=True)
    task_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    source: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    payload: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()")
    )

    __table_args__ = (
        Index("idx_tme_chat_created", "chat_id", "created_at"),
        Index("idx_tme_user_created", "user_id", "created_at"),
        Index("idx_tme_event_created", "event_type", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<TaskMetricEvent(id={self.id}, task_id={self.task_id}, user_id={self.user_id}, "
            f"chat_id={self.chat_id}, event_type={self.event_type}, created_at={self.created_at})>"
        )


class ProductMetricsDaily(Base):
    """Агрегированные продуктовые метрики для Grafana.

    Одна строка = одно числовое значение метрики в конкретный час:
    - metric_ts: локальное время начала часа, за который посчитана метрика
    - stub_name: имя набора метрик (например, 'admin_stub_1')
    - metric_key: ключ внутри набора (например, 'pct_chats_3_plus')
    - utm_label:
        * одно из ADS_UTM_LABELS — фильтр по users_new.source_label = utm_label
        * NULL — пользователи без UTM-метки (users_new.source_label IS NULL)
        * 'all' — агрегация без фильтра по users_new.source_label
    - chat_id:
        * NULL — агрегация по всем чатам (используется по умолчанию)
        * конкретный chat_id — детализация по конкретному чату
    - value: числовое значение (INT/FLOAT/DECIMAL), допускает NULL
    """

    __tablename__ = "product_metrics_daily"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    metric_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    stub_name: Mapped[str] = mapped_column(String(64), nullable=False)
    metric_key: Mapped[str] = mapped_column(String(64), nullable=False)
    utm_label: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    value: Mapped[Optional[float]] = mapped_column(Numeric, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()")
    )

    __table_args__ = (
        Index(
            "idx_product_metrics_daily_uniq",
            "metric_ts",
            "stub_name",
            "metric_key",
            "utm_label",
            "chat_id",
            unique=True,
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<ProductMetricsDaily(ts={self.metric_ts}, utm_label={self.utm_label}, "
            f"stub_name={self.stub_name}, metric_key={self.metric_key}, value={self.value})>"
        )


class Campaign(Base):
    """Рекламные кампании и их параметры.

    Используется в Grafana-дэшборде для отображения справочника кампаний
    и их бюджетов по UTM-меткам.

    Колонки:
      - id: PK
      - utm: строковый идентификатор кампании (совпадает с utm_label / ADS_UTM_LABELS)
      - group_name: человеко-читаемое имя группы/кампании
      - spend: бюджет кампании в рублях
      - start_date: дата начала кампании
      - end_date: дата окончания кампании
      - notes: произвольный комментарий
      - views_count: количество просмотров рекламного поста (заполняется вручную)
    """

    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # UTM-метка, по которой фильтруются кампании в Grafana
    utm: Mapped[str] = mapped_column(String(32), nullable=False, index=True)

    # Название кампании / группы для человеко-читаемого отображения
    group_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # Бюджет в рублях; точный scale контролируется на уровне БД/SQLAlchemy Numeric
    spend: Mapped[Optional[float]] = mapped_column(Numeric, nullable=True)

    # Даты начала и конца кампании
    start_date: Mapped[Optional[datetime]] = mapped_column(Date, nullable=True)
    end_date: Mapped[Optional[datetime]] = mapped_column(Date, nullable=True)

    # Произвольный комментарий
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Количество просмотров рекламного поста (заполняется вручную)
    views_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<Campaign(id={self.id}, utm={self.utm}, group_name={self.group_name}, "
            f"spend={self.spend}, start_date={self.start_date}, end_date={self.end_date})>"
        )


class User_group(Base):
    """Пользователи, проявившие активность в группах.

    Не накладываем UNIQUE на tg_user_id, так как один пользователь может
    встречаться в разных группах; дубликаты по (tg_user_id, chat_id)
    предотвращаем прикладной логикой при вставке.
    """

    __tablename__ = "users_group"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    tg_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    nickname: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()")
    )

    time_last_activity: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Напоминание о регистрации: отметка отправки и счётчик попыток
    reg_reminder_sent_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    reg_reminder_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    def __repr__(self) -> str:
        return (
            f"<User_group(id={self.id}, tg_user_id={self.tg_user_id}, username={self.username}, "
            f"chat_id={self.chat_id}, created_at={self.created_at})>"
        )


class User_new(Base):
    """Новые пользователи (источники трафика и первичная фиксация).

    Пока таблицу создаём, но запись не ведём. На tg_user_id — UNIQUE.
    """

    __tablename__ = "users_new"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    tg_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True, index=True)
    username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    nickname: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    source_label: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    
    # Onboarding V2: отключение напоминаний об онбординге
    onboarding_reminder_opt_out: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    # Время последней активности пользователя в ЛС с ботом
    time_last_dm_activity: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # Время последней активности пользователя в ЛС с ботом
    time_last_dm_activity: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()")
    )

    def __repr__(self) -> str:
        return (
            f"<User_new(id={self.id}, tg_user_id={self.tg_user_id}, username={self.username}, "
            f"source_label={self.source_label}, created_at={self.created_at})>"
        )


class GroupMessageChunk(Base):
    """Чанки истории сообщений по группам.

    Хранит слепленные батчи по 50 сообщений для конкретного чата.
    """

    __tablename__ = "group_message_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    tg_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    chunk_text: Mapped[str] = mapped_column(Text, nullable=False)
    messages_count: Mapped[int] = mapped_column(Integer, nullable=False, default=50)

    first_message_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_message_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()")
    )

    __table_args__ = (
        Index("idx_gmc_chat_created", "tg_chat_id", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<GroupMessageChunk(id={self.id}, tg_chat_id={self.tg_chat_id}, "
            f"messages_count={self.messages_count}, created_at={self.created_at})>"
        )


class Message(Base):
    """Хранилище метаданных сообщений Telegram.
    
    Поля:
      - id (PK, автоинкремент)
      - chat_id (BIGINT, NOT NULL)
      - message_id (INT, NOT NULL)
      - user_id (BIGINT, NOT NULL)
      - message (TEXT, NULL)
      - date (DATETIME, NOT NULL) — datetime без timezone
      - original (JSONB, NULL) — метаданные исходного сообщения при реплае:
        { "message_id": int, "message": str, "user_id": int }
    Индексы:
      - (chat_id, date)
      - (user_id, date)
      - (date)
    """

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    date: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False, index=True)
    original: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    action: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    # Объяснение решения роутера (LLM) по этому сообщению
    router_reasoning: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Точка онбординг-пайплайна (onboarding_stage из groups.onboarding_stage)
    onboarding_stage: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)

    __table_args__ = (
        Index("idx_messages_chat_date", "chat_id", "date"),
        Index("idx_messages_user_date", "user_id", "date"),
        Index("idx_messages_date", "date"),
        Index("idx_messages_username", "username"),
    )

    def __repr__(self) -> str:
        return (
            f"<Message(id={self.id}, chat_id={self.chat_id}, message_id={self.message_id}, "
            f"user_id={self.user_id}, date={self.date})>"
        )


class ScheduledBroadcast(Base):
    """Отложенные рассылки (broadcast/dmbroadcast)."""
    
    __tablename__ = "scheduled_broadcasts"
    
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    
    # Тип рассылки: "group" (по группам) или "dm" (в личку)
    broadcast_type: Mapped[str] = mapped_column(String(16), nullable=False)
    
    # Когда отправить (TIMESTAMPTZ)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    
    # Статус: pending | sent | failed | cancelled
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    
    # Кто создал
    created_by_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()")
    )
    
    # Данные сообщения
    # from_chat_id: чат, откуда копировать (для copy_message)
    from_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # message_id: ID сообщения для одиночных (не альбомов)
    message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    
    # Медиа-группа (альбом) - JSON
    # Формат: [{"type": "photo", "file_id": "...", "caption": "...", "caption_entities": [...]}]
    media_group: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    
    # Результаты отправки
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    result_success: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    result_fail: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    result_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    
    __table_args__ = (
        Index("idx_sb_status_scheduled", "status", "scheduled_at"),
    )
    
    def __repr__(self) -> str:
        return (
            f"<ScheduledBroadcast(id={self.id}, type={self.broadcast_type}, "
            f"scheduled_at={self.scheduled_at}, status={self.status})>"
        )


class LLMTimingLog(Base):
    """Логи времени выполнения LLM-запросов."""
    
    __tablename__ = "llm_timing_logs"
    
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    
    # Группировка по проходу графа
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    
    # Привязка к сущностям
    task_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    user_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    
    # Тип запроса
    request_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    
    # Метрики времени
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    openai_processing_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    network_overhead_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    
    # Метрики токенов
    prompt_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    
    # Метаданные запроса
    model: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    x_request_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    
    # Дополнительные данные
    payload: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        server_default=sa_text("NOW()")
    )
    
    __table_args__ = (
        Index("idx_llt_session", "session_id"),
        Index("idx_llt_task_created", "task_id", "created_at"),
        Index("idx_llt_type_created", "request_type", "created_at"),
        Index("idx_llt_model", "model"),
        Index("idx_llt_x_request_id", "x_request_id"),
    )
    
    def __repr__(self) -> str:
        return (
            f"<LLMTimingLog(id={self.id}, session_id={self.session_id}, "
            f"request_type={self.request_type}, duration_ms={self.duration_ms}, "
            f"openai_processing_ms={self.openai_processing_ms})>"
        )

