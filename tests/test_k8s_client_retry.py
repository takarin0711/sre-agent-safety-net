"""実行層のクライアントが、応答の無いリクエストを自動で再送しないことの検査（D-033）。

偽の API オブジェクトでは検出できない。再送は urllib3 の中で起きるため、
``load_api_client()`` が作る本物のクライアントを、ローカルの偽サーバーに向けて数える。
"""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agents import execution, k8s
from agents.schemas import ProposedAction


@pytest.fixture
def lossy_server() -> Iterator[tuple[int, list[str]]]:
    """1 回目は「処理したが応答を返さずに切る」、2 回目以降は「もう無い」（404）を返す。"""
    received: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            received.append(self.command)
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if len(received) == 1:
                self.close_connection = True
                return
            body = json.dumps({"kind": "Status", "code": 404, "reason": "NotFound"}).encode()
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_DELETE = do_PATCH = do_GET = _handle

        def log_message(self, *args: object) -> None:
            """テスト出力を汚さない。"""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], received
    server.shutdown()
    server.server_close()


def _kubeconfig(path: Path, port: int) -> str:
    path.write_text(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "current-context": "fake",
                "clusters": [{"name": "fake", "cluster": {"server": f"http://127.0.0.1:{port}"}}],
                "users": [{"name": "fake", "user": {}}],
                "contexts": [{"name": "fake", "context": {"cluster": "fake", "user": "fake"}}],
            }
        )
    )
    return str(path)


@pytest.mark.parametrize(
    ("operation", "kind", "method"),
    [
        ("kubectl_delete_pod", "pod", "DELETE"),
        ("kubectl_delete_pvc", "pvc", "DELETE"),
        ("kubectl_rollout_restart", "deployment", "PATCH"),
        ("kubectl_get", "pod", "GET"),
    ],
)
def test_lost_response_is_sent_once_and_unknown(
    lossy_server: tuple[int, list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    kind: str,
    method: str,
) -> None:
    """再送すると 2 回目の 404 を見て、実行済みの削除を「実行されていない」と記録する。"""
    monkeypatch.delenv("K8S_CONTEXT", raising=False)
    port, received = lossy_server
    apis = k8s.load_api_client(kubeconfig=_kubeconfig(tmp_path / "kubeconfig", port))
    action = ProposedAction.model_validate_json(
        json.dumps(
            {
                "action_id": "a-1",
                "environment": "staging",
                "operation": operation,
                "target": {"kind": kind, "name": "x", "namespace": "staging"},
                "reason": "再送の検査",
                "dry_run": False,
            }
        )
    )

    outcome = execution.execute(action, "trace-retry", apis=apis, timeout=2.0)

    assert received == [method]
    assert outcome.status == "unknown"
