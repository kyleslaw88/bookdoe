#!/usr/bin/env python3
"""Tiny Open Library stand-in for the compose smoke test (serves one search result on :8000)."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

DOC = {"key": "/works/OL1W", "title": "Smoke Test Book", "author_key": ["OL1A"], "author_name": ["Sam Ple"],
       "first_publish_year": 2001, "edition_key": [], "isbn": []}


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"docs": [DOC]} if self.path.startswith("/search.json") else {}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


HTTPServer(("0.0.0.0", 8000), H).serve_forever()
