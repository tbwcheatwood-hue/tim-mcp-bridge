import os
import time
from pathlib import Path


def test_slow_for_cancellation():
    Path("slow_child.pid").write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(30)
