"""Interactive localhost demonstration with real portal Vue components and lab DB."""
import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from urllib.parse import urlsplit

OPS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(OPS))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--lab', type=Path, required=True)
    parser.add_argument('--port', type=int, default=5188)
    args = parser.parse_args()
    lab = args.lab.resolve()
    if not lab.is_relative_to(OPS / '.local'):
        raise RuntimeError('Only an explicitly selected workspace lab is allowed')
    evidence = json.loads((lab / 'report.json').read_text(encoding='utf-8'))
    commit = evidence['sourceCommit']
    release = lab / 'deploy/HOM/releases' / commit[:8]
    backend = release / 'backend'
    demo = lab / 'visual-demo'
    demo.mkdir(exist_ok=True)
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    def command(values, name):
        with (demo / (name + '.log')).open('ab') as output:
            result = subprocess.run(list(map(str, values)), stdout=output, stderr=subprocess.STDOUT,
                                    timeout=90, creationflags=flags)
        if result.returncode:
            raise RuntimeError(f'{name} failed; inspect {demo}')
    source = lab / 'source/frontend'
    (demo / 'index.html').write_text('<!doctype html><html lang="pt-BR"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Notas de atualização · Laboratório local</title></head><body><div id="app"></div><script type="module" src="/main.ts"></script></body></html>', encoding='utf-8')
    vite_config = {'root':demo.as_posix(),'resolve':{'alias':{'@':(source/'src').as_posix(),
        'vue':(source/'node_modules/vue/dist/vue.runtime.esm-bundler.js').as_posix(),
        'axios':(source/'node_modules/axios/index.js').as_posix()}},
        'define':{'import.meta.env.VITE_APP_VERSION':json.dumps(commit[:8])}}
    (demo / 'vite.config.mjs').write_text(
        f"import {{defineConfig}} from {json.dumps((source / 'node_modules/vite/dist/node/index.js').as_posix())};\n"
        f"import vue from {json.dumps((source / 'node_modules/@vitejs/plugin-vue/dist/index.mjs').as_posix())};\n"
        'const config='+json.dumps(vite_config)+';config.plugins=[vue()];export default defineConfig(config);', encoding='utf-8')
    (demo / 'main.ts').write_text(
        "import {createApp} from 'vue'; import App from './App.vue';\n"
        "import '@/styles/design-system.css';import '@/styles/modal-layer.css';import '@/styles/form-modal-shell.css';import '@/styles/modal-form-controls.css';\n"
        "createApp(App).mount('#app');", encoding='utf-8')
    (demo / 'App.vue').write_text('''<script setup>
import {ref,onMounted,nextTick} from 'vue';
import PortalUpdatesView from '@/views/utilidades/PortalUpdatesView.vue';
import PortalReleaseModal from '@/components/common/PortalReleaseModal.vue';
const state=ref(null), edition=ref(null), open=ref(false), busy=ref(false), error=ref('');
const controls=ref(null), key=ref(0);
async function request(url,post=false){const r=await fetch(url,post?{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}:{});const data=await r.json();if(!r.ok)throw new Error(data.error||'Falha no laboratório');return data;}
async function refresh(){state.value=await request('/lab/state');edition.value=await request('/lab/edition');await nextTick();window.OpsConsole.bindPortalNotes(controls.value,'HOM');}
async function action(url){busy.value=true;error.value='';try{await request(url,true);key.value++;await refresh();}catch(e){error.value=e.message;}finally{busy.value=false;}}
async function read(){await action('/lab/read');open.value=false;}
onMounted(async()=>{window.OpsConsole={escapeHtml:s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;')};await new Promise((resolve,reject)=>{const script=document.createElement('script');script.src='/lab/ops-actions.js';script.onload=resolve;script.onerror=reject;document.head.appendChild(script);});Object.assign(window.OpsConsole,{postAction:()=>action('/lab/retry'),withActionButton:async(btn,fn)=>{if(busy.value)return;return fn();},showToast:()=>{},refresh:()=>{}});await refresh();});
</script>
<template>
 <div class="lab-banner"><strong>LABORATÓRIO LOCAL</strong><span>HOM isolado · nenhuma conexão com produção</span></div>
 <main class="lab-layout">
  <aside class="lab-console">
   <span class="lab-kicker">OPS CONSOLE · PUBLICAÇÃO</span><h2>Deploy concluído</h2>
   <p>Versão <code>{{state?.version}}</code> · manifesto do build real.</p>
   <div class="lab-state" ref="controls" v-html="window?.OpsConsole?.portalNotesHtml(state?.receipt,busy)||''"></div>
   <dl v-if="state"><div><dt>Edições</dt><dd>{{state.editions}}</dd></div><div><dt>Notas publicadas</dt><dd>{{state.notes}}</dd></div><div><dt>Recibos deste leitor</dt><dd>{{state.reads}}</dd></div></dl>
   <button class="btn btn-primary" :disabled="busy" @click="open=true">Abrir aviso publicado</button>
   <button class="btn btn-secondary" :disabled="busy" @click="action('/lab/repeat')">Repetir publicação</button>
   <button class="btn btn-secondary" :disabled="busy" @click="action('/lab/fail')">Simular falha na publicação</button>
   <p role="status">{{busy?'Executando no laboratório…':error}}</p>
   <p class="lab-help">A falha interrompe apenas o PostgreSQL temporário. A retentativa executa o comando real, sem refazer o deploy.</p>
   <p class="lab-help">Tela e modal originais do portal. API de demonstração restrita ao banco do laboratório; autenticação e navegação do portal completo não fazem parte desta página.</p>
  </aside>
  <section class="lab-portal"><PortalUpdatesView :key="key" /></section>
 </main>
 <PortalReleaseModal v-if="edition" v-model:open="open" :items="edition.items" :title="edition.title" :published-at="edition.published_at" :saving="busy" @confirm="read" @history="open=false" />
</template>
<style>
body{margin:0;background:#f4f6fa;color:#24334a;font-family:Roboto,Arial,sans-serif}.lab-banner{display:flex;gap:24px;padding:14px 28px;background:#132b4c;color:#fff;font-size:13px}.lab-banner strong{letter-spacing:1.4px;color:#b9dcff}.lab-layout{display:grid;grid-template-columns:300px minmax(0,1fr);gap:24px;padding:24px;max-width:1700px;margin:auto}.lab-console{background:white;padding:24px;border:1px solid #dce3ed;border-radius:16px;align-self:start;box-shadow:0 8px 24px #1b31520a}.lab-kicker{font-size:11px;letter-spacing:1px;font-weight:700;color:#567291}.lab-console h2{font-size:24px;margin:14px 0}.lab-console p{font-size:14px;line-height:1.6}.lab-console button{display:block;width:100%;margin:12px 0;padding:11px 12px;cursor:pointer;border-radius:8px}.lab-console button:disabled{opacity:.55;cursor:wait}.lab-state{border-left:3px solid #349673;background:#f2f8f6;padding:4px 14px;margin:20px 0}.lab-console dl{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:24px 0}.lab-console dt{font-size:12px;color:#63728a}.lab-console dd{font-size:26px;margin:4px 0;font-weight:700}.lab-console .lab-help{font-size:12px;color:#64758b;line-height:1.65}.lab-portal{min-width:0}.lab-portal .evolution-page{padding:0!important}code{background:#edf1f7;padding:3px 6px;border-radius:4px}@media(max-width:1000px){.lab-layout{grid-template-columns:1fr}.lab-banner{flex-wrap:wrap;gap:6px}}
</style>
'''.replace('window?.OpsConsole?.portalNotesHtml', 'globalThis.OpsConsole?.portalNotesHtml'), encoding='utf-8')
    # Expose the existing Console rendering function to the Vue template explicitly.
    app = (demo / 'App.vue').read_text(encoding='utf-8').replace("const state=ref(null)", "const globalThis=window;const state=ref(null)")
    app = app.replace("postAction:()=>action('/lab/retry')", "postAction:async()=>{await action('/lab/retry');return {ok:true,portalRelease:state.value.receipt}}")
    (demo / 'App.vue').write_text(app, encoding='utf-8')
    command(['node', source / 'node_modules/vite/bin/vite.js', 'build', '--config', demo / 'vite.config.mjs'], 'build')
    pg = Path('C:/Program Files/PostgreSQL/14/bin/pg_ctl.exe')
    data = lab / 'postgres-data'
    db_port = evidence['database']['port']
    command([pg, '-D', data, '-l', demo / 'postgres.log', '-o', f'-h 127.0.0.1 -p {db_port}', '-w', 'start'], 'postgres-start')
    os.environ.update(POSTGRES_HOST='127.0.0.1',POSTGRES_PORT=str(db_port),POSTGRES_USER='portal_release_lab',
                      POSTGRES_DB='portal_release_lab',DJANGO_SETTINGS_MODULE='config.settings',PPLID_ENVIRONMENT='HOM',PPLID_WEB_ONLY='1')
    sys.path.insert(0,str(backend))
    import django
    django.setup()
    from django.contrib.auth import get_user_model
    from django.db import connections
    from apps.portal_notifications.release_models import PortalRelease,PortalReleaseEntry,PortalReleaseRead
    from apps.portal_notifications.release_serializers import ReleaseSerializer
    from deploy.portal_release import publish
    user,_=get_user_model().objects.get_or_create(username='visual-demo-reader',defaults={'password':'!'})
    user_id=user.pk
    root=lab / 'deploy/HOM'
    lock=threading.Lock()
    origin=f'http://127.0.0.1:{args.port}'
    def edition():
        return PortalRelease.objects.filter(environment='hom').prefetch_related('entries').latest('published_at')
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self,*a,**k):super().__init__(*a,directory=str(demo/'dist'),**k)
        def log_message(self,*a):pass
        def send_json(self,value,status=200):
            payload=json.dumps(value,ensure_ascii=False,default=str).encode()
            self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(payload)));self.end_headers();self.wfile.write(payload)
        def do_GET(self):
            path=urlsplit(self.path).path
            try:
                if path=='/lab/ops-actions.js':
                    payload=(OPS/'ops-console/public/js/actions.js').read_bytes();self.send_response(200);self.send_header('Content-Type','application/javascript');self.end_headers();self.wfile.write(payload);return
                if path=='/lab/state':
                    self.send_json({'receipt':json.loads((root/'portal-release.json').read_text(encoding='utf-8-sig')),'version':commit[:8],
                        'editions':PortalRelease.objects.filter(environment='hom').count(),'notes':PortalReleaseEntry.objects.filter(environment='hom').count(),'reads':PortalReleaseRead.objects.filter(user_id=user_id).count()});return
                if path=='/lab/edition':self.send_json(ReleaseSerializer(edition()).data);return
                if path=='/api/v1/notifications/releases/':self.send_json({'count':1,'next':None,'results':[ReleaseSerializer(edition()).data]});return
                if path=='/api/v1/notifications/releases/status/':self.send_json({'environment':'hom','can_publish':False,'published_note_ids':list(PortalReleaseEntry.objects.filter(environment='hom').values_list('source_id',flat=True))});return
                super().do_GET()
            except Exception as error:self.send_json({'error':type(error).__name__},503)
            finally:connections.close_all()
        def do_POST(self):
            if self.headers.get('Origin')!=origin or 'application/json' not in self.headers.get('Content-Type',''):
                self.send_json({'error':'Somente a página local do laboratório pode executar ações'},403);return
            path=urlsplit(self.path).path
            try:
                with lock:
                    if path=='/lab/read':PortalReleaseRead.objects.get_or_create(user_id=user_id,release=edition());self.send_json({'ok':True});return
                    if path not in ('/lab/fail','/lab/retry','/lab/repeat'):self.send_json({'error':'Ação desconhecida'},404);return
                    connections.close_all()
                    if path=='/lab/fail':
                        command([pg,'-D',data,'-m','fast','-w','stop'],'postgres-stop')
                        try:result=publish(release,'HOM',root,commit,'visual-failure')
                        finally:command([pg,'-D',data,'-l',demo/'postgres.log','-o',f'-h 127.0.0.1 -p {db_port}','-w','start'],'postgres-start')
                    else:result=publish(release,'HOM',root,commit,'visual-retry')
                    self.send_json({'ok':True,'portalRelease':result})
            except Exception as error:self.send_json({'error':type(error).__name__},500)
            finally:connections.close_all()
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    (demo/'service.json').write_text(json.dumps({'url':origin,'pid':os.getpid(),'postgresData':str(data)},indent=2),encoding='utf-8')
    print('DEMO_READY '+origin,flush=True)
    try:server.serve_forever()
    finally:
        server.server_close();connections.close_all()
        command([pg,'-D',data,'-m','fast','-w','stop'],'postgres-stop')


if __name__=='__main__':main()
