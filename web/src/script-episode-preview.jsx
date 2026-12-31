import React, {useState} from 'react';
import {Alert, Button, Popconfirm, Select, Space, Tag} from 'antd';
import {EditOutlined, PlayCircleOutlined} from '@ant-design/icons';
import {approvalSummary, assetScope} from './script-asset-scope.js';
import {appPath} from './app-path.js';
import {SegmentTrack, timecode} from './episode-timeline.jsx';
import {queuedVideoPending} from './script-progress.js';

export default function ScriptEpisodePreview({
  episode, base, scope, activeShot, active, model, busy, onSelectTake, onGenerate, onPrompts, onSplit, onEdit, run, onReview, initialShot, onVideo, warning,
}) {
  const [number,setNumber] = useState(()=>initialShot ?? episode.shots.find(shot=>!shot.frames)?.number ?? 1);
  const [elapsed,setElapsed] = useState(0);
  const [autoPlay,setAutoPlay] = useState(false);
  const [error,setError] = useState(false);
  const [preview,setPreview] = useState(null);
  const video = run.phase==='prompts' && run.prompt_video?.episode===episode.position ? run.prompt_video : null;
  const queued = new Map((run.render_queue||[]).filter(entry=>entry.episode===episode.position).map(entry=>[entry.shot,entry]));
  const promptQueued = new Set((run.prompt_video_queue||[]).filter(entry=>entry.episode===episode.position).map(entry=>entry.shot));
  let total = 0;
  const inScope = active && (!scope?.episode || scope.episode===episode.position);
  const track = episode.shots.map(shot=>{
    const seconds = shot.frames ? shot.frames/24 : shot.seconds;
    const start = total;
    total += seconds;
    const parallel = video?.shot===shot.number ? video.state : null;
    const generating = parallel==='running' || active && activeShot?.episode===episode.position && activeShot.shot===shot.number;
    const entry = queued.get(shot.number);
    const waiting = parallel==='queued' || promptQueued.has(shot.number) || (entry && queuedVideoPending(entry,shot))
      || inScope && (!shot.frames||shot.retaking) && (!scope?.shot || scope.shot===shot.number);
    return {shot, seconds, start, end:total, job:{start:shot.number,label:'镜头 '+shot.number+(shot.last_number?'–'+shot.last_number:''), video_status:generating?'running':waiting?'waiting':null},
      take:shot.frames?{number:shot.versions.selected}:null};
  });
  if (!track.length) return null;
  const index = Math.max(0,track.findIndex(part=>part.shot.number===number));
  const part = track[index];
  const next = track[index+1];
  const shot = part.shot;
  const selection = {episode:episode.position,shot:shot.number};
  const review = assetScope(run,selection,true);
  const selected = shot.versions.selected;
  const playing = preview?.shot===shot.number && preview.selected===selected ? preview.version : selected;
  const comparing = playing!==selected;
  const version = shot.versions.items.find(v=>v.number===playing);
  const media = base+'/episodes/'+episode.position+'/shots/'+shot.number+'/video?track='+run.track_id+'&version='+playing;
  const choice = shot.video_override || model;
  const videoBusy = Boolean(part.job.video_status);
  const canRetake = run.can_regenerate || shot.can_queue_video;
  const joining = shot.can_queue_video || (shot.can_generate_during_prompts && ['queued','running'].includes(run.prompt_video?.state));
  const requiresBinding = choice?.requiresReference && !shot.references.length;
  const arranged = episode.arranged_family && episode.arranged_family===model?.family;
  const tooLong = !shot.video_override && shot.seconds>model?.maxSeconds;
  const tooMany = choice && shot.references.length>choice.limit;
  const writing = run.phase==='prompts' && ['running','queued'].includes(run.state)
    && (!scope?.episode || scope.episode===episode.position) && (!scope?.shot || scope.shot===shot.number);

  function select(target, play=false) {
    setPreview(null);
    setNumber(target.shot.number);
    setElapsed(0);
    setAutoPlay(play);
    setError(false);
  }

  return <section className="episode-timeline drama-timeline" aria-label={'第 '+episode.position+' 集镜头工作台'}>
    <div className="episode-monitor-grid drama-monitor-grid">
      <figure>
        <figcaption>{part.job.label} · {shot.seconds} 秒 · {shot.title} {playing && <Tag color={comparing?'orange':'blue'}>V{playing} · {comparing?'预览':'已选用'}</Tag>}</figcaption>
        <div className="episode-monitor-frame">
          {shot.frames ? <video key={media} controls playsInline preload="metadata" autoPlay={autoPlay}
            aria-label={'镜头 '+shot.number+' 视频'} src={appPath(media)}
            onTimeUpdate={event=>setElapsed(event.currentTarget.currentTime)}
            onEnded={()=>{if(!comparing && next?.shot.frames)select(next,true);}} onError={()=>setError(true)}/>
            : <div className="episode-monitor-empty">
              {part.job.video_status==='running'?(warning?'任务状态待确认':'正在生成镜头'):part.job.video_status==='waiting'?'镜头等待生成':'镜头待生成'}
            </div>}
        </div>
      </figure>
    </div>
    {version && <div className="drama-take-picker">
      <strong>视频版本</strong>
      <Select aria-label="预览视频版本" value={playing} style={{minWidth:148}} disabled={Boolean(busy)||shot.retaking}
        options={shot.versions.items.map(v=>({value:v.number,label:'V'+v.number+(v.number===selected?' · 已选用':' · 预览')}))}
        onChange={value=>{setPreview({shot:shot.number,selected,version:value});setAutoPlay(false);setElapsed(0);setError(false);}}/>
      <span>{version.model||shot.video_override?.label||run.video_model} · {version.resolution||shot.video_override?.resolution||run.video_resolution}</span>
      {comparing && run.can_regenerate && <Button type="primary" loading={busy==='select-version'} disabled={Boolean(busy)}
        onClick={()=>onSelectTake(shot.number,playing)}>选用 V{playing}</Button>}
      {!comparing && (canRetake||videoBusy) && <Button type="primary" loading={busy==='shot'}
        disabled={Boolean(busy)||videoBusy||run.stopping||!model||!review.cleared||requiresBinding||tooLong||tooMany}
        onClick={()=>onGenerate(shot.number,choice,shot)}>{videoBusy?(part.job.video_status==='running'?'新版本生成中':'新版本已排队'):
          joining?'新版本加入队列':'生成新版本'}</Button>}
      {shot.retaking && <Tag color="processing">{active?'正在生成新版本':'新版本待继续'}</Tag>}
      {!review.cleared && <span className="form-hint">{approvalSummary(review)}</span>}
      {comparing && <span className="form-hint">预览不改变选用版本。选用后需重新合成本集。</span>}
    </div>}
    <div className="episode-transport">
      <span className="episode-timecode">{timecode(part.start+Math.min(elapsed,part.seconds))} / {timecode(total)}</span>
      <Space wrap>
        {!shot.frames && shot.video_override && <span>{choice.label} · {choice.resolution}</span>}
        {writing && scope?.shot && <Tag color="processing">正在编写分镜提示词</Tag>}
        {shot.prompt_stale?<Tag color="warning">提示词待核对</Tag>:shot.has_prompt_draft?<Tag color="blue">新版草稿</Tag>
          :!shot.frames && shot.prompt_ready && <Tag color="blue">{shot.prompt_edited?'提示词已修改':'提示词已就绪'}</Tag>}
        <Button onClick={()=>onVideo(shot,comparing?playing:null)}>{comparing?'查看 V'+playing+' 提示词':shot.can_edit_video?'视频模型与提示词':'查看分镜提示词'}</Button>
        {!comparing && run.can_regenerate && shot.regenerable && <Button disabled={Boolean(busy)}
          onClick={()=>onPrompts({...selection,regenerate:true})}>重新生成本段提示词</Button>}
        {shot.editable && shot.parts && !shot.prompt_edited && model && <Popconfirm title="拆回原分镜？"
          description="保留原文和资产绑定，清除本段的自动提示词和单段设置。" onConfirm={()=>onSplit(shot.number)}>
          <Button disabled={Boolean(busy)}>拆开本段</Button>
        </Popconfirm>}
        {shot.editable && !shot.parts && <Button icon={<EditOutlined/>} onClick={()=>onEdit(episode,shot)}>编辑当前镜头</Button>}
        {shot.editable && !review.cleared && !requiresBinding && <Button type="primary" disabled={Boolean(busy)}
          onClick={()=>onReview(selection)}>核对本段资产</Button>}
        {arranged && shot.editable && !shot.regenerable && !shot.prompt_ready && !shot.prompt_stale && review.cleared && !requiresBinding &&
          <Button type="primary" disabled={Boolean(busy)||tooLong||tooMany} onClick={()=>onPrompts(selection)}>生成本段提示词</Button>}
        {!shot.frames && shot.prompt_ready && <Button type="primary" icon={<PlayCircleOutlined/>} loading={busy==='shot'}
          disabled={Boolean(busy) || videoBusy || run.stopping || (!shot.editable && !shot.can_generate_during_prompts && !shot.can_queue_video) ||
            !choice || shot.prompt_stale || tooLong || tooMany || !review.cleared || requiresBinding}
          onClick={()=>onGenerate(shot.number,choice)}>{videoBusy?(part.job.video_status==='running'?'生成中':'已排队'):
          joining?'加入生成队列':video?.shot===shot.number && video.state==='failed'?'重试当前段视频':'生成当前段'}</Button>}
      </Space>
    </div>
    {shot.editable && (requiresBinding || !review.cleared) && <p className="form-hint">
      {requiresBinding ? '自部署 H3 需要参考图，请编辑当前镜头并绑定资产。' : '当前镜头 · '+approvalSummary(review)}
    </p>}
    {shot.parts && <div className="drama-part-list">{shot.parts.map(p=><span key={p.number}>镜头 {p.number} · {p.title} · {p.seconds} 秒</span>)}</div>}
    <SegmentTrack shotTrack track={track} cursor={part.start+Math.min(elapsed,part.seconds)} segmentIndex={index}
      canPlay seek={start=>select(track.find(item=>item.start===start))}/>
    {tooMany && !shot.frames && <Alert type="warning" showIcon title={`当前段引用 ${shot.references.length} 项资产，所选模型最多支持 ${choice.limit} 张参考图`}/>}
    {error && <Alert type="error" showIcon title="当前镜头无法播放，请刷新后重试"/>}
  </section>;
}
