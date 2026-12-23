"""Compare a Linux CDW preset with this shell. Only --run executes the command."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import threading


CHECK_KEYS = (
    "PATH", "LD_LIBRARY_PATH", "LD_PRELOAD", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "TERM", "COLUMNS", "LINES", "HOME", "TMPDIR", "PYTHONPATH", "VIRTUAL_ENV",
    "LSF_ENVDIR", "LSF_BINDIR", "LSF_SERVERDIR", "LSF_LIBDIR", "LSF_CONFDIR",
    "LSB_BJOBS_FORMAT", "LSB_UNIT_FOR_JOBS_DISPLAY", "QT_API", "PYSIDE6_OPTION_PYTHON_ENUM",
    "_RJEM_MALLOC_CONF", "MALLOC_CONF", "GLIBC_TUNABLES",
)
MARKER = b"realloc(): invalid next size"
BJOBS_ARGS = ["-u", "all", "-r", "-o", "all delimiter='^'"]


def read_preset(directory, name):
    uri = (directory / "metadata.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute("SELECT definition FROM presets WHERE name=?", (name,)).fetchone()
    if not row:
        raise ValueError("프리셋 이름을 확인하세요.")
    preset = json.loads(row[0])
    if preset.get("command_mode") != "direct":
        raise ValueError("직접 실행 프리셋만 지원합니다.")
    return preset


def executable_path(exe, env, cwd):
    paths = os.pathsep.join(str(cwd / part) for part in os.get_exec_path(env))
    found = shutil.which(str(cwd / exe) if "/" in exe else exe, path=paths)
    return Path(found).resolve() if found else None


def compare(preset):
    saved = preset["environment"]
    cwd = Path(preset["working_directory"] or ".").resolve()
    exe = preset["executable"]
    a = executable_path(exe, saved, cwd)
    b = executable_path(exe, os.environ, Path.cwd())
    changed = {k for k in saved.keys() | os.environ.keys() if saved.get(k) != os.environ.get(k)}
    result = {
        "cwd": ("same" if cwd == Path.cwd() else "different") if preset["working_directory"] else "server default",
        "executable": ("same" if a == b else "different") if a and b else "not found",
        "env_diff": [key for key in CHECK_KEYS if key in changed],
        "other_env_diff_count": len(changed.difference(CHECK_KEYS)),
        "common_env_order_matches": ([k for k in saved if k in os.environ] ==
                                     [k for k in os.environ if k in saved]),
    }
    if Path(exe).name == "bjobs":
        result["bjobs_all_caret"] = preset["arguments"] == BJOBS_ARGS
    return result


def drain(stream, result):
    # Keep only a byte count and the overlap needed to match across reads.
    tail = b""
    with stream:
        while chunk := stream.read1(65536):
            result["bytes"] += len(chunk)
            if not result["realloc_error"]:
                block = tail + chunk
                result["realloc_error"] = MARKER in block
                tail = block[1 - len(MARKER):]


def probe(preset, mode):
    env = preset["environment"] if mode in ("preset", "server") else None
    report = {"mode": mode}
    with subprocess.Popen([preset["executable"], *preset["arguments"]],
                          cwd=preset["working_directory"] or None, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True,
                          **({"umask": 0o077} if mode == "server" else {})) as process:
        threads = []
        try:
            for key, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
                report[key] = {"bytes": 0, "realloc_error": False}
                thread = threading.Thread(target=drain, args=(stream, report[key]), daemon=True)
                thread.start()
                threads.append(thread)
            code = process.wait()
            for thread in threads:
                thread.join()
        except KeyboardInterrupt:
            if process.poll() is None:
                process.kill()
            raise
    report["returncode"] = code
    if code < 0:
        try:
            report["signal"] = signal.Signals(-code).name
        except ValueError:
            report["signal"] = str(-code)
    return report


def main():
    default = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "cdw"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", nargs="?", help="저장된 프리셋 이름. 생략하면 --run terminal로 bjobs를 검사합니다.")
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("CDW_DATA_DIR") or default))
    parser.add_argument("--run", choices=("preset", "terminal", "server"),
                        help="명령을 한 번 실행합니다. preset은 저장 환경, terminal은 현재 환경, "
                             "server는 저장 환경에 CDW 서버의 umask 077을 적용합니다. 모두 파이프를 씁니다.")
    args = parser.parse_args()
    try:
        if args.name:
            preset = read_preset(args.data_dir.expanduser(), args.name)
            print(json.dumps(compare(preset)), flush=True)
        elif args.run == "terminal":
            preset = {"executable": "bjobs", "arguments": BJOBS_ARGS, "working_directory": None}
        else:
            parser.error("프리셋 이름을 입력하거나 --run terminal을 사용하세요.")
        if args.run:
            report = probe(preset, args.run)
            print(json.dumps(report))
            return int(report["returncode"] != 0)
    except sqlite3.Error:
        parser.error("데이터 폴더의 metadata.sqlite를 읽을 수 없습니다. --data-dir 경로를 확인하세요.")
    except (KeyError, TypeError, json.JSONDecodeError):
        parser.error("프리셋 형식을 확인하세요.")
    except ValueError as error:
        parser.error(str(error))
    except OSError as error:
        parser.error(f"실행 파일과 작업 공간을 확인하세요. OS 오류 {error.errno}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
