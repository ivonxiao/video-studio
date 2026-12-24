import React from 'react';

export function imageFailureTitle(failure,fallback='生图失败'){
  if(!failure)return fallback.replace(/^(?:gpt-image|seedream) (?=生图|拒绝请求（HTTP)/,'');
  const model=failure.model?.trim();
  return `${model?model+' ':''}生图失败（HTTP ${failure.http_status}）`;
}

export function ImageFailureDetails({failure}){
  const fields=[
    [failure.legacy?'中断位置（按队列）':'资产',failure.asset_name],
    ['接口',failure.endpoint],
    ['错误码',failure.code],
    ['参数',failure.param],
    ['请求 ID',failure.request_id],
    ['输出尺寸',failure.size],
    ['参考图',failure.images],
  ].filter(([,value])=>value!==null&&value!==undefined&&value!=='');
  const detail=failure.legacy?'历史记录只保存了 HTTP 状态。重新提交时会记录服务商返回的错误详情。':
    failure.detail||'服务商未返回可展示的错误说明。';
  return <div className="model-failure">
    <p>{detail}</p>
    {fields.length>0&&<dl>{fields.map(([label,value])=><div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>}
  </div>;
}
