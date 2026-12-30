"""止めて再開しても状態が残るかを見るための小さなサーバー。標準ライブラリだけ。"""
import hashlib, http.server, json, os, time, urllib.parse
S = {"count": 0, "started": time.time(), "ballast": b""}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/fill":            # 中身が乱数のメモリを抱えさせる（圧縮で軽くならないように）
            S["ballast"] = os.urandom(int(urllib.parse.parse_qs(u.query)["mb"][0]) << 20)
        if u.path != "/ping":
            S["count"] += 1
        body = {"count": S["count"], "pid": os.getpid(), "started": S["started"], "ballast_mb": len(S["ballast"]) >> 20}
        if u.path in ("/fill", "/digest"):
            body["sha256"] = hashlib.sha256(S["ballast"]).hexdigest()
        b = json.dumps(body).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def log_message(self, *a): pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
