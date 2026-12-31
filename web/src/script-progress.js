import {assetScope} from './script-asset-scope.js';

export function queuedVideoPending(entry, shot) {
  return !shot?.frames || shot.retaking || (entry.from_version_count!=null &&
    (shot.versions?.items?.length||0)<=entry.from_version_count);
}

export function progressFor(run) {
  if (run.phase==='prompts') return [run.prompt_done,run.prompt_total,'条分镜提示词已保存'];
  if (run.phase==='plan') {
    return [run.episodes.reduce((sum,ep)=>sum+ep.planned,0),run.episodes.reduce((sum,ep)=>sum+ep.sections,0),'批已解析'];
  }
  if (run.phase==='assets') {
    if (run.asset_total) return [run.asset_total-run.asset_queue.length,run.asset_total,'张参考图已出'];
    const selection = assetScope(run,run.render_scope);
    return [selection.assets.length-selection.missing.length,selection.assets.length,'张参考图已出'];
  }
  const scope = run.render_scope;
  const episodes = scope?.episode ? run.episodes.filter(ep=>ep.position===scope.episode) : run.episodes;
  const shots = episodes.flatMap(ep=>ep.shots.filter(shot=>!scope?.shot || shot.number===scope.shot));
  const queue = run.render_queue||[];
  const queuedDone = queue.filter(entry=>!queuedVideoPending(entry,
    run.episodes.find(ep=>ep.position===entry.episode)?.shots.find(shot=>shot.number===entry.shot))).length;
  return [shots.filter(shot=>shot.frames&&!shot.retaking).length+queuedDone,shots.length+queue.length,
    queue.length||shots.some(s=>s.parts)?'段已完成':'个镜头已完成'];
}

const stages = {preparing:'准备提交',checking:'查询原任务',queued:'远端排队中',running:'远端生成中',
  retry:'暂时无法查询',unconfirmed:'远端尚未确认任务',downloading:'下载视频中',succeeded:'远端已完成',completed:'远端已完成'};

export function videoStatus(run,now=Date.now()) {
  const poll = run.video_poll;
  if (!run.active_shot || !poll || run.phase!=='render') return {};
  const stale = now-Date.parse(poll.checked_at)>45000;
  const warning = poll.error ? `${poll.error}。连续查询失败 ${poll.failures} 次，正在重试原任务。`
    : poll.stage==='unconfirmed'?'未在 H3 队列或历史中确认该任务，正在复查原编号。'
    : stale?'超过 45 秒未更新状态，当前进度可能已过期。':null;
  return {warning,label:stale?'状态待确认':stages[poll.stage]||'等待远端完成',
    lastSuccess:poll.last_success && new Date(poll.last_success).toLocaleTimeString('zh-CN',{hour12:false})};
}
