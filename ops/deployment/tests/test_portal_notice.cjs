"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const dom = new Map();
const sandbox = vm.createContext({document: {getElementById(id) {
    if (!dom.has(id)) dom.set(id, {addEventListener() {}});
    return dom.get(id);
}}, setInterval() {}});
vm.runInContext(fs.readFileSync(path.join(__dirname, "../portal/app.js"), "utf8"), sandbox);
const feedback = sandbox.operatorFeedback;
const context = sandbox.submissionContext;
const old = "sha256:" + "a".repeat(64), next = "sha256:" + "b".repeat(64);
const idle = {active: {digest: old}, busy:false, transaction:null, drain_marker:false,
    blocked:[], last_success_epoch:10, last_rollback_epoch:5, events:[{seq:4,digest:next,event:"OPERATOR_REJECTED"}]};
const request = context({action:"continue",digest:next}, idle);
const event = (name, seq=5, digest=next) => ({seq,digest,event:name});

test("202 and historical errors are not deployment success or current failure", () => {
    assert.match(feedback(request,idle,true).message,/Queued/);
    assert.match(feedback(request,idle,false).message,/not yet confirmed/);
});
test("busy shows progress even before the ledger catches up", () => {
    assert.match(feedback(request,{...idle,busy:true},false).message,/progress/);
});
test("confirmed state succeeds with missing best-effort event", () => {
    assert.equal(feedback(request,{...idle,active:{digest:next},last_success_epoch:11},false).cls,"ok");
});
test("new slot with committed transaction or closed admission is not success", () => {
    const h={...idle,active:{digest:next},last_success_epoch:11};
    assert.notEqual(feedback(request,{...h,transaction:{phase:"committed"}},false).cls,"ok");
    assert.notEqual(feedback(request,{...h,drain_marker:true},false).cls,"ok");
});
test("unrelated and historical events do not establish outcome", () => {
    const h={...idle,events:[event("OPERATOR_REJECTED",4),event("OPERATOR_REJECTED",6,old)]};
    assert.match(feedback(request,h,false).message,/not yet confirmed/);
});
test("current failure is visible and Teams failure is not deployment failure", () => {
    assert.equal(feedback(request,{...idle,events:[event("OPERATOR_REJECTED")]},false).cls,"bad");
    assert.match(feedback(request,{...idle,events:[event("TEAMS_NOTIFICATION_FAILED")]},false).message,/not yet confirmed/);
});
test("rollback is failure for deployment, success for explicit recovery", () => {
    const h={...idle,blocked:[next],last_rollback_epoch:6};
    assert.equal(feedback(request,h,false).cls,"bad");
    assert.equal(feedback({...request,action:"recover"},h,false).cls,"ok");
});
test("fresh rendered notice replaces queued with observed result", () => {
    sandbox.testRequest=request;
    sandbox.testHost={...idle,active:{digest:next},last_success_epoch:11};
    vm.runInContext("submitted=testRequest; announce('Queued'); updateOperatorNotice(testHost);",sandbox);
    assert.match(dom.get("notice").textContent,/completed successfully/);
    assert.equal(dom.get("notice").className,"notice ok");
});
