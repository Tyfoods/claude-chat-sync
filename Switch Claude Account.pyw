"""Windows: double-click to open the Switch Claude Account window. Nothing needs installing first."""
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).with_name("switch_claude_account.py")), run_name="__main__")
