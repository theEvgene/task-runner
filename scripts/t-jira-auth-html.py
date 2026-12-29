"""Validate one Confluence view and project only the main content."""
import json
import sys
import re
from html.parser import HTMLParser


def require(condition):
    if not condition:
        raise ValueError()


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.meta = {}
        self.body = []
        self.depth = 0
        self.visible = False
        self.skip = []
        self.seen_main = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        ident = a.get("id")
        if ident == "main-content":
            require(not self.seen_main and tag == "div" and len(attrs) == len(a))
            self.seen_main = True
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.append(tag)
            return
        if tag in ("script", "style", "textarea", "template", "title", "noscript", "iframe"):
            self.skip.append(tag)
            return
        require(ident not in ("login-form", "loginForm", "error-message", "permission-error"))
        require(tag != "input" or (a.get("type") or "").lower() != "password")
        if tag == "meta":
            require((a.get("http-equiv") or "").lower() != "refresh")
            name = a.get("name")
            if name in ("ajs-page-id", "ajs-page-title", "ajs-content-type"):
                require(name not in self.meta and len(attrs) == len(a))
                self.meta[name] = a.get("content")
        hidden = (
            "hidden" in a or (a.get("aria-hidden") or "").lower() == "true"
            or re.search(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
                         a.get("style") or "", re.I)
        )
        if hidden:
            if tag not in ("area", "base", "br", "col", "embed", "hr", "img", "input",
                           "link", "meta", "param", "source", "track", "wbr"):
                self.skip.append(tag)
            return
        if ident == "main-content":
            require(not self.depth)
            self.depth = 1
        elif self.depth:
            self.depth += int(tag == "div")
            self.body.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
        elif self.depth:
            self.depth -= int(tag == "div")
            if self.depth:
                self.body.append(f"</{tag}>")

    def handle_data(self, data):
        if self.depth and not self.skip:
            self.body.append(data)
            self.visible |= bool(data.strip())

    def handle_entityref(self, name):
        if self.depth and not self.skip:
            self.body.append(f"&{name};")

    def handle_charref(self, name):
        self.handle_entityref("#" + name)


def main():
    page_id, source = sys.stdin.buffer.read().decode().split("\n", 1)
    page = Page()
    page.feed(source)
    page.close()
    require(page.visible and not page.depth and not page.skip)
    require(page.meta["ajs-page-id"] == page_id)
    require(page.meta.get("ajs-content-type", "page") == "page")
    title = page.meta["ajs-page-title"].strip()
    require(title)
    result = {"title": title, "html": "".join(page.body)}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode())


if __name__ == "__main__":
    main()
