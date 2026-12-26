"""CLI 会话入口（omni agent）的交互与断点复用测试（不联网）。"""
from __future__ import annotations

import io
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

from omni import cli, orchestrator


class _Stdin:
    def __init__(self, tty: bool):
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _args(requirement=None):
    return types.SimpleNamespace(
        requirement=requirement, dial="quick", budget=4000, dispatch="auto", pattern=None, agents=None
    )


def _res(status="done", task_id="t_agent1", question="", text="成品正文"):
    return orchestrator.RunResult(
        task_id=task_id,
        artifact_asset_id="a_" + "0" * 10 if status == "done" else None,
        final_score=8.0 if status == "done" else None,
        rounds=1,
        artifact_text=text if status == "done" else question,
        dial="quick",
        status=status,
        question=question,
        spent_tokens=120,
        budget_tokens=4000,
    )


class TestAgent(unittest.TestCase):
    def test_done_task_prints_result(self):
        buf = io.StringIO()
        with mock.patch.object(orchestrator, "run", return_value=_res()) as run, \
                mock.patch.object(sys, "stdin", _Stdin(False)), redirect_stdout(buf):
            code = cli.cmd_agent(_args("写一段说明"))
        self.assertEqual(code, 0)
        run.assert_called_once()
        self.assertIn("成品正文", buf.getvalue())
        self.assertIn("评分 8.00", buf.getvalue())

    def test_waiting_reply_resumes_in_place(self):
        buf = io.StringIO()
        waiting = _res(status="waiting", question="计划确认：先大纲后成文")
        done = _res(status="done", text="按计划成的正文")
        with mock.patch.object(orchestrator, "run", return_value=waiting), \
                mock.patch.object(orchestrator, "resume", return_value=done) as resume, \
                mock.patch.object(sys, "stdin", _Stdin(True)), \
                mock.patch("builtins.input", return_value="继续"), \
                redirect_stdout(buf):
            code = cli.cmd_agent(_args("写一份报告"))
        self.assertEqual(code, 0)
        resume.assert_called_once_with("t_agent1", "继续")
        out = buf.getvalue()
        self.assertIn("计划确认：先大纲后成文", out)
        self.assertIn("按计划成的正文", out)

    def test_waiting_non_tty_keeps_checkpoint(self):
        buf = io.StringIO()
        waiting = _res(status="waiting", question="需要确认方向")
        with mock.patch.object(orchestrator, "run", return_value=waiting), \
                mock.patch.object(sys, "stdin", _Stdin(False)), redirect_stdout(buf):
            code = cli.cmd_agent(_args("写一份报告"))
        self.assertEqual(code, 0)
        self.assertIn("任务保持等待：t_agent1", buf.getvalue())
        self.assertIn("resume t_agent1", buf.getvalue())

    def test_empty_requirement_non_tty(self):
        err = io.StringIO()
        with mock.patch.object(sys, "stdin", _Stdin(False)), mock.patch.object(sys, "stderr", err):
            code = cli.cmd_agent(_args(None))
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
