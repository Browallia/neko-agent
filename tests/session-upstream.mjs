// Offline Responses fixture for the full Codex -> gateway -> MCP -> owner path.
import fs from "node:fs";
const fallback = globalThis.fetch;
let sequence = 0;
globalThis.fetch = async (url, options) => {
  if (!new URL(url).pathname.endsWith("/responses")) return fallback(url, options);
  if (process.env.NEKO_TEST_MONTHLY_QUOTA === "1") {
    fs.appendFileSync(process.env.NEKO_MODEL_HOME + "/attempts", "x");
    return new Response("You have exceeded your monthly quota, private", {status: 402, statusText: "Payment Required"});
  }
  const {tools, input} = JSON.parse(options.body);
  const last = input.at(-1);
  const catalog = [...tools, ...input.flatMap(i => i.tools ?? [])];
  const names = catalog.flatMap(t => t.tools?.map(x => x.name) ?? [t.name]);
  const result = last.type === "function_call_output" ? last.output : null;
  fs.appendFileSync(process.env.NEKO_MODEL_HOME + "/calls.jsonl",
    JSON.stringify({names, result, last: last.type}) + "\n");
  const user = JSON.stringify(input.findLast(i => i.role === "user"));
  const key = user.includes("follow-up") ? "get_subtask_result" : "dispatch_subtask";
  const args = key === "dispatch_subtask"
    ? {target_provider:"ollama", prompt:"检查项目材料", task_mode:"review"}
    : {subtask_id:1};
  const name = names.find(n => n?.endsWith(key));
  const namespace = catalog.find(t => t.tools?.some(x => x.name === name))?.name;
  const id = "fc_"+(++sequence), call_id = "call_"+sequence;
  let item = {type:"message",role:"assistant",id,content:[{type:"output_text",text:"fixture-ok",annotations:[]}]};
  if (!result && !user.includes("background") && sequence < 10) {
    if (name) {
      item = {type:"function_call", id, call_id, namespace, name, arguments:JSON.stringify(args)};
    } else if (last.type !== "tool_search_output") {
      item = {type:"tool_search_call", id, call_id, execution:"client", status:"completed",
              arguments:{query:key, limit:8}};
    }
  }
  const response = {id:"resp_"+sequence,object:"response",output:[],status:"in_progress"};
  const events = [
    {type:"response.created",response},
    {type:"response.output_item.added",output_index:0,item},
    {type:"response.output_item.done",output_index:0,item},
    {type:"response.completed",response:{...response,output:[item],status:"completed"}},
  ];
  return new Response(events.map((e,i) => "event: "+e.type+"\ndata: "+JSON.stringify({...e,sequence_number:i})+"\n\n").join(""),
    {headers:{"Content-Type":"text/event-stream"}});
};
