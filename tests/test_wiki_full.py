import base64
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import rsa

from scripts.wiki_full import receive


class WikiExport(unittest.TestCase):
    def test_roundtrip(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = key.public_key().public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)
        with tempfile.TemporaryDirectory() as root:
            pem = Path(root, "key")
            pem.write_bytes(key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8,
                                              ser.NoEncryption()))
            for field in ("html", "storage"):
                blob = Path(root, field)
                out = blob.with_suffix(".txt")
                cmd = ["node", "--input-type=module", "-e", """
import { exportWiki } from './scripts/wiki-full.mjs';
import assert from 'node:assert/strict';
const [field, spki, output] = process.argv.slice(1);
const grant = ['9','7','8'];
const read = (ids, opts) => {
  assert.deepEqual(ids, grant);
  assert.deepEqual(opts, {htmlFallback:true, page:2});
  return [{id:'7', title:'Title', [field]: '<ul><li>abc</li></ul>' +
    '<table><tr><th>A</th><td>B</td></tr></table>' + 'x'.repeat(100000) + 'Я'}];
};
let reads = 0;
const run = (...ids) => exportWiki(() => grant, (...args) => {
  reads++;
  return read(...args);
}, ['2', spki, output, ...ids]);
await assert.rejects(run());
await assert.rejects(run('9'));
assert.equal(reads, 0);
console.log(await run('7'));
await assert.rejects(run('7'), {code:'EEXIST'});
""", field, base64.b64encode(public).decode(), str(blob)]
                digest = subprocess.check_output(cmd, cwd=Path(__file__).resolve().parents[1],
                                                 text=True).strip()
                data = blob.read_bytes()
                self.assertEqual(digest, hashlib.sha256(data).hexdigest())
                for sha, page in [(digest, "9"), ("bad", "7")]:
                    with self.assertRaises(ValueError):
                        receive(blob, sha, page, pem, out)
                receive(blob, digest, "7", pem, out)
                self.assertEqual(out.read_text("utf8"), "Title\n\n- abc\nA\tB\t\n" + "x"*100000 + "Я")
                with self.assertRaises(FileExistsError):
                    receive(blob, digest, "7", pem, out)
                damaged = data[:-1] + bytes([data[-1] ^ 1])
                blob.write_bytes(damaged)
                with self.assertRaises(InvalidTag):
                    receive(blob, hashlib.sha256(damaged).hexdigest(), "7", pem, out)
