<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { active, errorText, evidenceUrl, formatDate, parseList, query, read, short, statusLabel, tone, v2, v2Job, v2Project, v2Run, write } from './v2Api'
import type { Advice, AnalysisPreview, AnalysisRequest, AnalysisTask, Auth, CaseDefinition, ProjectRevision, Run, SourceDetail } from './v2Api'
const props=defineProps<{ project:ProjectRevision; run?:Run|null; preferredCase?:string; preferredTask?:AnalysisTask }>()
const emit=defineEmits<{ draft:[value:CaseDefinition] }>()
const auth=ref<Auth>()
const authConfirm=ref(false)
const authBusy=ref(false)
const authLoading=ref(true)
const authError=ref('')
const historyError=ref('')
const task=ref<AnalysisTask>(props.preferredTask||'T1')
const requirements=ref('')
const rules=ref('[]')
const targets=ref('[]')
const chosenCase=ref('')
const relatedJob=ref('')
const preview=ref<AnalysisPreview>()
const previewPayload=ref<AnalysisRequest>()
const previewSignature=ref('')
const busy=ref(false)
const previewBusy=ref(false)
const error=ref('')
const jobs=ref<Advice[]>([])
const selectedId=ref('')
const source=ref<SourceDetail>()
const sourceBusy=ref(false)
const sourceError=ref('')
const selectedJob=computed(()=>jobs.value.find(j=>j.job_id===selectedId.value))
const tasks:Record<AnalysisTask,string>={T1:'提取需求规则',T2:'起草用例',T3:'诊断已证实失败',T4:'代码修改建议',T5:'解释关联影响'}
const needsRun=computed(()=>['T3','T4','T5'].includes(task.value))
const needsFailed=computed(()=>task.value==='T3'||task.value==='T4')
const failedCases=computed(()=>[...new Set((props.run?.observations||[]).filter(o=>o.status==='FAIL').map(o=>o.case_id))].map(id=>({id,title:props.run?.cases.find(c=>c.case_id===id)?.title||id})))
const priorDiagnostics=computed(()=>jobs.value.filter(j=>j.task==='T3'&&j.status==='complete'&&j.run_id===props.run?.run_id&&j.case_id===chosenCase.value))
const matchesRun=computed(()=>!!props.run&&props.run.project_id===props.project.project_id&&!active(props.run.status))
const signature=computed(()=>JSON.stringify([props.project.project_id,props.project.revision,props.run?.run_id,task.value,requirements.value,rules.value,targets.value,chosenCase.value,relatedJob.value,auth.value?.authorized]))
// Unknown authorization is not equivalent to an explicitly disabled project.
const authReady=computed(()=>!!auth.value && auth.value.project_id===props.project.project_id && !authLoading.value && !authBusy.value && !authError.value)
const authLabel=computed(()=>authLoading.value?'读取授权中':authBusy.value?'授权变更中':!authReady.value?'授权状态未知':auth.value?.authorized?'本项目已授权':'默认关闭')
const canPreview=computed(()=>authReady.value && !busy.value && !previewBusy.value && (!needsRun.value||matchesRun.value) && (!needsFailed.value||!!chosenCase.value))
const canSubmit=computed(()=>authReady.value && !!auth.value?.authorized && !!preview.value?.authorized && !!previewPayload.value && previewSignature.value===signature.value && !busy.value && !previewBusy.value)
let generation=0,sourceGeneration=0,listRequest=0,previewRequest=0
let poll: number|undefined
let polling=false
const label=(job:Advice)=>tasks[job.task]||job.task
function resetPreview(){
 ++previewRequest
 previewBusy.value=false
 preview.value=undefined;previewPayload.value=undefined;previewSignature.value='';error.value=''
}
watch(signature,resetPreview,{flush:'sync'})
watch(()=>auth.value?.authorized,()=>{authConfirm.value=false})
function chooseCase(){
 chosenCase.value=failedCases.value.some(x=>x.id===props.preferredCase)?props.preferredCase||'':failedCases.value[0]?.id||''
 relatedJob.value=''
}
watch(()=>[props.run?.run_id,props.preferredCase],chooseCase,{immediate:true})
watch(task,()=>{relatedJob.value='';if(needsFailed.value&&!chosenCase.value)chooseCase()})
watch(selectedId,()=>{++sourceGeneration;source.value=undefined;sourceError.value='';sourceBusy.value=false})
async function reload(reset=false) {
 if((polling||authBusy.value)&&!reset)return
 const id=props.project.project_id, gen=generation, request=++listRequest
 const current=()=>gen===generation&&request===listRequest&&id===props.project.project_id
 polling=true;authLoading.value=true;authError.value='';historyError.value=''
 try {
  const [a,j]=await Promise.allSettled([read<Auth>(v2Project(id)+'/analysis-authorization'),read<Advice[]>(v2+'/analysis'+query({project_id:id}))])
  if(!current())return
  if(a.status==='fulfilled'&&a.value&&a.value.project_id===id&&typeof a.value.authorized==='boolean')auth.value=a.value
  else {
   auth.value=undefined;resetPreview()
   authError.value=a.status==='rejected'?errorText(a.reason):'服务返回的授权状态与当前项目不一致。'
  }
  if(j.status==='fulfilled'&&Array.isArray(j.value)){
   jobs.value=j.value
   if(!j.value.some(row=>row.job_id===selectedId.value))selectedId.value=j.value[0]?.job_id||''
  }else historyError.value=j.status==='rejected'?errorText(j.reason):'服务返回的分析历史格式不正确。'
 }finally{if(current()){polling=false;authLoading.value=false}}
}
function schedule() {
 if(poll!==undefined)window.clearInterval(poll)
 poll=window.setInterval(()=>{if(!busy.value&&!previewBusy.value&&!authBusy.value&&jobs.value.some(j=>active(j.status)))void reload()},1800)
}
function projectReset(){
 ++generation;++listRequest;polling=false;busy.value=false;authBusy.value=false;authLoading.value=true;authError.value='';historyError.value='';auth.value=undefined;authConfirm.value=false;jobs.value=[];selectedId.value='';requirements.value='';rules.value='[]';targets.value='[]';task.value=props.preferredTask||'T1';chooseCase();resetPreview();void reload(true)
}
watch(()=>props.project.project_id,projectReset)
onMounted(()=>{void reload(true);schedule()})
onUnmounted(()=>{++generation;++sourceGeneration;++listRequest;++previewRequest;if(poll!==undefined)window.clearInterval(poll)})
async function authorize(value:boolean) {
 if(!authReady.value||value&&!authConfirm.value)return
 const id=props.project.project_id,gen=generation
 ++listRequest;polling=false;authBusy.value=true;resetPreview()
 try{
  const result=await write<Auth>(v2Project(id)+'/analysis-authorization',{authorized:value},'PUT')
  if(gen!==generation||id!==props.project.project_id)return
  if(result.project_id!==id||typeof result.authorized!=='boolean')throw new Error('授权变更未能确认。')
  auth.value=result;authConfirm.value=false;await reload(true)
 }catch(err){if(gen===generation){auth.value=undefined;authLoading.value=false;authError.value='授权变更未能确认：'+errorText(err);resetPreview()}}
 finally{if(gen===generation)authBusy.value=false}
}
function makeRequest():AnalysisRequest{
 const req:AnalysisRequest={project_id:props.project.project_id,revision:props.project.revision,task:task.value}
 if(task.value==='T1')req.requirements=requirements.value
 if(task.value==='T2'){req.rules=parseList(rules.value,'需求规则');req.targets=parseList(targets.value,'测试定位')}
 if(needsRun.value){
  if(!matchesRun.value||!props.run)throw new Error('先选择同一项目下已结束的真实验收运行。')
  req.run_id=props.run.run_id;req.revision=props.run.revision
 }
 if(needsFailed.value){
  if(!chosenCase.value)throw new Error('没有已证实失败的用例可供诊断。')
  req.case_id=chosenCase.value
 }
 if(task.value==='T4'&&relatedJob.value)req.related_job_id=relatedJob.value
 return req
}
async function requestPreview() {
 if(!canPreview.value)return
 const gen=generation,sig=signature.value,request=++previewRequest
 const current=()=>gen===generation&&request===previewRequest&&sig===signature.value
 previewBusy.value=true;error.value='';preview.value=undefined;previewPayload.value=undefined;previewSignature.value=''
 try{
  const req=makeRequest()
  const result=await write<AnalysisPreview>(v2+'/analysis/preview',req)
  if(!current())return
  if(result.authorized!==auth.value?.authorized){
   resetPreview()
   await reload(true)
   if(gen===generation)error.value='服务器授权状态已变化，请重新生成预览。'
   return
  }
  preview.value=result;previewPayload.value=req;previewSignature.value=sig
 }catch(err){if(current())error.value=errorText(err)}
 finally{if(current())previewBusy.value=false}
}
async function submit() {
 if(!canSubmit.value||!preview.value||!previewPayload.value)return
 const gen=generation,sig=signature.value
 busy.value=true;error.value=''
 try{
  const job=await write<Advice>(v2+'/analysis',{...previewPayload.value,preview_digest:preview.value.preview_digest})
  if(gen!==generation)return
  jobs.value=[job,...jobs.value.filter(j=>j.job_id!==job.job_id)];selectedId.value=job.job_id
  if(sig===signature.value){preview.value=undefined;previewPayload.value=undefined}
 }catch(err){if(gen===generation)error.value=errorText(err)}
 finally{if(gen===generation)busy.value=false}
}
async function cancelJob(job:Advice) {
 if(busy.value)return
 const gen=generation
 busy.value=true;error.value=''
 try{
  const result=await write<Advice>(v2Job(job.job_id)+'/cancel',{})
  if(gen===generation)jobs.value=jobs.value.map(j=>j.job_id===job.job_id?result:j)
 }catch(err){if(gen===generation)error.value=errorText(err)}
 finally{if(gen===generation)busy.value=false}
}
function takeRules(job:Advice) {
 rules.value=JSON.stringify(job.rules,null,2);task.value='T2'
}
async function openSource(job:Advice,refId:string){
 if(!job.run_id)return
 const gen=++sourceGeneration,id=job.job_id
 sourceBusy.value=true;source.value=undefined;sourceError.value=''
 try{
  const detail=await read<SourceDetail>(v2Run(job.run_id)+'/source/'+encodeURIComponent(refId))
  if(gen===sourceGeneration&&id===selectedId.value)source.value=detail
 }catch(err){if(gen===sourceGeneration)sourceError.value=errorText(err)}
 finally{if(gen===sourceGeneration)sourceBusy.value=false}
}
</script>
<template>
 <section class="v2-panel" aria-label="本地千问授权与分析">
  <div class="v2-row v2-between"><div><p class="eyebrow">LOCAL MODEL / ADVISORY ONLY</p><h2>本地 AI 分析</h2></div><span class="badge" :data-tone="authReady&&auth?.authorized?'pass':'muted'" aria-live="polite">{{authLabel}}</span></div>
  <p class="v2-muted">仅允许已配置的本机回环千问；不更换模型、不出网。模型只能草拟规则、诊断或解释，不能批准用例、修改源码或改变功能状态。</p>
  <div class="v2-subpanel">
   <h3>项目独立授权</h3>
   <p class="v2-muted">{{auth?.model||'现有本地千问'}} · 只发送经预览的脱敏必要字段</p>
   <details v-if="auth?.allowed_fields?.length"><summary>允许发送的字段</summary><ul><li v-for="field in auth.allowed_fields" :key="field">{{field}}</li></ul></details>
   <p v-if="authLoading" class="v2-muted" role="status">正在读取本项目授权状态，确认后才能预览。</p>
   <template v-else-if="authError"><p class="v2-error" role="alert">授权状态读取失败：{{authError}}</p><button class="button button-quiet" :disabled="authBusy" @click="reload(true)">重新读取授权状态</button></template>
   <p v-else-if="authBusy" class="v2-muted" role="status">正在变更并核验项目授权状态…</p>
   <template v-else-if="authReady&&!auth?.authorized"><label class="v2-check"><input type="checkbox" v-model="authConfirm"/>我允许本项目经明确预览后，将必要需求、失败观察及候选片段发送给本机千问。</label><button class="button button-main" :disabled="!authConfirm" @click="authorize(true)">授权本项目</button></template>
   <template v-else-if="authReady"><button class="button button-quiet" @click="authorize(false)">撤销本地分析授权</button><small class="v2-muted"> 撤销后不发送新任务，历史建议仍独立保留。</small></template>
  </div>
  <section class="v2-subpanel">
   <h3>生成分析预览</h3>
   <label>分析任务<select v-model="task"><option v-for="(title,key) in tasks" :key="key" :value="key">{{title}}</option></select></label>
   <label v-if="task==='T1'">需求原文（文本 / Markdown，以空行分段）<textarea v-model="requirements" rows="5" maxlength="12000" placeholder="粘贴独立的需求文档，不含真实个人或业务数据。"></textarea></label>
   <template v-if="task==='T2'"><p class="v2-notice">必须先由人工核对规则原文与预期，不接受仅由页面实际结果推导的规则。</p><label>人工确认的规则 JSON 数组<textarea v-model="rules" rows="6" placeholder='[{"rule_id":"R1","condition":"","action":"...","expected":"...","passage_ids":["P1"]}]'></textarea></label><label>人工确认的测试目标 JSON 数组<textarea v-model="targets" rows="4" placeholder='[{"target_id":"T1","test_id":"total"}]'></textarea></label></template>
   <div v-if="needsRun" class="v2-notice">{{matchesRun&&run?'使用已结束的固定运行：'+short(run.run_id)+' · '+short(run.revision)+' · '+statusLabel(run.functional_status):'请先在执行页面选中已结束的同项目运行，再返回本地 AI。'}}</div>
   <label v-if="needsFailed">已证实失败的用例<select v-model="chosenCase"><option value="">选择失败用例</option><option v-for="value in failedCases" :key="value.id" :value="value.id">{{value.title}}</option></select></label>
   <label v-if="task==='T4'">关联既有诊断（可选）<select v-model="relatedJob"><option value="">不使用</option><option v-for="job in priorDiagnostics" :key="job.job_id" :value="job.job_id">{{short(job.job_id)}} · {{formatDate(job.created_at)}}</option></select></label>
   <div class="v2-row v2-actions"><button class="button button-quiet" :disabled="!canPreview" @click="requestPreview">{{busy||previewBusy?'正在处理…':'预览将发送的输入'}}</button><button v-if="preview" class="button button-main" :disabled="!canSubmit" @click="submit">{{preview.status==='blocked'?'记录受阻分析':'确认预览并提交本地分析'}}</button></div>
   <div v-if="preview" class="v2-subpanel"><div class="v2-row v2-between"><h4>真实请求预览</h4><span class="badge" :data-tone="tone(preview.status)">{{statusLabel(preview.status)}}</span></div><p class="v2-muted">{{preview.model}} · {{preview.input_bytes}} bytes · 尚未调用模型</p><pre class="v2-json">{{JSON.stringify(preview.input,null,2)}}</pre><ul v-if="preview.omissions.length||preview.limitations.length" class="v2-muted"><li v-for="line in [...preview.omissions,...preview.limitations]" :key="line">{{line}}</li></ul></div>
  </section>
  <p v-if="error" class="v2-error" role="alert">{{error}}</p>
  <section class="v2-subpanel">
   <div class="v2-row v2-between"><h3>独立分析任务历史</h3><button class="button button-quiet" :disabled="busy||previewBusy||authLoading||authBusy" @click="reload(true)">刷新分析任务</button></div>
   <p v-if="historyError" class="v2-error" role="alert">分析历史读取失败：{{historyError}}</p>
   <p v-if="!jobs.length" class="v2-muted">尚未提交分析任务。</p>
   <div class="v2-analysis-history">
    <button v-for="job in jobs" :key="job.job_id" type="button" class="v2-observation" :aria-pressed="job.job_id===selectedId" @click="selectedId=job.job_id"><span><strong>{{label(job)}}</strong><small>{{short(job.job_id)}} · {{short(job.revision)}}</small></span><span class="badge" :data-tone="tone(job.status)">{{statusLabel(job.status)}}</span></button>
   </div>
   <div v-if="selectedJob" class="v2-analysis-output">
    <div class="v2-row v2-between"><h4>{{label(selectedJob)}} · {{statusLabel(selectedJob.status)}}</h4><button v-if="active(selectedJob.status)" class="button button-stop" :disabled="busy" @click="cancelJob(selectedJob)">取消分析</button></div>
    <p class="v2-muted">本地模型调用 {{selectedJob.calls}} 次 · {{selectedJob.cached?'已缓存复用':'非缓存'}} · 阶段 {{selectedJob.phase}}<span v-if="selectedJob.duration_ms!=null"> · 耗时 {{selectedJob.duration_ms}} ms</span></p>
    <p class="v2-notice">以下为独立 AI 建议，不代替实测结论。</p>
    <ul v-if="selectedJob.limitations.length" class="v2-muted"><li v-for="line in selectedJob.limitations" :key="line">{{line}}</li></ul>
    <template v-if="selectedJob.facts.length"><h4>模型归纳的观察</h4><div v-for="(fact,i) in selectedJob.facts" :key="i" class="v2-subpanel"><p>{{fact.text}}</p><span v-if="selectedJob.run_id">证据：<a v-for="id in fact.evidence_ids" :key="id" class="text-link v2-evidence-id" :href="evidenceUrl(selectedJob.run_id,id)" target="_blank" rel="noopener">{{short(id)}}</a></span></div></template>
    <template v-if="selectedJob.hypotheses.length"><h4>可能原因（待验证）</h4><div v-for="(item,i) in selectedJob.hypotheses" :key="i" class="v2-subpanel"><p>{{item.cause}}</p><p>验证方式：{{item.verify}}</p><div class="v2-row v2-actions"><button v-for="ref in item.source_ref_ids" :key="ref" class="button button-quiet" @click="openSource(selectedJob,ref)">候选引用 {{short(ref)}}</button><a v-for="id in item.evidence_ids" v-if="selectedJob.run_id" :key="id" class="text-link" :href="evidenceUrl(selectedJob.run_id,id)" target="_blank" rel="noopener">证据 {{short(id)}}</a></div></div></template>
    <template v-if="selectedJob.suggestions.length"><h4>修改建议（需人工复核）</h4><div v-for="(item,i) in selectedJob.suggestions" :key="i" class="v2-subpanel"><p>{{item.change}}</p><button class="button button-quiet" @click="openSource(selectedJob,item.source_ref_id)">查看对应真实源码片段</button><div class="v2-form-grid" v-if="item.before!=null&&item.after!=null"><div><small>原文片段</small><pre class="v2-json">{{item.before}}</pre></div><div><small>建议修改（未写入）</small><pre class="v2-json">{{item.after}}</pre></div></div><p v-if="item.side_effects.length">可能副作用：{{item.side_effects.join('；')}}</p><p v-if="item.retest_case_ids.length">建议复测：{{item.retest_case_ids.join('、')}}</p></div></template>
    <template v-if="selectedJob.rules.length"><h4>候选规则（需人工确认）</h4><pre class="v2-json">{{JSON.stringify(selectedJob.rules,null,2)}}</pre><button class="button button-quiet" @click="takeRules(selectedJob)">复制规则至起草表单</button></template>
    <template v-if="selectedJob.conflicts.length"><h4>冲突与待确认</h4><pre class="v2-json">{{JSON.stringify(selectedJob.conflicts,null,2)}}</pre></template>
    <template v-if="selectedJob.questions.length"><h4>待回答的问题</h4><ul><li v-for="(q,i) in selectedJob.questions" :key="i">{{q}}</li></ul></template>
    <template v-if="selectedJob.drafts.length"><h4>建议用例草稿</h4><div class="v2-subpanel" v-for="(draft,i) in selectedJob.drafts" :key="i"><strong>{{draft.title}}</strong><pre class="v2-json">{{JSON.stringify(draft,null,2)}}</pre><button class="button button-quiet" @click="emit('draft',draft)">转入人工用例编辑</button></div></template>
    <template v-if="selectedJob.impacts.length"><h4>影响解释（非功能判定）</h4><pre class="v2-json">{{JSON.stringify(selectedJob.impacts,null,2)}}</pre><p v-if="selectedJob.expand_regression" class="v2-notice">建议扩大回归覆盖。</p></template>
    <p v-if="sourceBusy" class="v2-muted">读取关联源码…</p><p v-if="sourceError" class="v2-error" role="alert">{{sourceError}}</p><div v-if="source" class="v2-code-view"><h4>{{source.path}} · {{source.symbol}}</h4><pre><span v-for="line in source.lines" :key="line.line" class="v2-code-line"><b>{{line.line}}</b><code>{{line.text}}</code></span></pre></div>
   </div>
  </section>
 </section>
</template>
