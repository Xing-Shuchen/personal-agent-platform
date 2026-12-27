import { constants } from 'node:fs';
import { open } from 'node:fs/promises';
import { join } from 'node:path';
import { createHash } from 'node:crypto';

const code = /^M[A-F0-9]{7}$/;
const account = 'cadre-tracker';
const handled = { handled:true };
const fail = { handled:true, text:'取稿未完成，请检查服务状态。' };
const digest = s => createHash('sha256').update(s).digest('hex');
async function read(dir, name) {
  const f = await open(join(dir,name), constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const st = await f.stat();
    if (!st.isFile() || st.size > 4_000_000) throw Error('invalid file');
    return await f.readFile('utf8');
  } finally { await f.close(); }
}

export async function select(dir, action, query) {
  const records = JSON.parse(await read(dir,'index.json'));
  const ids = Object.keys(records).filter(x=>code.test(x));
  if (action === '取稿') {
    const id = query.toUpperCase();
    if (!ids.includes(id)) return null;
    return { name:id+'.txt', data:await read(dir,id+'.txt') };
  }
  if (action === '稿件目录' && !query) return {name:'目录.txt',data:await read(dir,'目录.txt')};
  if (action !== '查稿' || !query || query.length>120) return null;
  const terms=query.toLowerCase().split(/\s+/);
  if (terms.length>8) return null;
  const matches=[];
  for (const id of ids) {
    const [,date,title]=records[id];
    const body=(await read(dir,id+'.txt')).toLowerCase().replace(/[\s，。？、]/g,'');
    if (terms.every(t=>body.includes(t))) {
      matches.push({rank:terms.filter(t=>title.toLowerCase().includes(t)).length,
        line:id+'   '+date+'   '+title});
    }
  }
  if (!matches.length) return null;
  return {name:'检索结果.txt',data:matches.sort((a,b)=>b.rank-a.rank).map(m=>m.line).join('\n\n')};
}

export async function client(cfg, request=fetch) {
  async function call(path, init, stage) {
    const r=await request('https://open.feishu.cn/open-apis/'+path,
      {...init,redirect:'error',signal:AbortSignal.timeout(12000)});
    const j=await r.json();
    if (!r.ok || j.code!==0) throw Object.assign(Error(stage),{stage,status:Number(j.code)||r.status});
    return j;
  }
  const auth=await call('auth/v3/tenant_access_token/internal',{method:'POST',
    headers:{'content-type':'application/json'},body:JSON.stringify({app_id:cfg.appId,app_secret:cfg.appSecret})},'auth');
  const headers={Authorization:'Bearer '+auth.tenant_access_token};
  return {
    async get(id) {
      const r=await call('im/v1/messages/'+encodeURIComponent(id),{headers},'read');
      return r.data.items[0];
    },
    async send(file, id) {
      const form=new FormData();
      form.set('file_type','stream');
      form.set('file_name',file.name);
      form.set('file',new Blob([file.data],{type:'text/plain;charset=utf-8'}),file.name);
      const upload=await call('im/v1/files',{method:'POST',headers,body:form},'upload');
      if (!upload.data?.file_key) throw Error('missing key');
      const r=await call('im/v1/messages?receive_id_type=open_id',{method:'POST',
        headers:{...headers,'content-type':'application/json'},
        body:JSON.stringify({receive_id:cfg.allowFrom[0],msg_type:'file',uuid:digest(id).slice(0,40),
          content:JSON.stringify({file_key:upload.data.file_key})})},'send');
      return r.data.message_id;
    }
  };
}

export function createHandler(api, connect=client) {
  const seen=new Set();
  return async (ev,ctx)=>{
    if (ctx.channelId!=='feishu'||ctx.accountId!==account) return;
    const body=String(ev.content||'').trim();
    const cmd=/^(稿件目录|查稿|取稿)(.*)$/su.exec(body);
    if (!cmd) return;
    try {
      const cfg=api.config.channels.feishu.accounts[account];
      const owner=cfg.allowFrom?.[0];
      if (!cfg.enabled || cfg.allowFrom.length!==1 || !/^ou_[a-zA-Z0-9]+$/.test(owner) ||
          ev.senderId!==owner || ev.isGroup!==false || ev.replyToId || ev.replyToBody ||
          !/^om_[\w-]+$/.test(ev.messageId||'')) return handled;
      if (seen.has(ev.messageId)) return handled;
      seen.add(ev.messageId);
      if (seen.size>1000) seen.delete(seen.values().next().value);
      let appSecret=cfg.appSecret;
      if (typeof appSecret!=='string') {
        const sdk=await import('openclaw/plugin-sdk/secret-input-runtime');
        appSecret=(await sdk.resolveConfiguredSecretInputString({config:api.config,
          env:process.env,value:appSecret,path:'channels.feishu.accounts.'+account+'.appSecret'})).value;
      }
      if (!appSecret) throw Error('credential unavailable');
      const fc=await connect({...cfg,appSecret});
      const msg=await fc.get(ev.messageId);
      if (!msg.chat_id || msg.chat_id!==api.pluginConfig.chatId || msg.message_id!==ev.messageId ||
          msg.sender?.sender_type!=='user'||msg.msg_type!=='text'||msg.deleted||
          JSON.parse(msg.body.content).text.trim()!==body) return handled;
      const file=await select(api.pluginConfig.directory,cmd[1],cmd[2].trim());
      if (!file) return {handled:true,text:'没有匹配的稿件。可发送「稿件目录」「查稿 关键词」或「取稿 编号」。'};
      await fc.send(file,ev.messageId);
      api.logger.info('Private reader delivered attachment');
      return handled;
    } catch(err) {
      api.logger.warn('Private reader error '+(err.stage||'local')+' '+(Number(err.status)||0));
      return fail;
    }
  };
}
export default { id:'pap-cadre-reader',name:'PAP private reader',register(api) {
  api.on('before_dispatch',createHandler(api),{priority:100});
}};
