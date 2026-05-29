"""Сборка графа LLM-роутера."""

from importlib.metadata import PackageNotFoundError, version

from langgraph.graph import StateGraph, START, END
from bot.utils.logger import logger

from .state import RouterState, INLINE_CHOICE_CONFIRM, INLINE_CHOICE_CHANGE, INLINE_CHOICE_DELETE, INLINE_CHOICE_IGNORE, INLINE_CHOICE_MANUAL
from .nodes import (
    # Decision nodes
    _node_decide_changing,
    _node_decide_reply,
    _node_decide_action,
    _node_decide_pending,
    # Validation nodes
    _node_validate_task_creation,
    _node_validate_task_clarification,
    _node_validate_task_change,
    _node_validate_task_change_clarification,
    _node_validate_task_changing,
    _node_validate_task_complete,
    _node_validate_task_accept,
    # Task operations nodes
    _node_fetch_changing_task,
    _node_create_active_task,
    _node_create_pending_task,
    _node_create_pending_task_change,
    _node_update_active_from_clarification,
    _node_update_pending_from_clarification,
    _node_update_changing_from_clarification,
    _node_update_pending_from_change_clarification,
    _node_update_active_from_changing,
    _node_offer_complete_task,
    _node_clarify_complete_task,
    _node_accept_task,
    # Handler nodes
    _node_handle_list_tasks,
    _node_handle_list_others_tasks,
    _node_handle_list_mytasks,
    _node_handle_helper,
    # Inline choice nodes
    _node_offer_inline_choice,
    _node_choice_change_placeholder,
    _node_choice_delete_placeholder,
    _node_route_task_to_group,
    _node_offer_task_change_confirmation,
    _node_suggest_deadline,
    # Workload defender nodes
    _node_assess_workload,
    _node_suggest_redistribution,
    # Other nodes
    _node_hard_handler,
    _node_context_collector,
    _node_collect_user_tasks,
    _node_collect_group_stats,
    _node_clarification_gate,
    _node_clarification_cleanup,
    _node_changing_gate,
    _node_changing_cleanup,
    _node_keep_changing,
    _node_cancel_pending,
    _node_collect_helper_context,
)


_GRAPH_BUILD_DIAG_LOGGED = False


def _safe_pkg_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "not-installed"
    except Exception:
        return "unknown"


def build_llm_router_graph():
    """Создаёт и компилирует LangGraph для маршрутизации групповых сообщений."""
    global _GRAPH_BUILD_DIAG_LOGGED
    if not _GRAPH_BUILD_DIAG_LOGGED:
        logger.info(
            "LLM router graph diagnostics | file=%s | langgraph=%s | graph_signature=v2026-02-24-context-collectors",
            __file__,
            _safe_pkg_version("langgraph"),
        )
        _GRAPH_BUILD_DIAG_LOGGED = True

    graph = StateGraph(RouterState)

    # Узлы
    graph.add_node("decide_changing", _node_decide_changing)
    graph.add_node("decide_reply", _node_decide_reply)
    graph.add_node("hard_handler", _node_hard_handler)
    graph.add_node("decide_action", _node_decide_action)
    graph.add_node("clarification_gate", _node_clarification_gate)
    graph.add_node("clarification_cleanup", _node_clarification_cleanup)
    graph.add_node("clarification_cleanup_active", _node_clarification_cleanup)
    graph.add_node("clarification_cleanup_changing", _node_clarification_cleanup)
    graph.add_node("changing_gate", _node_changing_gate)
    graph.add_node("changing_cleanup", _node_changing_cleanup)
    graph.add_node("handle_list_tasks", _node_handle_list_tasks)
    graph.add_node("handle_list_others_tasks", _node_handle_list_others_tasks)
    graph.add_node("handle_list_mytasks", _node_handle_list_mytasks)
    graph.add_node("collect_helper_context", _node_collect_helper_context)
    graph.add_node("handle_helper", _node_handle_helper)
    graph.add_node("offer_inline_choice", _node_offer_inline_choice)
    graph.add_node("choice_change", _node_choice_change_placeholder)
    graph.add_node("choice_delete", _node_choice_delete_placeholder)
    graph.add_node("route_task_to_group", _node_route_task_to_group)
    # suggest_deadline временно отключён — не регистрируем, чтобы LangGraph не ругался на unreachable node
    # graph.add_node("suggest_deadline", _node_suggest_deadline)
    graph.add_node("assess_workload", _node_assess_workload)
    graph.add_node("suggest_redistribution", _node_suggest_redistribution)
    graph.add_node("decide_pending1", _node_decide_pending)
    graph.add_node("decide_pending2", _node_decide_pending)
    graph.add_node("context_collector0", _node_context_collector)
    graph.add_node("context_collector4", _node_context_collector)
    graph.add_node("collect_user_tasks", _node_collect_user_tasks)
    graph.add_node("collect_group_stats", _node_collect_group_stats)
    graph.add_node("task_creation", _node_validate_task_creation)
    graph.add_node("task_clarification", _node_validate_task_clarification)
    graph.add_node("validate_task_change", _node_validate_task_change)
    graph.add_node("task_change_clarification", _node_validate_task_change_clarification)
    graph.add_node("task_changing", _node_validate_task_changing)
    graph.add_node("validate_task_complete", _node_validate_task_complete)
    graph.add_node("validate_task_accept", _node_validate_task_accept)
    graph.add_node("fetch_changing_task", _node_fetch_changing_task)
    graph.add_node("create_active_task", _node_create_active_task)
    graph.add_node("create_pending_task", _node_create_pending_task)
    graph.add_node("create_pending_task_change", _node_create_pending_task_change)
    graph.add_node("update_active_from_clarification", _node_update_active_from_clarification)
    graph.add_node("update_changing_from_clarification", _node_update_changing_from_clarification)
    graph.add_node("update_pending_from_change_clarification", _node_update_pending_from_change_clarification)
    graph.add_node("update_pending_from_clarification", _node_update_pending_from_clarification)
    graph.add_node("offer_complete_task", _node_offer_complete_task)
    graph.add_node("clarify_complete_task", _node_clarify_complete_task)
    graph.add_node("accept_task", _node_accept_task)
    graph.add_node("keep_changing", _node_keep_changing)
    graph.add_node("offer_task_change_confirmation", _node_offer_task_change_confirmation)
    graph.add_node("update_active_from_changing", _node_update_active_from_changing)
    graph.add_node("cancel_pending", _node_cancel_pending)


    # Рёбра
    graph.add_edge(START, "decide_changing")
    
    def _route_by_changing(state: RouterState) -> str:
        changing = state.get("changing_state") or "none"
        if changing not in {"changing", "none"}:
            return "none"
        return changing

    graph.add_conditional_edges(
        "decide_changing",
        _route_by_changing,
        {
            "changing": "changing_gate",
            "none": "decide_reply"
        }
    )

    def _route_by_changing_gate(state: RouterState) -> str:
        acquired = bool(state.get("changing_token_acquired"))
        return "go" if acquired else "stop"

    graph.add_conditional_edges(
        "changing_gate",
        _route_by_changing_gate,
        {
            "go": "fetch_changing_task",
            "stop": END,
        },
    )

    graph.add_edge("decide_reply", "hard_handler")

    def _route_by_hard_handler(state: RouterState) -> str:
        hard_handling = state.get("hard_handler_state") or "none"
        if hard_handling not in {"true", "false"}:
            return "false"
        return hard_handling

    graph.add_conditional_edges(
        "hard_handler",
        _route_by_hard_handler,
        {
            "true": "context_collector4",
            "false": "context_collector0"
        }
    )

    graph.add_edge("context_collector0", "collect_group_stats")
    graph.add_edge("collect_group_stats", "collect_user_tasks")
    
    # Проверяем, является ли сообщение ответом на clarification для complete_task
    def _route_by_complete_clarification_reply(state: RouterState) -> str:
        is_complete_clarification = state.get("complete_clarification_reply")
        return "complete_task" if is_complete_clarification else "normal"
    
    graph.add_conditional_edges(
        "collect_user_tasks",
        _route_by_complete_clarification_reply,
        {
            "complete_task": "validate_task_complete",
            "normal": "decide_action",
        },
    )
    
    graph.add_edge("context_collector4", "decide_pending1")

    def _route_by_action(state: RouterState) -> str:
        action = state.get("action") or "ignore"
        if action not in {"create_task", "clarification_task", "change_task", "complete_task", "accept_task", "list_tasks", "list_others_tasks", "list_mytasks", "help", "cancel_task", "ignore"}:
            return "ignore"
        return action
    

    graph.add_conditional_edges(
        "decide_action",
        _route_by_action,
        {
            "create_task": "decide_pending1",
            "clarification_task": "clarification_gate",
            "change_task": "validate_task_change",
            "complete_task": "validate_task_complete",
            "accept_task": "validate_task_accept",
            "list_mytasks": "handle_list_mytasks",
            "list_others_tasks" : "handle_list_others_tasks",
            "list_tasks": "handle_list_tasks",
            "help": "collect_helper_context",
            "cancel_task": "cancel_pending",
            "ignore": END,
        },
    )

    def _route_by_clarification_gate(state: RouterState) -> str:
        acquired = bool(state.get("clar_token_acquired"))
        return "go" if acquired else "stop"

    graph.add_conditional_edges(
        "clarification_gate",
        _route_by_clarification_gate,
        {
            "go": "decide_pending2",
            "stop": END,
        },
    )

    def _route_by_pending_state(state: RouterState) -> str:
        pending_state = state.get("pending_state") or "none"
        return pending_state

    graph.add_conditional_edges(
        "decide_pending1",
        _route_by_pending_state,
        {
            "pending_clarification_or_empty": "task_clarification",
            "pending_simple": "task_creation",
            "changing_simple": END,
            "not_pending_or_changing": "task_creation",
            "none": END,
        },
    )

    def _route_by_pending_state_for_change(state: RouterState) -> str:
        """Определяет, является ли pending-задача задачей для уточнения изменения."""
        pending_task = state.get("pending_task") or {}
        task_text = (pending_task.get("task") or "").strip()
        trace = pending_task.get("trace") or {}
        target_task_id = trace.get("target_task_id")
        
        # Если это задача для уточнения изменения (task_change_is_being_clarified) и есть target_task_id
        if task_text == "task_change_is_being_clarified" and target_task_id:
            return "change_clarification"
        
        # Иначе используем стандартную логику
        pending_state = state.get("pending_state") or "none"
        return pending_state

    graph.add_conditional_edges(
        "decide_pending2",
        _route_by_pending_state_for_change,
        {
            "change_clarification": "task_change_clarification",
            "pending_clarification_or_empty": "task_clarification",
            "pending_simple": "task_clarification",
            "changing_simple": END,
            "not_pending_or_changing": "clarification_cleanup",
            "none": "clarification_cleanup",
        },
    )
    
    graph.add_edge("fetch_changing_task", "task_changing")

    def _route_by_llm_responce(state: RouterState) -> str:
        # Проверяем, была ли валидация отменена пользователем
        if state.get("validation_cancelled"):
            return "none"
        
        vr = state.get("validation_result") or {}
        try:
            is_sufficient = str(vr.get("is_sufficient")).lower()
        except Exception:
            is_sufficient = "none"
        if is_sufficient == "none":
            return "none"
        elif is_sufficient == "true":
            return "true"
        elif is_sufficient == "false":
            missing = vr.get("missing_fields") or []
            count = len(missing) if isinstance(missing, list) else 0
            return "trash" if count > 2 else "false"
        else:
            return "none"

    graph.add_conditional_edges(
        "task_creation",
        _route_by_llm_responce,
        {
            "true": "create_active_task",
            "false": "create_pending_task",
            "trash": END,
            "none": END,
        },
    )

    def _route_by_clarification_responce(state: RouterState) -> str:
        # Проверяем, была ли валидация отменена пользователем
        if state.get("validation_cancelled"):
            return "none"
        
        vr = state.get("clarification_result") or {}
        try:
            is_sufficient = str(vr.get("is_sufficient")).lower()
        except Exception:
            is_sufficient = "none"
        if is_sufficient == "none":
            return "none"
        elif is_sufficient == "true":
            return "true"
        elif is_sufficient == "false":
            missing = vr.get("missing_fields") or []
            count = len(missing) if isinstance(missing, list) else 0
            return "trash" if count > 2 else "false"
        else:
            return "none"

    graph.add_conditional_edges(
        "task_clarification",
        _route_by_clarification_responce,
        {
            "true": "update_active_from_clarification",
            "false": "update_pending_from_clarification",
            "trash": "clarification_cleanup",
            "none": "clarification_cleanup",
        },
    )

    def _route_by_change_clarification_responce(state: RouterState) -> str:
        # Проверяем, была ли валидация отменена пользователем
        if state.get("validation_cancelled"):
            return "none"
        
        vr = state.get("change_clarification_result") or {}
        try:
            is_sufficient = str(vr.get("is_sufficient")).lower()
        except Exception:
            is_sufficient = "none"
        if is_sufficient == "none":
            return "none"
        elif is_sufficient == "true":
            return "true"
        elif is_sufficient == "false":
            missing = vr.get("missing_fields") or []
            count = len(missing) if isinstance(missing, list) else 0
            return "trash" if count > 2 else "false"
        else:
            return "none"

    graph.add_conditional_edges(
        "task_change_clarification",
        _route_by_change_clarification_responce,
        {
            "true": "update_changing_from_clarification",
            "false": "update_pending_from_change_clarification",
            "trash": "clarification_cleanup",
            "none": "clarification_cleanup",
        },
    )

    def _route_by_changing_responce(state: RouterState) -> str:
        vr = state.get("changing_result") or {}
        try:
            is_sufficient = str(vr.get("is_sufficient")).lower()
        except Exception:
            is_sufficient = "none"
        if is_sufficient == "true":
            return "true"
        elif is_sufficient == "false":
            return "false"
        else:
            return "none"

    graph.add_conditional_edges(
        "task_changing",
        _route_by_changing_responce,
        {
            "true": "offer_task_change_confirmation",
            "false": "keep_changing",
            "none": "changing_cleanup",
        },
    )
    
    def _route_by_change_confirmation(state: RouterState) -> str:
        """Маршрутизация по результату подтверждения изменения задачи."""
        confirmation = state.get("change_confirmation") or INLINE_CHOICE_IGNORE
        if confirmation == INLINE_CHOICE_CONFIRM:
            return "confirm"
        else:
            return "cancel"
    
    graph.add_conditional_edges(
        "offer_task_change_confirmation",
        _route_by_change_confirmation,
        {
            "confirm": "update_active_from_changing",
            "cancel": "changing_cleanup",
        },
    )


    # Создание → кнопки подтверждения → (после подтверждения) workload → маршрутизация
    graph.add_edge("create_active_task", "offer_inline_choice")

    def _route_by_inline_choice(state: RouterState) -> str:
        value = state.get("inline_choice") or INLINE_CHOICE_IGNORE
        if value not in {INLINE_CHOICE_CONFIRM, INLINE_CHOICE_CHANGE, INLINE_CHOICE_DELETE, INLINE_CHOICE_IGNORE, INLINE_CHOICE_MANUAL}:
            return INLINE_CHOICE_IGNORE
        if value == INLINE_CHOICE_MANUAL:
            return INLINE_CHOICE_CONFIRM
        return value

    graph.add_conditional_edges(
        "offer_inline_choice",
        _route_by_inline_choice,
        {
            INLINE_CHOICE_CONFIRM: "assess_workload",
            INLINE_CHOICE_CHANGE: "choice_change",
            INLINE_CHOICE_DELETE: "choice_delete",
            INLINE_CHOICE_IGNORE: "assess_workload",
        },
    )

    # Workload defender: после подтверждения задачи оцениваем загрузку исполнителя
    def _route_by_workload(state: RouterState) -> str:
        wa = state.get("workload_assessment") or {}
        if wa.get("is_overloaded"):
            return "overloaded"
        return "ok"

    graph.add_conditional_edges(
        "assess_workload",
        _route_by_workload,
        {
            "overloaded": "suggest_redistribution",
            "ok": "route_task_to_group",
        },
    )
    graph.add_edge("suggest_redistribution", "route_task_to_group")

    graph.add_edge("create_pending_task", END)
    # Ветка уточнений завершает через cleanup
    graph.add_edge("update_active_from_clarification", "clarification_cleanup_active")
    graph.add_edge("update_pending_from_clarification", "clarification_cleanup")
    graph.add_edge("update_changing_from_clarification", "offer_task_change_confirmation")
    graph.add_edge("update_pending_from_change_clarification", "clarification_cleanup")
    graph.add_edge("update_active_from_changing", "clarification_cleanup_changing")
    graph.add_edge("keep_changing", "changing_cleanup")
    graph.add_edge("changing_cleanup", END)
    graph.add_edge("clarification_cleanup", END)
    # После уточнений тоже проходим через подтверждение → workload
    graph.add_edge("clarification_cleanup_active", "offer_inline_choice")
    graph.add_edge("clarification_cleanup_changing", "changing_cleanup")
    # Агент предложения дедлайна временно отключён
    # graph.add_edge("route_task_to_group", "suggest_deadline")
    # graph.add_edge("suggest_deadline", END)
    graph.add_edge("route_task_to_group", END)
    graph.add_edge("choice_change", END)
    graph.add_edge("choice_delete", END)
    graph.add_edge("handle_list_tasks", END)
    def _route_by_change_validation_responce(state: RouterState) -> str:
        # Проверяем, была ли валидация отменена пользователем
        if state.get("validation_cancelled"):
            return "none"
        
        vr = state.get("change_validation_result") or {}
        try:
            is_sufficient = str(vr.get("is_sufficient")).lower()
        except Exception:
            is_sufficient = "none"
        if is_sufficient == "none":
            return "none"
        elif is_sufficient == "true":
            # Если информации достаточно, переводим задачу в changing и идем к task_changing
            return "true"
        elif is_sufficient == "false":
            missing = vr.get("missing_fields") or []
            count = len(missing) if isinstance(missing, list) else 0
            return "trash" if count > 2 else "false"
        else:
            return "none"

    graph.add_conditional_edges(
        "validate_task_change",
        _route_by_change_validation_responce,
        {
            "true": "fetch_changing_task",
            "false": "create_pending_task_change",
            "trash": END,
            "none": END,
        },
    )
    graph.add_edge("create_pending_task_change", END)

    def _route_by_complete_validation_responce(state: RouterState) -> str:
        vr = state.get("complete_validation_result") or {}
        try:
            is_sufficient = str(vr.get("is_sufficient")).lower()
        except Exception:
            is_sufficient = "none"
        if is_sufficient == "none":
            return "none"
        elif is_sufficient == "true":
            return "true"
        elif is_sufficient == "false":
            missing = vr.get("missing_fields") or []
            count = len(missing) if isinstance(missing, list) else 0
            return "trash" if count > 2 else "false"
        else:
            return "none"

    graph.add_conditional_edges(
        "validate_task_complete",
        _route_by_complete_validation_responce,
        {
            "true": "offer_complete_task",
            "false": "clarify_complete_task",
            "trash": END,
            "none": END,
        },
    )
    graph.add_edge("offer_complete_task", END)
    graph.add_edge("clarify_complete_task", END)

    def _route_by_accept_validation_responce(state: RouterState) -> str:
        result = state.get("accept_validation_result") or {}
        is_sufficient = result.get("is_sufficient", False)
        if not is_sufficient:
            return "false"
        return "true"

    graph.add_conditional_edges(
        "validate_task_accept",
        _route_by_accept_validation_responce,
        {
            "true": "accept_task",
            "false": END,
        },
    )
    graph.add_edge("accept_task", END)

    graph.add_edge("handle_list_mytasks", END)
    graph.add_edge("handle_list_others_tasks", END)
    graph.add_edge("cancel_pending", END)
    graph.add_edge("collect_helper_context", "handle_helper")
    graph.add_edge("handle_helper", END)

    return graph.compile()

