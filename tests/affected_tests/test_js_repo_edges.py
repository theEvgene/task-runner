"""Repo-level JS doc-edge and dynamic/diagnostic command regression tests."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import build_dependency_graph, select_affected


def _put(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _selected(root: Path, path: str) -> set[str]:
    suites = select_affected(root, [path])["selected_suites"]
    return {f for s in suites for f in s["test_files"]}


class JsDynamicAndDiagTests(unittest.TestCase):
    def test_command_identifiers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            test = "tests/feature/entry.test.mjs"
            doc = "docs/a.md"
            _put(root, doc, "# input\n")
            for name in ("cmd", "$cmd", "c$md", "cmd$", "$"):
                with self.subTest(name=name):
                    _put(root, test, 'import { execSync } from "node:child_process";\n'
                         f'const {name} = "cat docs/a.md"; execSync({name});')
                    self.assertEqual(build_dependency_graph(root)[0][test], {doc})
                    self.assertEqual(_selected(root, doc), {test})

    def test_shell_argument_bindings(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            test = "tests/feature/entry.test.mjs"
            docs = {"docs/a.md", "docs/b.md"}
            for path in docs:
                _put(root, path, "# input\n")
            initial = 'import {spawnSync} from "node:child_process"; let args=["-c","cat docs/a.md"];'
            write = 'args=["-c","cat docs/b.md"];'
            sh = 'spawnSync("sh", ["-c", c]);'
            cmd = 'spawnSync("cmd.exe", ["/c", c]);'
            shared = 'const c="echo # & cat docs/b.md";'
            for calls, expected in ((sh, set()), (cmd, {"docs/b.md"}), (sh + cmd, {"docs/b.md"}), (cmd + sh, {"docs/b.md"})):
                with self.subTest(calls=calls):
                    _put(root, test, shared + calls)
                    self.assertEqual(build_dependency_graph(root)[0][test], expected)
                    self.assertEqual(_selected(root, "docs/b.md"), {test} if expected else set())
            for statement, expected in (
                ("if(ok) { " + write + " }", docs),
                ("if(ok) " + write, docs),
                ("if(ok) { let " + write + " }", {"docs/a.md"}),
                (write, {"docs/b.md"}),
            ):
                for call in ('spawnSync("sh", args);', 'execSync(args[1]);'):
                    with self.subTest(statement=statement, call=call):
                        _put(root, test, initial + statement + call)
                        self.assertEqual(build_dependency_graph(root)[0][test], expected)
                        for path in docs:
                            self.assertEqual(_selected(root, path), {test} if path in expected else set())

    def test_conditional_ternary_writes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            test = "tests/feature/entry.test.mjs"
            docs = {"docs/a.md", "docs/b.md", "docs/c.md"}
            for path in docs:
                _put(root, path, "# input\n")
            write = 'cmd = flag ? "cat docs/b.md" : "cat docs/c.md";'
            nested = 'x ? "cat docs/a.md" : y ? "cat docs/b.md" : "cat docs/c.md"'
            for expr in (nested, 'x ? (y ? "cat docs/a.md" : "cat docs/b.md") : "cat docs/c.md"'):
                for source in (f"execSync({expr});", f"const cmd = {expr}; execSync(cmd);"):
                    with self.subTest(source=source):
                        _put(root, test, source)
                        self.assertEqual(build_dependency_graph(root)[0][test], docs)
                        for path in docs:
                            self.assertEqual(_selected(root, path), {test})
            for statement, expected in (
                ("if (ok) { " + write + " }", docs),
                ("if (ok) " + write, docs),
                ("if (ok) { let " + write + " }", {"docs/a.md"}),
                ("if (ok) { let cmd; " + write + " }", {"docs/a.md"}),
                (write, {"docs/b.md", "docs/c.md"}),
            ):
                with self.subTest(statement=statement):
                    _put(root, test, 'let cmd = "cat docs/a.md"; ' + statement + ' execSync(cmd);')
                    self.assertEqual(build_dependency_graph(root)[0][test], expected)
                    for path in docs:
                        self.assertEqual(_selected(root, path), {test} if path in expected else set())

    def test_grouped_commands_and_diagnostic_branches(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            test = "tests/feature/entry.test.mjs"
            for path in ("docs/a.md", "docs/b.md"):
                _put(root, path, "# input\n")
            for source, expected in (
                ('const args=["-c","cat docs/a.md"]; const alias=args; spawnSync("sh",alias);', {"docs/a.md"}),
                ('const args=["-c","cat docs/a.md"]; const alias=args; '
                 '{ const args=["-c","cat docs/b.md"]; spawnSync("sh",alias); }', {"docs/a.md"}),
                ("""execSync("git grep '$(cat docs/a.md)'");""", set()),
                ("""execSync('git grep "$(cat docs/a.md)"');""", {"docs/a.md"}),
                ('const cmd = "cat docs/a.md"; execSync(cmd);', {"docs/a.md"}),
                ('execSync("cat docs/a.md " + extra);', {"docs/a.md"}),
                ('import {execSync} from "node:child_process"; const extra = process.argv[2] || ""; '
                 'const cmd = "cat docs/a.md " + extra; execSync(cmd);', {"docs/a.md"}),
                ('console.log("cat docs/a.md " + extra);', set()),
                ('const cmd = "cat docs/a.md" + suffix; execSync(cmd);', set()),
                ('const cmd = "cat docs/a.md".trim(); execSync(cmd);', {"docs/a.md"}),
                ('console.log(`see ${"docs/a.md"}`);', set()),
                ('console.log(`see ${"docs/a.md"} ${readFileSync("docs/b.md")}`);', {"docs/b.md"}),
                ('import {execSync} from "node:child_process"; '
                 'const cmd = `cat docs/a.md ${mode}`; execSync(cmd);', {"docs/a.md"}),
                ('const cmd = `cat docs/a.md ${mode} ${readFileSync("docs/b.md")}`; '
                 'execSync(cmd);', {"docs/a.md", "docs/b.md"}),
                ('execSync("echo docs/b.md $(cat docs/a.md | sort)");', {"docs/a.md"}),
                ('execSync(process.env.CMD || "cat docs/a.md");', {"docs/a.md"}),
                ('execSync(process.env.CMD ?? "cat docs/a.md");', {"docs/a.md"}),
                ('const cmd = process.env.CMD || "cat docs/a.md"; execSync(cmd);', {"docs/a.md"}),
                ('import {execSync} from "node:child_process"; '
                 'const cmd = "" || "cat docs/a.md"; execSync(cmd);', {"docs/a.md"}),
                ('spawnSync("sh", ["-c", process.env.CMD ?? "cat docs/a.md"]);', {"docs/a.md"}),
                ('const cmd = ("cat docs/a.md"); execSync(cmd);', {"docs/a.md"}),
                ('console.log(ok ? "docs/a.md" : "docs/b.md");', set()),
                ('console.log(debug && "docs/a.md");', set()),
                ('console.log(debug && readFileSync("docs/a.md"));', {"docs/a.md"}),
                ('function run(){var cmd="cat docs/a.md"; function other(){var cmd="cat docs/b.md";} execSync(cmd);}', {"docs/a.md"}),
                ('throw ok ? "docs/a.md" : "docs/b.md";', set()),
                ('throw ok ? readFileSync("docs/a.md") : "docs/b.md";', {"docs/a.md"}),
                ('throw ok ? "docs/a.md" : readFileSync("docs/b.md");', {"docs/b.md"}),
                ('console.log("docs/a.md".trim());', set()),
                ('console.log(readFileSync("docs/a.md".trim()));', {"docs/a.md"}),
                ('console.log(ok ? readFileSync("docs/a.md") : "docs/b.md");', {"docs/a.md"}),
                ('console.log(ok ? "docs/a.md" : readFileSync("docs/b.md"));', {"docs/b.md"}),
            ):
                with self.subTest(source=source):
                    _put(root, test, source)
                    self.assertEqual(build_dependency_graph(root)[0][test], expected)
                    for path in ("docs/a.md", "docs/b.md"):
                        self.assertEqual(_selected(root, path), {test} if path in expected else set())

    def test_conditional_string_writes_respect_binding(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            test = "tests/feature/entry.test.mjs"
            docs = {"docs/a.md", "docs/b.md"}
            for path in docs:
                _put(root, path, "# input\n")
            for initial in ('const base="cat docs/a.md"; let cmd=base;', 'let cmd="cat docs/a.md";'):
                for local in ("", "let cmd;"):
                    with self.subTest(initial=initial, local=local):
                        source = initial + 'if(ok){' + local + 'cmd="cat docs/b.md";} execSync(cmd);'
                        _put(root, test, 'import { execSync } from "node:child_process";\n' + source)
                        expected = {"docs/a.md"} if local else docs
                        self.assertEqual(build_dependency_graph(root)[0][test], expected)
                        for path in docs:
                            self.assertEqual(_selected(root, path), {test} if path in expected else set())

    def test_exec_command_dependencies(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            test = "tests/feature/entry.test.mjs"
            docs = {"docs/a.md", "docs/b.md"}
            for path in docs:
                _put(root, path, "# input\n")
            for source in (
                'function run(){if(ok){var cmd="cat docs/a.md";} else {var cmd="cat docs/b.md";} execSync(cmd);}',
                'const a="cat docs/a.md"; const b="cat docs/b.md"; const c=ok ? a : b\nexecSync(c);',
                'const a="cat docs/a.md"; const b="cat docs/b.md"; const c=ok\n ? a\n :\n b\nexecSync(c);',
                'let cmd="cat docs/a.md"; ok && (cmd="cat docs/b.md"); execSync(cmd);',
                'let cmd="cat docs/a.md"; ok || ((cmd="cat docs/b.md")); execSync(cmd);',
                'let cmd="cat docs/a.md"; ok ?? (cmd="cat docs/b.md"); execSync(cmd);',
                'execSync("cat " + "docs/a.md docs/b.md");',
                'const cmd = "cat " + "docs/a.md docs/b.md"; execSync(cmd);',
                'let cmd="cat docs/a.md"; cmd=ok ? cmd : "cat docs/b.md"; execSync(cmd);',
                'execSync([a,b].length ? "cat docs/a.md" : "cat docs/b.md", {timeout: 1});',
                'const cmd = [a,b].length ? "cat docs/a.md" : "cat docs/b.md"; execSync(cmd);',
            ):
                with self.subTest(source=source):
                    _put(root, test, 'import { execSync } from "node:child_process";\n' + source)
                    self.assertEqual(build_dependency_graph(root)[0][test], docs)
                    for path in docs:
                        self.assertEqual(_selected(root, path), {test})

    def test_conditional_commands_and_grouped_diagnostics(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entry = "scripts/feature/entry.mjs"
            test = "tests/feature/entry.test.mjs"
            _put(root, test, 'import "../../scripts/feature/entry.mjs";')
            for path in ("scripts/a.py", "scripts/b.py", "docs/fake.md", "docs/read.md"):
                _put(root, path, "")
            initial = ('const alt = "python scripts/b.py build"; '
                       'let cmd = "python scripts/a.py build"; ')
            commands = initial + 'if(ok) cmd = alt; '
            index = ('const cmds = ["python scripts/a.py build", "python scripts/b.py build"]; '
                     'let i = 0; if(ok) i = 1; ')
            both = {"scripts/a.py", "scripts/b.py"}
            for source, expected in (
                (commands + "execSync(cmd);", both),
                (initial + '(cmd = "python scripts/b.py build"); execSync(cmd);', {"scripts/b.py"}),
                (initial + "if(ok) { cmd = alt; } execSync(cmd);", both),
                (initial + "if(ok) { let cmd = alt; } execSync(cmd);", {"scripts/a.py"}),
                (initial + "if(ok) { let cmd; cmd = alt; } execSync(cmd);", {"scripts/a.py"}),
                (commands + "cmd = alt; execSync(cmd);", {"scripts/b.py"}),
                (index, set()),
                (index + "execSync(cmds[i]);", both),
                ('console.log(("docs/fake.md"), (readFileSync("docs/read.md")));', {"docs/read.md"}),
            ):
                with self.subTest(source=source):
                    _put(root, entry, source)
                    self.assertEqual(build_dependency_graph(root)[0][entry], expected)
                    for path in both:
                        self.assertEqual(_selected(root, path), {test} if path in expected else set())

    def test_variable_index_and_diagnostic_error_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _put(root, "scripts/dyn-idx-tool.py", "DYN_IDX = 1\n")
            _put(root, "scripts/unknown-idx-tool.py", "UNK_IDX = 1\n")
            _put(root, "scripts/mut-idx-tool.py", "MUT_IDX = 1\n")
            _put(root, "scripts/expr-idx-tool.py", "EXPR_IDX = 1\n")
            _put(root, "scripts/postinc-idx-tool.py", "POSTINC_IDX = 1\n")
            _put(root, "scripts/console-arg2-only.py", "CONSOLE_ARG2 = 1\n")
            _put(root, "docs/sh-comment-note.md", "# sh comment\n")
            _put(root, "scripts/sh-after-comment.py", "SH_AFTER = 1\n")
            _put(root, "scripts/after-huge-num.py", "AFTER_HUGE = 1\n")
            _put(root, "scripts/arr-var-elem.py", "ARR_VAR = 1\n")
            _put(root, "scripts/tpl-diag-only.py", "TPL_DIAG = 1\n")
            _put(root, "scripts/tpl-nested-read.py", "TPL_READ = 1\n")
            _put(root, "docs/pipe-sub-a.md", "# pipe sub\n")
            _put(root, "scripts/cmd-hash-tool.py", "CMD_HASH = 1\n")
            _put(root, "docs/tern-var-a.md", "# tern a\n")
            _put(root, "docs/tern-var-b.md", "# tern b\n")
            _put(root, "docs/concat-diag-only.md", "# concat diag\n")
            _put(root, "scripts/concat-nested-read.py", "CONCAT_READ = 1\n")
            _put(root, "scripts/spawn-trim-tool.py", "SPAWN_TRIM = 1\n")
            _put(root, "docs/bare-error-only.md", "# bare error\n")
            _put(root, "scripts/cond-idx-a.py", "COND_A = 1\n")
            _put(root, "scripts/cond-idx-b.py", "COND_B = 1\n")
            _put(root, "scripts/nested-comma-tool.py", "NESTED_COMMA = 1\n")
            _put(root, "scripts/bracket-arr-tool.py", "BRACKET_ARR = 1\n")
            _put(root, "scripts/ls-tool.py", "LS_TOOL = 1\n")
            _put(root, "scripts/win-lit.py", "WIN_LIT = 1\n")
            _put(root, "scripts/win-exec.py", "WIN_EXEC = 1\n")
            _put(root, "scripts/new-win-tool.py", "NEW_WIN = 1\n")
            _put(root, "docs/ls-comment.md", "# ls comment\n")
            _put(root, "scripts/err-aborted-only.py", "ERR_ABORTED = 1\n")
            _put(root, "scripts/exec-aborted-tool.py", "EXEC_ABORTED = 1\n")
            _put(root, "scripts/shell-alias-tool.py", "SHELL_ALIAS = 1\n")
            _put(root, "docs/echo-sub-real.md", "# echo sub real\n")
            _put(root, "docs/echo-sub-prose.md", "# echo sub prose\n")
            _put(root, "docs/dyn-unused.md", "# unused\n")
            _put(
                root,
                "scripts/feature/entry.mjs",
                'const dynCmds = ["python scripts/dyn-idx-tool.py build", "see docs/dyn-unused.md"];\n'
                'const dynI = 0;\n'
                'execSync(dynCmds[dynI]);\n'
                'const unkCmds = ["python scripts/unknown-idx-tool.py build"];\n'
                'execSync(unkCmds[runtimeIdx]);\n'
                'const mutCmds = ["echo hi", "python scripts/mut-idx-tool.py build"];\n'
                'let mutI = 0; mutI++; execSync(mutCmds[mutI]);\n'
                'const exprCmds = ["echo hi", "python scripts/expr-idx-tool.py build"];\n'
                'const exprI = 0 + 1; execSync(exprCmds[exprI]);\n'
                'const postIncCmds = ["python scripts/postinc-idx-tool.py build"];\n'
                'let pi = 0; execSync(postIncCmds[pi++]);\n'
                'console.log("label:", "scripts/console-arg2-only.py");\n'
                'spawnSync("sh", ["-c", "true # see docs/sh-comment-note.md\\npython scripts/sh-after-comment.py"]);\n'
                f'const hugeNum = {"1" * 4301};\n'
                'execSync("python scripts/after-huge-num.py build");\n'
                'const arrVarCmd = "python scripts/arr-var-elem.py build";\n'
                'const arrVarList = [arrVarCmd]; execSync(arrVarList[0]);\n'
                'console.log(`python scripts/tpl-diag-only.py ${readFileSync("scripts/tpl-nested-read.py")}`);\n'
                'execSync("echo $(cat docs/pipe-sub-a.md | sort)");\n'
                'spawnSync("cmd.exe", ["/c", "echo # & python scripts/cmd-hash-tool.py build"]);\n'
                'const tvA = "cat docs/tern-var-a.md", tvB = "cat docs/tern-var-b.md";\n'
                'const tvCmd = ok ? tvA : tvB; execSync(tvCmd);\n'
                'console.warn("docs/concat-diag-only.md" + " is missing " + readFileSync("scripts/concat-nested-read.py"));\n'
                'const trimCmd = "python scripts/spawn-trim-tool.py build";\n'
                'spawnSync("sh", ["-c", trimCmd.trim()]);\n'
                'const bareErr = Error("see docs/bare-error-only.md");\n'
                'const condIdxCmds = ["python scripts/cond-idx-a.py build", "python scripts/cond-idx-b.py build"];\n'
                'let ci = 0; if (ok) ci = 1; execSync(condIdxCmds[ci]);\n'
                'const nestedCmds = [makeCmd(a, b), "python scripts/nested-comma-tool.py build"];\n'
                'execSync(nestedCmds[1]);\n'
                'const bracketCmds = [other[0], "python scripts/bracket-arr-tool.py build"];\n'
                'execSync(bracketCmds[1]);\n'
                'const errAborted = new Error("Python scripts/err-aborted-only.py --check aborted");\n'
                'execSync("python scripts/exec-aborted-tool.py --check aborted");\n'
                'const shBin = "sh"; const shAlias = shBin;\n'
                'spawnSync(shAlias, ["-c", "python scripts/shell-alias-tool.py build"]);\n'
                'execSync(\'echo "$(cat docs/echo-sub-real.md)" docs/echo-sub-prose.md\');\n'
                '// ignore docs/ls-comment.md\u2028const afterLs = "scripts/ls-tool.py";\n'
                'const winLit = "scripts\\\\win-lit.py";\n'
                'execSync("python scripts\\\\win-exec.py build");\n'
                'execSync("python scripts\\\\new-win-tool.py build");\n',
            )
            _put(root, "tests/feature/entry.test.mjs", 'import "../../scripts/feature/entry.mjs";\n')

            entry = "scripts/feature/entry.mjs"
            test = "tests/feature/entry.test.mjs"
            forward, _, _, _ = build_dependency_graph(root)
            deps = forward[entry]

            for real in (
                "scripts/dyn-idx-tool.py",
                "scripts/unknown-idx-tool.py",
                "scripts/mut-idx-tool.py",
                "scripts/expr-idx-tool.py",
                "scripts/postinc-idx-tool.py",
                "scripts/sh-after-comment.py",
                "scripts/after-huge-num.py",
                "scripts/arr-var-elem.py",
                "scripts/tpl-nested-read.py",
                "docs/pipe-sub-a.md",
                "scripts/cmd-hash-tool.py",
                "docs/tern-var-a.md",
                "docs/tern-var-b.md",
                "scripts/concat-nested-read.py",
                "scripts/spawn-trim-tool.py",
                "scripts/cond-idx-a.py",
                "scripts/cond-idx-b.py",
                "scripts/nested-comma-tool.py",
                "scripts/bracket-arr-tool.py",
                "scripts/exec-aborted-tool.py",
                "scripts/shell-alias-tool.py",
                "scripts/ls-tool.py",
                "scripts/win-lit.py",
                "scripts/win-exec.py",
                "scripts/new-win-tool.py",
                "docs/echo-sub-real.md",
            ):
                self.assertIn(real, deps)
                self.assertEqual(_selected(root, real), {test})

            for fake in ("docs/dyn-unused.md", "scripts/err-aborted-only.py", "scripts/console-arg2-only.py", "scripts/tpl-diag-only.py", "docs/concat-diag-only.md", "docs/bare-error-only.md", "docs/sh-comment-note.md", "docs/echo-sub-prose.md", "docs/ls-comment.md"):
                self.assertNotIn(fake, deps)
                self.assertEqual(_selected(root, fake), set())


class RepoJsPathMentionTests(unittest.TestCase):
    def test_repo_exact_doc_edges(self):
        entry = "tests/lenovo_worker/test_worker_desktop_entry.py"
        cases = {
            "docs/two-host-rollout.md": {entry},
            "docs/two-host-dual-rollout.md": {entry},
            "docs/t-jira-auth.md": set(),
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(_selected(ROOT, path), expected)


if __name__ == "__main__":
    unittest.main()
