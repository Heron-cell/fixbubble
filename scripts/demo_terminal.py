"""演示脚本：在终端里制造真实的报错，供 FixBubble 现场演示。

用法：
    python scripts/demo_terminal.py module rich   # 触发真实的 ModuleNotFoundError
    python scripts/demo_terminal.py port 8765     # 触发真实的端口占用报错
    python scripts/demo_terminal.py syntax        # 触发真实的 SyntaxError

说明：报错都来自真实执行（import / socket.bind / compile），不是硬编码打印。
"""

from __future__ import annotations

import importlib
import socket
import sys
import time


def scene_module(module_name: str = "rich") -> None:
    print("$ python pipeline.py")
    print("[pipeline] loading config ...")
    time.sleep(0.3)
    print("[pipeline] connecting to data source ...")
    time.sleep(0.3)
    importlib.import_module(module_name)  # 真实触发 ModuleNotFoundError


def scene_port(port: int = 8765) -> None:
    print(f"[server] starting on 127.0.0.1:{port} ...")
    first = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    first.bind(("127.0.0.1", port))
    first.listen(1)
    time.sleep(0.3)
    second = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    second.bind(("127.0.0.1", port))  # 真实触发端口占用错误


def scene_syntax() -> None:
    source = (
        "def load_config(path):\n"
        "    data = {'host': '127.0.0.1', 'port': 8080\n"
        "    return data\n"
    )
    compile(source, "pipeline.py", "exec")  # 真实触发 SyntaxError


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in {"module", "port", "syntax"}:
        print(__doc__)
        return 1
    scene = sys.argv[1]
    try:
        if scene == "module":
            scene_module(sys.argv[2] if len(sys.argv) > 2 else "rich")
        elif scene == "port":
            scene_port(int(sys.argv[2]) if len(sys.argv) > 2 else 8765)
        else:
            scene_syntax()
    except Exception:
        import traceback

        traceback.print_exc()
    return 1


if __name__ == "__main__":
    sys.exit(main())
