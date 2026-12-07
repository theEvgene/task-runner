"""Remediation additions to the canonical command schema."""

PROFILE = [
    {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
    {"name": "--expected-sha", "type": "string", "required": True, "help": "Exact approved MR head SHA"},
    {"name": "--profile-file", "type": "string", "required": True, "help": "Required-check profile JSON"},
    {"name": "--profile-sha256", "type": "string", "help": "Expected profile digest"},
]
REMEDIATION_SPECS = [
    {"name": "remediation-overview", "kind": "read", "supports_plan": True,
     "summary": "Read pinned blockers and bounded exact-version remediation decision templates",
     "options": PROFILE},
    {"name": "remediate-mr", "kind": "write", "supports_plan": True,
     "summary": "Retry explicitly safe jobs with current approval; refuse non-atomic discussion resolution and verify readiness",
     "constraints": ["maximum 20 decisions", "at most one retry per selected job", "no merge or approval mutation",
                     "discussion resolution is refused until GitLab proves an atomic conditional write",
                     "unknown writes recover their original child op-id", "profile and decisions are pinned"],
     "options": [*PROFILE,
         {"name": "--decisions-file", "type": "string", "required": True, "help": "t-gitlab-remediation/1 reviewed decisions JSON"},
         {"name": "--decisions-sha256", "type": "string", "help": "Expected decision file digest"},
     ]},
]
APPROVAL = [
    {"name": "--require-approval", "type": "boolean", "help": "Require current approval and exact remediation guards"},
    {"name": "--expected-sha", "type": "string", "help": "Approved MR SHA; required with --require-approval"},
]
RESOLVE_GUARDS = [
    {**APPROVAL[0], "help": "Request guarded resolution; refuses because GitLab cannot condition the write on the discussion digest"},
    APPROVAL[1],
    {"name": "--discussion-sha256", "type": "string", "help": "Reviewed discussion digest; GitLab does not offer a conditional write using it"},
]
RETRY_GUARDS = [*APPROVAL,
    {"name": "--expected-pipeline-id", "type": "integer", "help": "Pipeline of the reviewed retry decision"},
    {"name": "--safe-to-retry", "type": "boolean", "help": "Explicit confirmation that repeating this exact job is safe"},
]
