import React,{useEffect,useState} from 'react';
import VisionSettings from './vision-settings.jsx';
import {ModelPriceEditor} from './media-pricing.jsx';
import MediaPresetDialog from './media-preset-dialog.jsx';
import {Alert,AutoComplete,Button,Checkbox,Form,Input,InputNumber,Select,Space,Spin,Tabs} from 'antd';

const sections=[
  {key:'vision',label:'文本与视觉'}, {key:'image',label:'图片定稿'},
  {key:'video',label:'音画生成'}, {key:'speech',label:'原片转写（ASR）'}, {key:'cos',label:'对象存储'},
];

export default function ModelSettings({request,embedded=false,afterSave,initialTab,family,continueMedia=false,onMediaSaved}) {
  const [form]=Form.useForm();
  const [settings,setSettings]=useState(null);
  const [busy,setBusy]=useState(false);
  const [notice,setNotice]=useState(null);
  const [error,setError]=useState('');
  const provider=Form.useWatch('image_provider',{form,preserve:true});
  const initial=initialTab||(!embedded && new URLSearchParams(window.location.search).get('tab'))||'vision';
  const [tab,setTab]=useState(sections.some(item=>item.key===initial)?initial:'vision');
  const [mediaOpened,setMediaOpened]=useState(tab!=='vision');
  const [editingFamily,setEditingFamily]=useState(null);
  const [makeDefault,setMakeDefault]=useState(false);
  const [concurrencyDraft,setConcurrencyDraft]=useState(null);
  const [presets,setPresets]=useState([]);
  const [presetId,setPresetId]=useState(null);
  const [presetEditor,setPresetEditor]=useState(null);
  const [presetNotice,setPresetNotice]=useState('');
  const [presetError,setPresetError]=useState('');
  const models=settings?.video_models||[];
  const video=models.find(m=>m.value===(family||editingFamily||settings?.profile.video_family));
  const connection=video?.connection;
  const routes={minimax:{label:'MiniMax H3 V2',suffix:'/v2'},wan:{label:'百炼 Wan 3',suffix:'/api/v1'}};
  const videoFields=Form.useWatch(values=>({
    video_base:values.video_base,minimax_base:values.minimax_base,wan_base:values.wan_base,ark_base:values.ark_base,
    minimax_protocol:values.minimax_protocol,wan_protocol:values.wan_protocol,
    model:video?values[video.field]:undefined,
  }),{form,preserve:true})||{};
  const pricedFields=Form.useWatch(values=>({
    ark_base:values.ark_base,openai_base:values.openai_base,speech_base:values.speech_base,
    seedream_model:values.seedream_model,gpt_image_model:values.gpt_image_model,speech_model:values.speech_model,
  }),{form,preserve:true})||{};
  const protocol=connection==='video'?'ark':videoFields[connection+'_protocol']||connection;
  const videoBase=videoFields[connection+'_base'];
  const resolvedVideoBase=videoBase||(connection==='video'?videoFields.ark_base:'');
  const savedVideoBase=settings?.profile[connection+'_base']||(connection==='video'?settings?.profile.ark_base:'');
  const concurrency=settings?.video_concurrency;
  const defaultConcurrency=concurrency?.default??5;
  const savedConcurrency=(resolvedVideoBase||'').trim().replace(/\/+$/,'')===savedVideoBase&&
    videoFields.model?.trim()===settings?.profile[video?.field]?.trim()
    ?concurrency?.limits[video?.value]??defaultConcurrency:defaultConcurrency;
  let usesSeedanceAssets=false;
  if(connection==='video'){
    try{
      const host=new URL(videoBase||settings?.profile.ark_base).hostname.replace(/\.$/,'');
      usesSeedanceAssets=host==='fzyinghe.com'||host.endsWith('.fzyinghe.com');
    }catch{}
  }
  const taskPath=protocol==='ark'?'/contents/generations/tasks':protocol==='minimax'?'/video_generation':'/services/aigc/video-generation/video-synthesis';
  const pricedTab=['image','video','speech'].includes(tab);

  function savedModel(data){
    return data?.cost_models?.find(model=>model.kind===tab&&
      (tab==='speech'||model.provider===(tab==='video'?video?.value:provider)));
  }

  const imageApi=provider==='gpt-image'?'openai':'ark';
  const imageModelField=provider==='gpt-image'?'gpt_image_model':'seedream_model';
  const currentPriceModel=savedModel(settings);
  const baseNormalized=value=>(value||'').trim().replace(/\/+$/,'');
  const sameConnection=tab==='video'?baseNormalized(resolvedVideoBase)===savedVideoBase&&videoFields.model?.trim()===currentPriceModel?.model:
    tab==='image'?settings?.profile.image_provider===provider&&baseNormalized(pricedFields[imageApi+'_base'])===settings?.profile[imageApi+'_base']&&
      pricedFields[imageModelField]===currentPriceModel?.model:
    baseNormalized(pricedFields.speech_base)===settings?.profile.speech_base&&pricedFields.speech_model===currentPriceModel?.model;
  const availablePresets=presets.filter(preset=>preset.kind===tab&&
    (tab!=='video'||!family||preset.settings.video_family===family));
  const selectedPreset=availablePresets.find(preset=>preset.id===presetId);
  const priceModel=selectedPreset?.cost_model||(sameConnection?currentPriceModel:null);
  useEffect(()=>{
    if(!embedded)document.title='模型配置 · Video Studio';
  },[embedded]);
  useEffect(()=>{
    if(!mediaOpened)return;
    let active=true;
    request('/api/production/services').then(data=>{
      if(active){form.setFieldsValue(data.profile);setSettings(data);}
    }).catch(e=>{if(active)setError(e.message);});
    request('/api/production/media-presets').then(data=>{if(active)setPresets(data);})
      .catch(e=>{if(active)setPresetError(e.message);});
    return ()=>{active=false;};
  },[request,form,mediaOpened]);
  useEffect(()=>{
    if(notice?.type!=='success')return;
    const timer=setTimeout(()=>setNotice(null),10000);
    return ()=>clearTimeout(timer);
  },[notice]);
  useEffect(()=>{
    if(!presetNotice)return;
    const timer=setTimeout(()=>setPresetNotice(''),10000);
    return ()=>clearTimeout(timer);
  },[presetNotice]);

  function applySettings(saved){
    setSettings(saved);
    if(tab==='video'){setMakeDefault(false);setConcurrencyDraft(null);}
    form.setFieldsValue({...saved.profile,...Object.fromEntries(Object.keys(saved.configured).map(key=>[key+'_key','']))});
  }

  async function saveConnection(){
    const fields=form.getFieldsValue(true);
    const changes=Object.fromEntries(Object.entries(fields).filter(([key,value])=>
      key.endsWith('_key')?Boolean(value):value!==settings.profile[key]));
    if(tab==='video'&&!family&&makeDefault)changes.video_family=video.value;
    if(tab==='video'&&concurrencyDraft!==null){
      changes.video_concurrency_edit={family:video.value,limit:concurrencyDraft};
    }
    for(const service of Object.keys(settings.configured)){
      if(changes[service+'_key'])changes[service+'_base']=fields[service+'_base'];
    }
    const saved=Object.keys(changes).length?await request('/api/production/services','PATCH',changes):settings;
    applySettings(saved);
    return saved;
  }

  async function save(){
    setBusy(true);setNotice(null);
    try{
      await saveConnection();
      setNotice({type:'success',message:'制作模型配置已保存'});
      if(onMediaSaved)await onMediaSaved();
    }catch(e){setNotice({type:'error',message:e.message});}
    finally{setBusy(false);}
  }
  function presetSaved(result){
    setPresets(result.profiles);setPresetId(result.id);setPresetEditor(null);
    setPresetError('');setPresetNotice('模型配置已保存到列表');
  }
  async function applyPreset(){
    setBusy(true);setPresetError('');setPresetNotice('');
    try{
      applySettings(await request('/api/production/media-presets/'+selectedPreset.id+'/activate','POST',{}));
      if(tab==='video'&&!family)setEditingFamily(selectedPreset.settings.video_family);
      setPresetNotice('已应用「'+selectedPreset.name+'」');
    }catch(e){setPresetError(e.message);}
    finally{setBusy(false);}
  }
  function changeTab(key){
    setTab(key);setNotice(null);setPresetId(null);setPresetNotice('');
    if(key!=='vision')setMediaOpened(true);
  }
  const field=(key,label,hint)=> <Form.Item name={key} label={label}><Input placeholder={hint} autoComplete="off"/></Form.Item>;
  const secret=(key,label)=> <Form.Item key={key+'_key'} name={key+'_key'} label={label}><Input.Password autoComplete="new-password"
    placeholder={settings?.configured[key]?'已保存，留空保留':'输入此接口的密钥'}/></Form.Item>;
  const ark=<fieldset className="provider-fields"><legend>Seedream 图片接口</legend>
    {field('ark_base','方舟 API 地址','https://ark.cn-beijing.volces.com/api/v3')}{secret('ark','方舟 API 密钥')}
  </fieldset>;
  const media={
    image:<><p className="model-hint">为角色、服装、场景和道具生成定稿。两种模型的连接可分别保存，每次制作使用其中一种。</p>
      <Form.Item name="image_provider" label="定稿模型"><Select options={[
        {value:'seedream',label:'Seedream'},{value:'gpt-image',label:'GPT Image'}]}/></Form.Item>
      {provider==='gpt-image'?<>{field('openai_base','图片编辑接口地址','https://api.openai.com/v1')}
        {field('gpt_image_model','GPT Image 模型 ID','填写账户已开通的模型 ID')}{secret('openai','图片接口密钥')}</>:
        <>{field('seedream_model','Seedream 模型或接入点 ID','填写方舟账户已开通的模型 ID 或 ep-…')}{tab==='image'&&ark}</>}</>,
    video:video&&<>
      {family?<p>当前项目使用 <strong>{video.label}</strong>。切换模型请前往「分集交付」。</p>:
        <Form.Item label="视频模型" extra={video.value===settings.profile.video_family?'新项目默认使用此模型。':
          <Checkbox checked={makeDefault} onChange={e=>{setMakeDefault(e.target.checked);setNotice(null);}}>保存时设为新项目默认模型</Checkbox>}>
          <Select aria-label="视频模型" value={video.value} options={models.map(m=>({value:m.value,
            label:m.label+(m.value===settings.profile.video_family?'（新项目默认）':'')}))}
            onChange={value=>{setEditingFamily(value);setMakeDefault(false);setConcurrencyDraft(null);setNotice(null);setPresetId(null);}}/></Form.Item>}
      <Form.Item name={video.field} key={video.field} label="模型 ID" extra={'可选官方 ID 或填写中转站别名。当前分镜按每段 '+video.limits[0]+'–'+video.limits[1]+' 秒、最多 '+video.limits[2]+' 张参考图编排。'}>
        <AutoComplete options={video.suggestions.map(value=>({value}))} placeholder="选择或输入模型 ID"/></Form.Item>
      {routes[connection]&&<Form.Item name={connection+'_protocol'} key={connection+'_protocol'} label="接口协议">
        <Select options={[{value:connection,label:routes[connection].label},{value:'ark',label:'方舟兼容（中转）'}]}/></Form.Item>}
      <Form.Item name={connection+'_base'} key={connection+'_base'} label="视频接口 Base URL"
        extra={connection==='video'?'各 Seedance 变体共用此视频连接。留空沿用已有方舟连接；使用中转站时填写其完整基地址和密钥。':'填写服务商或中转站提供的基地址，包含版本路径。'}>
        <Input autoComplete="off" placeholder={protocol==='ark'?'https://服务商地址/api/v3':'https://服务商地址'+routes[connection]?.suffix}/></Form.Item>
      {secret(connection,'视频接口密钥')}
      <Form.Item label="视频生成并发数" extra="同一接口地址和模型 ID 在不同剧之间共享这个上限，超出的任务自动排队。">
        <InputNumber aria-label="视频生成并发数" value={concurrencyDraft??savedConcurrency} min={1}
          max={concurrency?.max} precision={0} onChange={setConcurrencyDraft}/>
      </Form.Item>
      <p className="model-hint">创建任务地址　{(videoBase||((connection==='video')?settings.profile.ark_base:''))?.replace(/\/+$/,'')||'Base URL'}{taskPath}</p>
      {usesSeedanceAssets&&<p className="model-hint">Seedance 会使用 COS 准备参考图。<Button type="link" onClick={()=>changeTab('cos')}>配置对象存储</Button></p>}
    </>,
    speech:<><p className="model-hint">含音轨的分集优先读取内嵌文本字幕。缺少字幕时，用转写模型提取带时间戳的原文。</p>
      {field('speech_base','转写接口地址','OpenAI 兼容基地址，或千问多模态接口完整地址')}
      {field('speech_model','转写模型','例如 qwen-audio-3.1-asr-flash 或 whisper-1')}{secret('speech','转写密钥')}</>,
    cos:<><p className="model-hint">较大的原片视频使用腾讯云 COS 的限时 HTTPS 地址。Seedance 中转也用同一个桶准备参考图。</p>
      {field('cos_base','COS 存储桶域名','https://存储桶名称-APPID.cos.地域.myqcloud.com')}
      {field('cos_secret_id','COS SecretId','输入存储桶访问密钥的 SecretId')}
      {secret('cos','COS SecretKey')}</>,
  };
  return <>
    {!embedded&&<header className="masthead"><span>Video Studio</span><a href="/#/">返回短剧项目</a></header>}
    <div className={embedded?'embedded-settings':'standalone-settings'}>
      {!embedded&&<div className="heading"><h1>模型配置</h1></div>}
      <Form component={false} form={form} layout="vertical" requiredMark={false}
        onValuesChange={()=>setNotice(null)}>
        <Tabs activeKey={tab} tabBarGutter={20} onChange={changeTab}
          items={sections.map(item=>({...item,children:item.key==='vision'?
            <VisionSettings request={request} afterSave={afterSave}/>:<div className="media-settings">
              {error&&<Alert type="error" showIcon title={error}/>}
              {settings?<>{tab===item.key&&pricedTab&&<>
                <fieldset className="provider-fields"><legend>已保存的模型配置</legend>
                  <Form.Item label="配置列表"><Select aria-label="已保存的模型配置" allowClear value={selectedPreset?.id}
                    disabled={busy} placeholder="选择配置以查看单价或应用" options={availablePresets.map(preset=>({
                      label:preset.name+' · '+preset.cost_model.model,value:preset.id}))}
                    onChange={id=>{setPresetId(id);setPresetError('');setPresetNotice('');}}/></Form.Item>
                  <Space wrap>
                    <Button type="primary" disabled={busy} onClick={()=>setPresetEditor({mode:'new'})}>新增配置</Button>
                    <Button disabled={busy||!currentPriceModel||!sameConnection} onClick={()=>setPresetEditor({mode:'capture'})}>保存当前连接</Button>
                    {selectedPreset&&<>
                      <Button disabled={busy} onClick={()=>setPresetEditor({mode:'edit',preset:selectedPreset})}>编辑所选配置</Button>
                      <Button loading={busy} onClick={applyPreset}>应用所选配置</Button>
                    </>}
                  </Space>
                  {presetError&&<Alert type="error" showIcon title={presetError}/>}
                  {presetNotice&&<Alert type="success" showIcon title={presetNotice}/>}
                </fieldset>
              </>}{media[item.key]}
              {tab===item.key&&pricedTab&&(priceModel?<ModelPriceEditor key={priceModel.key} request={request} model={priceModel}
                heading={selectedPreset?'所选配置的计费单价':'计费单价'}/>:
                <fieldset className="provider-fields"><legend>计费单价</legend><p className="model-hint">保存接口地址和模型 ID 后可设置单价。</p></fieldset>)}
              <Button type="primary" loading={busy} onClick={save}>
                {continueMedia?'保存并继续制作':'保存配置'}</Button>
                {tab===item.key&&notice&&<Alert type={notice.type} showIcon title={notice.message}/>}</>:!error&&<Spin/>}
            </div>}))}/>
      </Form>
      {presetEditor&&<MediaPresetDialog request={request} kind={tab} editor={presetEditor} provider={provider}
        models={family?models.filter(model=>model.value===family):models} videoFamily={video?.value} current={currentPriceModel}
        onSaved={presetSaved} onClose={()=>setPresetEditor(null)}/>}
    </div>
  </>;
}
