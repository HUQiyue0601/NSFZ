"""fz-ctx-manager：知识梳理与可视化讲解 agent 软件的后端 harness。"""

__version__ = "0.1.0"


def main() -> None:
    from .app import main as _main

    _main()