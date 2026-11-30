// Replay shim: answers the dashboard's fetch() and EventSource calls from recorded data, driven by a replay clock.
(()=>{
const real=window.fetch.bind(window),R=id=>document.getElementById(id);
const RUNS=["r20261130-170549-290e","r20261130-170807-2be9","r20261130-170916-11aa"];
let TL=null,clock=0,speed=4,playing=true,last=performance.now();
const ready=(async()=>{
 TL=await(await real("data/timeline.json")).json();
 R("rp-seek").max=Math.ceil(TL.dur);
 const tr={};await Promise.all(RUNS.map(async r=>{const j=await(await real(`data/trace-${r}.json`)).json();
  j.records.forEach(x=>x.ms=Date.parse(x.ts));tr[r]=j.records}));TL.tr=tr})();

const epoch=()=>(TL?TL.t0+clock:Date.now()/1000);
const realNow=Date.now.bind(Date);Date.now=()=>TL?Math.round(epoch()*1000):realNow();
const mmss=s=>`${Math.floor(s/60)}:${String(Math.floor(s%60)).padStart(2,"0")}`;

// The recorded state and verify answer at the current time.
function frame(){let s=null,v={ok:null};for(const f of TL.frames){if(f.t>clock)break;if(f.s)s=f.s;if(f.v)v=f.v}return{s,v}}
function recs(run){return(TL.tr[run]||[]).filter(r=>r.ms/1000<=epoch()).map(({ms,...r})=>r)}
const json=o=>new Response(JSON.stringify(o),{status:200,headers:{"Content-Type":"application/json"}});

window.fetch=async function(url,opts){
 await ready;const u=new URL(String(url),location.href);
 if(opts&&opts.method==="POST"){say();return json({ok:false,error:"replay"})}
 if(u.pathname==="/api/state"){const{s}=frame();return json({token:"replay",now:epoch(),...(s||{pending:[],runs:[],messages:[],sent:[],calendar:[],kill:null,supervisor:null,latest_run:null,risk_budget:40,undo_window_s:15,owner:"",timezone:"UTC"})})}
 if(u.pathname==="/api/verify"){return json(frame().v||{ok:null})}
 if(u.pathname==="/api/trace"){const run=u.searchParams.get("run")||(frame().s||{}).latest_run||null;
  const lim=Math.max(1,Math.min(+u.searchParams.get("limit")||400,5000)),after=+u.searchParams.get("after")||0;
  return json({run,records:run?recs(run).filter(r=>r.seq>after).slice(-lim):[]})}
 return real(url,opts)};

// The live stream: every poll of the clock sends the records that have become due.
window.EventSource=class{
 constructor(url){const u=new URL(url,location.href);this.seen=+u.searchParams.get("after")||0;this.run=null;this.fn={};this.on=true;this.onmessage=null;this.onerror=null;
  const s=()=>ready.then(()=>{this.run=(frame().s||{}).latest_run||null});s();
  this.t=setInterval(()=>this.pump(),250)}
 addEventListener(n,f){this.fn[n]=f}
 close(){this.on=false;clearInterval(this.t)}
 pump(){if(!TL||!this.on)return;const run=(frame().s||{}).latest_run||null;
  if(run!==this.run){this.run=run;this.seen=0;if(this.fn.run)this.fn.run({data:JSON.stringify({run})})}
  if(!run)return;for(const r of recs(run)){if(r.seq>this.seen){this.seen=r.seq;if(this.onmessage)this.onmessage({data:JSON.stringify(r)})}}}};

// Buttons that would act do nothing here; they show a short note.
let sayT=0;
function say(){const e=R("rp-say");e.textContent="This is a replay, so that button does nothing. On the real dashboard it acts at once.";e.hidden=false;clearTimeout(sayT);sayT=setTimeout(()=>e.hidden=true,4000)}
document.addEventListener("click",e=>{if(e.target.closest("#kill,#rearm,button[data-act]")){e.preventDefault();e.stopImmediatePropagation();say()}},true);

// Controls.
function paint(){R("rp-play").textContent=playing?"Pause":(TL&&clock>=TL.dur?"Replay":"Play");
 document.querySelectorAll("#rp .spd").forEach(b=>b.classList.toggle("on",+b.dataset.s===speed));
 if(TL){R("rp-seek").value=Math.floor(clock);R("rp-time").textContent=`${mmss(clock)} / ${mmss(TL.dur)}`}}
function seek(t){clock=Math.max(0,Math.min(t,TL.dur));paint();
 if(typeof connect==="function")connect(); // reload the feed up to this moment
 if(typeof refresh==="function")refresh();if(typeof verify==="function")verify()}
R("rp-play").onclick=()=>{if(!TL)return;if(!playing&&clock>=TL.dur)seek(0);playing=!playing;last=performance.now();paint()};
document.querySelectorAll("#rp .spd").forEach(b=>b.onclick=()=>{speed=+b.dataset.s;paint()});
R("rp-seek").oninput=e=>{if(TL)seek(+e.target.value)};
setInterval(()=>{const n=performance.now();if(TL&&playing){clock=Math.min(TL.dur,clock+(n-last)/1000*speed);if(clock>=TL.dur)playing=false;paint()}last=n},100);
ready.then(paint);
window.__replay={seek:t=>seek(t),speed:s=>{speed=s;paint()},get clock(){return clock}};
})();
