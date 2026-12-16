"""JS selector edges: real string inputs only, not comments or prose."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from affected_tests import build_dependency_graph, select_affected  # noqa: E402


def put(root: Path, path: str, text: str = "") -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


class JsPathMentionSelectionTests(unittest.TestCase):
    def test_comments_and_prose_do_not_add_edges_but_real_inputs_do(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in (
                "docs/a.md",
                "docs/b.md",
                "docs/comment-line.md",
                "docs/comment-block.md",
                "docs/prose.md",
                "docs/wrapped.md",
                "docs/url.md",
                "docs/regex-after.md",
                "docs/help-url.md",
                "docs/tpl-expr.md",
                "docs/tpl-nested.md",
                "docs/tpl-prose.md",
                "docs/if-regex.md",
                "docs/tpl-cmd-comment.md",
                "docs/postfix-div.md",
                "docs/block-regex.md",
                "docs/obj-div.md",
                "docs/prop-div.md",
                "docs/opt-prop-div.md",
                "docs/of-div.md",
                "docs/for-of-regex.md",
                "docs/tpl-path.md",
                "docs/tpl-path-prose.md",
                "docs/div-regex.md",
                "docs/tpl-div.md",
                "docs/interp-prose.md",
                "docs/interp-doc-prose.md",
                "docs/node-prose.md",
                "docs/node-flag-prose.md",
                "docs/unused-help.md",
                "docs/regex-exec-prose.md",
                "docs/comment-dot-exec.md",
                "docs/py-c-prose.md",
                "docs/outer-tpl-prose.md",
                "docs/echo-prose.md",
                "docs/echo-bare.md",
                "docs/echo-amp-prose.md",
                "docs/echo-chain-prose.md",
                "docs/tab-decl-prose.md",
                "docs/echo-sub-prose.md",
                "docs/other-scope.md",
                "docs/git-prose.md",
                "docs/git-diff-prose.md",
                "docs/git-diff-doc.md",
                "docs/py-mod-doc.md",
                "docs/py-mod-stored.json",
            ):
                put(root, path, "# doc\n")
            put(root, "scripts/tool.py", "TOOL = 1\n")
            put(root, "scripts/build-tool.py", "BUILD_TOOL = 1\n")
            put(root, "scripts/arr-build-tool.py", "ARR_BUILD = 1\n")
            put(root, "scripts/for-of-build-tool.py", "FOR_OF_BUILD = 1\n")
            put(root, "scripts/indexed-tool.py", "INDEXED = 1\n")
            put(root, "scripts/sh-c-tool.py", "SH_C = 1\n")
            put(root, "scripts/sh-c-tpl-tool.py", "SH_C_TPL = 1\n")
            put(root, "scripts/bash-lc-tool.py", "BASH_LC = 1\n")
            put(root, "scripts/sh-c-var-tool.py", "SH_C_VAR = 1\n")
            put(root, "scripts/sh-args-var-tool.py", "SH_ARGS_VAR = 1\n")
            put(root, "scripts/cp-exec-tool.py", "CP_EXEC = 1\n")
            put(root, "scripts/req-exec-tool.py", "REQ_EXEC = 1\n")
            put(root, "scripts/scoped-tool.py", "SCOPED = 1\n")
            put(root, "scripts/alias-exec-tool.py", "ALIAS_EXEC = 1\n")
            put(root, "scripts/alias-spawn-tool.py", "ALIAS_SPAWN = 1\n")
            put(root, "scripts/inner-tpl-tool.py", "INNER_TPL = 1\n")
            put(root, "scripts/reassigned-tool.py", "REASSIGNED = 1\n")
            put(root, "scripts/nested-sh-tool.py", "NESTED_SH = 1\n")
            put(root, "scripts/cond-a-tool.py", "COND_A = 1\n")
            put(root, "scripts/cond-b-tool.py", "COND_B = 1\n")
            put(root, "scripts/sh-cond-a.py", "SH_COND_A = 1\n")
            put(root, "scripts/sh-cond-b.py", "SH_COND_B = 1\n")
            put(root, "scripts/win-amp-tool.py", "WIN_AMP = 1\n")
            put(root, "scripts/paren-tool.py", "PAREN = 1\n")
            put(root, "scripts/nl-tool.py", "NL_TOOL = 1\n")
            put(root, "scripts/branch-a.py", "BRANCH_A = 1\n")
            put(root, "scripts/branch-b.py", "BRANCH_B = 1\n")
            put(root, "scripts/chain-tool.py", "CHAIN = 1\n")
            put(root, "scripts/braceless-a.py", "BRACELESS_A = 1\n")
            put(root, "scripts/braceless-b.py", "BRACELESS_B = 1\n")
            put(root, "scripts/ifelse-a.py", "IFELSE_A = 1\n")
            put(root, "scripts/ifelse-b.py", "IFELSE_B = 1\n")
            put(root, "scripts/fn-cond-a.py", "FN_COND_A = 1\n")
            put(root, "scripts/fn-cond-b.py", "FN_COND_B = 1\n")
            put(root, "scripts/var-alias-tool.py", "VAR_ALIAS = 1\n")
            put(root, "scripts/trim-tool.py", "TRIM = 1\n")
            put(root, "scripts/nested-if-a.py", "NESTED_IF_A = 1\n")
            put(root, "scripts/nested-if-b.py", "NESTED_IF_B = 1\n")
            put(root, "scripts/sh-idx-tool.py", "SH_IDX = 1\n")
            put(root, "scripts/late-tool.py", "LATE = 1\n")
            put(root, "scripts/multi-tern-a.py", "MULTI_TERN_A = 1\n")
            put(root, "scripts/multi-tern-b.py", "MULTI_TERN_B = 1\n")
            put(root, "scripts/after-fn-init.py", "AFTER_FN_INIT = 1\n")
            put(root, "scripts/after-fn-tool.py", "AFTER_FN = 1\n")
            put(root, "scripts/tern-var-a.py", "TERN_VAR_A = 1\n")
            put(root, "scripts/tern-var-b.py", "TERN_VAR_B = 1\n")
            put(root, "scripts/shell-alias-tool.py", "SHELL_ALIAS = 1\n")
            put(root, "docs/default-regex.md", "# default regex\n")
            put(root, "scripts/err-flag-only.py", "ERR_FLAG = 1\n")
            put(root, "docs/echo-dq-subshell.md", "# dq subshell\n")
            put(root, "docs/echo-subshell.md", "# subshell\n")
            put(root, "scripts/spawn-hook.js", "export const spawnHook = 1;\n")
            put(root, "scripts/py-prose-only.py", "PY_PROSE = 1\n")
            put(root, "scripts/direct-tool.py", "DIRECT = 1\n")
            put(root, "scripts/direct-err-only.py", "DIRECT_ERR = 1\n")
            put(root, "scripts/tpl-tool.py", "TPL_TOOL = 1\n")
            put(root, "scripts/root-arg-tool.py", "ROOT_ARG = 1\n")
            put(root, "scripts/exe-tool.py", "EXE_TOOL = 1\n")
            put(root, "scripts/py-launcher-tool.py", "PY_LAUNCHER = 1\n")
            put(root, "scripts/interp-tool.py", "INTERP_TOOL = 1\n")
            put(root, "scripts/interp-flagval-tool.py", "INTERP_FLAGVAL = 1\n")
            put(root, "scripts/diag-only.py", "DIAG_ONLY = 1\n")
            put(root, "scripts/quoted-tool.py", "QUOTED = 1\n")
            put(root, "scripts/url-helper-tool.mjs", "export const u = 1;\n")
            put(root, "scripts/hook.js", "export const hook = 1;\n")
            put(root, "scripts/flag-only-hook.js", "export const fh = 1;\n")
            put(root, "scripts/bak-only.py", "BAK = 1\n")
            put(root, "scripts/feature/dep.mjs", "export const dep = 1;\n")
            put(root, "scripts/feature/entry.mjs",
                '// See docs/comment-line.md for details.\n'
                '/* Block comment docs/comment-block.md */\n'
                'import "./dep.mjs";\n'
                'const script = (name) => new URL(`scripts/${name}`, root);\n'
                'script("url-helper-tool.mjs");\n'
                'const q = /"/; readFileSync("docs/regex-after.md");\n'
                'if (ok) /"/.test(s); readFileSync("docs/if-regex.md");\n'
                'if (ok) {} /"/.test(s); readFileSync("docs/block-regex.md"); const o = {} / readFileSync("docs/obj-div.md").length;\n'
                'const divRegex = count / /"/.test(s); readFileSync("docs/div-regex.md");\n'
                'const tplDiv = `${count}` / readFileSync("docs/tpl-div.md").length;\n'
                'const ratio = count++ / readFileSync("docs/postfix-div.md").length;\n'
                'const propRatio = stats.return / readFileSync("docs/prop-div.md").length;\n'
                'const optPropRatio = stats?.return / readFileSync("docs/opt-prop-div.md").length;\n'
                'const of = 42; const ofDiv = of / readFileSync("docs/of-div.md").length;\n'
                'for (const x of /"/.exec(s)) readFileSync("docs/for-of-regex.md");\n'
                'const tplRead = readFileSync(`${root}/docs/tpl-path.md`, "utf8");\n'
                'const tplHelp = `see ${root}/docs/tpl-path-prose.md for details`;\n'
                'const errMsg = `${label} see docs/interp-prose.md for details`;\n'
                'const docErr = `${label} docs/interp-doc-prose.md is missing`;\n'
                'const diagErr = `${label} scripts/diag-only.py is missing`;\n'
                'const directErr = new Error("scripts/direct-err-only.py is missing");\n'
                'const pyProseErr = new Error("Python scripts/py-prose-only.py is missing");\n'
                'const nodeErr = "Node could not load docs/node-prose.md for details";\n'
                'const nodeFlagErr = new Error("Node failed to load docs/node-flag-prose.md --mode=fast");\n'
                'const gitErr = new Error("Git could not read docs/git-prose.md");\n'
                'const gitDiffErr = new Error("Git diff failed for docs/git-diff-prose.md");\n'
                'const gitCmd = "git diff -- docs/git-diff-doc.md";\n'
                'const pyModCmd = execSync("python -m json.tool docs/py-mod-doc.md");\n'
                'const storedPyMod = "python -m json.tool docs/py-mod-stored.json";\n'
                'const buildCmd = "python scripts/build-tool.py build"; execSync(buildCmd);\n'
                'const arrCmds = ["python scripts/arr-build-tool.py build"]; execSync(arrCmds[0]);\n'
                'for (const loopCmd of ["python scripts/for-of-build-tool.py build"]) execSync(loopCmd);\n'
                'const help = "try new URL(\'docs/help-url.md\', import.meta.url)";\n'
                'const tpl = `value ${readFileSync("docs/tpl-expr.md")}`;\n'
                'const nested = `outer ${`inner ${readFileSync("docs/tpl-nested.md")}`}`;\n'
                'const plainTpl = `see docs/tpl-prose.md for details`;\n'
                'const tplCmd = `python scripts/tpl-tool.py ${x /* docs/tpl-cmd-comment.md */}`;\n'
                'const rootArgCmd = `python ${root}/scripts/root-arg-tool.py --check`;\n'
                'const directCmd = "./scripts/direct-tool.py --check";\n'
                'const exeCmd = "python.exe scripts/exe-tool.py --check";\n'
                'const pyCmd = "py -3 scripts/py-launcher-tool.py --check";\n'
                'const interpCmd = `${python} scripts/interp-tool.py --check`;\n'
                'const interpFlagValCmd = `${python} scripts/interp-flagval-tool.py --mode fast`;\n'
                'const quotedCmd = "python \\"scripts/quoted-tool.py\\" --check";\n'
                'const optCmd = "node --require=./scripts/hook.js app.js";\n'
                'spawnSync("node", ["--require=./scripts/spawn-hook.js", "app.js"]);\n'
                'spawnSync("sh", ["-c", "python scripts/sh-c-tool.py build"]);\n'
                'spawnSync("sh", ["-c", `python scripts/sh-c-tpl-tool.py build ${mode}`]);\n'
                'spawnSync("bash", ["-lc", "python scripts/bash-lc-tool.py build"]);\n'
                'const shVarCmd = "python scripts/sh-c-var-tool.py build";\n'
                'spawnSync("sh", ["-c", shVarCmd]);\n'
                'const shArgs = ["-c", "python scripts/sh-args-var-tool.py build"];\n'
                'spawnSync("sh", shArgs);\n'
                'spawnSync("python", ["-c", "print(\'see docs/py-c-prose.md\')"]);\n'
                'const rxMatch = /foo/.exec("see docs/regex-exec-prose.md");\n'
                'const rxMatch2 = /foo/. /* c */ exec("see docs/comment-dot-exec.md");\n'
                'import * as cp from "node:child_process";\n'
                'cp.exec("python scripts/cp-exec-tool.py build");\n'
                'require("node:child_process").exec("python scripts/req-exec-tool.py build");\n'
                'function scopeA() { const scopedCmd = "python scripts/scoped-tool.py build"; execSync(scopedCmd); }\n'
                'function scopeB() { const scopedCmd = "see docs/other-scope.md"; return scopedCmd; }\n'
                'import { execSync as run, spawnSync as runSpawn } from "node:child_process";\n'
                'run("python scripts/alias-exec-tool.py build");\n'
                'runSpawn("sh", ["-c", "python scripts/alias-spawn-tool.py build"]);\n'
                'const tplScopeCmd = "see docs/outer-tpl-prose.md";\n'
                'function runTpl() { const tplScopeCmd = "python scripts/inner-tpl-tool.py build"; return `${execSync(tplScopeCmd)}`; }\n'
                'let reassCmd = "see docs/echo-prose.md";\n'
                'reassCmd = "python scripts/reassigned-tool.py build";\n'
                'execSync(reassCmd);\n'
                'execSync(\'echo "see docs/echo-prose.md"\');\n'
                'execSync("sh -c \'python scripts/nested-sh-tool.py build\'");\n'
                'execSync(ok ? "python scripts/cond-a-tool.py build" : "python scripts/cond-b-tool.py build");\n'
                'execSync("echo docs/echo-bare.md");\n'
                'execSync("echo $(cat docs/echo-subshell.md)");\n'
                'execSync("echo hi & python scripts/win-amp-tool.py build");\n'
                'execSync(("python scripts/paren-tool.py build"));\n'
                'execSync("echo hi\\npython scripts/nl-tool.py build");\n'
                'execSync(\'echo "a & b" docs/echo-amp-prose.md\');\n'
                'let branchCmd = "python scripts/branch-a.py build";\n'
                'if (ok) { branchCmd = "python scripts/branch-b.py build"; }\n'
                'execSync(branchCmd);\n'
                'execSync("echo docs/echo-chain-prose.md && python scripts/chain-tool.py build");\n'
                'let bracelessCmd = "python scripts/braceless-a.py build";\n'
                'if (ok) bracelessCmd = "python scripts/braceless-b.py build";\n'
                'execSync(bracelessCmd);\n'
                'let ifelseCmd;\n'
                'if (ok) { ifelseCmd = "python scripts/ifelse-a.py build"; } else { ifelseCmd = "python scripts/ifelse-b.py build"; }\n'
                'execSync(ifelseCmd);\n'
                'execSync(isReady() ? "python scripts/fn-cond-a.py build" : "python scripts/fn-cond-b.py build");\n'
                'const origCmd = "python scripts/var-alias-tool.py build";\n'
                'const aliasCmd = origCmd;\n'
                'execSync(aliasCmd);\n'
                'const trimCmd = " python scripts/trim-tool.py build ";\n'
                'execSync(trimCmd.trim());\n'
                'let nestedIfCmd = "python scripts/nested-if-a.py build";\n'
                'if (isReady()) nestedIfCmd = "python scripts/nested-if-b.py build";\n'
                'if (ok) { const\tnestedIfCmd = "see docs/tab-decl-prose.md"; }\n'
                'execSync(nestedIfCmd);\n'
                'const shIdxCmds = ["python scripts/sh-idx-tool.py build"];\n'
                'spawnSync("sh", ["-c", shIdxCmds[0]]);\n'
                'function runLater() { execSync(lateCmd); }\n'
                'const lateCmd = "python scripts/late-tool.py build";\n'
                'runLater();\n'
                'export default /"/;\n'
                'const afterDefaultRe = readFileSync("docs/default-regex.md", "utf8");\n'
                'const multiTern = ok\n'
                '  ? "python scripts/multi-tern-a.py build"\n'
                '  : "python scripts/multi-tern-b.py build";\n'
                'execSync(multiTern);\n'
                'let afterFnCmd = "python scripts/after-fn-init.py build";\n'
                'function unrelatedHelper() { return 1; }\n'
                'if (ok) { afterFnCmd = "python scripts/after-fn-tool.py build"; }\n'
                'execSync(afterFnCmd);\n'
                'const ternVarA = "python scripts/tern-var-a.py build";\n'
                'const ternVarB = "python scripts/tern-var-b.py build";\n'
                'execSync(ok ? ternVarA : ternVarB);\n'
                'const shBin = "sh"; const shAlias = shBin;\n'
                'spawnSync(shAlias, ["-c", "python scripts/shell-alias-tool.py build"]);\n'
                'execSync(\'echo "$(cat docs/echo-dq-subshell.md)" docs/echo-sub-prose.md\');\n'
                'const errFlag = new Error("Python scripts/err-flag-only.py --check failed");\n'
                'execSync(\'echo "$(cat docs/echo-dq-subshell.md)"\');\n'
                'spawnSync("sh", ["-c", ok ? "python scripts/sh-cond-a.py build" : "python scripts/sh-cond-b.py build"]);\n'
                'const idxCmds = ["python scripts/indexed-tool.py build", "see docs/unused-help.md"];\n'
                'execSync(idxCmds[0]);\n'
                'const flagOnlyCmd = "node --require=./scripts/flag-only-hook.js --test";\n'
                'const bakCmd = "python scripts/bak-only.py.bak";\n'
                'const origin = "https://example.invalid/docs/url.md";\n'
                'const glob = "/* docs/url.md */"; const read = () => readFileSync("docs/a.md", "utf8");\n'
                'export const url = () => new URL("docs/b.md", import.meta.url);\n'
                'export const prose = "see docs/prose.md for details";\n'
                'export const wrapped = "prefix docs/wrapped.md suffix";\n'
                'export const command = "python scripts/tool.py --check";\n')
            put(root, "tests/feature/entry.test.mjs",
                'import "../../scripts/feature/entry.mjs";\n')

            entry = "scripts/feature/entry.mjs"
            test = "tests/feature/entry.test.mjs"
            forward, _, _, _ = build_dependency_graph(root)
            deps = forward[entry]
            expected_real = (
                "scripts/feature/dep.mjs", "docs/a.md", "docs/b.md",
                "docs/regex-after.md", "docs/if-regex.md",
                "docs/block-regex.md", "docs/obj-div.md",
                "docs/div-regex.md", "docs/tpl-div.md",
                "docs/postfix-div.md", "docs/prop-div.md",
                "docs/opt-prop-div.md", "docs/of-div.md",
                "docs/for-of-regex.md", "docs/tpl-path.md",
                "docs/tpl-expr.md", "docs/tpl-nested.md",
                "docs/git-diff-doc.md", "docs/py-mod-doc.md",
                "docs/py-mod-stored.json", "scripts/tool.py",
                "scripts/build-tool.py", "scripts/arr-build-tool.py",
                "scripts/for-of-build-tool.py", "scripts/direct-tool.py",
                "scripts/tpl-tool.py", "scripts/root-arg-tool.py",
                "scripts/exe-tool.py", "scripts/py-launcher-tool.py",
                "scripts/interp-tool.py", "scripts/interp-flagval-tool.py",
                "scripts/quoted-tool.py", "scripts/url-helper-tool.mjs",
                "scripts/hook.js", "scripts/flag-only-hook.js",
                "scripts/spawn-hook.js", "scripts/indexed-tool.py",
                "scripts/sh-c-tool.py", "scripts/sh-c-tpl-tool.py", "scripts/bash-lc-tool.py", "scripts/sh-c-var-tool.py", "scripts/sh-args-var-tool.py",
                "scripts/cp-exec-tool.py", "scripts/req-exec-tool.py", "scripts/scoped-tool.py",
                "scripts/alias-exec-tool.py", "scripts/alias-spawn-tool.py", "scripts/inner-tpl-tool.py", "scripts/reassigned-tool.py", "scripts/nested-sh-tool.py", "scripts/cond-a-tool.py", "scripts/cond-b-tool.py", "scripts/sh-cond-a.py", "scripts/sh-cond-b.py", "scripts/win-amp-tool.py", "scripts/paren-tool.py", "scripts/nl-tool.py", "scripts/branch-a.py", "scripts/branch-b.py", "scripts/chain-tool.py", "scripts/braceless-a.py", "scripts/braceless-b.py", "scripts/ifelse-a.py", "scripts/ifelse-b.py", "scripts/fn-cond-a.py", "scripts/fn-cond-b.py", "scripts/var-alias-tool.py", "scripts/trim-tool.py", "scripts/nested-if-a.py", "scripts/nested-if-b.py", "scripts/sh-idx-tool.py", "scripts/late-tool.py", "scripts/multi-tern-a.py", "scripts/multi-tern-b.py", "scripts/after-fn-init.py", "scripts/after-fn-tool.py", "scripts/tern-var-a.py", "scripts/tern-var-b.py", "scripts/shell-alias-tool.py", "docs/default-regex.md", "docs/echo-subshell.md", "docs/echo-dq-subshell.md",
            )
            expected_fake = (
                "docs/comment-line.md", "docs/comment-block.md",
                "docs/prose.md", "docs/wrapped.md", "docs/url.md",
                "docs/help-url.md", "docs/tpl-prose.md",
                "docs/tpl-path-prose.md", "docs/interp-prose.md",
                "docs/interp-doc-prose.md", "docs/node-prose.md",
                "docs/node-flag-prose.md", "docs/unused-help.md", "docs/regex-exec-prose.md", "docs/comment-dot-exec.md", "docs/py-c-prose.md", "docs/outer-tpl-prose.md", "docs/echo-prose.md", "docs/echo-bare.md", "docs/echo-amp-prose.md", "docs/echo-chain-prose.md", "docs/tab-decl-prose.md", "docs/echo-sub-prose.md", "docs/other-scope.md", "docs/git-prose.md",
                "docs/git-diff-prose.md", "docs/tpl-cmd-comment.md",
                "scripts/bak-only.py", "scripts/diag-only.py",
                "scripts/direct-err-only.py", "scripts/py-prose-only.py", "scripts/err-flag-only.py",
            )
            for real in expected_real:
                self.assertIn(real, deps)
            for fake in expected_fake:
                self.assertNotIn(fake, deps)

            def selected(path):
                plan = select_affected(root, [path])
                return {f for suite in plan["selected_suites"] for f in suite["test_files"]}

            for real in expected_real:
                with self.subTest(path=real):
                    self.assertEqual(selected(real), {test})
            for fake in expected_fake:
                with self.subTest(path=fake):
                    self.assertEqual(selected(fake), set())


if __name__ == "__main__":
    unittest.main()
