export function referenceLabel(format, index) {
  return format.replace('{}', String(index+1));
}

export function assetMarker(asset) {
  return '@【'+asset.name.replaceAll('】','］')+'】';
}

// Model slots are positional. Use names while editing, then renumber the entire
// prompt and the ordered image list together, including repeated mentions.
export function namedPrompt(text,format,assets) {
  const slots = new Map(assets.map((asset,i)=>[referenceLabel(format,i),assetMarker(asset)]));
  return text.replace(/<Picture \d+>|@图片\d+|图\d+/gu, label=>slots.get(label)??label);
}

export function compilePrompt(text,format,assets,original,implicit=[]) {
  const byMarker = new Map(assets.map(asset=>[assetMarker(asset),asset]));
  const used = new Set(implicit);
  let error = '';
  for (const marker of text.match(/@【[^】]*】/gu)||[]) {
    const asset = byMarker.get(marker);
    if (asset) used.add(asset.id);
    else error='找不到 '+marker+'，请重新选择资产';
  }
  if (text.replace(/@【[^】]*】/gu,'').includes('@【')) error='资产标记不完整，请重新选择资产';
  const references = [...new Set([...original.filter(id=>used.has(id)),...used])];
  const prompt = text.replace(/@【[^】]*】/gu,marker=>{
    const id = byMarker.get(marker)?.id;
    return id ? referenceLabel(format,references.indexOf(id)) : marker;
  });
  return {references,prompt,error};
}

export function speakerBindings(speaker,ordered,assets) {
  const names = speaker.split(/[、，,／/和与]+/u).map(name=>name.trim());
  return ordered.flatMap((asset,index)=>{
    const actor = asset.parent ? assets.find(item=>item.id===asset.parent) : asset;
    return actor?.kind==='character' && (speaker===actor.name || names.includes(actor.name)) ? [index] : [];
  });
}

// Revisions identify stored images. Gallery numbers are display labels only.
export function referencePreview(assets, versions, original=false) {
  const snapshots = new Map(versions?.map(item=>[item.id,item.revision]));
  const canCompare = assets.length>0 && assets.every(asset=>snapshots.has(asset.id));
  const history = original && canCompare;
  const items = assets.map(asset=>{
    const current = asset.image_revision ?? 0;
    const saved = snapshots.get(asset.id);
    const revision = history ? saved : current;
    const number = asset.version_history?.find(item=>item.version===revision)?.number;
    return {
      asset, number, unavailable:!history && !asset.ready,
      changed:saved!=null && saved!==current && !!asset.ready && !!asset.approved,
      path:'/assets/'+asset.id+(history?'/references/'+revision:'?v='+revision),
    };
  });
  return {canCompare, history, items};
}
