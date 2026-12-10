import React, {useState} from 'react';
import {Button, InputNumber, Space} from 'antd';

export function LimitInput({value,onChange}) {
  return <label>每个疑点最多自主尝试 <InputNumber aria-label="每个疑点最多自主尝试次数" min={1} max={10}
    precision={0} value={value} onChange={v=>onChange(v??3)}/> 次</label>;
}

export const defaultAssetMergeLimit=60;

export function AssetMergeLimit({value,onChange}) {
  return <label>跨集资产核查总上限 <InputNumber aria-label="跨集资产核查总上限" min={0} max={1000}
    precision={0} value={value} onChange={v=>onChange(v??defaultAssetMergeLimit)}/> 次</label>;
}

export const defaultAutoReview={attempts_per_pair:2,total_attempts:12};

export function AutoReviewLimits({value,onChange}){
  return <Space wrap>
    <label>同一角色对最多 <InputNumber aria-label="每对角色复核上限" min={2} max={6} precision={0}
      value={value.attempts_per_pair} onChange={attempts=>onChange({...value,attempts_per_pair:attempts??2})}/> 次</label>
    <label>全剧自动复核最多 <InputNumber aria-label="全剧角色复核上限" min={0} max={100} precision={0}
      value={value.total_attempts} onChange={total=>onChange({...value,total_attempts:total??12})}/> 次</label>
  </Space>;
}

export function AttemptReview({item,limit,busy,onContinue}) {
  const [next,setNext]=useState(limit);
  const history=item.attempts||[];
  return <div><p>已自主尝试 {history.length} / {limit} 次{history.length>=limit?'，等待人工指令。':'。'}</p>
    {!!history.length && <details><summary>查看核查依据</summary><ol>{history.map(a=><li key={a.number}>
      第 {a.frames.join('、')} 帧 · {a.reason}{a.correction && (a.action==='awaiting_review'?' · 返工建议（待确认）':' · 返工要求')+' · '+a.correction}</li>)}</ol></details>}
    {history.length<10 && <details><summary>让 Agent 继续核查</summary><p>此上限应用到本版本的各项疑点，已有次数累计保留。</p>
      <Space wrap><LimitInput value={next} onChange={setNext}/><Button disabled={next<=history.length} loading={busy}
        onClick={()=>onContinue(next)}>按此上限继续</Button></Space></details>}</div>;
}
