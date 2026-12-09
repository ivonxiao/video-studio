import React, {useState} from 'react';
import {Button, InputNumber, Space} from 'antd';

export function LimitInput({value,onChange}) {
  return <label>每个疑点最多自主尝试 <InputNumber aria-label="每个疑点最多自主尝试次数" min={1} max={10}
    precision={0} value={value} onChange={v=>onChange(v??3)}/> 次</label>;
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
