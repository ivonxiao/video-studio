import React,{useEffect,useState} from 'react';
import {Alert,Button,Checkbox,Input,Modal,Pagination,Segmented,Space,Tag,message} from 'antd';
import {PreviewButton} from './image-preview.jsx';
import {marketLabel} from './market.js';
import {ImageFailureDetails,imageFailureTitle} from './image-failure.jsx';
import {useRecentResult} from './result-notice.js';
import {photoApprovalStep} from './asset-guidance.js';

const names={characters:'角色基础形象',settings:'场景',props:'道具',shot:'镜头构图'};
const statuses={ready:'待核准',approved:'已核准',pending:'等待生成',waiting_base:'等待核准角色',stale:'等待更新'};
const designKinds={all:'全部',characters:'基础形象',looks:'造型',settings:'场景',props:'道具'};
const redrawStates={queued:'已排队',running:'正在重新转绘',stopping:'中止中',uncertain:'待核对提交',
  waiting_base:'等待核准角色',completed:'新图已出',failed:'重新转绘失败',cancelled:'已中止'};
const redrawColors={queued:'processing',running:'processing',stopping:'warning',uncertain:'warning',
  waiting_base:'warning',completed:'success',failed:'error',cancelled:'default'};
const isReady=item=>['approved','ready'].includes(item.status);
const category=item=>item.parent?'looks':item.kind;
export function ReferenceImage({href,label,box,episode}){
  if(!box||!episode?.width||!episode?.height)return <img loading="lazy" alt={label} src={href}/>;
  const {width,height}=episode;
  const viewBox=box.map((value,index)=>value*(index%2?height:width)).join(' ');
  return <svg viewBox={viewBox} role="img" aria-label={label}>
    <image href={href} width={width} height={height} preserveAspectRatio="none"/>
  </svg>;
}
function Reference({href,label,box,episode}){
  return <PreviewButton src={href} title={label} doubleClick><ReferenceImage {...{href,label,box,episode}}/><small>{label}</small></PreviewButton>;
}

export default function Storyboard({run,path,act,busy,currentImageId,refreshDesign,requestedAsset}){
  const initial=run.board.images[requestedAsset];
  const pageSize=12;
  const [batchAction,setBatchAction]=useState(null);
  const selectionBatch=batchAction==='redraw_selected';
  const [checked,setChecked]=useState([]);
  const [approveParents,setApproveParents]=useState(false);
  const [batchError,setBatchError]=useState('');
  const [editing,setEditing]=useState('');
  const [note,setNote]=useState('');
  const [filter,setFilter]=useState(initial?category(initial):'all');
  const [page,setPage]=useState(()=>initial?Math.floor(Object.values(run.board.images)
    .filter(item=>category(item)===category(initial)).findIndex(item=>item.id===initial.id)/pageSize)+1:1);
  const [checking,setChecking]=useState(false);
  const [submitError,setSubmitError]=useState('');
  const [versionRequest,setVersionRequest]=useState(null);
  const [versionFailure,setVersionFailure]=useState(null);
  const [focusAsset,setFocusAsset]=useState(initial?.id||'');
  const [notice,noticeContext]=message.useMessage();
  const base=path+'/'+run.id;
  const images=Object.values(run.board.images);
  const assets=images.filter(i=>i.kind!=='shot');
  const picked=new Set(checked);
  const chosen=assets.filter(item=>picked.has(item.id));
  const parents=[...new Set(chosen.flatMap(item=>item.refs).filter(id=>!picked.has(id)))].map(id=>run.board.images[id]).filter(item=>item?.status!=='approved');
  const unavailable=parents.some(item=>item?.status!=='ready');
  const deferred=chosen.filter(item=>item.refs.some(id=>picked.has(id))).length;
  const visible=images.filter(i=>filter==='all'||category(i)===filter);
  const currentPage=Math.min(page,Math.max(1,Math.ceil(visible.length/pageSize)));
  const designs=visible.slice((currentPage-1)*pageSize,currentPage*pageSize);
  const episodes=new Map(run.episodes.map(e=>[e.id,e]));
  const sources=new Map(run.agent.assets?.map(a=>[a.candidate,a]));
  const editable=Boolean(run.restart_options?.redraw);
  const resetsStoryboard=run.restart_options?.reset_redraw;
  const queuedIds=run.queued_redraw_ids||[];
  const activeRedrawIds=new Set(run.active_redraw_ids||(run.redrawing_image?[run.redrawing_image]:[]));
  const generatingIds=new Set(run.generating_asset_ids||[]);
  const activeIds=new Set([...activeRedrawIds,...queuedIds]);
  const batchIds=new Set(run.redraw_batch_ids||[]);
  if(run.asset_image_batch)for(const item of Object.values(run.board.images)){
    if(item.status==='pending'&&(!batchIds.size||batchIds.has(item.id)))activeIds.add(item.id);
  }
  const acceptingRedraws=editable||Boolean((run.redrawing_image||run.asset_image_batch)&&!run.stop_requested&&['queued','running'].includes(run.state));
  function canRedraw(item){
    return item&&acceptingRedraws&&(isReady(item)||item.status==='pending'||item.status==='waiting_base'&&(run.board.released||item.photo_people?.length))&&!activeIds.has(item.id)
      &&item.refs.every(id=>run.board.images[id]?.status==='approved'&&!activeIds.has(id))
      &&![...activeIds].some(id=>run.board.images[id]?.refs.includes(item.id));
  }
  const batchEnabled=editable&&!busy;
  const resetWarning=resetsStoryboard&&<Alert showIcon type="warning" title="将清空当前制作版本的全剧分镜和视频"
    description="现有分镜、手工修改的提示词、所有视频版本和合成成片都会丢失，无法恢复。已上传的原片和已有台词保留。"/>;
  const groupIds=visible.filter(i=>i.kind!=='shot').map(i=>i.id);
  const groupCount=groupIds.filter(id=>picked.has(id)).length;
  function toggleItems(ids,on){
    const changed=new Set(ids);
    setChecked(old=>on?[...new Set([...old,...ids])]:old.filter(id=>!changed.has(id)));
  }
  const selected=run.board.images[editing];
  const redraw=run.image_redraw_status;
  const recentRedraw=useRecentResult(redraw?.finished_at);
  const showRedraw=redraw&&(redraw.state!=='completed'||recentRedraw);
  const redrawAsset=redraw&&run.board.images[redraw.image_id];
  const casting=selected?.kind==='characters'&&!selected?.parent;
  useEffect(()=>{
    if(!editing)return;
    let cancelled=false;
    setChecking(true);
    void refreshDesign().then(refreshed=>{
      if(cancelled)return;
      setChecking(false);
      if(!refreshed)setSubmitError('暂时无法读取最新图片状态。');
    });
    return ()=>{cancelled=true;};
  },[editing,refreshDesign]);
  useEffect(()=>{
    if(!focusAsset)return;
    const card=document.getElementById('asset-design-'+focusAsset);
    card?.scrollIntoView({block:'center'});
    card?.focus({preventScroll:true});
    setFocusAsset('');
  },[focusAsset]);

  function locateRedraw(){
    if(!redrawAsset)return;
    const kind=category(redrawAsset);
    const nextFilter=designKinds[kind]?kind:'all';
    const choices=images.filter(item=>nextFilter==='all'||category(item)===nextFilter);
    setFilter(nextFilter);
    setPage(Math.floor(choices.findIndex(item=>item.id===redrawAsset.id)/pageSize)+1);
    setFocusAsset(redrawAsset.id);
  }

  function openRedraw(item){
    setEditing(item.id);
    setNote(item.status==='waiting_base'?(item.redraw_note||''):'');
    setSubmitError('');
  }

  async function approve(item){
    if(await act(base+'/design',{action:'approve',revision:run.board.revision,image_id:item.id})){
      notice.success({content:item.name+'已核准',duration:10});
    }
  }

  async function activateVersion(item,version){
    if(busy||!editable||version.error)return;
    setVersionFailure(null);
    setVersionRequest(version.version);
    try {
      const switched=await act(base+'/design',{action:'activate_version',revision:run.board.revision,
        image_id:item.id,image_version:version.version},async error=>{
        if(error.status===409)await refreshDesign();
        setVersionFailure({id:item.id,message:error.message});
      });
      if(switched)notice.success({content:item.name+'已切换并核准',duration:10});
    } finally {
      setVersionRequest(null);
    }
  }

  async function submit(){
    if(!canRedraw(selected)||checking||busy)return;
    setSubmitError('');
    const accepted=await act(base+'/design',{action:'redraw',revision:run.board.revision,image_id:selected.id,image_version:selected.version,note:note.trim()},async error=>{
      const refreshed=error.status===409&&await refreshDesign();
      setSubmitError(refreshed&&error.message==='图片状态已更新，请刷新后重试'
        ?'图片状态刚刚更新。已加载最新版本，请核对后再提交。':error.message);
    });
    if(accepted){
      notice.info({content:selected.name+'已提交生成',duration:10});
      setEditing('');
    }
  }
  return <>{noticeContext}{redrawAsset&&showRedraw&&redrawStates[redraw.state]&&<Alert className="asset-redraw-notice" showIcon
    type={redraw.state==='completed'?'success':redraw.state==='failed'?'error':
      ['stopping','uncertain'].includes(redraw.state)?'warning':'info'}
    title={<span role="status">{redraw.name} · {redrawStates[redraw.state]}</span>}
    description={redraw.state==='waiting_base'?(photoApprovalStep(redrawAsset,run.board.images)||undefined):
      queuedIds.length?`另有 ${queuedIds.length} 张排队等待转绘。`:redraw.state==='completed'?'新图已保存，等待核准。':undefined}
    action={<Button size="small" onClick={locateRedraw}>定位资产</Button>}/>}
  <div className="asset-design-picker">
    <h4>资产定稿</h4>
    {assets.length>0&&<>
      <Button disabled={!batchEnabled||!chosen.length} onClick={()=>{setBatchError('');setApproveParents(false);setBatchAction('redraw_selected');}}>
        批量转绘所选{chosen.length>0&&`（${chosen.length}）`}</Button>
      <Button disabled={busy||!editable} onClick={()=>{setBatchError('');setBatchAction('redraw_all');}}>重新转绘全部资产</Button>
    </>}
    <Modal open={Boolean(batchAction)} title={selectionBatch?'批量转绘所选资产':'重新转绘全部资产'} okText={resetsStoryboard?'确认清空并批量转绘':'开始批量转绘'} cancelText="取消"
      confirmLoading={busy} okButtonProps={{danger:resetsStoryboard,disabled:!editable||(selectionBatch&&(!chosen.length||unavailable||(parents.length>0&&!approveParents)))}} onCancel={()=>setBatchAction(null)}
      onOk={async()=>{
        const ok=await act(base+'/design',{action:batchAction,revision:run.board.revision,reset_downstream:resetsStoryboard,
          ...(selectionBatch?{image_ids:chosen.map(i=>i.id),approve_parents:parents.map(i=>i.id)}:{})},async error=>{
          if(error.status===409)await refreshDesign();
          setBatchError(error.message);
        });
        if(ok){
          setChecked([]);
          setBatchAction(null);
        }
      }}>
      {resetWarning}
      {batchError&&<Alert type="error" title={batchError} showIcon/>}
      {selectionBatch?<>
        <p>已选 {chosen.length} 项。{Object.entries(designKinds).filter(([key])=>key!=='all').map(([key,label])=>{
          const n=chosen.filter(i=>category(i)===key).length;
          return n?`${label} ${n} 张`:null;
        }).filter(Boolean).join('、')}。图片服务按实际调用计费。</p>
        {chosen.some(i=>category(i)==='characters')&&<p>所选基础形象将按目标市场重新选角，关联造型和含人物的照片会等待基础形象核准。</p>}
        {deferred>0&&<p>其中 {deferred} 张关联定稿会等待本批的新基础形象核准。</p>}
        {unavailable?<Alert type="warning" showIcon title="关联角色的基础形象尚未出图，请一起勾选对应角色或等基础形象出图。"/>:
          parents.length>0&&<Checkbox checked={approveParents} onChange={e=>setApproveParents(e.target.checked)}>
            核准并使用这些基础形象生成关联定稿：{parents.map(p=>p.name).join('、')}</Checkbox>}
      </>:<>
      <p>将按当前目标市场和出图规则生成 {assets.length} 张图，图片服务按实际调用计费。此操作覆盖所有资产分类。</p>
      <p>先生成基础形象、场景和普通道具。造型和含人物的照片等对应基础形象核准后生成。</p></>}
      <p>新图生成后需重新核准。</p>
    </Modal>
    <Segmented aria-label="筛选资产定稿" value={filter} onChange={value=>{setFilter(value);setPage(1);}}
      options={Object.entries(designKinds).map(([value,label])=>({value,label}))}/>
    <span>已出图 {visible.filter(isReady).length} / {visible.length}</span>
    {groupIds.length>0&&<Checkbox disabled={!batchEnabled} checked={groupCount===groupIds.length}
      indeterminate={groupCount>0&&groupCount<groupIds.length} onChange={e=>toggleItems(groupIds,e.target.checked)}>
      {filter==='all'?'全选资产':'全选当前分类'}（{groupIds.length}）</Checkbox>}
    {chosen.length>0&&<Button size="small" type="link" onClick={()=>setChecked([])}>清空选择</Button>}
  </div>
  {designs.length===0&&<p>该类别暂无资产。</p>}
  <div className="proof-gallery">{designs.map(item=>{
    const parent=item.parent&&run.board.images[item.parent];
    const ready=isReady(item);
    const source=base+'/episodes/'+item.episode+(item.sample!=null?'/evidence/'+item.sample:'/source-frame/'+item.index);
    const character=item.kind==='characters';
    const design=item.localized_design?.design||item.casting_profile?.market_appearance;
    const localizedName=character&&run.character_names?.[item.parent||item.candidate||item.id];
    const turnaround=item.design_format==='character_turnaround';
    const designLabel=character?(turnaround?'面部特写和正、侧、背三视图':'旧版单图'):
      item.design_format==='localized_location'?'本地化场景定稿图':
      item.design_format==='localized_prop'?'本地化道具定稿图':'设计图';
    const origin=sources.get(item.candidate);
    const appearance=character&&!parent&&origin?.appearance;
    const sourceLabel=character&&!parent?'原片剧情证据':origin?.manual_reference?'已校正的原片截图':'原片候选截图';
    const canGenerate=canRedraw(item);
    const current=currentImageId===item.id||generatingIds.has(item.id);
    const photoRoles=item.photo_people?.length?
      item.refs.map(id=>run.board.images[id]).filter(role=>role&&role.status!=='approved'):[];
    const photoStep=photoApprovalStep(item,run.board.images);
    const alternatives=item.alternative_versions||(item.previous_version?[{version:item.previous_version}]:[]);
    const redrawState=queuedIds.includes(item.id)?'queued':activeRedrawIds.has(item.id)?
      (run.stop_requested?'stopping':run.state==='uncertain'?'uncertain':generatingIds.has(item.id)?'running':'queued'):
      item.redraw_status?.state;
    const waitingForRedraw=['queued','running','stopping','uncertain'].includes(redrawState);
    const status=current?(run.state==='queued'?'已排队':ready?'正在重新生成':'正在生成'):statuses[item.status]||item.status;
    return <article key={item.id} id={'asset-design-'+item.id} tabIndex={-1} aria-label={item.name||'镜头构图'}
      className={'design-proof'+(current?' is-generating':'')}>{item.kind==='shot'?<strong>{item.name||'镜头构图'}</strong>:<Checkbox checked={picked.has(item.id)}
        disabled={!batchEnabled} onChange={e=>toggleItems([item.id],e.target.checked)}><strong>{item.name}</strong></Checkbox>}
      <p>{parent?'沿用 '+parent.name+' 的基础形象':names[item.kind]}{!waitingForRedraw&&' · '+status}</p>
      {photoStep&&<Alert type="info" showIcon title={photoStep}/>}
      {localizedName&&<p>目标市场姓名　{localizedName}</p>}
      {appearance&&<p>{appearance.life_stage&&<>年龄感 · {appearance.life_stage}　</>}原片体型 · {appearance.build||'证据不足'}　上镜观感 · {appearance.presence||'证据不足'}</p>}
      {redrawState&&redrawState!=='completed'&&redrawState!=='waiting_base'&&redrawStates[redrawState]&&<Tag color={redrawColors[redrawState]}>{redrawStates[redrawState]}</Tag>}
      <div className="proof-refs"><Reference href={source} label={sourceLabel} box={item.crop} episode={episodes.get(item.episode)}/>
        {parent&&['ready','approved'].includes(parent.status)&&<Reference href={base+'/images/'+parent.version} label="基础形象参考"/>}</div>
      {(ready||alternatives.length>0)&&<div className="proof-refs">
        {ready&&<div className="asset-version">
          <Reference href={base+'/images/'+item.version} label={'当前版 · '+designLabel}/>
          {item.kind!=='shot'&&item.status==='ready'&&<Button size="small"
            disabled={busy||!editable||(!run.board.released&&run.state!=='design')}
            onClick={()=>approve(item)}>核准当前版</Button>}
        </div>}
        {alternatives.map((version,index)=><div key={version.version} className="asset-version">
          <Reference href={base+'/images/'+version.version} label={alternatives.length===1?'备选版':index===0?'前一版':'另一版'}/>
          {item.kind!=='shot'&&<Button size="small" disabled={busy||!editable||!!version.error}
            loading={versionRequest===version.version} onClick={()=>activateVersion(item,version)}>核准并使用此版</Button>}
          {version.error&&<small>{version.error}</small>}
        </div>)}
      </div>}
      {versionFailure?.id===item.id&&<Alert type="error" showIcon title={versionFailure.message}/>}
      {ready&&design&&<details><summary>{character&&!parent?'目标市场形象设定':'目标市场设计方案'}</summary>
        <p>{design}</p></details>}
      {item.photo_people?.some(person=>person.life_stage)&&<p>照片中的年龄段 · {item.photo_people
        .map(person=>[run.board.images[person.role_id]?.name,person.life_stage].filter(Boolean).join(' / ')).join('、')}</p>}
      {ready&&item.currency_conversions?.map(amount=><p key={`${amount.source_currency}-${amount.source_amount}`}>
        金额换算 · {amount.source_currency} {amount.source_amount} → {amount.display}（{amount.target_currency}，{amount.rate_date} 参考汇率）
      </p>)}
      {photoRoles.map(role=><div key={role.id}>
        <p>照片中的角色 · {role.name}</p>
        {role.status==='ready'&&<div className="proof-refs"><Reference href={base+'/images/'+role.version} label={role.name+'的基础形象'}/></div>}
        <Space wrap>
          {activeIds.has(role.id)?<Tag role="status">{generatingIds.has(role.id)&&run.state==='running'?'基础形象生成中':'基础形象已排队'}</Tag>:
            role.status==='ready'?<Button size="small" disabled={busy||!editable} onClick={()=>approve(role)}>核准{role.name}的形象</Button>:
            <Button size="small" disabled={busy||!canRedraw(role)} onClick={()=>openRedraw(role)}>生成{role.name}的基础形象</Button>}
        </Space>
        {role.redraw_error&&<Alert type="error" showIcon title={imageFailureTitle(role.redraw_failure,role.redraw_error)}/>}
      </div>)}
      {ready&&waitingForRedraw&&<p>新图生成中，当前版仍可查看。</p>}
      {ready&&character&&!parent&&!item.casting_mode&&<p>此版基础形象使用了原片人像作为生成参考。</p>}
      {ready&&['settings','props'].includes(item.kind)&&!item.design_format&&<p>此图使用旧版{names[item.kind]}出图要求。</p>}
      {item.reference_changed&&<p>原片截图已更换。当前设计图来自上次生成。</p>}
      {item.redraw_error&&!waitingForRedraw&&redrawState!=='cancelled'&&<Alert type="error" showIcon title={imageFailureTitle(item.redraw_failure,item.redraw_error)}
        description={item.redraw_failure&&<ImageFailureDetails failure={item.redraw_failure}/>}/>}
      {canGenerate&&<Button size="small" disabled={busy} onClick={()=>openRedraw(item)}>
        {ready||item.previous_version?'重新转绘这张图':'单独生成这张图'}</Button>}
    </article>;
  })}</div>
    {visible.length>pageSize&&<Pagination size="small" current={currentPage} total={visible.length} pageSize={pageSize}
      showSizeChanger={false} onChange={setPage}/>}
    <Modal open={!!editing} title={selected?.name||'重新转绘资产'} onCancel={()=>{if(!busy)setEditing('');}}
      okText={busy?'正在提交…':'生成这张图'} cancelText="取消" confirmLoading={checking||busy}
      okButtonProps={{disabled:!canRedraw(selected)||checking||busy}} onOk={submit}>
      <p>目标市场与语言 · {marketLabel(run)}</p>
      {submitError&&<Alert type="error" showIcon title="生成请求未获确认" description={submitError}/>}
      {!selected&&<Alert type="warning" showIcon title="这张图已更新，请关闭后重新选择资产。"/>}
      {casting&&<p>根据目标市场与剧情文字重新设计角色形象。</p>}
      {casting&&images.some(i=>i.parent===selected.id)&&<p>新基础形象核准后，关联造型需要重新出图。</p>}
      <label className="brief-label">修改要求（选填）
        <Input.TextArea maxLength={160} value={note} placeholder={casting?
          '可指定目标市场的人物设定、脸型、发型或年龄感':'描述目标市场的造型、材质或细节'} onChange={e=>setNote(e.target.value)}/>
      </label>
      <p>留空时使用项目当前的转绘要求。</p>
      {run.board.released&&<p>已有分镜、提示词和视频版本会保留。核准新图后可用于后续生成。</p>}
      <p>本次只提交这张图，按图片模型账户计费。</p>
    </Modal>
  </>;
}
