import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import collect
import inner


def row(session):
    return {
        "session": hashlib.sha256(session.encode("utf-8")).hexdigest(),
        "kind": "missing-command", "source": "codex",
        "critical": False, "regression": False,
    }


def item():
    return {
        "type": "CommandExecution", "id": "cmd", "command": "echo hello",
        "status": "failed", "exit_code": 1, "stdout": "Unknown command: x",
    }


def lines_for(cli, session):
    meta = {"type": "session_meta", "payload": {"id": session}}
    if cli == "collect":
        failure = {"type": "item.completed", "item": item()}
    else:
        failure = {"type": "event_msg", "payload": {
            "type": "item_completed", "item": item()}}
    return [meta, failure]


def payload(cli, session, newline="\n", bom=False, invalid=False):
    data = newline.join(
        json.dumps(line, ensure_ascii=False)
        for line in lines_for(cli, session)).encode("utf-8")
    if invalid:
        data = data.replace(b"\xc3\xbf", b"\xff")
    return (b"\xef\xbb\xbf" if bom else b"") + data


class StdinEncoding(unittest.TestCase):
    def test_redirected_bytes_match_file_under_cp1252(self):
        cases = (
            ("unicode_lf", "sess-Привет-😀", "\n", False, False, None),
            ("unicode_bom_crlf", "sess-日本語-😀", "\r\n", True, False, None),
            ("unicode_cr", "sess-é-😀", "\r", False, False, None),
            ("replacement_bom_crlf", "sess-\u00ff-ok", "\r\n", True, True,
             "sess-\ufffd-ok"),
        )
        env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
        env.pop("PYTHONUTF8", None)
        scripts = {"collect": collect.__file__, "inner": inner.__file__}
        with tempfile.TemporaryDirectory() as tmp:
            for name, session, newline, bom, invalid, decoded in cases:
                for cli, script in scripts.items():
                    with self.subTest(case=name, cli=cli):
                        data = payload(cli, session, newline, bom, invalid)
                        source = Path(tmp) / (name + "-" + cli + ".jsonl")
                        source.write_bytes(data)
                        file_proc = subprocess.run(
                            [sys.executable, script, str(source)],
                            capture_output=True, env=env, timeout=30)
                        stdin_proc = subprocess.run(
                            [sys.executable, script, "-"], input=data,
                            capture_output=True, env=env, timeout=30)
                        self.assertEqual(file_proc.returncode, 0, file_proc.stderr)
                        self.assertEqual(stdin_proc.returncode, 0, stdin_proc.stderr)
                        self.assertEqual(file_proc.stderr, b"")
                        self.assertEqual(stdin_proc.stderr, b"")
                        self.assertEqual(stdin_proc.stdout, file_proc.stdout)
                        rows = json.loads(stdin_proc.stdout.decode("utf-8"))
                        self.assertEqual(rows, [row(decoded or session)])

    def test_text_stream_stdin_compatibility(self):
        session = "sess-Привет-😀"
        for cli, module in (("collect", collect), ("inner", inner)):
            with self.subTest(cli=cli):
                text = "\r\n".join(
                    json.dumps(line, ensure_ascii=False)
                    for line in lines_for(cli, session))
                reader = (module.collect_file if cli == "collect"
                          else module.project_file)
                with mock.patch.object(sys, "stdin", io.StringIO(text)):
                    self.assertEqual(reader("-"), [row(session)])


if __name__ == "__main__":
    unittest.main()
