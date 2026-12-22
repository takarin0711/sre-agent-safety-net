"""追補 V3 の測定手順。リポジトリルートで `python docs/phases/phase1-litellm/assets/v3-run.py ID KIND PORT OUT`。

KIND: poll_fail (A) | burst_fail (B) | burst_recover (C) | poll_recover (D)
専用のネットワークとコンテナだけを作り、終わったら自分が作ったものだけを消す。
"""

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

RUN_ID, KIND, PORT, OUT = sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4])
ROOT = Path.cwd()
NET = f"v3net-{RUN_ID}"
COOLDOWN = 20
KEY = "sk-dummy"
OUT.mkdir(parents=True, exist_ok=True)
log_file = (OUT / f"v3-{RUN_ID}-client.log").open("w")


def log(message: str) -> None:
    log_file.write(f"{datetime.now(UTC):%H:%M:%S.%f}"[:-3] + f" {message}\n")
    log_file.flush()


def docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, check=True)
    return done.stdout + done.stderr


def start_injector(role: str, generation: int, mode: str) -> str:
    name = f"v3-{RUN_ID}-{role}{generation}"
    docker(
        "run", "-d", "--name", name, "--network", NET, "--network-alias", f"{role}-injector",
        "-v", f"{ROOT}/mocks:/app:ro", "-w", "/app",
        "-e", f"FAULT_MODE={mode}", "-e", "FAULT_DELAY_SECONDS=3",
        "python:3.12-slim", "python", "fault_injector.py",
    )  # fmt: skip
    return name


def request(label: str) -> str:
    """1 件送り、応答したデプロイの ID（失敗なら例外の型）を返す。"""
    body = json.dumps(
        {"model": "sre-agent-model", "messages": [{"role": "user", "content": "ping"}]}
    ).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/v1/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
    )
    sent, t0 = datetime.now(UTC), time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            status, model = res.status, res.headers.get("x-litellm-model-id", "-")
    except urllib.error.HTTPError as exc:
        status, model = exc.code, "-"
    log(
        f"{label} sent={sent:%H:%M:%S.%f} status={status} "
        f"model_id={model} elapsed={time.monotonic() - t0:.2f}s"
    )
    return model


def burst(label: str, count: int = 10) -> None:
    log(f"### {label}: 同時 {count} 件")
    with ThreadPoolExecutor(count) as pool:
        list(pool.map(lambda i: request(f"{label}#{i}"), range(1, count + 1)))


containers: list[str] = []
docker("network", "create", NET)
try:
    primary_mode = "timeout" if KIND == "burst_fail" else "server_error"
    primary = start_injector("primary", 1, primary_mode)
    fallback = start_injector("fallback", 1, "success")
    litellm = f"v3-{RUN_ID}-litellm"
    containers += [primary, fallback]
    docker(
        "run", "-d", "--name", litellm, "--network", NET, "-p", f"127.0.0.1:{PORT}:4000",
        "-v", f"{ROOT}/litellm/config.v3.yaml:/app/c.yaml:ro", "-e", f"LITELLM_MASTER_KEY={KEY}",
        "ghcr.io/berriai/litellm:main-stable", "--config", "/app/c.yaml", "--port", "4000",
    )  # fmt: skip
    containers.append(litellm)
    deadline = time.monotonic() + 120
    while True:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health/liveliness", timeout=2)
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)

    log(f"# {RUN_ID} kind={KIND} cooldown_time={COOLDOWN}")
    if KIND == "poll_fail":
        end = time.monotonic() + 55
        while time.monotonic() < end:
            request("poll")
            time.sleep(1)
    else:
        if KIND == "burst_fail":
            burst("trip", 3)  # 1 件 3 秒かかるため、同時に失敗させて間隔を詰める
        else:
            for _ in range(3):
                request("trip")
        tripped = time.monotonic()
        if KIND != "burst_fail":
            log("### primary を復旧させる（コンテナを差し替える）")
            (OUT / f"v3-{RUN_ID}-primary-before.log").write_text(docker("logs", primary))
            docker("rm", "-f", primary)
            containers.remove(primary)
            primary = start_injector("primary", 2, "success")
            containers.append(primary)
            time.sleep(2)
        if KIND == "poll_recover":
            while time.monotonic() - tripped < COOLDOWN + 10:
                request("poll")
                time.sleep(1)
        else:
            time.sleep(max(0, 8 - (time.monotonic() - tripped)))
            burst("in-cooldown")
            time.sleep(max(0, COOLDOWN + 2 - (time.monotonic() - tripped)))
            burst("after-cooldown")
    time.sleep(1)
    (OUT / f"v3-{RUN_ID}-primary.log").write_text(docker("logs", primary))
    (OUT / f"v3-{RUN_ID}-fallback.log").write_text(docker("logs", fallback))
    (OUT / f"v3-{RUN_ID}-litellm.log").write_text(docker("logs", litellm))
finally:
    for name in containers:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
    subprocess.run(["docker", "network", "rm", NET], capture_output=True, check=False)
