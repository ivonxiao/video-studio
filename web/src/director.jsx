import React,{useRef,useState} from 'react';
import {AttemptReview,defaultAutoReview} from './attempts.jsx';
import CharacterReview from './character-review.jsx';
import Storyboard,{ReferenceImage} from './storyboard.jsx';
import {PreviewButton} from './image-preview.jsx';
import {useRecentResult} from './result-notice.js';
import {Alert,Button,Input,InputNumber,Modal,Popconfirm,Select,Space,Table,Tag,Segmented} from 'antd';

const kinds={characters:'角色',settings:'场景',props:'道具'};

function EvidenceEditor({episodes,assets,base,command,busy,reference,selectedFrame,caseInfo,pending,onCancel}) {
  const source=selectedFrame||reference||caseInfo?.case||pending;
  const [episode,setEpisode]=useState(source?.episode||episodes[0].id);
  const [frame,setFrame]=useState(source?.sample??0);
  const [preview,setPreview]=useState(source?.sample!=null?base+'/episodes/'+source.episode+'/evidence/'+source.sample:null);
  const [ready,setReady]=useState(false);
  const [box,setBox]=useState(selectedFrame?null:reference?.rect||null);
  const [kind,setKind]=useState(reference?.kind||caseInfo?.case.asset_kind||pending?.kind||'characters');
  const [target,setTarget]=useState(reference?.candidate||'');
  const [name,setName]=useState(caseInfo?.case.detected?.name||pending?.name.split('／')[0]||'');
  const [look,setLook]=useState(caseInfo?.case.detected?.look_name||pending?.name.split('／')[1]||'');
  const start=useRef(null);
  const ep=episodes.find(e=>e.id===episode);
  const last=Math.max(0,Math.round((ep.clips.at(-1)?.end || 0)*24)-1);
  const selected=assets.find(a=>a.candidate===target);
  const needsLook=!reference && kind==='characters' && !selected?.parent;
  const clearPreview=()=>{setPreview(null);setReady(false);setBox(null);start.current=null;};
  function point(e) {
    const r=e.currentTarget.getBoundingClientRect();
    return [Math.min(1,Math.max(0,(e.clientX-r.left)/r.width)),Math.min(1,Math.max(0,(e.clientY-r.top)/r.height))];
  }
  function drag(e) {
    if(!start.current)return;
    const [x,y]=point(e),[a,b]=start.current;
    setBox([Math.min(a,x),Math.min(b,y),Math.abs(x-a),Math.abs(y-b)]);
  }
  const submit=async()=>{
    if(await command('annotate',{target,issue:caseInfo?.index,annotation:{episode,frame,kind,name,look,box,
      replace_reference:!!reference,pending_candidate:pending?.candidate}})){
      if(reference||caseInfo||pending){onCancel();return;}
      setBox(null);setName('');setLook('');setTarget('');
    }
  };
  return <details open={source?true:undefined}><summary>{reference?'调整截图 · '+reference.name:caseInfo?caseInfo.case.asset_name:pending?.name||'从原片补录漏识别的资产'}</summary>
    {pending?.reason&&<p>{pending.reason}</p>}
    <Space wrap><Select disabled={!!caseInfo||!!pending} aria-label="证据分集" value={episode} options={episodes.map(e=>({value:e.id,label:'第 '+e.position+' 集'}))}
      onChange={id=>{setEpisode(id);setFrame(0);clearPreview();}}/>
      <label>原片帧号 <InputNumber disabled={!!caseInfo} aria-label="原片帧号" min={0} max={last} precision={0} value={frame} onChange={v=>{setFrame(v??0);clearPreview();}}/></label>
      {pending?<label>秒数 <InputNumber aria-label="原片秒数" min={0} max={last/24} step={.25} precision={2} value={frame/24}
        onChange={v=>{setFrame(Math.min(last,Math.round((v??0)*24)));clearPreview();}}/></label>:<span>{(frame/24).toFixed(2)} 秒</span>}
      <Button onClick={()=>setPreview(base+'/episodes/'+episode+'/evidence/'+frame)}>载入原片</Button>
      {reference&&<Button onClick={onCancel}>取消调整</Button>}</Space>
    {preview && <><p>在原片上拖动框选资产。场景也可以使用整幅画面。</p>
      <div className="evidence-crop" onPointerDown={e=>{if(!ready)return; e.currentTarget.setPointerCapture(e.pointerId);start.current=point(e);setBox(null);}}
        onPointerMove={drag} onPointerUp={e=>{drag(e);start.current=null;}} onPointerCancel={()=>{start.current=null;}}>
        <img alt="补录用原片" src={preview} draggable={false} onLoad={()=>setReady(true)} onError={()=>setReady(false)}/>
        {box && <i style={{left:box[0]*100+'%',top:box[1]*100+'%',width:box[2]*100+'%',height:box[3]*100+'%'}}/>}</div>
      <div><Button size="small" disabled={!ready} onClick={()=>setBox([0,0,1,1])}>使用整幅画面</Button></div>
      <Space wrap>{!reference&&<><Select disabled={!!caseInfo||!!pending} aria-label="补录类型" value={kind} options={Object.entries(kinds).map(([value,label])=>({value,label}))}
        onChange={v=>{setKind(v);setTarget('');setName('');setLook('');}}/>
        <Select aria-label="补录归属" value={target} onChange={setTarget} style={{minWidth:170}} options={[{value:'',label:'新增'+kinds[kind]},
          ...assets.filter(a=>a.kind===kind).map(a=>({value:a.candidate,label:a.name}))]}/>
        {!target && <Input placeholder={kinds[kind]+'名称'} value={name} maxLength={54} onChange={e=>setName(e.target.value)}/>}
        {needsLook && <Input placeholder="造型名称" value={look} maxLength={48} onChange={e=>setLook(e.target.value)}/>}</>}
        <Button loading={busy} disabled={!ready || !box || !box[2] || !box[3] || (!target&&!name.trim()) || (needsLook&&!look.trim())}
          onClick={submit}>{reference?'保存截图':'保存出场证据'}</Button></Space></>}
  </details>;
}
export default function Director({run,path,request,act,busy,openModel,currentImageId,refreshDesign,requestedAsset}) {
  const [target,setTarget]=useState('');
  const [filter,setFilter]=useState('all');
  const [newLook,setNewLook]=useState('');
  const [binding,setBinding]=useState('');
  const [assetUri,setAssetUri]=useState('');
  const [reference,setReference]=useState(null);
  const [evidenceCase,setEvidenceCase]=useState(null);
  const [pendingReference,setPendingReference]=useState(null);
  const [confirmReparse,setConfirmReparse]=useState(false);
  const [selectEpisodes,setSelectEpisodes]=useState(false);
  const [episodesToReparse,setEpisodesToReparse]=useState([]);
  const [characterReview,setCharacterReview]=useState(null);
  const [characterResult,setCharacterResult]=useState(null);
  const recentCharacterReview=useRecentResult(characterResult?.finishedAt);
  const reparseResult=run.evidence_reparse_result;
  const episodeReparseResult=run.episode_reparse_result;
  const recentReparse=useRecentResult(reparseResult?.finished_at);
  const recentEpisodeReparse=useRecentResult(episodeReparseResult?.finished_at);
  const showReparseResult=reparseResult&&(reparseResult.error||recentReparse);
  const showEpisodeReparseResult=episodeReparseResult&&(episodeReparseResult.error||recentEpisodeReparse);
  const board=run.board;
  const agent=run.agent;
  if(!board?.shared || !agent && run.state!=='design')return null;
  const provisional=agent?.inventory_stage==='episodes';
  const canAdjustReference=agent?.vision && !board.released && (
    (agent.phase==='plan' && ['design','cancelled'].includes(run.state)) || (provisional && run.state==='failed') ||
    (['identities','art'].includes(agent.phase) && ['design','failed','needs_services','cancelled'].includes(run.state)));
  const draft=(provisional?run.agent_preview:agent?.assets) || [];
  const pendingAssets=run.pending_asset_evidence||[];
  const pendingCharacters=pendingAssets.filter(a=>a.kind==='characters'&&a.pending_evidence).length;
  const images=Object.values(board.images);
  if(!agent && images.length)return null;
  const base=path+'/'+run.id;
  const command=(action,options={},onError)=>act(base+'/agent',{action,revision:board.revision,...options},onError);
  const issues=agent?.issues || [];
  const issueIndex=issues.findIndex(i=>i.requires_review);
  const issue=issues[issueIndex];
  const mergeIssue=issue?.type==='asset_merge';
  const boxIssue=issue?.type==='missing_box';
  const waitingIds=(run.redraw_waiting_ids||[]).filter(id=>board.images[id]?.status==='waiting_base');
  const waitingAssets=images.filter(i=>i.status==='waiting_base'&&(!waitingIds.length||waitingIds.includes(i.id)));
  const eligibleAssets=waitingAssets.filter(i=>i.refs.every(id=>['approved','ready'].includes(board.images[id]?.status)));
  const total=run.episodes.reduce((n,e)=>n+e.clips.reduce((s,c)=>s+(c.video_jobs||0),0),0);
  const ready=run.state==='design' && images.length>0 && images.every(i=>['approved','ready'].includes(i.status));
  const episodes=new Map(run.episodes.map(e=>[e.id,e]));
  const epMap=Object.fromEntries(run.episodes.map(e=>[e.id,e.position]));
  const canEditCharacters=agent?.can_edit_characters &&
    draft.filter(a=>a.kind==='characters'&&!a.parent).length>1;
  const characterReviewPairs=canEditCharacters?agent.character_review_pairs||[]:[];
  const autoSummary=agent?.auto_character_summary;
  const autoSettings=agent?.auto_character_review||defaultAutoReview;
  const modelReview=canEditCharacters?run.character_recheck_result:null;
  const characterName=id=>draft.find(a=>a.candidate===id)?.name;
  const reparseCandidates=pendingAssets.filter(a=>a.pending_evidence);
  const reparseEpisodes=[...new Set(reparseCandidates.map(a=>epMap[a.episode]))].sort((a,b)=>a-b);
  const canReparseEpisodes=run.restart_options?.inventory;
  const resetInventory=run.restart_options?.reset_inventory;
  const extraScans=run.episodes.filter(e=>e.clips.length&&!episodesToReparse.includes(e.id)&&
    !run.restart_options?.reusable_scans.includes(e.id));
  const pendingDesigns=images.filter(i=>i.status==='pending').length;
  const reviewed=run.episodes.flatMap(e=>e.clips).filter(c=>c.audit?.decision==='pass').length;
  const flagged=run.episodes.flatMap(e=>e.clips).filter(c=>c.audit?.decision==='check'&&!c.approval).length;
  const phaseLabels={plan:'制作计划待确认',identities:'基础形象待核准',art:'资产定稿',production:'分集制作',delivery:'成片已就绪',completed:'整剧已交付'};
  const planning=run.state==='needs_model'?'等待连接视觉模型':agent?.inventory_complete?'资产解析已完成':
    agent?.scan_mode==='video'?'分集视频识别与截图':agent?.first_count && agent.processed>=agent.first_count?'复查遗漏':'首轮解析';
  const plannedCount=agent?.vision?draft.filter(a=>a.sightings?.length).length:draft.length;
  const evidenceUrl=(episode,frame)=>base+'/episodes/'+episode+'/evidence/'+frame;
  const sourceLink=a=>base+'/episodes/'+a.episode+(a.sample!=null?'/evidence/'+a.sample:'/source-frame/'+a.index);
  const localBoxes=new Map((board.discovery?.items||[]).map(a=>[a.id,a.rect]));
  function thumbnail(a){
    const box=a.rect||localBoxes.get(a.candidate);
    return <span className="asset-thumb"><ReferenceImage href={sourceLink(a)} label={a.name+'原片截图'}
      box={box} episode={episodes.get(a.episode)}/></span>;
  }
  function evidenceGallery(asset){
    const sightings=[...asset.sightings].sort((a,b)=>epMap[a.episode]-epMap[b.episode]||a.index-b.index);
    const candidates=new Map();
    for(const {episode,first,last} of sightings){
      for(const sample of [first,last]){
        if(episode!==asset.episode||sample!==asset.sample)candidates.set(episode+'/'+sample,{episode,sample});
      }
    }
    return <>
      {candidates.size>0&&<div className="source-candidates">
        {[...candidates.values()].slice(0,6).map(({episode,sample})=>{
          const label='第 '+epMap[episode]+' 集 · '+(sample/24).toFixed(2)+' 秒';
          const href=evidenceUrl(episode,sample);
          return <div key={href}><PreviewButton src={href} title={'候选原片 '+label} doubleClick>
            <img loading="lazy" src={href} alt={'候选原片 '+label}/><small>{label}</small></PreviewButton>
            {canAdjustReference&&<Button size="small" type="link" onClick={()=>setReference({asset,frame:{episode,sample}})}>框选此帧</Button>}
          </div>;
        })}
      </div>}
      <details><summary>出场时间记录</summary><ul className="evidence-times">
        {sightings.map(v=><li key={v.episode+'-'+v.index}>第 {epMap[v.episode]} 集 · 片段 {v.index+1} · {v.count} 个取样时刻 · <PreviewButton
          src={evidenceUrl(v.episode,v.first)} title={asset.name+' · '+(v.first/24).toFixed(2)+' 秒'} text>{(v.first/24).toFixed(2)} 秒</PreviewButton>
          {v.last!==v.first && <> 至 <PreviewButton src={evidenceUrl(v.episode,v.last)}
            title={asset.name+' · '+(v.last/24).toFixed(2)+' 秒'} text>{(v.last/24).toFixed(2)} 秒</PreviewButton></>}</li>)}
      </ul></details>
    </>;
  }
  return <section className="director-panel"><div className="pane-title"><h3>整剧制作 Agent</h3>
    {run.reparsing_episodes?<Button size="small" loading>正在重新解析分集</Button>:
      agent&&run.episodes.some(e=>e.clips.length>0)&&<Space wrap>
        <Button size="small" disabled={busy||!canReparseEpisodes} onClick={()=>{setEpisodesToReparse([]);setSelectEpisodes('selected');}}>重新解析指定分集</Button>
        <Button size="small" disabled={busy||!canReparseEpisodes} onClick={()=>{setEpisodesToReparse(run.episodes.filter(e=>e.clips.length).map(e=>e.id));setSelectEpisodes('all');}}>重新解析全剧</Button>
      </Space>}
    </div>
    <Modal open={Boolean(selectEpisodes)} title={selectEpisodes==='all'?'确认重新解析全剧':'确认重新解析指定分集'} okText={resetInventory?'确认清空并重新解析':'确认重新解析'} cancelText="取消"
      onCancel={()=>setSelectEpisodes(false)} confirmLoading={busy}
      okButtonProps={{danger:resetInventory,disabled:!canReparseEpisodes||!episodesToReparse.length}}
      onOk={async()=>{if(await command('restart_inventory',{episode_ids:episodesToReparse,reset_downstream:resetInventory}))setSelectEpisodes(false);}}>
      {resetInventory&&<Alert showIcon type="warning" title="将清空当前制作版本全剧的下游结果"
        description="资产定稿图、台词、分镜、手工修改的提示词、所有视频版本和合成成片都会丢失，无法恢复。已上传的原片保留。"/>}
      {selectEpisodes==='all'?<p>将重新读取全部 {episodesToReparse.length} 集原片，重新识别并汇总全剧资产。</p>:
        <Select mode="multiple" aria-label="选择重新解析的分集" placeholder="选择分集"
          value={episodesToReparse} onChange={setEpisodesToReparse} style={{width:'100%'}}
          options={run.episodes.filter(e=>e.clips.length>0).map(e=>({value:e.id,label:'第 '+e.position+' 集 · '+e.filename}))}/>}
      {selectEpisodes==='selected'&&episodesToReparse.length>0&&extraScans.length>0&&
        <p>第 {extraScans.map(e=>e.position).join('、')} 集缺少可复用的独立解析记录，本次也会重新解析。</p>}
      <p>工作台将重新汇总全剧资产。发送给视觉模型的原片按接口计费。</p>
    </Modal>
    {showEpisodeReparseResult&&<Alert showIcon type={episodeReparseResult.error?'error':'success'}
      title={'原片重新解析'+(episodeReparseResult.error?'中断':'完成')+' · 已完成 '+episodeReparseResult.completed+' / '+episodeReparseResult.episodes.length+' 集'}
      description={episodeReparseResult.error?[episodeReparseResult.failure_location||(episodeReparseResult.interrupted_episode?'第 '+episodeReparseResult.interrupted_episode+' 集':''),episodeReparseResult.error].filter(Boolean).join(' · '):('新增 '+episodeReparseResult.added+' 项资产，补充 '+episodeReparseResult.appearances+' 条出场记录。')}/>}
    {agent && <><p>视觉模型分析 · {agent.phase==='planning'?planning+(agent.sample_count?' · '+agent.processed+' / '+agent.sample_count+' 帧':''):phaseLabels[agent.phase]}
      {agent.brief && ' · '+agent.brief}</p>
      {run.character_auto_reviewing&&<Alert showIcon type="info" title="正在自动复核角色"
        description={autoSummary?.current?
          [characterName(autoSummary.current.source),characterName(autoSummary.current.target)].join('、')+
            ' · 本组第 '+autoSummary.current.attempt+' 次 · 全剧 '+autoSummary.used+' / '+autoSettings.total_attempts+' 次':
          '正在检查需要复核的角色。'}/>}
      {run.state==='needs_model' && <Alert type="info" title={run.note} action={<Space><Button type="link" onClick={()=>openModel(()=>act(base+'/resume',{}))}>连接模型</Button><Button onClick={()=>act(base+'/resume',{})}>连接后继续</Button></Space>}/>}
      {agent.phase==='plan' && run.state==='design' && issue && <section><h4>待核对资产 · 剩余 {issues.filter(i=>i.requires_review).length} 项</h4>
        <PreviewButton src={evidenceUrl(issue.episode,issue.sample)} title={issue.asset_name||'待核对原片'} text>
          第 {epMap[issue.episode]} 集 · {(issue.sample/24).toFixed(1)} 秒原片</PreviewButton>
        <p>{issue.reason}</p>
        {mergeIssue && <Space wrap align="start">
          {[issue.asset,...issue.candidates].map((id,i)=>{
            const asset=draft.find(a=>a.candidate===id);
            if(!asset)return null;
            const time=asset.sample/24;
            return <div key={id}><PreviewButton src={sourceLink(asset)} title={asset.name+' · 原片截图'} doubleClick>{thumbnail(asset)}</PreviewButton>
              <strong>{i===0?'待归并':'候选'} · {asset.name} · 第 {epMap[asset.episode]} 集</strong>
              <video className="studio-player" title={asset.name} controls preload="none"
                src={path.slice(0,-'/productions'.length)+'/videos/'+asset.episode+'/file#t='+Math.max(time-2,0)+','+(time+3)}/></div>;
          })}
        </Space>}
        {(mergeIssue||agent.scan_mode!=='video') &&
          <AttemptReview key={issueIndex} item={issue} limit={agent.max_attempts??3} busy={busy} onContinue={max_attempts=>command('investigate',{max_attempts})}/>}
        {boxIssue?<Space wrap><Button type="primary" onClick={()=>setEvidenceCase({index:issueIndex,case:issue})}>框选原片证据</Button>
          <Button loading={busy} onClick={()=>command('resolve',{issue:issueIndex,target:'ignore'})}>此疑点无需转绘</Button></Space>:<>
        <Select style={{minWidth:220}} aria-label="确认归属" value={target||undefined} placeholder={mergeIssue?'选择合并目标或分别保留':'选择归属或无需处理'} onChange={v=>{setTarget(v);setNewLook('');}}
          options={mergeIssue?[{value:'keep',label:'分别保留'},...draft.filter(a=>issue.candidates.includes(a.candidate))
            .map(a=>({value:a.candidate,label:a.name+' · 第 '+epMap[a.episode]+' 集'}))]:
            [{value:'ignore',label:'确认此疑点无需转绘'},...draft.map(a=>({value:a.candidate,label:kinds[a.kind]+' · '+a.name}))]}/>
        {!mergeIssue && draft.some(a=>a.candidate===target && a.kind==='characters' && !a.parent) &&
          <Input value={newLook} onChange={e=>setNewLook(e.target.value)} placeholder="为此角色登记新的造型名称" maxLength={48}/>}
        <Button disabled={!target || (!mergeIssue && draft.some(a=>a.candidate===target && a.kind==='characters' && !a.parent) && !newLook.trim())}
          onClick={async()=>{if(await command('resolve',{issue:issueIndex,target,new_look:newLook})){setTarget('');setNewLook('');}}}>保存核对结果</Button></>}</section>}
      {run.state==='design'&&['identities','art'].includes(agent.phase)&&pendingDesigns>0&&
        <Popconfirm title={'生成 '+pendingDesigns+' 张待处理的资产图？'} description="按图片模型接口计费。"
          okText="确认生成" cancelText="取消" onConfirm={()=>command('execute')}>
          <Button disabled={busy}>生成待处理的定稿</Button>
        </Popconfirm>}
      {['identities','art','production','delivery','completed'].includes(agent.phase)&&images.length>0&&
        <Storyboard run={run} path={path} act={act} busy={busy} currentImageId={currentImageId} refreshDesign={refreshDesign}
          requestedAsset={requestedAsset}/>}
      {agent.phase==='identities'&&waitingAssets.length>0&&
        <Button type="primary" loading={busy} disabled={run.state!=='design'||!eligibleAssets.length} onClick={()=>command('looks')}>
          {eligibleAssets.length?`核准基础形象，生成 ${eligibleAssets.length} 张关联定稿`:'等待关联角色出图'}
        </Button>}
      {agent.phase==='plan' && run.state==='design' && <>
        {autoSummary&&<p>自动角色复核已用 {autoSummary.used} / {autoSettings.total_attempts} 次，
          归集 {autoSummary.merged} 组，确认分别保留 {autoSummary.separate} 组。</p>}
        {autoSummary?.error&&<Alert showIcon type="warning" title="自动角色复核已中断" description={autoSummary.error}/>}
        {recentCharacterReview&&characterResult.model&&<Alert showIcon type="success" title={characterResult.title}/>}
        {modelReview&&<Alert showIcon type={modelReview.error?'error':modelReview.decision==='unclear'?'warning':'info'}
          title={[characterName(modelReview.source),characterName(modelReview.target)].join('、')+
            ' · '+(modelReview.error?'复核未完成':{merge:'建议归集',separate:'建议分别保留',unclear:'证据不足'}[modelReview.decision])}
          description={<>
            <p>{modelReview.error||modelReview.reason}</p>
            {modelReview.decision==='merge'&&<p>保留「{characterName(modelReview.target)}」，并入「{characterName(modelReview.source)}」。</p>}
            {!!modelReview.moves?.length&&<ul>{modelReview.moves.map((move,i)=><li key={i}>
              第 {epMap[move.episode]} 集「{move.name}」的 {move.count} 条出场归给「{move.target_name}」
            </li>)}</ul>}
            {['merge','separate'].includes(modelReview.decision)&&<Button type="primary" size="small" loading={busy}
              onClick={async()=>{
                if(await command('accept_character_review')){
                  const title=modelReview.decision==='merge'?'已应用角色归集方案':'已确认两条角色分别保留';
                  setCharacterResult({title,model:true,finishedAt:new Date().toISOString()});
                }
              }}>{modelReview.decision==='merge'?'应用归集方案':'确认分别保留'}</Button>}
          </>}/>}
        {characterReviewPairs.length>0&&<section className="character-conflicts">
          <h4>疑似重复角色</h4>
          <Table size="small" rowKey={row=>row.source+'/'+row.target} dataSource={characterReviewPairs}
            pagination={{pageSize:4,hideOnSinglePage:true,showSizeChanger:false}}
            columns={[
              {title:'待复核角色',render:(_,row)=>[row.source,row.target].map(characterName).join('、')},
              {title:'复核线索',render:(_,row)=><>
                <div>{row.count?'第 '+epMap[row.episode]+' 集 '+(row.sample/24).toFixed(2)+' 秒同框冲突'+
                  (row.count>1?' 等 '+row.count+' 处':''):row.previously_separate?'曾判分别保留':'名称相近或已有归集线索'}</div>
                {!!row.attempts&&<div><small>已自动复核 {row.attempts} 次{row.last_reason&&' · '+row.last_reason}</small></div>}
              </>},
              ...(characterReviewPairs.some(row=>row.count>0)?[{title:'原片证据',render:(_,row)=>
                row.count>0&&<Button size="small" disabled={busy} onClick={()=>setCharacterReview({
                  asset:draft.find(a=>a.candidate===row.source),initialTarget:row.target,
                })}>查看同框证据</Button>}]:[]),
            ]}/>
        </section>}
        <p>此次计划生成 {plannedCount} 张资产图，视频任务暂不启动。</p>
        {agent.vision && <EvidenceEditor episodes={run.episodes} assets={draft} base={base} command={command} busy={busy}/>}
        <Modal open={!!evidenceCase} title="框选原片证据" width={720} footer={null} onCancel={()=>setEvidenceCase(null)}>
          {evidenceCase && <EvidenceEditor key={evidenceCase.index} caseInfo={evidenceCase} onCancel={()=>setEvidenceCase(null)}
            episodes={run.episodes} assets={draft} base={base} command={command} busy={busy}/>}
        </Modal>
        {plannedCount>0 ? <Button type="primary" disabled={busy || !!issue} onClick={()=>command('execute')}>确认计划，生成 {plannedCount} 张资产图</Button>
        : <Alert type="warning" title="当前没有可用资产，请核对原片并补录出场证据。"/>}</>}
      {ready && !board.released && ['art','production'].includes(agent.phase) && <>
        <details><summary>绑定方舟素材库参考（选填）</summary><p>账户要求真人形象预登记时，将对应定稿在方舟获得的 asset:// 地址绑定到具体造型。</p>
          <Space wrap><Select aria-label="选择定稿" placeholder="选择定稿" style={{minWidth:160}} value={binding||undefined}
            options={images.map(i=>({value:i.id,label:i.name}))} onChange={id=>{setBinding(id);setAssetUri(images.find(i=>i.id===id)?.provider_asset||'');}}/>
            <Input aria-label="方舟素材 URI" placeholder="asset://…" value={assetUri} onChange={e=>setAssetUri(e.target.value)}/>
            <Button disabled={!binding} loading={busy} onClick={()=>act(base+'/assets/'+binding+'/binding',{revision:board.revision,asset_uri:assetUri.trim()})}>保存绑定</Button></Space></details>
        <p>确认资产定稿后，工作台将准备原文、目标语言台词和分镜提示词，供你逐段审阅。</p>
        <Button type="primary" loading={busy} disabled={pendingCharacters>0} onClick={()=>command('release')}>确认定稿，准备分镜</Button></>}
      {agent.phase==='production' && <p>全剧计划 {total} 个视频任务{agent.vision?' · 视觉抽检已通过 '+reviewed+' 段，待人工复核 '+flagged+' 段':' · 人工逐镜复核'}</p>}
      <details><summary>Agent 执行记录</summary><ul>{agent.events.map((e,i)=><li key={i}>{e.message}</li>)}</ul></details></>}
    {canAdjustReference && <Modal open={!!reference} title="调整资产原片截图" width={720} footer={null} onCancel={()=>setReference(null)}>
          {reference && <EvidenceEditor key={reference.asset.candidate} reference={reference.asset} selectedFrame={reference.frame} onCancel={()=>setReference(null)}
            episodes={run.episodes} assets={draft} base={base} command={command} busy={busy}/>}
        </Modal>}
    {canAdjustReference&&!provisional&&<Modal open={!!pendingReference} title="定位原片截图" width={720} footer={null} onCancel={()=>setPendingReference(null)}>
      {pendingReference&&<EvidenceEditor key={pendingReference.candidate} pending={pendingReference}
        episodes={run.episodes} assets={draft} base={base} command={command} busy={busy} onCancel={()=>setPendingReference(null)}/>}
    </Modal>}
    {provisional && !draft.length && !pendingAssets.length && <Alert type="info" showIcon
      title="目前没有可显示的资产证据" description="模型调用结果和实际保存的资产会分别显示。继续制作后，可在这里查看分集识别进度。"/>}
    {characterReview&&canEditCharacters&&<CharacterReview {...characterReview} assets={draft} episodes={run.episodes}
      base={base} revision={board.revision} request={request} command={command} busy={busy}
      onCancel={()=>setCharacterReview(null)} onDone={title=>setCharacterResult({title,finishedAt:new Date().toISOString()})}/>}
    {draft.length>0 && <section className="asset-inventory"><div className="pane-title"><h3>{provisional?'已定位的分集资产':'计划资产'}</h3><Tag>{draft.length} 项</Tag></div>
      {recentCharacterReview&&!characterResult.model&&<Alert showIcon type="success" title={characterResult.title}/>}
      <Segmented aria-label="筛选资产" value={filter} onChange={setFilter} options={[{label:'全部',value:'all'},{label:'角色',value:'characters'},{label:'造型',value:'looks'},{label:'场景',value:'settings'},{label:'道具',value:'props'}]}/>
      <Table size="small" rowKey="candidate" scroll={{x:420}} dataSource={draft.filter(a=>filter==='all'||(a.parent?'looks':a.kind)===filter)}
        pagination={{pageSize:8,hideOnSinglePage:true,showSizeChanger:false}} locale={{emptyText:'没有此类资产'}}
        expandable={{rowExpandable:a=>!!a.sightings?.length,expandedRowRender:evidenceGallery}}
        columns={[{title:'资产',render:(_,a)=><div className="asset-cell"><PreviewButton src={sourceLink(a)} title={a.name+' · 原片截图'} doubleClick>{thumbnail(a)}</PreviewButton>
          <span><strong>{a.name}</strong><small>{a.parent?'角色造型':kinds[a.kind]}
            {agent?.scan_mode==='video' && (a.manual_reference?' · 已校正截图':' · 模型候选截图')}</small></span></div>},
          {title:'设计依据',render:(_,a)=>a.direction||a.reason},
          {title:'原片证据',width:150,render:(_,a)=><Space wrap size="small"><PreviewButton src={sourceLink(a)} title={a.name+' · 原片证据'} text>
            第 {epMap[a.episode]} 集 · {a.index+1} 段{a.sample!=null?' · '+(a.sample/24).toFixed(2)+' 秒':''}</PreviewButton>
            {canAdjustReference && <Button size="small" disabled={busy} onClick={()=>setReference({asset:a})}>调整截图</Button>}
            {canEditCharacters&&a.kind==='characters'&&<>
              {!a.parent&&<Button size="small" disabled={busy} onClick={()=>setCharacterReview({asset:a})}>归集角色</Button>}
            </>}</Space>}]}/>
    </section>}
    {(pendingAssets.length>0||run.reparsing_evidence||showReparseResult) && <section className="asset-inventory">
      <div className="pane-title"><h3>待定位截图的资产</h3><Space wrap>
        <Tag>{pendingAssets.length} 项</Tag>
        {run.reparsing_evidence?<Button size="small" loading>正在重新解析</Button>:
          canAdjustReference&&!provisional&&reparseCandidates.length>0&&
          <Button size="small" disabled={busy} onClick={()=>setConfirmReparse(true)}>重新解析待定位资产</Button>}
      </Space></div>
      {pendingAssets.length>0&&<p>系统会自动归集证据齐全的资产。这里列出截图或出场归属仍待确认的记录。</p>}
      {showReparseResult&&<Alert showIcon type={reparseResult.error?'error':reparseResult.located===reparseResult.total?'success':'info'}
        title={(reparseResult.error?'重新解析中断':'重新解析完成')+'，已定位 '+reparseResult.located+' / '+reparseResult.total+' 项'}
        description={reparseResult.error}/>}
      {pendingCharacters>0&&<Alert showIcon type="warning" title={pendingCharacters+' 项角色待处理，暂不能开始音画制作。'}/>}
      {pendingAssets.length>0&&<Table size="small" rowKey="candidate" dataSource={pendingAssets} pagination={{pageSize:8,hideOnSinglePage:true,showSizeChanger:false}}
        columns={[{title:'资产',dataIndex:'name'},{title:'类别',render:(_,a)=>kinds[a.kind]},
          {title:'分集',render:(_,a)=>'第 '+epMap[a.episode]+' 集'},
          {title:'原片证据',render:(_,a)=><Space wrap>
            {a.sample!=null?<PreviewButton src={evidenceUrl(a.episode,a.sample)} title={a.name+' · 原片证据'} text>
              {(a.sample/24).toFixed(2)} 秒原片</PreviewButton>:'待确认'}
            {canAdjustReference&&!provisional&&a.pending_evidence&&<>
              <Button size="small" disabled={busy} onClick={()=>setPendingReference(a)}>定位截图</Button>
              <Popconfirm title="确认此资产无需参与转绘？" okText="确认" cancelText="取消"
                onConfirm={()=>command('omit_candidate',{candidate:a.candidate})}>
                <Button type="link" size="small" disabled={busy}>无需转绘</Button>
              </Popconfirm>
            </>}</Space>}]}/>}
      <Modal open={confirmReparse} title="确认重新解析待定位资产" okText="确认重新解析" cancelText="取消"
        onCancel={()=>setConfirmReparse(false)} confirmLoading={busy}
        okButtonProps={{disabled:!canAdjustReference||!reparseCandidates.length}}
        onOk={async()=>{if(await command('reparse_candidates'))setConfirmReparse(false);}}>
        <p>本次重新解析第 {reparseEpisodes.join('、')} 集原片中的 {reparseCandidates.length} 项待定位资产。</p>
        <p>原片会发给已配置的视觉模型，按模型接口计费。解析结果更新原片证据和分镜绑定，匹配到的角色会沿用已有定稿，新增资产会进入定稿队列。</p>
      </Modal>
    </section>}
  </section>;
}
