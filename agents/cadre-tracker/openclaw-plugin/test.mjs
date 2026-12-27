import {createHandler,select} from './index.js';
import assert from 'node:assert/strict';
import {mkdtemp,writeFile,symlink,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
const directory=await mkdtemp(join(tmpdir(),'reader-'));
try {
 const api={pluginConfig:{directory,chatId:'oc_demo'},config:{channels:{feishu:{accounts:{
   'cadre-tracker':{enabled:true,allowFrom:['ou_test'],appSecret:'demo'}}}}},logger:{warn(){},info(){}}};
 await writeFile(join(directory,'index.json'),JSON.stringify({M123ABCD:['id','20260101','测试']}));
 await writeFile(join(directory,'M123ABCD.txt'),'浙江，福建');
 await writeFile(join(directory,'目录.txt'),'测试');
 let sent=0, reads=0,chat='oc_demo';
 const ctx={accountId:'cadre-tracker',channelId:'feishu'};
 const ev={senderId:'ou_test',content:'取稿 M123ABCD',isGroup:false,messageId:'om_1'};
 const handler=createHandler(api,async()=>({
   async get(id){reads++;return {chat_id:chat,message_id:id,sender:{sender_type:'user'},msg_type:'text',body:{content:JSON.stringify({text:ev.content})}}},
   async send(file){assert.equal(file.name,'M123ABCD.txt');sent++}
 }));
 assert.equal(await handler({...ev,content:'普通聊天'},ctx),undefined);
 for(const extra of [{senderId:'ou_other'},{isGroup:true},{replyToId:'x'}])
   assert.deepEqual(await handler({...ev,...extra},ctx),{handled:true});
 assert.equal(reads,0);
 for(let i=0;i<2;i++)assert.deepEqual(await handler(ev,ctx),{handled:true});
 chat='oc_other';
 await handler({...ev,messageId:'om_2'},ctx);
 assert.equal(sent,1);
 assert.equal(await select(directory,'取稿','../secret'),null);
 assert.equal(await select(directory,'取稿','M123ABCE'),null);
 assert.equal((await select(directory,'查稿','浙江 福建')).data.includes('M123ABCD'),true);
 assert.equal((await select(directory,'稿件目录','')).name,'目录.txt');
 await rm(join(directory,'M123ABCD.txt'));
 await symlink('目录.txt',join(directory,'M123ABCD.txt'));
 await assert.rejects(select(directory,'取稿','M123ABCD'));
 console.log('reader tests passed');
} finally {await rm(directory,{recursive:true,force:true})}
