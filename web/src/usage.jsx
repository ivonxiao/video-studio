import React, {useEffect, useState} from 'react';
import {Alert, Button, Dropdown, Empty, Form, Modal, Select, Space, Table, Tabs, Tag, message} from 'antd';
import {DeleteOutlined, ReloadOutlined, SettingOutlined} from '@ant-design/icons';
import {MediaPriceDraft,callPriceFields,priceDraft,serializePrice} from './media-pricing.jsx';
import './usage.css';

const kinds={image:'图片生成',video:'视频生成',speech:'原片转写（ASR）',text:'文本与视觉'};
const amount=value=>value==null?'—':Number(value).toLocaleString('zh-CN',{maximumFractionDigits:8});
const currencyAmount=new Intl.NumberFormat('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
const money=row=>row.cost==null?'—':row.currency+' '+currencyAmount.format(row.cost);
const currencyTotals=costs=>costs?.map(money).join(' / ')||'—';
const mediaUsage=(row,count,time)=>[
  row[count]!=null&&row.kind==='image'?amount(row[count])+' 张':null,
  row[time]!=null?amount(row[time])+' 秒':null,
].filter(Boolean).join(' · ');
const usage=(row,count,time,tokens)=>[
  mediaUsage(row,count,time),
  row[tokens]!=null?amount(row[tokens])+' tokens':null,
  row[tokens]==null&&row.input_tokens!=null?amount(row.input_tokens)+' 输入 tokens':null,
  row[tokens]==null&&row.output_tokens!=null?amount(row.output_tokens)+' 输出 tokens':null,
].filter(Boolean).join(' · ')||'—';
const tokenColumns=[
  {title:'输入 tokens',align:'right',render:(_,row)=><>{amount(row.input_tokens)}
    {row.cached_tokens!=null&&<small>其中缓存命中 {amount(row.cached_tokens)}</small>}</>},
  {title:'输出 tokens',dataIndex:'output_tokens',align:'right',render:amount},
  {title:'总 tokens',dataIndex:'tokens',align:'right',render:amount},
];

function PricingDialog({request,onClose,onSaved}) {
  const [form]=Form.useForm();
  const [models,setModels]=useState(null);
  const [selected,setSelected]=useState(null);
  const [saving,setSaving]=useState(false);
  const [error,setError]=useState('');
  const [refresh,setRefresh]=useState(0);
  const [clearPending,setClearPending]=useState(false);
  const model=models?.find(item=>item.key===selected);

  function select(item) {
    setSelected(item?.key||null);
    setClearPending(false);
    form.resetFields();
    if(item)form.setFieldsValue(priceDraft(item.price,item.default_mode));
  }

  useEffect(()=>{
    let active=true;
    setError('');
    request('/api/costs/pricing').then(items=>{
      if(active){setModels(items);select(items[0]);}
    }).catch(e=>{if(active)setError(e.message);});
    return ()=>{active=false;};
  },[request,refresh]);

  async function save(values) {
    if(!model||saving)return;
    setSaving(true);
    setError('');
    const price=serializePrice(values,model.kind);
    try {
      const next=await request('/api/costs/pricing','PUT',{model_key:model.key,price});
      setModels(next);
      select(next.find(item=>item.key===model.key));
      onSaved(price?'计费单价已保存':'计费单价已清空');
    } catch(e) {
      setError(e.message);
    } finally {
      setSaving(false);
    }
  }

  return <Modal open title="模型计费设置" cancelText="关闭" okText={saving?'保存中…':'保存单价'}
    onCancel={()=>{if(!saving)onClose();}} onOk={()=>clearPending?save(null):form.submit()} confirmLoading={saving}
    okButtonProps={{disabled:!model}} cancelButtonProps={{disabled:saving}}>
    <p>按模型提供常用计费单位，单价以实际使用的服务为准。文本与视觉单价在模型配置中设置。</p>
    {error&&<Alert type="error" showIcon title={error}
      action={!models&&<Button onClick={()=>setRefresh(n=>n+1)}>重试</Button>}/>}
    <Form form={form} layout="vertical" requiredMark={false} disabled={saving} onFinish={save}>
      <Form.Item label="图片、视频或 ASR 模型">
        <Select value={selected} loading={!models&&!error} onChange={key=>{setError('');select(models.find(i=>i.key===key));}}
          options={models?.map(item=>({value:item.key,label:kinds[item.kind]+' · '+item.model+' · '+item.provider}))}/>
      </Form.Item>
      {model&&<>
        <p className="cost-endpoint">{model.endpoint}</p>
        <MediaPriceDraft model={model} canClear={!!model.price} clearPending={clearPending} onClear={pending=>{
          setClearPending(pending);setError('');
        }}/>
      </>}
      {models&&!models.length&&<Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="请先配置图片、视频或转写模型"/>}
    </Form>
  </Modal>;
}

function CallDetail({row}) {
  const price=row.pricing;
  const totalOnly=row.kind==='text'&&row.total_tokens>0&&row.input_tokens==null&&row.output_tokens==null;
  const rateLabel=row.price_source==='backfill'?'补算所用单价':'调用时单价';
  return <div className="cost-call-detail">
    {row.endpoint&&<p>{row.endpoint}</p>}
    {(row.request_id||row.task_id)&&<p>{row.request_id&&'请求 ID '+row.request_id}{row.request_id&&row.task_id?' · ':''}
      {row.task_id&&'任务 ID '+row.task_id}</p>}
    {row.served_model&&row.served_model!==row.model&&<p>供应商实际执行模型 {row.served_model}</p>}
    {row.requested_seconds!=null&&<p>提交时长 {amount(row.requested_seconds)} 秒
      {row.duration_source==='request'&&' · 费用按提交时长估算'}</p>}
    {row.duration_source==='audio'&&<p>时长来自本地测量的送审音频</p>}
    {row.duration_source==='output'&&<p>时长来自下载的视频成片</p>}
    {row.total_tokens!=null&&<p>总用量 {amount(row.total_tokens)} tokens</p>}
    {totalOnly&&row.cost==null&&<p>缺少输入与输出的用量拆分，费用待确认。</p>}
    {row.input_tokens!=null&&<p>输入 {amount(row.input_tokens)} tokens
      {row.input_image_tokens!=null&&' · 图像输入 '+amount(row.input_image_tokens)+' tokens'}
      {row.input_text_tokens!=null&&' · 文本输入 '+amount(row.input_text_tokens)+' tokens'}</p>}
    {(row.output_tokens!=null||row.reasoning_tokens!=null)&&<p>{[
      row.output_tokens!=null&&'输出 '+amount(row.output_tokens)+' tokens',
      row.reasoning_tokens!=null&&'推理 '+amount(row.reasoning_tokens)+' tokens',
    ].filter(Boolean).join(' · ')}</p>}
    {row.cached_tokens!=null&&<p>缓存命中输入 {amount(row.cached_tokens)} tokens
      {row.input_tokens>=row.cached_tokens&&row.input_tokens!=null&&' · 未命中输入 '+amount(row.input_tokens-row.cached_tokens)+' tokens'}</p>}
    {price&&<p>{rateLabel} {price.currency} · {callPriceFields(price,row.variant).map(([label,rate])=>label+' '+amount(rate)).join(' · ')}</p>}
    {row.output_token_billing&&<p>Seedance 按回执中的输出 Token 和配置的输出单价估算。</p>}
    {price?.mode==='io_tokens'&&price.cached_input_rate!=null&&row.input_tokens>0&&row.cached_tokens==null&&row.cost!=null&&
      <p>接口未返回缓存用量，全部输入按普通输入单价估算。</p>}
    {row.token_limit>0&&(row.input_rate!=null||row.cached_input_rate!=null||row.output_rate!=null)&&<p>
      {rateLabel}（每百万 tokens）{row.currency} · 未命中输入 {amount(row.input_rate)} · 缓存命中 {amount(row.cached_input_rate)} · 输出 {amount(row.output_rate)}</p>}
    {row.duration_ms!=null&&<p>请求耗时 {amount(row.duration_ms)} 毫秒</p>}
    {(row.http_status!=null||row.error_code)&&<p>
      {[row.http_status!=null&&`HTTP 状态码 ${row.http_status}`,row.error_code&&`供应商错误码 ${row.error_code}`].filter(Boolean).join(' · ')}
    </p>}
    {row.finish_reason&&<p>结束原因 {row.finish_reason}</p>}
    {row.failure_detail&&<Alert type="error" showIcon title={row.failure_detail}/>}
  </div>;
}

export default function Usage({request,runId,projectId,settingsOpen}) {
  const [data,setData]=useState(null);
  const [projects,setProjects]=useState([]);
  const [error,setError]=useState('');
  const [pending,setPending]=useState(true);
  const [kind,setKind]=useState('');
  const [page,setPage]=useState(1);
  const [refresh,setRefresh]=useState(0);
  const [pricing,setPricing]=useState(false);
  const [clearTarget,setClearTarget]=useState(null);
  const [clearing,setClearing]=useState(false);
  const [clearError,setClearError]=useState('');
  const [notice,noticeContext]=message.useMessage();

  useEffect(()=>{
    if(settingsOpen)return;
    let live=true;
    const query=new URLSearchParams({page:String(page)});
    if(runId)query.set('run_id',runId);
    if(projectId)query.set('project_id',projectId);
    if(kind)query.set('kind',kind);
    setPending(true);
    setError('');
    request('/api/costs?'+query).then(result=>{
      if(live){setData(result);setProjects(result.project_options);}
    })
      .catch(e=>{if(live)setError(e.message);}).finally(()=>{if(live)setPending(false);});
    return ()=>{live=false;};
  },[request,kind,page,runId,projectId,refresh,settingsOpen]);

  function selectProject(id) {
    setPage(1);
    setData(null);
    window.location.hash=id?'/costs?project='+encodeURIComponent(id):'/costs';
  }

  function confirmClear(scope) {
    setClearError('');
    const project=projects.find(item=>item.id===projectId);
    setClearTarget(scope==='project'?{scope,project_id:projectId,title:project?.title||projectId}:{scope});
  }

  async function clearCalls() {
    if(clearing)return;
    setClearing(true);
    setClearError('');
    try {
      const {scope,project_id}=clearTarget;
      const result=await request('/api/costs/clear','POST',{scope,project_id});
      setRefresh(n=>n+1);
      setPage(1);
      setData(null);
      setClearTarget(null);
      notice.success({content:'已清除 '+amount(result.deleted)+' 条成本记录',duration:10});
    } catch(e) {
      setClearError(e.message);
    } finally {
      setClearing(false);
    }
  }

  const totals=data?.totals;
  return <section className="cost-ledger">
    {noticeContext}
    <div className="studio-heading">
      <div><h1>成本分析</h1><p>{runId?'本次制作的用量和估算费用':'按短剧和模型查看用量和估算费用'}</p></div>
      <Space wrap>
        <Dropdown trigger={['click']} menu={{onClick:({key})=>confirmClear(key),items:[
          {key:'project',label:'清除本剧记录',danger:true,disabled:!projectId},
          {key:'all',label:'清除全部记录',danger:true},
        ]}}><Button icon={<DeleteOutlined/>}>清除记录</Button></Dropdown>
        <Button icon={<ReloadOutlined/>} loading={pending} onClick={()=>setRefresh(n=>n+1)}>刷新</Button>
        <Button type="primary" icon={<SettingOutlined/>} onClick={()=>setPricing(true)}>计费设置</Button>
      </Space>
    </div>
    <div className="cost-project-filter">
      <label htmlFor="cost-project">短剧</label>
      <Select id="cost-project" className="cost-project-select" showSearch={{optionFilterProp:'label'}}
        value={projectId||(runId?'current-run':'')} loading={pending&&!projects.length}
        onChange={selectProject} options={[
          {value:'',label:'全部短剧'}, ...(runId?[{value:'current-run',label:'本次制作'}]:[]),
          ...projects.map(project=>({value:project.id,label:(project.title||project.id)+(project.deleted?'（已删除）':'')})),
        ]}/>
    </div>
    <Tabs activeKey={kind||'all'} onChange={next=>{setKind(next==='all'?'':next);setPage(1);setData(null);}}
      items={[{key:'all',label:'全部'},...Object.entries(kinds).map(([key,label])=>({key,label}))]}/>
    {error&&<Alert type="error" showIcon title={error}/>}
    <div className="cost-metrics" aria-label="成本概览" aria-busy={pending}>
      <div><span>估算费用</span><strong>{currencyTotals(data?.costs)}</strong></div>
      <div><span>调用次数</span><strong>{amount(totals?.calls)}</strong></div>
      <div><span>已取得用量</span><strong>{amount(totals?.metered)}</strong></div>
      <div><span>费用待确认</span><strong>{totals?amount(totals.calls-totals.priced):'—'}</strong></div>
    </div>
    <div className="cost-metrics cost-token-metrics" aria-label="Token 用量概览" aria-busy={pending}>
      <div><span>输入 tokens</span><strong>{amount(totals?.input_tokens)}</strong></div>
      <div><span>其中缓存命中输入</span><strong>{amount(totals?.cached_tokens)}</strong></div>
      <div><span>输出 tokens</span><strong>{amount(totals?.output_tokens)}</strong></div>
      <div><span>总 tokens</span><strong>{amount(totals?.tokens)}</strong></div>
    </div>
    <p className="cost-rate-note">调用时已有单价的记录按当时单价估算。图片、视频和 ASR 的历史补算费用随模型单价更新。</p>
    {!projectId&&!runId&&<div className="studio-card cost-table">
      <h2>短剧汇总</h2>
      <Table size="small" rowKey={row=>row.id||'unassigned'} loading={pending} dataSource={data?.projects||[]}
        scroll={{x:780}} pagination={{pageSize:8,hideOnSinglePage:true,showSizeChanger:false}}
        locale={{emptyText:'暂无短剧用量'}} columns={[
          {title:'短剧',render:(_,row)=>row.id?<Button type="link" className="cost-project-link" onClick={()=>selectProject(row.id)}>
            {row.title||row.id}{projects.find(project=>project.id===row.id)?.deleted?'（已删除）':''}</Button>:'未关联短剧'},
          {title:'调用',dataIndex:'calls',align:'right',render:amount},
          ...tokenColumns,
          {title:'费用待确认',align:'right',render:(_,row)=>amount(row.calls-row.priced)},
          {title:'估算费用',align:'right',render:(_,row)=>currencyTotals(row.costs)},
        ]}/>
    </div>}
    <div className="studio-card cost-table">
      <h2>模型汇总</h2>
      <Table size="small" rowKey={r=>[r.kind,r.model,r.protocol,r.model_key,r.currency].join('/')}
        loading={pending} pagination={false} dataSource={data?.models||[]} scroll={{x:940}}
        locale={{emptyText:'暂无模型用量'}} columns={[
          {title:'类型',render:(_,r)=>kinds[r.kind]},
          {title:'模型',render:(_,r)=><>{r.model}<small>{r.protocol}</small></>},
          {title:'调用',dataIndex:'calls',align:'right',render:amount},
          ...tokenColumns,
          {title:'张数 / 时长',align:'right',render:(_,r)=>mediaUsage(r,'quantity','seconds')||'—'},
          {title:'费用待确认',align:'right',render:(_,r)=>amount(r.calls-r.priced)},
          {title:'估算费用',align:'right',render:(_,r)=>money(r)},
        ]}/>
    </div>
    <div className="studio-card cost-table">
      <h2>调用明细</h2>
      <Table size="small" rowKey="id" scroll={{x:projectId?880:1010}} loading={pending} dataSource={data?.rows||[]}
        pagination={{current:page,total:Number(totals?.calls||0),pageSize:20,showSizeChanger:false,onChange:setPage}}
        locale={{emptyText:'尚无模型调用记录'}} expandable={{expandedRowRender:row=><CallDetail row={row}/>}}
        columns={[
          {title:'时间',render:(_,r)=>new Date(r.started).toLocaleString('zh-CN')},
          ...(!projectId?[{title:'短剧',render:(_,r)=>r.project_title||'—'}]:[]),
          {title:'环节',dataIndex:'stage'},
          {title:'模型',render:(_,r)=><>{r.model}{r.variant&&<small>{r.variant}</small>}</>},
          {title:'状态',render:(_,r)=><Tag color={{pending:'processing',success:'success',failed:'error'}[r.status]}>
            {{pending:'待回执',success:'已响应',failed:'失败'}[r.status]||r.status}</Tag>},
          {title:'用量',align:'right',render:(_,r)=>usage(r,'quantity','media_seconds','total_tokens')},
          {title:'估算费用',align:'right',render:(_,r)=><>{money(r)}{r.cost!=null&&r.price_source==='backfill'&&<small>补算</small>}</>},
        ]}/>
    </div>
    {pricing&&<PricingDialog request={request} onClose={()=>setPricing(false)}
      onSaved={content=>{setRefresh(n=>n+1);notice.success({content,duration:10});}}/>}
    <Modal open={!!clearTarget} title={clearTarget?.scope==='project'?'清除《'+clearTarget.title+'》的成本记录？':'清除全部成本记录？'}
      okText={clearing?'清除中…':'确认清除'} cancelText="取消" confirmLoading={clearing}
      okButtonProps={{danger:true}} cancelButtonProps={{disabled:clearing}} closable={!clearing} keyboard={!clearing}
      onCancel={()=>{if(!clearing)setClearTarget(null);}} onOk={clearCalls}>
      <p>{clearTarget?.scope==='project'?'将清除本剧所有制作版本、所有模型类型的用量和费用记录。':
        '将清除所有短剧以及未关联短剧的用量和费用记录。'}</p>
      <p>清除不可撤销，之后发起的调用会继续记账。</p>
      {clearError&&<Alert type="error" showIcon title={clearError}/>}
    </Modal>
  </section>;
}
