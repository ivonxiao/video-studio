import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Button, Drawer, Empty, Input, InputNumber, Mentions, Modal, Popconfirm, Progress, Select, Space, Spin, Steps, Table, Tag, message } from 'antd';

import {ArrowRightOutlined, PlayCircleFilled, SettingOutlined, VideoCameraOutlined} from '@ant-design/icons';
import {AssetMergeLimit,AutoReviewLimits,defaultAssetMergeLimit,defaultAutoReview,LimitInput} from './attempts.jsx';
import Director from './director.jsx';
import ModelSettings from './model-settings.jsx';
import {ImagePreviewProvider,PreviewButton} from './image-preview.jsx';
import {marketLabel as version} from './market.js';
import {ImageFailureDetails,imageFailureTitle} from './image-failure.jsx';
import EpisodeTimeline from './episode-timeline.jsx';
import {useRecentResult} from './result-notice.js';
import {photoApprovalStep} from './asset-guidance.js';
import {appPath} from './app-path.js';

const stages = {
  queued: '待分析', preparing: '正在分析素材', prepared: '分镜已就绪',
  review: '已出片', visual: '正在转绘画面', assembling: '正在合并片段', dubbing: '正在生成声音', completed: '已出片',
};
const episodeReady=ep=>ep.stage==='review'||ep.stage==='completed';
function generationBlocker(run,episode) {
  if(!run.storyboard_current||!episode.jobs.length||episode.jobs.some(job=>!job.prompt)||
      !episode.clips.length||episode.source_shots_read!==episode.clips.length)return '分镜尚未准备完毕';
  const issues=(episode.dialogue_issue_details||[]).filter(issue=>issue.cause!=='duration');
  return issues.length?issues.length+' 处对白需要核对':'';
}
const clock = (s) => Math.floor(s / 60) + ':' + String(Math.floor(s % 60)).padStart(2, '0');
const active = (r) => ['queued', 'running'].includes(r.state);
function connectionAction(error,open){
  if(error.includes('配置对象存储'))return <Button onClick={()=>open('storage')}>配置对象存储</Button>;
  if(error.includes('配置视频接口'))return <Button onClick={()=>open('video')}>配置视频模型</Button>;
  return undefined;
}
const preparingStoryboard = run => run?.pipeline==='native_av'&&run.board?.released&&active(run)&&
  !run.video_confirmed&&!run.video_generation_active&&!run.redrawing_image&&!run.character_names_pending&&
  !run.analyzing_background&&!run.reparsing_evidence&&!run.reparsing_episodes&&!run.dialogue_plan_pending;
const versionOrigins={manual:'手动生成',batch:'整集或全剧生成',auto_rework:'历史自动返工'};
const guideLabel=guide=>guide?.kind==='h3_depth_aligned'?'深度按帧对齐':'普通深度参考';
const videoStatus = {waiting:'排队中', running:'生成中', failed:'生成失败',
  needs_services:'待配置模型', cancelled:'已中止'};
const videoOutcome = {failed:'生成失败', needs_services:'生成待配置', cancelled:'生成已中止'};
const needsAssetApproval = text => text?.startsWith('请先核准分镜引用的资产');

function assetForApprovalError(run,error){
  const name=needsAssetApproval(error)&&error.match(/资产「(.+)」/)?.[1];
  return name?Object.values(run.board.images).find(item=>item.name===name):null;
}

function StoryBackground({run,analyze,busy}){
  const fields={genre:'题材',period:'故事时代',environment:'城乡环境',place:'主要发生地'};
  const covered=run.background_episodes||0;
  if(!covered&&!run.agent?.inventory_complete)return null;
  return <section className="studio-card">
    <div className="pane-title"><h2>剧情背景</h2>
      {covered<run.episodes.length&&<Button size="small" onClick={analyze} loading={run.analyzing_background}
        disabled={busy||run.state!=='design'}>从已有记录补析背景</Button>}</div>
    <p>已分析 {covered} / {run.episodes.length} 集</p>
    {run.background_error&&<Alert type="error" showIcon title={run.background_error}/>}
    {covered>0&&<dl className="version-facts">{Object.entries(fields).map(([key,label])=>{
      const rows=run.story_summary?.[key]||[];
      return <div key={key}><dt>{label}</dt><dd>{rows.length?<details>
        <summary>{rows.map(row=>row.value).join('、')}</summary>
        {rows.map(row=><p key={row.value}><strong>{row.value}</strong><br/>{row.episodes.map(ep=>
          <span key={ep.position}>第 {ep.position} 集 · {ep.evidence}<br/></span>)}</p>)}
      </details>:'证据不足'}</dd></div>;
    })}</dl>}
  </section>;
}

function AssetImageProgress({run,current,generated,pending,designsReady,designsTotal,waitingBases,stopAction}){
  const {state,redrawing_image}=run;
  const working=active(run);
  const single=working&&!!redrawing_image;
  const imageCount=run.generating_asset_ids?.length||0;
  const generating=state==='running'&&imageCount>0;
  const designing=state==='running'&&designsReady<designsTotal;
  const total=generated+pending;
  const status=run.stop_requested?'中止中':state==='queued'?'已排队':state==='running'?(generating?'正在出图':designing?'正在准备设计稿':'处理中'):
    state==='cancelled'?'已中止':state==='failed'?'生成失败':state==='needs_services'?'等待配置模型':
    waitingBases?'等待核准基础形象':pending?'等待生成':'待核准定稿';
  const currentText=run.stop_requested?(current?'正在等待「'+current.name+'」的当前请求返回。':'正在保存进度。'):generating
    ?(imageCount>1?`正在生成 ${imageCount} 张图片`:(single?'正在重新生成':'正在生成')+'「'+current?.name+'」')
    :state==='queued'&&current?'下一张 · '+current.name
    :designing||single?'正在准备目标市场的文字设计稿。'
    :state==='running'?'正在处理图片任务。'
    :state==='design'&&waitingBases&&!pending?'当前阶段已出图，可以核准基础形象。':null;
  const queueCount=Math.max(0,pending-(generating&&!single?imageCount:0));
  return <section className="studio-card asset-progress" aria-label="资产图生成进度">
    <div className="pane-title">
      <h3>{run.redraw_batch_ids?.length?'所选资产转绘进度':'资产图生成进度'}</h3>
      <Space wrap><Tag color={working?'processing':state==='failed'?'error':'default'}>{status}</Tag>{stopAction}</Space>
    </div>
    {currentText&&<p className="asset-progress-current" role="status">{currentText}</p>}
    {!single&&designsTotal>0&&<>
      <div className="asset-progress-counts"><span>设计稿已完成 {designsReady} / {designsTotal} 项</span></div>
      <Progress className="asset-progress-bar" aria-label="当前阶段设计稿进度" showInfo={false}
        percent={Math.round(designsReady*100/designsTotal)} status={designing?'active':undefined}/>
    </>}
    {!single&&total>0&&<Progress className="asset-progress-bar" aria-label="当前阶段出图进度"
      percent={Math.round(generated*100/total)} showInfo={false}
      status={state==='failed'?'exception':working?'active':undefined}/>}
    <dl className="asset-progress-counts">
      {single?<>
        <div><dt>正在出图</dt><dd>{imageCount} 张</dd></div>
        <div><dt>重绘处理中</dt><dd>{run.active_redraw_ids?.length||1} 张</dd></div>
        <div><dt>排队重绘</dt><dd>{run.queued_redraw_ids?.length||0} 张</dd></div>
      </>:<>
        <div><dt>已出图</dt><dd>{generated} / {total} 张</dd></div>
        <div><dt>待出图</dt><dd>{queueCount} 张</dd></div>
        {run.queued_redraw_ids?.length>0&&<div><dt>排队重绘</dt><dd>{run.queued_redraw_ids.length} 张</dd></div>}
      </>}
      {waitingBases>0&&<div><dt>等基础形象核准后出图</dt><dd>{waitingBases} 张</dd></div>}
    </dl>
    {working&&<small>进度会自动更新。</small>}
  </section>;
}

function SegmentVersions({run,episode,job,path,act,busy,openVideoSettings,openAssets,notice}){
  const [dialog,setDialog]=useState(null);
  const [preview,setPreview]=useState(null);
  const [error,setError]=useState('');
  const base=path+'/'+run.id+'/episodes/'+episode.id+'/jobs/'+job.start+'/versions';
  const versions=job.versions?.items||[];
  const selected=job.versions?.selected;
  const selectedTake=versions.find(v=>v.id===selected);
  const recentResult=useRecentResult(selectedTake?.created);
  const matches=req=>req?.episode===episode.id&&req.start===job.start;
  const request=run.segment_requests?.find(matches);
  const status=job.video_status;
  const canManage=run.can_manage_video_versions;
  const canDeleteUnselected=run.can_delete_unselected_video_versions;
  const retry=request&&!active(run)&&['failed','needs_services'].includes(run.state);
  const allowed=run.storyboard_current&&job.prompt&&(canManage||run.video_generation_active)&&
    job.dialogue.every(c=>job.prompt.includes(c.text));
  const play=versions.find(v=>v.id===preview)||selectedTake||versions.at(-1);
  const number=versions.find(v=>v.id===dialog?.id)?.number;
  const generate=dialog?.action==='generate';
  const remove=dialog?.action==='delete';
  const assetIssue=assetForApprovalError(run,error||job.segment_error);
  const assetStep=photoApprovalStep(assetIssue,run.board.images);
  async function apply(){
    const url=generate?base:base+'/'+dialog.id+'/'+dialog.action;
    if(await act(url,{revision:dialog.revision},err=>setError(err.message))){
      if(generate)notice.info({content:`第 ${episode.position} 集第 ${episode.jobs.indexOf(job)+1} 段已加入生成队列`,duration:10});
      if(remove){
        if(preview===dialog.id)setPreview(null);
        notice.success({content:`已删除 V${number}`,duration:10});
      }
      setDialog(null);
    }
  }
  function confirm(action,id){setError('');setDialog({action,id,revision:run.board.revision});}
  return <section><div className="pane-title"><h3>分段视频</h3><Space>
    {status&&<Tag role="status" color={status==='running'?'processing':undefined}>{videoStatus[status]}</Tag>}
    {retry?<Button disabled={busy} onClick={()=>act(path+'/'+run.id+'/resume',{})}>继续本段任务</Button>:
      !status&&<Button disabled={busy||!allowed||run.stop_requested} onClick={()=>confirm('generate')}>
        {run.video_generation_active&&!status?'加入生成队列':versions.length?'重新生成本段':'生成本段视频'}</Button>}
  </Space></div>
    {job.segment_error&&<Alert type={assetIssue?.status==='approved'?'info':'error'}
      title={assetIssue?.status==='approved'?assetIssue.name+'已核准，可以重新生成本段。':job.segment_error}
      description={assetStep||undefined}
      action={needsAssetApproval(job.segment_error)?<Button onClick={()=>openAssets(job.segment_error)}>查看资产</Button>:
        connectionAction(job.segment_error,openVideoSettings)}/>}
    {!status&&!job.segment_error&&recentResult&&selectedTake?.origin&&<Alert type="success" showIcon
      title={<span role="status">本段已生成 V{selectedTake.number}</span>}/>}
    {play&&<><video key={play.id} className="studio-player" controls preload="metadata" src={base+'/'+play.id+'/file'}/>
      <p>预览 V{play.number} · {((play.frames||job.frames)/24).toFixed(2)} 秒 · {play.provider_model||play.model}
        {play.resolution&&' · 生成档位 '+play.resolution.toUpperCase()}
        {play.motion_guide&&' · '+guideLabel(play.motion_guide)}
        {play.h3_prompt_model&&' · 提示词优化 '+play.h3_prompt_model}</p>
      {play.references?.length>0&&<details key={play.id+'references'}><summary>查看此版本提交的参考图顺序</summary>
        <ul>{play.references.map(ref=><li key={ref.label}>{ref.label} · {ref.name}</li>)}</ul></details>}
      <details key={play.id+'prompt'}><summary>查看此版本的生成提示词</summary><pre style={{whiteSpace:'pre-wrap'}}>{play.prompt}</pre></details></>}
    {selectedTake&&(selectedTake.motion_guide?.instruction
      ?selectedTake.prompt.replace(selectedTake.motion_guide.instruction+'\n',''):selectedTake.prompt)!==job.prompt&&
      <p>当前提示词已有修改。重新生成本段后可预览修改效果。</p>}
    {versions.slice().reverse().map(v=><div key={v.id}><Space>
      <Button type="link" onClick={()=>setPreview(v.id)}>预览 V{v.number}</Button>
      <span>{new Date(v.created).toLocaleString()}</span>
      {versionOrigins[v.origin]&&<Tag>{versionOrigins[v.origin]}{v.rework_shot&&' · 镜头 '+v.rework_shot}</Tag>}
      {v.motion_guide&&<Tag>{guideLabel(v.motion_guide)}</Tag>}
      {selected===v.id?<Tag color="green">已选用</Tag>:<Button disabled={busy||!canManage} onClick={()=>confirm('use',v.id)}>选用</Button>}
      <Button type="link" danger disabled={busy||!(canManage||(canDeleteUnselected&&v.id!==selected))}
        onClick={()=>confirm('delete',v.id)}>删除 V{v.number}</Button>
    </Space></div>)}
    <Modal open={!!dialog} title={generate?'生成这个分段的视频？':remove?'删除分段视频 V'+number+'？':'选用 V'+number+'？'}
      okText={generate?(busy?'正在提交…':'生成本段'):remove?'删除版本':'选用版本'}
      okButtonProps={{danger:remove}} cancelText="取消" confirmLoading={busy}
      onCancel={()=>setDialog(null)} onOk={apply}>
      <p>{generate?'本段将按 '+run.generation_resolution?.toUpperCase()+' 生成有声视频，按实际调用计费。成功后自动选用新版本。':
        remove?(dialog.id===selected?(versions.length>1?'删除后将选用余下的最新版本。':'删除后本段将等待生成。'):'此操作会永久删除该版本的视频。'):
        '下次合成整集时将使用这个版本。'}</p>
      {error&&<Alert type="error" showIcon title={error} description={assetStep||undefined}
        action={needsAssetApproval(error)?<Button onClick={()=>openAssets(error)}>查看资产</Button>:
          connectionAction(error,tab=>{setDialog(null);openVideoSettings(tab);})}/>}</Modal></section>;
}

function SegmentReferenceImages({references,images,path,draft,updating}){
  const textAssets=(references.video_assets||[]).filter(asset=>asset.text_only);
  const title=draft?'草稿参考图顺序':'下次生成的参考图顺序';
  return <>
    <h3>{title}</h3>
    {updating?<p>草稿引用待核对</p>:references.reference_images?.length?<ol className="segment-reference-slots" aria-label={title}>
      {references.reference_images.map(ref=><li key={ref.label}>
        <strong>{ref.label}</strong>
        <span>{ref.name}</span>
        <Space wrap size="small">{ref.asset_ids.map(id=>{
          const item=images[id];
          if(!item)return null;
          const src=path+'/images/'+item.version;
          return <PreviewButton src={src} title={item.name} key={id} doubleClick>
            <img loading="lazy" src={src} alt={item.name}/>
          </PreviewButton>;
        })}</Space>
      </li>)}
    </ol>:<p>当前分段无参考图片。</p>}
    {!updating&&textAssets.length>0&&<p>文字参考　{textAssets.map(item=>item.name).join('、')}</p>}
  </>;
}

function SegmentPromptEditor({draft,onChange,images,shots,request,promptUrl,save,cancel,error,busy}){
  const input=useRef(null);
  const pendingText=useRef('');
  const caret=useRef(null);
  const [mentionError,setMentionError]=useState('');
  const updating=draft.text!==draft.validatedText;
  const options=Object.values(images).filter(item=>item.status==='approved'&&draft.assetMentions[item.id]).map(item=>{
    const exclusion=item.video_reference_exclusion;
    const textOnly=exclusion?.version===item.version&&exclusion?.description;
    return {value:'__prompt_asset_'+item.id+'__',label:draft.assetMentions[item.id].slice(1)+(textOnly?'（文字参考）':'')};
  });

  useEffect(()=>{
    if(caret.current===null)return;
    const area=input.current?.textarea;
    area?.focus({preventScroll:true});
    area?.setSelectionRange(caret.current,caret.current);
    caret.current=null;
  },[draft.text]);

  useEffect(()=>{
    if(!updating)return;
    const {text,revision}=draft;
    let cancelled=false;
    const timer=setTimeout(async()=>{
      try{
        const references=await request(promptUrl+'/preview','POST',{revision,prompt:text});
        if(!cancelled)onChange(current=>current?.text===text?{...current,references,validatedText:text}:current);
      }catch(err){
        if(!cancelled)setMentionError(err.message);
      }
    },220);
    return ()=>{cancelled=true;clearTimeout(timer);};
  },[draft.text,draft.revision,updating,promptUrl,request,onChange]);

  function shotAtEnd(text){
    const line=text.slice(text.lastIndexOf('\n')+1);
    const shot=Number(line.match(/^\s*镜头\s*(\d+)\s*(?:[（(][^）)\n]*[）)]\s*)?[：:]/u)?.[1]);
    return shots.includes(shot);
  }
  function updateText(text){
    if(/@__prompt_asset_[\da-f-]{36}__/i.test(text)){
      pendingText.current=text;
      return;
    }
    setMentionError('');
    onChange(current=>({...current,text}));
  }

  function selectAsset(option){
    const marker='@'+option.value;
    const choice=pendingText.current.indexOf(marker);
    if(choice<0)return;
    const before=pendingText.current.slice(0,choice);
    const after=pendingText.current.slice(choice+marker.length);
    pendingText.current='';
    if(!shotAtEnd(before))return;
    const asset=draft.assetMentions[option.value.slice('__prompt_asset_'.length,-2)];
    const start=before+asset;
    caret.current=start.length;
    updateText(start+after);
  }

  return <div className="segment-prompt-editor">
    <p>在对应镜头行增删 @资产。删掉该镜头里同一资产的全部 @引用，即可解除绑定。</p>
    <Mentions ref={input} prefix="@" split="" aria-label="分段视频提示词"
      autoSize={{minRows:10,maxRows:24}} value={draft.text} readOnly={busy}
      options={options} onChange={updateText} onSelect={selectAsset}
      validateSearch={text=>{
        const area=input.current?.textarea;
        return area&&shotAtEnd(area.value.slice(0,area.selectionStart))
          &&/^[^\s@，。；：、!?！？（）()]{0,64}$/u.test(text)&&!/^图片\d/u.test(text);
      }}
      filterOption={(query,option)=>String(option.label).toLowerCase().includes(query.toLowerCase())}/>
    {(mentionError||error)&&<Alert type="error" showIcon title={mentionError||error}/>}
    <Space>
      <Button type="primary" loading={busy} disabled={updating||!draft.text.trim()} onClick={save}>保存提示词</Button>
      <Button disabled={busy} onClick={cancel}>取消编辑</Button>
    </Space>
  </div>;
}

function ShotPlan({project,run,path,act,busy,request,openVideoSettings,episodeId,openEpisode,navigate,stopAction,openAsset}){
  const [chosenEpisode,setChosenEpisode]=useState(null);
  const [selected,setSelected]=useState(null);
  const [confirm,setConfirm]=useState(null);
  const [confirmError,setConfirmError]=useState('');
  const [restartRevision,setRestartRevision]=useState(null);
  const [restartError,setRestartError]=useState('');
  const [nameRevision,setNameRevision]=useState(null);
  const [nameError,setNameError]=useState('');
  const [edit,setEdit]=useState(null);
  const [reparseStates,setReparseStates]=useState({});
  const [saveError,setSaveError]=useState('');
  const [lineEdit,setLineEdit]=useState(null);
  const [dialogueFocus,setDialogueFocus]=useState(null);
  const [notice,noticeContext]=message.useMessage();
  const [sampleFps,setSampleFps]=useState(project.storyboard_sample_fps??null);
  const [savingFps,setSavingFps]=useState(false);
  const [fpsError,setFpsError]=useState('');
  useEffect(()=>{
    let active=true;
    request(appPath('/api/projects/'+project.id))
      .then(data=>{if(active)setSampleFps(data.storyboard_sample_fps??null);})
      .catch(error=>{if(active)setFpsError(error.message);});
    return ()=>{active=false;};
  },[project.id,request]);
  async function saveSampleFps(){
    setSavingFps(true);setFpsError('');
    try{
      await request(appPath('/api/projects/'+project.id+'/storyboard-sampling'),'PUT',
        {storyboard_sample_fps:sampleFps});
      notice.success({content:'已保存本剧分镜抽帧 FPS',duration:10});
    }catch(error){setFpsError(error.message);}
    finally{setSavingFps(false);}
  }
  const wasBulkGeneration=useRef(false);
  useEffect(()=>{
    if(wasBulkGeneration.current&&!run.video_generation_active&&!run.video_confirmed&&run.note){
      notice.success({content:run.note,duration:10});
    }
    wasBulkGeneration.current=run.video_generation_active&&!run.segment_mode;
  },[notice,run.video_confirmed,run.video_generation_active,run.segment_mode,run.note]);
  if(run?.pipeline!=='native_av')return null;
  const episode=run.episodes.find(ep=>ep.id===(episodeId||chosenEpisode))||run.episodes[0];
  const jobs=episode?.jobs||[];
  const total=run.episodes.reduce((n,ep)=>n+(ep.jobs||[]).length,0);
  const job=jobs[selected];
  const review=run.state==='storyboard_review';
  const canEditDialogue=job?.can_edit_references&&!run.segment_mode&&!run.video_generation_active;
  const chooseScope=review||run.state==='review'||run.state==='cancelled'&&run.video_confirmed&&!run.segment_request;
  const shotCount=run.episodes.reduce((n,e)=>n+e.clips.length,0);
  const sourceReady=shotCount>0 && run.source_shots_read===shotCount;
  const preparing=preparingStoryboard(run);
  const issues=episode?.dialogue_issue_details||[];
  const durationWarnings=issues.filter(issue=>issue.cause==='duration');
  const segmentsWithIssues=[...new Set(issues.flatMap(issue=>issue.segment?[issue.segment]:[]))];
  const mismatchedSegments=new Set(issues.filter(issue=>issue.cause==='prompt').map(issue=>issue.segment));
  const selectedDialogueIssues=issues.filter(issue=>issue.cause==='prompt'&&issue.segment===selected+1);
  const pending=run.episodes.filter(ep=>ep.stage!=='completed');
  const currentBlocker=episode?generationBlocker(run,episode):'分镜尚未准备完毕';
  const otherBlockers=pending.filter(ep=>ep.id!==episode?.id).map(ep=>({episode:ep,reason:generationBlocker(run,ep)}))
    .filter(entry=>entry.reason);
  const episodeNeedsVideo=!jobs.length||jobs.some(job=>job.needs_video_generation);
  const episodeHasVersions=jobs.length>0&&jobs.every(job=>job.versions?.selected);
  const regenerateEpisode=episodeHasVersions&&!episodeNeedsVideo;
  const seriesNeedsVideo=pending.some(ep=>!ep.jobs.length||ep.jobs.some(job=>job.needs_video_generation));
  const seriesBlocked=otherBlockers.length>0||episode?.stage!=='completed'&&!!currentBlocker;
  const scopedEpisode=run.episodes.find(ep=>ep.id===run.video_episode_id);
  const generationScope=scopedEpisode?'第 '+scopedEpisode.position+' 集':'全剧';
  const generationOutcome=run.video_confirmed&&!run.video_generation_active&&videoOutcome[run.state];
  const failedAsset=assetForApprovalError(run,run.note);
  const failedAssetResolved=failedAsset?.status==='approved';
  const failedAssetStep=photoApprovalStep(failedAsset,run.board.images);
  const rejectedAsset=assetForApprovalError(run,confirmError);
  const resolution=run.generation_resolution?.toUpperCase();
  const generationSummary=confirm&&[
    !confirm.id&&`处理剩余 ${pending.length} 集`,
    confirm.newCount>0&&`生成 ${confirm.newCount} 段${resolution?`（${resolution}）`:''}`,
    confirm.resumeCount>0&&`继续 ${confirm.resumeCount} 段`,
    confirm.reusedCount>0&&`复用 ${confirm.reusedCount} 段`,
  ].filter(Boolean).join('，');
  const generationJobs=run.episodes.flatMap(ep=>ep.jobs);
  const runningCount=generationJobs.filter(job=>job.video_status==='running').length;
  const waitingCount=generationJobs.filter(job=>job.video_status==='waiting').length;
  const assemblingVideo=run.video_generation_active&&!run.segment_mode&&!runningCount&&!waitingCount&&!run.video_preparing_references;
  const promptUrl=job&&path+'/'+run.id+'/episodes/'+episode.id+'/jobs/'+job.start+'/prompt';
  const reparseKey=job&&episode.id+'/'+job.start;
  const reparseState=reparseStates[reparseKey];
  const reparsing=!!reparseState?.pending;
  function reparseStoryboard(){
    const key=reparseKey;
    setReparseStates(values=>({...values,[key]:{pending:true}}));
    void act(promptUrl.replace(/\/prompt$/,'/reparse-storyboard'),{revision:run.board.revision},
      error=>setReparseStates(values=>({...values,[key]:{error:error.message}})),
      {background:true}).then(saved=>{
        if(saved){
          setReparseStates(values=>({...values,[key]:null}));
          notice.success({content:`第 ${episode.position} 集第 ${selected+1} 段分镜已重新解析`,duration:10});
        }
      });
  }

  function openAssetIssue(error){
    openAsset(assetForApprovalError(run,error)?.id);
  }
  function confirmGeneration(target,regenerate=false){
    setConfirmError('');
    const selectedJobs=(target?[target]:pending).flatMap(ep=>ep.jobs);
    const newCount=regenerate?selectedJobs.length:selectedJobs.filter(j=>j.needs_video_generation&&!j.video_task_submitted).length;
    const resumeCount=regenerate?0:selectedJobs.filter(j=>j.needs_video_generation&&j.video_task_submitted).length;
    setConfirm({id:target?.id,label:target?'第 '+target.position+' 集':'全剧',revision:run.board.revision,
      regenerate,newCount,resumeCount,reusedCount:selectedJobs.length-newCount-resumeCount});
  }
  function selectEpisode(id){
    if(episodeId)openEpisode(id);
    else setChosenEpisode(id);
    setSelected(null);
    setLineEdit(null);
    setDialogueFocus(null);
  }
  function openDialogueSegment(segment){
    const target=jobs[segment-1];
    const editPrompt=mismatchedSegments.has(segment)&&target.can_edit_references;
    setSaveError('');
    setSelected(segment-1);
    setLineEdit(null);
    setDialogueFocus(editPrompt?'segment-video-prompt':'segment-dialogue');
    if(editPrompt)void openPrompt(target);
  }
  async function openPrompt(target=job){
    setSaveError('');
    setEdit({loading:true});
    try{
      const draft=await request(path+'/'+run.id+'/episodes/'+episode.id+'/jobs/'+target.start+'/prompt');
      setEdit({text:draft.prompt,validatedText:draft.prompt,revision:draft.revision,
        references:draft.references,assetMentions:draft.asset_mentions});
    }catch(err){
      setSaveError(err.message);
      setEdit(null);
    }
  }
  async function savePrompt(){
    setSaveError('');
    const saved=await act(promptUrl,
      {revision:edit.revision,prompt:edit.text,editable_body:true,sync_shot_references:true,
        reference_layout:edit.references.layout},err=>setSaveError(err.message));
    if(saved){
      setEdit(null);
      notice.success({content:'提示词已保存，已重新核对本段对白',duration:10});
    }
  }
  const modelControls=<Space wrap><span>视频模型 <strong>{run.video_model_label||'待配置'}</strong></span>
      <Button size="small" icon={<SettingOutlined/>} onClick={openVideoSettings}>制作模型</Button>
      <label>生成分辨率　<Select aria-label="生成分辨率" value={run.generation_resolution}
        disabled={busy||!!run.segment_request||!['design','needs_model','needs_services','storyboard_review','review','final_review','completed'].includes(run.state)}
        options={(run.resolution_options||[]).map(value=>({value,label:value.toUpperCase()}))}
        onChange={resolution=>act(path+'/'+run.id+'/video-resolution',{resolution,revision:run.board.revision})}/></label></Space>;
  const samplingControls=<Space wrap>
      <label htmlFor="storyboard-sample-fps">本剧分镜抽帧 FPS</label>
      <InputNumber id="storyboard-sample-fps" min={1} max={12} step={0.5} value={sampleFps}
        placeholder="默认约 1.54" style={{width:128}} disabled={savingFps} onChange={setSampleFps}/>
      <Button loading={savingFps} disabled={busy} onClick={saveSampleFps}>保存抽帧设置</Button>
  </Space>;
  return <section id="shot-plan" className="studio-card stage-card">
    {noticeContext}
    <div className="pane-title"><h2>{episodeId?'第 '+episode.position+' 集':'分镜与提示词'}</h2>
      {episodeId?<Button type="link" className="episode-back" onClick={()=>navigate('delivery')}>返回分集交付</Button>:modelControls}</div>
    {run.character_names_pending&&<Alert showIcon type={active(run)?'info':'warning'}
      title={active(run)?'正在统一本地化人名和台词':'人名本地化待继续'} description={run.note}
      action={active(run)?stopAction:<Button size="small" loading={busy}
        onClick={()=>act(path+'/'+run.id+'/resume',{})}>继续人名本地化</Button>}/>}
    {run.video_generation_active&&<Alert type="info" showIcon
      title={<span role="status">{run.stop_requested?'正在中止生成':run.state==='queued'?'生成已排队':
        assemblingVideo?'正在拼接成片':run.video_preparing_references?'正在准备 '+run.video_preparing_references+' 张视频参考图':
        '生成中 '+runningCount+' 段 · 排队 '+waitingCount+' 段'}</span>}
      description={run.segment_mode?'分段视频生成':generationScope}
      action={stopAction}/>}
    {generationOutcome&&<Alert type={failedAssetResolved?'info':run.state==='failed'?'error':'warning'} showIcon
      title={generationScope+' · '+(failedAssetResolved?'可以继续生成':generationOutcome)}
      description={failedAssetResolved?failedAsset.name+'已核准。':
        <>{run.note}{failedAssetStep&&<div>{failedAssetStep}</div>}</>}
      action={<Space wrap>
        {needsAssetApproval(run.note)&&!failedAssetResolved&&<Button size="small" type="primary" onClick={()=>openAssetIssue(run.note)}>
          {failedAsset?'处理'+failedAsset.name:'查看资产'}</Button>}
        {run.state==='needs_services'&&<Button size="small" onClick={openVideoSettings}>配置视频模型</Button>}
        {['failed','needs_services'].includes(run.state)&&(!failedAsset||failedAssetResolved)&&<Button size="small" loading={busy}
          onClick={()=>act(path+'/'+run.id+'/resume',{})}>继续生成</Button>}
      </Space>}/>}
    {!total&&<div className="storyboard-toolbar-row">{samplingControls}</div>}
    {fpsError&&<Alert type="error" showIcon title={fpsError}/>}
    {preparing?<Alert type="info" showIcon
      title={sourceReady?'正在整理分镜提示词':'正在解析分镜 · '+(run.source_shots_read||0)+' / '+shotCount+' 个镜头'}
      action={stopAction}/>:
      shotCount>0&&(!sourceReady||!run.storyboard_current||!total)&&<div className="storyboard-toolbar-row">
        <p>{run.board?.released?'逐镜原片记录 '+(run.source_shots_read||0)+' / '+shotCount:'核准资产后可解析分镜。'}</p>
        <Button disabled={busy||!run.restart_options?.prepare_storyboard}
          onClick={()=>act(path+'/'+run.id+'/agent',{action:'read_source_shots',revision:run.board.revision})}>解析分镜</Button>
      </div>}
    {total?<><div className="storyboard-toolbar-row"><Space wrap><Select aria-label="查看分集分镜" value={episode.id} onChange={selectEpisode}
      options={run.episodes.map(ep=>({value:ep.id,label:'第 '+ep.position+' 集'}))}/>
      <span>{episode.clips.length} 个原片镜头 · {jobs.length} 个分段</span>
    </Space></div>
    <div className="storyboard-toolbar-row"><Space wrap>
      {!episodeId&&<Button disabled={!jobs.length} onClick={()=>openEpisode(episode.id)}>打开本集工作台</Button>}
      {run.can_localize_character_names&&<Button disabled={busy} onClick={()=>{
        setNameError('');setNameRevision(run.board.revision);
      }}>本地化角色人名</Button>}
      {run.board?.released&&<Button disabled={busy||!run.restart_options?.storyboard} onClick={()=>{
        setRestartError('');setRestartRevision(run.board.revision);
      }}>重新解析全剧分镜</Button>}
      {regenerateEpisode?<Button type="primary" disabled={busy||!run.can_manage_video_versions||!!currentBlocker}
        onClick={()=>confirmGeneration(episode,true)}>重新生成本集</Button>:
        episodeNeedsVideo&&
        <Button type="primary" disabled={busy||!chooseScope||!!currentBlocker} onClick={()=>confirmGeneration(episode)}>
          {episodeHasVersions?'继续生成本集':'生成本集'}</Button>}
      {seriesNeedsVideo&&<Button disabled={busy||!chooseScope||seriesBlocked} onClick={()=>confirmGeneration()}>
          生成全剧</Button>}
      {samplingControls}
    </Space></div>
      <>
        {!preparing&&!chooseScope&&!run.can_manage_video_versions&&<p className="production-caption">{active(run)?'当前任务结束后可提交整集或全剧生成。':'分镜准备完毕后可提交生成。'}</p>}
        {(chooseScope||run.can_manage_video_versions)&&(currentBlocker||durationWarnings.length>0)&&<div className="production-caption">
          {currentBlocker&&<strong>第 {episode.position} 集 · {currentBlocker}</strong>}
          {durationWarnings.length>0&&<Tag color="orange">{durationWarnings.length} 处对白预计超时 · 仅提醒</Tag>}
          <Space wrap size="small">{segmentsWithIssues.map(segment=><Button key={segment} type="link" size="small"
            onClick={()=>openDialogueSegment(segment)}>{mismatchedSegments.has(segment)?'修正':'查看'}第 {segment} 段对白</Button>)}</Space>
          {issues.some(issue=>!issue.segment)&&<p>{issues.find(issue=>!issue.segment).message}</p>}
        </div>}
        {seriesNeedsVideo&&chooseScope&&otherBlockers.length>0&&<div className="production-caption">
          <strong>生成全剧前需处理</strong><Space wrap size="small">{otherBlockers.map(({episode:blocked,reason})=>
            <Button key={blocked.id} type="link" size="small" onClick={()=>selectEpisode(blocked.id)}>
              第 {blocked.position} 集 · {reason}</Button>)}</Space>
        </div>}
      </>
      {episodeId&&<EpisodeTimeline key={episode.id} episode={episode} run={run} path={path} request={request} openSegment={setSelected}/>}
      {episodeId&&<details className="episode-model-settings"><summary>视频模型与分辨率</summary>
        {modelControls}</details>}
      {!run.dialogue_ready&&<p>当前为预估分段，台词准备好后会按对白边界更新。</p>}
      <div id="shot-plan-segments"><Table key={episode.id} size="small" rowKey="start" dataSource={jobs} scroll={{x:560}} pagination={{pageSize:6,hideOnSinglePage:true}}
        columns={[{title:'分段',render:(_,j)=>jobs.indexOf(j)+1},{title:'原片镜头',render:(_,j)=>j.shots.map(i=>i+1).join('、')},
        {title:'原片区间',render:(_,j)=>(j.start/24).toFixed(2)+'–'+((j.start+j.frames)/24).toFixed(2)+' 秒'},
        {title:'生成时长',render:(_,j)=>j.duration+' 秒'},{title:'视频',render:(_,j)=>videoStatus[j.video_status]||
          (j.versions?.items?.length?j.versions.items.length+' 个版本':'待生成')},{title:'内容',render:(_,j)=><Button type="link" onClick={()=>setSelected(jobs.indexOf(j))}>
          {j.prompt?'分段视频与提示词':'查看分段'}</Button>}]}/></div>
      {episodeId&&chooseScope&&<Button onClick={openVideoSettings}>制作模型</Button>}
      <Modal open={nameRevision!==null} title="本地化全剧角色人名" okText="开始本地化"
        cancelText="取消" confirmLoading={busy} onCancel={()=>setNameRevision(null)}
        onOk={async()=>{
          const started=await act(path+'/'+run.id+'/agent',{action:'localize_character_names',revision:nameRevision},
            err=>setNameError(err.message));
          if(started)setNameRevision(null);
        }}>
        <p>按目标市场为角色和只在对白中被提及的人取名，统一更新台词和视频提示词。新名字用于后续生成，已有视频版本仍可查看。</p>
        {nameError&&<Alert type="error" showIcon title={nameError}/>}
      </Modal>
      <Modal open={restartRevision!==null} title="确认重新解析全剧分镜" okText="确认清空并重新解析"
        cancelText="取消" confirmLoading={busy} okButtonProps={{danger:true,disabled:!run.restart_options?.storyboard}}
        onCancel={()=>setRestartRevision(null)} onOk={async()=>{
          const restarted=await act(path+'/'+run.id+'/agent',
            {action:'restart_storyboard',revision:restartRevision,reset_downstream:true},
            err=>setRestartError(err.message));
          if(restarted){setRestartRevision(null);setSelected(null);}
        }}>
        <Alert showIcon type="warning" title="将清空全剧分镜、提示词和视频"
          description="手工修改的提示词、所有视频版本和合成成片都会丢失，无法恢复。已上传的原片、资产定稿和台词保留。"/>
        <p>将重新读取原片镜头并编排分镜，视觉模型按接口计费。</p>
        {restartError&&<Alert type="error" showIcon title={restartError}/>}
      </Modal>
      <Modal open={!!confirm} title={(confirm?.regenerate?'重新生成':'生成')+(confirm?.label||'')+'？'}
        okText={busy?'正在提交…':confirm?.regenerate?'重新生成':'开始生成'}
        cancelText="继续审阅" confirmLoading={busy} onCancel={()=>setConfirm(null)} onOk={async()=>{
          const started=await act(path+'/'+run.id+'/agent',{
            action:confirm.regenerate?'regenerate_episode':'confirm_storyboard',revision:confirm.revision,episode_ids:confirm.id?[confirm.id]:[],
          },err=>setConfirmError(err.message));
          if(started){
            notice.info({content:confirm.label+'已提交生成',duration:10});
            setConfirm(null);
          }
        }}>
        {generationSummary&&<p>{generationSummary}</p>}
        {confirmError&&<Alert type="error" showIcon title={confirmError}
          description={photoApprovalStep(rejectedAsset,run.board.images)||undefined}
          action={needsAssetApproval(confirmError)?<Button onClick={()=>openAssetIssue(confirmError)}>{rejectedAsset?'处理'+rejectedAsset.name:'查看资产'}</Button>:
            connectionAction(confirmError,tab=>{setConfirm(null);openVideoSettings(tab);})}/>}
      </Modal>
      <Drawer open={!!job} onClose={()=>{if(!edit&&!lineEdit){setSelected(null);setDialogueFocus(null);}}}
        afterOpenChange={open=>{
          if(open&&dialogueFocus){
            const section=document.getElementById(dialogueFocus);
            section?.scrollIntoView({block:'start'});
            section?.focus({preventScroll:true});
          }
        }}
        closable={!edit&&!lineEdit} keyboard={!edit&&!lineEdit} size="large" title={'第 '+episode.position+' 集 · 分段 '+(Number(selected)+1)}>
        {job&&<><SegmentVersions key={episode.id+job.start} run={run} episode={episode} job={job} path={path} act={act}
          busy={busy||reparsing||!!edit||!!lineEdit} openVideoSettings={openVideoSettings} openAssets={openAssetIssue} notice={notice}/>
          <SegmentReferenceImages references={edit?.references||job} images={run.board.images} path={path+'/'+run.id}
            draft={!!edit?.references} updating={!!edit?.references&&edit.text!==edit.validatedText}/>
          {job.source_shots?.length>0&&<details className="source-shot-notes"><summary>原片动作、拍摄与识别引用</summary>
            {job.source_shots.map(s=><section key={s.shot+'-'+s.source_seconds[0]}>
              <strong>镜头 {s.shot} · 原片 {s.source_seconds.join('–')} 秒 · 本段 {s.segment_seconds.join('–')} 秒</strong>
              <p>{[s.opening,s.change,s.closing].filter(Boolean).join(' → ')}</p><p>拍摄　{s.camera}</p>
              <Space wrap size="small"><span>原片识别引用</span>{s.source_asset_ids?.length?s.source_asset_ids.map(id=>{
                const image=run.board.images[id];
                return image&&<Tag key={id}><PreviewButton
                  src={path+'/'+run.id+'/images/'+image.version} title={image.name} text doubleClick>{image.name}</PreviewButton></Tag>;
              }):<span>无</span>}</Space>
            </section>)}
          </details>}
          <h3 id="segment-dialogue" tabIndex={-1}>分段台词</h3>{job.dialogue?.length?job.dialogue.map((line,i)=><div key={i}>
            {line.dialogue_window?.first&&<p>
              对白窗口 {line.dialogue_window.at}–{line.dialogue_window.finish_by} 秒
              {' · '}{line.dialogue_window.line_count} 句预计 {line.dialogue_window.seconds.toFixed(1)} 秒
              {' · '}可用 {line.dialogue_window.available_seconds.toFixed(1)} 秒
              {!line.dialogue_window.fits&&<>　<Tag color="orange">预计超时</Tag></>}</p>}
            <strong>原片 {line.start.toFixed(2)}–{line.end.toFixed(2)} 秒 · {line.speaker}</strong>
            <p>原文　{line.source_text||'未记录'}</p><p>译文　{line.text}</p>
            {!line.dialogue_window&&line.speech_fit&&<p>预计对白 {line.speech_fit.seconds.toFixed(1)} 秒
              {' · '}可用 {(line.speech_fit.available_seconds??line.timing?.screen_seconds)?.toFixed(1)} 秒
              {!line.speech_fit.fits&&<>　<Tag color="orange">预计超时</Tag></>}</p>}
            {canEditDialogue&&(lineEdit?.index===line.line_index?<div>
              <Input.TextArea aria-label="修改目标语言台词" value={lineEdit.text} onChange={event=>setLineEdit({...lineEdit,text:event.target.value})}/>
              <Space><Button disabled={busy||!lineEdit.text.trim()} onClick={async()=>{
                const saved=await act(path+'/'+run.id+'/episodes/'+episode.id+'/lines/'+line.line_index,
                  {text:lineEdit.text,revision:lineEdit.revision},err=>setSaveError(err.message));
                if(saved){
                  setLineEdit(null);
                  notice.success({content:'台词和提示词已更新',duration:10});
                }
              }}>保存台词</Button><Button onClick={()=>setLineEdit(null)}>取消</Button></Space>
              {saveError&&<Alert type="error" title={saveError}/>}</div>:<Button type="link" disabled={!!lineEdit||!!edit} onClick={()=>{
                setSaveError('');setLineEdit({index:line.line_index,text:line.text,revision:run.board.revision});
              }}>修改台词</Button>)}
            {!line.dialogue_window&&line.timing&&<p>生成段内 {line.timing.at}–{line.timing.finish_by} 秒 · 成片可用 {line.timing.screen_seconds} 秒 · 折算 {line.timing.characters_per_second} 字符/秒
              {line.timing.crosses_cut&&<Tag color="orange">原句跨分段，整句安排在本段</Tag>}</p>}</div>):<p>{run.dialogue_ready?'本段无台词':'等待台词解析'}</p>}
          <div id="segment-video-prompt" tabIndex={-1} className="pane-title"><h3>完整视频提示词 {job.prompt_edited&&<Tag>已修改</Tag>}</h3>
            {job.can_edit_references&&!edit&&<Space>
              <Button disabled={busy||reparsing||!!lineEdit} onClick={()=>openPrompt()}>编辑提示词</Button>
              <Popconfirm title="重新解析本段分镜？" description="重新分析本段原片镜头，并用新提示词覆盖本段现有提示词（包括手动修改）。已有视频版本会保留。"
                key={reparseKey} okText="重新解析" cancelText="取消" disabled={busy||reparsing||!!lineEdit}
                onConfirm={reparseStoryboard}>
                <Button disabled={busy||reparsing||!!lineEdit} loading={reparsing}>重新解析本段分镜</Button>
              </Popconfirm>
            </Space>}</div>
          {reparseState?.error&&<Alert type="error" showIcon title={reparseState.error}/>}
          {selectedDialogueIssues.length>0&&<Alert showIcon type="warning" title="本段对白需要对应提示词"
            description={<><ul>{selectedDialogueIssues.map(issue=><li key={issue.line_index}>{issue.message}</li>)}</ul>
              <p>按说话顺序将每句对白写在引号内，保存时会同步更新台词。</p></>}/>}
          {edit?.loading?<Spin aria-label="加载提示词"/>:edit?
            <SegmentPromptEditor draft={edit} onChange={setEdit} images={run.board.images} shots={job.shots.map(index=>index+1)}
              request={request} promptUrl={promptUrl} save={savePrompt} cancel={()=>setEdit(null)}
              error={saveError} busy={busy}/>:
            <>{saveError&&!lineEdit&&<Alert type="error" showIcon title={saveError}/>}
              {job.prompt?<pre style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{job.prompt}</pre>:<p>完成资产定稿和台词准备后显示。</p>}</>}</>}
      </Drawer></>:<p>完成视觉解析后显示原片镜头与分段。</p>}</section>;
}

function ModelFailureNotice({failure,openModel}){
  const info=[
    ['环节',failure.stage],['失败位置',failure.location],['模型',failure.model],
    ['协议',failure.protocol],['本次视频数',failure.videos||undefined],['最大输出 tokens',failure.token_limit],['格式重试次数',failure.validation_retries],['服务重试次数',failure.server_retries],['本次图片数',failure.images],['接口错误码',failure.code],['请求 ID',failure.request_id],
  ].filter(([,v])=>v!==undefined&&v!==null&&v!=='');
  return <Alert showIcon type="error" title={failure.title} description={<div className="model-failure">
    <p>{failure.detail}</p>
    <dl>{info.map(([label,value])=><div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    <p>{failure.hint}</p>
    <Button size="small" onClick={()=>openModel()}>检查视觉模型配置</Button>
  </div>}/>;
}

function Episodes({ run, path, openEpisode }) {
  const [preview, setPreview] = useState(null);
  const [playError, setPlayError] = useState(false);
  const file = (ep) => path + '/' + run.id + '/episodes/' + ep.id + '/file';
  return <>
    <ol className="production-episodes">
      {run.episodes.map((ep) => <li key={ep.id}>
        <div className="production-row"><strong>第 {ep.position} 集</strong>
          <span className="production-name">{ep.filename}</span>
          <span>{ep.stage==='prepared'&&!ep.jobs?.length?'待解析分镜':stages[ep.stage]}</span>
          {run.pipeline==='native_av'&&ep.jobs?.length>0&&
            <Button size="small" onClick={()=>openEpisode(ep.id)}>打开时间线</Button>}
          {(run.pipeline==='native_av'?episodeReady(ep):ep.stage==='completed')&&<Space wrap>
            <Button size="small" onClick={() => {setPreview(ep); setPlayError(false);}}>播放成片</Button>
            <Button size="small" href={file(ep) + '?download=1'} download>下载 MP4</Button>
          </Space>}
        </div>
        {run.pipeline!=='native_av'&&ep.clips.length > 0 && <details className="production-shots"><summary>
          已转绘 {ep.clips.filter((c) => c.done).length} / {ep.clips.length} 个片段
          {ep.audio === false && ' · 原集无音轨'}
        </summary><ol>{ep.clips.map((c, i) => <li key={i}>片段 {i + 1} · {clock(c.start)} – {clock(c.end)}
          {' · '}{c.done?'已完成':'待完成'}</li>)}</ol></details>}
      </li>)}
    </ol>
    <Drawer open={!!preview} onClose={() => setPreview(null)} size="large" title={preview && '第 ' + preview.position + ' 集 · ' + version(run)}>
      {preview && <><video controls autoPlay className="studio-player" src={file(preview)} onError={() => setPlayError(true)} />
        {playError && <Alert showIcon type="warning" title="浏览器未能播放成片，可下载 MP4 查看。" />}
        <Button href={file(preview) + '?download=1'} download>下载 MP4</Button></>}
    </Drawer>
  </>;
}

export default function Production({ project, request, uploading, dirty, beginRef, view, episodeRoute, navigate, openModel }) {
  const path = appPath('/api/projects/' + project.id + '/productions');
  const [runs, setRuns] = useState(null);
  const [selected, setSelected] = useState(null);
  const [requestedAsset,setRequestedAsset] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [settings, setSettings] = useState(false);
  const [confirmImageResume,setConfirmImageResume]=useState(false);
  const [confirmStop,setConfirmStop]=useState(false);
  const [source,setSource]=useState(null);
  const [commissionOpen,setCommissionOpen]=useState(false);
  const [brief,setBrief]=useState('');
  const [limit,setLimit]=useState(3);
  const [assetMergeLimit,setAssetMergeLimit]=useState(defaultAssetMergeLimit);
  const [autoReviewLimits,setAutoReviewLimits]=useState(defaultAutoReview);
  const [editLimit,setEditLimit]=useState(null);
  const [limitError,setLimitError]=useState('');
  const [notice,noticeContext]=message.useMessage();
  const sequence = useRef(0);
  const mounted = useRef(true);
  const load = useCallback(async () => {
    const n = ++sequence.current;
    try {
      const data = await request(path);
      if (n === sequence.current && mounted.current) {
        setRuns(data); setError('');
        return true;
      }
    } catch (e) {if (n === sequence.current && mounted.current) setError(e.message);}
    return false;
  }, [path, request]);
  useEffect(() => { mounted.current = true; void load(); return () => {mounted.current = false; sequence.current++;}; }, [load]);
  const polling = runs?.some(active);
  useEffect(() => {
    if (!polling) return;
    const timer = setInterval(load, 1800);
    return () => clearInterval(timer);
  }, [load, polling]);
  const direction = project.market_directions?.[project.country + '/' + project.locale] || {};
  const match = runs?.find((r) => r.pipeline!=='archived' && r.country === project.country && r.locale === project.locale &&
    r.board && r.art_direction && ['characters','settings','props'].every((k) => r.art_direction[k] === (direction[k] || '')) &&
    r.episodes.length === project.videos.length && r.episodes.every((ep, i) => ep.id === project.videos[i].id));
  const run = episodeRoute?runs?.find(r=>r.id===episodeRoute.run):runs?.find((r) => r.id === selected) || match;
  const openEpisode=id=>{
    setSelected(run.id);
    navigate('delivery/'+run.id+'/'+id);
  };
  const runId=run?.id;
  const refreshDesign=useCallback(()=>{
    if(runId)setSelected(runId);
    return load();
  },[runId,load]);
  const ready = !!(project.videos.length && project.country && project.locale && !uploading && !dirty);
  async function act(url, body, onError, {background=false}={}) {
    if(!background){setBusy(true);setError('');}
    try {
      const next = await request(url, 'POST', body);
      sequence.current++;
      if (mounted.current) {
        setRuns((old) => [next, ...(old || []).filter((r) => r.id !== next.id)]);
        if(!background)setSelected(next.id);

      }
      return true;
    } catch (e) {
      if(onError)await onError(e);
      else setError(e.message);
      return false;
    }
    finally { if(!background)setBusy(false); }
  }
  async function applyVideoModel(model){
    let failure;
    const saved=await act(path+'/'+run.id+'/video-model',{
      family:model.family,preset_id:model.preset_id,revision:run.board.revision,
    },error=>{failure=error;});
    if(!saved)throw failure;
  }
  useEffect(() => {
    beginRef.current = async (limit,auto_character_review,asset_merge_request_limit) => {
      navigate('overview');
      return await act(path,{vision:true,brief:'',max_attempts:limit,auto_character_review,asset_merge_request_limit});
    };
    return () => { beginRef.current = null; };
  });
  const resume = (body = {}) => act(path + '/' + run.id + '/resume', body);
  const missing = run?.state === 'needs_services' ? (run.missing || []) : [];
  const needsSpeech = missing.length === 1 && missing[0] === 'speech';
  const isCurrent = run && run.id === match?.id;
  const done = run?.episodes.filter(ep=>run.pipeline==='native_av'?episodeReady(ep):ep.stage==='completed').length;
  const phase=run?.agent?.phase;
  const shots=run?.episodes.reduce((n,e)=>n+e.clips.length,0)||0;
  const rendered=run?.episodes.reduce((n,e)=>n+e.clips.filter(c=>c.done).length,0)||0;
  const art=Object.values(run?.board?.images || {});
  const readyArt=art.filter(i=>['approved','ready'].includes(i.status));
  const provisional=run?.agent?.inventory_stage==='episodes';
  const assetCount=(provisional?run.agent_preview:run?.agent?.assets)?.length||0;
  const pendingAssetCount=run?.pending_asset_evidence?.length||0;
  const canShowAssets=run?.board && (provisional || assetCount>0 || pendingAssetCount>0 || art.length>0 ||
    ['design','review','completed','final_review'].includes(run.state));
  const hasInputs=!!(project.country&&project.locale&&project.videos.length);
  const stage=!run?0:run.state==='completed'?4:['review','final_review'].includes(run.state)?3:
    run.board?.released?2:['plan','identities','art'].includes(phase)||art.length?1:0;
  const waiting=active(run||{});
  const imageFailure=run?.image_failure;
  const batchIds=new Set(run?.redraw_batch_ids);
  const batchArt=batchIds.size?art.filter(i=>batchIds.has(i.id)):art;
  const pendingArt=batchArt.filter(i=>i.status==='pending').sort((a,b)=>Number(!!a.is_photo)-Number(!!b.is_photo));
  const generatedArt=batchArt.filter(i=>['approved','ready'].includes(i.status));
  const validDesign=i=>i.localized_design?.version===i.version&&(i.kind!=='props'||Array.isArray(i.localized_design?.inscriptions));
  const designsReady=[...pendingArt,...generatedArt].filter(i=>i.kind!=='shot'&&validDesign(i)).length;
  const designsTotal=pendingArt.filter(i=>i.kind!=='shot').length+generatedArt.filter(i=>i.kind!=='shot'&&validDesign(i)).length;
  const waitingBases=art.filter(i=>i.status==='waiting_base').length;
  const showImageProgress=art.length>0&&!run?.board?.released&&!run.reparsing_episodes&&!run.reparsing_evidence&&!run.analyzing_background&&
    (phase==='identities'||phase==='art'||run.redrawing_image);
  const currentImage=showImageProgress&&waiting
    ?run.board.images[run.generating_asset_id]||(run.state==='queued'?run.board.images[run.redrawing_image]||pendingArt[0]:null)
    :null;
  const stopAction=waiting&&<Button danger size="small" disabled={busy||run.stop_requested}
    onClick={()=>setConfirmStop(true)}>{run.stop_requested?'已请求中止':'中止制作'}</Button>;
  const imageProgress=showImageProgress&&<AssetImageProgress run={run} current={currentImage} generated={generatedArt.length}
    pending={pendingArt.length} designsReady={designsReady} designsTotal={designsTotal} waitingBases={waitingBases}
    stopAction={view==='assets'?stopAction:null}/>;

  function nextAction(){
    if(!run){
      if(!ready)return ['准备素材与目标',()=>navigate('setup')];
      return ['委托整剧制作',()=>setCommissionOpen(true)];
    }
    if(run.state==='storyboard_review')return ['到分集交付审阅分镜',()=>navigate('delivery')];
    if(run.state==='needs_model')return ['连接视觉模型',()=>openModel(()=>resume())];
    if(run.state==='needs_services')return [needsSpeech?'配置原片转写':'配置制作模型',()=>setSettings(true)];
    if(run.state==='unsupported')return ['修改目标语言',()=>navigate('setup')];
    if(run.state==='cancelled')return [null,null];
    if(run.state==='failed')return ['继续制作',()=>imageFailure||showImageProgress?setConfirmImageResume(true):resume()];
    if(waiting)return [null,null];
    if(run.pipeline==='archived')return [run.state==='completed'?'查看分集成片':'返回当前版本',()=>run.state==='completed'?navigate('delivery'):setSelected(null)];
    if(['review','final_review','completed'].includes(run.state))return [run.state==='completed'?'查看分集成片':'审看分集成片',()=>navigate('delivery')];
    if(!run.agent && !art.length && run.board?.shared)return ['委托整剧制作',()=>setCommissionOpen(true)];
    return [phase==='plan'?'核对资产计划':'查看资产定稿',()=>navigate('assets')];
  }
  const [actionLabel,action]=nextAction();
  const heading=!run?(hasInputs?'素材就绪，可以委托制作':'准备原片与目标市场'):
    run?.state==='storyboard_review'?(run.storyboard_current?'分镜与台词已就绪，等待审阅':'待补齐分镜'):run?.state==='needs_model'?'委托已保存，等待视觉模型':run?.state==='needs_services'?(needsSpeech?'等待配置原片转写':'连接服务后继续制作'):
    run?.state==='archived'?'历史制作记录':run?.state==='completed'?'整剧已完成':run?.state==='final_review'?'整剧成片已就绪':
    run?.state==='review'?'分集成片已就绪':run?.state==='failed'?'制作中断，可继续上次任务':
    run?.state==='cancelled'?'制作已中止':run?.stop_requested?'等待当前请求返回后中止':
    run?.state==='unsupported'?'当前配音语言暂未支持':
    waiting?(run.character_auto_reviewing?'正在自动复核角色':run.character_rechecking?'正在复核角色归属':run.analyzing_background?'正在补析剧情背景':run.reparsing_episodes?'正在重新解析指定分集':run.reparsing_evidence?'正在重新解析待定位资产':
      run.redrawing_image?'正在转绘选中的资产图':preparingStoryboard(run)?'正在解析分镜':
      stage===0?'Agent 正在解析分集素材':stage===1?'正在生成资产定稿':'正在制作分集'):
    phase==='plan'?'资产计划等待确认':phase==='identities'?'基础形象等待核准':
    phase==='art'?'造型与场景等待定稿':art.length?'资产等待定稿':'准备整剧制作委托';
  const description=run?.analyzing_background?'正在读取已保存的分集资产与剧情记录。':run?.model_failure?'':imageFailure?imageFailureTitle(imageFailure):run?.note || (phase==='plan'?'已整理跨集身份、造型和原片证据，可以先生成资产定稿。':
    phase==='identities'?'核准关联角色的基础形象后，可以生成对应造型和含人物的照片。':
    phase==='art'?'确认资产定稿后，工作台将准备台词与分镜提示词。':
    run?.state==='completed'?'可按集在线播放或下载 MP4。':
    waiting?'进度自动更新，可离开后再回来。':
    !hasInputs?'上传各集原片，选择目标国家和语言。':'Agent 将建立整剧资产计划，先确认设计图，再启动视频生成。');
  const previews=run?.episodes.filter(e=>e.clips.length).slice(0,3)||[];
  const acceptCommission=async()=>{
    const options={vision:true,brief,max_attempts:limit,asset_merge_request_limit:assetMergeLimit,auto_character_review:autoReviewLimits};
    const result=run && run.state==='design' && !art.length
      ?await act(path+'/'+run.id+'/agent',{action:'plan',revision:run.board.revision,...options})
      :await act(path,options);
    if(result){setCommissionOpen(false);setBrief('');navigate('overview');}
  };
  const footer=run?.state==='needs_model' && <Button onClick={()=>resume()} loading={busy}>连接后继续</Button>;
  const pendingScreen=<div className="studio-card task-empty"><Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={heading}/>
    <p>{description}</p><Space wrap>{actionLabel&&<Button type="primary" onClick={action}>{actionLabel}</Button>}{footer}{stopAction}</Space></div>;
  const showsStoryboard=['art','identities','production','delivery','completed'].includes(phase);
  const assetsContinuation=['failed','unsupported','cancelled'].includes(run?.state);
  const imageFailureNotice=imageFailure&&<Alert type="error" showIcon
    title={imageFailureTitle(imageFailure)}
    description={<ImageFailureDetails failure={imageFailure}/>}
    action={<Space wrap><Button size="small" onClick={()=>setSettings(true)}>制作模型</Button>
      {view==='assets'&&<Button type="primary" size="small" loading={busy} onClick={action}>{actionLabel}</Button>}
    </Space>}/>;
  return <ImagePreviewProvider><section className="production-panel console-production">
    {noticeContext}
    {error && <Alert showIcon type="error" title={error} action={<Button size="small" onClick={load}>刷新进度</Button>} />}
    {run?.model_failure&&<ModelFailureNotice failure={run.model_failure} openModel={openModel}/>}
    {view==='overview'&&imageFailureNotice}
    {!runs&&!error&&<Spin/>}
    {view==='overview' && runs && <>
      <div className="production-hero studio-card">
        <div className="hero-copy"><div className="hero-status"><span className="task-line"/>{run&&!isCurrent?'历史版本 · '+version(run):'当前任务'}</div>
          <h2 id="production-title">{heading}</h2>{!imageFailure&&<p>{description}</p>}
          {waiting&&run?.agent?.inventory_strategy==='independent'&&phase==='planning'&&
            (run.agent.inventory_stage==='merging'?
              <p>正在跨集归并资产 · 已核对 {run.agent.asset_merge_cursor||0} / {run.agent.merge_total||0} 项</p>:
              run.agent.inventory_stage==='episodes'&&<p>已有 {run.episodes.filter(e=>e.scan_complete).length} / {run.episodes.length} 集完成视频识别与截图
                {' · 首轮请求已覆盖 '+run.episodes.reduce((n,e)=>n+(e.scanned_shots||0),0)+' / '+shots+' 个镜头'}</p>)}
          {waiting&&run?.agent?.inventory_strategy!=='independent'&&run?.agent?.sample_count>0&&
            <Progress percent={Math.round(100*run.agent.processed/run.agent.sample_count)} size="small"/>}
          <Space wrap>{actionLabel&&<Button type="primary" icon={<ArrowRightOutlined/>} iconPlacement="end" loading={busy} onClick={action}>{actionLabel}</Button>}
            {footer}{stopAction}
          </Space>
        </div>
        {previews.length>0 && <button className="source-poster" onClick={()=>setSource(previews[0])} aria-label="播放第一集原片">
          <img alt="" src={path+'/'+run.id+'/episodes/'+previews[0].id+'/source-frame/0'}/>
          <span className="poster-caption"><PlayCircleFilled/> 播放原片 <small>第 {previews[0].position} 集</small></span></button>}
      </div>
      <section className="studio-card stage-card"><div className="pane-title"><h2>制作进度</h2>
        <Button type="text" size="small" icon={<SettingOutlined/>} onClick={()=>setSettings(true)}>制作模型</Button></div>
        <Steps size="small" current={stage===2?(run?.state==='storyboard_review'||run?.dialogue_plan_pending?2:3):stage>2?4:stage} responsive items={['解析全剧','资产定稿','分镜审阅','音画生成','分集交付'].map(title=>({title}))}/>
      </section>
      {imageProgress}
      {run&&<Button href={'#/costs?project='+encodeURIComponent(project.id)}>查看本剧成本</Button>}
      {run&&<StoryBackground run={run} busy={busy} analyze={()=>act(path+'/'+run.id+'/agent',{action:'analyze_background',revision:run.board.revision})}/>}
      {run&&<div className="overview-grid">
        <section className="studio-card"><div className="pane-title"><h2>分集素材</h2><Button type="link" size="small" onClick={()=>navigate('setup')}>查看全部</Button></div>
          {run.episodes.slice(0,3).map(e=><button key={e.id} className="source-row" onClick={()=>setSource(e)}>
            {e.clips.length?<img alt="" loading="lazy" src={path+'/'+run.id+'/episodes/'+e.id+'/source-frame/0'}/>:<VideoCameraOutlined/>}
            <span><strong>第 {e.position} 集</strong><small>{e.filename}</small></span><PlayCircleFilled/></button>)}</section>
        <section className="studio-card"><div className="pane-title"><h2>本版本概况</h2></div>
          <dl className="version-facts"><div><dt>目标版本</dt><dd>{version(run)}</dd></div>
          <div><dt>待确认的资产</dt><dd>{provisional?assetCount+' 项已定位 · '+pendingAssetCount+' 项待定位':
            art.length?art.filter(i=>i.status!=='approved').length+' 项':
            assetCount||pendingAssetCount||phase==='plan'?assetCount+' 项': '尚未编制'}
            {canShowAssets && (assetCount>0||pendingAssetCount>0) &&
              <Button type="link" size="small" onClick={()=>navigate('assets')}>查看资产</Button>}</dd></div>
          <div><dt>自主核查上限</dt><dd>每项 {run.agent?.max_attempts??3} 次 · 跨集核查共 {run.agent?.asset_merge_request_limit??defaultAssetMergeLimit} 次
            {run.agent && ['failed','needs_model','needs_services','design','review','cancelled'].includes(run.state) &&
              <Button type="link" size="small" onClick={()=>{setLimitError('');setEditLimit({max_attempts:run.agent.max_attempts??3,
                asset_merge_request_limit:run.agent.asset_merge_request_limit??defaultAssetMergeLimit});}}>调整</Button>}</dd></div>
          <div><dt>视频片段</dt><dd>{shots?rendered+' / '+shots+' 已转绘':'等待解析'}</dd></div>
          <div><dt>分集交付</dt><dd>{done} / {run.episodes.length} 集已出片</dd></div></dl>
        </section></div>}
    </>}
    {!episodeRoute&&(runs?.length>1 || runs?.length>0&&!match) && view!=='setup' && <Select className="history-select" aria-label="制作记录" value={run?.id||'current'} onChange={key=>setSelected(key==='current'?null:key)}
      options={[...(!match?[{value:'current',label:'当前目标版本 · 尚未委托'}]:[]),...runs.map((r,i)=>({value:r.id,label:version(r)+' · '+r.episodes.length+' 集 · 制作记录 '+(runs.length-i)}))]}/>}
    {view==='delivery'&&run&&(!episodeRoute||run.episodes.some(ep=>ep.id===episodeRoute.episode))&&
      <ShotPlan key={run.id+(episodeRoute?.episode||'')} run={run} project={project} path={path} act={act} busy={busy} request={request}
        episodeId={episodeRoute?.episode} openEpisode={openEpisode} navigate={key=>{setSelected(run.id);navigate(key);}} stopAction={stopAction}
        openVideoSettings={tab=>{setSettings(tab==='storage'?'storage':'video');void load();}} openAsset={id=>{
          setRequestedAsset(id);setSelected(run.id);navigate('assets');
        }}/>}
    {episodeRoute&&runs&&(!run||!run.episodes.some(ep=>ep.id===episodeRoute.episode))&&
      <Alert showIcon type="warning" title="找不到该分集工作台" action={<Button onClick={()=>navigate('delivery')}>返回分集交付</Button>}/>}
    {view==='assets'&&runs&&(canShowAssets?<>
      {imageProgress}
      {waiting&&!showImageProgress&&<Alert showIcon type="info"
        title={run.state==='queued'&&!run.stop_requested?'任务已排队':heading} description={description} action={stopAction}/>}
      {imageFailureNotice}
      {!imageFailure&&assetsContinuation&&<Alert type="warning" showIcon title={heading} description={description||null}
        action={actionLabel&&<Button type="primary" size="small" loading={busy} onClick={action}>{actionLabel}</Button>}/>}
      {missing.length>0 && <Alert showIcon type="warning" title={heading} description={needsSpeech?
        '已识别的资产和原片截图可在下方查看。配置转写服务后，工作台将继续处理台词。':description}
        action={<Button size="small" onClick={()=>setSettings(true)}>{actionLabel}</Button>}/>}
      {(run.agent||!art.length)&&<div className="studio-card"><Director key={run.id} run={run} path={path} request={request}
        act={act} busy={busy} openModel={openModel} currentImageId={currentImage?.id} refreshDesign={refreshDesign}
        requestedAsset={requestedAsset}/></div>}
      {!showsStoryboard&&readyArt.length>0&&<div className="studio-card"><h2>已制订的资产</h2><div className="design-gallery">{readyArt.map(i=>{
        const src=path+'/'+run.id+'/images/'+i.version;
        return <PreviewButton key={i.id} src={src} title={i.name} doubleClick><img alt={i.name} className="design-source" src={src}/>{i.name}</PreviewButton>;
      })}</div></div>}
    </>:pendingScreen)}
    {view==='delivery'&&!episodeRoute&&runs&&(run?<section className="studio-card"><div className="pane-title"><h2>分集进度与成片</h2><Space>
      <Tag>{done} / {run.episodes.length} 集已出片</Tag></Space></div>
      <Episodes key={run.id} run={run} path={path} openEpisode={openEpisode}/>
      {!run.board?.released&&<Button onClick={()=>navigate('overview')}>查看当前制作任务</Button>}
    </section>:pendingScreen)}
    <Modal open={editLimit!=null} title="调整本版本的自主核查上限" okText="保存" cancelText="取消" confirmLoading={busy}
      onCancel={()=>setEditLimit(null)} onOk={async()=>{setLimitError('');if(await act(path+'/'+run.id+'/agent',{action:'policy',
        ...editLimit,revision:run.board.revision},e=>setLimitError(e.message))){
          setEditLimit(null);notice.success({content:'核查上限已保存',duration:10});
        }}}>
      <Space direction="vertical">
        <LimitInput value={editLimit?.max_attempts} onChange={max_attempts=>setEditLimit(old=>({...old,max_attempts}))}/>
        <AssetMergeLimit value={editLimit?.asset_merge_request_limit}
          onChange={asset_merge_request_limit=>setEditLimit(old=>({...old,asset_merge_request_limit}))}/>
        <span>包含接口重试，已用次数累计保留。设为 0 时关闭跨集资产的模型核查。</span>
        {limitError&&<Alert showIcon type="error" title={limitError}/>}
      </Space>
    </Modal>
    <Modal open={commissionOpen} title="委托整剧制作" onCancel={()=>setCommissionOpen(false)} onOk={acceptCommission} confirmLoading={busy} okText="确认委托" cancelText="取消">
      <p>视觉模型将解析整剧的角色、造型、场景和道具。含对白分集将提取字幕或使用转写接口，生成目标语言台词。已连接模型时会按识别模式发送分集视频或证据帧并按接口计费，未连接时会保存委托。</p>
      <LimitInput value={limit} onChange={setLimit}/>
      <div><AssetMergeLimit value={assetMergeLimit} onChange={setAssetMergeLimit}/></div>
      <p>跨集角色自动复核用不同原片证据得出一致结论后，会自动归集或修正出场。全剧上限设为 0 可关闭。</p>
      <AutoReviewLimits value={autoReviewLimits} onChange={setAutoReviewLimits}/>
      <label className="brief-label">制作要求（选填）<Input.TextArea maxLength={500} value={brief} onChange={e=>setBrief(e.target.value)} placeholder="例如，保留推动剧情的信物和制服差异"/></label>
    </Modal>
    <Drawer open={!!source} onClose={()=>setSource(null)} title={source&&'原片 · 第 '+source.position+' 集'} size="large">
      {source&&<video controls autoPlay className="studio-player" src={appPath('/api/projects/'+project.id+'/videos/'+source.id+'/file')}/>}</Drawer>
    {settings && <Modal open title="制作模型" width={660} onCancel={()=>{setSettings(false);void load();}} footer={null}>
      <ModelSettings embedded request={request} initialTab={typeof settings==='string'?settings:missing[0]||'image'}
        projectVideo={run?.pipeline==='native_av'?{
          family:run.video_family,label:run.video_model_label,current:run.video_model_selection,choices:run.video_models||[],
          recover:run.can_recover_video_model,
          canChange:run.can_recover_video_model||!run.segment_mode&&(run.state==='storyboard_review'&&!run.video_confirmed||
            ['needs_model','needs_services','failed','design'].includes(run.state)&&!run.board?.released),
          apply:applyVideoModel,refresh:load,
        }:undefined}
        continueMedia={missing.length>0} onMediaSaved={async()=>{
          if(missing.length && !await resume())throw new Error('配置已保存，可回到任务继续制作。');
          if(!missing.length)await load();
          setSettings(false);
        }}/>
    </Modal>}
    <Modal open={confirmImageResume} title="继续生成资产图" okText="确认继续制作" cancelText="取消"
      confirmLoading={busy} onCancel={()=>setConfirmImageResume(false)}
      onOk={async()=>{if(await resume())setConfirmImageResume(false);}}>
      <p>将从上次中断的位置继续生成待处理的资产图。图片模型按接口计费。</p>
    </Modal>
    <Modal open={confirmStop} title="中止本次制作？" okText="确认中止" cancelText="取消" okButtonProps={{danger:true,disabled:!waiting||run?.stop_requested}}
      confirmLoading={busy} onCancel={()=>setConfirmStop(false)}
      onOk={async()=>{if(await act(path+'/'+run.id+'/cancel',{}))setConfirmStop(false);}}>
      <p>{run?.segment_mode?'已保存的成片会保留。本批未完成的分段会放弃，支持中止的服务器请求将被取消。':
        '工作台会保存已经得到的结果，并停止提交后续任务。供应商已受理的请求可能会继续处理和计费。'}</p>
    </Modal>
  </section></ImagePreviewProvider>;
}
