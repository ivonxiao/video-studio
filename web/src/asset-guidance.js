export function photoApprovalStep(item,images){
  if(!item?.photo_people?.length||item.status==='approved')return '';
  const unresolved=item.refs.map(id=>images[id]).filter(role=>role&&role.status!=='approved');
  if(unresolved.length){
    const names=unresolved.map(role=>role.name).join('、');
    return unresolved.every(role=>role.status==='ready')
      ?`先核准${names}的形象，再转绘并核准照片。`
      :`先生成并核准${names}的基础形象，再转绘并核准照片。`;
  }
  return item.status==='ready'?'照片已出图，等待核准。':'关联角色已核准，可以生成这张照片。';
}
