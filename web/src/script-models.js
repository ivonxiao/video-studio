// Presets are configured connections. Several timelines can share one connection.
export function videoChoices(catalog, tracks, currentId) {
  const models = new Map(catalog.map(({value,label})=>[value,{value,label}]));
  const current = tracks.find(track=>track.id===currentId);
  const plans = [];
  for(const track of tracks){
    if(!track.preset_id)continue;
    if(!models.has(track.preset_id)){
      models.set(track.preset_id,{value:track.preset_id,label:track.model+'（历史配置）'});
    }
    // The server appends a timeline to the archive when leaving it. Return to
    // the last one used for this preset, including after refreshing the page.
    models.get(track.preset_id).target=track.id;
    if(track.preset_id===current?.preset_id){
      const name=track.id==='original'?'原版':'合并版';
      const plan={value:track.id,label:name+' · '+track.segments+' 段'};
      if(track.id==='original')plans.unshift(plan);
      else plans.push(plan);
    }
  }
  if(current?.preset_id)models.get(current.preset_id).target=current.id;
  return {models:[...models.values()],plans,current};
}
