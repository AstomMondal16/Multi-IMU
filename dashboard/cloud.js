/* GitHub Pages client: Firebase relay + bounded, device-local IndexedDB recordings. */
(() => {
"use strict";
const MAX_ROWS=100000, MAX_DEVICES=32, AXES=["accel_x","accel_y","accel_z","gyro_x","gyro_y","gyro_z"];
const FIREBASE_CONFIG=Object.freeze({
 apiKey:"AIzaSyA1e33k9axzsI4BMjuI9Ow6hOHPq98yaQE",
 authDomain:"mlti-imu.firebaseapp.com",
 databaseURL:"https://mlti-imu-default-rtdb.asia-southeast1.firebasedatabase.app",
 projectId:"mlti-imu",
 storageBucket:"mlti-imu.firebasestorage.app",
 messagingSenderId:"810110283672",
 appId:"1:810110283672:web:90b02599496550f29fc5ed",
 measurementId:"G-QTSP18M00Y"
});
const DEFAULT_DATABASE_URL=FIREBASE_CONFIG.databaseURL;
const devices=new Map(), unsubscribers=new Map(), pendingCommands=new Map();
let sdk, auth, database, user, prefix="", connected=false, serverOffset=0, lastError="";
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
function sessionDuration(){if(!current)return 0;return ((current.ended||Date.now())-current.started-current.pauseMs-(current.pauseAt?Date.now()-current.pauseAt:0))/1000;}
function updatePause(){if(!current||current.state==="stopped")return;const blocked=paused();if(blocked&&!current.pauseAt){current.pauseAt=Date.now();current.state="paused";}else if(!blocked&&current.pauseAt){current.pauseMs+=Date.now()-current.pauseAt;current.pauseAt=0;current.state="recording";}}
function record(rows){if(!current||!["recording","paused"].includes(current.state))return;if(paused()){current.paused_samples+=rows.length;return;}rows=rows.filter(row=>current.device_ids.includes(row.device_id));if(!rows.length)return;if(current.rows+queuedRows+rows.length>MAX_ROWS){current.error="The 100,000-row session limit was reached. This session is saved in History; start a new recording.";stopRecording(false);return;}if(queuedRows+rows.length>4000){current.drops+=rows.length;fail(new Error("Local recording queue full; recording stopped to expose data loss."));return;}
 const session=current, records=rows.map(row=>({...row,session:session.name}));queuedRows+=rows.length;
 writeChain=writeChain.then(async()=>{await transaction("rows","readwrite",store=>{for(const row of records)store.add(row);});session.rows+=rows.length;session.duration=sessionDuration();await saveSession(session);}).catch(error=>fail(new Error("Browser storage write failed: "+error.message))).finally(()=>{queuedRows-=rows.length;});
}
function device(id){if(!devices.has(id)){if(devices.size>=MAX_DEVICES)throw new Error("At most 32 devices are supported");devices.set(id,{device_id:id,device_name:id,host:"",port:0,state:"DISCOVERED",paired:false,status:null,latest:null,times:[],points:[],missing:0,reboots:0,protocol_errors:0,received:0,queue_drops:0,sampling_missed:0,read_errors:0,lastSeq:null,lastBoot:null,calibrating:false,lastReceipt:0});}return devices.get(id);}
function applyStatus(id,value){try{
 if(!value||value.device_id!==id||!safeName(value.device_name)||!["INITIALIZING","CALIBRATING","STREAMING","ERROR"].includes(value.state))throw new Error("Invalid device status");
 const d=device(id);if(d.lastBoot&&d.lastBoot!==value.boot_id){d.points=[];d.lastSeq=null;d.reboots++;}d.lastBoot=value.boot_id;
 d.status=value;d.device_name=value.device_name;d.host=value.ip||d.host;d.state=value.state;d.error=value.error||"";
 for(const key of ["queue_drops","sampling_missed","read_errors"])d[key]=Number(value[key]||0);
 if(d.paired&&(value.state==="CALIBRATING"||(value.state==="INITIALIZING"&&d.calibrating))){d.calibrating=true;for(const other of devices.values())other.points=[];}else if(value.state==="STREAMING")d.calibrating=false;
 updatePause();
 }catch(error){fail(error);}
}
function receiveBatch(id,packet){const d=devices.get(id);if(!d?.paired||!d.status)return;
 try{
 if(!packet||packet.v!==2||packet.device_id!==id||packet.boot_id!==d.status.boot_id||!safeName(packet.device_name)||!Array.isArray(packet.samples)||packet.samples.length>100)throw new Error("Invalid Firebase sample batch");
 const received=Date.now(), output=[];
 for(const row of packet.samples){if(!Array.isArray(row)||row.length!==8||!row.every(Number.isFinite)||!Number.isSafeInteger(row[0])||row[0]<1||!Number.isSafeInteger(row[1])||row[1]<0||row.slice(2,5).some(v=>Math.abs(v)>200)||row.slice(5).some(v=>Math.abs(v)>5000))throw new Error("Invalid sample values");
 if(d.lastSeq!==null&&row[0]<=d.lastSeq)continue;if(d.lastSeq!==null)d.missing+=row[0]-d.lastSeq-1;d.lastSeq=row[0];
 const sample={device_id:id,device_name:packet.device_name,ip:packet.ip||d.host,boot_id:packet.boot_id,sequence:row[0],sample_time_us:row[1],host_received_ms:received,time_synced:!!packet.time_synced,calibration_status:"GYRO_BIAS"};AXES.forEach((key,i)=>sample[key]=row[i+2]);d.latest=sample;d.received++;d.lastReceipt=received;d.times.push(received);if(d.times.length>512)d.times.shift();
 if(!paused()){d.points.push([row[1]/1000000,...row.slice(2)]);if(d.points.length>600)d.points.shift();}output.push(sample);
 }record(output);
 }catch(error){d.protocol_errors++;lastError=error.message;}
}
function subscribeStream(d){if(unsubscribers.has("stream:"+d.device_id))return;const path=sdk.ref(database,prefix+"/devices/"+d.device_id+"/stream");const callback=snapshot=>receiveBatch(d.device_id,snapshot.val());const cancel1=sdk.onChildAdded(path,callback,error=>fail(error)),cancel2=sdk.onChildChanged(path,callback,error=>fail(error));unsubscribers.set("stream:"+d.device_id,()=>{cancel1();cancel2();});}
function register(entries){for(const [id,entry] of Object.entries(entries||{})){if(!validId(id)||!safeName(entry.device_name))continue;const d=device(id);d.device_name=entry.device_name;d.host=entry.ip||"";if(!unsubscribers.has("status:"+id)){unsubscribers.set("status:"+id,sdk.onValue(sdk.ref(database,prefix+"/devices/"+id+"/status"),snap=>applyStatus(id,snap.val()),fail));unsubscribers.set("ack:"+id,sdk.onValue(sdk.ref(database,prefix+"/devices/"+id+"/ack"),snap=>{const ack=snap.val(),pending=pendingCommands.get(id);if(pending&&ack?.command_id===pending.id){clearTimeout(pending.timer);pendingCommands.delete(id);ack.ok?pending.resolve():pending.reject(new Error(ack.error||"Device rejected settings"));}},fail));}}}
async function configure(id,settings){const d=devices.get(id);if(!d?.paired||!d.status?.control_supported)throw new Error("Pair a device running the Firebase firmware first");if(!safeName(settings.device_name)||![25,50,100,200].includes(settings.sample_rate_hz)||typeof settings.transfer_enabled!=="boolean")throw new Error("Invalid device settings");const pins=[settings.sda_gpio,settings.scl_gpio];if(pins.some(p=>!Number.isInteger(p)||p<0||p>21||(p>=11&&p<=19))||pins[0]===pins[1])throw new Error("Use distinct GPIOs outside reserved GPIO11?19");
 if(pendingCommands.has(id))throw new Error("A command is already in progress");const restart=["sample_rate_hz","sda_gpio","scl_gpio"].some(key=>settings[key]!==d.status.settings[key]);
 const commandId=crypto.getRandomValues(new Uint32Array(1))[0]%2147483646+1;
 const promise=new Promise((resolve,reject)=>{const timer=setTimeout(()=>{pendingCommands.delete(id);reject(new Error("Device did not confirm settings. Inspect its status before retrying."));},18000);pendingCommands.set(id,{id:commandId,resolve,reject,timer});});
 if(restart){d.calibrating=true;updatePause();for(const item of devices.values())item.points=[];}
 try{await sdk.set(sdk.ref(database,prefix+"/devices/"+id+"/command"),{v:1,type:"configure",command_id:commandId,boot_id:d.status.boot_id,expires_ms:Date.now()+serverOffset+15000,settings});await promise;}catch(error){const pending=pendingCommands.get(id);if(pending){clearTimeout(pending.timer);pendingCommands.delete(id);pending.resolve();}if(d.status?.state==="STREAMING")d.calibrating=false;updatePause();throw error;}
}
async function startRecording(){if(!user)throw new Error("Connect to Firebase first");if(current&&current.state!=="stopped")throw new Error("Recording already active");const paired=[...devices.values()].filter(d=>d.paired);if(!paired.length||!paired.some(d=>d.state==="STREAMING"&&d.status?.transfer_enabled!==false))throw new Error("Pair a streaming device first");if(paused())throw new Error("Wait for calibration");
 current={name:"imu_"+new Date().toISOString().replace(/[-:]/g,"").replace("T","_").slice(0,15)+"_"+crypto.randomUUID().slice(0,8)+".csv",owner:user.uid,started:Date.now(),ended:null,state:"recording",rows:0,drops:0,error:"",pauseAt:0,pauseMs:0,paused_samples:0,device_ids:paired.map(d=>d.device_id),devices:paired.map(d=>({device_id:d.device_id,device_name:d.device_name,ip:d.host,settings:d.status?.settings})),timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,protocol_version:2,software_version:"2.0.0"};
 await saveSession(current);
}
async function stopRecording(download=true){if(!current||current.state==="stopped")return;if(current.pauseAt){current.pauseMs+=Date.now()-current.pauseAt;current.pauseAt=0;}current.ended=Date.now();current.state="stopped";current.duration=sessionDuration();await writeChain;await saveSession(current);if(download)await window.cloudDownload(current.name);}
function stamp(ms){const d=new Date(ms),pad=(n,k=2)=>String(n).padStart(k,"0");return pad(d.getDate())+"-"+pad(d.getMonth()+1)+"-"+d.getFullYear()+" "+pad(d.getHours())+":"+pad(d.getMinutes())+":"+pad(d.getSeconds())+"."+pad(d.getMilliseconds(),3);}
function csv(value){const s=String(value??"");return /[\",\r\n]/.test(s)?'"'+s.replaceAll('"','""')+'"':s;}
async function getSession(name){return transaction("sessions","readonly",store=>store.get(name));}
async function getRows(name){const db=await dbPromise;return new Promise((resolve,reject)=>{const rows=[],tx=db.transaction("rows","readonly"),req=tx.objectStore("rows").index("session").openCursor(IDBKeyRange.only(name));req.onsuccess=()=>{const cursor=req.result;if(cursor){rows.push(cursor.value);cursor.continue();}else resolve(rows);};req.onerror=()=>reject(req.error);});}
function download(parts,name,type){const url=URL.createObjectURL(new Blob(parts,{type})),link=document.createElement("a");link.href=url;link.download=name;link.click();setTimeout(()=>URL.revokeObjectURL(url),60000);}
window.cloudDownload=async(name,format="csv")=>{try{await writeChain;const session=await getSession(name);if(!session)throw new Error("Recording not found on this browser/device");if(session.state!=="stopped")throw new Error("Stop recording first");if(format==="info"){download([JSON.stringify(session,null,2)],name.replace(".csv",".metadata.json"),"application/json");return;}
 const rows=await getRows(name);if(format==="wide"){const ids=session.device_ids,header=["timestamp",...ids.flatMap(id=>AXES.map(axis=>axis+"_"+id))],parts=[header.join(",")+"\r\n"];rows.sort((a,b)=>a.host_received_ms-b.host_received_ms);let anchor=null,record={};for(const row of rows){if(anchor!==null&&(row.host_received_ms-anchor>10||record[row.device_id])){parts.push([stamp(anchor),...ids.flatMap(id=>record[id]?AXES.map(axis=>record[id][axis]):Array(6).fill(""))].map(csv).join(",")+"\r\n");anchor=null;record={};}if(anchor===null)anchor=row.host_received_ms;record[row.device_id]=row;}if(anchor!==null)parts.push([stamp(anchor),...ids.flatMap(id=>record[id]?AXES.map(axis=>record[id][axis]):Array(6).fill(""))].map(csv).join(",")+"\r\n");download(parts,name.replace(".csv","_wide.csv"),"text/csv");return;}
 const parts=["timestamp,device_name,ip,acc_x,acc_y,acc_z,gyro_x,gyro_y,gyro_z\r\n"];for(const row of rows)parts.push([stamp(row.host_received_ms),row.device_name,row.ip,...AXES.map(axis=>row[axis])].map(csv).join(",")+"\r\n");download(parts,name,"text/csv");
 }catch(error){fail(error);}};
async function history(){const sessions=await transaction("sessions","readonly",store=>store.getAll());for(const session of sessions){if(session.state!=="stopped"&&session.name!==current?.name&&Date.now()-(session.updated||session.started)>30000){session.state="stopped";session.ended=session.updated||session.started;session.error="Recovered after the page closed. Only browser-committed rows are available.";await saveSession(session);}}return sessions.filter(s=>!user||s.owner===user.uid).sort((a,b)=>b.started-a.started).slice(0,50).map(s=>({name:s.name,started:new Date(s.started).toISOString(),rows:s.rows,duration:s.duration||0,devices:s.devices.map(d=>d.device_name),bytes:0,active:s.state!=="stopped",wide:false,metadata:true,error:s.error||""}));}
function snapshots(){const now=Date.now();return [...devices.values()].map(d=>{const recent=d.times.filter(t=>t>=now-2000),online=d.status&&now+serverOffset-d.status.server_received_ms<15000;return {...d,points:undefined,times:undefined,state:online?d.state:"OFFLINE",rate:recent.length>1?(recent.length-1)/Math.max((now-recent[0])/1000,.001):0,latest_age_s:d.lastReceipt?(now-d.lastReceipt)/1000:null};});}
window.cloudApi=async(path,body)=>{
 if(path.startsWith("/api/state")){updatePause();const id=new URL(path,location.href).searchParams.get("device"),points=paused()?[]:devices.get(id)?.points||[];return{devices:snapshots(),recording:current?{...current,duration:sessionDuration()}: {state:"idle",rows:0,duration:0,drops:0},points,plot_boot:devices.get(id)?.lastBoot,calibrating:[...devices.values()].filter(d=>d.paired&&d.calibrating).map(d=>d.device_id),discovering:false,error:lastError,output_folder:"Stored on this device ? "+(user?.email||"Firebase not connected"),export:exportJob,connected};}
 if(path==="/api/history")return{sessions:await history()};
 if(path==="/api/record"){body.recording?await startRecording():await stopRecording();return{ok:true};}
 if(path==="/api/export"){exportJob={state:"working",name:body.name,error:""};await window.cloudDownload(body.name,"wide");exportJob={state:"done",name:body.name,error:""};return{ok:true};}
 if(paused()&&!(path==="/api/pair"&&!body.paired))throw new Error("Calibration is in progress");
 if(path==="/api/pair"){const d=devices.get(body.device_id);if(!d)throw new Error("Device not found");if(body.paired&&current&&current.state!=="stopped"&&!current.device_ids.includes(d.device_id))throw new Error("Start a new session to add a device");d.paired=!!body.paired;if(d.paired){d.calibrating=d.status?.state==="CALIBRATING";subscribeStream(d);}else{d.calibrating=false;unsubscribers.get("stream:"+d.device_id)?.();unsubscribers.delete("stream:"+d.device_id);}updatePause();return{ok:true};}
 if(path==="/api/settings"){await configure(body.device_id,body.settings);return{ok:true};}
 if(path==="/api/discover"){if(!database)throw new Error("Connect to Firebase first");register((await sdk.get(sdk.ref(database,prefix+"/registry"))).val());return{ok:true};}
 if(path==="/api/manual"){if(!devices.has(body.endpoint))throw new Error("No registered device with that ID. It must connect to the same Firebase account.");return{ok:true};}
 throw new Error("Unknown action");
};
async function connect(config,email,password,create=false){
 if(current&&current.state!=="stopped")throw new Error("Stop recording before changing cloud accounts");
 if(!config||typeof config.apiKey!=="string"||!config.apiKey.trim())throw new Error("Firebase web API key is required to sign in");
 if(typeof config.databaseURL!=="string"||!/^https:\/\/[a-z0-9.-]+\.(firebaseio\.com|firebasedatabase\.app)\/?$/i.test(config.databaseURL))throw new Error("Enter your Firebase web app JSON configuration with an HTTPS Realtime Database URL");
 config={...config,apiKey:config.apiKey.trim(),databaseURL:config.databaseURL.replace(/\/+$/,"")};
 const [appModule,authModule,dbModule]=await Promise.all([import("https://www.gstatic.com/firebasejs/13.4.0/firebase-app.js"),import("https://www.gstatic.com/firebasejs/13.4.0/firebase-auth.js"),import("https://www.gstatic.com/firebasejs/13.4.0/firebase-database.js")]);
 sdk={...authModule,...dbModule};let existing=appModule.getApps().find(a=>a.name==="collector");
 if(existing&&["apiKey","databaseURL","projectId","authDomain"].some(key=>existing.options[key]!==config[key])){for(const cancel of unsubscribers.values())cancel();unsubscribers.clear();devices.clear();connected=false;await appModule.deleteApp(existing);existing=null;}
 const app=existing||appModule.initializeApp(config,"collector");
 auth=sdk.getAuth(app);database=sdk.getDatabase(app);const credential=await (create?sdk.createUserWithEmailAndPassword(auth,email,password):sdk.signInWithEmailAndPassword(auth,email,password));user=credential.user;prefix="users/"+user.uid;
 for(const cancel of unsubscribers.values())cancel();unsubscribers.clear();devices.clear();lastError="";
 unsubscribers.set("connected",sdk.onValue(sdk.ref(database,".info/connected"),snap=>connected=snap.val()===true));
 unsubscribers.set("offset",sdk.onValue(sdk.ref(database,".info/serverTimeOffset"),snap=>serverOffset=Number(snap.val()||0)));
 unsubscribers.set("registry",sdk.onValue(sdk.query(sdk.ref(database,prefix+"/registry"),sdk.limitToLast(MAX_DEVICES)),snap=>register(snap.val()),fail));
 localStorage.setItem("multi-imu-firebase",JSON.stringify(config));
}
window.addEventListener("beforeunload",event=>{if(current&&current.state!=="stopped"){event.preventDefault();event.returnValue="";}});
const button=document.createElement("button");button.textContent="Connect Firebase";button.id="cloud-connect";document.querySelector(".page-top").append(button);
const dialog=document.createElement("dialog");dialog.id="cloud-dialog";
dialog.innerHTML='<h2>Firebase connection</h2><p class="subtitle">Use the same collection account as your ESP32-C3 boards.</p><form id="cloud-form"><label for="cloud-config" style="margin-top:18px">Firebase web app configuration (JSON)</label><textarea id="cloud-config" rows="6" style="width:100%;font:13px Consolas,monospace;padding:10px;border:1px solid #ccd8dd;border-radius:5px" required placeholder=\'{"apiKey":"?","databaseURL":"https://?","projectId":"?"}\'></textarea><label for="cloud-email" style="margin-top:12px">Collection account email</label><input id="cloud-email" type="email" autocomplete="username" required><label for="cloud-password" style="margin-top:12px">Collection account password</label><input id="cloud-password" type="password" autocomplete="current-password" minlength="6" required><p id="cloud-error" class="state-error small" role="status"></p><div class="dialog-actions"><button type="button" id="cloud-cancel">Close</button><button type="button" id="cloud-create">Create collection account</button><button class="primary" type="submit" id="cloud-submit">Connect</button></div></form>';
document.body.append(dialog);
let savedConfig={};try{savedConfig=JSON.parse(localStorage.getItem("multi-imu-firebase")||"{}");}catch{localStorage.removeItem("multi-imu-firebase");}
document.getElementById("cloud-config").value=JSON.stringify({...savedConfig,...FIREBASE_CONFIG},null,2);
button.onclick=()=>dialog.showModal();document.getElementById("cloud-cancel").onclick=()=>dialog.close();
async function submit(create){const error=document.getElementById("cloud-error");error.textContent="Connecting?";document.getElementById("cloud-submit").disabled=true;try{await connect(JSON.parse(document.getElementById("cloud-config").value),document.getElementById("cloud-email").value,document.getElementById("cloud-password").value,create);document.getElementById("cloud-password").value="";button.textContent=user.email;dialog.close();}catch(exception){error.textContent=exception.message;}finally{document.getElementById("cloud-submit").disabled=false;}}
document.getElementById("cloud-form").onsubmit=e=>{e.preventDefault();submit(false);};document.getElementById("cloud-create").onclick=()=>submit(true);
window.cloudTesting={stamp,csv,validId,safeName};
})();
