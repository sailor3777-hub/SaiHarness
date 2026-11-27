"""The loaded context of servers without LM Studio's /api/v0/models: Unsloth Studio, llama-server, vLLM
(a local http server plays each of them; no Qt).

Usage: python tests/test_context_info.py <temp db path>
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import llm  # noqa: E402

failures = 0


def check(name, ok, detail=""):
    global failures
    print(("OK   " if ok else "FAIL ") + name + ("" if ok else f"  ->  {detail}"))
    if not ok:
        failures += 1


routes: dict[str, object] = {}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = routes.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"detail":"API endpoint not found"}')
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{server.server_port}/v1"
MODEL = "Qwen3.8-35B-A3B-Distill-GGUF"

# Unsloth Studio: the loaded context in /v1/models; its max_context_length (8192) is not the context
routes.clear()
routes["/v1/models"] = {"object": "list", "data": [
    {"id": MODEL, "context_length": 262144, "max_context_length": 8192, "native_context_length": 262144,
     "loaded": True, "status": {"value": "loaded"}},
    {"id": "other", "loaded": False, "status": {"value": "unloaded"}},
]}
check("Unsloth: loaded context", llm.get_context_info(URL, "", MODEL) == (262144, True, 262144),
      llm.get_context_info(URL, "", MODEL))
check("Unsloth: an unloaded model has no limit", llm.get_context_info(URL, "", "other") == (None, False, None))
check("Unsloth: an unknown model", llm.get_context_info(URL, "", "nope") == (None, False, None))

# llama-server: /v1/models without the context, the slot context in /props
routes.clear()
routes["/v1/models"] = {"object": "list", "data": [{"id": MODEL, "meta": {"n_ctx_train": 262144}}]}
routes["/props"] = {"default_generation_settings": {"n_ctx": 32768}, "total_slots": 1, "model_alias": MODEL}
check("llama-server: n_ctx from /props", llm.get_context_info(URL, "", MODEL) == (32768, True, None),
      llm.get_context_info(URL, "", MODEL))
routes["/v1/models"] = {"object": "list", "data": []}
routes["/props"] = {"default_generation_settings": {"n_ctx": 32768}, "model_path": f"C:/models/{MODEL}"}
check("llama-server: matched by the model file", llm.get_context_info(URL, "", MODEL) == (32768, True, None))
check("llama-server: another model is not guessed", llm.get_context_info(URL, "", "nope") == (None, False, None))

# vLLM: max_model_len
routes.clear()
routes["/v1/models"] = {"object": "list", "data": [{"id": MODEL, "max_model_len": 40960}]}
check("vLLM: max_model_len", llm.get_context_info(URL, "", MODEL) == (40960, True, 40960),
      llm.get_context_info(URL, "", MODEL))

# LM Studio's own answer still wins
routes.clear()
routes["/api/v0/models"] = {"data": [{"id": MODEL, "state": "loaded", "loaded_context_length": 8000,
                                      "max_context_length": 32000}]}
routes["/v1/models"] = {"object": "list", "data": [{"id": MODEL, "context_length": 999}]}
check("LM Studio: loaded_context_length", llm.get_context_info(URL, "", MODEL) == (8000, True, 32000))

# a server with nothing useful
routes.clear()
check("nothing known -> unknown", llm.get_context_info(URL, "", MODEL) == (None, False, None))

server.shutdown()
print("ALL OK" if failures == 0 else f"FAILED: {failures}")
