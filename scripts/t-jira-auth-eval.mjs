// Explicit, offline agent journey; no real login, vault, credentials or network.
import { readFileSync } from "node:fs";
import { createSessionManager } from "./t-jira-auth-core.mjs";
import { JiraTransport, JiraAmbiguousOutcome } from "./jira_protocol/protocol.mjs";
const SCHEMA = "t-jira-auth-eval/1";
if (process.argv.includes("--help")) {
  console.log("node scripts/t-jira-auth-eval.mjs [prior-eval.json]");
} else {
  let saved, authorized = true, writes = 0, calls = 0, verified = 0;
  const manager = () => createSessionManager({
    vault: {load:()=>saved,save:x=>{saved=x;},clear:()=>{saved=null;},invalidate:id=>{if(saved?.id===id)saved=null;},exclusive:fn=>fn()},
    epoch:()=>"fixture",binding:"fixture",account:"fixture",
    provider:async()=>{authorized=true;return {cookie:"fixture=synthetic"};},
    verify:async options=>(await new JiraTransport(options).request({path:"/rest/api/2/myself"})).payload.active===true,
    fetchImpl:async (_url,opts)=>{
      if(opts.method==="POST"){writes++;authorized=false;return new Response(null,{status:401});}
      if(!authorized)return new Response(null,{status:401});
      return new Response(JSON.stringify({active:true,written:writes===1}),{status:200});
    },
  });
  try {
    calls++; if((await manager().login()).verified) verified++;
    calls++; if((await manager().check()).verified) verified++;
    calls++;
    try { await new JiraTransport(manager().options()).request({method:"POST",path:"/rest/api/2/issue/LEL-1/comment",mutation:true}); }
    catch(e){if(e instanceof JiraAmbiguousOutcome && e.code==="JIRA_AUTH_REQUIRED")verified++;}
    calls++; if((await manager().login()).verified)verified++;
    calls++; if((await new JiraTransport(manager().options()).request({path:"/rest/api/2/issue/LEL-1/comment"})).payload.written && writes===1)verified++;
  } catch { /* Count unverified steps; no raw provider or transport output. */ }
  const result={schema:SCHEMA,steps:5,verified,calls,writes,recoveryPassed:verified===5&&writes===1,expectedCalls:5};
  if(process.argv[2]){
    try {
      const prior=JSON.parse(readFileSync(process.argv[2],"utf8"));
      if(prior.schema!==SCHEMA || ![prior.verified,prior.calls,prior.writes].every(Number.isInteger))throw Error();
      result.baseline={verifiedDelta:verified-prior.verified,callsDelta:calls-prior.calls,writesDelta:writes-prior.writes};
    } catch {result.baseline={error:"invalid-baseline"};process.exitCode=2;}
  }
  console.log(JSON.stringify(result));
  if(!result.recoveryPassed && !process.exitCode)process.exitCode=1;
}
