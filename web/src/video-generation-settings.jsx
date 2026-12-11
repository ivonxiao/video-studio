import React,{useEffect,useState} from 'react';
import {Alert,Button,Form,InputNumber,Spin} from 'antd';

const path='/api/production/video-generation-settings';

export default function VideoGenerationSettings({request}){
  const [form]=Form.useForm();
  const [settings,setSettings]=useState(null);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const [saved,setSaved]=useState(false);
  const [reload,setReload]=useState(0);

  useEffect(()=>{
    let active=true;
    setError('');
    request(path).then(data=>{
      if(active){setSettings(data);form.setFieldValue('limit',data.limit);}
    }).catch(e=>{if(active)setError(e.message);});
    return ()=>{active=false;};
  },[request,form,reload]);

  useEffect(()=>{
    if(!saved)return;
    const timer=setTimeout(()=>setSaved(false),10000);
    return ()=>clearTimeout(timer);
  },[saved]);

  async function save(values){
    setBusy(true);setSaved(false);setError('');
    try{
      const data=await request(path,'PUT',values);
      setSettings(data);form.setFieldValue('limit',data.limit);setSaved(true);
    }catch(e){setError(e.message);}
    finally{setBusy(false);}
  }

  return <fieldset className="provider-fields"><legend>生成设置</legend>
    {error&&<Alert type="error" showIcon title={error} action={!settings&&<Button onClick={()=>setReload(n=>n+1)}>重试</Button>}/>}
    {!settings&&!error&&<Spin/>}
    <Form form={form} layout="vertical" requiredMark={false} disabled={busy} onFinish={save} onValuesChange={()=>setSaved(false)}>
      {settings&&<>
        <Form.Item name="limit" label="视频生成并发数" rules={[{required:true,message:'请输入并发数'}]}
          extra="所有短剧和视频模型共用此上限。超过上限的任务会排队。">
          <InputNumber min={1} max={settings.max} precision={0}/>
        </Form.Item>
        <Button type="primary" htmlType="submit" loading={busy}>保存并发设置</Button>
        {saved&&<Alert type="success" showIcon title="视频生成并发数已保存"/>}
      </>}
    </Form>
  </fieldset>;
}
