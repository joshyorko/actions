from pathlib import Path
import sys

ROOT = Path(__file__).absolute().parent
sys.path.append(str(ROOT.parent / "devutils" / "src"))

from devutils.invoke_utils import build_common_tasks

globals().update(
    build_common_tasks(ROOT, "actions.inbound_email", tag_prefix="actions-inbound-email")
)
