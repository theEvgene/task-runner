"""Receive one authenticated wiki export on Dell."""
import hashlib
import json
import os
import sys
from html.parser import HTMLParser
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class PageText(HTMLParser):
    blocks = {"p", "div", "ul", "ol", "li", "tr", "table", "pre", "blockquote",
              "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def unknown_decl(self, data):
        if data.startswith("CDATA["):
            self.parts.append(data[6:])

    def boundary(self):
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag, attrs):
        if tag in self.blocks:
            self.boundary()
        if tag == "li":
            self.parts.append("- ")
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "img":
            self.parts.append(dict(attrs).get("alt") or "")

    def handle_endtag(self, tag):
        if tag in self.blocks:
            self.boundary()
        elif tag in {"td", "th"}:
            self.parts.append("\t")


def receive(source, digest, expected_id, private_pem, destination):
    blob = Path(source).read_bytes()
    if hashlib.sha256(blob).hexdigest() != digest:
        raise ValueError()
    key = serialization.load_pem_private_key(Path(private_pem).read_bytes(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise ValueError()
    size = (key.key_size + 7) // 8
    secret = key.decrypt(blob[:size], padding.OAEP(
        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    if len(secret) != 32:
        raise ValueError()
    page = json.loads(AESGCM(secret).decrypt(blob[size:size+12], blob[size+12:], None))
    if page["id"] != expected_id:
        raise ValueError()
    parser = PageText()
    parser.feed(page.get("storage", page.get("html")))
    parser.close()
    text = (page["title"] + "\n\n" + "".join(parser.parts)).encode("utf-8")
    with open(destination, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
        out.write(text)


if __name__ == "__main__":
    try:
        receive(*sys.argv[1:])
    except Exception:
        sys.exit(1)
