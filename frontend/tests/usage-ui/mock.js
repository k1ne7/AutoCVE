export const listOneClickCveBatches=async()=>[]
export const getOneClickCveBatch=()=>{},resumeOneClickCveProject=()=>{},cancelOneClickCveBatch=()=>{}
export const createOneClickCveBatch=(count,prefer,guidance)=>new Promise((resolve,reject)=>{
window.success=()=>resolve({id:'mock',user_prompt:guidance.prompt,filters_json:guidance,projects:[],status:'completed'})
window.failure=()=>reject(new Error('mock'))})
const bucket={total:123456,reported:123456,estimated:0,historical:0,missing:1,pending:1,failed:2,unassigned:0,calls:2}
export const getUsageOverview=async days=>{
await new Promise(r=>setTimeout(r,days===7?600:10))
return {timezone:'UTC',range:{...bucket,days},today:bucket,all_time:bucket,daily:[],by_model:[]}}
export const getTaskUsage=async({days})=>({total:1,items:[{...bucket,task_id:'1',name:'sample-'+(days||'all'),total_tokens:123456,lifetime_tokens:987654,unknown_split:1}]})
