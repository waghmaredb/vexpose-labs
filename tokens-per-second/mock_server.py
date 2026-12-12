"""
A mock OpenAI-compatible server that behaves like a continuously-batching GPU.

Companion code for:
  https://vexpose.blog/  (The Benchmark Files: Tokens Per Second Is Not Throughput)

It exists for one reason: to let you see the SHAPE of throughput and latency under
concurrency with no GPU. Nothing it produces is a measurement of any real model.

The model inside is three lines of arithmetic:

  * One engine runs forward passes in a loop.
  * Each pass serves up to MAX_BATCH sequences and emits one token to each.
  * A pass takes  T_FIXED + T_PER_SEQ * batch_size  seconds.

T_FIXED is the cost of streaming the weights through the GPU once: you pay it per
pass whether the batch holds one sequence or thirty. That is why adding a second
concurrent request nearly doubles throughput, and why the single-stream number is
the least efficient point on the curve. Past MAX_BATCH, extra requests queue, and
time-to-first-token falls off a cliff.

    python3 mock_server.py --port 8089

Speaks just enough of POST /v1/chat/completions (streaming SSE or plain JSON) for the
harnesses in this repo.
"""

import argparse
import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Engine:
    """The fake GPU: a single loop doing batched forward passes."""

    def __init__(self, t_fixed, t_per_seq, max_batch):
        self.t_fixed, self.t_per_seq, self.max_batch = t_fixed, t_per_seq, max_batch
        self.waiting = queue.Queue()      # sequences not yet admitted to the batch (FIFO)
        self.active = []                  # sequences currently in the batch
        threading.Thread(target=self._loop, daemon=True).start()

    def submit(self, n_tokens):
        seq = {"left": n_tokens, "out": queue.Queue()}
        self.waiting.put(seq)
        return seq["out"]

    def _loop(self):
        while True:
            # Admit waiting sequences while there is room in the batch.
            while len(self.active) < self.max_batch:
                try:
                    block = not self.active        # idle engine: sleep until work arrives
                    self.active.append(self.waiting.get(block=block))
                except queue.Empty:
                    break
            time.sleep(self.t_fixed + self.t_per_seq * len(self.active))   # one forward pass
            for seq in self.active:
                seq["left"] -= 1
                seq["out"].put("tok")
                if seq["left"] == 0:
                    seq["out"].put(None)           # end of sequence
            self.active = [s for s in self.active if s["left"] > 0]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    engine = None

    def log_message(self, *args):          # keep the console quiet under load
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if not self.path.endswith("/chat/completions"):
            self.send_error(404)
            return
        n = int(body.get("max_tokens", 64))
        out = self.engine.submit(n)

        if not body.get("stream"):                 # plain JSON reply, for non-streaming clients
            text = ""
            while True:
                tok = out.get()
                if tok is None:
                    break
                text += tok + " "
            payload = json.dumps({
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}}],
                "usage": {"completion_tokens": n},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        sent = 0
        try:
            while True:
                tok = out.get()
                if tok is None:
                    break
                sent += 1
                self._event({"choices": [{"index": 0, "delta": {"content": tok + " "}}]})
            self._event({"choices": [], "usage": {"completion_tokens": sent}})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _event(self, obj):
        self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")
        self.wfile.flush()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 512


def serve(port=8089, t_fixed_ms=20.0, t_per_seq_ms=1.0, max_batch=32):
    """Start the mock in a background thread and return the server object."""
    Handler.engine = Engine(t_fixed_ms / 1000.0, t_per_seq_ms / 1000.0, max_batch)
    server = Server(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Mock continuously-batching LLM server (not a measurement).")
    ap.add_argument("--port", type=int, default=8089)
    ap.add_argument("--t-fixed-ms", type=float, default=20.0, help="per-pass cost independent of batch size")
    ap.add_argument("--t-per-seq-ms", type=float, default=1.0, help="extra per-pass cost per sequence")
    ap.add_argument("--max-batch", type=int, default=32, help="sequences per pass before requests queue")
    args = ap.parse_args()
    serve(args.port, args.t_fixed_ms, args.t_per_seq_ms, args.max_batch)
    print("mock server on http://127.0.0.1:%d/v1  (Ctrl-C to stop)" % args.port)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
