"""内置报错样例集：用于自检（--selftest）与回归测试。

每个样例都来自真实终端里常见的报错格式（Windows Terminal / PowerShell / cmd / bash）。
注意：这只是"常见报错模板覆盖"，不代表真实世界中所有报错的覆盖率。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .rules import diagnose


@dataclass(frozen=True)
class Sample:
    name: str
    text: str
    expect_rule: str
    expect_command: str | None
    expect_risk: str = "safe"


SAMPLES: list[Sample] = [
    # ---------------- Python / pip
    Sample(
        "pip 本身缺失",
        "ModuleNotFoundError: No module named 'pip'",
        "pip_core_missing",
        "python -m ensurepip --upgrade",
    ),
    Sample(
        "缺 requests",
        'Traceback (most recent call last):\n  File "app.py", line 1, in <module>\n    import requests\nModuleNotFoundError: No module named \'requests\'',
        "py_module_missing",
        "python -m pip install requests",
    ),
    Sample("缺 cv2", "ModuleNotFoundError: No module named 'cv2'", "py_module_missing", "python -m pip install opencv-python"),
    Sample("缺 PIL", "ModuleNotFoundError: No module named 'PIL'", "py_module_missing", "python -m pip install pillow"),
    Sample("缺 sklearn", "ModuleNotFoundError: No module named 'sklearn'", "py_module_missing", "python -m pip install scikit-learn"),
    Sample("缺 yaml", "ModuleNotFoundError: No module named 'yaml'", "py_module_missing", "python -m pip install pyyaml"),
    Sample("缺 win32api", "ModuleNotFoundError: No module named 'win32api'", "py_module_missing", "python -m pip install pywin32"),
    Sample("缺未知包 foo_bar", "ModuleNotFoundError: No module named 'foo_bar'", "py_module_missing", "python -m pip install foo_bar"),
    Sample("缺本地模块 app", "ModuleNotFoundError: No module named 'app'", "py_module_missing", None),
    Sample("缺 tkinter", "ModuleNotFoundError: No module named 'tkinter'", "py_module_missing", None),
    Sample("缺 distutils", "ModuleNotFoundError: No module named 'distutils'", "py_module_missing", "python -m pip install setuptools"),
    Sample("缺 google.protobuf", "ModuleNotFoundError: No module named 'google.protobuf'", "py_module_missing", "python -m pip install protobuf"),
    Sample(
        "cannot import name",
        "ImportError: cannot import name 'escape' from 'jinja2'",
        "py_import_name",
        "python -m pip install --upgrade Jinja2",
        "confirm",
    ),
    Sample(
        "DLL load failed",
        "ImportError: DLL load failed while importing cv2: 找不到指定的模块。",
        "py_dll_load",
        "python -m pip install --force-reinstall opencv-python",
        "confirm",
    ),
    Sample(
        "NumPy 2.x 兼容",
        "A module that was compiled using NumPy 1.x cannot be run in NumPy 2.0.2 as it may crash.",
        "py_numpy2_conflict",
        'python -m pip install "numpy<2"',
        "confirm",
    ),
    Sample(
        "pip SSL 证书失败",
        "WARNING: Retrying (Retry(total=4, connect=None)) after connection broken by 'SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed'))'",
        "pip_ssl_error",
        "python -m pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple",
        "confirm",
    ),
    Sample(
        "pip 网络超时",
        "pip._vendor.urllib3.exceptions.ReadTimeoutError: HTTPSConnectionPool(host='pypi.org', port=443): Read timed out.",
        "pip_network_error",
        "python -m pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple",
        "confirm",
    ),
    Sample(
        "pip 找不到版本",
        "ERROR: Could not find a version that satisfies the requirement torch==9.9.9 (from versions: none)\nERROR: No matching distribution found for torch==9.9.9",
        "pip_no_matching_version",
        'python -m pip install "torch==9.9.9" -i https://pypi.tuna.tsinghua.edu.cn/simple',
        "confirm",
    ),
    Sample(
        "externally-managed-environment",
        "error: externally-managed-environment\n× This environment is externally managed",
        "pip_externally_managed",
        "python -m venv .venv",
    ),
    Sample(
        "缺少 VC++ 编译环境",
        'error: Microsoft Visual C++ 14.0 or greater is required. Get it with "Microsoft C++ Build Tools"',
        "pip_vc_compiler_missing",
        None,
    ),
    # ---------------- Python 常见异常
    Sample("FileNotFoundError", "FileNotFoundError: [Errno 2] No such file or directory: 'data.csv'", "py_file_not_found", None),
    Sample("PermissionError", "PermissionError: [Errno 13] Permission denied: 'out.txt'", "py_permission_error", None),
    Sample("SyntaxError", "SyntaxError: invalid syntax. Perhaps you forgot a comma?", "py_syntax_error", None),
    Sample("IndentationError", "IndentationError: unindent does not match any outer indentation level", "py_indentation_error", None),
    Sample("NameError", "NameError: name 'pd' is not defined", "py_name_error", None),
    Sample("AttributeError None", "AttributeError: 'NoneType' object has no attribute 'shape'", "py_attribute_none", None),
    Sample("TypeError None callable", "TypeError: 'NoneType' object is not callable", "py_type_none", None),
    Sample("KeyError", "KeyError: 'user_id'", "py_key_error", None),
    Sample("IndexError", "IndexError: list index out of range", "py_index_error", None),
    Sample("ZeroDivisionError", "ZeroDivisionError: division by zero", "py_zero_division", None),
    Sample(
        "UnicodeDecodeError",
        "UnicodeDecodeError: 'gbk' codec can't decode byte 0x80 in position 0: illegal multibyte sequence",
        "py_unicode_decode_error",
        None,
    ),
    Sample(
        "UnicodeEncodeError",
        "UnicodeEncodeError: 'gbk' codec can't encode character '\\U0001f600' in position 0: illegal multibyte sequence",
        "py_unicode_encode_error",
        None,
    ),
    Sample("JSONDecodeError", "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)", "py_json_decode", None),
    Sample("CUDA OOM", "torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 1.00 GiB", "py_cuda_oom", None),
    Sample("CUDA 不可用", "AssertionError: Torch not compiled with CUDA enabled", "py_torch_cuda_missing", None),
    Sample(
        "Connection refused",
        "requests.exceptions.ConnectionError: HTTPConnectionPool(host='127.0.0.1', port=7860): Max retries exceeded with url: / (Caused by NewConnectionError('Connection refused'))",
        "py_connection_refused",
        "netstat -ano | findstr :7860 | findstr LISTENING",
    ),
    Sample("TimeoutError", "TimeoutError: timed out", "py_timeout", None),
    # ---------------- 端口 / 网络 / Docker
    Sample(
        "Flask 端口占用",
        "OSError: [Errno 98] Address already in use\n * Running on http://127.0.0.1:5000",
        "port_in_use",
        "netstat -ano | findstr :5000 | findstr LISTENING",
    ),
    Sample(
        "Vite 端口占用",
        "Error: listen EADDRINUSE: address already in use 127.0.0.1:5173",
        "port_in_use",
        "netstat -ano | findstr :5173 | findstr LISTENING",
    ),
    Sample(
        "WinError 10048",
        "OSError: [WinError 10048] 通常每个套接字地址(协议/网络地址/端口)只允许使用一次。",
        "port_in_use",
        None,
    ),
    Sample("Port 3000 in use", "Port 3000 is already in use", "port_in_use", "netstat -ano | findstr :3000 | findstr LISTENING"),
    Sample(
        "Docker 守护进程未启动",
        'error during connect: Get "http://%2F%2F.%2Fpipe%2Fdocker_engine/v1.47/containers/json": open //./pipe/docker_engine: The system cannot find the file specified.',
        "docker_daemon_down",
        'Start-Process "C:\\Program Files\\Docker\\Docker\\Docker Desktop.exe"',
        "confirm",
    ),
    Sample(
        "Docker 端口映射冲突",
        "docker: Error response from daemon: Ports are not available: exposing port TCP 0.0.0.0:8080 -> 0.0.0.0:0: listen tcp 0.0.0.0:8080: bind: An attempt was made to access a socket in a way forbidden by its access permissions.",
        "docker_port_conflict",
        "docker ps",
    ),
    # ---------------- Shell / PowerShell
    Sample(
        "PowerShell 禁止运行脚本",
        r"无法加载文件 C:\project\.venv\Scripts\Activate.ps1，因为在此系统上禁止运行脚本。",
        "ps_execution_policy",
        'powershell -NoProfile -Command "Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned -Force"',
        "confirm",
    ),
    Sample(
        "cmd 找不到 pip",
        "'pip' 不是内部或外部命令，也不是可运行的程序或批处理文件。",
        "cmd_not_found",
        "python -m ensurepip --upgrade",
    ),
    Sample(
        "PowerShell 找不到 pytest",
        "pytest : 无法将“pytest”项识别为 cmdlet、函数、脚本文件或可运行程序的名称。",
        "cmd_not_found",
        "python -m pip install pytest",
    ),
    Sample(
        "bash 找不到 git",
        "bash: git: command not found",
        "cmd_not_found",
        "winget install --id Git.Git -e --accept-source-agreements --accept-package-agreements",
        "confirm",
    ),
    Sample(
        "cmd 找不到 node",
        "'node' 不是内部或外部命令，也不是可运行的程序或批处理文件。",
        "cmd_not_found",
        "winget install --id OpenJS.NodeJS.LTS -e --accept-source-agreements --accept-package-agreements",
        "confirm",
    ),
    Sample(
        "找不到未知命令",
        "foo-tool : 无法将“foo-tool”项识别为 cmdlet、函数、脚本文件或可运行程序的名称。",
        "cmd_not_found",
        None,
    ),
    Sample(
        "在 cmd 里用了 Linux 命令 ls",
        "'ls' 不是内部或外部命令，也不是可运行的程序或批处理文件。",
        "cmd_not_found",
        None,
    ),
    # ---------------- Git
    Sample(
        "不是 git 仓库",
        "fatal: not a git repository (or any of the parent directories): .git",
        "git_not_repo",
        "git init",
        "confirm",
    ),
    Sample(
        "git push 被拒",
        "! [rejected]        main -> main (fetch first)\nerror: failed to push some refs to 'github.com:me/repo.git'\nhint: Updates were rejected because the remote contains work that you do not have locally.",
        "git_push_rejected",
        "git pull --rebase",
        "confirm",
    ),
    Sample(
        "git 不相关历史",
        "fatal: refusing to merge unrelated histories",
        "git_unrelated_histories",
        "git pull --allow-unrelated-histories",
        "confirm",
    ),
    Sample(
        "git 分支分叉",
        "fatal: Need to specify how to reconcile divergent branches.",
        "git_divergent_branches",
        "git pull --rebase",
        "confirm",
    ),
    Sample(
        "git SSH publickey",
        "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
        "git_publickey_denied",
        "ssh -T git@github.com",
    ),
    Sample(
        "git 认证失败",
        "remote: Support for password authentication was removed on August 13, 2021.\nfatal: Authentication failed for 'https://github.com/me/repo.git/'",
        "git_auth_failed",
        None,
    ),
    # ---------------- npm / Node
    Sample(
        "npm 缺依赖",
        "Error: Cannot find module 'express'\nRequire stack:\n- C:\\app\\index.js",
        "npm_module_missing",
        "npm install",
    ),
    Sample(
        "npm ERESOLVE",
        "npm ERR! code ERESOLVE\nnpm ERR! ERESOLVE unable to resolve dependency tree",
        "npm_eresolve",
        "npm install --legacy-peer-deps",
        "confirm",
    ),
    Sample("npm EACCES", "npm ERR! code EACCES\nnpm ERR! syscall mkdir", "npm_permission", None),
    Sample(
        "npm 找不到 package.json",
        "npm ERR! code ENOENT\nnpm ERR! syscall open\nnpm ERR! enoent Could not read package.json: Error: ENOENT: no such file or directory, open 'C:\\app\\package.json'",
        "npm_no_package_json",
        "npm init -y",
        "confirm",
    ),
    Sample("Node 磁盘满", "npm ERR! ENOSPC: no space left on device, write", "node_enospc", None),
    # ---------------- 其它语言 / 构建
    Sample(
        "Go 缺依赖",
        "main.go:5:2: no required module provides package github.com/gin-gonic/gin; to add it:\n\tgo get github.com/gin-gonic/gin",
        "go_missing_package",
        "go mod tidy",
    ),
    Sample(
        "C++ 缺头文件",
        "main.cpp:2:10: fatal error: eigen3/Eigen/Dense: No such file or directory",
        "cpp_missing_header",
        None,
    ),
    Sample("段错误", "Segmentation fault (core dumped)", "segfault", None),
    Sample(
        "Python 找不到脚本",
        "python: can't open file 'C:\\\\proj\\\\app.py': [Errno 2] No such file or directory",
        "py_script_not_found",
        None,
    ),
    Sample(
        "pip 启动器损坏",
        "Fatal error in launcher: Unable to create process using '\"C:\\\\Python\\\\python.exe\"  \"C:\\\\Python\\\\Scripts\\\\pip.exe\"'",
        "pip_broken_launcher",
        "python -m pip --version",
    ),
    Sample(
        "python 商店占位",
        "Python was not found; run without arguments to install from the Microsoft Store, or disable this shortcut from Settings > Apps > Advanced app settings > App execution aliases.",
        "py_store_stub",
        "py --version",
    ),
    Sample(
        "PowerShell 5 不支持 &&",
        "At line:1 char:18\n+ python -m pip install x && python app.py\n+                  ~~\nThe token '&&' is not a valid statement separator in this version.",
        "ps_legacy_ampersand",
        None,
    ),
    Sample(
        "npm 缺少脚本",
        'npm ERR! Missing script: "build"',
        "npm_missing_script",
        "npm run",
    ),
]


@dataclass
class SampleResult:
    name: str
    passed: bool
    got_rule: str
    got_command: str | None
    got_risk: str
    latency_ms: float
    detail: str = ""


def run_samples() -> list[SampleResult]:
    results: list[SampleResult] = []
    for sample in SAMPLES:
        diag = diagnose(sample.text)
        problems: list[str] = []
        if diag.rule_id != sample.expect_rule:
            problems.append(f"规则应为 {sample.expect_rule}，实际 {diag.rule_id or '(未命中)'}")
        if diag.command != sample.expect_command:
            problems.append(f"命令应为 {sample.expect_command!r}，实际 {diag.command!r}")
        if diag.risk != sample.expect_risk:
            problems.append(f"风险应为 {sample.expect_risk}，实际 {diag.risk}")
        results.append(
            SampleResult(
                name=sample.name,
                passed=not problems,
                got_rule=diag.rule_id,
                got_command=diag.command,
                got_risk=diag.risk,
                latency_ms=diag.latency_ms,
                detail="；".join(problems),
            )
        )
    return results


def selftest_summary() -> dict:
    t0 = time.perf_counter()
    results = run_samples()
    total_ms = (time.perf_counter() - t0) * 1000
    passed = sum(1 for r in results if r.passed)
    latencies = sorted(r.latency_ms for r in results)
    return {
        "total": len(results),
        "passed": passed,
        "pass_rate": passed / len(results) if results else 0.0,
        "avg_ms": sum(latencies) / len(latencies) if latencies else 0.0,
        "p50_ms": latencies[len(latencies) // 2] if latencies else 0.0,
        "max_ms": latencies[-1] if latencies else 0.0,
        "total_ms": total_ms,
        "results": results,
    }
