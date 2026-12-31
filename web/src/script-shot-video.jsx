import React, {useEffect, useState} from 'react';
import {Alert, Button, Drawer, Input, Mentions, Segmented, Select, Skeleton, Space, Tag} from 'antd';
import {appPath} from './app-path.js';
import {ImagePreviewProvider} from './image-preview.jsx';
import SegmentReferenceImages from './segment-reference-images.jsx';
import {ASSET} from './script-assets.jsx';
import {assetMarker,compilePrompt,namedPrompt,referenceLabel,referencePreview,speakerBindings} from './script-references.js';

const PROMPT_LIMIT = 95000;
const MODES = {onscreen:'现场对白',voiceover:'VO 旁白',offscreen:'OS 画外音'};

function ReferencePanel({assets,ordered,format,versions,base,submitted,draft,shot}) {
  const [view,setView] = useState('current');
  const {items,canCompare,history} = referencePreview(ordered,versions,view==='original');
  const images = {};
  const references = items.map(({asset,number,unavailable,changed,path},i)=>{
    images[asset.id] = {name:asset.name,unavailable,previewUrl:appPath(base+path)};
    const version = number && !unavailable ? ' · V'+number : '';
    const state = history || unavailable ? '' : asset.approved?' · 已核准':' · 待核准';
    return {asset_ids:[asset.id],label:referenceLabel(format,i),name:asset.name,
      caption:<>{ASSET[asset.kind]}{version}{state} {changed && <Tag color="orange" variant="filled" style={{lineHeight:'16px'}}>{history?'原图':'已更新'}</Tag>}</>};
  });
  const approved = ordered.every(asset=>asset.ready && asset.approved);
  const changed = items.some(item=>item.changed);
  const heading = submitted?'本段参考图顺序':draft?'草稿参考图顺序':'下次生成的参考图顺序';
  const toggle = canCompare && <Segmented aria-label="参考图来源" value={view} onChange={setView}
    options={[{label:approved?'当前核准图':'当前资产图',value:'current'},
      {label:submitted?(shot.frames?'原视频参考图':'提交时参考图'):'草稿保存时参考图',value:'original'}]}/>;
  return <>
    <section>
      {changed && <Alert type="warning" showIcon style={{marginBottom:12}}
        title="参考图已更新。生成新版本前，请核对或重新生成分镜提示词。"/>}
      <SegmentReferenceImages heading={heading} headingActions={toggle} references={{reference_images:references}} images={images}
        emptyLabel="本段没有绑定画面参考图。"/>
      {submitted && !canCompare && ordered.length>0 && <p className="form-hint">旧镜头未保存完整图片版本，按分镜绑定顺序显示当前资产图。</p>}
    </section>
    <details className="source-shot-notes"><summary>剧本原文与镜头调度</summary>
      <section><strong>原文</strong><p>{shot.source}</p><strong>调度</strong><p>{shot.direction}</p></section>
    </details>
    <section><h3>镜头台词</h3>
      {!shot.dialogue.length && <p className="form-hint">本段无台词</p>}
      {shot.dialogue.map((line,index)=>{
        const slots = speakerBindings(line.speaker,ordered,assets);
        return <div key={index} className="drama-line">
          <Space wrap size="small"><strong>{line.speaker}</strong><Tag>{MODES[line.mode]}</Tag>
            {line.start!=null && <Tag>{line.start}–{line.end} 秒 · {line.delivery}</Tag>}
            {slots.length ? slots.map(i=><Tag key={i} color="blue">{referenceLabel(format,i)} · {ordered[i].name}</Tag>)
              : line.mode==='onscreen'?<Tag color="warning">未匹配人物参考图</Tag>:<Tag>仅声音 · 未绑定人物图</Tag>}
          </Space>
          <p>{line.text}</p>
        </div>;
      })}
    </section>
  </>;
}

export default function ShotVideo({track,take,episode,shot,assets,model,base,request,onSave,onClose,busy,canRegenerate,onRegenerate}) {
  const [data,setData] = useState(null);
  const [error,setError] = useState(null);
  const [draft,setDraft] = useState(null);
  const [catalog,setCatalog] = useState([]);
  const [editing,setEditing] = useState(false);
  const [display,setDisplay] = useState('draft');
  const [newText,setNewText] = useState('');
  const [playError,setPlayError] = useState(false);
  const path = base+'/episodes/'+episode+'/shots/'+shot.number;
  const url = path+'/prompt';
  const refs = shot.references.map(id=>assets.find(asset=>asset.id===id));
  function editorText(prompt,format) {
    const text = namedPrompt(prompt,format,refs);
    return {text,implicit:refs.filter(asset=>!text.includes(assetMarker(asset))).map(a=>a.id)};
  }

  useEffect(()=>{
    let mounted = true;
    request(url+'?track='+track+(take?'&version='+take:'')).then(async info=>{
      const models = info.can_edit ? await request('/api/script-dramas/video-models') : {options:[]};
      if (!mounted) return;
      const id = shot.video_override?.preset_id || model?.preset_id || info.preset_id || models.default;
      const initial = models.options.find(opt=>opt.value===id) || models.options[0];
      const family = (info.can_edit && initial?.family) || info.family || Object.keys(info.templates)[0];
      const res = shot.video_override?.resolution || model?.resolution || info.resolution;
      const prompt = (!info.can_edit && info.submitted_prompt) || info.custom || info.templates[family];
      setDraft({preset_id:initial?.value, resolution:initial?.resolutions.includes(res)?res:initial?.resolutions[0],
        ...editorText(prompt,info.reference_formats[family])});
      setNewText(info.draft?.prompt||'');
      setCatalog(models.options);
      setData({...info,family,prompt});
    }).catch(e=>{if(mounted)setError(e.message);});
    return ()=>{mounted=false;};
  },[url,request,shot.can_edit_video,track,take]);

  const current = catalog.find(opt=>opt.value===draft?.preset_id);
  const editable = data?.can_edit && shot.can_edit_video;
  const submitted = !!(shot.submitted || shot.frames);
  const family = editable && current ? current.family : data?.family;
  const format = data?.reference_formats[family];
  const template = data?.templates[family];
  const compiled = data && (editable?compilePrompt(draft.text,format,assets,shot.references,draft.implicit)
    : {prompt:data.prompt,references:data.reference_versions?.map(item=>item.id)??shot.references});
  const ordered = compiled?.references.map(id=>assets.find(asset=>asset.id===id)) || [];
  const incompatible = current && (shot.seconds>current.limits[1] || ordered.length>current.limits[2] || current.requires_reference && !ordered.length);
  const options = assets.filter(item=>item.ready && item.approved).map(asset=>({
    value:assetMarker(asset).slice(1),label:asset.name+' · '+ASSET[asset.kind],
  }));
  const prepared = submitted || shot.prompt_ready || shot.prompt_edited;
  const showNew = data?.draft && display==='draft';
  const canEditDraft = showNew && canRegenerate;
  const unsaved = data?.draft && newText!==data.draft.prompt;
  const changed = compiled && compiled.prompt!==data.prompt;

  async function save(clear=false) {
    setError(null);
    const values = canEditDraft ? {draft_only:true,prompt:newText.trim()} : clear ? {} : {preset_id:draft.preset_id,resolution:draft.resolution,
      references:compiled.references,prompt:compiled.prompt.trim()===template?null:compiled.prompt.trim()};
    try {await onSave(url,{...values,revision:data.revision});}
    catch(failure) {setError(failure.message);}
  }

  return <Drawer open size="large" title={`第 ${episode} 集 · 镜头 ${shot.number}${shot.last_number?'–'+shot.last_number:''} · ${shot.title}`}
    mask={{closable:!editing&&!busy&&!unsaved}} keyboard={!editing&&!busy&&!unsaved} onClose={()=>{if(!busy)onClose();}}
    footer={<div className="drama-shot-footer">
      <Button disabled={busy} onClick={onClose}>返回</Button>
      {canRegenerate && shot.regenerable && <Button disabled={busy||editing||unsaved||changed}
        onClick={onRegenerate}>重新生成分镜提示词</Button>}
      {canRegenerate && shot.frames && data && !data.draft && <Button onClick={()=>{
        setNewText(data.prompt);setData({...data,draft:{direction:shot.direction,dialogue:shot.dialogue,prompt:data.prompt}});
      }}>编辑新版草稿</Button>}
      {canEditDraft && <Button type="primary" loading={busy}
        disabled={!unsaved||!newText.trim()||newText.length>PROMPT_LIMIT} onClick={()=>save()}>保存新版草稿</Button>}
      {editable && shot.video_override && <Button disabled={busy} onClick={()=>save(true)}>清除单段设置</Button>}
      {editable && <Button type="primary" loading={busy}
        disabled={!current||incompatible||!!compiled.error||!compiled.prompt.trim()||compiled.prompt.length>PROMPT_LIMIT}
        onClick={()=>save()}>保存本段设置</Button>}
    </div>}>
    <ImagePreviewProvider><div className="drama-shot-detail">
      {!data && !error && <Skeleton active/>}
      {data && <>
        <section>
          {shot.frames && <video className="drama-shot-player" controls playsInline preload="metadata"
            src={appPath(path+'/video?track='+track+'&version='+(take||shot.versions.selected))} onError={()=>setPlayError(true)}/>}
          {playError && <Alert type="error" showIcon title="当前镜头无法播放，请刷新后重试"/>}
          <Space wrap>
            {editable ? <>
              <Select aria-label="本段视频模型" style={{width:260,maxWidth:'100%'}} value={draft.preset_id}
                options={catalog.map(opt=>({value:opt.value,label:opt.label}))} disabled={busy}
                onChange={id=>{
                  const next = catalog.find(opt=>opt.value===id);
                  const defaults=compiled.prompt===template ? editorText(data.templates[next.family],data.reference_formats[next.family]) : {};
                  setDraft({...draft,...defaults,preset_id:id,resolution:next.resolutions[0]});
                }}/>
              <Select aria-label="本段分辨率" style={{minWidth:104}} value={draft.resolution} disabled={busy||!current}
                options={current?.resolutions.map(value=>({value,label:value}))}
                onChange={resolution=>setDraft({...draft,resolution})}/>
            </> : <Tag>{data.model || '未选择模型'} · {data.resolution}</Tag>}
            <span>{shot.seconds} 秒 · {ordered.length} 张参考图</span>
            {submitted && <Tag color={shot.frames?'success':'processing'}>{shot.frames?'已生成':'已提交'}</Tag>}
          </Space>
          {editable && incompatible && <Alert type="warning" showIcon title="时长或参考图数量与所选模型不匹配，请修改分镜或切换模型"/>}
          {editable && shot.prompt_stale && <Alert type="warning" showIcon title="分镜已修改，请核对提示词中的对白、时长和参考图"/>}
        </section>
        {data.draft && <Space orientation="vertical">
          <Segmented value={display} onChange={setDisplay} disabled={busy}
            options={[{label:'新版草稿',value:'draft'},{label:'原视频提示词',value:'original'}]}/>
          {showNew && <span className="form-hint">草稿仅修改下一次生成的提示词。生成新版本时使用当前核准图，原视频和提交记录保持不变。</span>}
        </Space>}
        <ReferencePanel key={showNew?'draft':'original'} assets={assets} ordered={ordered} format={format} base={base}
          versions={showNew?data.draft.versions:submitted?data.reference_versions:null}
          submitted={submitted&&!showNew} draft={editing||changed||showNew} shot={{...shot,...(showNew?data.draft:data)}}/>
        {!prepared ? <Alert type="info" showIcon title="分镜提示词待生成"
          description="在分集工作台按视频模型排段，核准段内参考图后生成提示词。在这里可预先指定视频模型。"/> :
        <section>
          <div className="pane-title">
            <h3>{showNew?'新版分镜提示词':'完整视频提示词'} {!showNew && shot.prompt_edited && <Tag>已修改</Tag>}</h3>
            {editable && <Space wrap>
              <Button size="small" disabled={busy} onClick={()=>setEditing(!editing)}>{editing?'查看提交预览':'编辑提示词'}</Button>
              {current && <Button size="small" disabled={busy} onClick={()=>setDraft({...draft,...editorText(template,format)})}>恢复默认提示词</Button>}
            </Space>}
          </div>
          {submitted && !showNew && <p className="form-hint">{data.submitted_prompt?'已记录提交提示词':'根据分镜还原，未保存原始提交文本'}</p>}
          {canEditDraft ? <div className="segment-prompt-editor">
            <Input.TextArea aria-label="新版分镜提示词" autoSize={{minRows:8,maxRows:18}} value={newText}
              readOnly={busy} onChange={event=>setNewText(event.target.value)}/>
            <div className="drama-prompt-count">{newText.length} / {PROMPT_LIMIT}</div>
          </div> : editable && editing ? <div className="segment-prompt-editor">
            <p className="form-hint">输入 @ 选择已核准的资产，删除同一资产的全部标记可解除绑定。提交时会按上方顺序转换成模型图片编号。</p>
            <Mentions prefix="@" split="" aria-label="完整视频提示词" options={options} readOnly={busy}
              autoSize={{minRows:8,maxRows:18}} value={draft.text} onChange={text=>setDraft({...draft,text})}
              filterOption={(query,opt)=>String(opt.label).toLowerCase().includes(query.toLowerCase())}/>
            <div className="drama-prompt-count">{compiled.prompt.length} / {PROMPT_LIMIT}</div>
          </div> : <pre className="drama-shot-prompt">{showNew?newText:compiled.prompt}</pre>}
          {data.previous_prompt && !submitted && <details className="source-shot-notes">
            <summary>查看重新生成前的提示词</summary><pre className="drama-shot-prompt">{data.previous_prompt}</pre>
          </details>}
          {compiled.error && <Alert type="error" showIcon title={compiled.error}/>}
          {editable && <p className="form-hint">单段设置优先于本集和整剧。保存后不会立即提交。自定义提示词切换模型时，请核对对白格式。</p>}
        </section>}
      </>}
      {error && <Alert type="error" showIcon title={error}/>}
    </div></ImagePreviewProvider>
  </Drawer>;
}
