import tempfile
import unittest
from pathlib import Path

from actions import workitems
from actions.robot_utils.work_items import require_payload, translate_errors
from actions.work_items import ApplicationException, BusinessException, EmptyQueue
from actions.work_items._fencing import ClaimRejected


class WorkItemTests(unittest.TestCase):
    def test_required_values(self):
        payload = {"index": 0, "required": False, "optional": 1}
        self.assertEqual(require_payload(payload, "index", "required"), payload)
        for bad in [None, 1, [], {}, {"index": "  "}, {"index": None, "other": "secret"}]:
            with self.assertRaises(BusinessException) as caught:
                require_payload(bad, "index")
            self.assertNotIn("secret", str(caught.exception))
            self.assertIn(caught.exception.code, ("INVALID_PAYLOAD", "MISSING_FIELDS"))

    def test_errors_are_mapped_explicitly_and_others_keep_their_type(self):
        for error in [BusinessException("old"), ApplicationException("old"), KeyError()]:
            with self.assertRaises(type(error)) as caught:
                with translate_errors(TimeoutError, code="REMOTE_TIMEOUT"):
                    raise error
            self.assertIs(caught.exception, error)
        with self.assertRaises(ApplicationException) as translated:
            with translate_errors(TimeoutError, code="REMOTE_TIMEOUT"):
                raise TimeoutError("sensitive detail")
        self.assertNotIn("sensitive detail", str(translated.exception))
        self.assertEqual(translated.exception.code, "REMOTE_TIMEOUT")

    def test_failure_survives_context_exit_and_next_item_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for adapter in [
                workitems.SQLiteAdapter(
                    db_path=str(root / "queue.db"), files_dir=str(root / "files")
                ),
                workitems.FileAdapter(input_path=str(root / "in"), output_path=str(root / "out")),
            ]:
                workitems.init(adapter)
                for row in ({}, {"index": 0}, {"index": 1}):
                    workitems.seed_input(payload=row)
                seen = {}
                for item in workitems.inputs:
                    with item:
                        try:
                            payload = require_payload(item.payload, "index")
                            with translate_errors(TimeoutError, code="TIMEOUT"):
                                if payload["index"] == 1:
                                    raise TimeoutError("private")
                        except (BusinessException, ApplicationException):
                            workitems.outputs.create(payload={"status": "FAIL"})
                            raise
                        workitems.outputs.create(payload={"status": "PASS"})
                    seen[item.payload.get("index")] = (item.state.value, item.exception)
                self.assertEqual(seen[0], ("COMPLETED", None))
                self.assertEqual(seen[None][0], "FAILED")
                self.assertEqual(seen[None][1]["type"], "BUSINESS")
                self.assertEqual(seen[1][1]["type"], "APPLICATION")
                self.assertEqual(seen[1][1]["code"], "TIMEOUT")
                self.assertNotIn("private", str(seen))
                self.assertEqual(len(workitems.outputs), 3)

    def test_translate_requires_an_explicit_mapping(self):
        with self.assertRaises(ValueError), translate_errors(code="MISSING"):
            self.fail("missing types")
        with self.assertRaises(BusinessException) as caught:
            with translate_errors(ValueError, code="BAD_DATE", business=True):
                raise ValueError("invalid input")
        self.assertEqual(caught.exception.code, "BAD_DATE")
        original = BusinessException("preserve")
        with self.assertRaises(BusinessException) as passed:
            with translate_errors(Exception, code="OTHER"):
                raise original
        self.assertIs(passed.exception, original)

    def test_broad_mappings_preserve_queue_signals(self):
        for kind in (EmptyQueue, ClaimRejected):
            for business in (False, True):
                with self.subTest(kind=kind, business=business):
                    signal = kind("queue signal")
                    with self.assertRaises(kind) as caught:
                        with translate_errors(Exception, code="OTHER", business=business):
                            raise signal
                    self.assertIs(caught.exception, signal)
