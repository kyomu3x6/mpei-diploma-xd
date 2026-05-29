from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from datetime import date, datetime, timedelta

from bot.services.llm.client import chat, chat_with_metrics
from bot.services.infra.locale_loader import get_prompt
from bot.utils.helpers import neutralize_telegram_usernames
from bot.utils.logger import logger
from sqlalchemy import select
from database.engine import get_session
from database.models import Group


def build_trace_entry(user_message: str, assistant_response: str, reasoning: str) -> Dict[str, str]:
    """Создает запись для trace истории взаимодействий."""
    return {
        "role": "user",
        "content": user_message,
        "assistant_response": assistant_response,
        "reasoning": reasoning
    }


def append_to_trace(trace: Optional[List[Dict[str, str]]], entry: Dict[str, str]) -> List[Dict[str, str]]:
    """Добавляет новую запись к существующему trace."""
    if trace is None:
        trace = []
    return trace + [entry]


def format_trace_for_prompt(trace: Optional[List[Dict[str, str]]]) -> str:
    """Форматирует trace для включения в промпт LLM."""
    if not trace:
        return "История взаимодействий пуста."
    
    formatted = "История предыдущих взаимодействий:\n"
    for i, entry in enumerate(trace, 1):
        formatted += f"\n{i}. Пользователь: {entry['content']}\n"
        formatted += f"   Ассистент: {entry.get('assistant_response', 'N/A')}\n"
        formatted += f"   Логика: {entry.get('reasoning', 'N/A')}\n"
    
    return formatted


def _convert_legacy_assignee_to_assignees(normalized: Dict[str, Any]) -> Dict[str, Any]:
    """Конвертирует старый формат assignee+assignee_user_id в новый формат assignees (массив).
    
    Обратная совместимость:
    - Если есть assignees (новый формат) — оставляем как есть
    - Если есть assignee или assignee_user_id (старый формат) — конвертируем в assignees
    
    Args:
        normalized: Словарь с нормализованными данными от LLM
        
    Returns:
        Обновлённый словарь с assignees в новом формате
    """
    # Если уже есть assignees в новом формате — ничего не делаем
    if "assignees" in normalized and normalized["assignees"]:
        return normalized
    
    # Конвертация старого формата
    assignee = normalized.get("assignee")
    assignee_user_id = normalized.get("assignee_user_id")
    
    if assignee or assignee_user_id:
        # Определяем тип assignee
        username = None
        nickname = None
        user_id = assignee_user_id
        
        if assignee:
            assignee_str = str(assignee).strip()
            if assignee_str.startswith("@"):
                username = assignee_str
            else:
                # Пытаемся определить: число или никнейм
                try:
                    user_id = int(assignee_str)
                except ValueError:
                    nickname = assignee_str
        
        # Создаём массив assignees
        normalized["assignees"] = [{
            "username": username,
            "user_id": user_id,
            "nickname": nickname,
        }]
        
        # Удаляем старые поля (опционально, для чистоты)
        # normalized.pop("assignee", None)
        # normalized.pop("assignee_user_id", None)
    
    return normalized


@dataclass
class ValidatorResult:
    is_sufficient: bool
    present_fields: List[str]
    missing_fields: List[str]
    clarification_question: Optional[str]
    normalized: Dict[str, Optional[str]]
    reasoning: Optional[str] = None
    # Метрики LLM-запроса
    openai_processing_ms: Optional[int] = None
    x_request_id: Optional[str] = None
    model: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


@dataclass
class RouterDecisionResult:
    """Результат решения роутера."""
    action: Optional[str]
    reasoning: Optional[str]
    # Метрики LLM-запроса
    openai_processing_ms: Optional[int] = None
    x_request_id: Optional[str] = None
    model: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


def _build_validator_messages(text: str, style_summary: str = "", style_examples: str = "") -> List[Dict[str, str]]:
    # Используем локальную таймзону процесса, чтобы не привязываться к конкретной зоне
    now = datetime.now().astimezone()

    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A") 

#     system = f"""
# You are task tracker validator. User would say something like "@richard should do report due tomorrow, high piority"
# You need to validate this message and answer if anything missing or lacks clarity.
# strictly return JSON:
# {{
#   "is_sufficient": true|false,
#   "present_fields": ["assignee","action","deadline","priority"],
#   "missing_fields": [],
#   "clarification_question": "…",
#   "normalized": {{
#     "assignee": "@richard",
#     "action": "подготовить отчёт",
#     "deadline": "2025-10-12 12:00",
#     "priority": "high"
#   }}
# }}
# If something is missing, is_sufficient=false, fill in missing_fields and ask ONE particular question.
# Todays date is: {today_iso}, weekday name: {weekday_name}, time: {time_iso}.
# Return strictly JSON.
# """

#     system = f"""
# Ты валидатор трекера задач.
# Сегодняшняя дата: {today_iso}, день недели: {weekday_name}, время: {time_iso}.

# ###ЦЕЛЬ:
# Ты имеешь историю переписки с менеджером, создающим задачи для своих подчиненных, тебе нужно понять, достаточно ли информации для создания задачи или нужны еще вопросы и уточнения.

# ###ПРАВИЛА:
# 1)СМОТРИ ИСТОРИЮ: при анализе сообщения учитывай контекст предыдущих сообщений, если они есть.
# 2)У компании есть своя внутренняя терминология — не уточняй значения слов, которые могут быть понятны внутри команды (например, названия проектов, внутренних инструментов, процессов). Уточный если почти уверен, что информации недостаточно
# 3)Пользователь напишет что-то вроде: «@ivan должен сделать отчёт к завтрашнему дню, приоритет высокий».
# Тебе необходимо валидировать это сообщение и ответить, если что-то пропущено или неясно.
# 4)Если что-то пропущено, кроме приоритета, ТО ОБЯЗАТЕЛЬНО ВЫСТАВИ is_sufficient=false, ЗАПОЛНИ missing_fields и задай ОДИН конкретный вопрос.
# 5)Если пропущен приоритет или указан не явно, СТАВЬ ('средний') И НЕ УТОЧНЯЙ ВОПРОС ПРО ПРИОРИТЕТ и НЕ ДОБАВЛЯЙ ЕГО В missing_fields!
# 6)ОБЯЗАТЕЛЬНО нужно уточнить день дедлайна задачи, но не обязательно время, если ты видишь, что вопрос про время игнорируется, просто поставь в указнную дату на 18:00!! Не мучай вопросами про время!
# 7)Возвращай строго JSON.
# 8)Если тебе говорят дату в формате "через n дней", то прибавь к сегодняшней дате n дней.
# 9)Адресат задачи должен быть указан строго в формате @username! Если он указан иначе, выстави в missing_fields "assignee" и в уточняющем вопросе укажи что-то типа "Чтобы я поняла, кому адресована задача, нужно указать его @username".


# ###ФОРМАТ ВЫВОДА
# Возвращай строго JSON:
# {{
#   "is_sufficient": true|false,
#   "present_fields": ["assignee","action","deadline","priority"],
#   "missing_fields": [],
#   "clarification_question": "…",
#   "normalized": {{
#     "assignee": "@ivan",
#     "action": "подготовить отчёт",
#     "deadline": "2025-10-12 12:00",
#     "priority": "высокий"
#   }}
# }}
# """

#     system = f"""
# Ты валидатор трекера задач.
# Сегодняшняя дата: {today_iso}, день недели: {weekday_name}, время: {time_iso}.

# ###ЦЕЛЬ:
# Ты имеешь историю переписки с менеджером, создающим задачи для своих подчиненных, тебе нужно понять, достаточно ли информации для создания задачи или нужны еще вопросы и уточнения.
# Если достаточно - то создаешь полное описание задачи, которое получается вытащить из истории, если нет, то задаешь вопросы.

# ###ПРАВИЛА:
# 1)СМОТРИ ИСТОРИЮ: при анализе сообщения учитывай контекст предыдущих сообщений, если они есть.
# 2)У компании есть своя внутренняя терминология — не уточняй значения слов, которые могут быть понятны внутри команды (например, названия проектов, внутренних инструментов, процессов). Уточный если почти уверен, что информации недостаточно
# 3)Пользователь напишет что-то вроде: «@ivan должен сделать отчёт к завтрашнему дню, приоритет высокий».
# Тебе необходимо валидировать это сообщение и ответить, если что-то пропущено или неясно.
# 4)Если что-то пропущено, ТО ОБЯЗАТЕЛЬНО ВЫСТАВИ is_sufficient=false, ЗАПОЛНИ missing_fields и задай ОДИН конкретный вопрос.
# Если пропущен только приоритет — это НЕ считается отсутствием данных, и is_sufficient остаётся true. 
# 5)Если пропущен приоритет или указан неявно:
#    - Всегда автоматически устанавливай приоритет = "средний".
#    - НЕ добавляй "priority" в missing_fields.
#    - НЕ задавай никаких вопросов про приоритет.
#    - НЕ пиши в пояснениях, что приоритет не указан или что ты поставил "средний".
#    - Считай, что приоритет заполнен корректно и он присутствует в present_fields.
# 6)ОБЯЗАТЕЛЬНО нужно уточнить день дедлайна задачи, но не обязательно время, если ты видишь, что вопрос про время игнорируется, просто поставь в указнную дату на 18:00!! Не мучай вопросами про время!
# 7)Возвращай строго JSON.
# 8)Если тебе говорят дату в формате "через n дней", то прибавь к сегодняшней дате n дней. Если говорят завтра, послезавтра, в следующий вторник, обрати внимание на дату и день недели, который у нас сегодня и прибавь нужное количество дней для получения корректной даты
# 9)Адресат задачи должен быть указан строго в формате @username! Если он указан иначе, выстави в missing_fields "assignee" и в уточняющем вопросе укажи что-то типа "Чтобы я поняла, кому адресована задача, нужно указать его @username".
# 10) Смотри в контекст, там помимо того, что старые сообщения, так могли появится еще и новые (после основного сообщения которое ты видишь). Эти сообщения могут убрать твои потенциальные вопросы


# ###КОНТЕКСТ:
# В поле context содержится: "trigger_message" - сообщение, являющееся задачей; "last_user_messages" - последние сообщения пользователя в группе;
# "last_other_messages" - последние сообщения других пользователей в группе; "window_messages" - сообщения пользователя после сообщения "trigger_message" в течение 10 с.
# В ПЕРВУЮ ОЧЕРЕДЬ обрати внимание на сообщения "window_messages" - они прошли проверку и наиболее вероятно являются дополнением задачи "trigger_message". trigger_message - это ВАЖНЕЙШЕЕ сообщение, в нем хранится БОЛЬШАЯ часть информации.
# ПОТОМ смотри "last_user_messages" и "last_other_messages" - это просто контекст, они могут не нести смысловой нагрузки.
# УЧИТЫВАЙ ДАТУ - date - время в Unix формате. Те сообщения, которые ближе к "trigger_message" по дате, с большей вероятностью являются его дополнением.

# ###Стиль чата:
#  • Фразы короткие, обрывистые.
#  • Много бытового языка.
#  • Можно ошибки в словах. Это ок.
#  • Эмодзи редко.
#  • Без формальных обращений и приветствий.
#  • Если что-то бесит, покажи это, но спокойно.
#  • Если непонятно, спроси коротко “а че именно” или “куда кидать”.

# Дополнительные данные о стиле чата:
# Суммарайз: {style_summary}
# Примеры: {style_examples}



# ###ФОРМАТ ВЫВОДА
# Возвращай строго JSON:
# {{
#   "is_sufficient": true|false,
#   "present_fields": ["assignee","action","deadline","priority"],
#   "missing_fields": [],
#   "clarification_question": "…",
#   "normalized": {{
#     "assignee": "@ivan",
#     "action": "подготовить отчёт",
#     "deadline": "2025-10-12 12:00",
#     "priority": "высокий"
#   }},
#   "reasoning": "Подробное объяснение: что я уже знал из trace, какую новую информацию получил из текущего сообщения пользователя, какие сообщения из контекста были важны/неважны, откуда взял каждый элемент задачи, почему принял такое решение"
# }}
# """
    system = ""

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": text},
    ]


async def validate_task_text(text: str, context: str, chat_id: int, trace: Optional[List[Dict[str, str]]] = None, retries: int = 2) -> ValidatorResult:
    text = text + context
    logger.info(f"🔍 DEBUG: Starting LLM validation for text: {text[:100]}...")
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        logger.info(f"🔄 DEBUG: LLM attempt {attempt + 1}/{retries + 1}")
        style_summary, style_examples = await _load_group_style(chat_id)
        raw = await chat(_build_validator_messages(text, style_summary, style_examples), temperature=0.2)
        logger.info(f"📥 DEBUG: LLM returned: {raw[:200] if raw else 'None'}...")
        if not raw:
            last_err = RuntimeError("empty validator response")
            continue
        try:
            data = json.loads(raw)
            normalized = dict(data.get("normalized") or {})
            normalized = _convert_legacy_assignee_to_assignees(normalized)
            return ValidatorResult(
                is_sufficient=bool(data.get("is_sufficient")),
                present_fields=list(data.get("present_fields") or []),
                missing_fields=list(data.get("missing_fields") or []),
                clarification_question=data.get("clarification_question"),
                normalized=normalized,
                reasoning=data.get("reasoning"),
            )
        except Exception as e:
            last_err = e
    raise RuntimeError(f"validator failed to return JSON: {last_err}")


def _build_validator_task_creation(text: str, context: Any, chat_user_pairs: Any, trace: Any, original_pending: Any, original: Any = None, style_summary: str = "", style_examples: str = "") -> List[Dict[str, str]]:
    from zoneinfo import ZoneInfo
    # tz = ZoneInfo("Europe/Moscow")
    now = datetime.now().astimezone()

    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A") 

    # Контекст теперь — список кортежей (text, username, date) в хронологическом порядке
    # Формируем краткое строковое представление для LLM
    try:
        slice_preview = context if isinstance(context, list) else []
    except Exception:
        slice_preview = []
    original_text = ""
    original_username = ""
    if original:
        original_text = original.text
        original_username = original.from_user.username
    # payload = f"Сообщение пользователя: {text}. Сообщение, на которое ссылается пользователь: message from '{original_username}' with text '{original_text}'. Пары username+nickname: {chat_user_pairs}. Trace этой задачи: {trace}. Контекст чата (хронология): {slice_preview}."
    payload = f"{context}"

    template = get_prompt("validation.task_creation")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
    )

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": payload},
    ]



async def validate_task_creation(text: str, context: Any, chat_id: int, chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Optional[Dict[str, Any]] = None, original: Any = None, retries: int = 2) -> ValidatorResult:
    logger.info(f"🔍 DEBUG: Starting LLM validation for text: {text[:100]}...")
    last_err: Optional[Exception] = None
    llm_metrics = {}
    for attempt in range(retries + 1):
        logger.info(f"🔄 DEBUG: LLM attempt {attempt + 1}/{retries + 1}")
        style_summary, style_examples = await _load_group_style(chat_id)
        result = await chat_with_metrics(_build_validator_task_creation(text, context, chat_user_pairs, trace, original_pending, original, style_summary, style_examples), temperature=0.2, source="validator_task_creation")
        if not result:
            last_err = RuntimeError("empty validator response from chat_with_metrics")
            continue
        
        raw = result.get("content")
        llm_metrics = {
            "openai_processing_ms": result.get("openai_processing_ms"),
            "x_request_id": result.get("x_request_id"),
            "model": result.get("model"),
            "prompt_tokens": result.get("prompt_tokens"),
            "completion_tokens": result.get("completion_tokens"),
        }
        
        logger.info(f"📥 DEBUG: LLM returned: {raw[:200] if raw else 'None'}...")
        if not raw:
            last_err = RuntimeError("empty validator response")
            continue
        try:
            data = json.loads(raw)
            normalized = dict(data.get("normalized") or {})
            normalized = _convert_legacy_assignee_to_assignees(normalized)
            return ValidatorResult(
                is_sufficient=bool(data.get("is_sufficient")),
                present_fields=list(data.get("present_fields") or []),
                missing_fields=list(data.get("missing_fields") or []),
                clarification_question=data.get("clarification_question"),
                normalized=normalized,
                reasoning=data.get("reasoning"),
                openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                x_request_id=llm_metrics.get("x_request_id"),
                model=llm_metrics.get("model"),
                prompt_tokens=llm_metrics.get("prompt_tokens"),
                completion_tokens=llm_metrics.get("completion_tokens"),
            )
        except Exception as e:
            last_err = e
    raise RuntimeError(f"validator failed to return JSON: {last_err}")


def _build_validator_task_clarification(text: str, context: Any, pending_task: Optional[Dict[str, Any]], chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Any = None, original: Any = None, style_summary: str = "", style_examples: str = "") -> List[Dict[str, str]]:
    now = datetime.now().astimezone()

    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A") 

    # Контекст теперь — список кортежей (text, username, date) в хронологическом порядке
    try:
        slice_preview = context if isinstance(context, list) else []
    except Exception:
        slice_preview = []
    # pending = None
    # if original_pending:
    #     pending = original_pending
    #     logger.info("ДОСТАЛ ОРИГИНАЛ_ПРИНГЛС")
    # else:
    #     pending = pending_task
    original_text = ""
    original_username = ""
    if original:
        original_text = original.text
        original_username = original.from_user.username
    payload = f"{context}"
    # НАДО БЫ ЕЩЕ ВОПРОС ОТ ЛЛМКИ ПЕРЕДАВАТЬ
    template = get_prompt("validation.task_clarification")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
    )

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": payload},
    ]



async def validate_task_clarification(text: str, context: Any, pending_task: Optional[Dict[str, Any]], chat_id: int, chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Optional[Dict[str, Any]] = None, original: Any = None, retries: int = 2) -> ValidatorResult:
    logger.info(f"🔍 DEBUG: Starting LLM validation for text: {text[:100]}...")
    last_err: Optional[Exception] = None
    llm_metrics = {}
    for attempt in range(retries + 1):
        logger.info(f"🔄 DEBUG: LLM attempt {attempt + 1}/{retries + 1}")
        style_summary, style_examples = await _load_group_style(chat_id)
        result = await chat_with_metrics(_build_validator_task_clarification(text, context, pending_task, chat_user_pairs, trace, original_pending, original, style_summary, style_examples), temperature=0.2, source="validator_task_clarification")
        if not result:
            last_err = RuntimeError("empty validator response from chat_with_metrics")
            continue
        
        raw = result.get("content")
        llm_metrics = {
            "openai_processing_ms": result.get("openai_processing_ms"),
            "x_request_id": result.get("x_request_id"),
            "model": result.get("model"),
            "prompt_tokens": result.get("prompt_tokens"),
            "completion_tokens": result.get("completion_tokens"),
        }
        
        logger.info(f"📥 DEBUG: LLM returned: {raw[:200] if raw else 'None'}...")
        if not raw:
            last_err = RuntimeError("empty validator response")
            continue
        try:
            data = json.loads(raw)
            normalized = dict(data.get("normalized") or {})
            normalized = _convert_legacy_assignee_to_assignees(normalized)
            return ValidatorResult(
                is_sufficient=bool(data.get("is_sufficient")),
                present_fields=list(data.get("present_fields") or []),
                missing_fields=list(data.get("missing_fields") or []),
                clarification_question=data.get("clarification_question"),
                normalized=normalized,
                reasoning=data.get("reasoning"),
                openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                x_request_id=llm_metrics.get("x_request_id"),
                model=llm_metrics.get("model"),
                prompt_tokens=llm_metrics.get("prompt_tokens"),
                completion_tokens=llm_metrics.get("completion_tokens"),
            )
        except Exception as e:
            last_err = e
    raise RuntimeError(f"validator failed to return JSON: {last_err}")


def _build_validator_task_change(text: str, context: Any, user_tasks: List[Any], chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Any = None, original: Any = None, style_summary: str = "", style_examples: str = "") -> List[Dict[str, str]]:
    now = datetime.now().astimezone()

    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A") 

    # Формируем список задач для контекста
    tasks_list = []
    try:
        for task in user_tasks:
            task_dict = {
                "task_id": getattr(task, "task_id", None),
                "task": getattr(task, "task", None),
                "to_": getattr(task, "to_", None),
                "to_user_id": getattr(task, "to_user_id", None),
                "deadline": getattr(task, "expiration", None).isoformat() if getattr(task, "expiration", None) else None,
                "priority": getattr(task, "priority", None),
            }
            tasks_list.append(task_dict)
    except Exception:
        tasks_list = []

    # Контекст теперь — список кортежей (text, username, date) в хронологическом порядке
    try:
        slice_preview = context if isinstance(context, list) else []
    except Exception:
        slice_preview = []
    original_text = ""
    if original:
        original_text = original.text
    payload = f"{context}"

    template = get_prompt("validation.task_change")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
    )

    # Добавляем список задач в payload
    import json as json_module
    tasks_json = json_module.dumps(tasks_list, ensure_ascii=False, default=str)
    payload_with_tasks = f"{payload}\n\nСписок задач пользователя (user_tasks):\n{tasks_json}"

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": payload_with_tasks},
    ]


async def validate_task_change(text: str, context: Any, user_tasks: List[Any], chat_id: int, chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Optional[Dict[str, Any]] = None, original: Any = None, retries: int = 2) -> ValidatorResult:
    """Валидация изменения задачи: определяет, какую задачу изменить и достаточно ли информации.
    
    Returns:
        ValidatorResult с дополнительным полем task_id в normalized (если удалось определить)
    """
    logger.info(f"🔍 DEBUG: Starting LLM validation for task change, text: {text[:100]}...")
    last_err: Optional[Exception] = None
    llm_metrics = {}
    for attempt in range(retries + 1):
        logger.info(f"🔄 DEBUG: LLM attempt {attempt + 1}/{retries + 1}")
        style_summary, style_examples = await _load_group_style(chat_id)
        result = await chat_with_metrics(_build_validator_task_change(text, context, user_tasks, chat_user_pairs, trace, original_pending, original, style_summary, style_examples), temperature=0.2, source="validator_task_change")
        if not result:
            last_err = RuntimeError("empty validator response from chat_with_metrics")
            continue
        
        raw = result.get("content")
        llm_metrics = {
            "openai_processing_ms": result.get("openai_processing_ms"),
            "x_request_id": result.get("x_request_id"),
            "model": result.get("model"),
            "prompt_tokens": result.get("prompt_tokens"),
            "completion_tokens": result.get("completion_tokens"),
        }
        
        logger.info(f"📥 DEBUG: LLM returned: {raw[:200] if raw else 'None'}...")
        if not raw:
            last_err = RuntimeError("empty validator response")
            continue
        try:
            data = json.loads(raw)
            # task_id может быть в normalized или отдельно
            task_id = data.get("task_id") or (data.get("normalized") or {}).get("task_id")
            normalized = dict(data.get("normalized") or {})
            if task_id is not None:
                normalized["task_id"] = task_id
            return ValidatorResult(
                is_sufficient=bool(data.get("is_sufficient")),
                present_fields=list(data.get("present_fields") or []),
                missing_fields=list(data.get("missing_fields") or []),
                clarification_question=data.get("clarification_question"),
                normalized=normalized,
                reasoning=data.get("reasoning"),
                openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                x_request_id=llm_metrics.get("x_request_id"),
                model=llm_metrics.get("model"),
                prompt_tokens=llm_metrics.get("prompt_tokens"),
                completion_tokens=llm_metrics.get("completion_tokens"),
            )
        except Exception as e:
            last_err = e
    raise RuntimeError(f"validator failed to return JSON: {last_err}")


def _build_validator_task_change_clarification(text: str, context: Any, pending_task: Optional[Dict[str, Any]], chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Any = None, original: Any = None, style_summary: str = "", style_examples: str = "") -> List[Dict[str, str]]:
    now = datetime.now().astimezone()

    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A") 

    # Контекст теперь — список кортежей (text, username, date) в хронологическом порядке
    try:
        slice_preview = context if isinstance(context, list) else []
    except Exception:
        slice_preview = []
    original_text = ""
    original_username = ""
    if original:
        original_text = original.text
        original_username = original.from_user.username
    payload = f"{context}"

    template = get_prompt("validation.task_change_clarification")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
    )

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": payload},
    ]


async def validate_task_change_clarification(text: str, context: Any, pending_task: Optional[Dict[str, Any]], chat_id: int, chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Optional[Dict[str, Any]] = None, original: Any = None, retries: int = 2) -> ValidatorResult:
    logger.info(f"🔍 DEBUG: Starting LLM validation for task change clarification, text: {text[:100]}...")
    last_err: Optional[Exception] = None
    llm_metrics = {}
    for attempt in range(retries + 1):
        logger.info(f"🔄 DEBUG: LLM attempt {attempt + 1}/{retries + 1}")
        style_summary, style_examples = await _load_group_style(chat_id)
        result = await chat_with_metrics(_build_validator_task_change_clarification(text, context, pending_task, chat_user_pairs, trace, original_pending, original, style_summary, style_examples), temperature=0.2, source="validator_task_change_clarification")
        if not result:
            last_err = RuntimeError("empty validator response from chat_with_metrics")
            continue
        
        raw = result.get("content")
        llm_metrics = {
            "openai_processing_ms": result.get("openai_processing_ms"),
            "x_request_id": result.get("x_request_id"),
            "model": result.get("model"),
            "prompt_tokens": result.get("prompt_tokens"),
            "completion_tokens": result.get("completion_tokens"),
        }
        
        logger.info(f"📥 DEBUG: LLM returned: {raw[:200] if raw else 'None'}...")
        if not raw:
            last_err = RuntimeError("empty validator response")
            continue
        try:
            data = json.loads(raw)
            # task_id должен быть в normalized из trace.target_task_id
            normalized = dict(data.get("normalized") or {})
            # Если task_id не указан, но есть в trace, добавляем его
            if "task_id" not in normalized and pending_task and pending_task.get("trace"):
                target_task_id = pending_task["trace"].get("target_task_id")
                if target_task_id:
                    normalized["task_id"] = target_task_id
            normalized = _convert_legacy_assignee_to_assignees(normalized)
            return ValidatorResult(
                is_sufficient=bool(data.get("is_sufficient")),
                present_fields=list(data.get("present_fields") or []),
                missing_fields=list(data.get("missing_fields") or []),
                clarification_question=data.get("clarification_question"),
                normalized=normalized,
                reasoning=data.get("reasoning"),
                openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                x_request_id=llm_metrics.get("x_request_id"),
                model=llm_metrics.get("model"),
                prompt_tokens=llm_metrics.get("prompt_tokens"),
                completion_tokens=llm_metrics.get("completion_tokens"),
            )
        except Exception as e:
            last_err = e
    raise RuntimeError(f"validator failed to return JSON: {last_err}")


def _build_validator_task_changing(text: str, context: Any, changing_task: Optional[Dict[str, Any]], chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Any = None, original: Any = None, style_summary: str = "", style_examples: str = "") -> List[Dict[str, str]]:
    now = datetime.now().astimezone()

    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A") 

    # Контекст теперь — список кортежей (text, username, date) в хронологическом порядке
    try:
        slice_preview = context if isinstance(context, list) else []
    except Exception:
        slice_preview = []
    original_text = ""
    if original:
        original_text = original.text
    payload = f"{context}"

    template = get_prompt("validation.task_changing")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
    )

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": payload},
    ]



def _build_validator_task_complete(text: str, context: Any, user_tasks: List[Any], chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Any = None, original: Any = None, complete_clarification_trigger_text: str = "", style_summary: str = "", style_examples: str = "") -> List[Dict[str, str]]:
    now = datetime.now().astimezone()

    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A") 

    # Формируем список задач для контекста
    tasks_list = []
    try:
        for task in user_tasks:
            task_dict = {
                "task_id": getattr(task, "task_id", None),
                "task": getattr(task, "task", None),
                "from_": getattr(task, "from_", None),
                "to_": getattr(task, "to_", None),
                "to_user_id": getattr(task, "to_user_id", None),
                "deadline": getattr(task, "expiration", None).isoformat() if getattr(task, "expiration", None) else None,
                "priority": getattr(task, "priority", None),
            }
            tasks_list.append(task_dict)
    except Exception:
        tasks_list = []

    original_text = ""
    if original:
        try:
            original_text = (getattr(original, "text", None) or getattr(original, "caption", None) or "").strip()
        except Exception:
            original_text = ""

    # Если пользователь отвечает на сообщение (reply) — явно выделяем контекст уточнения,
    # чтобы LLM учитывала и вопрос бота, и историю чата с исходным сообщением пользователя.
    if isinstance(context, dict):
        payload = f"{context}"
        if original_text and original:
            chat_history = context.get("chat_history") or []
            clarification_block = (
                "\n\n--- Ответ на уточняющий вопрос ---\n"
                "Пользователь отвечает на уточняющий вопрос бота (аналогично clarification для create_task: контекст уточнения передаётся явно).\n"
                f"Исходное сообщение пользователя (которое вызвало уточнение): {complete_clarification_trigger_text or '(не сохранено)'}\n"
                f"Вопрос бота (сообщение, на которое ответил пользователь): {original_text}\n"
                f"Ответ пользователя (текущее сообщение): {text}\n"
                "История чата (дополнительный контекст): "
            )
            import json as json_module
            clarification_block += json_module.dumps(chat_history, ensure_ascii=False, default=str)
            payload = payload + clarification_block
    else:
        payload = f"{context}"

    template = get_prompt("validation.task_complete")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
    )

    # Добавляем список задач в payload
    import json as json_module
    tasks_json = json_module.dumps(tasks_list, ensure_ascii=False, default=str)
    payload_with_tasks = f"{payload}\n\nСписок активных задач пользователя (user_tasks):\n{tasks_json}"

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": payload_with_tasks},
    ]


async def validate_task_complete(text: str, context: Any, user_tasks: List[Any], chat_id: int, chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Optional[Dict[str, Any]] = None, original: Any = None, complete_clarification_trigger_text: str = "", retries: int = 2) -> ValidatorResult:
    """Валидация завершения задачи: определяет, какую задачу завершить.
    
    Returns:
        ValidatorResult с task_id в normalized (если удалось определить)
    """
    logger.info(f"🔍 DEBUG: Starting LLM validation for task complete, text: {text[:100]}...")
    last_err: Optional[Exception] = None
    llm_metrics = {}
    for attempt in range(retries + 1):
        logger.info(f"🔄 DEBUG: LLM attempt {attempt + 1}/{retries + 1}")
        style_summary, style_examples = await _load_group_style(chat_id)
        result = await chat_with_metrics(
            _build_validator_task_complete(
                text, context, user_tasks, chat_user_pairs,
                trace, original_pending, original,
                complete_clarification_trigger_text=complete_clarification_trigger_text,
                style_summary=style_summary, style_examples=style_examples,
            ),
            temperature=0.2,
            source="validator_task_complete"
        )
        if not result:
            last_err = RuntimeError("empty validator response from chat_with_metrics")
            continue
        
        raw = result.get("content")
        llm_metrics = {
            "openai_processing_ms": result.get("openai_processing_ms"),
            "x_request_id": result.get("x_request_id"),
            "model": result.get("model"),
            "prompt_tokens": result.get("prompt_tokens"),
            "completion_tokens": result.get("completion_tokens"),
        }
        
        logger.info(f"📥 DEBUG: LLM returned: {raw[:200] if raw else 'None'}...")
        if not raw:
            last_err = RuntimeError("empty validator response")
            continue
        try:
            data = json.loads(raw)
            # task_id может быть в normalized или отдельно
            task_id = data.get("task_id") or (data.get("normalized") or {}).get("task_id")
            normalized = dict(data.get("normalized") or {})
            if task_id is not None:
                normalized["task_id"] = task_id
            normalized = _convert_legacy_assignee_to_assignees(normalized)
            return ValidatorResult(
                is_sufficient=bool(data.get("is_sufficient")),
                present_fields=list(data.get("present_fields") or []),
                missing_fields=list(data.get("missing_fields") or []),
                clarification_question=data.get("clarification_question"),
                normalized=normalized,
                reasoning=data.get("reasoning"),
                openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                x_request_id=llm_metrics.get("x_request_id"),
                model=llm_metrics.get("model"),
                prompt_tokens=llm_metrics.get("prompt_tokens"),
                completion_tokens=llm_metrics.get("completion_tokens"),
            )
        except Exception as e:
            last_err = e
    raise RuntimeError(f"validator failed to return JSON: {last_err}")


def _build_validator_task_accept(text: str, context: Any, author_tasks: List[Any], chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Any = None, original: Any = None, style_summary: str = "", style_examples: str = "") -> List[Dict[str, str]]:
    now = datetime.now().astimezone()

    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A") 

    # Формируем список задач для контекста
    tasks_list = []
    try:
        for task in author_tasks:
            # Для задач в done_waiting нужно также передать информацию об исполнителе
            task_dict = {
                "task_id": getattr(task, "task_id", None),
                "task": getattr(task, "task", None),
                "from_": getattr(task, "from_", None),
                "to_": getattr(task, "to_", None),
                "to_user_id": getattr(task, "to_user_id", None),
                "assignees": getattr(task, "assignees", None),  # Множественные адресаты
                "flow_initiator_user_id": getattr(task, "flow_initiator_user_id", None),  # ID исполнителя, который сдал
                "deadline": getattr(task, "expiration", None).isoformat() if getattr(task, "expiration", None) else None,
                "priority": getattr(task, "priority", None),
                "status": getattr(task, "status", None),
            }
            tasks_list.append(task_dict)
    except Exception:
        tasks_list = []

    # Контекст теперь — список кортежей (text, username, date) в хронологическом порядке
    try:
        slice_preview = context if isinstance(context, list) else []
    except Exception:
        slice_preview = []
    original_text = ""
    if original:
        original_text = original.text
    payload = f"{context}"

    template = get_prompt("validation.task_accept")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
    )

    # Добавляем список задач в payload
    import json as json_module
    tasks_json = json_module.dumps(tasks_list, ensure_ascii=False, default=str)
    payload_with_tasks = f"{payload}\n\nСписок задач автора в статусе done_waiting (author_tasks):\n{tasks_json}"

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": payload_with_tasks},
    ]


async def validate_task_accept(text: str, context: Any, author_tasks: List[Any], chat_id: int, chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Optional[Dict[str, Any]] = None, original: Any = None, retries: int = 2) -> ValidatorResult:
    """Валидация принятия задачи: определяет, какую задачу принять и какого исполнителя.
    
    Returns:
        ValidatorResult с task_id и executor_user_id в normalized (если удалось определить)
    """
    logger.info(f"🔍 DEBUG: Starting LLM validation for task accept, text: {text[:100]}...")
    last_err: Optional[Exception] = None
    llm_metrics = {}
    for attempt in range(retries + 1):
        logger.info(f"🔄 DEBUG: LLM attempt {attempt + 1}/{retries + 1}")
        style_summary, style_examples = await _load_group_style(chat_id)
        result = await chat_with_metrics(_build_validator_task_accept(text, context, author_tasks, chat_user_pairs, trace, original_pending, original, style_summary, style_examples), temperature=0.2, source="validator_task_accept")
        if not result:
            last_err = RuntimeError("empty validator response from chat_with_metrics")
            continue
        
        raw = result.get("content")
        llm_metrics = {
            "openai_processing_ms": result.get("openai_processing_ms"),
            "x_request_id": result.get("x_request_id"),
            "model": result.get("model"),
            "prompt_tokens": result.get("prompt_tokens"),
            "completion_tokens": result.get("completion_tokens"),
        }
        
        logger.info(f"📥 DEBUG: LLM returned: {raw[:200] if raw else 'None'}...")
        if not raw:
            last_err = RuntimeError("empty validator response")
            continue
        try:
            data = json.loads(raw)
            # task_id и executor_user_id могут быть в normalized или отдельно
            task_id = data.get("task_id") or (data.get("normalized") or {}).get("task_id")
            executor_user_id = data.get("executor_user_id") or (data.get("normalized") or {}).get("executor_user_id")
            normalized = dict(data.get("normalized") or {})
            if task_id is not None:
                normalized["task_id"] = task_id
            if executor_user_id is not None:
                normalized["executor_user_id"] = executor_user_id
            normalized = _convert_legacy_assignee_to_assignees(normalized)
            return ValidatorResult(
                is_sufficient=bool(data.get("is_sufficient")),
                present_fields=list(data.get("present_fields") or []),
                missing_fields=list(data.get("missing_fields") or []),
                clarification_question=data.get("clarification_question"),
                normalized=normalized,
                reasoning=data.get("reasoning"),
                openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                x_request_id=llm_metrics.get("x_request_id"),
                model=llm_metrics.get("model"),
                prompt_tokens=llm_metrics.get("prompt_tokens"),
                completion_tokens=llm_metrics.get("completion_tokens"),
            )
        except Exception as e:
            last_err = e
    raise RuntimeError(f"validator failed to return JSON: {last_err}")


async def validate_task_changing(text: str, context: Any, changing_task: Optional[Dict[str, Any]], chat_id: int, chat_user_pairs: Any, trace: Optional[List[Dict[str, str]]] = None, original_pending: Optional[Dict[str, Any]] = None, original: Any = None, retries: int = 2) -> ValidatorResult:
    logger.info(f"🔍 DEBUG: Starting LLM validation for text: {text[:100]}...")
    last_err: Optional[Exception] = None
    llm_metrics = {}
    for attempt in range(retries + 1):
        logger.info(f"🔄 DEBUG: LLM attempt {attempt + 1}/{retries + 1}")
        style_summary, style_examples = await _load_group_style(chat_id)
        result = await chat_with_metrics(_build_validator_task_changing(text, context, changing_task, chat_user_pairs, trace, original_pending, original, style_summary, style_examples), temperature=0.2, source="validator_task_changing")
        if not result:
            last_err = RuntimeError("empty validator response from chat_with_metrics")
            continue
        
        raw = result.get("content")
        llm_metrics = {
            "openai_processing_ms": result.get("openai_processing_ms"),
            "x_request_id": result.get("x_request_id"),
            "model": result.get("model"),
            "prompt_tokens": result.get("prompt_tokens"),
            "completion_tokens": result.get("completion_tokens"),
        }
        
        logger.info(f"📥 DEBUG: LLM returned: {raw[:200] if raw else 'None'}...")
        if not raw:
            last_err = RuntimeError("empty validator response")
            continue
        try:
            data = json.loads(raw)
            normalized = dict(data.get("normalized") or {})
            normalized = _convert_legacy_assignee_to_assignees(normalized)
            return ValidatorResult(
                is_sufficient=bool(data.get("is_sufficient")),
                present_fields=list(data.get("present_fields") or []),
                missing_fields=list(data.get("missing_fields") or []),
                clarification_question=data.get("clarification_question"),
                normalized=normalized,
                reasoning=data.get("reasoning"),
                openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                x_request_id=llm_metrics.get("x_request_id"),
                model=llm_metrics.get("model"),
                prompt_tokens=llm_metrics.get("prompt_tokens"),
                completion_tokens=llm_metrics.get("completion_tokens"),
            )
        except Exception as e:
            last_err = e
    raise RuntimeError(f"validator failed to return JSON: {last_err}")


# ====== Username resolve by chat_user_pairs ======
def _build_username_resolve(text: str, chat_user_pairs: Any, style_summary: str = "", style_examples: str = "") -> List[Dict[str, str]]:
    now = datetime.now().astimezone()
    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A")

    payload = f"User_message: {text}. User_aliases: {chat_user_pairs}."

    system = get_prompt("username_resolver.system")

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": payload},
    ]


async def resolve_username(text: str, chat_id: int, chat_user_pairs: Any, retries: int = 2) -> Optional[dict]:
    """
    Резолвит username/nickname/user_id по сообщению и списку пользователей чата.
    
    Returns:
        dict с ключами:
        - "username": str - username с @ или ""
        - "nickname": str - никнейм пользователя или ""
        - "user_id": int | None - telegram user_id или None
        
        None - если не удалось разрешить
    """
    logger.info(f"🔍 DEBUG: Username resolve start, text[:120]=%r", (text[:120] + "…") if text and len(text) > 120 else text)
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            logger.info(f"🔄 DEBUG: Username LLM attempt {attempt + 1}/{retries + 1}")
            style_summary, style_examples = await _load_group_style(chat_id)
            raw = await chat(_build_username_resolve(text, chat_user_pairs, style_summary, style_examples), temperature=0.0)
            logger.info(
                "📥 DEBUG: Username LLM returned: %r",
                (raw[:200] + "…") if raw and len(raw) > 200 else raw,
            )
            if not raw:
                last_err = RuntimeError("empty username resolver response")
                continue
            data = json.loads(raw)
            
            # Извлекаем все три поля
            username = (data.get("username") or "").strip()
            nickname = (data.get("nickname") or "").strip()
            user_id_str = (data.get("user_id") or "").strip()
            
            # Парсим user_id
            user_id = None
            if user_id_str:
                try:
                    user_id = int(user_id_str)
                except (ValueError, TypeError):
                    logger.warning(f"Failed to parse user_id: {user_id_str!r}")
            
            # Проверяем что хотя бы что-то получили
            if username or user_id:
                # Валидация: по промпту должно быть ИЛИ username ИЛИ (nickname+user_id), но не оба
                if user_id and username:
                    # По промпту: если есть user_id, значит нет username - очищаем
                    logger.warning(f"Got both username and user_id, clearing username as per prompt logic: username={username!r}, user_id={user_id}")
                    username = ""
                
                # Нормализуем username: убираем "@" если есть (ЛЛМ возвращает с "@", но внутри системы храним без)
                if username and username.startswith("@"):
                    username = username[1:].strip()
                
                result = {
                    "username": username,
                    "nickname": nickname,
                    "user_id": user_id
                }
                logger.info(f"✅ DEBUG: Username resolved: {result}")
                return result
            
            # Если ничего не нашли - возвращаем None
            if not username and not user_id:
                logger.info("🔍 DEBUG: No username/user_id found, returning None")
                return None
                
            # Если получили что-то неожиданное — пробуем заново
            last_err = RuntimeError(f"unexpected resolver result: username={username!r}, user_id={user_id}")
        except Exception as e:
            last_err = e
            logger.warning(f"🔄 DEBUG: Username resolve attempt {attempt + 1} failed: {e}")
    
    logger.warning(f"❌ username resolve failed after {retries + 1} attempts: {last_err}")
    return None


# ====== Router decision (NLU) ======
def _build_router_messages(text: str, context: Dict[str, Any], original_pending: Optional[Dict[str, Any]], original: Any = None) -> List[Dict[str, str]]:
    original_text = ""
    original_username = ""
    if original:
        original_text = original.text
        original_username = original.from_user.username
    system = get_prompt("router.decision")
    user = f"{context}."
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


async def llm_router_decide(text: str, context: Dict[str, Any], original_pending: Optional[Dict[str, Any]], original: Any = None, retries: int = 2, temperature: float = 0.0) -> RouterDecisionResult:
    """Решает действие по тексту: create_task|clarification_task|change_task|complete_task|accept_task|cancel_task|chatter|list_tasks|help|ignore.

    Возвращает RouterDecisionResult с action, reasoning и метриками LLM-запроса.
    """
    logger.info(f"🔍 DEBUG: Router decide start, text[:120]=%r", (text[:120] + "…") if text and len(text) > 120 else text)
    # logger.info(f"original_pending{original_pending}")
    last_err: Optional[Exception] = None
    llm_metrics = {}
    allowed = {"create_task", "clarification_task", "change_task", "complete_task", "accept_task", "list_tasks", "list_others_tasks", "list_mytasks", "help", "cancel_task", "ignore"}
    for attempt in range(retries + 1):
        try:
            logger.info(f"🔄 DEBUG: Router LLM attempt {attempt + 1}/{retries + 1}")
            result = await chat_with_metrics(_build_router_messages(text, context, original_pending, original), temperature=temperature, source="llm_router_decide")
            if not result:
                last_err = RuntimeError("empty router response from chat_with_metrics")
                continue
            
            raw = result.get("content")
            llm_metrics = {
                "openai_processing_ms": result.get("openai_processing_ms"),
                "x_request_id": result.get("x_request_id"),
                "model": result.get("model"),
                "prompt_tokens": result.get("prompt_tokens"),
                "completion_tokens": result.get("completion_tokens"),
            }
            
            logger.info(f"📥 DEBUG: Router LLM returned: %r", (raw[:200] + "…") if raw and len(raw) > 200 else raw)
            if not raw:
                last_err = RuntimeError("empty router response")
                continue
            data = json.loads(raw)
            action = (data.get("action") or "").strip()
            reasoning = (data.get("reasoning") or "").strip() or None
            if action in allowed:
                return RouterDecisionResult(
                    action=action,
                    reasoning=reasoning,
                    openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                    x_request_id=llm_metrics.get("x_request_id"),
                    model=llm_metrics.get("model"),
                    prompt_tokens=llm_metrics.get("prompt_tokens"),
                    completion_tokens=llm_metrics.get("completion_tokens"),
                )
            last_err = RuntimeError(f"unexpected action: {action}")
        except Exception as e:
            last_err = e
    logger.warning(f"router decide failed: {last_err}")
    return RouterDecisionResult(
        action=None,
        reasoning=None,
        openai_processing_ms=llm_metrics.get("openai_processing_ms"),
        x_request_id=llm_metrics.get("x_request_id"),
        model=llm_metrics.get("model"),
        prompt_tokens=llm_metrics.get("prompt_tokens"),
        completion_tokens=llm_metrics.get("completion_tokens"),
    )

def _build_summarize(text: str, summary: str) -> List[Dict[str, str]]:
    system = get_prompt("summaries.detect_style")
    user = f"""
Chat_history:
"{text}"
Previous_summarise:
"{summary}"
"""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


async def llm_summarize_creator(text: str, summary: str, retries: int = 2, temperature: float = 1.1) -> Optional[str]:
    """
    Составляет суммарайз по истории чата и прошлому суммарайзу
    """
    logger.info(
        f"🔍 DEBUG: Summarize start, text[:120]=%r",
        (text[:120] + "…") if text and len(text) > 120 else text,
    )
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            logger.info(f"🔄 DEBUG: Summarize LLM attempt {attempt + 1}/{retries + 1}")
            raw = await chat(_build_summarize(text, summary), temperature=temperature)
            logger.info(
                f"📥 DEBUG: Summarize LLM returned: %r",
                # (raw[:200] + "…") if raw and len(raw) > 200 else raw,
                raw if raw and len(raw) > 200 else raw,
            )
            if not raw:
                last_err = RuntimeError("empty summarize response")
                continue
            data = json.loads(raw)
            # Диагностика типов полей
            try:
                _sum_type = type(data.get("summary")).__name__
                _ex_type = type(data.get("examples")).__name__
                logger.info("🧪 DEBUG: summarize JSON field types: summary=%s, examples=%s", _sum_type, _ex_type)
            except Exception:
                pass

            result_summary = (data.get("summary") or "")
            result_examples = data.get("examples")
            # Превью до нормализации
            try:
                _sum_preview = result_summary if isinstance(result_summary, str) else str(result_summary)
                logger.info(
                    "🧪 DEBUG: summarize summary (pre-normalize) preview=%r",
                    (_sum_preview[:200] + "…") if _sum_preview and len(_sum_preview) > 200 else _sum_preview,
                )
            except Exception:
                pass
            if not isinstance(result_examples, list):
                result_examples = []
            # Обрезаем примеры, если их слишком много
            if len(result_examples) > 15:
                result_examples = result_examples[:15]
            if not result_summary:
                last_err = RuntimeError("missing 'summary' in summarize response")
                continue
            result_json = json.dumps({"summary": result_summary, "examples": result_examples}, ensure_ascii=False)
            try:
                logger.info(
                    "📦 DEBUG: summarize result_json len=%s preview=%r",
                    len(result_json),
                    (result_json[:200] + "…") if len(result_json) > 200 else result_json,
                )
            except Exception:
                pass
            return result_json
        except Exception as e:
            last_err = e
    logger.warning(f"summarize failed: {last_err}")
    return None


def extract_prev_style_summary(last_llm_text: Optional[str]) -> str:
    """Достаёт прошлый summary из текстового поля last_llm_text.

    Ожидаемый формат сохранения: произвольный префикс (например, "[STYLE SUMMARY ...]")
    и далее JSON вида {"summary": str, "examples": [...]}.

    Возвращает пустую строку, если извлечь summary не удалось.
    """
    if not last_llm_text:
        return ""
    try:
        # Ищем начало JSON
        brace_idx = last_llm_text.find("{")
        if brace_idx == -1:
            return ""
        json_part = last_llm_text[brace_idx:].strip()
        data = json.loads(json_part)
        value = data.get("summary")
        if isinstance(value, str):
            return value.strip()
        # Если summary пришёл как объект, приведём к читаемой строке
        if isinstance(value, dict):
            try:
                # Склеиваем ключи и значения построчно, чтобы было удобно читать
                return "\n".join(f"{k}: {v}" for k, v in value.items()).strip()
            except Exception:
                try:
                    return json.dumps(value, ensure_ascii=False)
                except Exception:
                    return str(value)
    except Exception as e:
        logger.info("extract_prev_style_summary: failed to parse JSON: %s", e)
    return ""


def _parse_style_json(last_llm_text: Optional[str]) -> tuple[str, str]:
    """Парсит summary и examples из текстового поля last_llm_text.

    Возвращает кортеж (summary, examples_as_str). Ошибки парсинга гасит и
    возвращает пустые строки.
    """
    summary: str = ""
    examples_text: str = ""
    if not last_llm_text:
        return summary, examples_text
    try:
        brace_idx = last_llm_text.find("{")
        if brace_idx == -1:
            return summary, examples_text
        json_part = last_llm_text[brace_idx:].strip()
        data = json.loads(json_part)
        s = data.get("summary")
        if isinstance(s, str):
            summary = s.strip()
        elif isinstance(s, dict):
            try:
                summary = "\n".join(f"{k}: {v}" for k, v in s.items()).strip()
            except Exception:
                try:
                    summary = json.dumps(s, ensure_ascii=False)
                except Exception:
                    summary = str(s)
        ex = data.get("examples")
        if isinstance(ex, list):
            # Ограничим визуальный объём (до 15 примеров) и склеим в строку
            if len(ex) > 15:
                ex = ex[:15]
            examples_text = "\n".join(str(item) for item in ex)
        elif isinstance(ex, str):
            examples_text = ex
    except Exception as e:
        logger.info("_parse_style_json: failed to parse style JSON: %s", e)
    return summary, examples_text


async def _load_group_style(chat_id: int) -> tuple[str, str]:
    """Загружает summary и examples для стиля чата из Group.last_llm_text."""
    try:
        async with get_session() as session:
            group: Optional[Group] = await session.scalar(
                select(Group).where(Group.tg_chat_id == int(chat_id))
            )
            last_llm_text: Optional[str] = group.last_llm_text if group else None
    except Exception as e:
        logger.info("_load_group_style: failed to load Group for chat %s: %s", chat_id, e)
        return "", ""
    return _parse_style_json(last_llm_text)

def _build_style(text: str, summarise: str, examples: str) -> List[Dict[str, str]]:
    template = get_prompt("style.correct_message")
    system = template.format(text=text, summarise=summarise)
    user = f""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

def _strip_style_artifacts(text: str) -> str:
    """Убирает артефакты промпта из результата стилизации.

    Иногда модель «подхватывает» служебные заголовки вроде
    'Вот характеристика чата:' и вставляет их в финальный текст.
    """
    if not text:
        return text
    lines = str(text).splitlines()
    cleaned: list[str] = []
    for ln in lines:
        low = ln.strip().lower()
        if not low:
            cleaned.append(ln)
            continue
        if "характеристика чата" in low:
            continue
        if "стилистика чата" in low:
            continue
        cleaned.append(ln)
    return "\n".join(cleaned).strip()


@dataclass
class StyleResult:
    """Результат стилизации текста."""
    content: Optional[str]
    # Метрики LLM-запроса
    openai_processing_ms: Optional[int] = None
    x_request_id: Optional[str] = None
    model: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


async def llm_style_creator_with_metrics(text: str, chat_id: int, retries: int = 2, temperature: float = 0.2) -> StyleResult:
    """
    Корректирует стиль сообщения под стиль конкретного чата.
    Возвращает StyleResult с метриками LLM-запроса.
    """
    logger.info(
        f"🔍 DEBUG: Style start, text[:120]=%r",
        (text[:120] + "…") if text and len(text) > 120 else text,
    )
    # Шаг 1: получить last_llm_text для чата и извлечь summary/examples
    summary: str = ""
    examples: str = ""
    try:
        async with get_session() as session:
            group: Optional[Group] = await session.scalar(
                select(Group).where(Group.tg_chat_id == int(chat_id))
            )
            last_llm_text: Optional[str] = group.last_llm_text if group else None
        if last_llm_text:
            brace_idx = last_llm_text.find("{")
            if brace_idx != -1:
                json_part = last_llm_text[brace_idx:].strip()
                try:
                    data = json.loads(json_part)
                    s = data.get("summary")
                    if isinstance(s, str):
                        summary = s.strip()
                    elif isinstance(s, dict):
                        try:
                            summary = "\n".join(f"{k}: {v}" for k, v in s.items()).strip()
                        except Exception:
                            try:
                                summary = json.dumps(s, ensure_ascii=False)
                            except Exception:
                                summary = str(s)
                    ex = data.get("examples")
                    if isinstance(ex, list):
                        examples = "\n".join(str(item) for item in ex)
                    elif isinstance(ex, str):
                        examples = ex
                except Exception as e:
                    logger.info("llm_style_creator: failed to parse last_llm_text JSON: %s", e)
    except Exception as e:
        logger.info("llm_style_creator: failed to load Group.last_llm_text for chat %s: %s", chat_id, e)
    last_err: Optional[Exception] = None
    llm_metrics = {}
    for attempt in range(retries + 1):
        try:
            logger.info(f"🔄 DEBUG: Style LLM attempt {attempt + 1}/{retries + 1}")
            result = await chat_with_metrics(_build_style(text, summary, examples), temperature=temperature)
            if not result:
                last_err = RuntimeError("empty response from chat_with_metrics")
                continue
            
            raw = result.get("content")
            llm_metrics = {
                "openai_processing_ms": result.get("openai_processing_ms"),
                "x_request_id": result.get("x_request_id"),
                "model": result.get("model"),
                "prompt_tokens": result.get("prompt_tokens"),
                "completion_tokens": result.get("completion_tokens"),
            }
            
            logger.info(
                f"📥 DEBUG: Style LLM returned: %r",
                (raw[:200] + "…") if raw and len(raw) > 200 else raw,
            )
            if not raw:
                last_err = RuntimeError("empty response")
                continue

            cleaned = _strip_style_artifacts(raw)
            if not cleaned:
                cleaned = raw.strip()
            return StyleResult(
                content=cleaned,
                openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                x_request_id=llm_metrics.get("x_request_id"),
                model=llm_metrics.get("model"),
                prompt_tokens=llm_metrics.get("prompt_tokens"),
                completion_tokens=llm_metrics.get("completion_tokens"),
            )
        except Exception as e:
            last_err = e
    logger.warning(f"style failed: {last_err}")
    return StyleResult(
        content=None,
        openai_processing_ms=llm_metrics.get("openai_processing_ms"),
        x_request_id=llm_metrics.get("x_request_id"),
        model=llm_metrics.get("model"),
        prompt_tokens=llm_metrics.get("prompt_tokens"),
        completion_tokens=llm_metrics.get("completion_tokens"),
    )


async def llm_style_creator(text: str, chat_id: int, retries: int = 2, temperature: float = 0.2) -> Optional[str]:
    """
    Обратно совместимый wrapper для llm_style_creator_with_metrics().
    Возвращает только content (стилизованный текст) без метрик.
    """
    result = await llm_style_creator_with_metrics(text, chat_id, retries, temperature)
    return result.content




# ====== Custom deadline parser ======
@dataclass
class DeadlineParseResult:
    """Результат парсинга кастомного дедлайна."""
    success: bool
    deadline: Optional[datetime] = None
    error_message: Optional[str] = None
    reasoning: Optional[str] = None


def _build_deadline_parser_messages(
    user_input: str,
    current_deadline: Optional[datetime] = None
) -> List[Dict[str, str]]:
    """Строит сообщения для LLM парсера дедлайнов."""
    now = datetime.now().astimezone()
    
    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A")
    
    # Форматируем текущий дедлайн
    if current_deadline:
        current_deadline_str = current_deadline.strftime("%Y-%m-%d %H:%M")
    else:
        current_deadline_str = "не установлен"
    
    template = get_prompt("deadline_parser.system")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
        current_deadline=current_deadline_str,
    )
    
    payload = f"Сообщение пользователя: {user_input}"
    
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": payload},
    ]


async def parse_custom_deadline(
    user_input: str,
    current_deadline: Optional[datetime] = None,
    retries: int = 2
) -> DeadlineParseResult:
    """Парсит кастомный дедлайн через LLM.
    
    Args:
        user_input: сообщение пользователя с дедлайном
        current_deadline: текущий дедлайн задачи (опционально)
        retries: количество повторных попыток при ошибке
        
    Returns:
        DeadlineParseResult с результатом парсинга
    """
    logger.info(
        f"🔍 DEBUG: Deadline parser start, user_input[:120]=%r",
        (user_input[:120] + "…") if user_input and len(user_input) > 120 else user_input,
    )
    
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            logger.info(f"🔄 DEBUG: Deadline parser LLM attempt {attempt + 1}/{retries + 1}")
            raw = await chat(
                _build_deadline_parser_messages(user_input, current_deadline),
                temperature=0.1
            )
            logger.info(
                f"📥 DEBUG: Deadline parser LLM returned: %r",
                (raw[:200] + "…") if raw and len(raw) > 200 else raw,
            )
            
            if not raw:
                last_err = RuntimeError("empty deadline parser response")
                continue
            
            data = json.loads(raw)
            success = bool(data.get("success", False))
            reasoning = data.get("reasoning")
            
            if success:
                deadline_str = data.get("deadline")
                if not deadline_str:
                    last_err = RuntimeError("success=true but no deadline provided")
                    continue
                
                # Парсим дату
                try:
                    deadline = datetime.strptime(deadline_str, "%Y-%m-%d %H:%M")
                    # Добавляем timezone
                    deadline = deadline.replace(tzinfo=datetime.now().astimezone().tzinfo)
                    
                    logger.info(f"✅ DEBUG: Deadline parsed successfully: {deadline}")
                    return DeadlineParseResult(
                        success=True,
                        deadline=deadline,
                        reasoning=reasoning,
                    )
                except ValueError as e:
                    logger.warning(f"Failed to parse deadline string '{deadline_str}': {e}")
                    last_err = RuntimeError(f"invalid deadline format: {deadline_str}")
                    continue
            else:
                error_message = data.get("error_message", "Не удалось распознать дату")
                logger.info(f"⚠️ DEBUG: Deadline parser returned success=false: {error_message}")
                return DeadlineParseResult(
                    success=False,
                    error_message=error_message,
                    reasoning=reasoning,
                )
        except Exception as e:
            last_err = e
            logger.warning(f"🔄 DEBUG: Deadline parser attempt {attempt + 1} failed: {e}")
    
    logger.warning(f"❌ deadline parser failed after {retries + 1} attempts: {last_err}")
    return DeadlineParseResult(
        success=False,
        error_message="Не удалось обработать запрос, попробуйте ещё раз",
        reasoning=str(last_err) if last_err else None,
    )


# ====== Deadline suggestion (оценка сложности задачи -> рекомендуемый дедлайн) ======


def _default_deadline() -> datetime:
    """Дедлайн по умолчанию при ошибках агента: через 3 дня в 18:00."""
    now = datetime.now().astimezone()
    target = (now + timedelta(days=3)).replace(hour=18, minute=0, second=0, microsecond=0)
    if target > now:
        return target
    return (now + timedelta(days=1)).replace(hour=18, minute=0, second=0, microsecond=0)


def _build_deadline_suggestion_messages(task_text: str) -> List[Dict[str, str]]:
    """Строит сообщения для LLM-агента предложения дедлайна."""
    now = datetime.now().astimezone()
    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A")
    template = get_prompt("deadline_suggestion.system")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
    )
    user_content = f"Описание задачи:\n{task_text}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


async def suggest_deadline_for_task(
    task_text: str,
    retries: int = 2,
) -> Optional[Tuple[datetime, Optional[str]]]:
    """Оценивает сложность задачи и предлагает рекомендуемый дедлайн.

    Returns:
        - None, если task_text пустой.
        - (deadline, summary) в остальных случаях.
          При ошибках парсинга/ответа возвращает fallback-дедлайн и None.
    """
    text = (task_text or "").strip()
    if not text:
        return None

    logger.info(
        "deadline_suggestion: start for task text: %s",
        (text[:100] + "…") if len(text) > 100 else text,
    )
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            messages = _build_deadline_suggestion_messages(text)
            result = await chat_with_metrics(
                messages,
                temperature=0.2,
                source="deadline_suggestion",
            )
            if not result or not result.get("content"):
                last_err = RuntimeError("empty deadline_suggestion response")
                continue

            raw = result["content"].strip()
            if raw.startswith("```"):
                lines = raw.split("\n")
                if lines and lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].strip() == "```":
                    lines = lines[:-1]
                raw = "\n".join(lines)

            data = json.loads(raw)
            deadline_str = data.get("suggested_deadline")
            if not deadline_str:
                last_err = RuntimeError("no suggested_deadline in response")
                continue

            summary = (data.get("summary") or "").strip() or None
            deadline = datetime.strptime(deadline_str, "%Y-%m-%d %H:%M")
            deadline = deadline.replace(tzinfo=datetime.now().astimezone().tzinfo)
            now = datetime.now().astimezone()
            if deadline <= now:
                deadline = (now + timedelta(days=1)).replace(
                    hour=18,
                    minute=0,
                    second=0,
                    microsecond=0,
                )
                logger.info("deadline_suggestion: suggested deadline in past, shifted to %s", deadline)

            logger.info("deadline_suggestion: success on attempt %s", attempt + 1)
            return (deadline, summary)
        except json.JSONDecodeError as e:
            last_err = e
            logger.warning("deadline_suggestion: JSON decode error: %s", e)
        except (ValueError, KeyError) as e:
            last_err = e
            logger.warning("deadline_suggestion: parse error: %s", e)
        except Exception as e:
            last_err = e
            logger.warning("deadline_suggestion: attempt %s failed: %s", attempt + 1, e)

    if last_err:
        logger.warning("deadline_suggestion: fallback to default deadline: %s", last_err)
    return (_default_deadline(), None)


# ====== Workload assessment (оценка загруженности исполнителя) ======


@dataclass
class WorkloadAssessmentResult:
    """Результат оценки загруженности."""
    is_overloaded: bool = False
    severity: str = "none"  # "none" | "moderate" | "critical"
    reasoning: Optional[str] = None


def _build_workload_assessment_messages(
    new_task_description: str,
    new_task_deadline: str,
    new_task_priority: str,
    assignee_display: str,
    assignee_tasks_json: str,
) -> List[Dict[str, str]]:
    """Строит сообщения для LLM агента оценки загруженности."""
    now = datetime.now().astimezone()
    template = get_prompt("workload_assessment.system")
    system = template.format(
        today_iso=now.date().isoformat(),
        time_iso=now.time().isoformat(timespec="seconds"),
        weekday_name=now.strftime("%A"),
        new_task_description=new_task_description,
        new_task_deadline=new_task_deadline or "не указан",
        new_task_priority=new_task_priority or "средний",
        assignee_display=assignee_display,
        assignee_tasks_json=assignee_tasks_json,
    )
    return [{"role": "system", "content": system}]


async def assess_workload(
    new_task_description: str,
    new_task_deadline: str,
    new_task_priority: str,
    assignee_display: str,
    assignee_tasks_json: str,
    retries: int = 1,
) -> WorkloadAssessmentResult:
    """Оценивает загруженность исполнителя через LLM."""
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            messages = _build_workload_assessment_messages(
                new_task_description,
                new_task_deadline,
                new_task_priority,
                assignee_display,
                assignee_tasks_json,
            )
            result = await chat_with_metrics(messages, temperature=0.2, source="workload_assessment")
            if not result or not result.get("content"):
                last_err = RuntimeError("empty workload_assessment response")
                continue
            raw = result["content"].strip()
            if raw.startswith("```"):
                lines = raw.split("\n")
                if lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].strip() == "```":
                    lines = lines[:-1]
                raw = "\n".join(lines)
            data = json.loads(raw)
            return WorkloadAssessmentResult(
                is_overloaded=bool(data.get("is_overloaded", False)),
                severity=data.get("severity", "none"),
                reasoning=data.get("reasoning"),
            )
        except Exception as e:
            last_err = e
            logger.warning("workload_assessment: attempt %s failed: %s", attempt + 1, e)
    logger.warning("workload_assessment: all attempts failed: %s", last_err)
    return WorkloadAssessmentResult()


# ====== Workload redistribution (предложение перераспределения) ======


@dataclass
class WorkloadRedistributionResult:
    """Результат перераспределения задачи."""
    suggest_type: str = "new_deadline"  # "new_deadline" | "new_assignee"
    suggested_deadline: Optional[str] = None  # "YYYY-MM-DD HH:MM"
    suggested_assignee_username: Optional[str] = None
    suggested_assignee_nickname: Optional[str] = None
    suggested_assignee_user_id: Optional[int] = None
    reasoning: Optional[str] = None


def _build_workload_redistribution_messages(
    new_task_description: str,
    current_deadline: str,
    new_task_priority: str,
    current_assignee: str,
    task_author: str,
    current_assignee_tasks_json: str,
    all_members_tasks_json: str,
    severity: str,
    overload_reasoning: str,
) -> List[Dict[str, str]]:
    """Строит сообщения для LLM агента перераспределения."""
    now = datetime.now().astimezone()
    template = get_prompt("workload_redistribution.system")
    system = template.format(
        today_iso=now.date().isoformat(),
        time_iso=now.time().isoformat(timespec="seconds"),
        weekday_name=now.strftime("%A"),
        new_task_description=new_task_description,
        current_deadline=current_deadline or "не указан",
        new_task_priority=new_task_priority or "средний",
        current_assignee=current_assignee,
        task_author=task_author,
        current_assignee_tasks_json=current_assignee_tasks_json,
        all_members_tasks_json=all_members_tasks_json,
        severity=severity,
        overload_reasoning=overload_reasoning or "",
    )
    return [{"role": "system", "content": system}]


async def suggest_redistribution(
    new_task_description: str,
    current_deadline: str,
    new_task_priority: str,
    current_assignee: str,
    task_author: str,
    current_assignee_tasks_json: str,
    all_members_tasks_json: str,
    severity: str,
    overload_reasoning: str,
    retries: int = 1,
) -> WorkloadRedistributionResult:
    """Предлагает перераспределение задачи через LLM."""
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            messages = _build_workload_redistribution_messages(
                new_task_description,
                current_deadline,
                new_task_priority,
                current_assignee,
                task_author,
                current_assignee_tasks_json,
                all_members_tasks_json,
                severity,
                overload_reasoning,
            )
            result = await chat_with_metrics(messages, temperature=0.2, source="workload_redistribution")
            if not result or not result.get("content"):
                last_err = RuntimeError("empty workload_redistribution response")
                continue
            raw = result["content"].strip()
            if raw.startswith("```"):
                lines = raw.split("\n")
                if lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].strip() == "```":
                    lines = lines[:-1]
                raw = "\n".join(lines)
            data = json.loads(raw)
            uid = data.get("suggested_assignee_user_id")
            return WorkloadRedistributionResult(
                suggest_type=data.get("suggest_type", "new_deadline"),
                suggested_deadline=data.get("suggested_deadline"),
                suggested_assignee_username=data.get("suggested_assignee_username"),
                suggested_assignee_nickname=data.get("suggested_assignee_nickname"),
                suggested_assignee_user_id=int(uid) if uid is not None else None,
                reasoning=data.get("reasoning"),
            )
        except Exception as e:
            last_err = e
            logger.warning("workload_redistribution: attempt %s failed: %s", attempt + 1, e)
    logger.warning("workload_redistribution: all attempts failed: %s", last_err)
    return WorkloadRedistributionResult()


# ====== Helper agent ======
HELPER_FEATURES_BRIEF = """Оперативная памятка по текущему функционалу: бот помогает извлекать и вести задачи из переписки в Telegram (DM и группы), работает через LangGraph-граф маршрутизации, понимает голосовые через Whisper."""


@dataclass
class HelperResult:
    """Результат helper-агента."""
    response: Optional[str] = None
    reasoning: Optional[str] = None
    # Метрики LLM-запроса
    openai_processing_ms: Optional[int] = None
    x_request_id: Optional[str] = None
    model: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


def _build_helper_messages(
    user_question: str,
    helper_context: Dict[str, Any],
    chat_history: Optional[List[Dict]] = None
) -> List[Dict[str, str]]:
    """Строит messages для helper LLM-вызова.
    
    Args:
        user_question: вопрос пользователя
        helper_context: контекст группы (members_count, onboarding_stage и т.д.)
        chat_history: история сообщений чата (опционально)
        
    Returns:
        Список сообщений для LLM в формате [{"role": "...", "content": "..."}]
    """
    now = datetime.now().astimezone()
    today_iso = now.date().isoformat()
    time_iso = now.time().isoformat(timespec="seconds")
    weekday_name = now.strftime("%A")
    
    # Форматируем контекст группы для промпта
    context_parts = []
    if helper_context:
        if "members_count" in helper_context:
            val = helper_context['members_count']
            context_parts.append(f"- Участников в группе: {val}")
        if "reacted_users_count" in helper_context:
            val = helper_context['reacted_users_count']
            context_parts.append(f"- Активных пользователей: {val}")
        if "active_users" in helper_context and helper_context['active_users']:
            users_list = []
            for user in helper_context['active_users']:
                username = user.get('username') or 'без username'
                nickname = user.get('nickname') or 'без имени'
                user_id = user.get('tg_user_id')
                if username != 'без username':
                    users_list.append(f"@{username} ({nickname}, ID: {user_id})")
                else:
                    users_list.append(f"{nickname} (ID: {user_id})")
            context_parts.append(f"- Активные пользователи: {', '.join(users_list)}")
        if "messages_count" in helper_context:
            val = helper_context['messages_count']
            context_parts.append(f"- Сообщений в чате: {val}")
        if "group_age_seconds" in helper_context:
            seconds = helper_context['group_age_seconds']
            days = seconds // 86400
            context_parts.append(f"- Бот в группе: {days} дней" if days > 0 else "- Бот недавно добавлен в группу")

    context_str = "\n".join(context_parts) if context_parts else "Контекст группы недоступен"

    # initiator_description удалён вместе с V2-онбордингом — оставляем плейсхолдер для совместимости
    # с шаблоном locale/ru/prompts.yaml ({initiator_description})
    initiator_desc = "(описание группы недоступно)"

    # Метрики онбординга для секции {main_metrics} в helper.system (locale/ru/prompts.yaml)
    main_metrics_json = ""
    try:
        mm = helper_context.get("main_metrics") if isinstance(helper_context, dict) else None
        if not isinstance(mm, dict):
            mm = None
        if mm is None:
            mm = {
                "count_of_people": 0,
                "count_of_known_users": 0,
                "count_of_active_users": 0,
                "count_of_users_in_pm": 0,
            }
        main_metrics_json = json.dumps(mm, ensure_ascii=False, default=str)
    except Exception:
        # Фолбэк: чтобы template.format не падал, даже если JSON не собрался
        main_metrics_json = json.dumps(
            {
                "count_of_people": 0,
                "count_of_known_users": 0,
                "count_of_active_users": 0,
                "count_of_users_in_pm": 0,
            },
            ensure_ascii=False,
            default=str,
        )
    
    # Получаем системный промпт
    template = get_prompt("helper.system")
    system = template.format(
        today_iso=today_iso,
        time_iso=time_iso,
        weekday_name=weekday_name,
        main_metrics=main_metrics_json,
        helper_context=context_str,
        iniziatior_description=initiator_desc,
    )
    
    messages = [
        {"role": "system", "content": system},
        {"role": "system", "content": HELPER_FEATURES_BRIEF},
    ]
    
    # Опционально добавляем историю чата (последние 5-10 сообщений для контекста)
    if chat_history:
        history_str = "Недавние сообщения в чате:\n"
        for msg in chat_history[-10:]:  # Берём только последние 10 сообщений
            # Правильные ключи: display_name или from_user для автора, message для текста
            author = msg.get("display_name") or msg.get("from_user") or "Пользователь"
            text = msg.get("message") or msg.get("text") or ""
            if text:  # Добавляем только если есть текст
                history_str += f"{author}: {text}\n"
        messages.append({"role": "user", "content": history_str})

    # Дополнительный контекст helper-а: traces из messages (pipeline/help), если они собраны.
    try:
        traces = helper_context.get("context_traces") if isinstance(helper_context, dict) else None
    except Exception:
        traces = None
    if traces:
        try:
            traces_json = json.dumps(traces, ensure_ascii=False, default=str)
        except Exception:
            traces_json = str(traces)
        # Защитимся от слишком больших логов/промптов
        max_chars = 20000
        if len(traces_json) > max_chars:
            traces_json = traces_json[:max_chars] + "\n…TRUNCATED…"
        messages.append(
            {
                "role": "user",
                "content": "Контекстные трассы (pipeline/help) из истории сообщений:\n" + traces_json,
            }
        )
    
    # Добавляем вопрос пользователя
    messages.append({"role": "user", "content": f"Вопрос пользователя: {user_question}"})
    return messages


async def generate_helper_response(
    user_question: str,
    helper_context: Dict[str, Any],
    chat_id: int,
    chat_history: Optional[List[Dict]] = None,
    retries: int = 2
) -> HelperResult:
    """Генерирует ответ helper-агента на вопрос пользователя.
    
    Args:
        user_question: вопрос пользователя
        helper_context: контекст группы/пользователя
        chat_id: ID чата для логирования
        chat_history: история сообщений чата
        retries: количество повторных попыток при ошибке
        
    Returns:
        HelperResult с ответом и метриками
    """
    last_err: Optional[Exception] = None
    llm_metrics: Dict[str, Any] = {}
    
    for attempt in range(retries + 1):
        try:
            # Строим messages и логируем их
            messages = _build_helper_messages(user_question, helper_context, chat_history)

            # Полный (необрезанный) payload, который уйдёт в LLM — чтобы видеть собираемый контекст целиком.
            # ВНИМАНИЕ: это может быть очень многословно и содержит весь контент сообщений.
            logger.info("🧾 [HELPER DEBUG] FULL messages payload that will be sent to LLM (UNTRIMMED):")
            for i, msg in enumerate(messages):
                role = msg.get("role", "unknown")
                content_full = msg.get("content") or ""
                logger.info("🧾 [HELPER DEBUG] Message[%s] role=%s full_content:\n%s", i, role, content_full)
            
            result = await chat_with_metrics(
                messages,
                temperature=0.3,  # Немного выше чем у валидаторов для более естественных ответов
            )
            
            raw = result.get("content", "")
            llm_metrics = {
                "openai_processing_ms": result.get("openai_processing_ms"),
                "x_request_id": result.get("x_request_id"),
                "model": result.get("model"),
                "prompt_tokens": result.get("prompt_tokens"),
                "completion_tokens": result.get("completion_tokens"),
            }
            
            if not raw:
                last_err = RuntimeError("empty helper response")
                continue

            safe_text = neutralize_telegram_usernames(raw.strip())
            
            return HelperResult(
                response=safe_text,
                openai_processing_ms=llm_metrics.get("openai_processing_ms"),
                x_request_id=llm_metrics.get("x_request_id"),
                model=llm_metrics.get("model"),
                prompt_tokens=llm_metrics.get("prompt_tokens"),
                completion_tokens=llm_metrics.get("completion_tokens"),
            )
            
        except Exception as e:
            last_err = e
            logger.warning(f"Helper attempt {attempt + 1} failed: {e}", exc_info=True)
    
    logger.warning(f"helper agent failed after {retries + 1} attempts: {last_err}")
    return HelperResult(
        response=None,
        openai_processing_ms=llm_metrics.get("openai_processing_ms"),
        x_request_id=llm_metrics.get("x_request_id"),
        model=llm_metrics.get("model"),
        prompt_tokens=llm_metrics.get("prompt_tokens"),
        completion_tokens=llm_metrics.get("completion_tokens"),
    )


# ====== Workload assessment (оценка загруженности исполнителя) ======


@dataclass
class WorkloadAssessmentResult:
    """Результат оценки загруженности."""
    is_overloaded: bool = False
    severity: str = "none"  # "none" | "moderate" | "critical"
    reasoning: Optional[str] = None


def _build_workload_assessment_messages(
    new_task_description: str,
    new_task_deadline: str,
    new_task_priority: str,
    assignee_display: str,
    assignee_tasks_json: str,
) -> List[Dict[str, str]]:
    """Строит сообщения для LLM агента оценки загруженности."""
    now = datetime.now().astimezone()
    template = get_prompt("workload_assessment.system")
    system = template.format(
        today_iso=now.date().isoformat(),
        time_iso=now.time().isoformat(timespec="seconds"),
        weekday_name=now.strftime("%A"),
        new_task_description=new_task_description,
        new_task_deadline=new_task_deadline or "не указан",
        new_task_priority=new_task_priority or "средний",
        assignee_display=assignee_display,
        assignee_tasks_json=assignee_tasks_json,
    )
    return [{"role": "system", "content": system}]


async def assess_workload(
    new_task_description: str,
    new_task_deadline: str,
    new_task_priority: str,
    assignee_display: str,
    assignee_tasks_json: str,
    retries: int = 1,
) -> WorkloadAssessmentResult:
    """Оценивает загруженность исполнителя через LLM."""
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            messages = _build_workload_assessment_messages(
                new_task_description, new_task_deadline, new_task_priority,
                assignee_display, assignee_tasks_json,
            )
            result = await chat_with_metrics(messages, temperature=0.2, source="workload_assessment")
            if not result or not result.get("content"):
                last_err = RuntimeError("empty workload_assessment response")
                continue
            raw = result["content"].strip()
            if raw.startswith("```"):
                lines = raw.split("\n")
                if lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].strip() == "```":
                    lines = lines[:-1]
                raw = "\n".join(lines)
            data = json.loads(raw)
            return WorkloadAssessmentResult(
                is_overloaded=bool(data.get("is_overloaded", False)),
                severity=data.get("severity", "none"),
                reasoning=data.get("reasoning"),
            )
        except Exception as e:
            last_err = e
            logger.warning("workload_assessment: attempt %s failed: %s", attempt + 1, e)
    logger.warning("workload_assessment: all attempts failed: %s", last_err)
    return WorkloadAssessmentResult()


# ====== Workload redistribution (предложение перераспределения) ======


@dataclass
class WorkloadRedistributionResult:
    """Результат перераспределения задачи."""
    suggest_type: str = "new_deadline"  # "new_deadline" | "new_assignee"
    suggested_deadline: Optional[str] = None  # "YYYY-MM-DD HH:MM"
    suggested_assignee_username: Optional[str] = None
    suggested_assignee_nickname: Optional[str] = None
    suggested_assignee_user_id: Optional[int] = None
    reasoning: Optional[str] = None


def _build_workload_redistribution_messages(
    new_task_description: str,
    current_deadline: str,
    new_task_priority: str,
    current_assignee: str,
    task_author: str,
    current_assignee_tasks_json: str,
    all_members_tasks_json: str,
    severity: str,
    overload_reasoning: str,
) -> List[Dict[str, str]]:
    """Строит сообщения для LLM агента перераспределения."""
    now = datetime.now().astimezone()
    template = get_prompt("workload_redistribution.system")
    system = template.format(
        today_iso=now.date().isoformat(),
        time_iso=now.time().isoformat(timespec="seconds"),
        weekday_name=now.strftime("%A"),
        new_task_description=new_task_description,
        current_deadline=current_deadline or "не указан",
        new_task_priority=new_task_priority or "средний",
        current_assignee=current_assignee,
        task_author=task_author,
        current_assignee_tasks_json=current_assignee_tasks_json,
        all_members_tasks_json=all_members_tasks_json,
        severity=severity,
        overload_reasoning=overload_reasoning or "",
    )
    return [{"role": "system", "content": system}]


async def suggest_redistribution(
    new_task_description: str,
    current_deadline: str,
    new_task_priority: str,
    current_assignee: str,
    task_author: str,
    current_assignee_tasks_json: str,
    all_members_tasks_json: str,
    severity: str,
    overload_reasoning: str,
    retries: int = 1,
) -> WorkloadRedistributionResult:
    """Предлагает перераспределение задачи через LLM."""
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            messages = _build_workload_redistribution_messages(
                new_task_description, current_deadline, new_task_priority,
                current_assignee, task_author,
                current_assignee_tasks_json, all_members_tasks_json,
                severity, overload_reasoning,
            )
            result = await chat_with_metrics(messages, temperature=0.2, source="workload_redistribution")
            if not result or not result.get("content"):
                last_err = RuntimeError("empty workload_redistribution response")
                continue
            raw = result["content"].strip()
            if raw.startswith("```"):
                lines = raw.split("\n")
                if lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].strip() == "```":
                    lines = lines[:-1]
                raw = "\n".join(lines)
            data = json.loads(raw)
            uid = data.get("suggested_assignee_user_id")
            return WorkloadRedistributionResult(
                suggest_type=data.get("suggest_type", "new_deadline"),
                suggested_deadline=data.get("suggested_deadline"),
                suggested_assignee_username=data.get("suggested_assignee_username"),
                suggested_assignee_nickname=data.get("suggested_assignee_nickname"),
                suggested_assignee_user_id=int(uid) if uid is not None else None,
                reasoning=data.get("reasoning"),
            )
        except Exception as e:
            last_err = e
            logger.warning("workload_redistribution: attempt %s failed: %s", attempt + 1, e)
    logger.warning("workload_redistribution: all attempts failed: %s", last_err)
    return WorkloadRedistributionResult()
