import React, {useEffect, useRef, useState} from 'react';
import {
  Alert, Button, Collapse, Empty, Form, Input, InputNumber, Modal, Progress, Segmented, Select,
  Skeleton, Space, Steps, Table, Tag, Upload, message,
} from 'antd';
import {
  ArrowLeftOutlined, DeleteOutlined, DownloadOutlined, EditOutlined, FileTextOutlined, PauseOutlined,
  PlayCircleOutlined, PlusOutlined, UploadOutlined,
} from '@ant-design/icons';
import {appPath} from './app-path.js';
import {useRecentResult} from './result-notice.js';
import {referencePreview} from './script-references.js';
import ShotVideo from './script-shot-video.jsx';
import {videoChoices} from './script-models.js';
import {progressFor, videoStatus} from './script-progress.js';
import ScriptEpisodePreview from './script-episode-preview.jsx';
import {approvalSummary, assetScope, firstTrial} from './script-asset-scope.js';
import {ASSET, AssetGallery} from './script-assets.jsx';
import './script-drama.css';

const API = '/api/script-dramas';
const HOME = '#/script-dramas';
const ACTIVE = ['queued', 'running'];
const STATE = {queued:'排队中', running:'制作中', review:'待核对', stopped:'已暂停', failed:'需处理',
  cancelled:'已取消', complete:'成片已完成'};
const VOICE = {onscreen:'现场对白', voiceover:'VO 旁白', offscreen:'OS 画外对白'};
const SCRIPT_LIMIT = 500_000;
const SCRIPT_LIMIT_LABEL = SCRIPT_LIMIT.toLocaleString('zh-CN');
const scriptLength = value => Array.from(value).length;
const MAX_UPLOAD = 5 * 1024 * 1024;

function ProjectList({request}) {
  const [projects, setProjects] = useState(null);
  const [error, setError] = useState(null);
  const [target,setTarget] = useState(null);
  const [deleting,setDeleting] = useState(false);
  const [deleteError,setDeleteError] = useState(null);
  const [notice,noticeContext] = message.useMessage();
  useEffect(() => {
    let active = true;
    request(API).then(data => {if (active) setProjects(data);}).catch(failure => {
      if (active) setError(failure.message);
    });
    return () => {active = false;};
  }, [request]);
  async function remove() {
    if (deleting || !target) return;
    setDeleting(true);
    setDeleteError(null);
    try {
      await request(API+'/'+target.id, 'DELETE');
      setProjects(current=>current.filter(item=>item.id!==target.id));
      setTarget(null);
      notice.success({content:'已删除《'+target.title+'》',duration:10});
    } catch (failure) {
      setDeleteError(failure.message);
    } finally {
      setDeleting(false);
    }
  }
  return <>
    {noticeContext}
    <div className="studio-heading">
      <div><h1>剧本生剧</h1><p>导入完整剧本，核对分镜，生成分集和整剧成片。</p></div>
      <Button type="primary" href={HOME+'/new'} icon={<PlusOutlined/>}>导入剧本</Button>
    </div>
    {error ? <Alert type="error" showIcon title={error}/> : !projects ? <Skeleton active/> : projects.length
      ? <section className="drama-section">
        <Table rowKey="id" dataSource={projects} pagination={{pageSize:10, hideOnSinglePage:true}} scroll={{x:520}}
          columns={[
            {title:'剧名', dataIndex:'title', render:(title,row)=><a className="library-title" href={HOME+'/'+row.id}>{title}</a>},
            {title:'分集', dataIndex:'episode_count', render:value=>value+' 集'},
            {title:'制作状态', dataIndex:'state', render:state=><Tag color={state === 'failed' ? 'error' : state === 'complete' ? 'success' : 'default'}>{STATE[state]}</Tag>},
            {title:'操作', width:105, render:(_,row)=><Button type="link" danger icon={<DeleteOutlined/>}
              disabled={ACTIVE.includes(row.state)} title={ACTIVE.includes(row.state)?'请先暂停制作再删除':undefined}
              aria-label={'删除剧本《'+row.title+'》'} onClick={()=>{setTarget(row);setDeleteError(null);}}>删除</Button>},
          ]}/>
      </section> : <div className="studio-empty"><Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有剧本项目"/></div>}
    <Modal open={Boolean(target)} title={target?'删除《'+target.title+'》？':undefined}
      okText="删除剧本" cancelText="取消" confirmLoading={deleting} closable={!deleting} keyboard={!deleting}
      okButtonProps={{danger:true}} cancelButtonProps={{disabled:deleting}}
      onOk={remove} onCancel={()=>{if (!deleting) setTarget(null);}}>
      <p>将删除工作台里的剧本原文、分镜、参考图和视频，并移除待处理的制作任务。此操作无法撤销。</p>
      {deleteError && <Alert className="studio-notice" type="error" showIcon title={deleteError}/>}
    </Modal>
  </>;
}

function uploadScript({file, onProgress, onSuccess, onError}) {
  const xhr = new XMLHttpRequest();
  xhr.open('POST', appPath(API+'/import?'+new URLSearchParams({filename:file.name})));
  xhr.responseType = 'json';
  xhr.upload.onprogress = event => {
    if (event.lengthComputable) onProgress({percent:Math.min(99, Math.round(100 * event.loaded / event.total))});
  };
  xhr.onload = () => {
    if (xhr.status >= 200 && xhr.status < 300 && xhr.response) onSuccess(xhr.response);
    else onError(new Error(xhr.response?.detail || '剧本文件读取失败，请重试'));
  };
  xhr.onerror = () => onError(new Error('连接中断，请重新上传剧本'));
  xhr.send(file);
  return {abort:() => xhr.abort()};
}

function Import({request, languageOptions}) {
  const [form] = Form.useForm();
  const id = useRef(null);
  const [filename, setFilename] = useState(null);
  const [creating, setCreating] = useState(false);
  const [upload, setUpload] = useState(null);
  const [error, setError] = useState(null);
  const recent = useRecentResult(upload?.finishedAt);
  const uploading = upload?.state === 'uploading';
  async function create(values) {
    setCreating(true);
    setError(null);
    try {
      id.current ??= crypto.randomUUID();
      const project = await request(API, 'POST', {...values, id:id.current, filename});
      window.location.hash = '/script-dramas/'+project.id;
    } catch (failure) {
      setError(failure.message);
    } finally {
      setCreating(false);
    }
  }
  function importFile(options) {
    setUpload({state:'uploading', name:options.file.name, percent:0});
    return uploadScript({
      ...options,
      onProgress:({percent}) => setUpload({state:'uploading', name:options.file.name, percent}),
      onSuccess:result => {
        form.setFieldValue('script', result.script);
        if (!form.getFieldValue('title')?.trim()) {
          form.setFieldValue('title', result.filename.replace(/\.[^.]+$/, '').slice(0,100));
        }
        setFilename(result.filename);
        setUpload({state:'success', name:result.filename, finishedAt:new Date().toISOString()});
        options.onSuccess(result);
      },
      onError:failure => {
        setUpload({state:'error', name:options.file.name, error:failure.message});
        options.onError(failure);
      },
    });
  }
  return <>
    <Button className="episode-back" type="link" href={HOME} icon={<ArrowLeftOutlined/>}>剧本项目</Button>
    <div className="studio-heading"><div><h1>导入剧本</h1><p>按原剧本分集解析，核对分镜和资产后再生成视频。</p></div></div>
    <Form form={form} layout="vertical" onFinish={create} disabled={creating||uploading}
      initialValues={{language:'zh-CN',ratio:'9:16',style:'真人实拍，电影感'}}>
      <div className="drama-section drama-import-grid"><section>
        <Upload accept=".txt,.md,.fountain,.docx" showUploadList={false} customRequest={importFile}
          beforeUpload={file=>{
            if (file.size<=MAX_UPLOAD) return true;
            setUpload({state:'error',error:'剧本文件不能超过 5 MB'});
            return Upload.LIST_IGNORE;
          }}>
          <Button icon={<UploadOutlined/>} loading={uploading}>上传剧本文件</Button>
        </Upload>
        <p className="form-hint">TXT、Markdown、Fountain、DOCX，最大 5 MB</p>
        {uploading && <Progress percent={upload.percent}/>}
        {recent && <Alert type="success" showIcon title={upload.name+' 已导入'}/>}
        {upload?.state==='error' && <Alert type="error" showIcon title={upload.error}/>}
        <Form.Item name="script" label="完整剧本" rules={[{required:true,whitespace:true,message:'请输入剧本原文'},
          {validator:(_,value)=>scriptLength(value||'')<=SCRIPT_LIMIT?Promise.resolve():Promise.reject(new Error('剧本不能超过 '+SCRIPT_LIMIT_LABEL+' 字符'))}]}>
          <Input.TextArea rows={18} placeholder="粘贴完整剧本，可保留分集标题、场次、人物和对白"
            count={{max:SCRIPT_LIMIT,strategy:scriptLength,show:true}}/>
        </Form.Item>
      </section><section>
        <Form.Item name="title" label="短剧名称" rules={[{required:true,whitespace:true}]}><Input maxLength={100}/></Form.Item>
        <Form.Item name="ratio" label="成片比例"><Select options={[{label:'竖版 9:16',value:'9:16'},{label:'横版 16:9',value:'16:9'}]}/></Form.Item>
        <Form.Item name="language" label="原剧本对白语言"><Select showSearch={{optionFilterProp:'label'}} options={languageOptions}/></Form.Item>
        <Form.Item name="style" label="画面风格"><Input.TextArea rows={3} maxLength={500}/></Form.Item>
        <Button type="primary" htmlType="submit" loading={creating} disabled={uploading} icon={<FileTextOutlined/>}>导入并拆解分镜</Button>
        {error && <Alert className="studio-notice" type="error" showIcon title={error}/>}
      </section></div>
    </Form>
  </>;
}

function StagingEdit() {
  const required = [{required:true,whitespace:true,message:'请填写拍摄说明'}];
  return <>
    <Form.Item label="起幅 · 机位、景别与站位" name={['staging','camera']} rules={required}>
      <Input.TextArea autoSize={{minRows:2}} maxLength={1400}/>
    </Form.Item>
    <Form.Item label="运镜与焦点" name={['staging','movement']} rules={required}>
      <Input.TextArea autoSize={{minRows:2}} maxLength={1400}/>
    </Form.Item>
    <Form.List name={['staging','beats']}>
      {(fields,{add,remove})=><>
        <h4>画面动作</h4>
        <p className="form-hint">从 0 秒开始，每段持续到下一段起点，最后一段持续到镜头结束。</p>
        {fields.map(({key,name})=><div key={key} className="drama-beat-edit">
          <Form.Item name={[name,'at']} rules={[{required:true,message:'请填起点'}]}>
            <InputNumber aria-label={'动作 '+(name+1)+' 起点'} min={0} max={14.999} precision={3} step={0.1}
              readOnly={!name} suffix="秒" style={{width:'100%'}}/>
          </Form.Item>
          <Form.Item name={[name,'action']} rules={required}>
            <Input.TextArea aria-label={'动作 '+(name+1)} autoSize={{minRows:2}} maxLength={1400}/>
          </Form.Item>
          <Button type="text" aria-label={'移除动作 '+(name+1)} disabled={!name||fields.length<=2} danger
            icon={<DeleteOutlined/>} onClick={()=>remove(name)}/>
        </div>)}
        <Button type="dashed" icon={<PlusOutlined/>} onClick={()=>add()}>添加动作</Button>
      </>}
    </Form.List>
    <Form.Item label="落幅 · 结束构图与人物状态" name={['staging','ending']} rules={required} style={{marginTop:16}}>
      <Input.TextArea autoSize={{minRows:2}} maxLength={1400}/>
    </Form.Item>
  </>;
}

function ShotEdit({shot,assets,busy,error,onSave,onClose}) {
  const visual = shot.staging ? {staging:shot.staging} : {direction:shot.direction};
  return <Modal title={'编辑镜头 · '+shot.title} open onCancel={onClose} footer={null} destroyOnHidden width={680}>
    <Form layout="vertical" initialValues={{...visual,seconds:shot.seconds,dialogue:shot.dialogue,references:shot.references}}
      onFinish={onSave} disabled={busy}>
      <Form.Item name="seconds" label="时长（秒）" rules={[{required:true,type:'integer',min:4,max:15}]}><InputNumber min={4} max={15} precision={0}/></Form.Item>
      {shot.staging ? <StagingEdit/> :
        <Form.Item name="direction" label="镜头调度" rules={[{required:true,whitespace:true}]}><Input.TextArea rows={4} maxLength={1400}/></Form.Item>}
      {assets.length>0 && <Form.Item name="references" label="参考资产"><Select mode="multiple" showSearch={{optionFilterProp:'label'}} maxTagCount={4}
        options={assets.map(asset=>({value:asset.id,label:asset.name+' · '+ASSET[asset.kind]}))}/></Form.Item>}
      <Form.List name="dialogue">
        {(fields,{add,remove})=><>
          {fields.map(({key,name})=><div className="drama-dialogue-edit" key={key}>
            <Form.Item name={[name,'speaker']} label="说话人" rules={[{required:true,whitespace:true}]}><Input maxLength={80}/></Form.Item>
            <Form.Item name={[name,'mode']} label="对白方式"><Select options={Object.entries(VOICE).map(([value,label])=>({value,label}))}/></Form.Item>
            <Form.Item name={[name,'text']} label="台词" rules={[{required:true,whitespace:true}]}><Input.TextArea maxLength={500}/></Form.Item>
            {shot.staging && <>
              {['start','end'].map((key,i)=><Form.Item key={key} name={[name,key]} label={i?'结束（秒）':'开口（秒）'}
                rules={[{required:true,message:'请填写秒数'}]}>
                <InputNumber min={0} max={15} precision={3} step={0.1} style={{width:'100%'}}/>
              </Form.Item>)}
              <Form.Item name={[name,'delivery']} label="语气与节奏" rules={[{required:true,whitespace:true,message:'请填写语气'}]}>
                <Input maxLength={80}/>
              </Form.Item>
            </>}
            <Button type="link" danger onClick={()=>remove(name)}>移除此句</Button>
          </div>)}
          {fields.length<12 && <Button type="dashed" icon={<PlusOutlined/>} onClick={()=>add({mode:'onscreen'})}>添加一句对白</Button>}
        </>}
      </Form.List>
      {error && <Alert className="studio-notice" type="error" showIcon title={error}/>}
      <div className="drama-modal-footer"><Button onClick={onClose}>取消</Button><Button type="primary" htmlType="submit" loading={busy}>保存分镜</Button></div>
    </Form>
  </Modal>;
}

function countShots(segments) {
  return segments.reduce((sum,item)=>sum+(item.parts?.length||1),0);
}

function ShotBoard({episode,assets,runState,onEdit}) {
  const used = new Map(assets.map(item=>[item.id,item]));
  return <Collapse key={episode.position} className="drama-shots" ghost defaultActiveKey={[1]} items={episode.shots.map(shot=>({
    key:shot.number,
    label:<div className="drama-shot-label"><span>镜头 {shot.number}{shot.last_number?'–'+shot.last_number:''}</span><strong>{shot.title}</strong>
      <span>{shot.frames?(shot.frames/24).toFixed(1):shot.seconds} 秒</span>
      {shot.frames?<Tag color="success">已生成</Tag>:shot.submitted && <Tag color="processing">已提交</Tag>}</div>,
    children:<>
      <div className="drama-shot-compare">
        <div><h3>原文片段</h3><p>{shot.source}</p></div>
        <div><h3>{shot.prompt_ready || shot.frames || shot.submitted?'镜头调度':'调度草稿'}</h3><p>{shot.direction}</p>
          {shot.dialogue.length>0 && <ul className="drama-dialogue">{shot.dialogue.map((line,index)=>
            <li key={index}><Tag>{VOICE[line.mode]}</Tag>{line.start!=null && <Tag>{line.start}–{line.end} 秒</Tag>}
              <b>{line.speaker}</b>{line.delivery && '（'+line.delivery+'）'} {line.text}</li>)}</ul>}
          {runState==='review' && shot.speech_seconds>shot.seconds && <Alert className="studio-notice"
            type="warning" showIcon title={'对白预计需要 '+shot.speech_seconds+' 秒，超过当前镜头时长'}/>}
          {shot.references.length>0 && <div className="drama-shot-refs"><h3>参考资产 · {shot.references.length} 项</h3>
            {shot.references.map(ref=><Tag key={ref}>{used.get(ref)?.name}</Tag>)}</div>}
        </div>
      </div>
      {shot.editable && !shot.parts && <div className="drama-shot-actions">
        <Button icon={<EditOutlined/>} onClick={()=>onEdit(shot)}>编辑分镜</Button>
      </div>}
    </>,
  }))}/>;
}

function MergePreview({base,request,episode,preset,resolution,count,onSwitch,busy}) {
  const [rows,setRows]=useState(null);
  const [error,setError]=useState(null);
  const [retry,setRetry]=useState(0);
  useEffect(()=>{
    let live=true;
    setError(null);
    request(base+'/merge-preview','POST',{episode:episode||undefined,preset_id:preset,resolution})
      .then(result=>{if(live)setRows(result);}).catch(e=>{if(live)setError(e.message);});
    return ()=>{live=false;};
  },[base,request,episode,preset,resolution,retry]);
  if(error)return <Alert type="error" showIcon title={error} action={<Button onClick={()=>setRetry(retry+1)}>重试预览</Button>}/>;
  if(!rows)return <p role="status">正在计算合并方案…</p>;
  if(rows.length>=count)return <p>按当前场景、时长和参考图限制，暂时没有可合并的相邻镜头。</p>;
  const ranges=rows.filter(r=>r.last>r.first).slice(0,3);
  return <div className="drama-merge-preview">
    <div className="drama-status-line">
      <div><h3>自动合并预览 · {count} 个镜头 → {rows.length} 段 · {rows.reduce((n,r)=>n+r.seconds,0)} 秒</h3>
        <p>{ranges.map(r=>(episode?'':r.episode+' ')+'镜头 '+r.first+'–'+r.last+'（'+r.seconds+' 秒）').join('、')}</p>
      </div>
      <Button type="primary" disabled={busy} onClick={()=>onSwitch({preset_id:preset,resolution})}>另存合并版</Button>
    </div>
    <p>下方仍是原版。另存后将为全剧建立独立时间线，保留原视频和提示词，可在「分段方案」中切回原版。不会自动生成视频。</p>
    <details><summary>查看全部分段</summary>
      <Table size="small" rowKey={r=>r.episode+'-'+r.index} pagination={{pageSize:8,hideOnSinglePage:true}} dataSource={rows}
        columns={[{title:'分段',render:(_,r)=>r.episode+' · '+r.index},{title:'原镜头',render:(_,r)=>r.first+(r.last>r.first?'–'+r.last:'')},
          {title:'内容',dataIndex:'title'},{title:'秒',dataIndex:'seconds'},{title:'参考图',dataIndex:'references'}]}/>
    </details>
  </div>;
}

function ModelPicker({base,run,onSwitch,request,episodes,openModel,onGenerate,onPrompts,onArrange,onEditShot,onSelection,busy,preferredPreset,
  preferredResolution,actionLabel,review,onReview,onTrial,episodeRoute}) {
  const [catalog,setCatalog] = useState(null);
  const attempted = useRef(null);
  const finished = episodeRoute ? episodes[0].complete : run.state==='complete';
  const segments = episodes.flatMap(ep=>ep.shots);
  const originalCount = countShots(segments);
  const [preset,setPreset] = useState(null);
  const [resolution,setResolution] = useState(null);
  const [error,setError] = useState(null);
  const [refresh,setRefresh] = useState(0);
  useEffect(()=>{
    let active = true;
    request(API+'/video-models').then(data=>{
      if(!active) return;
      setCatalog(data);
      const initial = data.options.find(opt=>opt.value===preferredPreset)
        || (preferredPreset ? undefined : data.options.find(opt=>opt.value===data.default) || data.options[0]);
      setPreset(initial?.value);
      setResolution(initial?.resolutions.includes(preferredResolution)?preferredResolution:initial?.resolutions[0]);
      setError(null);
    }).catch(failure=>{if(active)setError(failure.message);});
    return ()=>{active=false;};
  },[request,refresh,preferredPreset,preferredResolution]);
  const selected = catalog?.options.find(option=>option.value===preset);
  const limit = selected?.limits[2];
  const locked = !run.can_regenerate && !!preferredPreset;
  const needsArrangement = !locked && !!selected && !finished && episodes.some(ep=>ep.shots.some(s=>!s.frames&&!s.prompt_ready&&!s.prompt_stale&&!s.submitted&&!s.video_override) && ep.arranged_family!==selected.family);
  const {models,plans,current}=videoChoices(catalog?.options||[],run.tracks,run.track_id);
  const preview = selected && resolution && segments.some(s=>s.frames) && !review.shots.length &&
    episodes.some(ep=>!ep.arranged_family) && plans.length<2;
  useEffect(()=>{
    if(!needsArrangement){attempted.current=null;return;}
    if(!resolution||busy||attempted.current===preset)return;
    attempted.current=preset;
    onArrange({preset_id:preset,resolution});
  },[needsArrangement,preset,resolution,busy,onArrange]);
  const overTime = selected && review.shots.some(shot=>!shot.video_override && shot.seconds>selected.limits[1]);
  const overLimit = selected ? episodes.flatMap(episode=>episode.shots
    .filter(shot=>!shot.frames && shot.references.length>(shot.video_override?.limit??limit)).map(shot=>({episode,shot}))) : [];
  useEffect(()=>{
    onSelection(selected && resolution ? {preset_id:preset,resolution,limit,family:selected.family,maxSeconds:selected.limits[1],requiresReference:selected.requires_reference} : null);
  },[onSelection,selected,preset,resolution,limit]);
  const trial = !episodeRoute && resolution && firstTrial(episodes,review,selected && {limit,requiresReference:selected.requires_reference});
  const unbound = review.unbound.filter(s=>s.video_override?.requiresReference??selected?.requires_reference);
  const pendingPrompts = review.shots.filter(s=>!s.prompt_ready&&!s.prompt_stale).length;
  const blocked = needsArrangement || overTime || pendingPrompts>0 || !review.cleared || !!unbound.length || review.shots.some(s=>s.prompt_stale);
  const scopeName = episodeRoute?'本集':'整剧';
  const controls=<div className="drama-model-fields">
    <div className="drama-model-field">
      <strong>视频模型</strong>
      <Select aria-label="视频模型" placeholder="请选择视频模型" value={preferredPreset||preset||undefined}
        options={models} disabled={busy||locked} loading={!catalog&&!error} popupMatchSelectWidth={false}
        onChange={(value,option)=>{
          if(option.target)return onSwitch({target:option.target});
          const opt=catalog.options.find(item=>item.value===value);
          if(preferredPreset)return onSwitch({preset_id:value,resolution:opt.resolutions[0]});
          setPreset(value);setResolution(opt.resolutions[0]);
        }}/>
    </div>
    <div className="drama-model-field">
      <strong>输出分辨率</strong>
      <Select aria-label="输出分辨率" placeholder="分辨率" value={resolution||preferredResolution} disabled={!selected||busy||locked}
        onChange={setResolution} options={selected?.resolutions.map(value=>({value,label:value}))}/>
    </div>
    {plans.length>1 && <div className="drama-model-field">
      <strong>分段方案</strong>
      <Segmented aria-label="分段方案" value={run.track_id} options={plans} disabled={busy||locked}
        onChange={target=>onSwitch({target})}/>
    </div>}
    {preferredPreset && current && <span className="drama-model-progress">全剧已生成 {current.completed} / {current.segments} 段</span>}
  </div>;
  if(locked)return <section className="drama-generate">
    {controls}
    <p>{ACTIVE.includes(run.state)?'正在制作，任务结束后可切换视频模型和分段方案。':'继续完成或取消本次制作后，可切换视频模型和分段方案。'}</p>
    {error && <Alert type="error" showIcon title={error}/>}
  </section>;
  return <section className="drama-generate">
    <div className="drama-status-line">
      <div><h2>{finished?'视频生成设置':needsArrangement?'自动合并分镜':!review.cleared?scopeName+'资产核对':pendingPrompts?scopeName+'分镜提示词':'视频生成'}</h2>
        <p>{finished?'切换视频模型会切换全剧时间线，保留各模型的分段、提示词和成片。':needsArrangement?'按模型时长、场景和参考图自动合并相邻分镜。':!review.cleared?approvalSummary(review):pendingPrompts?pendingPrompts+' 段待编写提示词':review.shots.length?'提交前可打开「视频模型与提示词」核对和修改。':'全部镜头已生成，可直接合成。'}</p>
      </div>
      {!needsArrangement && !overTime && review.cleared && pendingPrompts>0 && <Button type="primary" disabled={!selected || busy || !!unbound.length || !!overLimit.length}
        onClick={onPrompts}>生成{scopeName}提示词</Button>}
      {!review.cleared && <Button type="primary" disabled={busy} onClick={onReview}>核对{scopeName}资产</Button>}
    </div>
    {controls}
    <Space wrap>
      {pendingPrompts>0 && <Button loading={busy&&needsArrangement} disabled={busy||!selected||!resolution}
        onClick={()=>onArrange({preset_id:preset,resolution})}>{needsArrangement?(busy?'正在合并':'重试合并'):'重新排段'}</Button>}
      {!episodeRoute && review.shots.length>0 && <Button type={blocked?'default':'primary'} disabled={busy||needsArrangement||!trial}
        onClick={()=>onTrial(trial)}>先试一段</Button>}
      {!finished && <Button disabled={busy||blocked||!selected||!resolution||overLimit.length>0}
        onClick={()=>onGenerate({preset_id:preset,resolution})}>{actionLabel}</Button>}
      <Button onClick={()=>openModel()}>模型配置</Button>
      <Button type="link" onClick={()=>setRefresh(value=>value+1)} disabled={busy}>刷新模型</Button>
    </Space>
    {preview && <MergePreview base={base} request={request} episode={episodeRoute} preset={preset} resolution={resolution}
      count={originalCount} onSwitch={onSwitch} busy={busy}/>}
    {preferredPreset&&catalog&&!selected&&<Alert type="warning" title="当前模型配置不可用，仍可回看视频或切换其他模型"/>}
    {!needsArrangement&&episodes.some(ep=>ep.arranged_family)&&<p>自动排段 · {originalCount} 个镜头 → {segments.length} 段 · {segments.reduce((n,s)=>n+s.seconds,0)} 秒</p>}
    {overTime && <Alert type="warning" showIcon title="有生成段超出模型时长，请重新排段或在分集工作台拆开该段"/>}

    {blocked && !needsArrangement && !episodeRoute && <p>{trial ? `可先试拍第 ${trial.episode} 集镜头 ${trial.shot} 所在段。其余段核对完成后可生成整剧。`
      : '如需试拍，可打开分集工作台，只核对当前镜头的资产。'}</p>}
    {review.shots.some(s=>s.prompt_stale) && <Alert type="warning" showIcon title="请在分集工作台选中待核对的段，修改或重新生成分镜提示词"/>}
    {review.shots.some(s=>s.video_override) && <p>{review.shots.filter(s=>s.video_override).length} 个生成段将使用单独设置的模型和分辨率。</p>}
    {!!unbound.length && <Alert type="warning" showIcon title={`自部署 H3 需要参考图，请为 ${unbound.length} 个未绑定的镜头添加资产`}/>}
    {overLimit.length>0 && <Alert type="warning" showIcon title={overLimit.length+' 个生成段超出所选模型的参考图上限'}
      description={<Space wrap>{overLimit.slice(0,5).map(({episode,shot})=>{
        const label = `第 ${episode.position} 集镜头 ${shot.number}（${shot.references.length} / ${shot.video_override?.limit??limit} 项）`;
        const key = episode.position+'/'+shot.number;
        return shot.editable&&!shot.parts?<Button key={key} type="link" size="small" disabled={busy}
          onClick={()=>onEditShot(episode,shot)}>{label}</Button>:<span key={key}>{label}</span>;
      })}</Space>}/>}
    {error && <Alert type="error" showIcon title={error}/>}
    {catalog?.options.length===0 && <Alert type="warning" showIcon title="请先保存视频模型配置，再刷新模型列表"/>}
  </section>;
}

function Project({id,episodeRoute,view,request,openModel}) {
  const base = API+'/'+id;
  const home = HOME+'/'+id;
  const assetsPage = view==='assets';
  const overview = view==='overview';
  const storyboard = view==='storyboard';
  const delivery = view==='delivery';
  const [videoShot,setVideoShot] = useState(null);
  const [run,setRun] = useState(null);
  const [loadError,setLoadError] = useState(null);
  const [pollError,setPollError] = useState(null);
  const [error,setError] = useState(null);
  const [busy,setBusy] = useState(null);
  const [editing,setEditing] = useState(null);
  const [editingError,setEditingError] = useState(null);
  const [savedAt,setSavedAt] = useState(null);
  const [savedText,setSavedText] = useState(null);
  const [position,setPosition] = useState(1);
  const [model,setModel] = useState(null);
  const [confirmation,setConfirmation] = useState(null);
  const [cancelling,setCancelling] = useState(false);
  const [assetEpisode,setAssetEpisode] = useState(null);
  const [trialTarget,setTrialTarget] = useState(null);
  const [preview,setPreview] = useState(null);
  const [previewError,setPreviewError] = useState(false);
  const [source,setSource] = useState(null);
  const version = useRef(0);
  const acting = useRef(false);
  const active = ACTIVE.includes(run?.state);
  const recent = useRecentResult(run?.finished_at);
  const recentEdit = useRecentResult(savedAt);
  const recentSegmentVideo = useRecentResult(run?.prompt_video?.finished_at);

  useEffect(()=>{
    setVideoShot(null);
    setConfirmation(null);
  },[view,episodeRoute]);

  useEffect(()=>{
    let mounted=true;
    let timer;
    async function poll(){
      const at=version.current;
      if (!acting.current) {
        try {
          const result=await request(base,'GET',undefined,AbortSignal.timeout(10000));
          if(!result?.state)throw new Error('未收到有效的工作台状态');
          if(mounted && at===version.current){setRun(result);setLoadError(null);setPollError(null);}
          if(!ACTIVE.includes(result.state) && at===version.current)return;
        } catch(failure) {
          if(mounted && at===version.current){
            const detail=failure.name==='TimeoutError'?'连接工作台超时':failure.message;
            if(active)setPollError(detail);
            else setLoadError(detail);
          }
        }
      }
      if(mounted)timer=setTimeout(poll,1800);
    }
    poll();
    return ()=>{mounted=false;clearTimeout(timer);};
  },[active,base,request]);

  async function submit(action,url,method,values) {
    if(acting.current)throw new Error('请等待上一项操作提交完成');
    acting.current=true;
    version.current+=1;
    setBusy(action);
    setError(null);
    setEditingError(null);
    try{
      const result=await request(url,method,values);
      setRun(result);
      setPollError(null);
      return result;
    }finally{
      acting.current=false;
      setBusy(null);
    }
  }
  function saved(text){setSavedText(text);setSavedAt(new Date().toISOString());}
  async function change(action,values) {
    try{
      if(action==='edit'){
        await submit(action,base+'/episodes/'+editing.episode+'/shots/'+editing.shot.number,'PUT',{...values,track:run.track_id});
        setEditing(null);
        saved('分镜已保存');
      }else{
        await submit(action==='generate' && values?.shot?'shot':action,base+'/'+action,'POST',values);
        if(action==='arrange')saved(values.shot?'已拆回原分镜':'已按视频模型排段，可核对分镜与参考图');
        if(action==='generate' && values.shot && (run.phase==='prompts'||run.phase==='render'))saved('视频请求已加入生成队列');
        if(action==='confirm-assets')saved(values.confirm_empty?'已确认无需参考图的镜头':'参考图已核准');
      }
      return true;
    }catch(failure){
      (action==='edit'?setEditingError:setError)(failure.message);
    }
  }
  async function switchTrack(values){
    try{
      const result=await submit('tracks',base+'/tracks','POST',{track:run.track_id,...values});
      setModel(null);
      setTrialTarget(null);
      setPreview(null);
      saved('已切换至 '+result.video_model+' · 全剧 '+result.tracks[0].segments+' 段');
    }catch(failure){setError(failure.message);}
  }
  async function selectTake(shot,number){
    try{
      await submit('select-version',base+'/episodes/'+episode.position+'/shots/'+shot+'/select-version','POST',{track:run.track_id,number});
      saved('已选用 V'+number+'，重新合成时会使用该版本');
    }catch(failure){setError(failure.message);}
  }
  async function saveVideo(url,values){
    await submit('shot-prompt',url,'PUT',{...values,track:run.track_id});
    setVideoShot(null);
    saved(values.draft_only?'新版分镜提示词已保存，原视频保持不变':'镜头 '+videoShot.number+' 的视频设置已保存');
  }
  async function saveAsset(id,values,operation='prompt'){
    const result=await submit('asset-prompt',base+'/assets/'+id+'/'+operation,operation==='prompt'?'PUT':'POST',values);
    if(operation==='versions'){
      const resultText={edit:'已加入图片编辑队列',activate:'已核准并使用此版',delete:'已删除该版本'};
      saved(result.assets.find(asset=>asset.id===id).name+' · '+resultText[values.action]);
    }else if(operation==='outfits'){
      setAssetEpisode(values.shots[0][0]);
      saved('已添加造型「'+values.name+'」，应用到 '+values.shots.length+' 段');
    }else{
      saved(result.assets.find(asset=>asset.id===id).name+(values.generate?'已加入出图队列':'的提示词已保存'));
    }
  }
  async function viewSource(){
    setSource({busy:true});
    try {setSource({text:(await request(base+'/source')).script});}
    catch(failure){setSource({error:failure.message});}
  }
  function openPreview(item){setPreviewError(false);setPreview(item);}
  function editShot(episode,shot){
    setPosition(episode.position);
    setEditingError(null);
    setEditing({episode:episode.position,shot});
  }
  if(loadError && !run)return <Alert type="error" showIcon title={loadError+'，正在重试'}/>;
  if(!run)return <Skeleton active/>;
  const episode=run.episodes.find(item=>item.position===(episodeRoute||position));
  if(!episode)return <Alert type="error" showIcon title="找不到该分集"/>;
  const outputUrl=(ep,download=false)=>base+(ep?'/episodes/'+ep.position:'')+'/video?track='+run.track_id+'&v='+((ep||run).output_revision||0)+(download?'&download=true':'');
  const episodePath=ep=>home+'/episodes/'+ep.position;
  const assetPath=home+'/assets';
  const selection=episodeRoute?{episode:episode.position}:{};
  const review=assetScope(run,selection);
  const actionLabel=(review.shots.length?'生成':'合成')+(episodeRoute?'本集':'整剧');
  const resumeScope={...run.render_scope,resume:true};
  const resumeReview=run.phase==='render' && ['stopped','failed'].includes(run.state)?assetScope(run,resumeScope):null;
  const resumeNeedsBinding=resumeReview?.unbound.some(s=>s.video_override?.requiresReference??run.requires_reference);
  const resumeBlocked=resumeNeedsBinding||resumeReview&&!resumeReview.cleared;
  const episodePlanning=run.phase==='plan' && episode.planned<episode.sections;
  const [done,total,unit]=progressFor(run);
  const polling=videoStatus(run);
  const editingVideo=videoShot && run.episodes.find(ep=>ep.position===videoShot.episode)?.shots.find(s=>s.number===videoShot.number);
  const showVideo=(shot,take)=>setVideoShot({take,episode:episode.position,number:shot.number});
  const title=episodeRoute?episode.title:overview?run.title:assetsPage?'资产与造型':storyboard?'剧本与分镜':'分集交付';
  const shots=run.episodes.flatMap(ep=>ep.shots);
  const submitted=shots.filter(s=>(!s.frames||s.retaking)&&s.submitted).length;
  const step=assetsPage||run.phase==='assets'&&run.state!=='review'?2:run.phase==='plan'&&run.state!=='review'?0
    :resumeBlocked||run.can_choose_model&&!review.cleared?2:review.shots.some(s=>!s.prompt_ready && !s.submitted)?3:4;
  const selectedEpisode=assetEpisode??episodeRoute??1;
  const galleryScope=selectedEpisode?{episode:selectedEpisode}:{};
  const gallery=assetsPage?assetScope(run,galleryScope,true):null;
  const galleryWork=assetsPage?assetScope(run,galleryScope):null;
  const proposed=confirmation?assetScope(run,confirmation):null;
  const updatedRefs=confirmation?.retake ? referencePreview(proposed.assets,proposed.shots[0]?.sent_references)
    .items.filter(item=>item.changed).map(item=>item.asset.name) : [];
  const checking=confirmation?.reviewOnly;
  const reviewAction=proposed?.canPrepare?'prepare-assets':(proposed?.canApprove||proposed?.empty)?'confirm-assets':null;
  const confirmEmpty=reviewAction==='confirm-assets'&&!proposed.canApprove;
  const writing=confirmation?.prompts;
  const rewriting=confirmation?.regenerate;
  const readySegmentVideo=run.phase==='prompts' && confirmation?.shot && !checking && !writing && !confirmation.retake
    && proposed?.shots[0]?.can_generate_during_prompts;
  const queueSegmentVideo=confirmation?.shot && !checking && !writing && !confirmation.resume && proposed?.shots[0]?.can_queue_video;
  const segmentVideo=run.phase==='prompts' ? run.prompt_video : null;
  const segmentPolling=segmentVideo?.poll
    ? videoStatus({phase:'render',active_shot:segmentVideo,video_poll:segmentVideo.poll}) : {};
  const segmentLabel=segmentVideo && '第 '+segmentVideo.episode+' 集 · 镜头 '+segmentVideo.shot+' · 视频';
  const joiningVideoQueue=queueSegmentVideo || (readySegmentVideo && ['queued','running'].includes(segmentVideo?.state));
  const generationTitle=joiningVideoQueue?'加入生成队列':confirmation?.retake?'生成新版本':rewriting?'重新生成分镜提示词':writing?'生成分镜提示词':confirmation?.resume?'继续制作':confirmation?.shot?'生成当前段':actionLabel;
  const allowAssetActions=run.can_review_assets&&!run.stopping;
  const canQueue=allowAssetActions&&(!run.asset_queue?.length||active);
  const writePrompts=scope=>{setError(null);setConfirmation({...scope,prompts:true});};
  const checkAssets=scope=>{setError(null);setConfirmation({...scope,reviewOnly:true});};
  const startReview=values=>{
    if(!assetScope(run,values).cleared)return;
    setError(null);setConfirmation(values);
  };
  return <>
    {episodeRoute && <Button className="episode-back" type="link" href={home+'/delivery'} icon={<ArrowLeftOutlined/>}>返回分集交付</Button>}
    <div className="studio-heading studio-detail-heading">
      <div><h1>{title}</h1><p>{overview?run.episodes.length+' 集':run.title} · {run.ratio}
        {episodeRoute?' · 分集工作台':''}{run.video_model?' · '+run.video_model+' · '+run.video_resolution:''}</p></div>
      <Space wrap>
        {overview && <Button href={home+'/storyboard'}>核对分镜</Button>}
        {delivery && run.can_regenerate && (episodeRoute?episode.shots:shots).some(s=>s.regenerable) &&
          <Button disabled={Boolean(busy)} onClick={()=>writePrompts({...selection,regenerate:true})}>
            重新生成{episodeRoute?'本集':'整剧'}提示词
          </Button>}
        {(storyboard||overview) && <Button icon={<FileTextOutlined/>} loading={source?.busy} onClick={viewSource}>完整剧本</Button>}
        {episodeRoute && <Button href={home+'/storyboard'} onClick={()=>setPosition(episode.position)}>剧本与分镜</Button>}
        {!assetsPage && run.assets.length>0 && <Button href={assetPath} onClick={()=>setAssetEpisode(episode.position)}>资产与造型</Button>}
      </Space>
    </div>
    {overview && <Steps size="small" current={step} items={['拆解剧本','核对分镜','资产核对','分镜提示词','生成与交付'].map((title,index)=>({
      title, status:run.state==='complete' ? 'finish' : index===step && run.state==='failed' ? 'error' : undefined,
    }))}/>}
    <section className="drama-status" aria-live="polite">
      {active && <>
        <div className="drama-status-line"><p>{run.stopping ? (run.phase==='assets'?'正在暂停出图队列':run.phase==='prompts'?'正在暂停当前制作':'正在暂停，已提交的视频任务会保留以便继续查询') : run.message}
          {!run.stopping && polling.label && ' · '+polling.label}</p>
          <Button icon={<PauseOutlined/>} loading={busy==='stop'} disabled={run.stopping} onClick={()=>change('stop')}>暂停制作</Button></div>
        <Progress percent={Math.floor(100*done/Math.max(total,1))} size="small" status={pollError||polling.warning?'exception':done===total?'success':'active'}
          format={()=>done+'/'+total+' '+unit}/>
        {run.phase==='render' && <div className="drama-status-line form-hint">
          <span>{submitted} 个已提交待完成 · {shots.filter(s=>(!s.frames||s.retaking)&&!s.submitted).length} 个尚未提交（全剧）</span>
          {polling.lastSuccess && <span>最近成功查询 {polling.lastSuccess}</span>}
        </div>}
        {polling.warning && <Alert type="warning" showIcon title={polling.warning}/>}
      </>}
      {run.state==='failed' && <Alert type="error" showIcon title={run.error} description={run.message}/>}
      {run.state==='stopped' && <Alert type="info" showIcon title={run.message}/>}
      {run.state==='cancelled' && <Alert type="info" showIcon title={run.message}/>}
      {['failed','stopped'].includes(run.state) && <Space wrap className="studio-notice">
        {resumeNeedsBinding && <span>自部署 H3 需要参考图，请取消本次制作后为镜头绑定资产。</span>}
        {resumeBlocked && !resumeNeedsBinding && <Button type="primary" disabled={Boolean(busy)} onClick={()=>checkAssets(resumeScope)}>核对待制作资产</Button>}
        <Button type={resumeBlocked?'default':'primary'} disabled={resumeBlocked || Boolean(busy)} loading={busy==='resume'}
          onClick={()=>run.phase==='render'?startReview(resumeScope):change('resume')}>继续制作</Button>
        <Button danger disabled={Boolean(busy)} onClick={()=>{setError(null);setCancelling(true);}}>取消本次制作</Button>
        <Button onClick={()=>openModel()}>模型配置</Button>
      </Space>}
      {run.state==='cancelled' && run.phase==='plan' && <Button type="primary" loading={busy==='restart'}
        onClick={()=>change('restart')}>重新提交解析</Button>}
      {recent && ['review','complete'].includes(run.state) && <Alert type="success" showIcon title={run.message}/>}
      {recentEdit && <Alert type="success" showIcon title={savedText}/>}
      {pollError && <Alert type="warning" showIcon title={'工作台连接中断，正在重试。显示的是上次进度。'} description={pollError}/>}
      {segmentVideo?.state==='queued' && <Alert type="info" showIcon title={segmentLabel+'等待提交'}/>}
      {segmentVideo?.state==='running' && <Alert type={segmentPolling.warning?'warning':'info'} showIcon
        title={segmentLabel+' · '+(segmentPolling.label||'正在生成')} description={segmentPolling.warning}/>}
      {segmentVideo?.state==='failed' && <Alert type="error" showIcon title={segmentLabel+'生成中断'} description={segmentVideo.error}/>}
      {segmentVideo?.state==='stopped' && <Alert type="info" showIcon title={segmentLabel+'生成已暂停'}/>}
      {segmentVideo?.state==='complete' && recentSegmentVideo && <Alert type="success" showIcon title={segmentLabel+'已生成'}/>}
      {run.phase==='prompts' && !!run.prompt_video_queue?.length && <p>另有 {run.prompt_video_queue.length} 段视频已排队</p>}
      {error && !confirmation && <Alert type="error" showIcon title={error}/>}
    </section>
    {overview && <div className="drama-overview">
      <a href={home+'/storyboard'}><span>剧本与分镜</span><strong>{countShots(shots)} 个镜头</strong><span>{run.episodes.length} 集 · 核对原文、调度与对白</span></a>
      <a href={assetPath}><span>资产与造型</span><strong>{run.assets.filter(a=>a.approved&&a.ready).length} / {run.assets.length} 项已核准</strong><span>查看参考图与服装造型</span></a>
      <a href={home+'/delivery'}><span>分集交付</span><strong>{run.episodes.filter(ep=>ep.complete).length} / {run.episodes.length} 集已合成</strong><span>分镜提示词、视频生成与下载</span></a>
    </div>}
    {delivery && busy==='tracks' && <Alert type="info" showIcon title="正在加载所选时间线…"/>}
    {delivery && (run.can_choose_model||run.state==='complete'||run.video_configuration?.id) && <ModelPicker key={run.track_id+'/'+(episodeRoute||0)}
      run={run} base={base} onSwitch={switchTrack}
      request={request} episodes={episodeRoute?[episode]:run.episodes} openModel={openModel} busy={Boolean(busy)}
      preferredPreset={run.video_configuration?.id} preferredResolution={run.video_resolution}
      actionLabel={actionLabel} review={review} episodeRoute={episodeRoute} onReview={()=>checkAssets(selection)}
      onTrial={target=>{setTrialTarget(target);window.location.hash=episodePath({position:target.episode}).slice(1);}}
      onSelection={setModel} onEditShot={editShot}
      onArrange={values=>change('arrange',{...selection,...values,track:run.track_id})} onPrompts={()=>writePrompts(selection)} onGenerate={values=>startReview({...values,...selection})}/>}
    {busy!=='tracks' && (run.state==='complete'||run.prompt_output_available) && !episodeRoute && (overview||delivery) && <section className="drama-delivery drama-section">
      <div><h2>整剧成片</h2><p>{run.episodes.length} 集 · {(run.frames/24/60).toFixed(1)} 分钟</p></div>
      <Space wrap>
        <Button icon={<PlayCircleOutlined/>} onClick={()=>openPreview({title:'整剧成片', path:outputUrl()})}>预览整剧</Button>
        <Button type="primary" icon={<DownloadOutlined/>} href={appPath(outputUrl(null,true))}>下载 MP4</Button>
      </Space>
    </section>}
    {busy!=='tracks' && (overview || delivery && !episodeRoute) && <section className="drama-board drama-section">
      <div className="drama-board-head"><h2>分集进度</h2>
        {overview && <Button type="primary" href={home+'/delivery'}>进入分集交付</Button>}</div>
      <Table rowKey="position" dataSource={run.episodes} pagination={{pageSize:15,hideOnSinglePage:true}} scroll={{x:680}}
        columns={[
          {title:'集数',dataIndex:'title',render:(name,ep)=><a href={episodePath(ep)}>{name}</a>},
          {title:'已完成镜头',render:(_,ep)=>countShots(ep.shots.filter(s=>s.frames))+' / '+countShots(ep.shots)},
          {title:'状态',render:(_,ep)=><Tag color={ep.complete?'success':'default'}>{ep.complete?'已合成':
            active && run.active_shot?.episode===ep.position?(polling.warning||pollError?'查询异常':'制作中'):
            ep.planned<ep.sections?'待解析':ep.shots.some(s=>s.frames)?'部分完成':'待制作'}</Tag>},
          {title:'操作',render:(_,ep)=><Space wrap>
            <Button size="small" href={home+'/storyboard'} onClick={()=>setPosition(ep.position)}>查看分镜</Button>
            <Button size="small" href={episodePath(ep)}>打开分集工作台</Button>
            {ep.complete && <Button size="small" href={appPath(outputUrl(ep,true))}>下载本集</Button>}
          </Space>},
        ]}/>
    </section>}
    {assetsPage ? <section className="drama-section drama-board">
      <div className="drama-board-head">
        <div><h2>资产定稿</h2><p>已核准 {gallery.approved.size} / {gallery.assets.length} 项</p></div>
        <Space wrap>
          <Select aria-label="筛选分集资产" value={selectedEpisode} style={{minWidth:170}} onChange={setAssetEpisode}
            options={[{value:0,label:'全部分集'},...run.episodes.map(ep=>({value:ep.position,label:ep.title}))]}/>
          <Button disabled={!canQueue || Boolean(busy) || !galleryWork.canPrepare}
            loading={busy==='prepare-assets'} onClick={()=>change('prepare-assets',galleryScope)}>生成参考图</Button>
          <Button type="primary" disabled={!allowAssetActions || Boolean(busy) || !galleryWork.canApprove}
            loading={busy==='confirm-assets'} onClick={()=>change('confirm-assets',galleryScope)}>核准已出参考图</Button>
        </Space>
      </div>
      <details className="drama-asset-guide"><summary>参考图规范</summary>
        <p>角色使用白底四视图，包含正脸特写、全身正面、侧面和背面。服装造型沿用已核准的基础形象。场景使用无人物的宽幅空景，道具独立展示完整物件。</p>
      </details>
      <AssetGallery episode={selectedEpisode} review={gallery} base={base} run={run} onSave={saveAsset} allow={allowAssetActions} busy={Boolean(busy)}/>
    </section> : busy!=='tracks' && (storyboard || episodeRoute) && <section className="drama-section drama-board">
      <div className="drama-board-head">
        <div><h2>{episodeRoute?'镜头时间线':'分集分镜'}</h2><p>{countShots(episode.shots)} 个镜头{episode.arranged_family?' · '+episode.shots.length+' 个生成段':''}
          {episodePlanning ? ' · 本集已解析 '+episode.planned+'/'+episode.sections+' 批' : ''}
          {episode.frames ? ' · '+(episode.frames/24).toFixed(1)+' 秒' : ''}</p></div>
        <Space wrap>
          <Select aria-label="选择分集" style={{minWidth:170}} value={episode.position}
            options={run.episodes.map(ep=>({value:ep.position,label:ep.title}))} onChange={value=>{
              if (episodeRoute) window.location.hash=episodePath({position:value}).slice(1);
              else setPosition(value);
            }}/>
          {!episodeRoute && <Button href={episodePath(episode)}>打开分集工作台</Button>}
          {episode.complete && <>
            <Button icon={<PlayCircleOutlined/>} onClick={()=>openPreview({
              title:episode.title, path:outputUrl(episode),
            })}>预览本集</Button>
            <Button icon={<DownloadOutlined/>} href={appPath(outputUrl(episode,true))}>下载本集</Button>
          </>}
        </Space>
      </div>
      {episodeRoute && episode.shots.length>0 && <ScriptEpisodePreview key={run.track_id+'/'+episode.position}
        onSelectTake={selectTake}
        episode={episode} base={base} scope={run.render_scope} activeShot={run.active_shot}
        active={active && run.phase==='render'} model={run.can_regenerate||run.phase==='prompts'||run.phase==='render'?model:null} busy={busy} onEdit={editShot}
        initialShot={trialTarget?.episode===episode.position?trialTarget.shot:null}
        run={run} onReview={checkAssets} onVideo={showVideo} warning={pollError||polling.warning}
        onSplit={shot=>change('arrange',{track:run.track_id,episode:episode.position,shot,preset_id:model.preset_id,resolution:model.resolution})}
        onPrompts={writePrompts} onGenerate={(shot,choice,retake)=>startReview({preset_id:model?.preset_id||choice.preset_id,resolution:model?.resolution||choice.resolution,
          ...(retake?{retake:true,revision:retake.prompt_revision||0}:{}),
          episode:episode.position,shot})}/>}
      {storyboard && (episode.shots.length ? <ShotBoard episode={episode} assets={run.assets} runState={run.state}
        onEdit={shot=>editShot(episode,shot)}/>
        : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={episodePlanning?'本集原文尚未拆解完成':'本集分镜尚未就绪'}/>)}
    </section>}
    {delivery && episodeRoute && editingVideo && <ShotVideo track={run.track_id} take={videoShot.take} canRegenerate={!videoShot.take&&run.can_regenerate}
      onRegenerate={()=>writePrompts({episode:videoShot.episode,shot:videoShot.number,regenerate:true})}
      assets={run.assets} episode={videoShot.episode} shot={editingVideo} model={run.can_regenerate?model:null}
      base={base} request={request} onSave={saveVideo} onClose={()=>setVideoShot(null)} busy={busy==='shot-prompt'}/>}
    {editing && <ShotEdit shot={editing.shot} assets={run.assets} busy={busy==='edit'} error={editingError}
      onClose={()=>{if (!busy) setEditing(null);}} onSave={values=>change('edit',values)}/>}
    {confirmation && <Modal open zIndex={1200} width={760} title={checking?'核对本次参考资产':'确认'+generationTitle}
      okText={checking ? (!reviewAction?'完成核对':reviewAction==='prepare-assets'?'生成参考图':
        confirmEmpty?'确认无需参考图':'核准已出参考图') : generationTitle}
      cancelText="返回检查" confirmLoading={Boolean(busy)}
      okButtonProps={{disabled:(active && !readySegmentVideo && !queueSegmentVideo) || run.stopping ||
        (checking ? !allowAssetActions || !reviewAction && !proposed.cleared : !proposed.cleared)}}
      onCancel={()=>{if (!busy) setConfirmation(null);}}
      onOk={async ()=>{
        const scope = {episode:confirmation.episode,shot:confirmation.shot};
        if (checking) {
          if (reviewAction) await change(reviewAction,{...scope,confirm_empty:confirmEmpty});
          else if (proposed.cleared) setConfirmation(null);
        } else if (writing) {
          if(await change('prepare-prompts',{...scope,track:run.track_id,regenerate:Boolean(rewriting)})){
            setConfirmation(null);
            setVideoShot(null);
          }
        } else if (proposed.cleared) {
          const {resume,...values} = confirmation;
          if (await (resume?change('resume'):change('generate',{...values,track:run.track_id}))) setConfirmation(null);
        }
      }}>
      {checking ? <>
        <p aria-live="polite">{proposed.cleared?'资产已核对，可返回工作台选择生成范围。':approvalSummary(proposed)}</p>
        {proposed.assets.length>0 && <AssetGallery key="scope-assets" compact review={proposed} base={base}
          run={run} onSave={saveAsset} allow={allowAssetActions} busy={Boolean(busy)}/>}
        {proposed.empty>0 && <Alert className="studio-notice" type="info" showIcon
          title={proposed.empty+' 个镜头没有绑定参考资产，请核对分镜后确认'}
          description={<ul>{proposed.unbound.filter(shot=>!shot.no_reference_confirmed).map((shot,i)=>
            <li key={i}>镜头 {shot.number} · {shot.title}</li>)}</ul>}/>}
      </> : writing ? <>
        <p>{confirmation.episode?'第 '+confirmation.episode+' 集':'整剧'}{confirmation.shot?' · 镜头 '+confirmation.shot+' 所在段':''}
          ，共 {proposed.shots.length} 段。{proposed.shots.length>1 && run.prompt_concurrency>1 &&
          '最多同时生成 '+Math.min(proposed.shots.length,run.prompt_concurrency)+' 段。'}每段仅发送段内已核准的参考图，按分镜模型实际调用计费。</p>
        {rewriting && <p>沿用当前分段。未出视频的段会在成功后更新提示词，包括手动修改的内容。已出视频的段会保存新版草稿，原视频和提交记录保持不变。</p>}
        {rewriting && proposed.shots.some(s=>s.has_prompt_draft) && <Alert type="warning" showIcon title="重新生成成功后会替换已有的新版草稿"/>}
        {!proposed.cleared && <Alert type="warning" showIcon title={'请先核对资产 · '+approvalSummary(proposed)}/>}
      </>
        : joiningVideoQueue ? <p>{['failed','stopped'].includes(run.state)?'恢复制作后':'前面的任务处理完后'}会生成这一段{confirmation.retake?'的新版本':''}，按模型实际调用计费。</p>
        : confirmation.retake ? <p>仅提交当前段一次，使用{proposed.shots[0]?.has_prompt_draft?'已保存的新草稿':'选用版本的提示词'}和当前核准图，按实际调用计费。成功后自动选用新版本，原视频可随时切回。</p>
        : <p>{confirmation.resume && !proposed.shots.length?'将继续查询已提交的任务或合成已完成的镜头。':proposed.shots.length>0 ? `将提交 ${proposed.shots.length} 个视频请求，按模型实际调用计费。`
        : '将复用已生成的镜头合成成片。'}</p>}
      {updatedRefs.length>0 && <Alert type="warning" showIcon title={'参考图已更新 · '+updatedRefs.join('、')}
        description="这些核准图与原视频使用的图片不同。请确认提示词与新图一致，必要时先重新生成分镜提示词。"/>}
      {!checking && !writing && proposed.shots.some(s=>s.video_override) && <p>{proposed.shots.filter(s=>s.video_override).length} 个镜头使用单段设置。</p>}
      {recentEdit && checking && <Alert type="success" showIcon title={savedText}/>}
      {active && run.phase==='assets' && <Alert className="studio-notice" type="info" showIcon title={run.message}/>}
      {(error || run.state==='failed' && run.phase==='assets') &&
        <Alert className="studio-notice" type="error" showIcon title={error||run.error}/>}
    </Modal>}
    {cancelling && <Modal open title="取消本次制作？" okText="取消制作" cancelText="返回"
      okButtonProps={{danger:true}} confirmLoading={busy==='cancel'}
      onCancel={()=>{if (!busy) setCancelling(false);}}
      onOk={async()=>{if (await change('cancel')) setCancelling(false);}}>
      <p>已完成的分镜、素材和视频可以继续使用。工作台会停止跟踪本次尚未完成的供应商任务。</p>
      {error && <Alert className="studio-notice" type="error" showIcon title={error}/>}
    </Modal>}
    {preview && <Modal open title={preview.title} width={760} footer={null} onCancel={()=>setPreview(null)} destroyOnHidden>
      <video className="studio-player" controls playsInline preload="metadata" src={appPath(preview.path)}
        onError={()=>setPreviewError(true)}/>
      {previewError && <Alert type="error" showIcon title="无法加载视频，请刷新后重试"/>}
    </Modal>}
    {source && <Modal open title={run.filename || '完整剧本'} width={820} footer={null}
      closable={!source.busy} onCancel={()=>{if (!source.busy) setSource(null);}}>
      {source.busy ? <Skeleton active/> : source.error ? <Alert type="error" showIcon title={source.error}/>
        : <pre className="drama-source">{source.text}</pre>}
    </Modal>}
  </>;
}

export default function ScriptDrama({route, episode, view, request, languageOptions, openModel}) {
  if (route==='new') return <Import request={request} languageOptions={languageOptions}/>;
  if (route) return <Project key={route} id={route} episodeRoute={episode ? Number(episode) : null} view={view}
    request={request} openModel={openModel}/>;
  return <ProjectList request={request}/>;
}
