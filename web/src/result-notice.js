import {useEffect,useState} from 'react';

const RESULT_NOTICE_MS=10000;

export function useRecentResult(finishedAt){
  const [expired,setExpired]=useState(null);
  const deadline=finishedAt?Date.parse(finishedAt)+RESULT_NOTICE_MS:NaN;
  useEffect(()=>{
    const remaining=deadline-Date.now();
    if(!Number.isFinite(remaining)||remaining<=0)return;
    const timer=setTimeout(()=>setExpired(finishedAt),remaining);
    return ()=>clearTimeout(timer);
  },[deadline,finishedAt]);
  return finishedAt!==expired&&deadline>Date.now();
}
