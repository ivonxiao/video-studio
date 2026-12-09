import React,{useState} from 'react';
import {Button, Checkbox, Input, Segmented} from 'antd';

const labels={characters:'角色',settings:'场景',props:'道具'};
export default function AssetCandidates({board, base, send, busy}) {
  const items=board.discovery?.items || [];
  const [kind,setKind]=useState(items.some(i=>i.kind==='characters')?'characters':'settings');
  const [limit,setLimit]=useState(6);
  const [choices,setChoices]=useState({});
  const saved=new Set(Object.values(board.images).map(i=>i.candidate));
  const group=items.filter(v=>v.kind===kind);
  const selected=Object.entries(choices).filter(([id])=>!saved.has(id)).map(([id,name])=>({id,name}));
  function select(id,value) {
    setChoices(current=>{const next={...current}; if(value===null)delete next[id];else next[id]=value;return next;});
  }
  if(!items.length) return null;
  return <section className="candidate-picker"><h4>原片资产候选</h4>
    <p>这些图直接取自原片。优先显示重复出现次数多的候选，同一角色选一张代表即可。侧脸、遮挡和不同装扮可能造成分组误差。</p>
    <Segmented value={kind} onChange={k=>{setKind(k);setLimit(6);}} options={Object.entries(labels).map(([value,label])=>({value,label:label+' '+items.filter(i=>i.kind===value).length}))}/>
    <div className="candidate-grid">{group.slice(0,limit).map((v,n)=>{
      const label=labels[kind]+(n+1), [x,y,w,h]=v.rect;
      return <div key={v.id}><svg viewBox={[x,y,w,h].join(' ')} aria-label={label+'原片裁切'} role="img">
        <image href={base+'/episodes/'+v.episode+'/source-frame/'+v.index} width="1" height="1" preserveAspectRatio="none"/></svg>
        <Checkbox disabled={saved.has(v.id)} checked={saved.has(v.id)||v.id in choices}
          onChange={e=>select(v.id,e.target.checked?label:null)}>{saved.has(v.id)?'已建资产':label} · {v.count} 个相似画面</Checkbox>
        {v.id in choices && <Input aria-label="资产名称" maxLength={64} value={choices[v.id]} onChange={e=>select(v.id,e.target.value)}/>}</div>;
    })}</div>
    {group.length>limit && <Button size="small" onClick={()=>setLimit(limit+6)}>查看更多候选</Button>}
    <Button disabled={!selected.length || selected.some(v=>!v.name.trim())} loading={busy}
      onClick={()=>send({action:'candidates',candidates:selected})}>为所选资产生成 {selected.length} 张定稿图</Button>
  </section>;
}
