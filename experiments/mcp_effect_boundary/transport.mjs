import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
const self=fileURLToPath(import.meta.url);
const [mode,root,py,fixture,consumer,principal,drop]=process.argv.slice(2);
const require=createRequire(consumer);
for (const part of ['client','server','core']) {
  const name='@modelcontextprotocol/'+part;
  let dir=dirname(require.resolve(name));
  for (;;) {
    const path=join(dir,'package.json');
    if (existsSync(path)) {
      const pkg=JSON.parse(readFileSync(path,'utf8'));
      if (pkg.name===name) { assert.equal(pkg.version,'2.6.0'); break; }
    }
    assert.notEqual(dirname(dir),dir,'SDK package manifest missing');dir=dirname(dir);
  }
}
const load=name=>import(pathToFileURL(require.resolve(name)).href);
const {Client}=await load('@modelcontextprotocol/client');
const {StdioClientTransport}=await load('@modelcontextprotocol/client/stdio');
const {McpServer,fromJsonSchema}=await load('@modelcontextprotocol/server');
const {StdioServerTransport}=await load('@modelcontextprotocol/server/stdio');
const TOOL='synthetic_effect';
function worker(action,input){
  const p=spawnSync(py,['-B',fixture,action,root,principal],{input:input===undefined?'':JSON.stringify(input),encoding:'utf8',timeout:30000,env:process.env,windowsHide:true});
  assert.equal(p.status,0,p.stderr||'worker failed'); return JSON.parse(p.stdout);
}
if(mode==='server'){
  const schema=worker('schema');
  const server=new McpServer({name:'cfa-owner-boundary',version:'1.0.0'});
  server.registerTool(TOOL,{description:'Receive or lookup an approved synthetic effect',inputSchema:fromJsonSchema(schema.request),outputSchema:fromJsonSchema(schema.response)},async args=>{
    const result=worker('receive',args);
    if(drop==='yes'&&!result.error){
      process.stderr.write(JSON.stringify({event:'receiver-returned-before-response',pid:process.pid})+'\n');process.exit(73);
    }
    if(result.error)return {isError:true,content:[{type:'text',text:result.error}]};
    return {structuredContent:result,content:[{type:'text',text:JSON.stringify(result)}]};
  });
  await server.connect(new StdioServerTransport());
}else{
  const request=JSON.parse(readFileSync(0,'utf8'));
  const transport=new StdioClientTransport({command:process.execPath,args:[self,'server',root,py,fixture,consumer,principal,drop],cwd:root,env:process.env,stderr:'pipe'});
  let diagnostics='';transport.stderr.setEncoding('utf8');transport.stderr.on('data',chunk=>diagnostics+=chunk);
  const drained=new Promise(resolve=>transport.stderr.once('end',resolve));
  const client=new Client({name:'cfa-independent-fixture',version:'1.0.0'});
  try{
    await client.connect(transport);
    const pid=transport.pid;
    const tools=await client.listTools();assert.deepEqual(tools.tools.map(x=>x.name),[TOOL]);
    try{
      const result=await client.callTool({name:TOOL,arguments:request},undefined,{timeout:45000});
      assert.notEqual(drop,'yes');
      assert.equal(result.content.length,1);
      assert.equal(result.content[0].type,'text');
      if (!result.isError) {
        assert.deepEqual(Object.keys(result.structuredContent),['receipt']);
        assert.deepEqual(JSON.parse(result.content[0].text),result.structuredContent);
      }
      console.log(JSON.stringify({pid,status:result.isError?'DENIED':'RETURNED',response:result.isError?null:result.structuredContent}));
    }catch(e){
      if(drop!=='yes')throw e;
      assert.equal(e.code,'CONNECTION_CLOSED');await drained;assert.match(diagnostics,/receiver-returned-before-response/);
      console.log(JSON.stringify({pid,status:e.code,diagnostics}));
    }
  }finally{await client.close();}
}
