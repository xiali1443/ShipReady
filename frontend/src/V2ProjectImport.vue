<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { errorText, modes, v2, v2Project, write } from './v2Api'
import type { ProjectMode, ProjectRevision, Service } from './v2Api'
const emit = defineEmits<{ created: [item: ProjectRevision] }>()
const dialog = ref<HTMLDialogElement>()
const name = ref('')
const mode = ref<ProjectMode>('static')
const uploadKind = ref<'directory'|'zip'|'file'>('directory')
const entry = ref('')
const files = ref<{path:string;file:File;skip:boolean}[]>([])
const archive = ref<File>()
const parent = ref<ProjectRevision>()
const url = ref('')
const prefix = ref('/')
const methods = ref(['GET','HEAD'])
const authorize = ref(false)
const backendTraceAuthorized=ref(false)
const consent = ref(false)
const busy = ref(false)
const error = ref('')
const needsService = computed(() => mode.value === 'service' || mode.value === 'combined')
watch(needsService,enabled=>{if(!enabled)backendTraceAuthorized.value=false})
watch(authorize,enabled=>{if(!enabled)backendTraceAuthorized.value=false})
const needsSource = computed(() => mode.value !== 'service')
const kept = computed(() => files.value.filter(f => !f.skip))
const total = computed(() => kept.value.reduce((n, f) => n + f.file.size, 0))
const ready = computed(() => !!name.value.trim() && consent.value && (!needsService.value || url.value.trim() && authorize.value && methods.value.length)
 && (!needsSource.value || (uploadKind.value === 'zip' ? !!archive.value : kept.value.length > 0)))
const excludedDirs = new Set('.git .hg .svn node_modules .venv venv __pycache__ .cache .pytest_cache .mypy_cache .ruff_cache .tox .idea .vscode .ssh .aws .pytest .next .nuxt .credentials'.split(' '))
const excludedNames = new Set('.npmrc .netrc .pypirc id_rsa id_dsa id_ecdsa id_ed25519 credentials.json secrets.json secrets.yaml secrets.yml service-account.json service_account.json desktop.ini thumbs.db'.split(' '))
const exclude = (path:string) => {
 const parts=path.toLowerCase().split('/')
 const filename=parts[parts.length-1]
 return parts.some(s=>excludedDirs.has(s)||excludedNames.has(s)||s.startsWith('.env')||s.startsWith('.secrets')||/\.(pem|key|p12|pfx|keystore|jks|kdbx)$/.test(s)) || /\.(pyc|pyo)$/.test(filename) || filename==='.ds_store'
}
function chooseFiles(event: Event) {
 error.value = ''
 const items = Array.from((event.target as HTMLInputElement).files || [])
 files.value = items.map(file => {
   const path = uploadKind.value === 'directory' && file.webkitRelativePath ? file.webkitRelativePath.split('/').slice(1).join('/') : file.name
   return { path, file, skip: exclude(path) }
 })
 if (uploadKind.value === 'directory' && !name.value && items[0]?.webkitRelativePath) name.value = items[0].webkitRelativePath.split('/')[0]
 if (uploadKind.value === 'file' && !name.value && items[0]) name.value = items[0].name
 if (uploadKind.value === 'file' && items.length === 1) entry.value = items[0].name
}
function chooseArchive(event:Event) {
 error.value = ''
 archive.value = (event.target as HTMLInputElement).files?.[0]
 if (!name.value && archive.value) name.value = archive.value.name.replace(/\.zip$/i, '')
}
function selectKind(value:'directory'|'zip'|'file') {
 uploadKind.value = value
 files.value = []
 archive.value = undefined
 entry.value = ''
}
function base64(file:File):Promise<string> {
 return new Promise((resolve,reject) => {
   const reader = new FileReader()
   reader.onerror = () => reject(new Error('文件读取失败：' + file.name))
   reader.onload = () => resolve(String(reader.result).split(',')[1] || '')
   reader.readAsDataURL(file)
 })
}
async function open(snapshot?:ProjectRevision) {
 parent.value = snapshot
 name.value = snapshot?.name || ''
 mode.value = snapshot?.mode || 'static'
 uploadKind.value = 'directory'
 entry.value = snapshot?.entry || ''
 files.value = []; archive.value = undefined
 url.value = snapshot?.service?.base_url || ''
 prefix.value = snapshot?.service?.path_prefix || '/'
 methods.value = snapshot?.service?.allowed_methods.slice() || ['GET','HEAD']
 authorize.value = false; backendTraceAuthorized.value=false; consent.value = false; error.value = ''
 await nextTick(); dialog.value?.showModal()
}
async function submit() {
 if (!ready.value || busy.value) return
 busy.value = true; error.value=''
 try {
  const payload:Record<string,unknown> = { name: name.value.trim(), mode: mode.value }
  if (needsSource.value && entry.value.trim()) payload.entry = entry.value.trim()
  if (parent.value) payload.parent_revision = parent.value.revision
  if (needsSource.value) {
   if (uploadKind.value === 'zip' && archive.value) {
    if (archive.value.size > 24*1024*1024) throw new Error('ZIP 不能超过 24 MiB。')
    payload.zip_base64 = await base64(archive.value)
   } else {
    if (files.value.length > 10000 || kept.value.length > 2000) throw new Error('文件数量超过后端限制。请仅选取项目必要源码与资源。')
    if (total.value > 64*1024*1024 || kept.value.some(f => f.file.size > 8*1024*1024)) throw new Error('文件大小超限：每个文件最多 8 MiB，合计最多 64 MiB。')
    const content = []
    for (const row of files.value) {
     // Send only the path (empty content placeholder) for known excluded files;
     // backend records its own ignored reason without receiving the secret bytes.
     content.push(row.skip ? {path:row.path,content:''} : {path:row.path,content_base64:await base64(row.file)})
    }
    payload.files = content
   }
  }
  if (needsService.value) {
   const service:Service = { base_url:url.value.trim(), path_prefix:prefix.value.trim(), allowed_methods:methods.value.slice(), authorized:authorize.value, backend_trace_authorized:backendTraceAuthorized.value }
   payload.service = service
  }
  const path = parent.value ? v2Project(parent.value.project_id)+'/revisions' : v2+'/projects/import'
  const result = await write<ProjectRevision>(path,payload,'POST',120000)
  dialog.value?.close()
  emit('created',result)
 } catch (err) { error.value = errorText(err) }
 finally { busy.value=false }
}
defineExpose({ open })
</script>

<template>
 <dialog ref="dialog" class="v2-dialog" aria-labelledby="v2-import-title" @cancel="busy && $event.preventDefault()">
  <form @submit.prevent="submit">
   <header class="v2-dialog-head"><div><p class="eyebrow">PROJECT / SNAPSHOT</p><h2 id="v2-import-title">{{ parent ? '导入新版本' : '导入多文件项目' }}</h2></div><button class="button button-quiet" type="button" :disabled="busy" @click="dialog?.close()">关闭</button></header>
   <div class="v2-dialog-body">
    <p class="v2-muted">上传的是不可变快照。不自动安装、构建、启动或持续同步原工程；旧版本保留。</p>
    <label>项目名称<input v-model="name" required maxlength="100" :disabled="busy" /></label>
    <label>项目模式<select v-model="mode" :disabled="busy"><option v-for="(label,key) in modes" :key="key" :value="key">{{ label }}</option></select></label>
    <template v-if="needsSource">
     <div class="v2-choice" aria-label="选择导入方式">
      <button type="button" class="button button-quiet" :aria-pressed="uploadKind==='directory'" :disabled="busy" @click="selectKind('directory')">目录</button>
      <button type="button" class="button button-quiet" :aria-pressed="uploadKind==='zip'" :disabled="busy" @click="selectKind('zip')">ZIP 压缩包</button>
      <button type="button" class="button button-quiet" :aria-pressed="uploadKind==='file'" :disabled="busy" @click="selectKind('file')">单 HTML</button>
     </div>
     <label v-if="uploadKind==='directory'">选择本地目录<input data-testid="v2-directory" type="file" webkitdirectory multiple :disabled="busy" @change="chooseFiles" /></label>
     <label v-else-if="uploadKind==='zip'">选择 ZIP 文件<input data-testid="v2-zip" type="file" accept=".zip,application/zip" :disabled="busy" @change="chooseArchive" /></label>
     <label v-else>选择 HTML 文件<input data-testid="v2-html" type="file" accept=".html,.htm,text/html" :disabled="busy" @change="chooseFiles" /></label>
     <p v-if="archive" class="v2-muted">ZIP：{{ archive.name }} · {{ (archive.size/1024/1024).toFixed(2) }} MiB</p>
     <details v-if="files.length"><summary>选中 {{ files.length }} 个路径 · {{ kept.length }} 个文件会上传内容 · {{ (total/1024/1024).toFixed(2) }} MiB</summary>
      <ul class="v2-pathlist"><li v-for="row in files.slice(0,100)" :key="row.path">{{ row.path }} <span v-if="row.skip" class="badge" data-tone="warn">忽略内容</span></li><li v-if="files.length>100">其余 {{files.length-100}} 项…</li></ul>
     </details>
     <label>入口 HTML（相对项目路径，可留空自动识别）<input v-model="entry" placeholder="index.html / dist/index.html" :disabled="busy" /></label>
    </template>
    <section v-if="needsService" class="v2-subpanel">
     <h3>登记已启动的回环服务</h3><p class="v2-muted">仅允许本机 127.0.0.1、localhost 或 ::1，明确端口。不会访问未登记站点或自动启动工程。</p>
     <label>服务地址<input v-model="url" placeholder="http://127.0.0.1:8000" :disabled="busy" /></label>
     <label>允许访问的路径范围<input v-model="prefix" placeholder="/" :disabled="busy" /></label>
     <div class="v2-checkgroup" aria-label="允许的接口方法"><label class="v2-check" v-for="method in ['GET','HEAD','POST','PUT','PATCH','DELETE','OPTIONS']" :key="method"><input type="checkbox" :value="method" v-model="methods" :disabled="busy" />{{ method }}</label></div>
     <label class="v2-check"><input type="checkbox" v-model="authorize" :disabled="busy" />我有权测试此本地服务，允许以上路径与方法，仅使用合成数据。</label>
     <div class="v2-subpanel"><h4>可选：后端服务自报观测</h4><p class="v2-muted">默认关闭。仅在本次服务登记和经人工批准的用例都允许时，平台才发送限定追踪协议头。服务必须由你主动接入 SDK；ShipReady 不自动插桩、不采集业务请求体或数据库数据，不证明实际源码执行。</p><label class="v2-check"><input type="checkbox" v-model="backendTraceAuthorized" :disabled="busy||!authorize"/>我有权允许此回环服务使用后端追踪协议，仅接收已批准的合成标签和时序。</label></div>
    </section>
    <label class="v2-check"><input type="checkbox" v-model="consent" :disabled="busy" />确认本次选择是有权处理的验收项目，已移除密码、令牌和真实业务数据。已知敏感目录将忽略。</label>
    <p v-if="error" role="alert" class="v2-error">{{ error }}</p>
   </div>
   <footer class="v2-dialog-actions"><button type="button" class="button button-quiet" :disabled="busy" @click="dialog?.close()">取消</button><button class="button button-main" :disabled="busy || !ready">{{ busy ? '正在读取与导入…' : (parent ? '保存新版本' : '导入项目') }}</button></footer>
  </form>
 </dialog>
</template>
