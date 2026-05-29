"""FSM states для флоу исполнителя."""

from aiogram.fsm.state import State, StatesGroup


class ExecutorFlowStates(StatesGroup):
    """Состояния FSM для флоу исполнителя.
    
    Данные в FSM:
        task_id: int - ID задачи
        flow_type: str - тип флоу: "submit" | "reschedule" | "cancel"
        executor_user_id: int - ID исполнителя
        selected_deadline: Optional[datetime] - выбранный дедлайн для reschedule
        selected_chat_id: Optional[int] - ID выбранного чата
        prompt_message_id: int - ID сообщения с промптом
        filter: str - фильтр списка задач
        sort_dir: str - направление сортировки
        page: int - страница списка
        original_task_text: str - исходный текст задачи (для rework)
        current_deadline: Optional[datetime] - текущий дедлайн задачи (для custom deadline)
        user_id: int - ID пользователя (для custom deadline автора)
    """
    waiting_comment = State()
    waiting_rework_changes = State()
    waiting_custom_deadline = State()

