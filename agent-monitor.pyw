"""Double-click starter: runs the widget without a console window (pythonw / pyw)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent_monitor.__main__ import main  # noqa: E402

sys.exit(main())
