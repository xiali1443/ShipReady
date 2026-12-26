<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { errorText, evidenceUrl, query, read, short, statusLabel, tone, v2, write } from './v2Api'
import type { ProjectRevision, Run } from './v2Api'
interface Endpoint {endpoint_id:string;method:string;path_template:string;operation_id?:string;purpose?:string;reference:string}
interface Inventory {inventory_id:string;version:number;project_id:string;revision:string;document:string;review_state:string;entries:Endpoint[];current_approved_version?:number|null;ignored?:unknown[]}
interface TraceRef {event_id:string;evidence_id:string;kind:string;seq:number}
interface RequestEvidence {request_id:string;case_id:string;method:string;path:string;http_status?:number|null;forwarded:boolean;completed:boolean;trace_refs:TraceRef[]}
interface Row {inventory_id:string;version:number;endpoint_id:string;reference:string;method:string;path_template:string;status:string;reason:string;requests:RequestEvidence[]}
interface Coverage {project_id:string;revision:string;run_id?:string|null;run_selection:string;trace_available:boolean;trace_truncated:boolean;counts:Record<string,number>;rows:Row[];limitations:string[]}
const props=defineProps<{project:ProjectRevision; run?:Run|null; runs:Run[]}>()
const base=computed(()=>v2+'/knowledge/projects/'+encodeURIComponent(props.project.project_id))
const inventories=ref<Inventory[]>([]), coverage=ref<Coverage>(), historyRows=ref<Inventory[]>([])
const runId=ref(''), loading=ref(false), coverLoading=ref(false), historyBusy=ref(false), busy=ref(false)
const listError=ref(''), coverError=ref(''), historyError=ref(''), error=ref(''), notice=ref('')
const edit=ref<Inventory>(), formOpen=ref(false), inputMode=ref<'manual'|'openapi'>('manual'), document=ref(''), openapi=ref('')
const endpointBlank=()=>({method:'GET',path_template:'',operation_id:'',purpose:''})
const endpoints=ref([endpointBlank()])
const review=ref(''), confirmed=ref(false), reviewAction=ref<'approve'|'retire'>('approve'), expanded=ref('')
let generation=0, listToken=0, coverageToken=0, historyToken=0, fileToken=0
const runs=computed(()=>props.runs.filter(r=>r.project_id===props.project.project_id))
const labels:Record<string,string>={approved_total:'已登记并批准接口（分母）',OBSERVED_HTTP_SUCCESS:'观察到 HTTP 成功',OBSERVED_HTTP_ERROR:'观察到 HTTP 错误 / 非 2xx',NOT_TESTED:'未观察到测试请求',INCOMPLETE:'观测不完整',UNKNOWN:'未知'}
const reasons:Record<string,string>={NO_RUN_SELECTED:'尚未选择运行',EXPLICIT_RUN:'明确选择本轮运行',RUN_REVISION_MISMATCH:'运行与当前快照不一致',TRACE_UNAVAILABLE:'本轮没有可核验追踪',AMBIGUOUS_PATH_TEMPLATE:'路径模板匹配存在歧义，不能唯一归属',OUTSIDE_REGISTERED_TARGET_SCOPE:'不在已登记的服务方法或路径授权范围',REQUEST_WITHOUT_VERIFIED_HTTP_COMPLETION:'请求/响应记录不完整，未核验完成',VERIFIED_HTTP_2XX_COMPLETION:'已核验实际 HTTP 2xx 响应完成',VERIFIED_HTTP_NON_2XX_COMPLETION:'已核验实际 HTTP 非 2xx 响应完成',TRACE_MISSING_TRUNCATED_OR_PATH_WITHHELD:'追踪缺失、截断或地址隐去，保持未知',NO_MATCHING_AUTHORIZED_API_REQUEST_IN_TRACE:'本轮未观察到匹配的授权 API 请求'}
const reason=(s:string)=>reasons[s]||s
const key=(row:Inventory)=>row.inventory_id+'@'+row.version
const scopeOk=(r:{project_id:string;revision:string})=>r.project_id===props.project.project_id&&r.revision===props.project.revision
const caseTitle=(id:string)=>runs.value.find(r=>r.run_id===runId.value)?.cases.find(c=>c.case_id===id)?.title||id
function form(row?:Inventory){
 edit.value=row;formOpen.value=true;document.value=row?.document||'';openapi.value='';inputMode.value='manual'
 endpoints.value=row?.entries.map(e=>({method:e.method,path_template:e.path_template,operation_id:e.operation_id||'',purpose:e.purpose||''}))||[endpointBlank()]
 error.value='';notice.value='';++fileToken
}
async function loadInventory(){
 const gen=generation,token=++listToken;loading.value=true;listError.value=''
 try{const data=await read<Inventory[]>(base.value+'/api-inventory'+query({revision:props.project.revision}));if(gen===generation&&token===listToken){if(!Array.isArray(data)||!data.every(scopeOk))throw new Error('接口目录范围与当前项目快照不一致。');inventories.value=data}}
 catch(e){if(gen===generation&&token===listToken){inventories.value=[];listError.value=errorText(e)}}
 finally{if(gen===generation&&token===listToken)loading.value=false}
}
async function loadCoverage(){
 const gen=generation,token=++coverageToken,selected=runId.value;coverLoading.value=true;coverError.value='';coverage.value=undefined
 try{const data=await read<Coverage>(base.value+'/api-coverage'+query({revision:props.project.revision,...(selected?{run_id:selected}:{})}));if(gen===generation&&token===coverageToken){if(!scopeOk(data)||(data.run_id||'')!==selected)throw new Error('接口覆盖范围与当前选择不一致。');coverage.value=data}}
 catch(e){if(gen===generation&&token===coverageToken)coverError.value=errorText(e)}
 finally{if(gen===generation&&token===coverageToken)coverLoading.value=false}
}
function reset(){
 ++generation;++fileToken;inventories.value=[];coverage.value=undefined;historyRows.value=[];expanded.value='';historyBusy.value=false;error.value='';notice.value='';review.value='';confirmed.value=false;busy.value=false;formOpen.value=false;edit.value=undefined;openapi.value='';document.value='';runId.value=props.run?.revision===props.project.revision?props.run.run_id:''
 void loadInventory();void loadCoverage()
}
watch(()=>[props.project.project_id,props.project.revision],reset,{immediate:true})
watch(runId,()=>void loadCoverage())
onUnmounted(()=>{++generation;++fileToken})
async function chooseFile(event:Event){
 const f=(event.target as HTMLInputElement).files?.[0], token=++fileToken
 if(!f)return
 if(f.size>2*1024*1024){error.value='请选择不超过 2 MiB 的本地 OpenAPI JSON 文档。';return}
 try{const text=await f.text();if(token===fileToken){openapi.value=text;if(!document.value)document.value=f.name}}
 catch(e){if(token===fileToken)error.value=errorText(e)}
}
async function save(){
 if(busy.value||!formOpen.value)return
 const gen=generation, path=base.value+'/api-inventory'+(inputMode.value==='openapi'?'/import':'')
 const common={revision:props.project.revision,document:document.value.trim(),...(edit.value?{inventory_id:edit.value.inventory_id,base_version:edit.value.version}:{})}
 busy.value=true;error.value='';notice.value=''
 try{
  let payload:Record<string,unknown>
  if(inputMode.value==='openapi'){
   const data=JSON.parse(openapi.value)
   if(!data||typeof data!=='object'||Array.isArray(data))throw new Error('OpenAPI JSON 必须是本地文档对象。')
   payload={...common,openapi:data}
  }else payload={...common,endpoints:endpoints.value.map(e=>({method:e.method,path_template:e.path_template.trim(),...(e.operation_id.trim()?{operation_id:e.operation_id.trim()}:{}),...(e.purpose.trim()?{purpose:e.purpose.trim()}:{})}))}
  const result=await write<Inventory>(path,payload)
  if(gen===generation){if(!scopeOk(result))throw new Error('已保存目录返回的项目快照不符。');formOpen.value=false;++fileToken;review.value='';notice.value='已保存接口目录草稿 '+key(result)+'，尚未纳入批准分母。';await Promise.all([loadInventory(),loadCoverage()])}
 }catch(e){if(gen===generation)error.value=errorText(e)}
 finally{if(gen===generation)busy.value=false}
}
async function requestReview(row:Inventory,action:'approve'|'retire'){
 review.value=key(row);reviewAction.value=action;confirmed.value=false;error.value=''
}
async function reviewItem(row:Inventory){
 if(busy.value||review.value!==key(row)||!confirmed.value)return
 const gen=generation, action=reviewAction.value;busy.value=true;error.value='';notice.value=''
 try{
  await write(base.value+'/api-inventory/'+encodeURIComponent(row.inventory_id)+'/'+action,{version:row.version})
  if(gen===generation){review.value='';confirmed.value=false;notice.value=(action==='approve'?'已人工批准固定接口目录 ':'已人工停用固定接口目录 ')+key(row);await Promise.all([loadInventory(),loadCoverage()])}
 }catch(e){if(gen===generation)error.value=errorText(e)}
 finally{if(gen===generation)busy.value=false}
}
async function history(row:Inventory){
 if(expanded.value===row.inventory_id){expanded.value='';++historyToken;historyRows.value=[];return}
 const gen=generation,token=++historyToken;expanded.value=row.inventory_id;historyRows.value=[];historyBusy.value=true;historyError.value=''
 try{const data=await read<Inventory[]>(base.value+'/api-inventory/'+encodeURIComponent(row.inventory_id)+'/versions');if(gen===generation&&token===historyToken){if(!data.every(r=>r.project_id===props.project.project_id&&r.inventory_id===row.inventory_id))throw new Error('目录历史范围不匹配。');historyRows.value=data}}
 catch(e){if(gen===generation&&token===historyToken)historyError.value=errorText(e)}
 finally{if(gen===generation&&token===historyToken)historyBusy.value=false}
}
</script>
<template>
 <section class="v2-panel" aria-label="API 接口目录">
  <div class="v2-row v2-between"><div><p class="eyebrow">API INVENTORY / OBSERVATION</p><h2>接口目录与 HTTP 观测覆盖</h2></div><button class="button button-main" :disabled="busy" @click="form()">登记接口目录</button></div>
  <p class="v2-notice">分母来源于用户提交的 OpenAPI JSON 或手工登记的接口方法与路径模板，经人工批准固定版本后纳入。登记不会下载外部文档、自动调用接口或探测运行服务。此目录不是完整需求覆盖。</p>
  <p class="v2-muted v2-wrap">目标快照 {{project.revision}}</p>
  <p v-if="notice" class="v2-notice" role="status">{{notice}}</p><p v-if="error" class="v2-error" role="alert">{{error}}</p>
  <form v-if="formOpen" class="v2-subpanel" @submit.prevent="save">
   <h3>{{edit?'创建接口目录新版本':'登记接口目录草稿'}}</h3>
   <label>接口文档出处<input v-model="document" required maxlength="300" placeholder="合成接口约定 v1" :disabled="busy"/></label>
   <label>登记接口方式<select v-model="inputMode" :disabled="busy"><option value="manual">手工登记方法与路径模板</option><option value="openapi">粘贴或选择本地 OpenAPI JSON</option></select></label>
   <template v-if="inputMode==='openapi'"><label>本地 OpenAPI JSON 文件<input type="file" accept=".json,application/json" :disabled="busy" @change="chooseFile"/></label><label>OpenAPI JSON 原文<textarea rows="8" v-model="openapi" required :disabled="busy" placeholder='{"openapi":"3.0.0","paths":{"/items/{id}":{"get":{}}}}'/></label><p class="v2-muted">仅解析本地 JSON 文档，不访问其中的 servers、外部引用或任何 URL。请勿提交真实凭据、客户数据或私密示例。</p></template>
   <template v-else><div v-for="(entry,i) in endpoints" :key="i" class="v2-subpanel"><div class="v2-row v2-between"><h4>接口 {{i+1}}</h4><button type="button" class="button button-quiet" :disabled="busy||endpoints.length<=1" @click="endpoints.splice(i,1)">删除接口</button></div><div class="v2-form-grid"><label>HTTP 方法<select v-model="entry.method" :disabled="busy"><option v-for="m in ['GET','HEAD','POST','PUT','PATCH','DELETE','OPTIONS']" :key="m">{{m}}</option></select></label><label>接口路径模板<input v-model="entry.path_template" required placeholder="/items/{id}" :disabled="busy"/></label><label>操作名称（可选）<input v-model="entry.operation_id" :disabled="busy"/></label><label>用途（可选）<input v-model="entry.purpose" :disabled="busy"/></label></div></div><button type="button" class="button button-quiet" :disabled="busy" @click="endpoints.push(endpointBlank())">添加接口</button></template>
   <div class="v2-row v2-actions"><button class="button button-main" :disabled="busy">保存接口目录草稿</button><button type="button" class="button button-quiet" :disabled="busy" @click="formOpen=false;++fileToken">取消</button></div>
  </form>
  <p v-if="loading" class="v2-muted" role="status">读取接口目录…</p><p v-if="listError" class="v2-error" role="alert">{{listError}} <button class="button button-quiet" @click="loadInventory">重试</button></p><p v-if="!loading&&!listError&&!inventories.length" class="v2-muted">尚无登记接口目录。</p>
  <article v-for="row in inventories" :key="key(row)" class="v2-subpanel">
   <div class="v2-row v2-between"><h3>{{row.document}}</h3><span class="badge" :data-tone="tone(row.review_state)">{{statusLabel(row.review_state)}}</span></div>
   <p class="v2-wrap">固定目录 {{key(row)}} · {{row.entries.length}} 个登记接口</p><p v-if="row.current_approved_version&&row.current_approved_version!==row.version" class="v2-notice">仍以人工批准旧版本 v{{row.current_approved_version}} 为分母。</p>
   <details open><summary>登记接口（{{row.entries.length}}）</summary><ul class="v2-pathlist"><li v-for="entry in row.entries" :key="entry.endpoint_id"><strong>{{entry.method}} {{entry.path_template}}</strong><span v-if="entry.operation_id"> · {{entry.operation_id}}</span><span v-if="entry.purpose"> · {{entry.purpose}}</span></li></ul></details>
   <details v-if="row.ignored?.length"><summary>未纳入的文档条目与限制（{{row.ignored.length}}）</summary><pre class="v2-json">{{JSON.stringify(row.ignored,null,2)}}</pre></details>
   <div class="v2-row v2-actions"><button class="button button-quiet" :disabled="busy" @click="form(row)">创建目录新版本</button><button class="button button-quiet" @click="history(row)">{{expanded===row.inventory_id?'收起目录历史':'查看目录历史'}}</button><button v-if="row.review_state==='draft'" class="button button-main" :disabled="busy||!row.entries.length" @click="requestReview(row,'approve')">审核接口目录固定版本</button><button v-if="row.review_state==='approved'" class="button button-quiet" :disabled="busy" @click="requestReview(row,'retire')">停用目录版本</button></div>
   <div v-if="review===key(row)" class="v2-subpanel"><label class="v2-check"><input type="checkbox" v-model="confirmed"/>我已人工核对接口来源与固定版本，确认{{reviewAction==='approve'?'批准登记接口为覆盖分母':'停用此接口目录版本'}}。</label><button class="button button-main" :disabled="!confirmed||busy" @click="reviewItem(row)">{{reviewAction==='approve'?'确认批准接口目录':'确认停用接口目录'}}</button> <button class="button button-quiet" :disabled="busy" @click="review='';confirmed=false">取消审核</button></div>
   <div v-if="expanded===row.inventory_id" class="v2-subpanel"><h4>目录版本历史</h4><p v-if="historyBusy" class="v2-muted">读取历史…</p><p v-if="historyError" class="v2-error" role="alert">{{historyError}}</p><article v-for="old in historyRows" :key="key(old)" class="v2-list-row"><div><strong class="v2-wrap">{{key(old)}} · {{statusLabel(old.review_state)}}</strong><small>{{short(old.revision)}} · {{old.document}}</small><p class="v2-wrap">{{old.entries.map(e=>e.method+' '+e.path_template).join('；')}}</p></div></article></div>
  </article>
 </section>
 <section class="v2-panel" aria-label="API HTTP 观测覆盖">
  <div class="v2-row v2-between"><h2>实际 HTTP 观测覆盖</h2><button class="button button-quiet" :disabled="coverLoading" @click="loadCoverage">刷新接口覆盖</button></div>
  <label>选择接口覆盖证据运行<select v-model="runId"><option value="">无明确运行（不沿用历史结果）</option><option v-for="r in runs" :key="r.run_id" :value="r.run_id">{{short(r.run_id)}} · {{short(r.revision)}} · {{statusLabel(r.status)}}{{r.revision!==project.revision?'（其他快照）':''}}</option></select></label>
  <p class="v2-notice">HTTP 2xx 仅表示实际观察到 HTTP 成功响应，不代表业务断言通过（PASS）、应用内部逻辑正确或完整项目覆盖。追踪缺失、截断、歧义、范围不一致均须按服务器核验结果保留未知。</p>
  <p v-if="coverLoading" class="v2-muted" role="status">核验真实追踪证据…</p><p v-if="coverError" class="v2-error" role="alert">{{coverError}}</p>
  <template v-if="coverage"><p class="v2-muted v2-wrap">运行选择：{{reason(coverage.run_selection)}}<span v-if="coverage.run_id"> · {{coverage.run_id}}</span> · {{coverage.trace_available?'已获得可核验追踪':'无可核验追踪'}}</p><p v-if="coverage.trace_truncated" class="v2-notice">追踪已截断；未观察到的接口状态不能推断为未执行。</p>
   <div class="api-metrics"><div v-for="(label,k) in labels" :key="k"><small>{{label}}</small><strong>{{coverage.counts[k]}}</strong></div></div>
   <p v-if="coverage.counts.approved_total===0" class="v2-muted">分母为零，接口覆盖率未知。</p>
   <article v-for="row in coverage.rows" :key="row.reference" class="v2-subpanel"><div class="v2-row v2-between"><h3 class="v2-wrap">{{row.method}} {{row.path_template}}</h3><span class="badge" :data-tone="row.status==='OBSERVED_HTTP_ERROR'?'fail':row.status==='INCOMPLETE'||row.status==='UNKNOWN'?'warn':'muted'">{{labels[row.status]||row.status}}</span></div><p class="v2-muted v2-wrap">{{row.reference}} · {{reason(row.reason)}}</p>
    <article v-for="req in row.requests" :key="req.case_id+':'+req.request_id" class="v2-subpanel"><strong class="v2-wrap">{{req.method}} {{req.path}} · HTTP {{req.http_status??'未知'}}</strong><p class="v2-wrap">{{caseTitle(req.case_id)}} · 请求 {{req.request_id}}</p><p class="v2-muted">实际转发 {{req.forwarded?'已观察':'未证实'}} · 请求完成 {{req.completed?'已观察':'未证实'}}</p><div v-if="coverage.run_id" class="v2-row v2-actions"><a v-for="ref in req.trace_refs" :key="ref.event_id" class="text-link v2-wrap" :href="evidenceUrl(coverage.run_id,ref.evidence_id)" target="_blank" rel="noopener">#{{ref.seq}} {{ref.kind}} · 追踪证据</a></div></article>
   </article>
   <ul class="v2-muted"><li v-for="line in coverage.limitations" :key="line">{{line}}</li></ul>
  </template>
 </section>
</template>
<style scoped>
.api-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(125px,1fr));gap:12px}.api-metrics>div{display:grid;gap:5px;padding:12px;border:1px solid var(--border,#39414a);border-radius:8px;min-width:0}.api-metrics strong{font-size:1.6rem}.v2-wrap{overflow-wrap:anywhere;white-space:pre-wrap}
</style>
