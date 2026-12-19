import io
import logging
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from robocorp import log

from actions.robot_utils import ProgressTracker, Redactor, RobotLog, mask_id, runtime_logging


class HelperTests(unittest.TestCase):
    def test_masking_is_explicit_and_short_ids_stay_hidden(self):
        self.assertEqual(mask_id("20000555", visible=3), "*****555")
        self.assertEqual(mask_id("123", visible=3), "[REDACTED]")
        self.assertEqual(mask_id("123", visible=0), "[REDACTED]")
        with self.assertRaises(ValueError):
            mask_id("123", visible=-1)

    def test_redaction_recurses_without_mutating_input(self):
        data = {
            "users": [{"aPi-Key": "one", "note": "ask a@example.org", "job_id": 345}],
            "password": "two",
            "valid": False,
        }
        policy = Redactor(keys=["jobId"], literals=["ask"])
        cleaned = policy.payload(data)
        self.assertEqual(
            cleaned,
            {
                "users": [
                    {
                        "aPi-Key": "[REDACTED]",
                        "note": "[REDACTED] [REDACTED]",
                        "job_id": "[REDACTED]",
                    }
                ],
                "password": "[REDACTED]",
                "valid": False,
            },
        )
        self.assertEqual(data["users"][0]["aPi-Key"], "one")
        self.assertNotIn("ask", repr(policy))

    def test_text_and_custom_redaction(self):
        policy = Redactor(patterns=[r"CASE-\d+"], literals=["abcdef", "abc"])
        for value in [
            "123-45-6789",
            "person@example.org",
            "(202) 555-0101",
            "CASE-48",
            "abcdef",
            "DOB 2000-01-02",
            "MRN: ABC2391",
        ]:
            self.assertEqual(policy.text(value), "[REDACTED]")
        self.assertEqual(policy.text("17/25"), "17/25")

    def test_format_then_redact_in_real_robocorp_output(self):
        chunks = []
        output = io.StringIO()
        logger = RobotLog(Redactor(literals=["hidden-value"]))
        with log.add_in_memory_log_output(chunks.append), redirect_stdout(output):
            with runtime_logging():
                logger.info("row %d %s", 8, "hidden-value")
                logger.warning("Review %s", "hidden-value")
        self.assertEqual(output.getvalue().count("row 8 [REDACTED]"), 1)
        self.assertIn("row 8 [REDACTED]", "".join(chunks))
        self.assertNotIn("hidden-value", "".join(chunks) + output.getvalue())

    def test_screenshots_are_opt_in_and_labels_are_escaped(self):
        capture = Mock(return_value=b"\x89PNG\r\n\x1a\nexample")
        with patch.object(log, "html") as html:
            self.assertFalse(RobotLog().screenshot(capture))
            capture.assert_not_called()
            html.assert_not_called()
            reporter = RobotLog(screenshots=True)
            self.assertTrue(reporter.screenshot(capture, title='<b>"user@example.org"</b>'))
            image = html.call_args.args[0]
            self.assertIn("data:image/png;base64,", image)
            self.assertNotIn("<b>", image)
            self.assertNotIn("user@example.org", image)
            reporter.html("<script>hello</script>", level="WARN")
            self.assertIn("&lt;script&gt;", html.call_args.args[0])
            with self.assertRaises(ValueError):
                reporter.screenshot(b"<svg>")
            with self.assertRaises(ValueError):
                reporter.screenshot(b"\xff\xd8\xff" + b"x" * (2**21))
            with TemporaryDirectory() as tmp:
                path = Path(tmp) / "photo.jpg"
                path.write_bytes(b"\xff\xd8\xffexample")
                reporter.screenshot(path)
                self.assertIn("image/jpeg", html.call_args.args[0])

    def test_progress_skips_repeats_stale_updates_and_empty_runs(self):
        emit = Mock()
        progress = ProgressTracker("Fetch", 100, interval_percent=25, emit=emit)
        for current in (1, 1, 4, 25, 20, 70, 100, 101):
            progress.update(current)
        self.assertEqual(emit.call_count, 4)
        self.assertIn("100%", emit.call_args.args[0])
        self.assertIn("100/100", emit.call_args.args[0])
        ProgressTracker("Empty", 0, emit=emit).update(1)
        self.assertEqual(emit.call_count, 4)
        with self.assertRaises(ValueError):
            ProgressTracker("Invalid", 5, interval_percent=0)

    def test_runtime_restores_output_and_only_filters_the_selected_handler(self):
        output, other = io.StringIO(), io.StringIO()
        handler, second = logging.StreamHandler(output), logging.StreamHandler(other)
        source = logging.Logger("isolated")
        source.addHandler(handler)
        source.addHandler(second)
        root = logging.getLogger()
        original, handlers = log.info, root.handlers[:]
        with log.setup_log(output_log_level="none"), redirect_stdout(output):
            with (
                self.assertRaises(RuntimeError),
                runtime_logging(handler=handler, quiet_prefixes=("noisy",)),
            ):
                source.info("noisy %s", "event")
                log.info("once")
                raise RuntimeError
            source.info("noisy after")
            log.info("invisible")
        self.assertEqual(output.getvalue().splitlines(), ["once", "noisy after"])
        self.assertIn("noisy event", other.getvalue())
        self.assertIs(log.info, original)
        self.assertEqual(root.handlers, handlers)
        self.assertEqual(handler.filters, [])

    def test_report_is_readable_after_failure_and_excludes_structured_secrets(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / "new-report"
            logger = RobotLog()
            with self.assertRaises(RuntimeError), runtime_logging(level="none", report_dir=target):
                logger.html("Preview <A>")
                logger.debug("payload %s", {"nested": [{"password": "never-output"}]})
                logger.error("Failed on %s", "person@example.org")
                raise RuntimeError("abort")
            records = list(log.iter_decoded_log_format_from_log_html(target / "log.html"))
            decoded = str(records)
            self.assertIn("Preview &lt;A&gt;", decoded)
            self.assertIn("Failed on [REDACTED]", decoded)
            self.assertNotIn("never-output", decoded)
            self.assertNotIn("person@example.org", decoded)

    def test_configuration_errors_and_unknown_objects(self):
        with self.assertRaises(TypeError):
            Redactor(keys="wrong")
        self.assertEqual(Redactor().payload([object()]), ["[REDACTED]"])
        for prefixes in [("quiet",), ("",)]:
            with self.assertRaises(ValueError), runtime_logging(quiet_prefixes=prefixes):
                self.fail("unexpected active context")
