export function assetScope(run, scope = {}, includeCompleted = false) {
  const episodes = scope.episode ? run.episodes.filter(ep=>ep.position===scope.episode) : run.episodes;
  const shots = episodes.flatMap(ep=>ep.shots.filter(shot=>(scope.regenerate ? shot.regenerable : scope.retake || includeCompleted || !shot.frames || shot.retaking)
    && (!scope.prompts || scope.regenerate || !shot.submitted && !shot.prompt_ready && !shot.prompt_edited)
    && !(scope.resume && shot.submitted) && (!scope.shot || scope.shot===shot.number)));
  const refs = new Set(shots.flatMap(shot=>shot.references));
  for (const asset of run.assets) if (refs.has(asset.id) && asset.parent) refs.add(asset.parent);
  const assets = run.assets.filter(asset=>refs.has(asset.id));
  const approved = new Set(assets.filter(asset=>asset.ready && asset.approved).map(asset=>asset.id));
  const queue = new Set(run.asset_queue || []);
  const eligible = asset=>!queue.has(asset.id) && (!asset.parent || approved.has(asset.parent) && !queue.has(asset.parent));
  const missing = assets.filter(asset=>!asset.ready);
  const ready = assets.filter(asset=>asset.ready && !asset.approved);
  const unbound = shots.filter(shot=>!shot.references.length);
  const empty = unbound.filter(shot=>!shot.no_reference_confirmed).length;
  const cleared = !empty && approved.size===refs.size;
  return {shots, assets, approved, eligible, missing, ready, empty, cleared, unbound,
    canPrepare:missing.some(eligible), canApprove:ready.some(eligible)};
}

export function approvalSummary(review) {
  return [
    review.assets.length && `已核准 ${review.approved.size} / ${review.assets.length} 项`,
    review.missing.length && `${review.missing.length} 项待出图`,
    review.ready.length && `${review.ready.length} 项待核准`,
    review.empty && `${review.empty} 个镜头待确认无需参考图`,
  ].filter(Boolean).join(' · ') || '请核对分镜引用的资产';
}

// Select only a shot whose own references, including any base identity, are approved.
export function firstTrial(episodes, review, model) {
  if (!model) return null;
  const eligible = new Set(review.assets.filter(asset=>review.approved.has(asset.id)
    && review.eligible(asset)).map(asset=>asset.id));
  for (const episode of episodes) {
    const shot = episode.shots.find(item=>item.editable && !item.frames && !item.prompt_stale &&
      (item.references.length ? item.references.length<=(item.video_override?.limit??model.limit) && item.references.every(ref=>eligible.has(ref))
        : item.no_reference_confirmed && !(item.video_override?.requiresReference??model.requiresReference)));
    if (shot) return {episode:episode.position, shot:shot.number};
  }
  return null;
}
