import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { createSessionManager, ManagedAuthError } from "../../scripts/t-jira-auth-core.mjs";
import { JiraTransport } from "../../scripts/jira_protocol/protocol.mjs";
import { operationStore } from "../../scripts/t-jira-store.mjs";

test("restore HTTP login after a committed comment loses its readback; resume same operation without another POST", async t=>{
  const root=mkdtempSync(join(tmpdir(),"jira-auth-recovery-"));
  t.after(()=>rmSync(root,{recursive:true,force:true}));
  let saved, authorized=true, comment, writes=0, logins=0;
  const response=(value,status=200)=>new Response(JSON.stringify(value),{status,headers:{"content-type":"application/json"}});
  const manager=()=>createSessionManager({
    vault:{load:()=>saved,save:x=>{saved=x;},clear:()=>{saved=null;},invalidate:id=>{if(saved?.id===id)saved=null;},exclusive:fn=>fn()},
    epoch:()=>"worker",binding:"fixture",account:"fixture",
    provider:async()=>{authorized=true;logins++;return {cookie:"fixture=synthetic"};},
    verify:async options=>(await new JiraTransport(options).request({path:"/rest/api/2/myself"})).payload.active===true,
    fetchImpl:async(url,opts)=>{
      if(!authorized)return new Response(null,{status:401});
      if(url.pathname==="/rest/api/2/myself")return response({active:true});
      if(url.pathname.endsWith("/comment")){
        if(opts.method==="POST"){writes++;comment={id:"77",body:JSON.parse(opts.body).body};authorized=false;return response({id:"77"},201);}
        return response({startAt:0,total:comment?1:0,comments:comment?[comment]:[]});
      }
      return response({key:"LEL-1",fields:{summary:"fixture"}});
    },
  });
  const factory=()=>new JiraTransport(manager().options()), store=operationStore(root,{executor:"managed"}), id="auth-recovery";
  await manager().login();
  const plan=await store.planComment(id,{issueKey:"LEL-1",fragments:[{type:"text",text:"fixture"}]});
  assert.equal(plan.executor,"managed");
  const transport=factory();
  const result=await store.confirm(id,plan.confirmation,transport);
  assert.equal(result.state,"Unknown");assert.equal(transport.authRequired,true);assert.equal(writes,1);
  assert.equal((await store.status(id)).state,"Unknown");
  await assert.rejects(store.resume(id,factory),e=>e instanceof ManagedAuthError&&e.code==="JIRA_AUTH_REQUIRED");
  assert.equal(writes,1);
  await manager().login();
  const restored=await store.resume(id,factory);
  assert.equal(restored.state,"Completed");assert.equal(restored.commentId,"77");assert.equal(writes,1);assert.equal(logins,2);
  assert.equal((await store.resume(id,factory)).state,"Completed");assert.equal(writes,1);
});
