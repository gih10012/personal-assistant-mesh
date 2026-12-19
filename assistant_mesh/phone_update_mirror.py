"""Serve a signed phone release through a dedicated local HTTPS reverse proxy."""

import argparse
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
from urllib.parse import urlsplit

from .config import private_json
from .phone_updates import ARTIFACT, MANIFEST, UpdateService


def handler(updates, token_sha256):
    if re.fullmatch(r'[0-9a-f]{64}', token_sha256) is None:
        raise ValueError('phone_update_mirror_token_hash_required')
    authority = urlsplit(updates.origin).netloc

    class Handler(BaseHTTPRequestHandler):
        server_version = 'MeshPhoneUpdates'

        def do_GET(self):
            is_manifest = self.path == MANIFEST
            match = re.fullmatch(ARTIFACT + r'([0-9a-f]{64})', self.path)
            if not is_manifest and match is None:
                return self.send_error(404)
            if (self.headers.get_all('Host') != [authority]
                    or self.headers.get_all('X-Forwarded-Proto') != ['https']
                    or self.headers.get_all('Content-Length') not in (None, ['0'])
                    or self.headers.get_all('Transfer-Encoding')):
                return self.send_error(400)
            values = self.headers.get_all('Authorization') or []
            bearer = re.fullmatch(r'Bearer ([A-Za-z0-9_-]{32,128})', values[0]) if len(values) == 1 else None
            if bearer is None or not compare_digest(sha256(bearer[1].encode()).hexdigest(), token_sha256):
                return self.send_error(401)
            try:
                body = updates.manifest() if is_manifest else updates.artifact(match[1])
            except FileNotFoundError:
                return self.send_error(404)
            except (ValueError, OSError, TimeoutError):
                return self.send_error(503)

            self.send_response(200)
            self.send_header('Content-Type', 'application/json' if is_manifest else 'application/octet-stream')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'private, no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *args):
            pass

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--port', type=int, required=True)
    args = parser.parse_args()
    settings = private_json(args.config)
    token_sha256 = settings.pop('token_sha256')
    updates = UpdateService(**settings)
    updates.current()
    with ThreadingHTTPServer(('127.0.0.1', args.port), handler(updates, token_sha256)) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
