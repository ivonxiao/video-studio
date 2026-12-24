import React,{useEffect,useState} from 'react';
import {Alert,AutoComplete,Button,Form,Input,Select,Spin} from 'antd';
import ModelConfigDialog from './model-config-dialog.jsx';
import {MediaPriceDraft,emptyPriceRates,hasPriceRates,priceDraft,serializePrice} from './media-pricing.jsx';

const kindLabels={image:'图片',video:'视频',speech:'ASR'};
const imageProtocols=[{value:'seedream',label:'方舟兼容图片接口'},{value:'gpt-image',label:'OpenAI 兼容图片接口'}];
const videoProtocols={wan:'百炼 Wan',minimax:'MiniMax','h3-comfyui':'自部署 H3（ComfyUI）',ark:'方舟兼容',openrouter:'OpenRouter 兼容视频'};
const required=message=>[{required:true,whitespace:true,message}];

export default function MediaPresetDialog({request,kind,preset,models,videoFamily,provider,onSaved,onClose}){
  const [form]=Form.useForm();
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const [priceError,setPriceError]=useState('');
  const [priceEdited,setPriceEdited]=useState(false);
  const [clearPending,setClearPending]=useState(false);
  const [retry,setRetry]=useState(0);
  const savedModel=preset?.cost_model;
  const [price,setPrice]=useState(savedModel?undefined:null);
  const settings=preset?.settings;
  const initialFamily=settings?.video_family||videoFamily;
  const draft=Form.useWatch(values=>({family:values.family,image_provider:values.image_provider,
    model:values.model,base_url:values.base_url,video_protocol:values.video_protocol}),form);
  const video=models.find(model=>model.value===(draft?.family||initialFamily));
  const route=video?.connection;
  const initialProvider=settings?.image_provider||provider||'seedream';
  const initialBase=settings?.speech_base||savedModel?.endpoint;
  const protocolField=route==='video'?'seedance_protocol':route+'_protocol';
  const initialProtocol=settings?.[protocolField]||(route==='video'?
    (/\/v1\/videos\/?$/.test(initialBase||'')?'openrouter':'ark'):route);
  const initial={name:preset?.name,family:initialFamily,image_provider:initialProvider,
    video_protocol:initialProtocol,
    base_url:initialBase,model:savedModel?.model};
  const defaultMode=kind==='image'?(draft?.image_provider||initialProvider)==='gpt-image'?'image_tokens':'image':
    kind==='video'?video?.value.startsWith('seedance-')?'tokens':'second':
    /^gpt-4o-(mini-)?transcribe/.test((draft?.model||initial.model||'').toLowerCase())?'io_tokens':'second';
  const sameModel=preset&&(!draft||draft.model?.trim()===initial.model&&
    draft.base_url?.trim().replace(/\/+$/,'')===initial.base_url&&
    (kind!=='video'||draft.family===initialFamily)&&(kind!=='image'||draft.image_provider===initialProvider));
  const protocols=route==='video'?['ark','openrouter']:route?[route,'ark','openrouter',...(route==='minimax'?['h3-comfyui']:[])]:[];
  const title=(preset?'编辑':'新增')+kindLabels[kind]+'配置';

  useEffect(()=>{
    if(!savedModel)return;
    let active=true;
    setPriceError('');
    request('/api/costs/pricing').then(rows=>{
      if(active)setPrice(rows.find(row=>row.key===savedModel.key)?.price??null);
    }).catch(e=>{if(active)setPriceError(e.message);});
    return ()=>{active=false;};
  },[request,savedModel,retry]);

  useEffect(()=>{
    if(!priceEdited)form.setFieldsValue(priceDraft(sameModel?price:null,defaultMode));
  },[form,priceEdited,defaultMode,sameModel,price]);

  function change(values){
    const fields=Object.keys(values);
    if(fields.some(key=>key==='mode'||key==='currency'||Object.hasOwn(emptyPriceRates,key)))setPriceEdited(true);
    if(fields.some(key=>['family','image_provider','model','base_url'].includes(key)))setClearPending(false);
  }

  async function save(values){
    setBusy(true);setError('');
    try{
      const edit={kind,name:values.name,family:kind==='video'?values.family:null,id:preset?.id,
        connection:{model:values.model,base_url:values.base_url,api_key:values.api_key,
          image_provider:kind==='image'?values.image_provider:undefined,
          video_protocol:kind==='video'?values.video_protocol:undefined}};
      if(clearPending&&sameModel){
        edit.clear_price=true;
        edit.expected_model_key=savedModel.key;
      }else if(priceEdited&&hasPriceRates(values,kind))edit.price=serializePrice(values,kind);
      onSaved(await request('/api/production/media-presets','PUT',edit));
    }catch(e){setError(e.message);}
    finally{setBusy(false);}
  }

  return <ModelConfigDialog title={title} form={form} initialValues={initial} onSave={save} onChange={change} onClose={onClose}
    busy={busy?'save':null} error={error} loading={price===undefined}>
    <fieldset className="provider-fields"><legend>模型连接</legend>
      <Form.Item name="name" label="配置名称" rules={required('请输入配置名称')}><Input maxLength={60}/></Form.Item>
      {kind==='image'&&<Form.Item name="image_provider" label="接口协议" rules={[{required:true}]}>
        <Select options={imageProtocols}/></Form.Item>}
      {kind==='video'&&<>
        <Form.Item name="family" label="视频模型系列" rules={[{required:true}]}>
          <Select options={models} onChange={value=>{
            const connection=models.find(model=>model.value===value)?.connection;
            if(form.getFieldValue('video_protocol')!=='openrouter'){
              form.setFieldValue('video_protocol',connection==='video'?'ark':connection);
            }
          }}/></Form.Item>
        <Form.Item name="video_protocol" label="接口协议" rules={[{required:true}]}>
          <Select options={protocols.map(value=>({value,label:videoProtocols[value]}))}/></Form.Item>
      </>}
      <Form.Item name="base_url" label="接口 Base URL" rules={required('请输入接口地址')}>
        <Input autoComplete="off" placeholder={kind==='speech'?'OpenAI 兼容基地址，或千问多模态接口完整地址':
          '填写服务商或中转站的完整基地址'}/></Form.Item>
      <Form.Item name="model" label="模型 ID" rules={required('请输入模型 ID')}
        extra={kind==='video'&&video?'每段 '+video.limits[0]+'–'+video.limits[1]+' 秒，最多 '+video.limits[2]+' 张参考图。':undefined}>
        {kind==='video'?<AutoComplete options={video?.suggestions.map(value=>({value}))}
          placeholder="选择或输入渠道提供的模型 ID"/>:<Input placeholder="输入渠道提供的模型 ID" maxLength={160}/>}
      </Form.Item>
      <Form.Item name="api_key" label="API 密钥" rules={preset?.configured?[]:required('请输入 API 密钥')} extra={form.getFieldValue('video_protocol')==='h3-comfyui'?'通过 SSH 隧道直连时可填 tunnel。':undefined}>
        <Input.Password autoComplete="new-password" placeholder={preset?.configured?'同一接口留空可沿用已保存的密钥':undefined}/>
      </Form.Item>
    </fieldset>
    <fieldset className="provider-fields"><legend>计费单价（选填）</legend>
      {priceError?<Alert type="error" showIcon title={priceError} action={<Button onClick={()=>setRetry(n=>n+1)}>重试</Button>}/>:
        price===undefined?<Spin/>:<MediaPriceDraft model={{kind,default_mode:defaultMode}} optional
          canClear={!!price&&sameModel} clearPending={clearPending&&sameModel} onClear={setClearPending} saveLabel="保存配置"/>}
    </fieldset>
  </ModelConfigDialog>;
}
