import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, existsSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";

const CLI = fileURLToPath(new URL("../../scripts/t-jira.mjs", import.meta.url));
function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), "jira-auth-cli-"));
  t.after(() => rmSync(dir, {recursive:true,force:true}));
  const log = join(dir,"log.jsonl");
  const env = {...process.env, LOCALAPPDATA:dir, T_JIRA_HTTP_AUTH:"managed", T_JIRA_AUTH_CONFIG:join(dir,"missing.json"),
    T_JIRA_LOCAL:"0", JIRA_PROTOCOL_TEST_MODE:"0", T_JIRA_LOG_FILE:log, T_JIRA_STATE_DIR:join(dir,"state"),
    T_JIRA_LEGACY_SESSION_COOKIE:"JSESSIONID=synthetic-secret"};
  const call = (args, extra = {}) => {
    const p = spawnSync(process.execPath,[CLI,...args],{env:{...env,...extra},encoding:"utf8",timeout:30000});
    assert.equal(p.error,undefined);
    assert.ok(!(p.stdout+p.stderr).includes("synthetic-secret"));
    return {code:p.status,body:JSON.parse(p.stdout)};
  };
  return {call,log,dir};
}
test("managed help is offline and does not touch the provider, state or log", t=>{
  const f=fixture(t);
  const {code,body}=f.call(["--help","--json"]);
  assert.equal(code,0);
  for(const name of ["auth-login","auth-check","auth-close"])assert.ok(body.commands[name]);
  assert.ok(body.workflows.some(x=>x.name==="managed-http-login"));
  assert.equal(existsSync(f.log),false);assert.equal(existsSync(join(f.dir,"state")),false);
  assert.equal(f.call(["validate","--target-command","auth-login"]).code,0);
});
test("Dell bridge refuses login/close before queue discovery; missing local profile fails closed",t=>{
  const f=fixture(t);
  for(const command of ["auth-login","auth-close"]){
    const result=f.call([command,"--mode","bridge"]);
    assert.notEqual(result.code,0);assert.equal(result.body.error.code,"JIRA_AUTH_LOCAL_ONLY");
    assert.equal(result.body.next_actions[0].kind,"operator");
  }
  const check=f.call(["auth-check","--mode","lenovo-local"]);
  assert.notEqual(check.code,0);assert.equal(check.body.error.code,"JIRA_AUTH_CONFIG");
  assert.deepEqual(check.body.next_actions, [{
    kind: "operator",
    reason: check.body.hint,
  }]);
  assert.match(check.body.hint, /managed-auth profile/);
  assert.ok(!readFileSync(f.log,"utf8").includes("synthetic-secret"));
  assert.equal(existsSync(join(f.dir,"state")),false);
});

test("managed login-required receipt survives the existing signed bridge route",t=>{
  const f=fixture(t), config=join(f.dir,"bridge.json"), log=join(f.dir,"stub.jsonl");
  const stub=fileURLToPath(new URL("./fixtures/stub-bridge.mjs",import.meta.url));
  writeFileSync(config,JSON.stringify({schema:"task-runner/lan-bridge-config/1",
    queue_dir:join(f.dir,"queue"),key_file:join(f.dir,"key.bin"),key_format:"raw",dell_python:process.execPath,
    lenovo_jira_working_dir:"C:\\lenovo\\skills\\t-jira",jira_instance:"jira3.tcsbank.ru",wait_seconds:1,poll_seconds:0.1}));
  const next_actions=[{kind:"operator",argv:["auth-login","--mode","lenovo-local"]}];
  const receipt={ok:false,error:{code:"JIRA_AUTH_REQUIRED",message:"Managed Jira login required"},next_actions};
  const response={exit:0,body:{ok:true,job_id:"__JOB_ID__",payload:{id:"__JOB_ID__",status:"completed",
    exit_code:1,stdout:JSON.stringify(receipt),stderr:"",timed_out:false,output_truncated:false}}};
  const result=f.call(["auth-check","--mode","bridge"],{T_JIRA_BRIDGE_CONFIG:config,
    T_JIRA_BRIDGE_HELPER:stub,T_JIRA_BRIDGE_STATE_DIR:join(f.dir,"bridge-state"),STUB_LOG:log,STUB_RESPONSE:JSON.stringify(response)});
  assert.equal(result.code,1);assert.equal(result.body.error.code,"JIRA_AUTH_REQUIRED");
  assert.deepEqual(result.body.next_actions,next_actions);
  const request=JSON.parse(readFileSync(log,"utf8").trim());
  assert.deepEqual(request.logical.slice(-3),["auth-check","--mode","lenovo-local"]);
  assert.ok(!JSON.stringify(request).includes("synthetic-secret"));
});


test("loopback fixture mode cannot enter the real managed auth lifecycle", t=>{
  const f=fixture(t);
  for(const command of ["auth-login","auth-check","auth-close"]){
    const result=f.call([command,"--mode","lenovo-local"],{JIRA_PROTOCOL_TEST_MODE:"1"});
    assert.notEqual(result.code,0);
    assert.equal(result.body.error.code,"JIRA_AUTH_CONFIG");
    assert.match(result.body.error.message,/Explicit managed HTTP mode/);
  }
});
