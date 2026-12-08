/* Run from the project root with Node. No real network or device is used. */
(async()=>{
"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm");
const source=fs.readFileSync("dashboard/cloud.js","utf8"),rules=JSON.parse(fs.readFileSync("firebase.rules.json","utf8")).rules;
const ids=["020000000001","020000000002"],keys=["a1".repeat(16),"b2".repeat(16)],boot="0123456789abcdef";
const settings={device_name:"imu-01",sample_rate_hz:50,sda_gpio:1,scl_gpio:10,transfer_enabled:true};
let clock=Date.now();class ClockDate extends Date{static now(){return clock;}}
function status(index=0,state="STREAMING",rate=50){return{v:1,device_id:ids[index],device_name:"imu-0"+(index+1),boot_id:boot,ip:"192.168.1."+(10+index),state,server_received_ms:clock,control_supported:true,calibration_supported:true,settings_revision:0,settings:{...settings,sample_rate_hz:rate}};}
function batch(index=0,seq=1){return{v:2,device_id:ids[index],device_name:"imu-0"+(index+1),boot_id:boot,batch_id:seq,time_synced:true,sent_time_us:1000000,sent_epoch_ms:1765100000000,samples:[[seq,seq*20000,1,2,9.8,0,0,0]]};}
const initial={registry:{},devices:Object.fromEntries(ids.map((id,index)=>[id,{status:status(index),stream:{1:batch(index)}}]))};
const directory=Object.fromEntries(ids.map((id,index)=>[id,{device_name:"imu-0"+(index+1),ip:"192.168.1."+(10+index),server_received_ms:Date.now()}]));
const saved=new Map(),requests=[],streams=[],sessions=new Map(),rows=[];let badIdentity=false;
class Socket{
 constructor(url){this.url=url;queueMicrotask(()=>this.onopen());}
 send(value){assert.equal(value,"pair");const index=this.url.includes(".11:")?1:0;queueMicrotask(()=>this.onmessage({data:JSON.stringify({v:1,device_id:badIdentity?"ffffffffffff":ids[index],device_name:"imu-0"+(index+1),ip:"192.168.1."+(10+index),channel_key:keys[index]})}));}
 close(){this.closed=true;}
}
class Events{
 constructor(url){this.url=url;this.listeners={};streams.push(this);queueMicrotask(()=>this.onopen?.());}
 addEventListener(type,handler){this.listeners[type]=handler;}emit(type,value){this.listeners[type]({data:JSON.stringify(value)});}close(){this.closed=true;}
}
const db={transaction(){const tx={abort(){this.onabort?.();},objectStore(){return{
 put(value){sessions.set(value.name,structuredClone(value));return{result:value.name};},
 get(name){return{result:structuredClone(sessions.get(name))};},getAll(){return{result:[...sessions.values()].map(x=>structuredClone(x))};},
 add(value){rows.push(structuredClone(value));return{result:rows.length};},
 index(){return{openCursor(name){const req={},list=rows.filter(row=>row.session===name);let index=0;const step=()=>{req.result=index<list.length?{value:list[index],continue(){index++;queueMicrotask(step);}}:null;req.onsuccess();};queueMicrotask(step);return req;}};}
 };}};queueMicrotask(()=>tx.oncomplete?.());return tx;}};
const context={console,URL,Blob,Response,Date:ClockDate,Intl,Map,Promise,Uint32Array,AbortSignal,queueMicrotask,setTimeout,clearTimeout,
 crypto:{getRandomValues(array){array[0]=Math.floor(Math.random()*100000)+1;return array;},randomUUID(){return"12345678-abcd-1234-abcd-123456789000";}},
 location:{href:"https://example.test/Multi-IMU/",pathname:"/Multi-IMU/"},window:{addEventListener(){}},WebSocket:Socket,EventSource:Events,IDBKeyRange:{only:value=>value},
 localStorage:{getItem:key=>saved.get(key)||null,setItem:(key,value)=>saved.set(key,value)},
 indexedDB:{open(){const req={};queueMicrotask(()=>{req.result=db;req.onsuccess();});return req;}},
 fetch:async(url,options={})=>{requests.push({url,...options});const data=new URL(url).pathname==="/directory.json"?directory:initial;return{ok:true,status:options.method==="GET"?200:204,headers:{get:()=>null},json:async()=>structuredClone(data)};}
};
vm.runInNewContext(source,context,{filename:"dashboard/cloud.js"});const api=context.window.cloudApi,t=context.window.cloudTesting;
await new Promise(resolve=>setTimeout(resolve,0));
assert.equal((await api("/api/state")).devices.filter(d=>!d.paired&&d.state==="DISCOVERED").length,2);
assert(t.privateIP("192.168.1.10"));assert(t.privateIP("10.0.0.1"));assert(!t.privateIP("8.8.8.8"));assert(!t.privateIP("192.168.1.999"));
await assert.rejects(()=>t.connect("https://attacker.test"),/IP address/);
await api("/api/manual",{endpoint:ids[0]});await api("/api/manual",{endpoint:"192.168.1.11"});
let state=await api("/api/state?device=all");assert.equal(state.devices.filter(d=>d.paired).length,2);assert.equal(Object.keys(state.device_points).length,2);
assert(!JSON.stringify(state).includes(keys[0]));assert(!JSON.stringify(state).includes(keys[1]));
assert.equal(JSON.parse(saved.get("multi-imu-devices")).length,2);
assert(!/signIn|firebase-auth|cloud-password|cloud-email/.test(source));
await api("/api/record",{recording:true});
const configure=t.configure(ids[0],{...settings,sample_rate_hz:100}),command=JSON.parse(requests.at(-1).body);
assert.equal(requests.at(-1).method,"PUT");assert(requests.at(-1).url.includes("/collections/"+keys[0]+"/devices/"+ids[0]+"/command.json"));
streams[0].emit("put",{path:"/devices/"+ids[0]+"/status",data:status()});
state=await api("/api/state?device=all");assert.equal(state.recording.state,"paused");assert.equal(Object.keys(state.device_points).length,0);
streams[1].emit("put",{path:"/devices/"+ids[1]+"/stream/2",data:batch(1,2)});
streams[0].emit("put",{path:"/devices/"+ids[0]+"/status",data:status(0,"CALIBRATING",100)});
streams[0].emit("put",{path:"/devices/"+ids[0]+"/ack",data:{command_id:command.command_id,ok:true}});await configure;
state=await api("/api/state");assert.equal(state.calibrating.length,1);
streams[0].emit("patch",{path:"/",data:{["devices/"+ids[0]+"/status"]:status(0,"STREAMING",100),["devices/"+ids[0]+"/stream/2"]:batch(0,2)}});
await new Promise(resolve=>setTimeout(resolve,0));
streams[0].emit("put",{path:"/devices/"+ids[0]+"/stream/3",data:batch(0,3)});
await new Promise(resolve=>setTimeout(resolve,0));
state=await api("/api/state");assert.equal(state.recording.rows,2);assert.equal(state.calibrating.length,0);
streams[0].emit("put",{path:"/devices/"+ids[0]+"/stream/3",data:batch(0,3)});
await api("/api/record",{recording:false});state=await api("/api/state");assert.equal(state.recording.rows,2);
const csv=await(await context.window.cloudRecordingResponse(state.recording.name)).text(),lines=csv.trim().split("\r\n");
assert.equal(lines[0],"timestamp,device_name,ip,acc_x,acc_y,acc_z,gyro_x,gyro_y,gyro_z");assert.equal(lines.length,3);assert(lines[1].split(",")[0].endsWith(".040"));assert(lines[2].split(",")[0].endsWith(".060"));
assert.equal((await api("/api/history")).sessions.length,1);
assert.equal((await(await context.window.cloudRecordingResponse(state.recording.name,"metadata")).json()).rows,2);
const calibration=api("/api/calibrate",{device_ids:[ids[0]]}),calibrationCommand=JSON.parse(requests.at(-1).body);
assert.equal(calibrationCommand.calibrate,true);assert.equal(calibrationCommand.settings.sample_rate_hz,100);assert.equal(calibrationCommand.settings.sda_gpio,1);assert.equal(calibrationCommand.settings.scl_gpio,10);
streams[0].emit("put",{path:"/devices/"+ids[0]+"/status",data:status(0,"STREAMING",100)});
assert.equal((await api("/api/state")).calibrating.length,1);
streams[0].emit("put",{path:"/devices/"+ids[0]+"/ack",data:{command_id:calibrationCommand.command_id,ok:true}});await calibration;
streams[0].emit("put",{path:"/devices/"+ids[0]+"/status",data:{...status(0,"STREAMING",100),settings_revision:1}});
assert.equal((await api("/api/state")).calibrating.length,0);
const putCount=requests.filter(r=>r.method==="PUT").length;t.applyStatus(ids[1],{...status(1),calibration_supported:false});
await assert.rejects(()=>api("/api/calibrate",{device_ids:ids}),/3.1.0/);assert.equal(requests.filter(r=>r.method==="PUT").length,putCount);
streams[0].onerror();state=await api("/api/state");assert.equal(state.devices.find(d=>d.device_id===ids[0]).state,"OFFLINE");
streams[0].emit("put",{path:"/devices/"+ids[0]+"/stream/4",data:batch(0,4)});state=await api("/api/state");assert.equal(state.devices.find(d=>d.device_id===ids[0]).state,"STREAMING");
badIdentity=true;await assert.rejects(()=>t.connect("020000000003"),/identity/);
assert.throws(()=>t.mergeEvent({}, {path:"/__proto__/polluted",data:true}),/Invalid/);
assert.equal(rules[".read"],false);assert.equal(rules[".write"],false);assert.equal(rules.collections[".read"],undefined);
assert(!JSON.stringify(rules).includes("numChildren"));
assert(!t.privateIP("10.0..1"));assert(!t.privateIP("010.0.0.1"));
assert.match(rules.collections.$code.devices.$device.stream.$slot.samples.$index[".validate"],/hasChildren/);
assert(requests.every(request=>request.url.startsWith("https://")));assert(requests.every(request=>!request.url.includes("/api/")));
const third="020000000003",directoryReads=()=>requests.filter(r=>new URL(r.url).pathname==="/directory.json").length;
directory[third]={device_name:"imu-03",ip:"192.168.1.12",server_received_ms:clock+5001};clock+=5001;
const beforeRefresh=directoryReads();await api("/api/state");await api("/api/state");
await new Promise(resolve=>setTimeout(resolve,0));state=await api("/api/state");
assert.equal(directoryReads(),beforeRefresh+1);assert.equal(state.devices.find(d=>d.device_id===third).state,"DISCOVERED");
assert.equal(state.devices.find(d=>d.device_id===third).paired,false);
assert.equal(state.devices.filter(d=>d.paired).length,2);
clock+=16000;await api("/api/state");await new Promise(resolve=>setTimeout(resolve,0));state=await api("/api/state");
assert(!state.devices.some(d=>d.device_id===third));assert.equal(state.devices.filter(d=>d.paired).length,2);
await api("/api/pair",{device_id:ids[0],paired:false});const streamCount=streams.length;
await api("/api/discover");assert.equal(streams.length,streamCount);assert.equal((await api("/api/state")).devices.find(d=>d.device_id===ids[0]).paired,false);
t.applyStatus(ids[1],status(1,"CALIBRATING"));clock+=5001;const beforeCalibration=directoryReads();await api("/api/state");assert.equal(directoryReads(),beforeCalibration);
t.applyStatus(ids[1],status(1,"STREAMING"));
await api("/api/record",{recording:true});t.applyStatus(ids[1],status(1,"CALIBRATING"));
clock+=16000;state=await api("/api/state");assert.equal(state.calibrating.length,0);assert.equal(state.recording.state,"stopped");assert.match(state.recording.error,/calibration.*offline/i);
t.device(ids[1]).calibrating=true;t.device(ids[1]).calibrationRevision=10;t.applyStatus(ids[1],{...status(1),boot_id:"newboot",settings_revision:0});assert.equal((await api("/api/state")).calibrating.length,0);
await api("/api/record",{recording:true});
t.applyStatus(ids[1],{...status(1,"CALIBRATING"),boot_id:"newboot"});
assert.equal((await api("/api/state")).recording.state,"paused");
t.applyStatus(ids[1],{...status(1,"ERROR"),boot_id:"newboot",calibration_retry_required:true,error:"Accelerometer readings varied too much"});
state=await api("/api/state");assert.equal(state.calibrating.length,0);assert.equal(state.recording.state,"stopped");assert.match(state.recording.error,/Accelerometer readings varied too much/);
console.log("Cloud checks passed: LAN pairing/identity checks, private Firebase streams, two devices, calibration pause, command ACK, deduplication, millisecond acquisition timestamps, browser history, CSV/metadata export, reconnect and closed database root.");
console.log("Discovery checks passed: unpaired boards appear automatically, requests are shared, stale hints expire, paired boards remain, refresh preserves disconnection, calibration pauses discovery.");
})().catch(error=>{console.error(error);throw error;});
