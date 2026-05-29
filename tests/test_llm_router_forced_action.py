import unittest
from unittest.mock import AsyncMock, patch

from bot.services.llm.router.nodes.decision import (
    _node_decide_action,
    _node_decide_changing,
    _node_decide_pending,
)


class LlmRouterForcedActionTests(unittest.IsolatedAsyncioTestCase):
    async def test_forced_create_task_skips_router_in_decide_action(self) -> None:
        state = {
            "forced_action": "create_task",
            "message": None,
        }

        with patch(
            "bot.services.llm.router.nodes.decision.llm_router_decide",
            new=AsyncMock(),
        ) as mocked_router:
            result = await _node_decide_action(state)

        mocked_router.assert_not_awaited()
        self.assertEqual(result.get("action"), "create_task")
        self.assertEqual(result.get("router_reasoning"), "forced_action:create_task")

    async def test_forced_create_task_skips_db_in_decide_pending(self) -> None:
        state = {
            "forced_action": "create_task",
            "message": None,
            "pending_task": {"task_id": 123},
        }

        with patch(
            "bot.services.llm.router.nodes.decision.get_session",
            side_effect=AssertionError("get_session should not be called for forced_action"),
        ):
            result = await _node_decide_pending(state)

        self.assertEqual(result.get("pending_state"), "not_pending_or_changing")
        self.assertIsNone(result.get("pending_task"))

    async def test_forced_create_task_skips_db_in_decide_changing(self) -> None:
        state = {
            "forced_action": "create_task",
            "message": None,
        }

        with patch(
            "bot.services.llm.router.nodes.decision.get_session",
            side_effect=AssertionError("get_session should not be called for forced_action"),
        ):
            result = await _node_decide_changing(state)

        self.assertEqual(result.get("changing_state"), "none")


if __name__ == "__main__":
    unittest.main()
