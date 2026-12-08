/* Run from the project root with Node. Uses a small DOM/file-picker test harness. */
(async () => {
"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm");
const html=fs.readFileSync("index.html","utf8"),scripts=[...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)];
const elements=new Map(),drawn=[],events=[],writes=[];
class Element {
 constructor(tag="div"){this.tagName=tag;this.children=[];this.style={};this.classList={toggle(){}};this.value="";this.textContent="";this.clientWidth=420;this.clientHeight=215;this.elements=[];}
 set id(value){this._id=value;elements.set(value,this);}get id(){return this._id;}
 append(...children){this.children.push(...children);}replaceChildren(...children){this.children=[...children];}
 setAttribute(key,value){this[key]=value;}removeAttribute(key){delete this[key];}addEventListener(){}showModal(){this.open=true;}close(){this.open=false;}
 click(){events.push("download");}
 getContext(){drawn.push(this.id);return new Proxy({},{get:()=>()=>{}});}
}
function get(id){if(!elements.has(id)){const element=new Element();element.id=id;}return elements.get(id);}
const document={getElementById:get,createElement:tag=>new Element(tag),querySelectorAll:()=>[],querySelector:()=>get("charts")};
const ids=["020000000001","020000000002"],base={device_name:"imu-01",paired:true,host:"127.0.0.1",rate:50,state:"STREAMING",latest_age_s:0,status:{control_supported:true,calibration_supported:true,settings:{sample_rate_hz:50,sda_gpio:1,scl_gpio:10}},latest:{accel_x:1,accel_y:2,accel_z:3,gyro_x:4,gyro_y:5,gyro_z:6}};
const fixture={devices:ids.map((device_id,index)=>({...base,device_id,device_name:"imu-0"+(index+1)})),points:[[1,1,2,3,4,5,6]],device_points:{[ids[0]]:[[1,1,2,3,4,5,6]],[ids[1]]:[[1000,2,3,4,5,6,7]]},calibrating:[],recording:{state:"stopped",name:"imu_20261207_120000_1234abcd.csv",rows:2},export:{state:"idle"}};
let pickerResult="save",failWrite=false;
const context={console,document,fixture,Map,URL,setTimeout,clearTimeout,ResizeObserver:class{observe(){}},
 window:{devicePixelRatio:1,showSaveFilePicker:async options=>{events.push("picker");assert(options.suggestedName.endsWith(".csv"));if(pickerResult==="cancel")throw{name:"AbortError"};return{createWritable:async()=>({abort:async()=>{}})};}},
 fetch:async(path,options={})=>{events.push(path.startsWith("/files/")?"file":"api");if(path.startsWith("/files/"))return{ok:true,body:{pipeTo:async writer=>{if(failWrite)throw new Error("Disk full");writes.push(writer);}}};return{ok:true,json:async()=>({ok:true,name:fixture.recording.name})};}
};
context.window.cloudApi=async(path,body)=>{const response=await context.fetch(path,{body});return response.json();};
context.window.cloudRecordingResponse=async(name)=>context.fetch("/files/"+name);
vm.createContext(context);
vm.runInContext(scripts.at(-1)[1].replace("loadHistory(); poll();",""),context,{filename:"index.html"});
get("settings-form").elements=["settings-name","settings-rate","settings-sda","settings-scl","settings-transfer","settings-apply","settings-cancel"].map(get);
vm.runInContext("state=fixture;poll=async()=>{};",context);
vm.runInContext("renderDevices();drawCharts();",context);
assert.equal(get("graph-device").children[0].textContent,"All devices");
const originalOption=get("graph-device").children[1];vm.runInContext("state.discovering=true;renderDevices();state.discovering=false;renderDevices();",context);
assert.equal(get("graph-device").children[1],originalOption);assert.equal(get("discover-button").disabled,false);assert.equal(get("discover-button")["aria-busy"],"false");assert.equal(get("calibrate-button").disabled,false);
const firstDevice=get("devices").children[0];vm.runInContext("state.devices[0].rate=49.5;renderDevices();",context);assert.equal(get("devices").children[0],firstDevice);
vm.runInContext('state.devices[1].state="OFFLINE";renderCalibrationButton();',context);assert.equal(get("calibrate-button").disabled,false);assert.equal(vm.runInContext('calibrationTargets().length',context),1);vm.runInContext('state.devices[1].state="STREAMING";',context);
assert.deepEqual(drawn.sort(),ids.flatMap(id=>["acc-"+id,"gyro-"+id]).sort());
assert.equal(get("all-device-charts").children.length,2);assert.equal(get("single-device-charts").hidden,true);
assert.equal(get("all-device-charts").children[0].children[1].children[0].children[0].children[1].textContent,"m/s\u00b2");
assert.equal(get("all-device-charts").children[1].children[0].children[0].textContent,"imu-02");
drawn.length=0;vm.runInContext('selected="020000000001";drawCharts();',context);
assert.deepEqual(drawn,["acc-chart","gyro-chart"]);
drawn.length=0;vm.runInContext('state.calibrating=["020000000001"];drawCharts();state.calibrating=[];',context);assert.equal(drawn.length,0);
vm.runInContext('state.calibrating=["020000000001"];state.devices[0].status={...state.devices[0].status,state:"STREAMING",calibration_completed:200,calibration_total:200};renderCalibration();',context);
assert.equal(get("calibration-devices").children[0].children[0].children[1].textContent,"In progress");
vm.runInContext('state.devices[0].status={...state.devices[0].status,state:"CALIBRATING",calibration_completed:50};renderCalibration();',context);
assert.equal(get("calibration-devices").children[0].children[1].value,50);
assert.equal(get("workspace").inert,true);
vm.runInContext('state.devices[0].status={...state.devices[0].status,state:"STREAMING"};state.calibrating=[];renderCalibration();',context);
assert.equal(get("workspace").inert,false);

vm.runInContext('editSettings(state.devices[1]);',context);
assert.equal(get("tab-settings").hidden,false);assert.equal(get("settings-device").value,ids[1]);assert.equal(get("settings-rate").value,50);
const settingsOption=get("settings-device").children[0];context.document.activeElement=get("settings-device");
vm.runInContext("renderSettings();renderSettings();",context);assert.equal(get("settings-device").children[0],settingsOption);context.document.activeElement=null;
get("settings-name").value="my-imu";get("settings-rate").value="100";
vm.runInContext("renderSettings();",context);assert.equal(get("settings-name").value,"my-imu");assert.equal(get("settings-rate").value,"100");
await vm.runInContext('saveCsv(fixture.recording.name,true)',context);
assert.deepEqual(events.slice(0,3),["api","picker","file"]);assert.equal(writes.length,1);
assert.equal(get("notification").textContent,"CSV saved to your selected location.");
pickerResult="cancel";events.length=0;
await vm.runInContext('saveCsv(fixture.recording.name,true)',context);
assert.deepEqual(events,["api","picker"]);assert.equal(writes.length,1);assert.match(get("notification").textContent,/History/);
pickerResult="save";failWrite=true;
await vm.runInContext('saveCsv(fixture.recording.name,true)',context);
assert.match(get("notification").textContent,/Disk full/);assert.match(get("notification").textContent,/History/);
console.log("Dashboard checks passed: separate all-device charts, single view, calibration freeze, Settings selection, preserved edits, Save As activation order, cancellation and disk errors.");
})().catch(error=>{console.error(error);throw error;});
