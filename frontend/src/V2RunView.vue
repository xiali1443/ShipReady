<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import V2RuntimeTrace from './V2RuntimeTrace.vue'
import { active, errorText, evidenceUrl, formatDate, query, read, short, showValue, statusLabel, targetLabel, tone, v2, v2Run } from './v2Api'
import type { Advice, CaseVersion, Comparison, Impact, Observation, ProjectRevision, Run, SourceDetail, SourceRef, SourceResult } from './v2Api'
const props=defineProps<{ run:Run; runs:Run[]; projectCases:CaseVersion[]; targetRevision?:ProjectRevision; busy:boolean; stream:string }>()
const emit=defineEmits<{ cancel:[]; retest:[ids:string[],versions:Record<string,number>]; analyze:[run:Run,caseId?:string] }>()
const picked = ref('')
const diag = ref<SourceResult>()
const impact = ref<Impact>()
const sourceDetail = ref<SourceDetail>()
const sourceBusy = ref(false)
const diagBusy = ref(false)
const diagError = ref('')
const sourceError = ref('')
const chosenRefs = ref<string[]>([])
const allRetest = ref(false)
const lightbox = ref<HTMLDialogElement>()
const imageUrl = ref('')
const imageReady = ref(false)
const imageError = ref(false)
const baselineId = ref('')
const comparison = ref<Comparison>()
const advisoryJobs=ref<Advice[]>([])
const advisoryError=ref('')
const advisoryBusy=ref(false)
const compareError = ref('')
const comparing = ref(false)
let token=0, detailToken=0, compareToken=0, advisoryToken=0
const observations = computed(()=>props.run.observations.filter(o=>o.kind!=='step'||o.status!=='OBSERVED'))
const key = (o:Observation)=>o.case_id+':'+o.assertion_id+':'+(o.step_id||'')
const pickedObservation = computed(()=>observations.value.find(o=>key(o)===picked.value) || observations.value.find(o=>o.status==='FAIL') || observations.value[0])
const linkedEvidence = computed(()=>props.run.evidence.filter(item=>pickedObservation.value?.evidence_ids.includes(item.evidence_id)))
const screenshot = computed(()=>linkedEvidence.value.find(item=>item.kind==='screenshot' && item.available!==false))
const screenshotUrl = computed(()=>screenshot.value?evidenceUrl(props.run.run_id,screenshot.value.evidence_id):'')
const done = computed(()=>!active(props.run.status))
const baselines=computed(()=>props.runs.filter(r=>r.run_id!==props.run.run_id&&r.project_id===props.run.project_id&&!active(r.status)))
const selectedRows=computed(()=>props.run.cases.length?props.run.cases:props.run.planned_cases||[])
const casesById=computed(()=>new Map(props.projectCases.map(c=>[c.case_id,c])))
const refNames=computed(()=>new Map([...(diag.value?.source_refs||[]),...(impact.value?.changed_refs||[]),...(impact.value?.related_refs||[])].map(r=>[r.ref_id,r])))
const approvedCases=computed(()=>props.projectCases.filter(c=>c.review_state==='approved'))
const availableRecommendation=computed(()=> (impact.value?.recommended_case_ids||[]).filter(id=>!!(impact.value?.recommended_case_versions?.[id] || casesById.value.get(id)?.review_state==='approved')))
const selectedRetest=computed(()=>allRetest.value?approvedCases.value.map(c=>c.case_id):chosenRefs.value.filter(id=>availableRecommendation.value.includes(id)))
const canRetest=computed(()=>!!props.targetRevision?.can_run && selectedRetest.value.length>0 && selectedRetest.value.length<=30 && !props.busy)
const eventRows=computed(()=>[...props.run.events].sort((a,b)=>b.seq-a.seq).slice(0,30))
const compareLabel=(val:string)=>({REGRESSION:'回归',FIXED:'已修复',STILL_FAILING:'仍失败',UNCHANGED_PASS:'仍通过',INCOMPARABLE:'不可比较'} as Record<string,string>)[val]||val
const compareReason=(val:string)=>({SAME_RULE_WITH_VERIFIED_EVIDENCE:'同一规则且证据已核验',RULE_DEFINITION_CHANGED:'验收规则发生变化',CASE_MISSING:'基线或当前不存在该用例',EVIDENCE_OR_RESULT_UNVERIFIED:'实测结果或证据未核实',RUN_CANCELLED:'运行已取消'} as Record<string,string>)[val]||val
const basis=(val?:string)=>({static:'静态关系',runtime_trace:'运行轨迹',heuristic:'启发式',direct:'直接',indirect:'间接'} as Record<string,string>)[val||'']||val||'未标明'
function chooseObservation(o:Observation) {
 picked.value=key(o);lightbox.value?.close()
}
function reset() {
 ++token;++detailToken;++compareToken;++advisoryToken
 advisoryJobs.value=[];advisoryError.value='';advisoryBusy.value=false
 picked.value='';diag.value=undefined;impact.value=undefined;sourceDetail.value=undefined
 diagBusy.value=false;sourceBusy.value=false;diagError.value='';sourceError.value=''
 chosenRefs.value=[];allRetest.value=false
 baselineId.value=baselines.value[0]?.run_id||''; comparison.value=undefined;compareError.value='';comparing.value=false
 lightbox.value?.close()
}
watch(()=>props.run.run_id,()=>{reset();if(done.value)void loadAdvisory()},{immediate:true})
watch(done,ready=>{if(ready)void loadAdvisory()})
watch(screenshotUrl,()=>{ imageReady.value=false;imageError.value=false;lightbox.value?.close() })
watch(baselineId,()=>{++compareToken;comparison.value=undefined;compareError.value='';comparing.value=false})
onUnmounted(()=>{++token;++detailToken;++compareToken;++advisoryToken})
async function loadAdvisory(){
 const id=props.run.run_id, scope=++advisoryToken
 advisoryBusy.value=true;advisoryError.value=''
 try {
  const q=query({project_id:props.run.project_id,run_id:id})
  const [local,agent]=await Promise.allSettled([read<Advice[]>(v2+'/analysis'+q),read<Advice[]>(v2+'/analysis/agent/jobs'+q)])
  if(scope===advisoryToken&&props.run.run_id===id){
   advisoryJobs.value=[...(local.status==='fulfilled'?local.value:[]),...(agent.status==='fulfilled'?agent.value:[])].filter(j=>j.project_id===props.run.project_id&&j.run_id===id)
   if(local.status==='rejected')advisoryError.value=errorText(local.reason)
   else if(agent.status==='rejected')advisoryError.value='独立工单历史不可读：'+errorText(agent.reason)
  }
 }catch(err){if(scope===advisoryToken)advisoryError.value=errorText(err)}
 finally{if(scope===advisoryToken)advisoryBusy.value=false}
}
async function diagnostics() {
 if(diagBusy.value||!done.value)return
 const run=props.run.run_id, scope=++token
 diagBusy.value=true;diagError.value='';sourceDetail.value=undefined;sourceError.value='';++detailToken
 try {
  const [a,b]=await Promise.allSettled([read<SourceResult>(v2Run(run)+'/source'),read<Impact>(v2Run(run)+'/impact')])
  if(scope!==token||run!==props.run.run_id)return
  if(a.status==='fulfilled')diag.value=a.value
  if(b.status==='fulfilled'){impact.value=b.value;chosenRefs.value=availableRecommendation.value.slice(0,30);allRetest.value=false}
  const problems=[a,b].flatMap(x=>x.status==='rejected'?[errorText(x.reason)]:[])
  if(problems.length)diagError.value=problems.join('；')
 }catch(err){if(scope===token)diagError.value=errorText(err)}
 finally{if(scope===token)diagBusy.value=false}
}
async function openRef(refId:string) {
 const scope=++detailToken, run=props.run.run_id
 sourceBusy.value=true;sourceDetail.value=undefined;sourceError.value=''
 try {
  const value=await read<SourceDetail>(v2Run(run)+'/source/'+encodeURIComponent(refId))
  if(scope===detailToken&&run===props.run.run_id)sourceDetail.value=value
 }catch(err){if(scope===detailToken)sourceError.value=errorText(err)}
 finally{if(scope===detailToken)sourceBusy.value=false}
}
function openImage() {
 if(!screenshotUrl.value||!imageReady.value)return
 imageUrl.value=screenshotUrl.value;lightbox.value?.showModal()
}
function retest() {
 if(!canRetest.value)return
 const versions:Record<string,number>={}
 for(const id of selectedRetest.value) {
  const v=!allRetest.value?impact.value?.recommended_case_versions?.[id]:undefined
  const version=v||casesById.value.get(id)?.case_version
  if(version)versions[id]=version
 }
 emit('retest',selectedRetest.value.slice(),versions)
}
async function compare() {
 if(!baselineId.value||comparing.value)return
 const scope=++compareToken,run=props.run.run_id,baseline=baselineId.value
 comparing.value=true;compareError.value='';comparison.value=undefined
 try {
  const value=await read<Comparison>(v2Run(run)+'/compare'+query({baseline_run_id:baseline}))
  if(scope===compareToken&&run===props.run.run_id&&baseline===baselineId.value)comparison.value=value
 }catch(err){if(scope===compareToken)compareError.value=errorText(err)}
 finally{if(scope===compareToken)comparing.value=false}
}
</script>

<template>
 <section class="v2-run-view" aria-label="实测运行详情">
  <header class="v2-panel">
   <div class="v2-row v2-between"><div><p class="eyebrow">FUNCTIONAL / BROWSER EVIDENCE</p><h2>本轮功能验收 <span class="badge" :data-tone="tone(run.functional_status)" aria-live="polite">{{statusLabel(run.functional_status)}}</span></h2></div><button v-if="active(run.status)" class="button button-stop" :disabled="busy" @click="emit('cancel')">取消运行</button></div>
   <p class="v2-muted v2-wrap">运行：{{run.run_id}} · {{formatDate(run.created_at)}} · 固定版本：{{run.revision}}</p>
   <p class="v2-muted">功能状态由真实浏览器及接口证据决定。模型分析独立、默认不调用；功能报告不等待 AI。 <span v-if="active(run.status)" class="badge">{{stream}}</span></p>
   <p v-if="run.recorded_status" class="v2-notice">历史状态：{{statusLabel(run.recorded_status)}}。部分证据无法核验，当前结论已重新评估。</p>
   <div v-if="done" class="v2-row v2-actions"><a class="button button-quiet" :href="v2Run(run.run_id)+'/report.html'" target="_blank" rel="noopener">HTML 报告</a><a class="button button-quiet" :href="v2Run(run.run_id)+'/report.json'" download>JSON 报告</a><a class="button button-quiet" :href="v2Run(run.run_id)+'/report.pdf'" download>PDF 报告</a><a class="button button-quiet" :href="v2Run(run.run_id)+'/FIX_TASKS.md'" download>修复任务</a><button class="button button-quiet" @click="emit('analyze',run,pickedObservation?.case_id)">AI 分析</button></div>
  </header>
  <section class="v2-panel">
   <h3>用例及实测结论</h3>
   <div v-for="row in selectedRows" :key="row.case_id" class="v2-list-row">
    <div><strong>{{row.title}}</strong><small>固定用例 v{{row.case_version}} <span v-if="row.rule_digest" :title="row.rule_digest">· {{short(row.rule_digest)}}</span></small><small v-if="row.limitation">{{row.limitation}}</small></div><span class="badge" :data-tone="tone(row.status)">{{statusLabel(row.status||'QUEUED')}}</span>
   </div>
   <p v-if="!selectedRows.length" class="v2-muted">尚未记录用例结果。</p>
  </section>
  <section class="v2-panel" aria-label="原始验收证据">
   <h3>断言与原始证据</h3>
   <p v-if="!observations.length" class="v2-muted">尚无实际观察。不会把待执行或缺失证据标为通过。</p>
   <div v-else class="v2-observation-grid">
    <nav class="v2-observations" aria-label="选择断言">
     <button v-for="item in observations" :key="key(item)" type="button" :aria-pressed="pickedObservation&&key(pickedObservation)===key(item)" @click="chooseObservation(item)" class="v2-observation" >
      <span><strong>{{item.kind==='money_cents'?'金额验收':item.kind}}</strong><small>{{targetLabel(item.target)}} · {{item.assertion_id}}</small></span><span class="badge" :data-tone="tone(item.status)">{{statusLabel(item.status)}}</span>
     </button>
    </nav>
    <div v-if="pickedObservation" class="v2-observation-detail">
     <p class="v2-muted v2-wrap">用例：{{casesById.get(pickedObservation.case_id)?.title||pickedObservation.case_id}} · 断言 {{pickedObservation.assertion_id}} · {{targetLabel(pickedObservation.target)}}</p>
     <div class="v2-metrics"><div><small>独立预期</small><strong>{{showValue(pickedObservation.expected,pickedObservation.kind)}}</strong></div><div><small>实测实际</small><strong :data-tone="tone(pickedObservation.status)">{{showValue(pickedObservation.actual,pickedObservation.kind)}}</strong></div><div v-if="pickedObservation.difference!==undefined"><small>实际 − 预期</small><strong :data-tone="tone(pickedObservation.status)">{{showValue(pickedObservation.difference,pickedObservation.kind)}}</strong></div></div>
     <p v-if="pickedObservation.limitation" class="v2-notice">{{pickedObservation.limitation}}</p>
     <div v-if="screenshot && !imageError" class="v2-screenshot">
      <button type="button" class="v2-image-button" :disabled="!imageReady" aria-label="放大实测截图" @click="openImage"><img :key="screenshotUrl" :src="screenshotUrl" alt="本轮验收浏览器实测截图" @load="imageReady=true" @error="imageError=true"/></button>
      <div class="v2-row v2-between"><small class="v2-muted">版本固定的原始截图 · {{screenshot.filename}}</small><button class="button button-quiet" :disabled="!imageReady" @click="openImage">放大截图</button></div>
     </div>
     <p v-else class="v2-notice">{{imageError?'截图无法读取，请刷新核验。':'没有可核验截图；接口观察可能仅有 JSON 证据。'}}</p>
     <div class="v2-row v2-actions" aria-label="证据文件">
      <template v-for="e in linkedEvidence" :key="e.evidence_id"><a v-if="e.available!==false" class="button button-quiet" :href="evidenceUrl(run.run_id,e.evidence_id)" target="_blank" rel="noopener">{{e.kind==='screenshot'?'原始截图':e.kind==='api_observation'?'接口证据':'观察 JSON'}}</a><span v-else class="badge" data-tone="warn">{{e.filename}} · 无法核验</span></template>
     </div>
    </div>
   </div>
  </section>
  <V2RuntimeTrace :key="run.run_id" :run="run"/>
  <section v-if="done" class="v2-panel" aria-label="源码定位与影响">
   <div class="v2-row v2-between"><h3>源码定位与关联影响</h3><button class="button button-quiet" :disabled="diagBusy" @click="diagnostics">{{diagBusy?'读取分析…':diag||impact?'刷新定位与影响':'加载定位与影响'}}</button></div>
   <p class="v2-muted">源码定位是候选，静态调用关系仅提示复测，不直接证明根因或其他功能失败。</p>
   <p v-if="diagError" role="alert" class="v2-error">{{diagError}}</p>
   <div v-if="diag||impact||sourceDetail||sourceBusy||sourceError" class="v2-diagnostic-grid">
    <div>
     <h4>候选源码 <span v-if="diag" class="badge" :data-tone="diag.source_binding==='verified'?'pass':'warn'">{{diag.source_binding==='verified'?'已验证快照':'版本绑定未验证'}}</span></h4>
     <p v-if="diag&&!diag.source_refs.length" class="v2-muted">未找到有依据的候选位置。</p>
     <div v-for="item in diag?.source_refs||[]" :key="item.ref_id" class="v2-subpanel">
      <button class="v2-link-button" @click="openRef(item.ref_id)">{{item.symbol}} · {{item.path}}:{{item.start_line}}–{{item.end_line}}</button>
      <p class="v2-muted">{{basis(item.basis)}} · {{item.reason}}</p>
     </div>
     <details v-if="diag?.limitations.length"><summary>定位边界与限制</summary><ul><li v-for="item in diag.limitations" :key="item">{{item}}</li></ul></details>
    </div>
    <div>
     <h4>只读源码快照</h4>
     <p v-if="sourceBusy" class="v2-muted">正在校验并读取源码…</p>
     <p v-if="sourceError" role="alert" class="v2-error">{{sourceError}}</p>
     <div v-if="sourceDetail" class="v2-code-view">
      <p class="v2-wrap">{{sourceDetail.path}} · {{sourceDetail.symbol}}</p><small>{{sourceDetail.start_line}}–{{sourceDetail.end_line}} · {{short(sourceDetail.snippet_hash)}}</small>
      <pre><span v-for="line in sourceDetail.lines" :key="line.line" class="v2-code-line"><b>{{line.line}}</b><code>{{line.text}}</code></span></pre>
     </div>
     <p v-else-if="!sourceBusy&&!sourceError" class="v2-muted">点击候选或影响路径上的函数，查看该版本真实行号。</p>
    </div>
   </div>
   <div v-if="impact" class="v2-impact">
    <h4>{{impact.kind==='actual_revision_diff'?'真实版本差异的静态影响':'候选修改的预测影响'}}</h4>
    <div v-if="impact.changed_refs.length" class="v2-row v2-actions"><button v-for="item in impact.changed_refs" :key="item.ref_id" class="button button-quiet" @click="openRef(item.ref_id)">{{item.symbol}} {{item.start_line}}–{{item.end_line}}</button></div>
    <p v-if="!impact.affected_features.length" class="v2-muted">未确认关联路径。不能因此断言没有风险。</p>
    <details v-for="(feature,index) in impact.affected_features" :key="feature.feature_id" class="v2-subpanel" :open="index<3">
     <summary>{{feature.name}} · {{basis(feature.relationship)}} · {{basis(feature.basis)}} · {{feature.case_ids.length}} 个关联用例</summary>
     <div class="v2-path" v-if="feature.path_ref_ids?.length"><template v-for="(id,index) in feature.path_ref_ids" :key="id"><span v-if="index">→</span><button class="v2-link-button" @click="openRef(id)">{{refNames.get(id)?.symbol||short(id)}}</button></template></div>
     <small class="v2-muted">{{feature.case_ids.map(id=>casesById.get(id)?.title||id).join('、')||'尚无已登记用例'}}</small>
    </details>
    <details v-if="impact.edges.length"><summary>源码调用边（{{impact.edges.length}}）</summary><ul class="v2-pathlist"><li v-for="edge in impact.edges" :key="edge.from_ref_id+edge.to_ref_id+edge.relation"><button class="v2-link-button" @click="openRef(edge.from_ref_id)">{{edge.from_symbol}}</button> → <button class="v2-link-button" @click="openRef(edge.to_ref_id)">{{edge.to_symbol}}</button> · {{basis(edge.basis)}} · {{edge.relation}}{{edge.line?' · 行 '+edge.line:''}}</li></ul></details>
    <div v-if="impact.unknowns.length" class="v2-notice"><strong>未知关系{{impact.expand_regression?'，建议扩大复测':''}}</strong><ul><li v-for="item in impact.unknowns" :key="item">{{item}}</li></ul></div>
    <div class="v2-subpanel">
     <h4>创建关联用例复测</h4><p class="v2-muted v2-wrap">目标为上方当前所选快照：{{targetRevision?.revision||'未选版本'}}。创建新运行，不改变旧记录。最多 30 个批准用例。</p>
     <label class="v2-check"><input type="checkbox" v-model="allRetest"/>改为全量已批准用例（{{approvedCases.length}}）</label>
     <div v-if="!allRetest" class="v2-checkgroup v2-column"><label v-for="id in availableRecommendation" :key="id" class="v2-check"><input type="checkbox" :value="id" v-model="chosenRefs"/>{{casesById.get(id)?.title||id}} · v{{impact.recommended_case_versions?.[id]||casesById.get(id)?.case_version}}</label><small v-if="!availableRecommendation.length">当前没有可执行的推荐用例。</small></div>
     <button class="button button-main" :disabled="!canRetest" @click="retest">启动 {{selectedRetest.length}} 个用例复测</button>
    </div>
   </div>
  </section>
  <section v-if="done" class="v2-panel" aria-label="已保存的AI 建议">
   <div class="v2-row v2-between"><h3>本轮已保存的 AI 建议（独立于功能状态）</h3><button class="button button-quiet" :disabled="advisoryBusy" @click="loadAdvisory">刷新建议</button></div>
   <p class="v2-muted">此处仅读取已有任务，不会调用模型。建议、假设及实测事实分开记录。</p>
   <p v-if="advisoryError" class="v2-error" role="alert">{{advisoryError}}</p>
   <p v-else-if="!advisoryJobs.length" class="v2-muted">{{advisoryBusy?'正在读取已保存任务…':'当前运行尚无模型分析任务。'}}</p>
   <article v-for="job in advisoryJobs" :key="job.job_id" class="v2-subpanel">
    <div class="v2-row v2-between"><strong>{{job.task==='T3'?'失败诊断':job.task==='T4'?'代码修改建议':job.task==='T5'?'影响解释':job.task}}</strong><span class="badge" :data-tone="tone(job.status)">{{statusLabel(job.status)}}</span></div>
    <small>任务 {{short(job.job_id)}} · {{job.provider==='sol_agent'?'子智能体工单 · 平台未调用模型':'模型调用 '+job.calls+' 次'}}</small>
    <p v-for="(fact,index) in job.facts" :key="'f'+index">观察归纳：{{fact.text}}</p>
    <p v-for="(hyp,index) in job.hypotheses" :key="'h'+index">待验证原因：{{hyp.cause}}；{{hyp.verify}}</p>
    <div v-for="(item,index) in job.suggestions" :key="'s'+index"><p>建议（未写入）：{{item.change}}</p><button class="v2-link-button" @click="openRef(item.source_ref_id)">查看候选源码 {{short(item.source_ref_id)}}</button></div>
    <ul v-if="job.limitations.length" class="v2-muted"><li v-for="warning in job.limitations" :key="warning">{{warning}}</li></ul>
   </article>
  </section>
  <section v-if="done" class="v2-panel" aria-label="版本回归比较">
   <h3>版本回归比较</h3>
   <div v-if="baselines.length" class="v2-row v2-actions"><label>基准运行<select v-model="baselineId"><option v-for="entry in baselines" :value="entry.run_id" :key="entry.run_id">{{short(entry.revision)}} · {{statusLabel(entry.functional_status)}} · {{formatDate(entry.created_at)}}</option></select></label><button class="button button-quiet" :disabled="comparing||!baselineId" @click="compare">{{comparing?'比较中…':'比较同一验收规则'}}</button></div>
   <p v-else class="v2-muted">同项目至少需要两次历史运行。</p>
   <p v-if="compareError" class="v2-error" role="alert">{{compareError}}</p>
   <div v-if="comparison">
    <div class="v2-row v2-actions"><span class="badge" v-for="(count,label) in comparison.counts" :key="label">{{compareLabel(String(label))}}：{{count}}</span></div>
    <div v-for="row in comparison.cases" :key="row.case_id" class="v2-subpanel"><div class="v2-row v2-between"><strong>{{row.title}}</strong><span class="badge">{{compareLabel(row.classification)}}</span></div><p class="v2-muted">{{statusLabel(row.baseline_status)}} → {{statusLabel(row.current_status)}} · {{compareReason(row.reason)}}</p><div class="v2-form-grid"><div><strong>基准实际</strong><p v-for="o in row.baseline_observations" :key="key(o)">{{o.assertion_id}}: {{showValue(o.actual,o.kind)}}</p></div><div><strong>本轮实际</strong><p v-for="o in row.current_observations" :key="key(o)">{{o.assertion_id}}: {{showValue(o.actual,o.kind)}}</p></div></div></div>
   </div>
  </section>
  <details class="v2-panel"><summary>运行事件（{{run.events.length}}）</summary><ul class="v2-events"><li v-for="event in eventRows" :key="event.seq"><small>#{{event.seq}} · {{formatDate(event.ts)}} · {{event.type}}</small><p>{{event.message}}</p></li></ul><p v-if="!eventRows.length" class="v2-muted">尚无运行事件。</p></details>
  <dialog ref="lightbox" class="v2-lightbox" aria-label="实测截图放大"><header class="v2-row v2-between"><h3>原始实测截图</h3><button type="button" class="button button-quiet" @click="lightbox?.close()">关闭</button></header><img v-if="imageUrl" :src="imageUrl" alt="放大的原始实测截图"/></dialog>
 </section>
</template>
