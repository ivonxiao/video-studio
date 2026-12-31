import React,{useEffect,useState} from 'react';
import {Alert,Button,Checkbox,Input,Modal,Pagination,Popconfirm,Radio,Segmented,Space,Tag,message} from 'antd';
import {HistoryOutlined,PictureOutlined} from '@ant-design/icons';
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
const versionModes={edit:'图片编辑',regenerate:'重新生成'};
const versionLabel=version=>'版本 '+version.number;
const isApproved=version=>version.current&&version.status==='approved';
function VersionStatus({version}){
  if(isApproved(version))return <Tag color="green">当前核准版</Tag>;
  if(version.status==='ready')return <Tag color="gold">待核准</Tag>;
  return <Tag>历史版本</Tag>;
}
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
  const [editVersion,setEditVersion]=useState(null);
  const [submitMode,setSubmitMode]=useState(null);
  const [filter,setFilter]=useState(initial?category(initial):'all');
  const [page,setPage]=useState(()=>initial?Math.floor(Object.values(run.board.images)
    .filter(item=>category(item)===category(initial)).findIndex(item=>item.id===initial.id)/pageSize)+1:1);
  const [checking,setChecking]=useState(false);
  const [submitError,setSubmitError]=useState('');
  const [versionRequest,setVersionRequest]=useState(null);
  const [historyId,setHistoryId]=useState('');
  const [historyPage,setHistoryPage]=useState(1);
  const [pickedVersion,setPickedVersion]=useState(null);
  const [editOnly,setEditOnly]=useState(false);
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
  const editSource=selected?.version_history?.find(version=>version.version===editVersion);
  const canEditSource=selected?.kind!=='shot'&&canRedraw(selected)&&Boolean(editSource);
  const historyAsset=run.board.images[historyId];
  const historyVersions=historyAsset?.version_history||[];
  const historyPageSize=12;
  const currentHistoryPage=Math.min(historyPage,Math.max(1,Math.ceil(historyVersions.length/historyPageSize)));
  const pageStart=(currentHistoryPage-1)*historyPageSize;
  const pageVersions=historyVersions.slice(pageStart,pageStart+historyPageSize);
  const choice=pageVersions.find(version=>version.version===pickedVersion);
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

  function openRedraw(item,source=null){
    setEditing(item.id);
    setEditOnly(Boolean(source));
    setEditVersion(source?.version||(isReady(item)?item.version:item.version_history?.[0]?.version)||null);
    setNote(!source&&item.status==='waiting_base'?(item.redraw_note||''):'');
    setSubmitError('');
  }

  function openVersions(item){
    setHistoryId(item.id);
    setHistoryPage(1);
    setPickedVersion(item.version_history[0]?.version);
    setVersionFailure(null);
  }

  async function changeVersion(action){
    if(!choice||busy||!editable||versionRequest)return;
    setVersionFailure(null);
    setVersionRequest(action);
    try {
      const accepted=await act(base+'/design',{action,revision:run.board.revision,
        image_id:historyAsset.id,image_version:choice.version},async error=>{
        if(error.status===409)await refreshDesign();
        setVersionFailure({id:historyAsset.id,message:error.message});
      });
      if(accepted){
        const deleted=action==='delete_version';
        const result=deleted?'已删除':'已核准并使用';
        notice.success({content:historyAsset.name+' · '+versionLabel(choice)+result,duration:10});
        if(deleted)setPickedVersion(null);
        else setHistoryId('');
      }
    } finally {
      setVersionRequest(null);
    }
  }

  async function submit(mode){
    if(!canRedraw(selected)||checking||busy||submitMode)return;
    if(mode==='edit'&&(!canEditSource||!note.trim()))return;
    setSubmitError('');
    setSubmitMode(mode);
    try{
      const accepted=await act(base+'/design',{
        action:'redraw',redraw_mode:mode,revision:run.board.revision,image_id:selected.id,
        image_version:mode==='edit'?editVersion:selected.version,note:note.trim(),
      },async error=>{
        const refreshed=error.status===409&&await refreshDesign();
        setSubmitError(refreshed&&error.message==='图片状态已更新，请刷新后重试'
          ?'图片状态刚刚更新。已加载最新版本，请核对后再提交。':error.message);
      });
      if(accepted){
        notice.info({content:selected.name+(mode==='edit'?'已提交图片编辑':'已提交生成'),duration:10});
        setEditing('');
      }
    }finally{
      setSubmitMode(null);
    }
  }
  return <>{noticeContext}{redrawAsset&&showRedraw&&redrawStates[redraw.state]&&<Alert className="asset-redraw-notice" showIcon
    type={redraw.state==='completed'?'success':redraw.state==='failed'?'error':
      ['stopping','uncertain'].includes(redraw.state)?'warning':'info'}
    title={<span role="status">{redraw.name} · {redraw.mode==='edit'&&redraw.state==='running'?'正在编辑图片':
      redraw.mode==='edit'&&redraw.state==='failed'?'图片编辑失败':redrawStates[redraw.state]}</span>}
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
    const origin=sources.get(item.candidate);
    const appearance=character&&!parent&&origin?.appearance;
    const sourceLabel=character&&!parent?'原片剧情证据':origin?.manual_reference?'已校正的原片截图':'原片候选截图';
    const canGenerate=canRedraw(item);
    const current=currentImageId===item.id||generatingIds.has(item.id);
    const photoRoles=item.photo_people?.length?
      item.refs.map(id=>run.board.images[id]).filter(role=>role&&role.status!=='approved'):[];
    const photoStep=photoApprovalStep(item,run.board.images);
    const history=item.version_history||[];
    const currentVersion=history.find(version=>version.current);
    const candidate=currentVersion?.status==='ready'?null:
      history.find(version=>!version.current&&version.status==='ready');
    const primaryVersions=[currentVersion,candidate].filter(Boolean);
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
      {item.kind==='shot'&&ready&&<div className="proof-refs">
        <Reference href={base+'/images/'+item.version} label="镜头构图"/>
      </div>}
      {primaryVersions.length>0&&<div className="asset-version-summary">
        {primaryVersions.map(version=><div className="asset-version" key={version.version}>
          <PreviewButton src={base+'/images/'+version.version} title={item.name+' · '+versionLabel(version)} doubleClick>
            <ReferenceImage href={base+'/images/'+version.version} label={versionLabel(version)}/>
            <span className="asset-version-caption"><VersionStatus version={version}/><small>{versionLabel(version)}</small></span>
          </PreviewButton>
        </div>)}
      </div>}
      {primaryVersions.map(version=>version.error&&<Alert key={version.version} type="warning" showIcon title={version.error}/>)}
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
            role.status==='ready'?<Button size="small" disabled={busy||!editable} onClick={()=>openVersions(role)}>管理{role.name}的版本</Button>:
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
      {(history.length>0||canGenerate)&&<div className="asset-card-actions">
        {history.length>0&&<Button icon={<HistoryOutlined/>} onClick={()=>openVersions(item)}>
          版本管理（{history.length}）
        </Button>}
        {canGenerate&&<Button icon={<PictureOutlined/>} disabled={busy} onClick={()=>openRedraw(item)}>
          {ready||history.length?'重新转绘':'生成图片'}
        </Button>}
      </div>}
    </article>;
  })}</div>
    {visible.length>pageSize&&<Pagination size="small" current={currentPage} total={visible.length} pageSize={pageSize}
      showSizeChanger={false} onChange={setPage}/>}
    <Modal open={!!historyAsset} title={historyAsset?.name+' · 版本管理'} width={860} centered
      styles={{body:{maxHeight:'60vh',overflowY:'auto'}}}
      onCancel={()=>{if(!versionRequest)setHistoryId('');}}
      footer={<div className="asset-version-actions">
        {choice?.error&&<Alert type="warning" showIcon title={choice.error}/>}
        {versionFailure?.id===historyId&&<Alert type="error" showIcon title={versionFailure.message}/>}
        <div className="asset-version-toolbar">
          {choice&&!isApproved(choice)&&<Popconfirm key={choice.version} title={'删除'+versionLabel(choice)+'？'}
            description="删除后无法再从版本管理切回。" okText="删除" cancelText="取消" okButtonProps={{danger:true}}
            onConfirm={()=>changeVersion('delete_version')}>
            <Button type="text" danger aria-label="删除版本" disabled={busy||!editable} loading={versionRequest==='delete_version'}>删除</Button>
          </Popconfirm>}
          <Space wrap>
            <Button disabled={busy||!choice||!canRedraw(historyAsset)} onClick={()=>{
              openRedraw(historyAsset,choice);
              setHistoryId('');
            }}>以此版编辑</Button>
            <Button type="primary" disabled={busy||!editable||!choice||isApproved(choice)||!!choice.error}
              loading={versionRequest==='approve'||versionRequest==='activate_version'}
              onClick={()=>changeVersion(choice.current?'approve':'activate_version')}>
              {!choice?'核准并使用':isApproved(choice)?'当前核准版':'核准并使用 '+versionLabel(choice)}
            </Button>
          </Space>
        </div>
      </div>}>
      {historyVersions.length===0&&<p>暂无图片版本</p>}
      <Radio.Group className="asset-version-history" aria-label="选择图片版本" value={pickedVersion}
        disabled={!!versionRequest} onChange={e=>setPickedVersion(e.target.value)}>
        {pageVersions.map(version=>{
          const label=versionLabel(version);
          const metadata=[versionModes[version.generation_mode],version.source_number&&'基于版本 '+version.source_number,
            version.generated_at&&new Date(version.generated_at).toLocaleString('zh-CN')].filter(Boolean);
          return <section key={version.version} aria-label={label}
            className={'asset-version'+(choice===version?' is-selected':'')}
            onClick={()=>{if(!versionRequest)setPickedVersion(version.version);}}>
            <div className="asset-version-caption"><Radio value={version.version}>{label}</Radio><VersionStatus version={version}/></div>
            <PreviewButton src={base+'/images/'+version.version} title={label} doubleClick>
              <ReferenceImage href={base+'/images/'+version.version} label={label}/>
            </PreviewButton>
            {metadata.length>0&&<small>{metadata.join(' · ')}</small>}
            {version.note&&<p className="asset-version-note">{version.note}</p>}
          </section>;
        })}
      </Radio.Group>
      {historyVersions.length>historyPageSize&&<Pagination size="small" current={currentHistoryPage} total={historyVersions.length}
        pageSize={historyPageSize} showSizeChanger={false} disabled={!!versionRequest} onChange={next=>{
          setHistoryPage(next);
          setPickedVersion(historyVersions[(next-1)*historyPageSize].version);
        }}/>}
    </Modal>
    <Modal open={!!editing} title={selected?.name||'重新转绘资产'} onCancel={()=>{if(!busy&&!submitMode)setEditing('');}}
      okText={selected&&(isReady(selected)||selected.previous_version)?'重新生成':'生成'} cancelText="取消"
      confirmLoading={submitMode==='regenerate'} cancelButtonProps={{disabled:busy||!!submitMode}}
      okButtonProps={{disabled:!canRedraw(selected)||checking||busy||!!submitMode}} onOk={()=>submit(editOnly?'edit':'regenerate')}
      footer={(_, {CancelBtn, OkBtn})=><Space wrap>
        <CancelBtn/>
        {selected?.kind!=='shot'&&selected&&<Button type={editOnly?'primary':'default'} loading={submitMode==='edit'}
          disabled={!canEditSource||!note.trim()||checking||busy||!!submitMode} onClick={()=>submit('edit')}>图片编辑</Button>}
        {!editOnly&&<OkBtn/>}
      </Space>}>
      <p>目标市场与语言 · {marketLabel(run)}</p>
      {submitError&&<Alert type="error" showIcon title="生成请求未获确认" description={submitError}/>}
      {(!selected||editVersion&&!editSource)&&<Alert type="warning" showIcon title="底图已更新，请关闭后重新选择图片。"/>}
      {editSource&&<div className="proof-refs">
        <Reference href={base+'/images/'+editSource.version} label={versionLabel(editSource)+' · 图片编辑底图'}/>
      </div>}
      {!editOnly&&casting&&<p>「重新生成」会根据目标市场与剧情文字重新设计角色形象。</p>}
      {casting&&images.some(i=>i.parent===selected.id)&&<p>新基础形象核准后，关联造型需要重新出图。</p>}
      <label className="brief-label">修改要求
        <Input.TextArea maxLength={160} value={note} placeholder={casting?
          '可指定目标市场的人物设定、脸型、发型或年龄感':'描述目标市场的造型、材质或细节'} onChange={e=>setNote(e.target.value)}/>
      </label>
      <p>「图片编辑」依据所选底图修改，需填写修改要求。{!editOnly&&'「重新生成」沿用项目的转绘规则，修改要求可留空。'}</p>
      {run.board.released&&<p>已有分镜、提示词和视频版本会保留。核准新图后可用于后续生成。</p>}
      <p>本次只提交这张图，按图片模型账户计费。</p>
    </Modal>
  </>;
}
