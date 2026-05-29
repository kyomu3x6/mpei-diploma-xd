"""Обработчики уточнений задач."""

from aiogram import Router, F
from aiogram.types import CallbackQuery

from bot.keyboards.callback_data import ActionCallback, ConfirmCallback
from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.services.runtime import registry
from bot.services.infra.locale_loader import get_text

from .helpers import _set_task_status

router = Router(name="clarify")


@router.callback_query(ConfirmCallback.filter(F.action == "clarify_prev"))
async def handle_clarify_prev_confirm(
    callback: CallbackQuery, callback_data: ConfirmCallback
):
    """Обработчик подтверждения уточнения задачи."""
    key = (
        (callback.message.chat.id, callback.from_user.id)
        if (callback.message and callback.from_user)
        else None
    )
    if not key:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return

    # Enforce that only the intended user can press the buttons
    try:
        target_user_id = (
            int(callback_data.data) if callback_data.data is not None else None
        )
    except ValueError:
        target_user_id = None
    if target_user_id is None or target_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return

    candidate = registry.CLARIFY_CANDIDATES.get(key)
    pending = registry.PENDING.get(key)

    try:
        await safe_call(callback.message.edit_reply_markup, reply_markup=None)
    except Exception:
        pass

    if not pending:
        registry.CLARIFY_CANDIDATES.pop(key, None)
        # Delete the prompt message if it still exists
        try:
            await safe_call(callback.message.delete)
        except Exception:
            pass
        await safe_call(callback.answer, get_text("callbacks.clarification_none_pending"))
        return

    if callback_data.confirmed:
        if not candidate:
            await safe_call(callback.answer, get_text("callbacks.clarification_no_text"), show_alert=True)
            return
        if getattr(registry, "REQUEST_QUEUE", None):
            payload = {
                "type": "clarification",
                "user_id": key[1],
                "chat_id": key[0],
                "message_id": candidate.message_id,
                "text": candidate.text,
                "date": None,
            }
            logger.info(f"callback уточнение {candidate.text}")
            try:
                await registry.REQUEST_QUEUE.put(payload)
            except Exception as e:
                await safe_call(
                    callback.message.answer,
                    get_text("callbacks.queue_problem_generic"),
                )
                logger.error(f"Failed to enqueue clarification: {e}")
        else:
            await safe_call(callback.message.answer, get_text("callbacks.queue_not_initialized"))
        registry.CLARIFY_CANDIDATES.pop(key, None)
        # Delete the prompt message after handling
        try:
            await safe_call(callback.message.delete)
        except Exception:
            pass
        await safe_call(callback.answer)
    else:
        registry.CLARIFY_CANDIDATES.pop(key, None)
        await safe_call(callback.message.answer, get_text("callbacks.clarification_first_prev"))
        # Delete the prompt message after handling
        try:
            await safe_call(callback.message.delete)
        except Exception:
            pass
        await safe_call(callback.answer)


@router.callback_query(ActionCallback.filter(F.action == "clarify_prev_ignore"))
async def handle_clarify_prev_ignore(
    callback: CallbackQuery, callback_data: ActionCallback
):
    """Обработчик отмены уточнения задачи."""
    key = (
        (callback.message.chat.id, callback.from_user.id)
        if (callback.message and callback.from_user)
        else None
    )
    if not key:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return

    # Enforce that only the intended user can press the button
    try:
        target_user_id = (
            int(callback_data.value) if callback_data.value is not None else None
        )
    except ValueError:
        target_user_id = None
    if target_user_id is None or target_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return

    pending = registry.PENDING.get(key)

    try:
        await safe_call(callback.message.edit_reply_markup, reply_markup=None)
    except Exception:
        pass

    if not pending:
        registry.CLARIFY_CANDIDATES.pop(key, None)
        # Delete the prompt message if it still exists
        try:
            await safe_call(callback.message.delete)
        except Exception:
            pass
        await safe_call(callback.answer, get_text("callbacks.no_active_clarification"))
        return

    # 1) Переводим задачу в статус 'ignored'
    try:
        await _set_task_status(pending.task_id, "ignored")
    except Exception as e:
        logger.error(f"Failed to set ignored status for task_id={pending.task_id}: {e}")
        await safe_call(
            callback.answer,
            get_text("callbacks.cant_update_status"),
            show_alert=True,
        )
        return

    # 2) Очищаем блокировки и кандидаты
    registry.PENDING.pop(key, None)
    registry.CLARIFY_CANDIDATES.pop(key, None)

    # 3) Сообщаем пользователю
    await safe_call(callback.message.answer, get_text("tasks.task_cancelled_plain"))
    # 4) Удаляем исходное сообщение с кнопками
    try:
        await safe_call(callback.message.delete)
    except Exception:
        pass
    await safe_call(callback.answer)


@router.callback_query(ActionCallback.filter(F.action == "clarify_prev_to_new_message"))
async def handle_clarify_prev_to_new_message(
    callback: CallbackQuery, callback_data: ActionCallback
):
    """Обработчик перевода уточнения в новое сообщение."""
    key = (
        (callback.message.chat.id, callback.from_user.id)
        if (callback.message and callback.from_user)
        else None
    )
    if not key:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return

    # Enforce that only the intended user can press the button
    try:
        target_user_id = (
            int(callback_data.value) if callback_data.value is not None else None
        )
    except ValueError:
        target_user_id = None
    if target_user_id is None or target_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return

    candidate = registry.CLARIFY_CANDIDATES.get(key)
    pending = registry.PENDING.get(key)

    try:
        await safe_call(callback.message.edit_reply_markup, reply_markup=None)
    except Exception:
        pass

    if not candidate:
        registry.CLARIFY_CANDIDATES.pop(key, None)
        await safe_call(callback.answer, get_text("callbacks.clarification_no_text"), show_alert=True)
        return

    # Если была pending-задача — переводим в ignored
    if pending:
        try:
            await _set_task_status(pending.task_id, "ignored")
        except Exception as e:
            logger.error(f"Failed to set ignored status for task_id={pending.task_id}: {e}")
            await safe_call(
                callback.answer,
                get_text("callbacks.cant_update_status"),
                show_alert=True,
            )
            return

    # Кладём исходный кандидат в очередь как новое сообщение
    if getattr(registry, "REQUEST_QUEUE", None):
        payload = {
            "type": "message",
            "user_id": key[1],
            "chat_id": key[0],
            "message_id": candidate.message_id,
            "text": candidate.text,
            "date": None,
        }
        try:
            await registry.REQUEST_QUEUE.put(payload)
        except Exception as e:
            await safe_call(
                callback.message.answer,
                get_text("callbacks.queue_problem_generic"),
            )
            logger.error(f"Failed to enqueue new message from clarify: {e}")
    else:
        await safe_call(
            callback.message.answer,
            get_text("callbacks.queue_not_initialized"),
        )

    # Очистка состояний и UI
    registry.PENDING.pop(key, None)
    registry.CLARIFY_CANDIDATES.pop(key, None)

    try:
        await safe_call(callback.message.delete)
    except Exception:
        pass

    await safe_call(callback.message.answer, get_text("callbacks.clarification_to_new_message_ok"))
    await safe_call(callback.answer)

