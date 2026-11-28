#!/usr/bin/env python3
"""평가세션용 로컬 서버 묶음.

대회용 저장소(team14)의 네 서비스(AOM 앱, 하네스, 채팅, 계정)를 소스에서 바로 띄우고 DB 하나에 잇는다.
배포를 기다리지 않고, 고친 코드를 저장하는 대로 시험하려는 것이다. 쓰는 법은 README.md의 "로컬에서 돌리기"에 있다.

    python local.py up /path/to/team14    # 띄우고 기다린다. Ctrl-C로 내린다
    python local.py down                  # 남은 서버를 내리고 DB 컨테이너를 지운다
"""
import argparse
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from run import LOCAL

HOME = Path.home() / ".aom-eval" / "local"  # 로그와 계정 DB. 볼트와 저장소 밖에 둔다
PIDS = HOME / "pids"
DB_NAME = "aom-eval-pg"
DB_URL = f"postgresql://postgres:postgres@127.0.0.1:{LOCAL['db']}/postgres"
KEYS = ("OPENAI_API_KEY", "SONIOX_API_KEY", "ANTHROPIC_API_KEY")


def url(name, path=""):
    return f"http://127.0.0.1:{LOCAL[name]}{path}"


def services(keys):
    """서비스마다 (폴더, 띄우는 명령, 환경변수, 상태 경로). 배포 매니페스트의 연결을 로컬 주소로 옮긴 것이다."""
    shared = {"INTERNAL_TOKEN": "local", **keys}
    triggers = url("harness", "/harness/v1/triggers")
    pip = ["uv", "run", "--no-project", "--python", "3.12", "--with-requirements", "requirements.txt"]

    def uvicorn(app, name, *extra):
        return ["uvicorn", app, "--host", "127.0.0.1", "--port", str(LOCAL[name]), "--reload", *extra]

    return {
        "account": ("account", pip + uvicorn("service.main:app", "account"), {
            **shared, "DEV_LOGIN_ENABLED": "true", "DATABASE_URL": f"sqlite:///{HOME / 'accounts.db'}"}, "/api/health"),
        "chat": ("chat", ["uv", "run"] + uvicorn("app.main:app", "chat"), {
            **shared, "DATABASE_URL": DB_URL, "HARNESS_TRIGGER_URL": triggers, "BACKEND_URL": url("account")},
            "/chat/health"),
        "harness": ("harness", pip + uvicorn("harness.app:app", "harness", "--app-dir", "src", "--reload-dir", "src"), {
            **shared, "HARNESS_DATABASE_URL": DB_URL, "HARNESS_DEV_ROUTES": "1", "BACKEND_URL": url("account"),
            "CHAT_MCP_URL": url("chat", "/chat/mcp"), "BACKEND_MCP_URL": url("account", "/mcp")}, "/harness/health"),
        "app": ("app", pip + uvicorn("main:app", "app"), {
            **shared, "DATABASE_URL": DB_URL, "AOM_WS_TOKEN": "local", "HARNESS_TRIGGER_URL": triggers}, "/healthz"),
    }


def read_keys():
    """모델과 STT 키는 환경변수나 ~/.aom-eval/env에서 읽는다. 값은 어디에도 찍지 않는다."""
    env = Path.home() / ".aom-eval" / "env"
    found = {}
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() in KEYS:
                found[k.strip()] = v.strip()
    return {k: os.environ.get(k) or found.get(k) for k in KEYS if os.environ.get(k) or found.get(k)}


def sh(*cmd, check=True):
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def start_db():
    if sh("docker", "inspect", DB_NAME, check=False).returncode:
        sh("docker", "run", "-d", "--name", DB_NAME, "-e", "POSTGRES_PASSWORD=postgres",
           "-p", f"127.0.0.1:{LOCAL['db']}:5432", "pgvector/pgvector:pg17")
    else:
        sh("docker", "start", DB_NAME)
    for _ in range(60):
        if not sh("docker", "exec", DB_NAME, "pg_isready", "-U", "postgres", check=False).returncode:
            break
        time.sleep(1)
    else:
        sys.exit("DB가 60초 안에 뜨지 않았다. docker logs aom-eval-pg를 본다.")
    # 하네스는 확장을 스스로 만들지 않는다. vector 타입이 없으면 기억 표를 만들지 않는다
    sh("docker", "exec", DB_NAME, "psql", "-U", "postgres", "-c", "CREATE EXTENSION IF NOT EXISTS vector")


def healthy(name, path):
    try:
        with urllib.request.urlopen(url(name, path), timeout=2) as r:
            return r.status == 200
    except (OSError, urllib.error.URLError):
        return False


def stop():
    """pids에 적힌 서버를 프로세스 묶음째로 내린다 (uv와 --reload가 자식을 만든다)."""
    if not PIDS.exists():
        return
    for pid in PIDS.read_text().split():
        try:
            os.killpg(int(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    PIDS.unlink()


def up(repo):
    repo = Path(repo).expanduser().resolve()
    missing = [d for d in ("app", "harness", "chat", "account") if not (repo / d).is_dir()]
    if missing:
        sys.exit(f"{repo}에 {missing} 폴더가 없다. team14 저장소의 맨 위 폴더를 준다.")
    for tool in ("docker", "uv"):
        if sh("which", tool, check=False).returncode:
            sys.exit(f"{tool}이 없다. README의 \"로컬에서 돌리기\"를 본다.")
    HOME.mkdir(parents=True, exist_ok=True)
    (HOME / "logs").mkdir(exist_ok=True)
    stop()  # 지난번에 남은 서버가 포트를 쥐고 있으면 내린다
    keys = read_keys()
    print("키:", ", ".join(keys) or "없음")
    if "OPENAI_API_KEY" not in keys:
        print("  OPENAI_API_KEY가 없다. AOM의 변화 감지와 Navi의 답이 실패한다. 서버가 뜨는지와 연결만 볼 수 있다.")
    if "SONIOX_API_KEY" not in keys:
        print("  SONIOX_API_KEY가 없다. 음성은 못 넣는다. run.py에 --text를 붙여 전사문으로 돌린다.")
    print("DB를 띄운다")
    start_db()
    procs = {}
    for name, (folder, cmd, env, _) in services(keys).items():
        log = open(HOME / "logs" / f"{name}.log", "w")
        procs[name] = subprocess.Popen(cmd, cwd=repo / folder, env={**os.environ, **env}, stdout=log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
    PIDS.write_text("\n".join(str(p.pid) for p in procs.values()))
    print("서버를 띄운다 (처음에는 라이브러리를 받느라 몇 분 걸린다)")
    waiting, deadline = dict(services(keys)), time.monotonic() + 600
    while waiting and time.monotonic() < deadline:
        for name in list(waiting):
            if procs[name].poll() is not None:
                tail = (HOME / "logs" / f"{name}.log").read_text(errors="replace")[-1500:]
                stop()
                sys.exit(f"{name}이 뜨다가 죽었다. 로그의 끝:\n{tail}")
            if healthy(name, waiting[name][3]):
                print(f"  {name} 준비됨 ({url(name)})")
                del waiting[name]
        time.sleep(1)
    if waiting:
        stop()
        sys.exit(f"{list(waiting)}이 10분 안에 뜨지 않았다. {HOME / 'logs'}를 본다.")
    print(f"\n다 떴다. 다른 터미널에서 run.py에 --local을 붙여 돌린다. 로그: {HOME / 'logs'}")
    print("코드를 고쳐 저장하면 그 서비스가 스스로 다시 뜬다. Ctrl-C로 내린다.")
    try:
        while all(p.poll() is None for p in procs.values()):
            time.sleep(1)
        print("서버 하나가 죽었다:", [n for n, p in procs.items() if p.poll() is not None])
    except KeyboardInterrupt:
        pass
    finally:
        stop()


def down():
    stop()
    sh("docker", "rm", "-f", DB_NAME, check=False)
    print("서버를 내리고 DB 컨테이너를 지웠다.")


def main():
    ap = argparse.ArgumentParser(description="평가세션용 로컬 서버 묶음")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("up", help="네 서비스와 DB를 띄운다").add_argument("repo", help="team14 저장소의 맨 위 폴더")
    sub.add_parser("down", help="서버를 내리고 DB 컨테이너를 지운다")
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))  # kill로 내려도 자식을 정리한다
    up(args.repo) if args.cmd == "up" else down()


if __name__ == "__main__":
    main()
