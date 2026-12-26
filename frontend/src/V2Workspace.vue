<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import Icon from './Icon.vue'
import V2ProjectImport from './V2ProjectImport.vue'
import V2CaseEditor from './V2CaseEditor.vue'
import V2RunView from './V2RunView.vue'
import V2Analysis from './V2Analysis.vue'
import V2Knowledge from './V2Knowledge.vue'
import V2ApiCoverage from './V2ApiCoverage.vue'
import { active, errorText, formatDate, modes, query, read, short, showValue, statusLabel, targetLabel, tone, v2, v2Case, v2Project, v2Revision, v2Run, write } from './v2Api'
import type { AnalysisTask, CaseDefinition, CaseVersion, ProjectRevision, Run, RunEvent } from './v2Api'
const emit=defineEmits<{ legacy:[] }>()
const sections={project:'01 项目与快照',cases:'02 用例与审核',run:'03 执行与复核',analysis:'04 AI',knowledge:'05 业务规则与覆盖',apiCoverage:'06 接口目录与覆盖'}
type Section=keyof typeof sections
const section=ref<Section>('project')
const projects=ref<ProjectRevision[]>([])
const projectId=ref('')
const revisions=ref<ProjectRevision[]>([])
const revisionId=ref('')
const project= computed(()=>revisions.value.find(r=>r.revision===revisionId.value))
const latest=computed(()=>revisions.value[0])
const cases=ref<CaseVersion[]>([])
const runs=ref<Run[]>([])
const selectedCaseIds=ref<string[]>([])
const approved=computed(()=>cases.value.filter(c=>c.review_state==='approved'))
const validSelection=computed(()=>selectedCaseIds.value.filter(id=>approved.value.some(c=>c.case_id===id)))
const run=ref<Run|null>(null)
const runId=ref('')
const stream=ref('未连接')
const projectImport=ref<InstanceType<typeof V2ProjectImport>>()
const caseEditor=ref<InstanceType<typeof V2CaseEditor>>()
const projectLoading=ref(true)
const scopeLoading=ref(false)
const error=ref('')
const notice=ref('')
const busy=ref(false)
const versionDiff=ref<{added:string[];deleted:string[];changed:string[];unchanged_count:number}>()
const diffError=ref('')
const diffBusy=ref(false)
const selectedFile=ref('')
const fileContent=ref<{path:string;content:string;sha256:string}>()
const fileBusy=ref(false)
const fileError=ref('')
const historyId=ref('')
const histories=ref<CaseVersion[]>([])
const historyVersion=ref<number>()
const historyBusy=ref(false)
const historyCase=computed(()=>histories.value.find(h=>h.case_version===historyVersion.value))
const confirmDialog=ref<HTMLDialogElement>()
const confirmCase=ref<CaseVersion>()
const confirmState=ref<'approve'|'retire'>('approve')
const confirmChecked=ref(false)
const confirmError=ref('')
const confirmBusy=ref(false)
const bulkDialog=ref<HTMLDialogElement>()
const bulkText=ref('')
const bulkError=ref('')
const bulkBusy=ref(false)
const preferredTask=ref<AnalysisTask>('T1')
const preferredCase=ref('')
let scope=0, runToken=0, revisionToken=0, fileToken=0, historyToken=0
let events:EventSource|undefined, timer:number|undefined
let refreshing:number|undefined
let loadToken=0
const canRun=computed(()=>!!project.value?.can_run&&validSelection.value.length>0&&validSelection.value.length<=30&&!busy.value&&!scopeLoading.value)
const pathLabel=(reason:string)=>({DEPENDENCY_CACHE_OR_PRIVATE_DIRECTORY:'依赖、缓存或私有目录',SENSITIVE_FILE:'敏感文件',GENERATED_CACHE:'生成缓存'} as Record<string,string>)[reason]||reason
function chooseSection(value:Section){section.value=value;notice.value=''}
function closeStream(){
 events?.close();events=undefined
 if(timer!==undefined)window.clearInterval(timer)
 timer=undefined;stream.value='未连接'
}
function updateRun(item:Run){
 if(run.value?.run_id===item.run_id&&!active(run.value.status)&&active(item.status))return
 if(run.value?.run_id===item.run_id){
  const all=new Map(run.value.events.map(e=>[e.seq,e]))
  for(const event of item.events)all.set(event.seq,event)
  item={...item,events:[...all.values()].sort((a,b)=>a.seq-b.seq)}
 }
 run.value=item
 const i=runs.value.findIndex(r=>r.run_id===item.run_id)
 if(i===-1)runs.value=[item,...runs.value]
 else runs.value=runs.value.map(r=>r.run_id===item.run_id?item:r)
 if(!active(item.status))closeStream()
}
async function refreshRun(id:string,token:number,quiet=false){
 if(refreshing===token)return
 refreshing=token
 try{
  const item=await read<Run>(v2Run(id))
  if(token!==runToken||id!==runId.value||item.project_id!==projectId.value)return
  updateRun(item)
 }catch(err){if(!quiet&&token===runToken)error.value=errorText(err)}
 finally{if(refreshing===token)refreshing=undefined}
}
function startStream(id:string,token:number){
 closeStream()
 stream.value='连接事件…'
 timer=window.setInterval(()=>void refreshRun(id,token,true),1400)
 if(typeof EventSource!=='function'){stream.value='轮询刷新';return}
 const cursor=run.value?.events.reduce((max,e)=>Math.max(max,e.seq),0)||0
 const source=new EventSource(v2Run(id)+'/events'+query({after:String(cursor)}))
 events=source
 source.onopen=()=>{if(events===source&&token===runToken)stream.value='实时事件'}
 source.onmessage=message=>{
  if(events!==source||token!==runToken||id!==runId.value)return
  try{
   const event=JSON.parse(message.data) as RunEvent
   if(run.value&&run.value.run_id===id&&!run.value.events.some(e=>e.seq===event.seq)&&typeof event.seq==='number'){
    run.value={...run.value,events:[...run.value.events,event]}
   }
   void refreshRun(id,token,true)
  }catch{/* Persisted run view remains the source of truth. */}
 }
 source.onerror=()=>{if(events!==source||token!==runToken)return;source.close();events=undefined;stream.value='轮询刷新';void refreshRun(id,token,true)}
}
function resetRun(){
 ++runToken;closeStream();run.value=null;runId.value=''
}
async function selectRun(id:string,seed?:Run,go=true){
 resetRun()
 const token=runToken
 runId.value=id
 if(go)section.value='run'
 const existing=seed||runs.value.find(r=>r.run_id===id)
 if(existing&&existing.project_id===projectId.value){updateRun(existing);if(active(existing.status))startStream(id,token)}
 if(!id)return
 await refreshRun(id,token)
 if(token===runToken&&run.value&&active((run.value as Run).status)&&timer===undefined)startStream(id,token)
}
function resetRevisionView(){
 ++revisionToken;++fileToken;versionDiff.value=undefined;diffError.value='';diffBusy.value=false;selectedFile.value='';fileContent.value=undefined;fileError.value='';fileBusy.value=false
}
function chooseRevision(value:string){revisionId.value=value;resetRevisionView()}
async function reloadCases(id=projectId.value, captured=scope){
 const incoming=await read<CaseVersion[]>(v2+'/cases'+query({project_id:id}))
 if(captured!==scope||id!==projectId.value)return
 cases.value=incoming
 selectedCaseIds.value=selectedCaseIds.value.filter(id=>incoming.some(c=>c.case_id===id&&c.review_state==='approved'))
}
async function selectProject(id:string,preferredRevision='',preserveSection=false){
 const token=++scope
 resetRun();resetRevisionView();++historyToken
 projectId.value=id;revisions.value=[];revisionId.value='';cases.value=[];runs.value=[];selectedCaseIds.value=[]
 historyId.value='';historyVersion.value=undefined;histories.value=[];error.value='';notice.value='';busy.value=false
 preferredCase.value='';preferredTask.value='T1'
 if(!preserveSection)section.value='project'
 if(!id)return
 scopeLoading.value=true
 try{
  const [r,c,list]=await Promise.allSettled([
   read<ProjectRevision[]>(v2Project(id)+'/revisions'),read<CaseVersion[]>(v2+'/cases'+query({project_id:id})),read<Run[]>(v2+'/runs'+query({project_id:id})),
  ])
  if(token!==scope||id!==projectId.value)return
  const problems=[]
  if(r.status==='fulfilled'){revisions.value=r.value;revisionId.value=r.value.some(v=>v.revision===preferredRevision)?preferredRevision:r.value[0]?.revision||'';if(r.value[0])projects.value=projects.value.map(p=>p.project_id===id?r.value[0]:p)}
  else problems.push('版本：'+errorText(r.reason))
  if(c.status==='fulfilled')cases.value=c.value
  else problems.push('用例：'+errorText(c.reason))
  if(list.status==='fulfilled'){runs.value=list.value;if(list.value[0])void selectRun(list.value[0].run_id,list.value[0],false)}
  else problems.push('运行：'+errorText(list.reason))
  if(problems.length)error.value=problems.join('；')
 }finally{if(token===scope)scopeLoading.value=false}
}
async function loadProjects(){
 const token=++loadToken
 projectLoading.value=true;error.value=''
 try{
  const list=await read<ProjectRevision[]>(v2+'/projects')
  if(token!==loadToken)return
  projects.value=list
  const choice=list.find(p=>p.project_id===projectId.value)||list[0]
  if(choice)await selectProject(choice.project_id,revisionId.value,true)
  else if(projectId.value)await selectProject('')
 }catch(err){if(token===loadToken)error.value=errorText(err)}
 finally{if(token===loadToken)projectLoading.value=false}
}
async function imported(item:ProjectRevision){
 ++loadToken
 projects.value=[item,...projects.value.filter(p=>p.project_id!==item.project_id)]
 projectLoading.value=false
 await selectProject(item.project_id,item.revision)
 notice.value='已保存不可变快照。下一步编写并人工批准用例。'
}
async function diff(){
 if(!project.value?.parent_revision||diffBusy.value)return
 const token=revisionToken,id=projectId.value,rev=revisionId.value
 diffBusy.value=true;diffError.value='';versionDiff.value=undefined
 try{const data=await read<NonNullable<typeof versionDiff.value>>(v2Revision(id,rev)+'/diff');if(token===revisionToken)versionDiff.value=data}
 catch(err){if(token===revisionToken)diffError.value=errorText(err)}
 finally{if(token===revisionToken)diffBusy.value=false}
}
async function showFile(path:string){
 const token=++fileToken,id=projectId.value,rev=revisionId.value
 fileBusy.value=true;fileError.value='';selectedFile.value=path;fileContent.value=undefined
 try{const data=await read<{path:string;content:string;sha256:string}>(v2Revision(id,rev)+'/source'+query({path}));if(token===fileToken)fileContent.value=data}
 catch(err){if(token===fileToken)fileError.value=errorText(err)}
 finally{if(token===fileToken)fileBusy.value=false}
}
async function saved(item:CaseVersion){
 if(item.project_id!==projectId.value)return
 const token=scope
 try{await reloadCases();if(token===scope){notice.value='用例草稿已保存。请人工核对独立依据后批准。';section.value='cases'}}
 catch(err){if(token===scope)error.value=errorText(err)}
}
function newCase(draft?:CaseDefinition){if(projectId.value)void caseEditor.value?.open(projectId.value,draft,false,revisionId.value,'','',!!project.value?.service?.backend_trace_authorized)}
function requirementCase(reference:string,title:string){if(projectId.value)void caseEditor.value?.open(projectId.value,undefined,false,revisionId.value,reference,title,!!project.value?.service?.backend_trace_authorized)}
function editCase(item:CaseVersion){void caseEditor.value?.open(projectId.value,item,true,revisionId.value,'','',!!project.value?.service?.backend_trace_authorized)}
async function loadHistory(item:CaseVersion){
 const token=++historyToken, captured=scope
 historyId.value=item.case_id;histories.value=[];historyBusy.value=true;historyVersion.value=item.case_version
 try{const rows=await read<CaseVersion[]>(v2Case(item.case_id)+'/versions');if(token===historyToken&&captured===scope)histories.value=rows}
 catch(err){if(token===historyToken&&captured===scope)error.value=errorText(err)}
 finally{if(token===historyToken)historyBusy.value=false}
}
async function duplicate(item:CaseVersion){
 if(busy.value)return
 const captured=scope;busy.value=true;error.value=''
 try{await write(v2Case(item.case_id)+'/copy',{case_version:item.case_version,title:item.title.slice(0,150)+'（副本）'});if(captured===scope){await reloadCases();notice.value='复制为新草稿，仍需人工批准。'}}
 catch(err){if(captured===scope)error.value=errorText(err)}
 finally{if(captured===scope)busy.value=false}
}
async function review(item:CaseVersion,state:'approve'|'retire'){
 confirmCase.value=item;confirmState.value=state;confirmChecked.value=false;confirmError.value=''
 await nextTick();confirmDialog.value?.showModal()
}
async function confirmReview(){
 if(!confirmCase.value||!confirmChecked.value||confirmBusy.value)return
 const item=confirmCase.value,captured=scope
 confirmBusy.value=true;confirmError.value=''
 try{
  await write(v2Case(item.case_id)+'/'+confirmState.value,{case_version:item.case_version})
  if(captured===scope){await reloadCases();if(historyId.value===item.case_id)await loadHistory(item);notice.value=confirmState.value==='approve'?'已人工批准此固定版本，可用于执行。':'已停用此固定版本。';confirmDialog.value?.close()}
 }catch(err){if(captured===scope)confirmError.value=errorText(err)}
 finally{confirmBusy.value=false}
}
async function bulkOpen(){bulkText.value='';bulkError.value='';await nextTick();bulkDialog.value?.showModal()}
async function bulkFile(event:Event){const file=(event.target as HTMLInputElement).files?.[0];if(file){if(file.size>2*1024*1024){bulkError.value='批量 JSON 文件太大。';return}bulkText.value=await file.text()}}
async function bulkImport(){
 if(bulkBusy.value)return
 const captured=scope,id=projectId.value
 bulkBusy.value=true;bulkError.value=''
 try{
  const data=JSON.parse(bulkText.value), rows=Array.isArray(data)?data:data?.cases
  if(!Array.isArray(rows)||!rows.length)throw new Error('请输入非空 JSON 用例数组，或包含 cases 数组的导出文件。')
  const result=await write<{cases:CaseVersion[]}>(v2+'/cases/import',{project_id:id,cases:rows})
  if(captured===scope){await reloadCases();notice.value='导入 '+result.cases.length+' 条草稿，未自动批准。';bulkDialog.value?.close()}
 }catch(err){if(captured===scope)bulkError.value=errorText(err)}
 finally{bulkBusy.value=false}
}
async function startRun(ids=validSelection.value,versions?:Record<string,number>){
 if(!project.value?.can_run||!ids.length||ids.length>30||busy.value)return
 const captured=scope,id=projectId.value,rev=revisionId.value
 busy.value=true;error.value='';notice.value=''
 try{
  const case_versions=versions||Object.fromEntries(approved.value.filter(c=>ids.includes(c.case_id)).map(c=>[c.case_id,c.case_version]))
  const created=await write<Run>(v2+'/runs',{project_id:id,revision:rev,case_ids:ids.slice(),case_versions})
  if(captured===scope&&id===projectId.value)await selectRun(created.run_id,created)
 }catch(err){if(captured===scope)error.value=errorText(err)}
 finally{if(captured===scope)busy.value=false}
}
async function cancel(){
 if(!run.value||!active(run.value.status)||busy.value)return
 const id=run.value.run_id,captured=runToken,capturedScope=scope
 busy.value=true;error.value=''
 try{const value=await write<Run>(v2Run(id)+'/cancel',{});if(captured===runToken&&runId.value===id)updateRun(value)}
 catch(err){if(capturedScope===scope)error.value=errorText(err)}
 finally{if(capturedScope===scope)busy.value=false}
}
function analyze(value?:Run,caseId?:string){
 preferredTask.value=value?'T3':'T1';preferredCase.value=caseId||'';section.value='analysis'
}
function draft(value:CaseDefinition){if(value.project_id===projectId.value){section.value='cases';newCase(value)}}
onMounted(()=>void loadProjects())
onUnmounted(()=>{++scope;++loadToken;++runToken;++revisionToken;++fileToken;++historyToken;closeStream()})
</script>
<template>
 <div class="app-shell v2-shell">
  <header class="v2-topbar">
   <div class="brand"><span class="brand-logomark"><Icon name="logo" :size="24"/></span><div><strong>Ship<span>Ready</span></strong><span class="brand-caption">升级版验收工作台</span></div></div>
   <div class="v2-row v2-actions"><span class="scope-chip"><Icon name="lock" :size="14"/> 本地隔离</span><button class="button button-quiet" @click="emit('legacy')">经典工作台</button><button class="button button-main" @click="projectImport?.open()">导入多文件项目</button></div>
  </header>
  <div class="v2-layout">
   <aside class="v2-side" aria-label="升级版项目及运行">
    <div class="v2-row v2-between"><h2>项目</h2><button class="button button-quiet" :disabled="projectLoading" @click="loadProjects">刷新</button></div>
    <p v-if="projectLoading" class="v2-muted">读取本地项目…</p>
    <nav v-else class="v2-side-list" aria-label="选择升级版项目">
     <button v-for="item in projects" :key="item.project_id" class="v2-side-item" :aria-pressed="projectId===item.project_id" @click="selectProject(item.project_id)"><span><strong>{{item.name}}</strong><small>{{modes[item.mode]}} · {{short(item.revision)}}</small></span><span class="badge" :data-tone="item.can_run?'pass':'warn'">{{item.can_run?'可执行':'仅源码'}}</span></button>
     <p v-if="!projects.length" class="v2-muted">没有新项目。经典工作台历史独立保留。</p>
    </nav>
    <div v-if="projectId" class="v2-side-revision">
     <label>目标版本快照<select :value="revisionId" :disabled="scopeLoading" @change="chooseRevision(($event.target as HTMLSelectElement).value)"><option v-for="(item,index) in revisions" :value="item.revision" :key="item.revision">{{index===0?'最新':'历史'}} · {{short(item.revision)}} · {{formatDate(item.created_at)}}</option></select></label>
     <button class="button button-quiet" :disabled="!latest" @click="projectImport?.open(latest)">添加新版本</button>
    </div>
    <div class="v2-row v2-between"><h2>运行记录</h2><span class="badge">{{runs.length}}</span></div>
    <nav class="v2-side-list" aria-label="升级版运行记录">
     <button v-for="row in runs" :key="row.run_id" class="v2-side-item" :aria-current="row.run_id===runId?'true':undefined" @click="selectRun(row.run_id)"><span><strong>{{short(row.revision)}}</strong><small>{{formatDate(row.created_at)}} · {{short(row.run_id)}}</small></span><span class="badge" :data-tone="tone(row.functional_status)">{{statusLabel(row.functional_status)}}</span></button>
     <p v-if="!runs.length" class="v2-muted">尚无运行记录。</p>
    </nav>
   </aside>
   <main class="v2-main">
    <nav class="v2-nav" aria-label="验收操作流程"><button v-for="(label,key) in sections" :key="key" :aria-current="section===key?'step':undefined" :disabled="key!=='project'&&!projectId" @click="chooseSection(key)">{{label}}</button></nav>
    <p v-if="error" class="v2-error" role="alert">{{error}}</p><p v-if="notice" class="v2-notice" role="status">{{notice}}</p>
    <section v-if="scopeLoading" class="v2-panel" role="status">正在读取所选项目…</section>
    <template v-else-if="!project">
     <section class="v2-panel v2-empty"><p class="eyebrow">SHIPREADY / V2</p><h1>从项目快照开始，以真实证据验收。</h1><p>导入多文件目录、ZIP、单页或登记本机服务，编写独立断言并人工批准。运行结果固定到版本，失败可定位源码、解释影响并复测。</p><button class="button button-main" @click="projectImport?.open()">导入第一个项目</button><p class="v2-muted">原有内置样例、单页项目和运行历史在经典工作台继续使用。</p></section>
    </template>
    <template v-else>
     <header class="v2-project-header"><p class="eyebrow">PROJECT / {{ modes[project.mode] }}</p><div class="v2-row v2-between"><h1>{{project.name}}</h1><span class="badge" :data-tone="project.source_binding==='verified'?'pass':'warn'">{{project.source_binding==='verified'?'快照已验证':'运行绑定未验证'}}</span></div><p class="v2-muted v2-wrap">当前目标：{{project.revision}} · {{project.revision===latest?.revision?'最新快照':'历史快照'}}</p></header>
     <template v-if="section==='project'">
      <section class="v2-panel">
       <div class="v2-row v2-between"><h2>项目识别结果</h2><div class="v2-row v2-actions"><button class="button button-quiet" @click="chooseSection('knowledge')">登记业务需求与预期</button><button class="button button-quiet" @click="chooseSection('apiCoverage')">登记接口目录与覆盖</button><button class="button button-main" @click="chooseSection('cases')">下一步：用例与审核</button></div></div>
       <dl class="v2-definition"><dt>可执行验收</dt><dd>{{project.can_run?'可以（以实际运行为准）':'不可执行；可查看源码和缺口'}}</dd><dt>识别技术栈</dt><dd>{{project.stack.join('、')||'未识别'}}</dd><dt>入口 / 资源根</dt><dd>{{project.entry||'未识别'}} · {{project.asset_root||'项目根目录'}}</dd><dt>识别构建产物</dt><dd>{{project.artifacts?.join('、')||'无'}}</dd><dt>可登记模式</dt><dd>{{project.available_modes?.map(m=>modes[m]||m).join('、')||modes[project.mode]}}</dd><dt>快照摘要</dt><dd class="mono">{{project.content_digest||'—'}}</dd><dt>源文件</dt><dd>{{project.files.length}} 个已保存文件 · {{project.ignored.length}} 个忽略路径</dd></dl>
       <section v-if="project.service" class="v2-subpanel"><h3>已登记回环服务</h3><p class="v2-wrap">{{project.service.base_url}}{{project.service.path_prefix}} · {{project.service.allowed_methods.join('、')}}</p><p class="v2-muted">仅限授权范围。源码和运行目标可能无法匹配，不作确定行级归因。</p><p :class="project.service.backend_trace_authorized?'v2-notice':'v2-muted'">后端自报观测：{{project.service.backend_trace_authorized?'此固定服务登记已允许（仍需单独批准用例及服务主动接入SDK）':'未授权，不发送后端追踪协议头'}}。</p></section>
       <div v-if="project.missing.length" class="v2-notice"><strong>识别缺口</strong><ul><li v-for="item in project.missing" :key="item">{{item}}</li></ul></div>
       <details v-if="project.ignored.length" open><summary>忽略项与原因（{{project.ignored.length}}）</summary><ul class="v2-pathlist"><li v-for="item in project.ignored" :key="item.path">{{item.path}} · {{pathLabel(item.reason)}}</li></ul></details>
      </section>
      <section class="v2-panel"><div class="v2-row v2-between"><h3>不可变版本历史</h3><button class="button button-quiet" :disabled="!latest" @click="projectImport?.open(latest)">导入新版本</button></div><div class="v2-list-row" v-for="(item,index) in revisions" :key="item.revision"><div><strong class="v2-wrap">{{item.revision}}</strong><small>{{index===0?'最新':'历史'}} · {{formatDate(item.created_at)}} · {{item.files.length}} 文件</small></div><button class="button button-quiet" :disabled="revisionId===item.revision" @click="chooseRevision(item.revision)">{{revisionId===item.revision?'当前目标':'选择此快照'}}</button></div>
       <button v-if="project.parent_revision" class="button button-quiet" :disabled="diffBusy" @click="diff">{{diffBusy?'读取差异…':'与父版本比较文件差异'}}</button><p v-if="diffError" class="v2-error" role="alert">{{diffError}}</p><div v-if="versionDiff" class="v2-form-grid"><div v-for="(kind,key) in {added:'新增',deleted:'删除',changed:'变更'}" :key="key"><h4>{{kind}}（{{versionDiff[key as 'added'|'deleted'|'changed'].length}}）</h4><ul class="v2-pathlist"><li v-for="path in versionDiff[key as 'added'|'deleted'|'changed']" :key="path">{{path}}</li></ul></div></div>
      </section>
      <section v-if="project.files.length" class="v2-panel"><h3>只读源码快照</h3><p class="v2-muted">源文件属于已选版本；仅展示后端验证的 UTF-8 文本，不加载或执行其中代码。</p><div class="v2-diagnostic-grid"><nav class="v2-file-list" aria-label="快照文件"><button v-for="item in project.files" :key="item.path" class="v2-file-button" :aria-pressed="selectedFile===item.path" @click="showFile(item.path)">{{item.path}} <small>{{item.size}} B</small></button></nav><div><p v-if="fileBusy" class="v2-muted">读取快照文本…</p><p v-if="fileError" class="v2-error" role="alert">{{fileError}}</p><div v-if="fileContent" class="v2-code-view"><p class="v2-wrap">{{fileContent.path}} · {{short(fileContent.sha256)}}</p><pre><span v-for="(line,index) in fileContent.content.split('\n')" :key="index" class="v2-code-line"><b>{{index+1}}</b><code>{{line}}</code></span></pre></div><p v-else-if="!fileBusy&&!fileError" class="v2-muted">选择快照中的文件。</p></div></div></section>
     </template>
     <template v-if="section==='cases'">
      <section class="v2-panel"><div class="v2-row v2-between"><h2>独立用例规则</h2><span class="badge">{{approved.length}} 已批准 / {{cases.length}} 用例</span></div><p class="v2-muted">草稿不能执行；必须依据独立需求及预期值人工批准。任何修改派生新版本，历史规则仍可追溯。</p><div class="v2-row v2-actions"><button class="button button-main" @click="newCase()">创建用例草稿</button><button class="button button-quiet" @click="bulkOpen">批量导入 JSON</button><a class="button button-quiet" :href="v2+'/cases/export'+query({project_id:projectId})" download="shipready-cases.json">导出 JSON</a><button class="button button-quiet" @click="analyze()">AI 起草需求及用例</button></div>
       <p v-if="!cases.length" class="v2-muted">暂无用例；先创建或导入草稿。</p>
       <article class="v2-subpanel" v-for="item in cases" :key="item.case_id">
        <div class="v2-row v2-between"><h3>{{item.title}} · v{{item.case_version}}</h3><span class="badge" :data-tone="tone(item.review_state)">{{statusLabel(item.review_state)}}</span></div>
        <p class="v2-muted">{{item.steps.length}} 步骤 · {{item.assertions.length}} 断言 · 规则摘要 {{short(item.rule_digest)}}</p>
        <details><summary>需求、依据及断言</summary><dl class="v2-definition"><dt>需求引用</dt><dd>{{showValue(item.requirement_refs)}}</dd><dt>独立预期来源</dt><dd>{{showValue(item.oracle_source)}}</dd><dt>前置条件</dt><dd>{{item.preconditions.join('；')||'—'}}</dd><dt>清理策略</dt><dd>{{item.cleanup||'—'}}</dd></dl><ul><li v-for="a in item.assertions" :key="a.assertion_id">{{a.kind}} · {{targetLabel(a.target)}} · {{showValue(a.expected,a.kind)}}</li></ul></details>
        <div class="v2-row v2-actions"><button v-if="item.review_state==='draft'" class="button button-main" @click="review(item,'approve')">人工批准</button><button class="button button-quiet" @click="editCase(item)">编辑新版本</button><button class="button button-quiet" :disabled="busy" @click="duplicate(item)">复制草稿</button><button class="button button-quiet" @click="loadHistory(item)">版本历史</button><button v-if="item.review_state!=='retired'" class="button button-quiet" @click="review(item,'retire')">停用版本</button></div>
       </article>
       <section v-if="historyId" class="v2-subpanel"><div class="v2-row v2-between"><h3>用例版本历史</h3><button class="button button-quiet" @click="historyId=''">关闭历史</button></div><p v-if="historyBusy">正在读取历史…</p><template v-else><label>固定用例版本<select v-model.number="historyVersion"><option v-for="h in histories" :key="h.case_version" :value="h.case_version">v{{h.case_version}} · {{statusLabel(h.review_state)}} · {{formatDate(h.created_at)}}</option></select></label><div v-if="historyCase"><p>规则摘要：{{short(historyCase.rule_digest)}}</p><pre class="v2-json">{{JSON.stringify({requirement_refs:historyCase.requirement_refs,oracle_source:historyCase.oracle_source,steps:historyCase.steps,assertions:historyCase.assertions},null,2)}}</pre><div class="v2-row v2-actions"><button v-if="historyCase.review_state==='draft'" class="button button-quiet" @click="review(historyCase,'approve')">批准历史版本</button><button class="button button-quiet" @click="duplicate(historyCase)">复制此版本为草稿</button></div></div></template></section>
      </section>
      <section class="v2-panel"><h3>下一步：选择用例并执行</h3><p class="v2-muted">当前选中的项目快照会固定到新运行。仅显示最新已批准用例，需历史版本复测可在关联影响中选择。</p><button class="button button-main" @click="chooseSection('run')">进入执行与复核</button></section>
     </template>
     <template v-if="section==='run'">
      <section class="v2-panel" aria-label="新建功能验收"><h2>新建功能验收</h2><p class="v2-muted">固定目标快照：{{short(project.revision)}} · 不调用 AI · 仅执行人工批准规则。</p><p v-if="!project.can_run" class="v2-notice">此版本尚不可执行，请回项目页查看缺口。</p><div class="v2-row v2-actions"><button class="button button-quiet" :disabled="!approved.length" @click="selectedCaseIds=approved.map(c=>c.case_id).slice(0,30)">全选已批准（最多 30）</button><button class="button button-quiet" @click="selectedCaseIds=[]">清空选择</button></div><div class="v2-checkgroup v2-column"><label v-for="item in approved" :key="item.case_id" class="v2-check"><input type="checkbox" :value="item.case_id" v-model="selectedCaseIds"/>{{item.title}} · v{{item.case_version}}</label><p v-if="!approved.length" class="v2-muted">暂无已批准的最新用例。</p></div><button class="button button-main" :disabled="!canRun" @click="startRun()">{{busy?'正在提交…':'运行 '+validSelection.length+' 个用例'}}</button></section>
      <V2RunView v-if="run" :key="run.run_id" :run="run" :runs="runs" :project-cases="cases" :target-revision="project" :busy="busy" :stream="stream" @cancel="cancel" @retest="startRun" @analyze="analyze"/>
      <p v-else class="v2-muted">没有选中验收运行。</p>
     </template>
     <V2ApiCoverage v-if="section==='apiCoverage'" :key="projectId+':'+revisionId" :project="project" :run="run" :runs="runs"/>
     <V2Knowledge v-if="section==='knowledge'" :key="projectId+':'+revisionId" :project="project" :run="run" :runs="runs" @case-draft="requirementCase"/>
     <V2Analysis v-if="section==='analysis'" :key="projectId" :project="project" :run="run" :preferred-case="preferredCase" :preferred-task="preferredTask" @draft="draft"/>
    </template>
   </main>
  </div>
  <V2ProjectImport ref="projectImport" @created="imported"/>
  <V2CaseEditor ref="caseEditor" @saved="saved"/>
  <dialog ref="confirmDialog" class="v2-dialog" aria-label="人工审核用例" @cancel="confirmBusy&&$event.preventDefault()"><form @submit.prevent="confirmReview"><header class="v2-dialog-head"><h2>{{confirmState==='approve'?'人工审核批准':'停用用例版本'}}</h2><button type="button" class="button button-quiet" :disabled="confirmBusy" @click="confirmDialog?.close()">关闭</button></header><div v-if="confirmCase" class="v2-dialog-body"><h3>{{confirmCase.title}} · v{{confirmCase.case_version}}</h3><template v-if="confirmState==='approve'"><p class="v2-notice">请确认以下独立规则。批准固定版本后才可执行，AI 不代为批准。</p><dl class="v2-definition"><dt>需求引用</dt><dd>{{showValue(confirmCase.requirement_refs)}}</dd><dt>独立来源</dt><dd>{{showValue(confirmCase.oracle_source)}}</dd></dl><ul><li v-for="item in confirmCase.assertions" :key="item.assertion_id">{{item.kind}} · {{targetLabel(item.target)}} · {{showValue(item.expected,item.kind)}}</li></ul><label class="v2-check"><input type="checkbox" v-model="confirmChecked"/>我已核对真实需求、独立预期来源及所有断言。</label></template><template v-else><p>停用此版本后不能再次执行，已保存的运行历史不变。</p><label class="v2-check"><input type="checkbox" v-model="confirmChecked"/>确认停用此固定版本</label></template><p v-if="confirmError" class="v2-error" role="alert">{{confirmError}}</p></div><footer class="v2-dialog-actions"><button type="button" class="button button-quiet" :disabled="confirmBusy" @click="confirmDialog?.close()">取消</button><button class="button button-main" :disabled="!confirmChecked||confirmBusy">{{confirmState==='approve'?'确认批准':'确认停用'}}</button></footer></form></dialog>
  <dialog ref="bulkDialog" class="v2-dialog" aria-label="批量导入用例" @cancel="bulkBusy&&$event.preventDefault()"><form @submit.prevent="bulkImport"><header class="v2-dialog-head"><h2>批量导入用例草稿</h2><button type="button" class="button button-quiet" :disabled="bulkBusy" @click="bulkDialog?.close()">关闭</button></header><div class="v2-dialog-body"><p class="v2-muted">支持导出的结构或直接粘贴 JSON 数组；全部保存为草稿。需人工批准后执行。</p><label>选择 JSON 文件<input type="file" accept=".json,application/json" @change="bulkFile"/></label><label>批量用例 JSON<textarea v-model="bulkText" rows="10" required placeholder='{"cases":[{"title":"…","requirement_refs":["R1"],"steps":[],"assertions":[],"oracle_source":"独立需求"}]}'></textarea></label><p v-if="bulkError" class="v2-error" role="alert">{{bulkError}}</p></div><footer class="v2-dialog-actions"><button type="button" class="button button-quiet" :disabled="bulkBusy" @click="bulkDialog?.close()">取消</button><button class="button button-main" :disabled="bulkBusy||!bulkText.trim()">{{bulkBusy?'导入中…':'保存批量草稿'}}</button></footer></form></dialog>
 </div>
</template>
