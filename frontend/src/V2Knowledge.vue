<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { errorText, evidenceUrl, query, read, short, statusLabel, tone, v2, write } from './v2Api'
import type { ProjectRevision, Run } from './v2Api'
interface Requirement {
 requirement_id:string; requirement_version:number; reference:string; revision:string; title:string; review_state:string;
 source:{document:string;paragraph:string;text:string;format?:string;start_line?:number;end_line?:number};
 expected:string|null;scope:string|null;conflicts:string[];unknowns:string[];current_approved_reference?:string|null
}
interface MappedCase {case_id:string;case_version:number;status:string;reason:string;observation_refs?:{assertion_id:string;step_id?:string;status:string;evidence_ids:string[]}[]}
interface Coverage { project_id:string;revision:string;run_id?:string|null;run_selection:string;run_revision?:string|null;counts:Record<string,number>;rows:{reference:string;title:string;scope:string;expected:string;status:string;reason:string;mapped_cases:MappedCase[]}[];limitations:string[] }
const props=defineProps<{project:ProjectRevision; run?:Run|null; runs:Run[]}>()
const emit=defineEmits<{caseDraft:[reference:string,title:string]}>()
const base=computed(()=>v2+'/knowledge/projects/'+encodeURIComponent(props.project.project_id))
const requirements=ref<Requirement[]>([]), projectRequirements=ref<Requirement[]>([]), coverage=ref<Coverage>(), versions=ref<Requirement[]>([])
const runId=ref(''), expanded=ref(''), review=ref(''), confirmed=ref(false)
const loading=ref(false), coverageLoading=ref(false), historyLoading=ref(false), busy=ref(false)
const listError=ref(''), coverageError=ref(''), historyError=ref(''), error=ref(''), notice=ref('')
const edit=ref<Requirement>(), formOpen=ref(false)
const blank=()=>({title:'',document:'',paragraph:'',text:'',format:'text',startLine:'' as number|'',endLine:'' as number|'',expected:'',scope:'',conflicts:'',unknowns:''})
const form=ref(blank())
let version=0, listToken=0, coverageToken=0, historyToken=0
const otherRules=computed(()=>projectRequirements.value.filter(r=>r.revision!==props.project.revision))
const runs=computed(()=>props.runs.filter(r=>r.project_id===props.project.project_id))
const reasonLabels:Record<string,string>={NO_APPROVED_CASE_MAPPING:'尚无已批准的精确映射用例',STALE_REQUIREMENT_VERSION:'需求版本已变化，旧引用不能算作覆盖',CURRENT_CASE_NOT_APPROVED_OR_CHANGED:'当前用例未批准或已变更',NO_RUN_SELECTED:'尚未选择运行',RUN_REVISION_MISMATCH:'运行与需求快照不一致',VERIFIED_MAPPED_CASE_FAILURE:'已核验的相关用例失败',ALL_MAPPED_CASES_VERIFIED:'已映射用例均有可核验通过证据',MAPPED_CASES_NOT_SELECTED:'本轮未运行映射用例',MAPPED_CASES_NOT_FULLY_VERIFIED:'关联用例证据尚不完整'}
const reason=(raw:string)=>reasonLabels[raw]||raw
const states:Record<string,string>={approved_total:'已批准需求（分母）',mapped_total:'已有精确用例映射',PASS:'通过',FAIL:'失败',NOT_TESTED:'未测试',UNKNOWN:'未知'}
function current(token:number){return token===version}
async function loadRequirements(){
 const token=version, request=++listToken; loading.value=true; listError.value=''
 try{const [rows,all]=await Promise.all([read<Requirement[]>(base.value+'/requirements'+query({revision:props.project.revision})),read<Requirement[]>(base.value+'/requirements')]);if(current(token)&&request===listToken){requirements.value=rows;projectRequirements.value=all}}
 catch(e){if(current(token)&&request===listToken){requirements.value=[];projectRequirements.value=[];listError.value=errorText(e)}}
 finally{if(current(token)&&request===listToken)loading.value=false}
}
async function loadCoverage(){
 const token=version, request=++coverageToken, id=props.project.project_id, rev=props.project.revision, selected=runId.value
 coverageLoading.value=true;coverageError.value='';coverage.value=undefined
 try{const result=await read<Coverage>(base.value+'/coverage'+query({revision:rev,...(selected?{run_id:selected}:{})}));if(current(token)&&request===coverageToken){if(result.project_id!==id||result.revision!==rev||(result.run_id||'')!==selected)throw new Error('覆盖结果与所选范围不一致。');coverage.value=result}}
 catch(e){if(current(token)&&request===coverageToken)coverageError.value=errorText(e)}
 finally{if(current(token)&&request===coverageToken)coverageLoading.value=false}
}
function reset(){
 ++version;requirements.value=[];projectRequirements.value=[];coverage.value=undefined;versions.value=[];expanded.value='';review.value='';confirmed.value=false;edit.value=undefined;formOpen.value=false;form.value=blank();error.value='';notice.value='';busy.value=false;historyLoading.value=false
 runId.value=props.run?.revision===props.project.revision?props.run.run_id:''
 void loadRequirements();void loadCoverage()
}
watch(()=>[props.project.project_id,props.project.revision],reset,{immediate:true})
watch(runId,()=>void loadCoverage())
onUnmounted(()=>{++version})
function openForm(row?:Requirement){
 edit.value=row;formOpen.value=true;error.value='';notice.value=''
 form.value=row?{title:row.title,document:row.source.document,paragraph:row.source.paragraph,text:row.source.text,format:row.source.format||'text',startLine:row.source.start_line??'',endLine:row.source.end_line??'',expected:row.expected||'',scope:row.scope||'',conflicts:row.conflicts.join('\n'),unknowns:row.unknowns.join('\n')}:blank()
}
async function save(){
 if(busy.value)return
 const token=version, row=edit.value, f=form.value, path=base.value+'/requirements'+(row?'/'+encodeURIComponent(row.requirement_id)+'/revisions':'')
 busy.value=true;error.value='';notice.value=''
 try{
  const source={document:f.document.trim(),paragraph:f.paragraph.trim(),text:f.text,format:f.format,...(f.startLine!==''?{start_line:Number(f.startLine)}:{}),...(f.endLine!==''?{end_line:Number(f.endLine)}:{})}
  const result=await write<Requirement>(path,{revision:props.project.revision,title:f.title.trim(),source,expected:f.expected.trim()||null,scope:f.scope.trim()||null,conflicts:f.conflicts.split('\n').map(s=>s.trim()).filter(Boolean),unknowns:f.unknowns.split('\n').map(s=>s.trim()).filter(Boolean),...(row?{base_requirement_version:row.requirement_version}:{})})
  if(current(token)){formOpen.value=false;review.value='';notice.value='已保存需求草稿 '+result.reference+'，尚未批准。';await Promise.all([loadRequirements(),loadCoverage()]);if(expanded.value===result.requirement_id)await history(result,true)}
 }catch(e){if(current(token))error.value=errorText(e)}
 finally{if(current(token))busy.value=false}
}
async function history(row:Requirement,force=false){
 if(expanded.value===row.requirement_id&&!force){expanded.value='';++historyToken;versions.value=[];return}
 const token=version, request=++historyToken
 expanded.value=row.requirement_id;versions.value=[];historyLoading.value=true;historyError.value=''
 try{const result=await read<Requirement[]>(base.value+'/requirements/'+encodeURIComponent(row.requirement_id)+'/versions');if(current(token)&&request===historyToken)versions.value=result}
 catch(e){if(current(token)&&request===historyToken)historyError.value=errorText(e)}
 finally{if(current(token)&&request===historyToken)historyLoading.value=false}
}
async function approve(row:Requirement){
 if(busy.value||review.value!==row.reference||!confirmed.value)return
 const token=version;busy.value=true;error.value='';notice.value=''
 try{
  await write(base.value+'/requirements/'+encodeURIComponent(row.requirement_id)+'/approve',{requirement_version:row.requirement_version})
  if(current(token)){review.value='';confirmed.value=false;notice.value='已人工批准固定规则 '+row.reference;await Promise.all([loadRequirements(),loadCoverage()]);if(expanded.value===row.requirement_id)await history(row,true)}
 }catch(e){if(current(token))error.value=errorText(e)}
 finally{if(current(token))busy.value=false}
}
function canApprove(row:Requirement){return row.review_state==='draft'&&!!row.expected&&!!row.scope&&!row.conflicts.length&&!row.unknowns.length}
</script>
<template>
 <section class="v2-panel" aria-label="业务规则知识中心">
  <div class="v2-row v2-between"><div><p class="eyebrow">REQUIREMENTS / ORACLE</p><h2>业务规则与覆盖中心</h2></div><button type="button" class="button button-main" :disabled="busy" @click="openForm()">登记需求草稿</button></div>
  <p class="v2-muted">只登记独立的需求原文、出处、预期和适用范围。批准后用例引用固定版本；原有自由文本引用保留，但不会自动纳入覆盖。</p>
  <p class="v2-wrap v2-muted">目标快照 {{project.revision}}</p>
  <p v-if="notice" class="v2-notice" role="status">{{notice}}</p>
  <p v-if="error" class="v2-error" role="alert">{{error}}</p>
  <form v-if="formOpen" class="v2-subpanel" @submit.prevent="save">
   <h3>{{edit?'创建需求新版本':'登记独立需求草稿'}}</h3>
   <div class="v2-form-grid">
    <label>需求标题<input v-model="form.title" required maxlength="160"/></label>
    <label>原文文档 / 出处<input v-model="form.document" required placeholder="需求说明 v1"/></label>
    <label>段落标识<input v-model="form.paragraph" required placeholder="第 3 条"/></label>
    <label>文档格式<select v-model="form.format"><option value="text">文本</option><option value="markdown">Markdown</option></select></label>
    <label>原文起始行（可选）<input type="number" min="1" v-model.number="form.startLine"/></label><label>原文结束行（可选）<input type="number" min="1" v-model.number="form.endLine"/></label><label>需求原文<textarea v-model="form.text" rows="4" required/></label>
    <label>独立预期<textarea v-model="form.expected" rows="4" placeholder="不能由页面实际值倒推"/></label>
    <label>适用范围<textarea v-model="form.scope" rows="3"/></label>
    <label>未决冲突（每行一项）<textarea v-model="form.conflicts" rows="3"/></label>
    <label>待确认事项（每行一项）<textarea v-model="form.unknowns" rows="3"/></label>
   </div>
   <div class="v2-row v2-actions"><button class="button button-main" :disabled="busy">保存需求草稿</button><button type="button" class="button button-quiet" :disabled="busy" @click="formOpen=false">取消</button></div>
  </form>
  <p v-if="loading" role="status" class="v2-muted">读取固定需求版本…</p><p v-if="listError" role="alert" class="v2-error">{{listError}} <button class="button button-quiet" @click="loadRequirements">重试</button></p>
  <p v-if="!loading&&!listError&&!requirements.length" class="v2-muted">此快照没有已登记需求。尚不能计算业务需求覆盖率。</p>
  <article v-for="row in requirements" :key="row.reference" class="v2-subpanel">
   <div class="v2-row v2-between"><h3>{{row.title}}</h3><span class="badge" :data-tone="tone(row.review_state)">{{statusLabel(row.review_state)}}</span></div>
   <p class="v2-wrap mono">{{row.reference}}</p><p v-if="row.current_approved_reference&&row.current_approved_reference!==row.reference" class="v2-notice v2-wrap">仍在使用已批准旧版本：{{row.current_approved_reference}}</p>
   <dl class="v2-definition"><dt>原文出处</dt><dd>{{row.source.document}} · {{row.source.paragraph}} <span v-if="row.source.start_line!=null">（行 {{row.source.start_line}}–{{row.source.end_line}}）</span></dd><dt>需求原文</dt><dd class="v2-wrap">{{row.source.text}}</dd><dt>独立预期</dt><dd>{{row.expected||'待确认'}}</dd><dt>适用范围</dt><dd>{{row.scope||'待确认'}}</dd></dl>
   <div v-if="row.conflicts.length||row.unknowns.length" class="v2-notice"><strong>未决冲突与未知（禁止批准）</strong><ul><li v-for="(item,i) in [...row.conflicts,...row.unknowns]" :key="i">{{item}}</li></ul></div>
   <div class="v2-row v2-actions"><button class="button button-quiet" :disabled="busy" @click="openForm(row)">创建新规则版本</button><button class="button button-quiet" @click="history(row)">{{expanded===row.requirement_id?'收起版本历史':'查看版本历史'}}</button><button v-if="row.review_state==='draft'" class="button button-main" :disabled="!canApprove(row)||busy" @click="review=row.reference;confirmed=false">审核此固定版本</button><button v-if="row.current_approved_reference||row.review_state==='approved'" class="button button-quiet" :disabled="busy" @click="emit('caseDraft',row.current_approved_reference||row.reference,row.title)">创建关联用例草稿</button></div>
   <div v-if="review===row.reference" class="v2-subpanel"><label class="v2-check"><input type="checkbox" v-model="confirmed"/>我已人工核对原文、独立预期及适用范围，确认批准此固定版本。</label><div class="v2-row"><button class="button button-main" :disabled="!confirmed||busy" @click="approve(row)">确认批准需求</button><button class="button button-quiet" :disabled="busy" @click="review='';confirmed=false">取消审核</button></div></div>
   <div v-if="expanded===row.requirement_id" class="v2-subpanel"><h4>不可变规则版本历史</h4><p v-if="historyLoading" class="v2-muted">读取版本…</p><p v-if="historyError" class="v2-error" role="alert">{{historyError}}</p><div v-for="old in versions" :key="old.reference" class="v2-list-row"><div><strong class="v2-wrap">{{old.reference}}</strong><small>{{statusLabel(old.review_state)}} · {{short(old.revision)}} · {{old.title}}</small><p class="v2-wrap">{{old.source.document}} · {{old.source.paragraph}} · {{old.source.text}}</p><p class="v2-wrap">预期：{{old.expected||'未知'}} · 范围：{{old.scope||'未知'}}</p><p v-if="old.conflicts.length||old.unknowns.length">未决：{{[...old.conflicts,...old.unknowns].join('；')}}</p></div></div></div>
  </article>
 <details v-if="otherRules.length" class="v2-subpanel"><summary>其他快照上的最新规则（{{otherRules.length}}）：不会自动计入当前覆盖</summary><div v-for="row in otherRules" :key="row.reference" class="v2-list-row"><div><strong>{{row.title}}</strong><small class="v2-wrap">{{row.reference}} · {{short(row.revision)}} · {{statusLabel(row.review_state)}}</small></div><button class="button button-quiet" :disabled="busy" @click="openForm(row)">迁移为当前快照的规则草稿</button></div></details>
 </section>
 <section class="v2-panel" aria-label="需求覆盖率">
  <div class="v2-row v2-between"><h2>已登记业务需求覆盖</h2><button class="button button-quiet" :disabled="coverageLoading" @click="loadCoverage">刷新覆盖</button></div>
  <label>选择覆盖证据运行<select v-model="runId"><option value="">无明确运行（不沿用历史结果）</option><option v-for="r in runs" :key="r.run_id" :value="r.run_id">{{short(r.run_id)}} · {{short(r.revision)}} · {{statusLabel(r.status)}}{{r.revision!==project.revision?'（其他快照）':''}}</option></select></label>
  <p class="v2-notice">分母仅为该版本已人工批准且已登记的规则。未登记需求、页面、API、代码分支覆盖率未知；不能据此断言整个项目合格。</p>
  <p v-if="coverageLoading" class="v2-muted" role="status">正在核验映射及证据…</p><p v-if="coverageError" class="v2-error" role="alert">{{coverageError}}</p>
  <template v-if="coverage"><p class="v2-muted">运行选择：{{reason(coverage.run_selection)}}<span v-if="coverage.run_id"> · {{coverage.run_id}}</span></p><div class="v2-metrics"><div v-for="(label,key) in states" :key="key"><small>{{label}}</small><strong :data-tone="tone(key)">{{coverage.counts[key]}}</strong></div></div>
   <p v-if="coverage.counts.approved_total===0" class="v2-muted">分母为零，覆盖率未知。</p>
   <div v-for="row in coverage.rows" :key="row.reference" class="v2-subpanel"><div class="v2-row v2-between"><strong>{{row.title}}</strong><span class="badge" :data-tone="tone(row.status)">{{states[row.status]||row.status}}</span></div><p class="v2-wrap">{{row.reference}} · {{reason(row.reason)}}</p><p class="v2-muted">预期：{{row.expected}} · 范围：{{row.scope}}</p><div v-for="c in row.mapped_cases" :key="c.case_id+'@'+c.case_version" class="v2-list-row"><div><strong class="v2-wrap">{{c.case_id}}@{{c.case_version}}</strong><small>{{states[c.status]||c.status}} · {{reason(c.reason)}}</small><div v-for="obs in c.observation_refs||[]" :key="obs.assertion_id" class="v2-wrap">断言 {{obs.assertion_id}} · {{states[obs.status]||obs.status}} <a v-for="eid in obs.evidence_ids" v-if="coverage.run_id" :key="eid" class="text-link v2-evidence-id" :href="evidenceUrl(coverage.run_id,eid)" target="_blank" rel="noopener">核验证据 {{short(eid)}}</a></div></div></div></div>
   <ul class="v2-muted"><li v-for="line in coverage.limitations" :key="line">{{line}}</li></ul>
  </template>
 </section>
</template>
<style scoped>
.v2-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(125px,1fr));gap:12px}.v2-metrics>div{display:grid;gap:5px;padding:12px;border:1px solid var(--line,#dce3ed);border-radius:8px}.v2-metrics strong{font-size:1.6rem}.v2-wrap{overflow-wrap:anywhere;white-space:pre-wrap}
</style>
