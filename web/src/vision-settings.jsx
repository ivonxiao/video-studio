import React, {useEffect, useState} from 'react';
import {Alert, Button, Form, Input, InputNumber, Popconfirm, Select, Space, Spin} from 'antd';
import {PlusOutlined} from '@ant-design/icons';
import ModelConfigDialog from './model-config-dialog.jsx';

const protocols=[
  {value:'responses', label:'OpenAI Responses'},
  {value:'chat_completions', label:'OpenAI-compatible Chat Completions'},
];
const inventoryModes=[
  {value:'video', label:'视频识别'},
  {value:'frames', label:'抽帧识别'},
];
const defaults={name:'', protocol:'responses', base_url:'', model:'', api_key:'',
  max_output_tokens:8192, inventory_mode:'video', currency:'CNY', input_rate:null, cached_input_rate:null, output_rate:null};
const stages=[
  {key:'default', label:'默认模型', hint:'台词翻译、人名本地化及沿用默认的环节。'},
  {key:'assets', label:'资产识别', hint:'首轮识别和资产复核。较大的视频使用对象存储的限时地址。'},
  {key:'storyboard', label:'逐镜分镜', hint:'分析原片镜头中的人物、动作和机位。'},
];

function ModelRouting({registry, options, busy, assign, onResume, notice}) {
  return <aside className="current model-routing" aria-labelledby="model-routing-title">
    <h2 id="model-routing-title">环节用哪个模型</h2>
    {notice&&<Alert type={notice.type} showIcon title={notice.message}/>}
    {options.length ? <div className="model-routing-list">
      {stages.map(({key,label,hint})=><div className="model-route" key={key}>
        <label htmlFor={'model-route-'+key}>{label}</label>
        <Select id={'model-route-'+key} value={registry.routing[key]||'default'} aria-label={label}
          options={key==='default'?options:[{value:'default',label:'沿用默认模型'},...options]}
          onChange={value=>assign(key,value==='default'?null:value)} disabled={!!busy} loading={busy===key}
          popupMatchSelectWidth={false}/>
        <p>{hint}</p>
      </div>)}
      {onResume&&<Button type="primary" disabled={!!busy} loading={busy==='resume'} onClick={onResume}>继续当前任务</Button>}
    </div> : <p className="model-hint">保存第一套配置后，各环节会默认使用它。</p>}
  </aside>;
}

function VisionProfileDialog({request,profile,onSaved,onClose}){
  const [form]=Form.useForm();
  const [busy,setBusy]=useState(null);
  const [error,setError]=useState('');
  const [notice,setNotice]=useState('');
  const protocol=Form.useWatch('protocol',{form,preserve:true});
  const baseUrl=Form.useWatch('base_url',{form,preserve:true});
  const canReuseKey=!!profile&&profile.protocol===protocol&&profile.base_url===baseUrl?.trim().replace(/\/+$/,'');
  const {name,model,currency,input_rate,cached_input_rate,output_rate,max_output_tokens,inventory_mode,base_url}=profile||defaults;
  const initial={name,model,currency,input_rate,cached_input_rate,output_rate,max_output_tokens,inventory_mode,base_url,
    protocol:(profile||defaults).protocol,chat_output_format:profile?.chat_output_format||'json_schema'};

  useEffect(()=>{
    if(!notice)return;
    const timer=setTimeout(()=>setNotice(''),10000);
    return ()=>clearTimeout(timer);
  },[notice]);

  async function submit(action, values){
    const body={...values,profile_id:profile?.id,api_key:values.api_key||null,expected_version:profile?.version||0};
    setBusy(action);setError('');setNotice('');
    try{
      if(action==='save')onSaved(await request('/api/llm/profiles','PUT',body));
      else{
        const result=await request('/api/llm/profiles/test?vision='+(action==='vision'),'POST',body);
        setNotice(action==='vision'?`${result.model} 已识别测试图`:`${result.model} 已通过文本测试`);
      }
    }catch(e){setError(e.message);}
    finally{setBusy(null);}
  }

  async function test(action){
    const values=await form.validateFields().catch(()=>null);
    if(values)await submit(action,values);
  }

  return <ModelConfigDialog title={(profile?'编辑':'新增')+'文本与视觉配置'} form={form} initialValues={initial}
    onSave={values=>submit('save',values)} onClose={onClose} busy={busy} error={error} notice={notice}
    actions={<>
      <Button disabled={!!busy} loading={busy==='vision'} onClick={()=>test('vision')}>测试图片输入</Button>
      <Button disabled={!!busy} loading={busy==='test'} onClick={()=>test('test')}>测试文本连接</Button>
    </>}>
    <fieldset className="provider-fields"><legend>模型连接</legend>
      <Form.Item name="name" label="配置名称"><Input maxLength={160} placeholder="留空使用模型 ID"/></Form.Item>
      <Form.Item name="protocol" label="接口协议" rules={[{required:true,message:'请选择协议'}]}>
        <Select options={protocols}/>
      </Form.Item>
      {protocol==='chat_completions'&&<Form.Item name="chat_output_format" label="结构化输出">
        <Select options={[{value:'json_schema',label:'严格 JSON Schema（默认）'},
          {value:'json_object',label:'JSON 对象（兼容模式）'}]}/>
      </Form.Item>}
      <Form.Item name="base_url" label="接口 Base URL" rules={[{required:true,message:'请输入接口地址'}]}>
        <Input autoComplete="off" placeholder="https://服务商地址/v1"/>
      </Form.Item>
      <Form.Item name="model" label="模型 ID" rules={[{required:true,message:'请输入模型 ID'}]}>
        <Input autoComplete="off"/>
      </Form.Item>
      <Form.Item name="api_key" label="API 密钥" rules={[{required:!canReuseKey,message:'请输入 API 密钥'}]}>
        <Input.Password autoComplete="new-password" placeholder={canReuseKey?'留空保留本配置的密钥':'输入当前接口的密钥'}/>
      </Form.Item>
      <Form.Item name="max_output_tokens" label="单次最大输出 tokens" rules={[{required:true}]}>
        <InputNumber min={1} max={1048576} precision={0}/>
      </Form.Item>
      <Form.Item name="inventory_mode" label="首轮资产识别输入方式"><Select options={inventoryModes}/></Form.Item>
    </fieldset>
    <fieldset className="provider-fields"><legend>计费单价（选填）</legend>
      <Form.Item name="currency" label="计价币种"><Select options={['CNY','USD'].map(value=>({value,label:value}))}/></Form.Item>
      <Form.Item name="input_rate" label="每百万未命中输入 tokens 单价"><InputNumber min={0} max={1000000} placeholder="选填" style={{width:'100%'}}/></Form.Item>
      <Form.Item name="cached_input_rate" label="每百万缓存命中输入 tokens 单价"><InputNumber min={0} max={1000000} placeholder="选填" style={{width:'100%'}}/></Form.Item>
      <Form.Item name="output_rate" label="每百万输出 tokens 单价"><InputNumber min={0} max={1000000} placeholder="选填" style={{width:'100%'}}/></Form.Item>
      <p className="model-hint">供应商报告缓存命中且缓存单价留空时，费用显示为待确认。</p>
    </fieldset>
  </ModelConfigDialog>;
}

export default function VisionSettings({request,afterSave}) {
  const [registry,setRegistry]=useState(null);
  const [selected,setSelected]=useState(null);
  const [editor,setEditor]=useState(null);
  const [busy,setBusy]=useState(null);
  const [notice,setNotice]=useState(null);
  const [loadError,setLoadError]=useState(null);
  const profile=registry?.profiles.find(item=>item.id===selected);
  const options=(registry?.profiles||[]).map(({id,name,model})=>({value:id,label:name===model?model:`${name} · ${model}`}));

  function openProfile(item) {
    setEditor({profile:item});
    setNotice(null);
  }

  useEffect(()=>{
    let active=true;
    request('/api/llm/profiles').then(data=>{
      if(!active)return;
      setRegistry(data);
      setSelected(data.routing.default);
    }).catch(error=>{if(active)setLoadError(error.message);});
    return ()=>{active=false;};
  },[request]);

  useEffect(()=>{
    if(notice?.type!=='success')return;
    const timer=setTimeout(()=>setNotice(null),10000);
    return ()=>clearTimeout(timer);
  },[notice]);

  async function perform(action,operation) {
    setBusy(action);
    setNotice(null);
    try{await operation();}
    catch(error){setNotice({type:'error',message:error.message, routing:action==='resume'||stages.some(item=>item.key===action)});}
    finally{setBusy(null);}
  }

  function profileSaved(data){
    setRegistry(data);
    setSelected(data.id);
    setEditor(null);
    setNotice({type:'success',message:'模型配置已保存'});
  }

  async function deleteProfile() {
    await perform('delete',async()=>{
      const data=await request('/api/llm/profiles/'+profile.id,'DELETE');
      setRegistry(data);
      setSelected(data.routing.default);
      setNotice({type:'success',message:`已删除「${profile.name}」`});
    });
  }

  async function assign(stage,profileId) {
    await perform(stage,async()=>{
      const data=await request('/api/llm/routing','PUT',{
        stage,profile_id:profileId,expected_version:registry.routing.version,
      });
      setRegistry(data);
      setNotice({type:'success',routing:true,message:`${stages.find(item=>item.key===stage).label}已切换`});
    });
  }

  if(loadError)return <Alert type="error" showIcon title={loadError}/>;
  return <Spin spinning={!registry} aria-label="模型配置"><div className="settings-grid">
    <section className="editor model-profile-editor" aria-labelledby="model-profile-title">
      <h2 id="model-profile-title">已保存的模型配置</h2>
      <div className="model-profile-picker">
        <Select value={selected||undefined} aria-label="已保存的配置" placeholder="选择已保存的配置"
          options={options} disabled={!!busy||!options.length} showSearch optionFilterProp="label"
          onChange={id=>{setSelected(id);setNotice(null);}}/>
        <Button type="primary" icon={<PlusOutlined/>} disabled={!!busy||!registry} onClick={()=>openProfile()}>新增配置</Button>
      </div>
      {profile&&<>
        <p className="model-hint">{profile.base_url}</p>
        <Space>
          <Button disabled={!!busy} onClick={()=>openProfile(profile)}>编辑所选配置</Button>
          <Popconfirm title={`删除「${profile.name}」？`} description="使用此配置的专用环节将沿用默认模型。"
            okText="删除" cancelText="取消" okButtonProps={{danger:true}} onConfirm={deleteProfile}>
            <Button danger disabled={!!busy} loading={busy==='delete'}>删除所选配置</Button>
          </Popconfirm>
        </Space>
      </>}
      {notice&&!notice.routing&&<Alert type={notice.type} showIcon title={notice.message}/>}
    </section>
    <ModelRouting registry={registry} options={options} busy={busy} assign={assign}
      notice={notice?.routing?notice:null}
      onResume={afterSave?()=>perform('resume',afterSave):undefined}/>
    {editor&&<VisionProfileDialog request={request} profile={editor.profile} onSaved={profileSaved} onClose={()=>setEditor(null)}/>}
  </div></Spin>;
}
