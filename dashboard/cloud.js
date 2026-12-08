/* GitHub Pages client: Firebase relay + bounded, device-local IndexedDB recordings. */
(() => {
"use strict";
const MAX_ROWS=100000, MAX_DEVICES=32, AXES=["accel_x","accel_y","accel_z","gyro_x","gyro_y","gyro_z"];
const DEFAULT_DATABASE_URL="https://mlti-imu-default-rtdb.asia-southeast1.firebasedatabase.app";
const devices=new Map(), pendingCommands=new Map(), channels=new Map();
let connected=false, serverOffset=0, lastError="";
let directoryRequest=null, nextDirectoryCheck=0;
let current=null, writeChain=Promise.resolve(), queuedRows=0, exportJob={state:"idle",name:"",error:""};
const dbPromise=new Promise((resolve,reject)=>{
 const request=indexedDB.open("multi-imu:"+location.pathname,1);
 request.onupgradeneeded=()=>{const db=request.result;db.createObjectStore("sessions",{keyPath:"name"});const rows=db.createObjectStore("rows",{keyPath:"id",autoIncrement:true});rows.createIndex("session","session");};
 request.onsuccess=()=>resolve(request.result);request.onerror=()=>reject(request.error);
});
async function transaction(store,mode,work){const db=await dbPromise;return new Promise((resolve,reject)=>{const tx=db.transaction(store,mode);let result;try{result=work(tx.objectStore(store));}catch(error){tx.abort();reject(error);return;}tx.oncomplete=()=>resolve(result?.result);tx.onerror=()=>reject(tx.error);tx.onabort=()=>reject(tx.error||new Error("Local storage transaction aborted"));});}
function safeName(name){return typeof name==="string"&&/^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/.test(name);}
function validId(id){return typeof id==="string"&&/^[0-9a-f]{12}$/.test(id);}
function fail(error){lastError=error.message||String(error);if(current){current.error=lastError;current.ended=Date.now();current.state="stopped";current.duration=sessionDuration();saveSession(current);}}
function saveSession(session){session.updated=Date.now();return transaction("sessions","readwrite",store=>store.put({...session})).catch(error=>{lastError="Browser storage failed: "+error.message;});}
function paused(){return [...devices.values()].some(d=>d.paired&&d.calibrating);}
function sessionDuration(session=current){if(!session)return 0;return ((session.ended||Date.now())-session.started-session.pauseMs-(session.pauseAt?Date.now()-session.pauseAt:0))/1000;}
function endFailedCalibration(device, reason){
 device.calibrating=false;device.calibrationTarget=null;device.calibrationRevision=null;
 const error=new Error(device.device_name+": "+reason);
 if(current&&current.state!=="stopped")fail(error);else lastError=error.message;
}
function updatePause(){
 for(const d of devices.values())if(d.paired&&d.calibrating&&(Date.now()+serverOffset-d.status?.server_received_ms>15000||Date.now()-d.calibrationStartedAt>60000)){
  d.calibrationExpired=true;
  endFailedCalibration(d,"Calibration did not finish or the device went offline. Keep it still, then use Calibrate to retry.");
 }
 if(!current||current.state==="stopped")return;const blocked=paused();if(blocked&&!current.pauseAt){current.pauseAt=Date.now();current.state="paused";}else if(!blocked&&current.pauseAt){current.pauseMs+=Date.now()-current.pauseAt;current.pauseAt=0;current.state="recording";}
}
function record(rows){if(!current||!["recording","paused"].includes(current.state))return;if(paused()){current.paused_samples+=rows.length;return;}rows=rows.filter(row=>current.device_ids.includes(row.device_id));if(!rows.length)return;if(current.rows+queuedRows+rows.length>MAX_ROWS){current.error="The 100,000-row session limit was reached. This session is saved in History; start a new recording.";stopRecording(false);return;}if(queuedRows+rows.length>4000){current.drops+=rows.length;fail(new Error("Local recording queue full; recording stopped to expose data loss."));return;}
 const session=current, records=rows.map(row=>({...row,session:session.name}));queuedRows+=rows.length;
 writeChain=writeChain.then(async()=>{await transaction("rows","readwrite",store=>{for(const row of records)store.add(row);});session.rows+=rows.length;session.duration=sessionDuration(session);await saveSession(session);}).catch(error=>fail(new Error("Browser storage write failed: "+error.message))).finally(()=>{queuedRows-=rows.length;});
}
function device(id){if(!devices.has(id)){if(devices.size>=MAX_DEVICES)throw new Error("At most 32 devices are supported");devices.set(id,{device_id:id,device_name:id,host:"",port:0,state:"DISCOVERED",paired:false,status:null,latest:null,times:[],points:[],missing:0,reboots:0,protocol_errors:0,received:0,queue_drops:0,sampling_missed:0,read_errors:0,lastSeq:null,lastBoot:null,calibrating:false,lastReceipt:0});}return devices.get(id);}
function applyStatus(id,value){try{
 if(!value||value.device_id!==id||!safeName(value.device_name)||!["INITIALIZING","CALIBRATING","STREAMING","ERROR"].includes(value.state))throw new Error("Invalid device status");
 const d=device(id);if(d.lastBoot&&d.lastBoot!==value.boot_id){d.points=[];d.lastSeq=null;d.reboots++;d.calibrating=false;d.calibrationTarget=null;d.calibrationRevision=null;d.calibrationExpired=false;}d.lastBoot=value.boot_id;
 d.status=value;d.device_name=value.device_name;d.host=value.ip||d.host;d.state=value.state;d.error=value.error||"";
 for(const key of ["queue_drops","sampling_missed","read_errors"])d[key]=Number(value[key]||0);
 if(d.paired&&d.calibrating&&value.state==="ERROR"&&value.calibration_retry_required&&(!d.calibrationRevision||value.settings_revision>=d.calibrationRevision)){
  endFailedCalibration(d,d.error||"Calibration stopped after repeated failures. Press Calibrate to retry.");
 }else if(d.paired&&!d.calibrationExpired&&(value.state==="CALIBRATING"||(value.state==="INITIALIZING"&&d.calibrating))){if(!d.calibrating)d.calibrationStartedAt=Date.now();d.calibrating=true;for(const other of devices.values())other.points=[];}else if(value.state==="STREAMING"&&(!d.calibrationTarget||Object.entries(d.calibrationTarget).every(([key,target])=>value.settings?.[key]===target))&&(!d.calibrationRevision||value.settings_revision>=d.calibrationRevision)){d.calibrating=false;d.calibrationTarget=null;d.calibrationRevision=null;d.calibrationExpired=false;}
 updatePause();
 }catch(error){fail(error);}
}
function receiveBatch(id,packet){const d=devices.get(id);if(!d?.paired||!d.status)return;
 try{
 if(!packet||packet.v!==2||packet.device_id!==id||packet.boot_id!==d.status.boot_id||!safeName(packet.device_name)||!Array.isArray(packet.samples)||packet.samples.length>100)throw new Error("Invalid Firebase sample batch");
 const received=Date.now(), output=[];
 for(const row of packet.samples){if(!Array.isArray(row)||row.length!==8||!row.every(Number.isFinite)||!Number.isSafeInteger(row[0])||row[0]<1||!Number.isSafeInteger(row[1])||row[1]<0||row.slice(2,5).some(v=>Math.abs(v)>200)||row.slice(5).some(v=>Math.abs(v)>5000))throw new Error("Invalid sample values");
 if(d.lastSeq!==null&&row[0]<=d.lastSeq)continue;if(d.lastSeq!==null)d.missing+=row[0]-d.lastSeq-1;d.lastSeq=row[0];
 const sample={device_id:id,device_name:packet.device_name,ip:packet.ip||d.host,boot_id:packet.boot_id,sequence:row[0],sample_time_us:row[1],host_received_ms:received,timestamp_ms:packet.time_synced&&Number.isFinite(packet.sent_epoch_ms)&&Number.isFinite(packet.sent_time_us)?Math.round(packet.sent_epoch_ms-(packet.sent_time_us-row[1])/1000):received,time_synced:!!packet.time_synced,calibration_status:"GYRO_BIAS"};AXES.forEach((key,i)=>sample[key]=row[i+2]);d.latest=sample;d.received++;d.lastReceipt=received;d.times.push(received);if(d.times.length>512)d.times.shift();
 if(!paused()){d.points.push([row[1]/1000000,...row.slice(2)]);if(d.points.length>600)d.points.shift();}output.push(sample);
 }record(output);
 }catch(error){d.protocol_errors++;lastError=error.message;}
}
function validKey(code){return typeof code==="string"&&/^[0-9a-f]{32}$/.test(code);}
function privateIP(ip){const parts=String(ip).split("."),n=parts.map(Number);return n.length===4&&n.every((x,i)=>Number.isInteger(x)&&x>=0&&x<=255&&String(x)===parts[i])&&(n[0]===10||(n[0]===172&&n[1]>=16&&n[1]<=31)||(n[0]===192&&n[1]===168)||(n[0]===169&&n[1]===254));}
async function rest(path,method="GET",body,root=""){
 const result=await fetch(DEFAULT_DATABASE_URL+"/"+root+path+".json"+(method==="GET"?(path==="directory"?'?orderBy=%22server_received_ms%22&limitToLast=32':""):"?print=silent"),{method,headers:body===undefined?{}:{"Content-Type":"application/json"},body:body===undefined?undefined:JSON.stringify(body),cache:"no-store",signal:AbortSignal.timeout(8000)});
 if(!result.ok)throw new Error(result.status===401||result.status===403?"Firebase access denied. The project owner must apply the updated database rules.":"Firebase request failed (HTTP "+result.status+")");
 const date=Date.parse(result.headers.get("Date"));if(Number.isFinite(date))serverOffset=date-Date.now();
 return result.status===204?null:result.json();
}
function register(entries){const fresh=new Set(),now=Date.now()+serverOffset;for(const [id,entry] of Object.entries(entries||{})){
 if(!validId(id)||!entry||!safeName(entry.device_name)||!privateIP(entry.ip)||!Number.isFinite(entry.server_received_ms)||now-entry.server_received_ms>15000||entry.server_received_ms-now>5000)continue;
 fresh.add(id);if(channels.has(id))continue;
 if(!devices.has(id)&&devices.size>=MAX_DEVICES)continue;
 const d=device(id);d.device_name=entry.device_name;d.host=entry.ip;d.directory_time=entry.server_received_ms;
}for(const [id,d] of devices)if(!fresh.has(id)&&!d.paired&&!channels.has(id))devices.delete(id);}
function refreshDirectory(force=false){
 if(directoryRequest)return directoryRequest;if(!force&&Date.now()<nextDirectoryCheck)return Promise.resolve();
 directoryRequest=rest("directory").then(entries=>{register(entries);connected=true;}).catch(error=>{if(![...channels.values()].some(c=>c.online))lastError=error.message;throw error;}).finally(()=>{directoryRequest=null;nextDirectoryCheck=Date.now()+5000;});
 return directoryRequest;
}
function writePath(root,path,value){
 const keys=path.split("/").filter(Boolean);if(keys.some(key=>["__proto__","prototype","constructor"].includes(key)))throw new Error("Invalid Firebase event path");
 if(!keys.length)return value;
 if(!root||typeof root!=="object"||Array.isArray(root))root=Object.create(null);
 let node=root;for(const key of keys.slice(0,-1)){if(!Object.hasOwn(node,key)||!node[key]||typeof node[key]!=="object")node[key]=Object.create(null);node=node[key];}
 if(value===null)delete node[keys.at(-1)];else node[keys.at(-1)]=value;return root;
}
function mergeEvent(root,event,patch=false){
 if(!event||typeof event.path!=="string"||!Object.hasOwn(event,"data"))throw new Error("Invalid Firebase event");
 if(!patch)return writePath(root,event.path,event.data);
 if(!event.data||typeof event.data!=="object"||Array.isArray(event.data))throw new Error("Invalid Firebase patch");
 for(const [key,value] of Object.entries(event.data))root=writePath(root,event.path+"/"+key,value);return root;
}
function consume(channel){
 const d=devices.get(channel.id),value=channel.cache?.devices?.[channel.id];if(!d||!value)return;
 if(value.status&&value.status!==d.status)applyStatus(d.device_id,value.status);
 const pending=pendingCommands.get(d.device_id),ack=value.ack;
 if(pending&&ack?.command_id===pending.id){clearTimeout(pending.timer);pendingCommands.delete(d.device_id);ack.ok?pending.resolve():pending.reject(new Error(ack.error||"Device rejected settings"));}
 for(const packet of Object.values(value.stream||{}).filter(p=>p?.boot_id===d.status?.boot_id).sort((a,b)=>a.batch_id-b.batch_id)){
  if(d.lastSeq!==null&&Array.isArray(packet.samples)&&packet.samples.at(-1)?.[0]<=d.lastSeq)continue;receiveBatch(d.device_id,packet);
 }
}
async function configure(id,settings,recalibrate=false){const d=devices.get(id);if(!d?.paired||!d.status?.control_supported)throw new Error("Pair a device running the Firebase firmware first");if(recalibrate&&(!d.status.calibration_supported||!Number.isSafeInteger(d.status.settings_revision)))throw new Error("Update this board to firmware 3.1.0 to enable calibration");if(!safeName(settings.device_name)||![25,50,100,200].includes(settings.sample_rate_hz)||typeof settings.transfer_enabled!=="boolean")throw new Error("Invalid device settings");const pins=[settings.sda_gpio,settings.scl_gpio];if(pins.some(p=>!Number.isInteger(p)||p<0||p>21||(p>=11&&p<=19))||pins[0]===pins[1])throw new Error("Use distinct GPIOs outside reserved GPIO11-19");
 if(pendingCommands.has(id))throw new Error("A command is already in progress");const restart=recalibrate||["sample_rate_hz","sda_gpio","scl_gpio"].some(key=>settings[key]!==d.status.settings[key]);
 const commandId=crypto.getRandomValues(new Uint32Array(1))[0]%2147483646+1;
 const promise=new Promise((resolve,reject)=>{const timer=setTimeout(()=>{pendingCommands.delete(id);reject(new Error("Device did not confirm settings. Inspect its status before retrying."));},18000);pendingCommands.set(id,{id:commandId,resolve,reject,timer});});
 if(restart){d.calibrationTarget=Object.fromEntries(["sample_rate_hz","sda_gpio","scl_gpio"].map(key=>[key,settings[key]]));d.calibrationRevision=recalibrate?d.status.settings_revision+1:null;d.calibrationStartedAt=Date.now();d.calibrationExpired=false;d.calibrating=true;updatePause();for(const item of devices.values())item.points=[];}
 promise.catch(()=>{});
 try{await rest("/devices/"+id+"/command","PUT",{v:1,type:"configure",command_id:commandId,boot_id:d.status.boot_id,expires_ms:Date.now()+serverOffset+15000,settings,...(recalibrate?{calibrate:true}:{})},"collections/"+channels.get(id).key);await promise;}catch(error){const pending=pendingCommands.get(id);if(pending){clearTimeout(pending.timer);pendingCommands.delete(id);pending.resolve();}d.calibrationTarget=null;d.calibrationRevision=null;if(d.status?.state==="STREAMING")d.calibrating=false;updatePause();throw error;}
}
async function startRecording(){if(![...channels.values()].some(channel=>channel.online))throw new Error("Connect your board first");if(current&&current.state!=="stopped")throw new Error("Recording already active");const paired=[...devices.values()].filter(d=>d.paired);if(!paired.length||!paired.some(d=>d.state==="STREAMING"&&d.status?.transfer_enabled!==false))throw new Error("Pair a streaming device first");if(paused())throw new Error("Wait for calibration");
 current={name:"imu_"+new Date().toISOString().replace(/[-:]/g,"").replace("T","_").slice(0,15)+"_"+crypto.randomUUID().slice(0,8)+".csv",owner:"local",started:Date.now(),ended:null,state:"recording",rows:0,drops:0,error:"",pauseAt:0,pauseMs:0,paused_samples:0,device_ids:paired.map(d=>d.device_id),devices:paired.map(d=>({device_id:d.device_id,device_name:d.device_name,ip:d.host,settings:d.status?.settings})),timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,csv_timestamp_source:"device NTP clock mapped to acquisition time; browser receipt fallback",protocol_version:2,software_version:"3.1.0"};
 await saveSession(current);
}
async function stopRecording(download=true){if(!current||current.state==="stopped")return;if(current.pauseAt){current.pauseMs+=Date.now()-current.pauseAt;current.pauseAt=0;}current.ended=Date.now();current.state="stopped";current.duration=sessionDuration();await writeChain;await saveSession(current);}
function stamp(ms){const d=new Date(ms),pad=(n,k=2)=>String(n).padStart(k,"0");return pad(d.getDate())+"-"+pad(d.getMonth()+1)+"-"+d.getFullYear()+" "+pad(d.getHours())+":"+pad(d.getMinutes())+":"+pad(d.getSeconds())+"."+pad(d.getMilliseconds(),3);}
function csv(value){const s=String(value??"");return /[\",\r\n]/.test(s)?'"'+s.replaceAll('"','""')+'"':s;}
async function getSession(name){return transaction("sessions","readonly",store=>store.get(name));}
async function getRows(name){const db=await dbPromise;return new Promise((resolve,reject)=>{const rows=[],tx=db.transaction("rows","readonly"),req=tx.objectStore("rows").index("session").openCursor(IDBKeyRange.only(name));req.onsuccess=()=>{const cursor=req.result;if(cursor){rows.push(cursor.value);cursor.continue();}else resolve(rows);};req.onerror=()=>reject(req.error);});}
window.cloudRecordingResponse=async(name,format="csv")=>{
 await writeChain;const session=await getSession(name);if(!session)throw new Error("Recording not found in this browser");if(session.state!=="stopped")throw new Error("Stop recording first");
 if(format==="metadata")return new Response(JSON.stringify(session,null,2),{headers:{"Content-Type":"application/json"}});
 const rows=await getRows(name);
 if(format==="wide"){
  const ids=session.device_ids,parts=[["timestamp",...ids.flatMap(id=>AXES.map(axis=>axis+"_"+id))].join(",")+"\r\n"];rows.sort((a,b)=>a.host_received_ms-b.host_received_ms);let anchor=null,record={};
  const flush=()=>{if(anchor!==null)parts.push([stamp(anchor),...ids.flatMap(id=>record[id]?AXES.map(axis=>record[id][axis]):Array(6).fill(""))].map(csv).join(",")+"\r\n");anchor=null;record={};};
  for(const row of rows){if(anchor!==null&&(row.host_received_ms-anchor>10||record[row.device_id]))flush();if(anchor===null)anchor=row.host_received_ms;record[row.device_id]=row;}flush();return new Response(new Blob(parts,{type:"text/csv"}));
 }
 const parts=["timestamp,device_name,ip,acc_x,acc_y,acc_z,gyro_x,gyro_y,gyro_z\r\n"];for(const row of rows)parts.push([stamp(row.timestamp_ms??row.host_received_ms),row.device_name,row.ip,...AXES.map(axis=>row[axis])].map(csv).join(",")+"\r\n");return new Response(new Blob(parts,{type:"text/csv"}));
};
async function history(){const sessions=await transaction("sessions","readonly",store=>store.getAll());for(const session of sessions){if(session.state!=="stopped"&&session.name!==current?.name&&Date.now()-(session.updated||session.started)>30000){session.state="stopped";session.ended=session.updated||session.started;session.error="Recovered after the page closed. Only browser-committed rows are available.";await saveSession(session);}}return sessions.sort((a,b)=>b.started-a.started).slice(0,50).map(s=>({name:s.name,started:new Date(s.started).toISOString(),rows:s.rows,duration:s.duration||0,devices:s.devices.map(d=>d.device_name),bytes:0,active:s.state!=="stopped",wide:true,metadata:true,error:s.error||""}));}
function snapshots(){const now=Date.now();return [...devices.values()].map(d=>{const recent=d.times.filter(t=>t>=now-2000),online=channels.get(d.device_id)?.online&&d.status&&now+serverOffset-d.status.server_received_ms<15000;return {...d,points:undefined,times:undefined,state:online?d.state:!d.paired&&now+serverOffset-d.directory_time<15000?"DISCOVERED":"OFFLINE",rate:recent.length>1?(recent.length-1)/Math.max((now-recent[0])/1000,.001):0,latest_age_s:d.lastReceipt?(now-d.lastReceipt)/1000:null};});}
window.cloudApi=async(path,body)=>{
 if(path.startsWith("/api/state")){updatePause();if(!paused())refreshDirectory().catch(()=>{});const id=new URL(path,location.href).searchParams.get("device"),points=paused()?[]:devices.get(id)?.points||[];return{devices:snapshots(),recording:current?{...current,duration:sessionDuration()}: {state:"idle",rows:0,duration:0,drops:0},points,device_points:id==="all"&&!paused()?Object.fromEntries([...devices.values()].filter(d=>d.paired).map(d=>[d.device_id,d.points])):{},plot_boot:devices.get(id)?.lastBoot,calibrating:[...devices.values()].filter(d=>d.paired&&d.calibrating).map(d=>d.device_id),discovering:!!directoryRequest,error:lastError,output_folder:"Saved in this browser on this device",export:exportJob,connected};}
 if(path==="/api/history")return{sessions:await history()};
 if(path==="/api/record"){body.recording?await startRecording():await stopRecording(false);return{ok:true};}
 if(paused()&&!(path==="/api/pair"&&!body.paired))throw new Error("Calibration is in progress");
 if(path==="/api/pair"){
  const d=devices.get(body.device_id);if(!d)throw new Error("Device not found");
  if(body.paired){await connect(body.device_id);}else{d.paired=false;d.calibrating=false;channels.get(d.device_id)?.source?.close();const c=channels.get(d.device_id);if(c){c.source=null;c.online=false;}updatePause();}return{ok:true};
 }
 if(path==="/api/settings"){await configure(body.device_id,body.settings);return{ok:true};}
 if(path==="/api/calibrate"){
  if(!Array.isArray(body.device_ids)||!body.device_ids.length||body.device_ids.length>MAX_DEVICES||new Set(body.device_ids).size!==body.device_ids.length)throw new Error("Select the IMUs to calibrate");
  const targets=body.device_ids.map(id=>devices.get(id));
  if(targets.some(d=>!d?.paired||!channels.get(d.device_id)?.online||!["STREAMING","ERROR"].includes(d.state)||!d.status?.calibration_supported))throw new Error("Select online IMUs running firmware 3.1.0 to calibrate");
  await Promise.all(targets.map(d=>configure(d.device_id,{device_name:d.device_name,sample_rate_hz:d.status.settings.sample_rate_hz,sda_gpio:d.status.settings.sda_gpio,scl_gpio:d.status.settings.scl_gpio,transfer_enabled:d.status.transfer_enabled!==false},true)));return{ok:true};
 }
 if(path==="/api/discover"){await refreshDirectory(true);for(const c of channels.values())if(devices.get(c.id)?.paired&&!c.source)await openChannel(c);return{ok:true};}
 if(path==="/api/manual"){await connect(body.endpoint);return{ok:true};}
 throw new Error("Unknown action");
};
function remember(){localStorage.setItem("multi-imu-devices",JSON.stringify([...channels.values()].map(c=>({id:c.id,key:c.key}))));}
async function openChannel(channel){
 const d=device(channel.id);channel.source?.close();channel.source=null;channel.online=false;
 channel.cache=await rest("","GET",undefined,"collections/"+channel.key);
 d.paired=true;consume(channel);
 const source=new EventSource(DEFAULT_DATABASE_URL+"/collections/"+channel.key+".json");channel.source=source;
 for(const type of ["put","patch"])source.addEventListener(type,event=>{
  if(channel.source!==source)return;
  try{if(event.data.length>1024*1024)throw new Error("Device stream exceeds supported size");channel.cache=mergeEvent(channel.cache,JSON.parse(event.data),type==="patch");channel.online=true;connected=true;lastError="";consume(channel);}
  catch(error){source.close();channel.online=false;fail(error);}
 });
 source.onopen=()=>{channel.online=true;connected=true;};source.onerror=()=>{channel.online=false;lastError="A Firebase stream was interrupted; reconnecting automatically.";};
 source.addEventListener("cancel",()=>{source.close();channel.source=null;channel.online=false;fail(new Error("Firebase access denied. The project database rules need updating."));});
}
function pairOnLAN(host,expectedId){return new Promise((resolve,reject)=>{
 let socket;try{socket=new WebSocket("ws://"+host+":81/pair");}catch(error){reject(new Error("Allow local-network access in a current Chrome, Edge or Brave browser to connect this ESP."));return;}
 const timer=setTimeout(()=>{socket.close();reject(new Error("ESP pairing timed out. Use its IP address and allow the browser's local-network permission."));},12000);
 socket.onopen=()=>socket.send("pair");socket.onerror=()=>{clearTimeout(timer);socket.close();reject(new Error("Cannot reach this ESP. Check its IP, the same Wi-Fi network, browser local-network permission and firmware 3.0.0."));};
 socket.onmessage=event=>{try{if(typeof event.data!=="string"||event.data.length>512)throw new Error("Invalid device reply");const info=JSON.parse(event.data);if(!validId(info.device_id)||!validKey(info.channel_key)||!safeName(info.device_name)||!privateIP(info.ip)||(expectedId&&info.device_id!==expectedId))throw new Error("Device identity did not match");clearTimeout(timer);socket.close();resolve(info);}catch(error){clearTimeout(timer);socket.close();reject(error);}};
});}
async function connect(endpoint){
 if(current&&current.state!=="stopped")throw new Error("Stop recording before connecting another device");
 const input=String(endpoint||"").trim().toLowerCase(),id=validId(input)?input:validId(input.replaceAll(":",""))?input.replaceAll(":",""):null;
 if(!id&&!privateIP(input))throw new Error("Enter an ESP's IP address or 12-character device ID");
 let d=id?devices.get(id):[...devices.values()].find(item=>item.host===input);
 const saved=d&&channels.get(d.device_id);if(saved){if(!saved.source||!saved.online)await openChannel(saved);d.paired=true;return;}
 const info=await pairOnLAN(id?(d?.host||"imu-"+id+".local"):input,id);
 if(!devices.has(info.device_id)&&devices.size>=MAX_DEVICES){const removable=[...devices.values()].find(item=>!item.paired);if(removable)devices.delete(removable.device_id);}
 d=device(info.device_id);d.device_name=info.device_name;d.host=info.ip;
 const channel={id:info.device_id,key:info.channel_key,online:false,source:null,cache:null};channels.set(channel.id,channel);remember();await openChannel(channel);
}
window.addEventListener("beforeunload",event=>{if(current&&current.state!=="stopped"){event.preventDefault();event.returnValue="";}});
try{const saved=JSON.parse(localStorage.getItem("multi-imu-devices")||"[]");if(Array.isArray(saved))for(const item of saved.slice(0,MAX_DEVICES))if(validId(item.id)&&validKey(item.key)){const channel={id:item.id,key:item.key,online:false,source:null,cache:null};channels.set(item.id,channel);openChannel(channel).catch(error=>lastError=error.message);}}catch{lastError="Saved device connections could not be restored";}
refreshDirectory(true).catch(()=>{});
window.cloudTesting={stamp,csv,validId,safeName,validKey,privateIP,mergeEvent,receiveBatch,applyStatus,device,connect,configure,history,stopRecording};
})();
