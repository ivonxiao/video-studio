import React,{useEffect,useState} from 'react';
import {Alert,Button,Space,Table} from 'antd';

const amount=(value)=>value==null?'—':Number(value).toLocaleString('zh-CN',{maximumFractionDigits:8});
export default function Usage({request,runId}) {
  const [data,setData]=useState(null),[error,setError]=useState(''),[page,setPage]=useState(1),[refresh,setRefresh]=useState(0);
  useEffect(()=>{
    let live=true;
    request('/api/llm/usage?page='+page+(runId?'&run_id='+encodeURIComponent(runId):''))
      .then(v=>{if(live){setData(v);setError('');}}).catch(e=>{if(live)setError(e.message);});
    return ()=>{live=false;};
  },[request,page,runId,refresh]);
  const totals=data?.totals;
  return <section><Space><h3>{runId?'本次制作的模型调用':'文本模型调用账本'}</h3>
    <Button size="small" onClick={()=>setRefresh(n=>n+1)}>刷新</Button></Space>
    {error&&<Alert type="error" title={error}/>}
    {totals&&<><p>{totals.calls} 次调用，失败 {totals.failed} 次。已记录 {amount(totals.tokens)} tokens
      （输入 {amount(totals.input_tokens)}，输出 {amount(totals.output_tokens)}）。</p>
      <p>已估算费用：{data.costs.length?data.costs.map(c=>c.currency+' '+amount(c.cost)).join(' / '):'—'}。
        {totals.calls-totals.priced} 次缺少完整用量或单价，{totals.calls-totals.metered} 次未取得总用量。</p></>}
    <Table size="small" rowKey="id" scroll={{x:730}} loading={!data&&!error} dataSource={data?.rows||[]}
      pagination={{current:page,total:Number(totals?.calls||0),pageSize:20,showSizeChanger:false,onChange:setPage}}
      locale={{emptyText:'尚无模型调用记录'}} expandable={{expandedRowRender:r=><><p>请求 ID：{r.request_id||'—'} ·
        输出上限 {amount(r.token_limit)} · 用时 {r.duration_ms??'—'} ms · 结束原因 {r.finish_reason||'—'} ·
        缓存输入 {amount(r.cached_tokens)} · 推理 {amount(r.reasoning_tokens)} · 单价（{r.currency}/百万 tokens）输入 {amount(r.input_rate)}，输出 {amount(r.output_rate)}</p>
        {r.failure_detail&&<Alert type="error" title={r.failure_detail}/>}</>}}
      columns={[{title:'时间',render:(_,r)=>new Date(r.started).toLocaleString('zh-CN')},{title:'环节',dataIndex:'stage'},
        {title:'模型',dataIndex:'model'},{title:'结果',render:(_,r)=>({pending:'待回执',success:'响应已解析',failed:'失败'})[r.status]},
        {title:'输入',render:(_,r)=>amount(r.input_tokens)},{title:'输出',render:(_,r)=>amount(r.output_tokens)},
        {title:'估算费用',render:(_,r)=>r.cost==null?'—':r.currency+' '+amount(r.cost)}]}/>
  </section>;
}
