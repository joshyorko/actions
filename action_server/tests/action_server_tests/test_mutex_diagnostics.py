import logging
import os
import sys
from importlib import import_module

import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file lock diagnostics")
@pytest.mark.parametrize(
    "module",
    [
        "actions.server._common.system_mutex",
        "actions.server._robo_utils.system_mutex",
        "devutils._system_mutex_in_tests",
    ],
)
def test_contention_reports_complete_owner_pid(tmp_path, caplog, module):
    mutex = import_module(module).SystemMutex
    owner = mutex("owned", base_dir=tmp_path)
    try:
        with caplog.at_level(logging.INFO):
            contender = mutex(
                "owned", base_dir=tmp_path, check_reentrant=False, log_info=True
            )
        assert not contender.get_mutex_aquired()
        assert f"Current pid holding lock: {os.getpid()}." in caplog.text
    finally:
        owner.release_mutex()
