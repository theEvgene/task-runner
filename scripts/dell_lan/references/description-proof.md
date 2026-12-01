# MR description proof (t-gitlab era)

The Dell writer reads the description file as raw bytes, validates strict
UTF-8, and binds its byte count and SHA-256 into the MAC-bound request. Lenovo
re-reads the file without newline translation and requires both facts to match
before branch import/push. A missing, replaced, undecodable, or legacy
request without those integrity fields is refused at the request stage; a path
alone is not proof.

MR writes run through `t-gitlab create-mr`/`set-draft`, which re-read the
single MR and require exact equality with the full input text before
reporting verified. The retired combined driver and its direct identity
capture are gone; branch-only receipts carry no MR identity, and MR state
is verified separately via `t-gitlab overview` readbacks.
