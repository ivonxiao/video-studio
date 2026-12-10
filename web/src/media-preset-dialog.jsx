import React,{useState} from 'react';
import {Alert,AutoComplete,Form,Input,Modal,Select} from 'antd';

const kindLabels={image:'图片',video:'视频',speech:'ASR'};
const imageProviders=[{value:'seedream',label:'Seedream'},{value:'gpt-image',label:'GPT Image'}];
const videoProtocols={wan:'百炼 Wan',minimax:'MiniMax',ark:'方舟兼容'};
const required=message=>[{required:true,whitespace:true,message}];

export default function MediaPresetDialog({request,kind,editor,models,videoFamily,provider,current,onSaved,onClose}){
  const [form]=Form.useForm();
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const preset=editor.preset;
  const capture=editor.mode==='capture';
  const settings=preset?.settings;
  const initialFamily=settings?.video_family||videoFamily;
  const watchedFamily=Form.useWatch('family',form);
  const video=models.find(model=>model.value===(watchedFamily||initialFamily));
  const route=video?.connection;
  const initial={name:preset?.name,family:initialFamily,image_provider:settings?.image_provider||provider||'seedream',
    video_protocol:settings?.[route+'_protocol']||(route==='video'?'ark':route),
    base_url:preset?.cost_model.endpoint,model:preset?.cost_model.model};
  const protocols=route==='video'?['ark']:route?[route,'ark']:[];
  const title=(capture?'保存当前':preset?'编辑':'新增')+kindLabels[kind]+'配置';

  async function save(values){
    setBusy(true);setError('');
    try{
      const edit={kind,name:values.name,family:kind==='video'?(capture?videoFamily:values.family):null,id:preset?.id};
      if(capture){
        edit.expected_model_key=current.key;
      }else{
        edit.connection={model:values.model,base_url:values.base_url,api_key:values.api_key,
          image_provider:kind==='image'?values.image_provider:undefined,
          video_protocol:kind==='video'?values.video_protocol:undefined};
      }
      onSaved(await request('/api/production/media-presets','PUT',edit));
    }catch(e){setError(e.message);}
    finally{setBusy(false);}
  }

  return <Modal open title={title} confirmLoading={busy} okText="保存到配置列表" cancelText="取消"
    closable={!busy} mask={{closable:!busy}} keyboard={!busy} cancelButtonProps={{disabled:busy}}
    onCancel={onClose} onOk={()=>form.submit()}>
    <p className="model-hint">{capture?current.model+' · '+current.endpoint:'保存后可在配置列表中设置单价或应用。'}</p>
    <Form form={form} layout="vertical" initialValues={initial} disabled={busy} onFinish={save} requiredMark={false}>
      <Form.Item name="name" label="配置名称" rules={required('请输入配置名称')}><Input maxLength={60}/></Form.Item>
      {!capture&&<>
        {kind==='image'&&<Form.Item name="image_provider" label="接口类型" rules={[{required:true}]}>
          <Select options={imageProviders}/></Form.Item>}
        {kind==='video'&&<>
          <Form.Item name="family" label="视频模型系列" rules={[{required:true}]}>
            <Select options={models} onChange={value=>{
              const connection=models.find(model=>model.value===value)?.connection;
              form.setFieldValue('video_protocol',connection==='video'?'ark':connection);
            }}/></Form.Item>
          <Form.Item name="video_protocol" label="接口协议" rules={[{required:true}]}>
            <Select options={protocols.map(value=>({value,label:videoProtocols[value]}))}/></Form.Item>
        </>}
        <Form.Item name="base_url" label="接口 Base URL" rules={required('请输入接口地址')}>
          <Input autoComplete="off" placeholder="填写服务商或中转站的完整基地址"/></Form.Item>
        <Form.Item name="model" label="模型 ID" rules={required('请输入模型 ID')}>
          {kind==='video'?<AutoComplete options={video?.suggestions.map(value=>({value}))}
            placeholder="选择或输入渠道提供的模型 ID"/>:<Input placeholder="输入渠道提供的模型 ID" maxLength={160}/>}
        </Form.Item>
        <Form.Item name="api_key" label="API 密钥" rules={preset?.configured?[]:required('请输入 API 密钥')}>
          <Input.Password autoComplete="new-password" placeholder={preset?.configured?'同一接口留空可沿用已保存的密钥':undefined}/>
        </Form.Item>
      </>}
      {error&&<Alert type="error" showIcon title={error}/>}
    </Form>
  </Modal>;
}
