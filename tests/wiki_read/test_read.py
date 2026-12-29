import io
import json
import os
import unittest
from unittest.mock import patch

from scripts import wiki_read


class WikiReadTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"T_WIKI_TOKEN": "wiki-secret", "JIRA_COOKIE": "private"})
        env.start()
        self.addCleanup(env.stop)
        transport = patch("http.client.HTTPSConnection")
        self.connect = transport.start()
        self.addCleanup(transport.stop)
        self.conn = self.connect.return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200

    def test_page(self):
        self.response.read.return_value = json.dumps({
            "id": "42", "type": "page", "title": "Title",
            "body": {"storage": {"value": "<p>text</p>"}},
        })
        self.assertEqual(wiki_read.read_page("42"),
                         {"id": "42", "title": "Title", "storage": "<p>text</p>"})
        self.connect.assert_called_once_with("wiki.tcsbank.ru", timeout=20)
        self.conn.request.assert_called_once_with(
            "GET", "/rest/api/content/42?expand=body.storage",
            headers={"Authorization": "Bearer wiki-secret", "Accept": "application/json"})

    def test_reject_before_connect(self):
        for value in ("0", "https://example.org", "42?x", "../42", "42\n"):
            with self.assertRaises(wiki_read.WikiError):
                wiki_read.read_page(value)
        for token in ("", "x\r\nCookie: y"):
            os.environ["T_WIKI_TOKEN"] = token
            with self.assertRaises(wiki_read.WikiError):
                wiki_read.read_page("42")
        self.connect.assert_not_called()

    def test_redirect_denied_and_bad_responses_are_safe(self):
        for status in (302, 401, 403, 404, 200):
            self.response.status = status
            self.response.read.return_value = b"<html>wiki-secret</html>"
            with patch("sys.argv", ["wiki_read", "42"]), patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(wiki_read.main(), 1)
                self.assertNotIn("wiki-secret", err.getvalue())
        self.assertEqual(self.conn.request.call_count, 5)
        self.response.read.assert_called_once()
