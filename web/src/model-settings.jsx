import React,{useEffect,useState} from 'react';
import VisionSettings from './vision-settings.jsx';
import MediaPresetDialog from './media-preset-dialog.jsx';
import VideoGenerationSettings from './video-generation-settings.jsx';
import {Alert,Button,Form,Input,Popconfirm,Select,Space,Spin,Tabs,Tag} from 'antd';
import {PlusOutlined} from '@ant-design/icons';
import {appPath} from './app-path.js';

const sections=[
  {key:'vision',label:'文本与视觉'}, {key:'image',label:'图片定稿'},
  {key:'video',label:'音画生成'}, {key:'speech',label:'原片转写（ASR）'}, {key:'storage',label:'对象存储'},
];
const storageFields=['storage_base','storage_bucket','storage_region','storage_access_key_id'];

export default function ModelSettings({request,embedded=false,afterSave,initialTab,projectVideo,continueMedia=false,onMediaSaved}) {
  const [form]=Form.useForm();
  const [settings,setSettings]=useState(null);
  const [busy,setBusy]=useState(null);
  const [notice,setNotice]=useState(null);
  const [error,setError]=useState('');
  const requestedTab=initialTab||(!embedded && new URLSearchParams(window.location.search).get('tab'))||'vision';
  const initial={cos:'storage',generation:'video'}[requestedTab]||requestedTab;
  const [tab,setTab]=useState(sections.some(item=>item.key===initial)?initial:'vision');
  const [mediaOpened,setMediaOpened]=useState(tab!=='vision');
  const [presets,setPresets]=useState([]);
  const [presetId,setPresetId]=useState(null);
  const [presetEditor,setPresetEditor]=useState(null);
  const [presetNotice,setPresetNotice]=useState('');
  const [presetError,setPresetError]=useState('');
  const models=settings?.video_models||[];
  const provider=settings?.profile.image_provider;
  const videoFamily=projectVideo?.family||settings?.profile.video_family;
  const projectVideoTab=tab==='video'&&projectVideo;
  const globalVideoTab=tab==='video'&&!projectVideo;
  const chooseProjectModel=projectVideoTab?.canChange;
  const limitToProjectFamily=projectVideoTab&&(!chooseProjectModel||projectVideo.recover);
  const availablePresets=presets.filter(preset=>preset.kind===tab&&
    (!limitToProjectFamily||preset.settings.video_family===videoFamily));
  const videoChoices=chooseProjectModel?projectVideo.choices.filter(model=>
    availablePresets.some(preset=>preset.id===model.preset_id)):[];
  const selection=presetId??(chooseProjectModel?projectVideo.current??undefined:undefined);
  const selectedVideo=videoChoices.find(model=>model.value===selection);
  const selectedPreset=availablePresets.find(preset=>preset.id===(selectedVideo?.preset_id??selection));
  const presetOptions=chooseProjectModel?videoChoices.map(model=>({
    value:model.value,label:`${model.label} · ${model.limits[0]}–${model.limits[1]} 秒`,
  })):availablePresets.map(preset=>({label:preset.name+' · '+preset.cost_model.model,value:preset.id}));
  const appliedPresets=availablePresets.filter(preset=>settings?.applied_preset_ids?.includes(preset.id));
  const defaultVideo=globalVideoTab?appliedPresets[0]:null;
  useEffect(()=>{
    if(!embedded)document.title='模型配置 · Video Studio';
  },[embedded]);
  useEffect(()=>{
    if(!mediaOpened)return;
    let active=true;
    request('/api/production/services').then(data=>{
      if(active)applyStorageSettings(data);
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

  function applyStorageSettings(saved){
    setSettings(saved);
    form.setFieldsValue({...Object.fromEntries(storageFields.map(key=>[key,saved.profile[key]])),storage_key:''});
  }

  async function saveStorage(){
    setBusy('storage');setNotice(null);
    try{
      const fields=form.getFieldsValue(true);
      const changes=Object.fromEntries(storageFields.filter(key=>fields[key]!==settings.profile[key]).map(key=>[key,fields[key]]));
      if(fields.storage_key)Object.assign(changes,{storage_key:fields.storage_key,storage_base:fields.storage_base});
      if(Object.keys(changes).length)applyStorageSettings(await request('/api/production/services','PATCH',changes));
      setNotice({type:'success',message:'对象存储配置已保存'});
      if(onMediaSaved)await onMediaSaved();
    }catch(e){setNotice({type:'error',message:e.message});}
    finally{setBusy(null);}
  }
  function presetSaved(result){
    setPresets(result.profiles);setPresetId(result.id);setPresetEditor(null);
    setSettings(current=>({...current,applied_preset_ids:result.applied_preset_ids}));
    setPresetError('');setPresetNotice('模型配置已保存');
    if(chooseProjectModel)void projectVideo.refresh();
  }
  async function deletePreset(){
    setBusy('delete');setPresetError('');setPresetNotice('');
    try{
      const result=await request('/api/production/media-presets/'+selectedPreset.id,'DELETE');
      setPresets(result.profiles);setPresetId(null);
      setSettings(current=>({...current,applied_preset_ids:result.applied_preset_ids}));
      setPresetNotice('已删除「'+selectedPreset.name+'」');
      if(chooseProjectModel)void projectVideo.refresh();
    }catch(e){setPresetError(e.message);}
    finally{setBusy(null);}
  }
  async function applyPreset(){
    setBusy('preset');setPresetError('');setPresetNotice('');
    try{
      if(chooseProjectModel){
        await projectVideo.apply(selectedVideo);
        if(projectVideo.recover&&onMediaSaved)await onMediaSaved();
        setPresetNotice('已切换本版本的视频模型');
        return;
      }
      setSettings(await request('/api/production/media-presets/'+selectedPreset.id+'/activate','POST',{}));
      if(continueMedia&&onMediaSaved)await onMediaSaved();
      setPresetNotice(globalVideoTab?'已设为全局默认「'+selectedPreset.name+'」':'已应用「'+selectedPreset.name+'」');
    }catch(e){setPresetError(e.message);}
    finally{setBusy(null);}
  }
  function changeTab(key){
    setTab(key);setNotice(null);setPresetId(null);setPresetNotice('');setPresetError('');
    if(key!=='vision')setMediaOpened(true);
  }
  const field=(key,label,hint)=> <Form.Item name={key} label={label}><Input placeholder={hint} autoComplete="off"/></Form.Item>;
  const media={
    storage:<><p className="model-hint">通过 S3 兼容接口上传媒体文件并签发限时 HTTPS 访问链接。</p>
      {field('storage_base','S3 Endpoint','https://s3.example.com')}
      {field('storage_bucket','存储桶名称','填写服务商提供的桶名')}
      {field('storage_region','区域（选填）','留空按 Endpoint 判断，默认 us-east-1')}
      {field('storage_access_key_id','Access Key ID','填写存储访问密钥 ID')}
      <Form.Item name="storage_key" label="Secret Access Key"><Input.Password autoComplete="new-password"
        placeholder={settings?.configured.storage?'已保存，留空保留':'输入此接口的密钥'}/></Form.Item>
      <Button type="primary" loading={busy==='storage'} disabled={!!busy} onClick={saveStorage}>
        {continueMedia?'保存并继续制作':'保存配置'}</Button></>,
  };
  return <>
    {!embedded&&<header className="masthead"><span>Video Studio</span><a href={appPath('/#/')}>返回短剧项目</a></header>}
    <div className={embedded?'embedded-settings':'standalone-settings'}>
      {!embedded&&<div className="heading"><h1>模型配置</h1></div>}
      <Form component={false} form={form} layout="vertical" requiredMark={false}
        onValuesChange={()=>setNotice(null)}>
        <Tabs activeKey={tab} tabBarGutter={20} onChange={changeTab}
          items={sections.map(item=>({...item,disabled:!!busy,children:item.key==='vision'?
            <VisionSettings request={request} afterSave={afterSave}/>:<div className="media-settings">
              {error&&<Alert type="error" showIcon title={error}/>}
              {settings?<>{tab===item.key&&item.key!=='storage'&&<>
                <fieldset className="provider-fields"><legend>{projectVideoTab?'本版本的视频模型':'已保存的模型配置'}</legend>
                  <p className="model-hint" role="status">{projectVideoTab?<>当前使用{' '}
                    {projectVideo.label?<Tag color="green">{projectVideo.label}</Tag>:'待配置'}</>:globalVideoTab?<>全局默认视频配置{' '}
                    {defaultVideo?<Tag color="green">{defaultVideo.name} · {defaultVideo.cost_model.model}</Tag>:'待配置'}</>:<>当前已应用配置{' '}
                    {appliedPresets.length?appliedPresets.map(preset=><Tag key={preset.id} color="green">{preset.name}</Tag>):'暂无匹配'}</>}
                  </p>
                  {globalVideoTab&&<p className="model-hint">新制作版本会使用这套默认配置。</p>}
                  <Form.Item label="配置列表"><Select aria-label={chooseProjectModel?'本版本视频模型':'已保存的模型配置'}
                    allowClear={!chooseProjectModel} value={selection} disabled={!!busy}
                    placeholder={chooseProjectModel?'选择本版本要使用的配置':globalVideoTab?'选择要编辑或设为默认的配置':'选择要编辑或应用的配置'} options={presetOptions}
                    onOpenChange={open=>{if(open&&chooseProjectModel)void projectVideo.refresh();}}
                    onChange={id=>{setPresetId(id);setPresetError('');setPresetNotice('');}}/></Form.Item>
                  <Space wrap>
                    <Button type="primary" icon={<PlusOutlined/>} disabled={!!busy} onClick={()=>setPresetEditor({})}>新增配置</Button>
                    {selectedPreset&&<>
                      <Button disabled={!!busy} onClick={()=>setPresetEditor({preset:selectedPreset})}>编辑所选配置</Button>
                      <Popconfirm title={'删除「'+selectedPreset.name+'」？'} okText="删除" cancelText="取消"
                        okButtonProps={{danger:true}} disabled={!!busy&&busy!=='delete'} onConfirm={deletePreset}>
                        <Button danger loading={busy==='delete'} disabled={!!busy&&busy!=='delete'}>删除所选配置</Button>
                      </Popconfirm>
                    </>}
                    {chooseProjectModel?<Button loading={busy==='preset'} disabled={!!busy||!selectedVideo||
                      (!projectVideo.recover&&selection===projectVideo.current)}
                      onClick={applyPreset}>{projectVideo.recover?'应用并继续制作':'应用到本版本'}</Button>:
                      selectedPreset&&!projectVideoTab&&<Button loading={busy==='preset'} disabled={!!busy||selectedPreset.id===defaultVideo?.id}
                        onClick={applyPreset}>{globalVideoTab?'设为全局默认':continueMedia?'应用并继续制作':'应用所选配置'}</Button>}
                  </Space>
                  {selectedVideo&&selectedVideo.family!==projectVideo.family&&<p className="model-hint">
                    首次切换到该模型系列时会按它的限制重新编排。切回已使用的系列时会恢复原分段和生成版本。</p>}
                  {projectVideoTab&&!chooseProjectModel&&<p className="model-hint">本版本当前阶段已锁定视频模型。</p>}
                  {presetError&&<Alert type="error" showIcon title={presetError}/>}
                  {presetNotice&&<Alert type="success" showIcon title={presetNotice}/>}
                </fieldset>
              </>}{media[item.key]}
                {tab===item.key&&notice&&<Alert type={notice.type} showIcon title={notice.message}/>}</>:!error&&<Spin/>}
              {tab==='video'&&item.key==='video'&&<VideoGenerationSettings request={request}/>}
            </div>}))}/>
      </Form>
      {presetEditor&&<MediaPresetDialog request={request} kind={tab} preset={presetEditor.preset} provider={provider}
        models={limitToProjectFamily?models.filter(model=>model.value===videoFamily):models} videoFamily={videoFamily}
        onSaved={presetSaved} onClose={()=>setPresetEditor(null)}/>}
    </div>
  </>;
}
