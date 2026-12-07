/* Run with Node: node tests/test_cloud.js. No Firebase credentials or network required. */
(async () => {
"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm");
const source=fs.readFileSync("dashboard/cloud.js","utf8"),rules=JSON.parse(fs.readFileSync("firebase.rules.json","utf8")).rules;
const code="a1b2c3d4".repeat(4),id="020000000001",other="020000000002",boot="1234567890abcdef";
const settings={device_name:"imu-01",sample_rate_hz:50,sda_gpio:1,scl_gpio:10,transfer_enabled:true};
function status(device=id,state="STREAMING",rate=50){return{device_id:device,device_name:"imu-01",boot_id:boot,ip:"192.168.1.10",state,server_received_ms:Date.now(),control_supported:true,settings:{...settings,sample_rate_hz:rate}};}
function batch(device=id,seq=1,batchId=1){return{v:2,device_id:device,device_name:"imu-01",boot_id:boot,batch_id:batchId,samples:[[seq,seq*20000,1,2,9.8,0,0,0]]};}
let initial={registry:{[id]:{device_name:"imu-01"},[other]:{device_name:"imu-02"}},devices:{[id]:{status:status(),stream:{1:batch()}},[other]:{status:status(other),stream:{1:batch(other)}}}};
const saved=new Map(),requests=[],streams=[],sessions=new Map(),rows=[];
let httpStatus=200;
class EventSourceMock{
 constructor(url){this.url=url;this.listeners={};streams.push(this);}
 addEventListener(type,handler){this.listeners[type]=handler;}
 emit(type,value){this.listeners[type]({data:JSON.stringify(value)});}
 close(){this.closed=true;}
}
const db={transaction(name){const tx={objectStore(){return{
 put(value){sessions.set(value.name,structuredClone(value));return{result:value.name};},
 getAll(){return{result:[...sessions.values()].map(value=>structuredClone(value))};},
 add(value){rows.push(structuredClone(value));return{result:rows.length};}
 };}};queueMicrotask(()=>tx.oncomplete?.());return tx;}};
const context={console,URL,Date,Intl,Map,Promise,Uint32Array,AbortSignal,queueMicrotask,setTimeout,clearTimeout,
 crypto:{getRandomValues(array){array[0]=12345;return array;},randomUUID(){return"12345678-abcd-1234-abcd-123456789000";}},
 location:{href:"https://example.test/Multi-IMU/",pathname:"/Multi-IMU/"},
 window:{addEventListener(){}},EventSource:EventSourceMock,
 localStorage:{getItem:key=>saved.get(key)||null,setItem:(key,value)=>saved.set(key,value)},
 indexedDB:{open(){const req={};queueMicrotask(()=>{req.result=db;req.onsuccess();});return req;}},
 fetch:async(url,options)=>{requests.push({url,...options});return{ok:httpStatus===200,status:options.method==="GET"?httpStatus:204,headers:{get:()=>null},json:async()=>structuredClone(initial)};}
};
vm.runInNewContext(source,context,{filename:"dashboard/cloud.js"});
const api=context.window.cloudApi,t=context.window.cloudTesting;
assert(t.validCode(t.normalizeCode(" A1B2C3D4-".repeat(4))));
for(const bad of ["",null,"123456","../devices",code+"a"])assert.equal(t.validCode(bad),false);
await assert.rejects(()=>t.connect("../bad"),/pairing code/);
assert.equal(requests.length,0);
await t.connect(code);
assert.equal(requests.length,1);
assert.equal(requests[0].method,"GET");
assert(requests[0].url.endsWith("/collections/"+code+".json"));
assert.equal(saved.get("multi-imu-pairing"),code);
let state=await api("/api/state?device="+id);
assert.equal(state.devices.length,2);assert(state.devices.every(d=>d.paired));assert.equal(state.points.length,1);
assert(!/signIn|firebase-auth|cloud-password|cloud-email|apiKey/.test(source));

let tree=t.mergeEvent(null,{path:"/",data:{devices:{}}});
tree=t.mergeEvent(tree,{path:"/",data:{["devices/"+id+"/status"]:status()}},true);
assert.equal(tree.devices[id].status.device_id,id);
tree=t.mergeEvent(tree,{path:"/devices/"+id+"/status",data:null});assert.equal(tree.devices[id].status,undefined);
assert.throws(()=>t.mergeEvent({}, {path:"/__proto__/polluted",data:true}),/Invalid/);
assert.throws(()=>t.mergeEvent({}, {path:"/",data:[]},true),/Invalid/);

await api("/api/record",{recording:true});
const configure=t.configure(id,{...settings,sample_rate_hz:100});
const command=JSON.parse(requests.at(-1).body);
assert(requests.at(-1).url.endsWith("/devices/"+id+"/command.json?print=silent"));
assert.equal(requests.at(-1).method,"PUT");assert.equal(command.settings.sample_rate_hz,100);
const stream=streams.at(-1);
stream.emit("put",{path:"/devices/"+id+"/status",data:status()});
state=await api("/api/state?device="+id);assert.equal(state.calibrating.length,1);assert.equal(state.recording.state,"paused");
stream.emit("patch",{path:"/",data:{["devices/"+other+"/stream/2"]:batch(other,2,2),["devices/"+id+"/status"]:status(id,"CALIBRATING",100)}});
state=await api("/api/state?device="+other);assert.equal(state.points.length,0);assert.equal(state.recording.rows,0);
await assert.rejects(()=>api("/api/settings",{}),/Calibration/);
stream.emit("put",{path:"/devices/"+id+"/ack",data:{command_id:command.command_id,ok:true}});
await configure;
state=await api("/api/state");assert.equal(state.calibrating.length,1);
stream.emit("patch",{path:"/",data:{["devices/"+id+"/status"]:status(id,"STREAMING",100),["devices/"+id+"/stream/2"]:batch(id,2,2)}});
await new Promise(resolve=>setTimeout(resolve,0));
state=await api("/api/state?device="+id);assert.equal(state.calibrating.length,0);assert.equal(state.recording.state,"recording");assert.equal(state.recording.rows,1);
stream.emit("put",{path:"/devices/"+id+"/stream/2",data:batch(id,2,2)});
await new Promise(resolve=>setTimeout(resolve,0));
state=await api("/api/state");assert.equal(state.recording.rows,1);assert.equal(rows.length,1);
assert(state.recording.paused_samples>=1);
await t.stopRecording(false);
const history=await api("/api/history");assert.equal(history.sessions.length,1);assert.equal(history.sessions[0].rows,1);

stream.onerror();state=await api("/api/state");assert.equal(state.connected,false);
stream.emit("put",{path:"/devices/"+id+"/stream/3",data:batch(id,3,3)});
state=await api("/api/state");assert.equal(state.connected,true);assert.equal(state.error,"");
const rebooted={...status(),boot_id:"fedcba0987654321"};
stream.emit("put",{path:"/devices/"+id+"/status",data:rebooted});
state=await api("/api/state?device="+id);assert.equal(state.devices.find(d=>d.device_id===id).reboots,1);assert.equal(state.devices.find(d=>d.device_id===id).protocol_errors,0);
httpStatus=401;await assert.rejects(()=>t.connect(code),/access denied/);httpStatus=200;
assert.equal(t.stamp(new Date(2026,11,7,12,34,56,789).getTime()),"07-12-2026 12:34:56.789");
assert.equal(t.csv('imu,"one"'),'"imu,""one"""');
assert.equal(rules[".read"],false);assert.equal(rules[".write"],false);
assert.equal(rules.collections[".read"],undefined);assert.equal(rules.collections[".write"],undefined);
assert.equal(rules.collections.$code[".read"],"$code.matches(/^[0-9a-f]{32}$/)");
assert.equal(rules.collections.$code[".write"],rules.collections.$code[".read"]);
console.log("Cloud checks passed: direct REST, live events, pairing validation, multi-device graphs, calibration pause/resume, command ACK, recording deduplication, reconnect, reboot, access denial and closed database root.");
})().catch(error=>{console.error(error);throw error;});
