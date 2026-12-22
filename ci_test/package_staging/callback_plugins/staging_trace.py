"""Record task boundaries for the concurrent staging regression test."""

import os
from pathlib import Path
import time

from ansible.plugins.callback import CallbackBase


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "aggregate"
    CALLBACK_NAME = "staging_trace"

    def record(self, name):
        Path(os.environ["UAMS_TEST_TRACE_DIR"], name).write_text(
            str(time.monotonic_ns())
        )

    def v2_runner_on_ok(self, result):
        if result._task.get_name().endswith("Download installation package"):
            self.record("download_complete")

    def v2_playbook_on_task_start(self, task, is_conditional):
        if (
            task.get_name().endswith(os.environ["UAMS_TEST_INSTALL_TASK"])
            and not Path(os.environ["UAMS_TEST_TRACE_DIR"], "install_started").exists()
        ):
            self.record("install_started")
