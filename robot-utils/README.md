# Actions Robot Utils

Add progress checkpoints and redacted log messages to a Python robot. The
base distribution uses the public Robocorp Log API. It needs no Action Server,
browser installation or queue. Use the optional `work-items` extra for input
validation and error translation.

## Try it from source

This is a source preview. From a [prepared Actions checkout](../CONTRIBUTING.md#rcc-developer-setup),
build the package and run its tests.

```sh
cd robot-utils
poetry install --extras work-items
poetry run pytest tests
poetry build
```

Install the resulting wheel in your robot environment. From the monorepo root
the local requirements are `./robot-utils/dist/actions_robot_utils-0.1.0-py3-none-any.whl`
for logging alone or `./robot-utils/dist/actions_robot_utils-0.1.0-py3-none-any.whl[work-items]`
for both. The wheel contributes only `actions.robot_utils` to the namespace.
No existing robot changes behavior until it imports and uses the helpers.

## One progress line per checkpoint

```python
from actions.robot_utils import ProgressTracker, Redactor, RobotLog, runtime_logging

logger = RobotLog(Redactor(keys=["customer_id"]))
rows = [{"customer_id": "sample", "page": n} for n in range(1, 101)]
with runtime_logging():
    progress = ProgressTracker("Import", len(rows), interval_percent=25, emit=logger.info)
    for n, row in enumerate(rows, 1):
        logger.debug("Input %s", row)
        progress.update(n)
    logger.html("Import complete")
```

Use the runner's existing output in a task. For a standalone script, pass
`report_dir=Path("output")` to open and close a separate HTML report.
The context temporarily directs Robocorp console output to stdout. These
settings are process-wide, so configure them once around synchronous work.
To reduce Python logging noise, pass an existing `handler` with
`quiet_prefixes=("Repeated diagnostic",)`. Only that handler gets the temporary
filter. The context does not replace root handlers or patch logger methods.

## Decide what can leave the robot

- Prefer counts, stable error codes and allowlisted fields. Pass structured
  data as an argument, e.g. `logger.info("Row %s", row)`. A preformatted string
  loses field names as structured keys. `Redactor.payload` copies nested JSON
  for logging. Keep the original for processing.
- Supply additional `keys`, exact `literals` or trusted regex `patterns` to
  `Redactor`. Key matches ignore case, spaces, hyphens and underscores.
  `mask_id(value)` hides the whole identifier by default. Set `visible=4` only
  if a suffix is appropriate.
- Filtering is best effort and limited to messages passed through this logger.
  Automatic traces, exception chains, raw log calls, file attachments and other
  handlers have their own policies. Use native `robocorp.log.suppress_variables()`
  around sensitive operations and review artifacts before sharing.
- Screenshots are off by default. Use `RobotLog(screenshots=True).screenshot(capture)`
  with a zero-argument callback returning approved image bytes. You can also pass
  bytes or a path. Only PNG and JPEG signatures up to 2 MiB are accepted.
  The helper escapes the caption. It cannot redact pixels or image metadata.
  Configure any automatic browser captures separately.

## Keep work item state and reporter outputs consistent

```python
from actions import workitems
from actions.work_items import ApplicationException, BusinessException
from actions.robot_utils.work_items import require_payload, translate_errors


def consume(fetch):
    for item in workitems.inputs:
        with item:
            try:
                data = require_payload(item.payload, "record_id")
                with translate_errors(TimeoutError, code="FETCH_TIMEOUT"):
                    fetch(data["record_id"])
            except (BusinessException, ApplicationException) as error:
                workitems.outputs.create(payload={"status": "FAIL", "code": error.code})
                raise
            workitems.outputs.create(payload={"status": "PASS"})
```

The bare `raise` lets the SDK record the failure and advance the loop. A
`continue` inside the handler would complete an unreleased input even with
a failure output. Use `require_payload` for object payloads only. It rejects
missing, null and blank fields while preserving zero, false and extra fields.

Translate only exception types you understand. Supply a static `code` and an
optional safe `message`. The default maps to an application failure. Use
`business=True` for a known business rule. Even a broad mapping preserves the original
`BusinessException`, `ApplicationException`, `EmptyQueue` or `ClaimRejected`
so the caller can handle queue exhaustion and rejected claims.
The robot owns domain rules and output schemas. Work Items owns
release, attempts, delivery and [opt-in recovery](../work-items/docs/recovery.md).
