export function outfitAvailability(run) {
  const characters = new Map(run.assets
    .filter(asset => asset.kind === 'character' || asset.kind === 'outfit')
    .map(asset => [asset.id, asset.parent ?? asset.id]));
  const appearances = new Set();
  const editable = new Set();
  for (const episode of run.episodes) {
    for (const shot of episode.shots) {
      for (const reference of shot.references) {
        const character = characters.get(reference);
        if (character === undefined) continue;
        appearances.add(character);
        if (shot.editable) editable.add(character);
      }
    }
  }
  return {appearances, editable};
}

// Bind at submission granularity, but explain the choice using the actual cuts.
export function outfitAppearances(run, actorId) {
  const assets=new Map(run.assets.map(asset=>[asset.id,asset]));
  const result=[];
  for(const episode of run.episodes){
    const groups=new Map();
    const entries=[];
    for(const shot of episode.shots){
      if(!shot.editable)continue;
      const look=shot.references.map(id=>assets.get(id)).find(asset=>asset && (asset.parent??asset.id)===actorId);
      if(!look)continue;
      const parts=shot.parts?.filter(part=>part.references.includes(look.id));
      const cuts=parts?.length?parts:[shot];
      const places=shot.references.filter(id=>assets.get(id)?.kind==='location');
      const groupKey=[look.id,...places].join('/');
      if(!groups.has(groupKey))groups.set(groupKey,{
        key:groupKey,place:places.map(id=>assets.get(id).name).join('、')||'未标注场景',
        look:look.id===actorId?'角色原图':look.name,entries:[],
      });
      const entry={key:episode.position+'-'+shot.number,position:episode.position,number:shot.number,
        range:shot.last_number?shot.number+'–'+shot.last_number:String(shot.number),
        cuts,merged:!!shot.parts,hasPrompt:shot.prompt_ready||shot.prompt_edited};
      entries.push(entry);
      groups.get(groupKey).entries.push(entry);
    }
    if(entries.length)result.push({position:episode.position,title:episode.title,entries,groups:[...groups.values()]});
  }
  return result;
}
